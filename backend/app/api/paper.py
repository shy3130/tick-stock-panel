"""虚拟账户(模拟盘) API — 薄胶水: 校验/映射在 paper 域模块, 这里只做 HTTP 壳。

多账户: 所有端点接受 ?account=<id> (缺省 "default"); 帐户 ID 校验在域模块。

路由挂载在 app/main.py; 域模块自带进程内写锁, API 层不再加第二把锁
(镜像 lots API 的跨请求互斥语义, 但锁下沉到域)。
"""
from __future__ import annotations

import logging
import math
import uuid
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from app.etf_rules import is_etf_symbol
from app.market_time import cn_now, in_continuous_session
from app.strategy import paper

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/paper", tags=["paper"])


def _data_dir(request: Request) -> Path:
    return request.app.state.repo.store.data_dir


def _acc(request: Request, account: str) -> str:
    try:
        return paper.validate_account_id(account)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


class AccountModel(BaseModel):
    initial_cash: float
    account_id: str = paper.DEFAULT_ACCOUNT_ID
    name: str | None = None
    commission_pct: float = paper.DEFAULT_COMMISSION_PCT
    stamp_tax_pct: float = paper.DEFAULT_STAMP_TAX_PCT
    slippage_bps: float = paper.DEFAULT_SLIPPAGE_BPS
    queue_limit_orders: bool = False


class OrderModel(BaseModel):
    symbol: str
    side: str                       # buy / sell
    qty: int | None = None
    amount: float | None = None
    order_type: str = "market"      # market / next_open / close
    ref_price: float | None = None  # amount 模式折算 & 买入资金预检


class SettingsModel(BaseModel):
    queue_limit_orders: bool | None = None
    commission_pct: float | None = None   # 佣金率 (0.00025 = 万2.5)
    stamp_tax_pct: float | None = None    # 印花税 (0.001 = 千1, 仅卖出)
    slippage_bps: float | None = None     # 滑点 (5 = 5bps)


def _resolve_asset_type(request: Request, symbol: str) -> str:
    repo = getattr(request.app.state, "repo", None)
    try:
        kind = repo.resolve_asset_type(symbol) if repo is not None else "stock"
    except Exception:
        logger.warning("resolve_asset_type failed for %s", symbol, exc_info=True)
        kind = "stock"
    # 标的表可能缺少今天刚上市的基金。规则本身仍按完整证券代码匹配。
    return "etf" if kind == "stock" and is_etf_symbol(symbol) else kind


@router.get("/accounts")
def list_accounts(request: Request):
    """账户列表 (带最新净值摘要, 供前端切换器)。"""
    return {"accounts": paper.list_accounts(_data_dir(request))}


@router.get("/account")
def get_account(request: Request, account: str = Query(paper.DEFAULT_ACCOUNT_ID)):
    acc = paper.get_account(_data_dir(request), _acc(request, account))
    return {"account": acc}


@router.post("/account")
def create_account(request: Request, body: AccountModel):
    try:
        acc = paper.create_account(
            _data_dir(request),
            body.initial_cash,
            account_id=_acc(request, body.account_id),
            name=body.name,
            commission_pct=body.commission_pct,
            stamp_tax_pct=body.stamp_tax_pct,
            slippage_bps=body.slippage_bps,
            queue_limit_orders=body.queue_limit_orders,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {"account": acc}


@router.delete("/account")
def delete_account(request: Request, force: bool = False, account: str = Query(paper.DEFAULT_ACCOUNT_ID)):
    """删除账户及其全部数据 (不可恢复)。仍有持仓或待成交订单时须 force=true。"""
    result, err = paper.delete_account(_data_dir(request), _acc(request, account), force=force)
    if err:
        raise HTTPException(status_code=400 if "force" in (err or "") else 404, detail=err)
    from app.strategy import paper_watch

    paper_watch.sync_from_state(request.app.state, _data_dir(request))  # 账户删了, 绑定集变了
    return {"ok": True, "deleted": _acc(request, account), **(result or {})}


def _live_prices(request: Request, held: dict[str, str]) -> dict[str, float]:
    """榜单和详情共用同一过滤规则，零价、空价不覆盖日线，非持仓报价不触发估算。"""
    qs = getattr(request.app.state, "quote_service", None)
    now = cn_now()
    if not qs or not held or not in_continuous_session(now):
        return {}
    try:
        enriched, day = qs.get_enriched_today()
        if day != now.date() or enriched.is_empty():
            return {}
        return {
            s: v for s, v in enriched.select("symbol", "raw_close").iter_rows()
            if s in held and v is not None and math.isfinite(v) and v > 0
        }
    except Exception as e:  # noqa: BLE001 — 行情源失败时保留收盘价估值
        logger.warning("paper 实时估值不可用，回退日线: %s", e)
        return {}


@router.get("/overview")
def overview(request: Request, account: str = Query(paper.DEFAULT_ACCOUNT_ID)):
    """总览: 现金 + 持仓估值 + 账户状态。

    盘中(交易时段且实时快照就绪)用当日实时 raw_close 估算 (estimating=true),
    其余时刻用最近日线收盘价 (与收盘定版口径一致)。
    """
    data_dir = _data_dir(request)
    acc_id = _acc(request, account)
    acc = paper.get_account(data_dir, acc_id)
    if acc is None:
        return {"initialized": False, "account_id": acc_id}
    positions = paper.load_positions(data_dir, acc_id)
    held = {s: p.get("asset_type", "stock") for s, p in positions.items() if p.get("qty", 0) > 0}
    live = _live_prices(request, held) if acc.get("status") == "active" else {}
    dates: dict[str, str] = {}
    prices = paper.latest_close_prices(data_dir, {s: kind for s, kind in held.items() if s not in live}, dates=dates)
    prices = paper.account_closes(data_dir, acc_id, prices, dates)
    ov = paper.overview(data_dir, {**prices, **live}, account_id=acc_id, estimating=bool(live))
    ov["fees"] = {k: acc[k] for k in ("commission_pct", "stamp_tax_pct", "slippage_bps")}
    return ov


@router.post("/orders")
def create_order(request: Request, body: OrderModel, account: str = Query(paper.DEFAULT_ACCOUNT_ID)):
    data_dir = _data_dir(request)
    acc_id = _acc(request, account)
    symbol = body.symbol.strip().upper()
    asset_type = _resolve_asset_type(request, symbol)
    ref_price = body.ref_price
    if ref_price is None:
        ref_price = paper.latest_close_prices(data_dir, {symbol: asset_type}).get(symbol)
    order, err = paper.create_order(
        data_dir, symbol, body.side,
        account_id=acc_id,
        qty=body.qty, amount=body.amount,
        order_type=body.order_type, asset_type=asset_type, ref_price=ref_price,
    )
    if err:
        raise HTTPException(status_code=400, detail=err)
    return {"order": order}


@router.get("/orders")
def list_orders(request: Request, status: str | None = None, account: str = Query(paper.DEFAULT_ACCOUNT_ID)):
    orders = paper.load_orders(_data_dir(request), _acc(request, account))
    if status:
        orders = [o for o in orders if o["status"] == status]
    orders.sort(key=lambda o: o["created_at"], reverse=True)
    return {"orders": orders}


@router.delete("/orders/{order_id}")
def cancel_order(request: Request, order_id: str, account: str = Query(paper.DEFAULT_ACCOUNT_ID)):
    order, err = paper.cancel_order(_data_dir(request), order_id, _acc(request, account))
    if err:
        raise HTTPException(status_code=400, detail=err)
    return {"order": order}


@router.get("/trades")
def list_trades(request: Request, account: str = Query(paper.DEFAULT_ACCOUNT_ID)):
    fills = paper.load_fills(_data_dir(request), _acc(request, account))
    fills.sort(key=lambda f: f.get("seq", 0), reverse=True)
    return {"fills": fills}


@router.get("/positions")
def list_positions(request: Request, account: str = Query(paper.DEFAULT_ACCOUNT_ID)):
    data_dir = _data_dir(request)
    acc_id = _acc(request, account)
    positions = paper.load_positions(data_dir, acc_id)
    held_pairs = [
        (sym, pos.get("asset_type", "stock"))
        for sym, pos in positions.items()
        if pos.get("qty", 0) > 0
    ]
    dates: dict[str, str] = {}
    close_prices = paper.latest_close_prices(data_dir, held_pairs, dates=dates)
    close_prices = paper.account_closes(data_dir, acc_id, close_prices, dates)
    ov = paper.overview(data_dir, close_prices, account_id=acc_id, estimating=False)
    return {"holdings": ov.get("holdings", []), "initialized": ov.get("initialized", False)}


@router.get("/nav")
def list_nav(request: Request, account: str = Query(paper.DEFAULT_ACCOUNT_ID)):
    aid = _acc(request, account)
    return {"nav": paper.nav_histories(_data_dir(request), [aid])[aid]}


@router.get("/stats")
def get_stats(request: Request, account: str = Query(paper.DEFAULT_ACCOUNT_ID)):
    return paper.stats(_data_dir(request), _acc(request, account))


@router.get("/rounds")
def list_rounds(request: Request, account: str = Query(paper.DEFAULT_ACCOUNT_ID)):
    """FIFO 配对回合明细 (开平日期/数量/盈亏/持有天数), 供账户面板流水展示。"""
    return {"rounds": paper.round_trips(_data_dir(request), _acc(request, account))}


@router.get("/compare")
def compare_accounts(request: Request):
    """横向对比全部账户: 概览 + 回合统计 + 定版净值 (供对比表与净值叠加图)。

    净值给全量定版序列, 前端做归一化 (起点=1) 后多账户叠加。
    对比增量字段 (holdings_count/created_at/last_nav_date/day_change_pct/auto_rules)
    为加法扩展, 旧前端忽略不影响。
    """
    from app.strategy import paper_auto

    data_dir = _data_dir(request)

    # 先汇总全部账户持仓标的并集, 每类资产只扫一次日K取最近收盘价 (定版口径, 避免逐账户扫盘)
    active_accounts: dict[str, tuple[dict, dict]] = {}
    union_holdings: dict[str, str] = {}
    for acc_id in paper.list_account_ids(data_dir):
        acc = paper.get_account(data_dir, acc_id)
        if acc is None:
            continue
        held = {s: p for s, p in paper.load_positions(data_dir, acc_id).items() if p.get("qty", 0) > 0}
        active_accounts[acc_id] = acc, held
        union_holdings.update({s: p.get("asset_type", "stock") for s, p in held.items()})
    dates: dict[str, str] = {}
    close_prices = paper.latest_close_prices(data_dir, union_holdings, dates=dates)
    live_snapshot = _live_prices(request, union_holdings)
    histories = paper.nav_histories(data_dir, list(active_accounts))

    rows = []
    for acc_id, (acc, held) in active_accounts.items():
        prices = paper.account_closes(data_dir, acc_id, close_prices, dates)
        ov = paper.portfolio_totals(acc, held, prices)
        nav_rows = histories[acc_id]
        st = paper.stats(data_dir, acc_id, nav_rows=nav_rows)
        initial = float(acc.get("initial_cash") or 0)
        day_change_pct = None
        if len(nav_rows) >= 2 and float(nav_rows[-2]["nav"] or 0) > 0:
            day_change_pct = round((float(nav_rows[-1]["nav"]) / float(nav_rows[-2]["nav"]) - 1) * 100, 2)
        rules = paper_auto.load_auto_rules(data_dir, acc_id)
        # 盘中估算字段 (加法扩展): live_* 为快照价口径, 旧前端忽略不影响
        live_total = live_pnl_pct = None
        if acc.get("status") == "active" and not held.keys().isdisjoint(live_snapshot):
            live_ov = paper.portfolio_totals(acc, held, {**prices, **live_snapshot})
            live_total = live_ov["total"]
            if initial > 0:
                live_pnl_pct = round(live_ov["total_pnl"] / initial * 100, 2)
        rows.append({
            "live_total": live_total,
            "live_pnl_pct": live_pnl_pct,
            "estimating": live_total is not None,
            "account": acc_id,
            "name": acc.get("name") or acc_id,
            "status": acc.get("status"),
            "initial_cash": initial,
            "fees": {k: acc.get(k) for k in ("commission_pct", "stamp_tax_pct", "slippage_bps")},
            **ov,
            "pnl_pct": round((ov.get("total_pnl") or 0) / initial * 100, 2) if initial > 0 else None,
            "rounds": st.get("rounds"),
            "win_rate": st.get("win_rate"),
            "profit_loss_ratio": st.get("profit_loss_ratio"),
            "avg_holding_days": st.get("avg_holding_days"),
            "realized_pnl": st.get("realized_pnl"),
            "max_drawdown": st.get("max_drawdown"),
            "nav": [{"date": n["date"], "nav": n["nav"]} for n in nav_rows],
            # 对比展示用增量字段
            "holdings_count": len(held),
            "created_at": acc.get("created_at"),
            "last_nav_date": nav_rows[-1]["date"] if nav_rows else None,
            "day_change_pct": day_change_pct,
            "auto_rules": [
                {
                    "name": r.get("name"),
                    "match_kind": r.get("match_kind"),
                    "match_id": r.get("match_id"),
                    "side": r.get("side"),
                    "enabled": bool(r.get("enabled")),
                }
                for r in rules
            ],
            "auto_enabled": sum(1 for r in rules if r.get("enabled")),
        })
    return {"accounts": rows}


@router.post("/rebuild")
def rebuild(request: Request, account: str = Query(paper.DEFAULT_ACCOUNT_ID)):
    """由成交台账重建物化持仓与现金 (修复兜底)。"""
    positions = paper.rebuild_positions(_data_dir(request), _acc(request, account))
    return {"symbols": len(positions)}


@router.post("/freeze")
def freeze(request: Request, frozen: bool = True, account: str = Query(paper.DEFAULT_ACCOUNT_ID)):
    """冻结/解冻账户: 冻结后拒绝新订单, 持仓只读。"""
    try:
        acc = paper.update_settings(_data_dir(request), _acc(request, account), frozen=frozen)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {"account": acc}


@router.post("/settings")
def update_settings(request: Request, body: SettingsModel, account: str = Query(paper.DEFAULT_ACCOUNT_ID)):
    """更新账户设置 (涨跌停排队等开关)。"""
    try:
        acc = paper.update_settings(_data_dir(request), _acc(request, account), **body.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {"account": acc}


# ===== 自动跟单规则 (V2) =====
class AutoRuleModel(BaseModel):
    name: str
    match_kind: str                 # strategy / rule
    match_id: str
    side: str = "buy"
    size_mode: str = "fixed_amount" # fixed_amount / pct_equity
    size_value: float
    order_type: str = "next_open"
    cooldown_days: int = 5
    max_positions: int = 0             # 最大同时持仓标的数, 0 不限 (对齐回测口径)
    enabled: bool = True


@router.get("/auto_rules")
def list_auto_rules(request: Request, account: str = Query(paper.DEFAULT_ACCOUNT_ID)):
    from app.strategy import paper_auto
    return {"rules": paper_auto.load_auto_rules(_data_dir(request), _acc(request, account))}


@router.post("/auto_rules")
def create_auto_rule(request: Request, body: AutoRuleModel, account: str = Query(paper.DEFAULT_ACCOUNT_ID)):
    from app.strategy import paper_auto, paper_watch
    try:
        rule = paper_auto.create_auto_rule(_data_dir(request), body.model_dump(), _acc(request, account))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    paper_watch.sync_from_state(request.app.state, _data_dir(request))  # 绑定即评估
    return {"rule": rule}


@router.post("/auto_rules/{rule_id}/enabled")
def set_auto_rule_enabled(request: Request, rule_id: str, enabled: bool, account: str = Query(paper.DEFAULT_ACCOUNT_ID)):
    from app.strategy import paper_auto, paper_watch
    rule = paper_auto.set_enabled(_data_dir(request), rule_id, enabled, _acc(request, account))
    if rule is None:
        raise HTTPException(status_code=404, detail=f"规则不存在: {rule_id}")
    paper_watch.sync_from_state(request.app.state, _data_dir(request))
    return {"rule": rule}


@router.delete("/auto_rules/{rule_id}")
def delete_auto_rule(request: Request, rule_id: str, account: str = Query(paper.DEFAULT_ACCOUNT_ID)):
    from app.strategy import paper_auto, paper_watch
    if not paper_auto.delete_auto_rule(_data_dir(request), rule_id, _acc(request, account)):
        raise HTTPException(status_code=404, detail=f"规则不存在: {rule_id}")
    paper_watch.sync_from_state(request.app.state, _data_dir(request))
    return {"ok": True}


# ===== 对比批量创建 (V3): 同规格多账户并行对比的构造入口 =====
class ArenaSourceModel(BaseModel):
    name: str | None = None              # 账户名 (缺省用 match_id)
    match_kind: str                      # strategy / rule (与 auto_rules 同口径)
    match_id: str
    side: str = "buy"
    size_mode: str = "pct_equity"        # 对比默认按权益百分比, 不同本金也可公平比
    size_value: float = 10.0
    order_type: str = "next_open"
    cooldown_days: int = 5
    max_positions: int = 0             # 最大同时持仓标的数, 0 不限 (对齐回测口径)


class ArenaBatchModel(BaseModel):
    initial_cash: float
    sources: list[ArenaSourceModel]
    name_prefix: str = ""                # 账户名前缀 (如 "第一期-", 可空)
    commission_pct: float = paper.DEFAULT_COMMISSION_PCT
    stamp_tax_pct: float = paper.DEFAULT_STAMP_TAX_PCT
    slippage_bps: float = paper.DEFAULT_SLIPPAGE_BPS
    queue_limit_orders: bool = False


@router.post("/arena/batch_create")
def arena_batch_create(request: Request, body: ArenaBatchModel):
    """对比批量创建: 同本金/同费率一次性开 N 个账户, 各绑一条自动跟单规则。

    公平对比由构造保证 (同初始资金 + 同费用口径 + 同成交约束, 复用 paper 域
    的锁与校验)。先整体校验全部规则再落盘 — 任一来源非法即 400, 不留半创建
    状态; 账户 id 服务端生成 (arena_ + 随机后缀), 不接受调用方指定。
    """
    from app.strategy import paper_auto

    if not body.sources:
        raise HTTPException(status_code=400, detail="至少需要一个来源")
    if len(body.sources) > 20:
        raise HTTPException(status_code=400, detail="单次最多创建 20 个对比账户")

    data_dir = _data_dir(request)
    try:
        prepared = []
        for src in body.sources:
            rule = {
                "name": f"对比·{(src.name or '').strip() or src.match_id}",
                "match_kind": src.match_kind,
                "match_id": (src.match_id or "").strip(),
                "side": src.side,
                "size_mode": src.size_mode,
                "size_value": src.size_value,
                "order_type": src.order_type,
                "cooldown_days": src.cooldown_days,
                "max_positions": src.max_positions,
                "enabled": True,
            }
            paper_auto.validate_rule(rule)  # 全部通过前不落盘 (fail-closed)
            suffix = (src.name or "").strip() or src.match_id
            prefix = (body.name_prefix or "").strip()
            acc_name = f"{prefix}{suffix}" if prefix else suffix
            prepared.append((rule, acc_name))

        created = []
        for rule, acc_name in prepared:
            account_id = f"arena_{uuid.uuid4().hex[:10]}"
            paper.create_account(
                data_dir, body.initial_cash,
                account_id=paper.validate_account_id(account_id),
                name=acc_name,
                commission_pct=body.commission_pct,
                stamp_tax_pct=body.stamp_tax_pct,
                slippage_bps=body.slippage_bps,
                queue_limit_orders=body.queue_limit_orders,
            )
            saved = paper_auto.create_auto_rule(data_dir, rule, account_id=account_id)
            created.append({"account": account_id, "name": acc_name, "rule_id": saved["id"]})
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    from app.strategy import paper_watch

    paper_watch.sync_from_state(request.app.state, data_dir)  # 绑定即评估
    return {"created": created}
