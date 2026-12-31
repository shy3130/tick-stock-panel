"""虚拟账户(模拟盘)域模块 — 虚拟资金 + 真实行情价格的模拟撮合, 不接券商不做实盘。

设计文档: docs/paper-trading-plan.md。与回测互补: 回测重放历史, 模拟盘实时向前。

账务正确性原则: fills.jsonl 成交台账是唯一事实源 (append-only), 持仓/现金/净值
全部可由台账重放推导; 修复一律以追加记录表达 (除权 corp_action / 冲正), 不改历史行。

价格口径: 全程不复权 raw 价 (与真实交易一致)。费用参数与回测引擎
(app/backtest/engine.py) 同名同默认值: commission_pct 双边佣金 / stamp_tax_pct
卖出印花税 / slippage_bps 滑点。

多账户 (V2): 数据目录 data/paper/accounts/{account_id}/, 账户间完全隔离
(订单/台账/持仓/净值/自动规则均按账户存放)。所有域函数带 account_id 参数
(默认 "default", 即迁移前的单账户)。旧版 data/paper/ 单账户布局首次访问时
自动迁移到 accounts/default/, 一次性且幂等。

撮合规则:
  - 即时单: 盘中由行情轮询钩子按最新快照价成交 (evaluate_intraday);
  - next_open / close 单: 盘后管道 settle_day 按当日 raw_open / raw_close 成交;
  - limit 卖单: 当日有效，价格须穿过限价。仅开盘撮合前已挂的单可使用开盘价与全天最高价。
  - 按成交批次计算可卖量，股票和普通 ETF 次日可卖，当日回转 ETF 当日可卖；
  - 涨跌停: 触及涨停的买单 / 跌停的卖单默认拒单 (expired 留痕); 账户开启
    queue_limit_orders 后转「排队次日重试」(转 next_open, 计顺延, 超限过期);
  - 停牌/缺行情: 顺延, 连续顺延超过 max_postpone 日自动过期;
  - ETF 按本地权益明细在撮合前调整份额，红利到发放日盘后才进入可用现金。
    股票保留原有因子调整逻辑。
"""
from __future__ import annotations

import json
import logging
import math
import re
import shutil
import threading
import uuid
from datetime import date as _date
from datetime import datetime, timedelta
from datetime import time as _time
from decimal import Decimal
from pathlib import Path

import polars as pl

from app.etf_rules import etf_rules, is_etf_symbol, tick_price
from app.market_time import CN_TZ, cn_now, cn_today
from app.parquet import parquet_glob, scan_daily_parquet
from app.services.fs_utils import atomic_write_text
from app.services.trading_day import announced_weekday_closures
from app.strategy import paper_etf

logger = logging.getLogger(__name__)

# 单进程内全部写操作互斥 (API 下单 / 行情钩子撮合 / 盘后结算共用一把锁)
PAPER_LOCK = threading.RLock()
# 只跳过同日重复行情推送的全账户扫描。下单、撮合和收盘仍按当前明细重新核对。
_ETF_OPEN_CHECKED: dict[tuple[Path, str], str] = {}
# 轮询只读取待成交的 ETF 即时单，不等待账户台账重放，也不按轮扫描历史订单。
_ETF_QUOTE_LOCK = threading.Lock()
_ETF_QUOTE_ORDERS: dict[Path, dict[tuple[str, str], str]] = {}

# 费用默认值 — 与回测 engine.py 一致
DEFAULT_COMMISSION_PCT = 0.00025   # 双边佣金 万2.5
MIN_COMMISSION = 5.0               # 佣金最低 5 元
DEFAULT_STAMP_TAX_PCT = 0.001      # 印花税, 仅卖出
DEFAULT_SLIPPAGE_BPS = 5.0         # 滑点 (bps, 万分之5)

MAX_POSTPONE_DAYS = 3             # 顺延上限: 连续 N 个交易日无法成交自动过期
# 结算价格的打印时刻 (北京墙钟): 开盘价 09:30 / 收盘价 15:00。下单晚于该时刻的单
# 不能按当日这个价成交 (下单时价格已知), 留到下一交易日结算
_SESSION_OPEN = _time(9, 30)
_SESSION_CLOSE = _time(15, 0)
LOT_SIZE = 100                     # 一手 100 股 (股票/ETF 同)
MAX_POSITION_SYMBOLS = 50          # 持仓标的数上限 (防误操作)
DEFAULT_ACCOUNT_ID = "default"
_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

_MIGRATION_DONE = False


# ── 路径与账户目录 ──────────────────────────────────────
def validate_account_id(account_id: str) -> str:
    """账户 ID 只允许字母/数字/下划线/短横线 (防路径穿越), 非法抛 ValueError。"""
    if not isinstance(account_id, str) or not _ACCOUNT_ID_RE.match(account_id or ""):
        raise ValueError(f"账户 ID 非法 (仅限字母数字下划线短横线, ≤32 字符): {account_id!r}")
    return account_id


def accounts_base(data_dir: Path) -> Path:
    return Path(data_dir) / "paper" / "accounts"


def _migrate_legacy(data_dir: Path) -> None:
    """旧单账户布局 data/paper/* → data/paper/accounts/default/* (一次性, 幂等)。

    仅当旧 account.json 存在且 accounts/ 尚不存在时迁移; 移动失败只留痕不阻断
    (下次访问重试), 避免迁移异常导致模拟盘整体不可用。
    """
    legacy = Path(data_dir) / "paper"
    base = accounts_base(data_dir)
    if not (legacy / "account.json").exists() or base.exists():
        return
    dest = base / DEFAULT_ACCOUNT_ID
    try:
        dest.mkdir(parents=True, exist_ok=True)
        for name in ("account.json", "orders", "fills.jsonl", "positions.json", "nav", "auto_rules"):
            src = legacy / name
            if src.exists():
                shutil.move(str(src), str(dest / name))
        logger.info("paper: 旧单账户数据已迁移到 %s", dest)
    except Exception as e:
        logger.warning("paper 旧数据迁移失败 (下次重试): %s", e)
        # 迁移半途而废时目标目录已建立, 会跳过后续重试 — 清掉半成品目录保证可重试
        try:
            if dest.exists() and not (dest / "account.json").exists():
                shutil.rmtree(dest, ignore_errors=True)
                if not any(base.iterdir()):
                    base.rmdir()
        except Exception:
            pass


def _root(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID) -> Path:
    global _MIGRATION_DONE
    if not _MIGRATION_DONE:
        _migrate_legacy(data_dir)
        _MIGRATION_DONE = True
    d = accounts_base(data_dir) / validate_account_id(account_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _orders_dir(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID) -> Path:
    d = _root(data_dir, account_id) / "orders"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _nav_dir(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID) -> Path:
    d = _root(data_dir, account_id) / "nav"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _now_iso() -> str:
    return cn_now().isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{datetime.now().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}"


def _order_sort_key(order: dict) -> tuple:
    """撮合顺序: created_at 先到先得; 同刻则按 id (内含毫秒戳+随机后缀, 稳定)。"""
    return (order.get("created_at", ""), order.get("id", ""))


# ── 账户 ────────────────────────────────────────────────
def get_account(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID) -> dict | None:
    with PAPER_LOCK:
        acc = _read_account(data_dir, account_id)
        if acc is not None:
            size = _ledger_size(data_dir, account_id)
            checkpoint = acc.get("projected_fill_bytes", 0)
            if size < checkpoint:
                raise ValueError("模拟盘成交台账短于账户记录，请核对台账备份")
            if size > checkpoint:
                rebuild_positions(data_dir, account_id)
                return _read_account(data_dir, account_id)
        return acc


def _read_account(data_dir: Path, account_id: str) -> dict | None:
    p = _root(data_dir, account_id) / "account.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning("paper account load failed: %s", e)
        return None


def create_account(
    data_dir: Path,
    initial_cash: float,
    *,
    account_id: str = DEFAULT_ACCOUNT_ID,
    name: str | None = None,
    commission_pct: float = DEFAULT_COMMISSION_PCT,
    stamp_tax_pct: float = DEFAULT_STAMP_TAX_PCT,
    slippage_bps: float = DEFAULT_SLIPPAGE_BPS,
    queue_limit_orders: bool = False,
) -> dict:
    """创建账户 (同 id 已存在则原样返回, 不覆盖 — 幂等)。"""
    validate_account_id(account_id)
    with PAPER_LOCK:
        existing = get_account(data_dir, account_id)
        if existing is not None:
            return existing
        if isinstance(initial_cash, bool) or not isinstance(initial_cash, (int, float)) or initial_cash <= 0:
            raise ValueError("初始资金必须是正数")
        acc = {
            "id": account_id,
            "name": (name or "").strip() or account_id,
            "initial_cash": float(initial_cash),
            "cash": float(initial_cash),
            "commission_pct": float(commission_pct),
            "stamp_tax_pct": float(stamp_tax_pct),
            "slippage_bps": float(slippage_bps),
            "queue_limit_orders": bool(queue_limit_orders),
            "status": "active",  # active / frozen
            "created_at": _now_iso(),
        }
        atomic_write_text(_root(data_dir, account_id) / "account.json", json.dumps(acc, ensure_ascii=False, indent=2))
        return acc


def save_account(data_dir: Path, acc: dict, account_id: str = DEFAULT_ACCOUNT_ID) -> None:
    atomic_write_text(
        _root(data_dir, account_id) / "account.json",
        json.dumps(acc, ensure_ascii=False, indent=2),
    )


def list_account_ids(data_dir: Path) -> list[str]:
    """全部账户 id (按创建时间; 供钩子/结算遍历)。"""
    base = accounts_base(data_dir)
    if not base.exists():
        return []
    out: list[tuple[str, str]] = []
    for p in base.glob("*/account.json"):
        try:
            acc = json.loads(p.read_text(encoding="utf-8"))
            out.append((acc.get("created_at", ""), acc.get("id", p.parent.name)))
        except Exception:
            continue
    return [aid for _, aid in sorted(out)]


def list_accounts(data_dir: Path) -> list[dict]:
    """账户列表 (带最新净值摘要, 供切换器展示)。"""
    out: list[dict] = []
    for aid in list_account_ids(data_dir):
        acc = get_account(data_dir, aid)
        if acc is None:
            continue
        nav = load_nav(data_dir, aid)
        out.append({
            "id": acc["id"],
            "name": acc.get("name", acc["id"]),
            "status": acc.get("status", "active"),
            "initial_cash": acc.get("initial_cash"),
            "cash": acc.get("cash"),
            "latest_nav": nav[-1]["nav"] if nav else acc.get("cash"),
            "created_at": acc.get("created_at"),
        })
    return out


def update_settings(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID, **fields) -> dict:
    """更新账户设置 (涨跌停排队 / 费用三参数); 未知字段忽略。返回更新后账户。

    费用只影响之后的新成交 (与回测费用模型同口径), 已有台账不重算。
    """
    with PAPER_LOCK:
        acc = get_account(data_dir, account_id)
        if acc is None:
            raise ValueError("尚未创建模拟账户")
        if fields.get("frozen") is not None:
            acc["status"] = "frozen" if fields["frozen"] else "active"
        if "queue_limit_orders" in fields and fields["queue_limit_orders"] is not None:
            acc["queue_limit_orders"] = bool(fields["queue_limit_orders"])
        for key, lo, hi in (
            ("commission_pct", 0.0, 0.01),    # 佣金率 ≤1% (100‱)
            ("stamp_tax_pct", 0.0, 0.05),     # 印花税 ≤5% (仅卖出)
            ("slippage_bps", 0.0, 200.0),     # 滑点 ≤200bps
        ):
            v = fields.get(key)
            if v is None:
                continue
            v = float(v)
            if not (lo <= v <= hi):
                raise ValueError(f"{key} 超出合理范围 ({lo}~{hi})")
            acc[key] = v
        save_account(data_dir, acc, account_id)
        return acc


def delete_account(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID, *, force: bool = False) -> tuple[dict | None, str | None]:
    """删除账户及其全部数据 (台账/持仓/净值/规则, 不可恢复)。

    fail-closed: 账户仍有持仓标的或待成交订单时拒绝删除, 调用方显式 force=True
    才强删。目录删除限定在 accounts/{account_id} (id 校验只允许字母数字下划线
    短横线, 无路径穿越面)。返回 (统计, None) 或 (None, 拒绝原因)。
    """
    with PAPER_LOCK:
        acc = get_account(data_dir, account_id)
        if acc is None:
            return None, "账户不存在"
        positions = load_positions(data_dir, account_id)
        holdings = sum(1 for p in positions.values() if p["qty"] > 0)
        pending = sum(1 for o in load_orders(data_dir, account_id) if o["status"] == "pending")
        if (holdings or pending) and not force:
            detail = " 与 ".join(
                s for s in (
                    f"{holdings} 个持仓标的" if holdings else "",
                    f"{pending} 张待成交订单" if pending else "",
                ) if s
            )
            return None, f"账户仍有 {detail}, 确认删除需 force=true"
        root = accounts_base(data_dir) / validate_account_id(account_id)
        if root.exists():
            shutil.rmtree(root)
        with _ETF_QUOTE_LOCK:
            pending_etfs = _ETF_QUOTE_ORDERS.get(accounts_base(data_dir), {})
            for key in [key for key in pending_etfs if key[0] == account_id]:
                del pending_etfs[key]
        return {"holdings": holdings, "pending_orders": pending}, None


# ── 费用 (纯函数) ───────────────────────────────────────
def apply_slippage(price: float, side: str, slippage_bps: float) -> float:
    """买入向上滑、卖出向下滑 (对成交价不利方向)。"""
    adj = price * (1 + slippage_bps / 10000.0) if side == "buy" else price * (1 - slippage_bps / 10000.0)
    return round(max(adj, 0.01), 4)


def buy_fee(qty: int, price: float, commission_pct: float) -> float:
    return round(max(qty * price * commission_pct, MIN_COMMISSION), 2)


def sell_fee(qty: int, price: float, commission_pct: float, stamp_tax_pct: float) -> float:
    return round(max(qty * price * commission_pct, MIN_COMMISSION) + qty * price * stamp_tax_pct, 2)


# ── 涨跌停 (纯函数, 金融口径须测试) ─────────────────────
def limit_pct(symbol: str, asset_type: str, *, day: _date | None = None, data_dir: Path | None = None) -> float:
    """涨跌停幅度。股票 ST 未识别 (无名称数据)，ETF 按交易日查名单。

    股票: 创业板 300/301/302 与科创板 688/689 → 20%; 北交所 43/83/87/92 开头 → 30%; 其余 10%。
    """
    if asset_type == "etf":
        return etf_rules(data_dir).resolve(symbol, day or cn_today()).limit_pct
    code = symbol.split(".")[0]
    if code.startswith(("300", "301", "302", "688", "689")):
        return 0.20
    if code.startswith(("43", "83", "87", "92")):
        return 0.30
    return 0.10


def limit_prices(
    prev_close: float, symbol: str, asset_type: str, *, day: _date | None = None, data_dir: Path | None = None,
) -> tuple[float, float]:
    """(涨停价, 跌停价)。股票 2 位小数, 基金按 0.001 元四舍五入。"""
    if asset_type == "etf":
        return etf_rules(data_dir).resolve(symbol, day or cn_today()).limits(prev_close)
    pct = limit_pct(symbol, asset_type)
    return round(prev_close * (1 + pct), 2), round(prev_close * (1 - pct), 2)


# ── 数量 (纯函数) ───────────────────────────────────────
def normalize_qty(qty: int) -> int:
    """下取整到百股整数倍。"""
    return int(qty // LOT_SIZE) * LOT_SIZE


def qty_from_amount(amount: float, ref_price: float) -> int:
    """按金额估算数量: 金额 / 参考价 向下取整到百股 (未计费用, 手续费从现金扣)。"""
    if ref_price <= 0:
        return 0
    return normalize_qty(int(amount / ref_price))


# ── 订单 ────────────────────────────────────────────────
def _track_etf_order(base: Path, account_id: str, order_id: str, order: dict) -> None:
    key = account_id, order_id
    symbol = order.get("symbol")
    with _ETF_QUOTE_LOCK:
        if (order.get("status") == "pending" and order.get("order_type") == "market"
                and order.get("asset_type") == "etf" and isinstance(symbol, str)):
            _ETF_QUOTE_ORDERS.setdefault(base, {})[key] = symbol
        else:
            _ETF_QUOTE_ORDERS.get(base, {}).pop(key, None)


def restore_etf_quote_orders(data_dir: Path) -> None:
    """启动和恢复备份时从订单恢复订阅。逐笔与写入互斥，遍历目录时不持锁。"""
    base = accounts_base(data_dir)
    for account in base.glob("*/account.json"):
        account_id = account.parent.name
        if not _ACCOUNT_ID_RE.fullmatch(account_id):
            continue
        for path in (account.parent / "orders").glob("order_*.json"):
            with PAPER_LOCK:
                try:
                    order = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError, RecursionError) as exc:
                    logger.warning("模拟盘即时单订阅恢复失败 %s: %s", path.name, exc)
                    continue
                if isinstance(order, dict):
                    _track_etf_order(base, account_id, path.stem, order)


def pending_etf_symbols(data_dir: Path) -> set[str]:
    """同一代码在所有账户的最后一张即时单结束后才停止订阅。"""
    with _ETF_QUOTE_LOCK:
        return set(_ETF_QUOTE_ORDERS.get(accounts_base(data_dir), {}).values())


def load_orders(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID) -> list[dict]:
    with PAPER_LOCK:
        get_account(data_dir, account_id)
        out: list[dict] = []
        for f in sorted(_orders_dir(data_dir, account_id).glob("order_*.json")):
            try:
                out.append(json.loads(f.read_text(encoding="utf-8")))
            except Exception as e:
                logger.warning("paper order load failed %s: %s", f.name, e)
        return out


def save_order(data_dir: Path, order: dict, account_id: str = DEFAULT_ACCOUNT_ID) -> None:
    with PAPER_LOCK:
        p = _orders_dir(data_dir, account_id) / f"{order['id']}.json"
        atomic_write_text(p, json.dumps(order, ensure_ascii=False, indent=2))
        _track_etf_order(accounts_base(data_dir), account_id, order["id"], order)


def get_order(data_dir: Path, order_id: str, account_id: str = DEFAULT_ACCOUNT_ID) -> dict | None:
    with PAPER_LOCK:
        get_account(data_dir, account_id)
        p = _orders_dir(data_dir, account_id) / f"{order_id}.json"
        if not p.exists():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None


def create_order(
    data_dir: Path,
    symbol: str,
    side: str,
    *,
    account_id: str = DEFAULT_ACCOUNT_ID,
    qty: int | None = None,
    amount: float | None = None,
    order_type: str = "market",
    asset_type: str | None = None,
    ref_price: float | None = None,
    source: str = "manual",
    valid_before_ms: int | None = None,
    limit_price: float | None = None,
    close_if_unfilled: bool = False,
) -> tuple[dict | None, str | None]:
    """创建订单并校验。qty 与 amount 二选一 (amount 按参考价折算百股)。

    order_type: market(即时, 盘中钩子撮合) / next_open / close / limit(股票当日限价卖出)。
    股票和 ETF 的即时单都等本轮行情，回转交易资格只决定可卖数量。
    返回 (order, None) 或 (None, 错误信息)。
    """
    with PAPER_LOCK:
        acc = get_account(data_dir, account_id)
        if acc is None:
            raise ValueError("尚未创建模拟账户")
        if acc.get("status") != "active":
            return None, "账户已冻结, 拒绝新订单"
        if side not in ("buy", "sell"):
            return None, f"side 非法: {side!r}"
        if order_type not in ("market", "next_open", "close", "limit"):
            return None, f"order_type 非法: {order_type!r}"
        if valid_before_ms is not None and (
            order_type != "market" or type(valid_before_ms) is not int
            or valid_before_ms <= int(cn_now().timestamp() * 1000)
        ):
            return None, "即时单有效期无效或已过期"
        symbol = (symbol or "").strip()
        if not symbol:
            return None, "symbol 不能为空"
        if asset_type is None:
            asset_type = "etf" if is_etf_symbol(symbol) else "stock"
        if order_type == "limit":
            if side != "sell" or asset_type != "stock":
                return None, "仅支持股票限价卖出"
            if (isinstance(limit_price, bool) or not _valid_price(limit_price)
                    or round(limit_price, 2) != limit_price or not isinstance(close_if_unfilled, bool)):
                return None, "限价须为精确到分的正数，收盘退出须为布尔值"
            if _closed(cn_today()) or cn_now().time() >= _SESSION_CLOSE:
                return None, "当日限价单仅在交易日收盘前受理"
        elif limit_price is not None or close_if_unfilled:
            return None, "仅限价单可设置限价和未成交收盘退出"
        if asset_type == "etf" and side == "sell":
            try:
                _etf_open(data_dir, cn_today().isoformat(), account_id, symbol)
            except ValueError as exc:
                return None, str(exc)

        if qty is None and amount is None:
            return None, "qty 与 amount 必须提供一个"
        if qty is None:
            if ref_price is None or ref_price <= 0:
                return None, "amount 模式需要参考价 ref_price"
            qty = qty_from_amount(float(amount), ref_price)
            if qty <= 0:
                return None, f"金额不足以买一手 (参考价 {ref_price})"
        qty = int(qty)
        if qty <= 0 or (qty % LOT_SIZE != 0 and not (asset_type == "etf" and side == "sell")):
            return None, f"数量必须是 {LOT_SIZE} 的整数倍"

        acc_cash = float(acc["cash"])
        if side == "buy":
            # 买入资金预检 (按参考价上界估算, 撮合时二次校验)
            est_price = float(ref_price) if ref_price else 0.0
            if est_price > 0 and qty * est_price * (1 + acc["slippage_bps"] / 10000) + buy_fee(qty, est_price, acc["commission_pct"]) > acc_cash:
                return None, f"可用资金不足 (需约 {qty * est_price:.0f}, 可用 {acc_cash:.0f})"
        else:
            held = sell_capacity(data_dir, symbol, account_id)
            if held is None:
                return None, f"无 {symbol} 持仓, 不能卖出"
            available, pending_sell = held
            if qty % LOT_SIZE and qty != available - pending_sell:
                return None, "ETF 不足一手的余量应一次卖出"
            if qty > available:
                return None, f"可卖数量不足: 可卖 {available}, 请求数量 {qty}"
            if pending_sell + qty > available:
                return None, (
                    f"可卖数量不足: 可卖 {available}, "
                    f"已有待成交卖出 {pending_sell}, 请求数量 {qty}"
                )

        # 持仓标的数上限 (仅新开仓的买入; 加仓已有持仓不受限)
        positions = load_positions(data_dir, account_id)
        if (
            side == "buy"
            and symbol not in positions
            and len([p for p in positions.values() if p["qty"] > 0]) >= MAX_POSITION_SYMBOLS
        ):
            return None, f"持仓标的数已达上限 {MAX_POSITION_SYMBOLS}, 不能再开新仓"

        order = {
            "id": _new_id("order"),
            "symbol": symbol,
            "asset_type": asset_type,
            "side": side,
            "qty": qty,
            "order_type": order_type,
            "status": "pending",   # pending / filled / cancelled / expired
            "ref_price": float(ref_price) if ref_price else None,
            "postponed": 0,        # 顺延交易日计数 (停牌顺延 / 涨跌停排队共用)
            "source": source,      # manual / auto:{rule_id}
            "created_at": _now_iso(),
            "filled_at": None,
            "fill_price": None,
            "fees": None,
            "reason": None,
        }
        if valid_before_ms is not None:
            order["valid_before_ms"] = valid_before_ms
        if order_type == "limit":
            order.update(limit_price=limit_price, close_if_unfilled=close_if_unfilled)
        save_order(data_dir, order, account_id)
        return order, None


def cancel_order(data_dir: Path, order_id: str, account_id: str = DEFAULT_ACCOUNT_ID) -> tuple[dict | None, str | None]:
    """撤销 pending 订单; 已成交/已过期不可撤。"""
    with PAPER_LOCK:
        order = get_order(data_dir, order_id, account_id)
        if order is None:
            return None, f"订单不存在: {order_id}"
        if order["status"] != "pending":
            return None, f"订单状态为 {order['status']}, 不可撤销"
        order["status"] = "cancelled"
        order["reason"] = "manual cancel"
        save_order(data_dir, order, account_id)
        return order, None


# ── 成交台账与持仓 ──────────────────────────────────────
def _fills_path(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID) -> Path:
    return _root(data_dir, account_id) / "fills.jsonl"


def _ledger_size(data_dir: Path, account_id: str) -> int:
    try:
        return _fills_path(data_dir, account_id).stat().st_size
    except FileNotFoundError:
        return 0


def load_fills(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID) -> list[dict]:
    p = _fills_path(data_dir, account_id)
    if not p.exists():
        return []
    out: list[dict] = []
    with p.open("rb") as stream:
        for line in stream:
            if not line.strip():
                continue
            try:
                out.append(json.loads(line))
            except ValueError as e:
                logger.warning("paper fill line skipped: %s", e)
    return out


def load_positions(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID) -> dict[str, dict]:
    """读物化持仓 (无文件时从台账重建)。"""
    with PAPER_LOCK:
        get_account(data_dir, account_id)
        p = _root(data_dir, account_id) / "positions.json"
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                return data.get("positions", {})
            except Exception as e:
                logger.warning("paper positions load failed, rebuilding: %s", e)
        return replay_positions(data_dir, account_id=account_id)[0]


def replay_positions(
    data_dir: Path,
    fills: list[dict] | None = None,
    account_id: str = DEFAULT_ACCOUNT_ID,
) -> tuple[dict[str, dict], float]:
    """由台账重放推导 (持仓, 现金)。纯函数 — 重建与校验的唯一权威实现。

    持仓结构: {symbol: {asset_type, qty, avg_cost, available_qty,
                        lots: [{date: 'YYYY-MM-DD', qty}]}}
    corp_action 行按实际登记份额重放。旧版行仍按原 factor 重放。
    """
    acc = _read_account(data_dir, account_id)
    cash = float(acc["initial_cash"]) if acc else 0.0
    positions: dict[str, dict] = {}
    cash = _apply_fills(positions, cash, fills if fills is not None else load_fills(data_dir, account_id))
    return positions, round(cash, 2)


def _apply_fills(positions: dict[str, dict], cash: float, fills: list[dict]) -> float:
    """逐笔更新同一份持仓，保留未取整的现金以便按交易日连续重放。"""
    for f in fills:
        kind = f.get("kind", "fill")
        symbol = f["symbol"]
        if kind == "dividend_payment":
            cash += f["cash_delta"]
            continue
        if kind == "corp_action":
            pos = positions.get(symbol)
            if pos is None:
                continue
            if "qty_after" in f:
                if f["qty_after"] != f["qty_before"]:
                    paper_etf.apportion(pos["lots"], f)
                    pos["avg_cost"] = round(pos["avg_cost"] * pos["qty"] / f["qty_after"], 6)
                    pos["available_qty"] = pos["qty"] = f["qty_after"]
                continue
            factor = float(f["factor"])
            for lot in pos["lots"]:
                lot["qty"] = round(lot["qty"] * factor, 6)
            pos["qty"] = round(pos["qty"] * factor, 6)
            pos["avg_cost"] = round(pos["avg_cost"] / factor, 6) if factor else 0.0
            pos["available_qty"] = round(sum(lot["qty"] for lot in pos["lots"]), 6)
            continue
        side, qty, price, fee = f["side"], int(f["qty"]), float(f["price"]), float(f.get("fee", 0))
        if side == "buy":
            cash -= qty * price + fee
            pos = positions.setdefault(symbol, {
                "asset_type": f.get("asset_type", "stock"),
                "qty": 0, "avg_cost": 0.0, "available_qty": 0, "lots": [],
            })
            total_cost = pos["avg_cost"] * pos["qty"] + qty * price + fee
            pos["qty"] += qty
            pos["avg_cost"] = round(total_cost / pos["qty"], 6) if pos["qty"] else 0.0
            pos["lots"].append({"date": f.get("date", ""), "qty": qty})
        else:
            cash += qty * price - fee
            pos = positions.get(symbol)
            if pos is None:
                logger.warning("replay: sell without position %s (台账异常)", symbol)
                pos = positions.setdefault(symbol, {
                    "asset_type": f.get("asset_type", "stock"),
                    "qty": 0, "avg_cost": 0.0, "available_qty": 0, "lots": [],
                })
            remain = qty
            # FIFO 消耗批次; 台账正常时不会透支, 防御性 clamp
            for lot in pos["lots"]:
                if remain <= 0:
                    break
                take = min(lot["qty"], remain)
                lot["qty"] -= take
                remain -= take
            pos["lots"] = [lot for lot in pos["lots"] if lot["qty"] > 1e-9]
            pos["qty"] = max(0, pos["qty"] - qty)
            if pos["qty"] == 0:
                pos["avg_cost"] = 0.0
        pos["available_qty"] = int(sum(lot["qty"] for lot in pos["lots"]))
    return cash


def sell_capacity(
    data_dir: Path, symbol: str, account_id: str = DEFAULT_ACCOUNT_ID,
) -> tuple[int, int] | None:
    """(当日可卖数量, 同 symbol 已挂 pending 卖出合计); 无持仓返回 None。

    可卖数量按当前交易日现算 (与 _fill_order / overview 同口径): 物化文件里的
    available_qty 是上次重建时的可卖数量, 跨日后不会更新, 次日仍会是 0。
    pending 卖出单占用可卖额度, 否则多张单各自通过校验、成交时逐张扣减会超额。
    """
    pos = load_positions(data_dir, account_id).get(symbol)
    if pos is None or pos["qty"] <= 0:
        return None
    available = _available_of(pos, cn_today().isoformat(), symbol, data_dir)
    pending_sell = sum(
        int(o["qty"]) for o in load_orders(data_dir, account_id)
        if o["status"] == "pending" and o["side"] == "sell" and o["symbol"] == symbol
    )
    return available, pending_sell


def _sell_lag(pos: dict, symbol: str, day: str, data_dir: Path) -> int:
    if pos.get("asset_type") != "etf":
        return 1
    return etf_rules(data_dir).resolve(symbol, _date.fromisoformat(day)).sell_lag_sessions


def _available_of(pos: dict, today: str, symbol: str, data_dir: Path) -> int:
    same_day = _sell_lag(pos, symbol, today, data_dir) == 0
    return int(sum(lot["qty"] for lot in pos["lots"]
                   if lot["date"] < today or (same_day and lot["date"] == today)))


def _append_fill(data_dir: Path, fill: dict, account_id: str = DEFAULT_ACCOUNT_ID) -> None:
    p = _fills_path(data_dir, account_id)
    record = json.dumps(fill, ensure_ascii=False).encode("utf-8") + b"\n"
    with PAPER_LOCK, p.open("a+b") as stream:
        if stream.tell():
            stream.seek(-1, 2)
            if stream.read(1) != b"\n":
                # 上次追加只留下半行；保留原始字节，让新成交仍可独立重放。
                record = b"\n" + record
        stream.write(record)


def _materialize(
    data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID, fills: list[dict] | None = None,
) -> dict[str, dict]:
    """订单落盘后重放持仓，最后将现金和已处理的台账长度一起提交。调用方持锁。"""
    if fills is None:
        fills = load_fills(data_dir, account_id)
    positions, cash = replay_positions(data_dir, fills, account_id)
    today = cn_today().isoformat()
    for symbol, pos in positions.items():
        pos["available_qty"] = _available_of(pos, today, symbol, data_dir)
    atomic_write_text(
        _root(data_dir, account_id) / "positions.json",
        json.dumps({"updated_at": _now_iso(), "positions": positions}, ensure_ascii=False, indent=2),
    )
    acc = _read_account(data_dir, account_id)
    if acc is not None:
        acc["cash"] = cash
        acc["receivable"] = round(sum(map(paper_etf.receivable_delta, fills)), 2)
        acc["projected_fill_bytes"] = _ledger_size(data_dir, account_id)
        save_account(data_dir, acc, account_id)
    return positions


def _complete_order(data_dir: Path, order: dict, fill: dict, account_id: str) -> None:
    order.update(status="filled", filled_at=fill["ts"], fill_price=fill["price"], fees=fill.get("fee", 0))
    save_order(data_dir, order, account_id)


def rebuild_positions(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID) -> dict[str, dict]:
    """按已入账的成交修复订单、持仓和现金，允许中断后重复执行。"""
    with PAPER_LOCK:
        fills = load_fills(data_dir, account_id)
        by_order = {f["order_id"]: f for f in fills if f.get("order_id") and f.get("kind", "fill") == "fill"}
        for path in _orders_dir(data_dir, account_id).iterdir():
            fill = by_order.get(path.stem)
            if fill is None or path.suffix != ".json":
                continue
            # 读取异常必须上抛：检查点不能越过一张尚未确认状态的成交单。
            order = json.loads(path.read_text(encoding="utf-8"))
            if order["status"] != "filled":
                _complete_order(data_dir, order, fill, account_id)
        return _materialize(data_dir, account_id, fills)


# ── 撮合 ────────────────────────────────────────────────
def _book_etf(data_dir, day, account_id, entries):
    for entry in entries:
        _append_fill(data_dir, {
            "seq": int(datetime.now().timestamp() * 1000), "ts": _now_iso(),
            "date": day, "order_id": None, "asset_type": "etf", "side": "corp_action", **entry,
        }, account_id)
    if entries:
        _materialize(data_dir, account_id)
    return len(entries)


def _etf_open(data_dir, day, account_id, symbol=None):
    """调用方持锁。登记日权益与除息日的买卖无关，包括除息日卖清的情形。"""
    fills = load_fills(data_dir, account_id)
    previous = [
        f for f in fills if f.get("asset_type") == "etf" and f["date"] < day
        and (symbol is None or f["symbol"] == symbol)
    ]
    if not previous:
        return 0
    positions, _ = replay_positions(data_dir, previous, account_id)
    held = {s: p for s, p in positions.items() if p["qty"] > 0}
    entries = paper_etf.opening_actions(data_dir, _date.fromisoformat(day), held, fills)
    return _book_etf(data_dir, day, account_id, entries)


def _fill_order(
    data_dir: Path, order: dict, raw_price: float, day: str, account_id: str = DEFAULT_ACCOUNT_ID,
    *, reference_price: float | None = None,
) -> dict | None:
    """按指定 raw 价成交一笔订单 (费用/滑点/资金与持仓校验), 返回 fill 或 None。

    调用方持锁。涨跌停按账户 queue_limit_orders 开关: 关 → expired 留痕;
    开 → 转 next_open 排队次日重试 (计顺延, 超限过期)。资金/可卖不足直接过期。
    """
    symbol, side, qty = order["symbol"], order["side"], int(order["qty"])
    asset_type = order.get("asset_type", "stock")
    if asset_type == "etf":
        _etf_open(data_dir, day, account_id, symbol)
    acc = get_account(data_dir, account_id)
    if asset_type == "etf":
        # 只在最终报价单位上舍入一次，避免 4 位小数中间价把半档以下的价格进位。
        slip = Decimal(str(acc["slippage_bps"])) / 10000
        price = tick_price(Decimal(str(raw_price)) * (1 + slip if side == "buy" else 1 - slip))
    else:
        price = apply_slippage(raw_price, side, float(acc["slippage_bps"]))

    # 涨跌停检查 (基于上一交易日 raw close; 无上日收盘则跳过检查 — 新股/数据缺失)
    # 除权日优先使用同一份行情的交易参考价。
    prev = reference_price if _valid_price(reference_price) else _prev_close(data_dir, symbol, asset_type, day)
    if asset_type == "etf" and prev is not None and not _valid_price(reference_price):
        for event in reversed(load_fills(data_dir, account_id)):
            if "qty_after" in event and event["date"] == day and event["symbol"] == symbol:
                prev = tick_price((Decimal(str(prev)) - Decimal(event["dividend_per_unit"]))
                                  / Decimal(str(event["factor"])))
                break
        else:
            # 除权日首次买入没有登记权益。因子仅换算涨跌停参考价，不改变持仓。
            factor = _factor_on(data_dir, symbol, "etf", day)
            if factor and math.isfinite(factor) and factor != 1:
                prev = tick_price(Decimal(str(prev)) / Decimal(str(factor)))
    if prev is not None:
        up, down = limit_prices(prev, symbol, asset_type, day=_date.fromisoformat(day), data_dir=data_dir)
        if side == "buy" and price >= up:
            _queue_or_expire(data_dir, order, acc, f"触及涨停 {up} 买不进 (模拟)", account_id)
            return None
        if side == "buy" and order.get("valid_before_ms") is not None and raw_price <= down:
            _expire(data_dir, order, "限时买入信号触及跌停", account_id)
            return None
        if side == "sell" and price <= down:
            _queue_or_expire(data_dir, order, acc, f"触及跌停 {down} 卖不出 (模拟)", account_id)
            return None

    stamp_tax = 0.0 if asset_type == "etf" else acc["stamp_tax_pct"]
    fee = (buy_fee(qty, price, acc["commission_pct"]) if side == "buy"
           else sell_fee(qty, price, acc["commission_pct"], stamp_tax))
    gross = qty * price
    if side == "buy":
        if gross + fee > float(acc["cash"]) + 1e-6:
            _expire(data_dir, order, f"资金不足 (需 {gross + fee:.2f}, 可用 {acc['cash']:.2f})", account_id)
            return None
        # 资金占用兜底: 只计入 created_at 早于本单的其他 pending 买入 (先到先得,
        # 早单优先成交, 晚单不占早单的额度) — 防止多张 pending 买入各自通过预检、
        # 成交时逐张扣现金而穿透。
        earlier_cash = sum(
            int(o["qty"]) * float(o["ref_price"] or 0)
            for o in load_orders(data_dir, account_id)
            if o["status"] == "pending" and o["side"] == "buy"
            and o["id"] != order["id"]
            and _order_sort_key(o) < _order_sort_key(order)
        )
        if earlier_cash and gross + fee + earlier_cash > float(acc["cash"]) + 1e-6:
            _expire(data_dir, order, f"资金被更早的待成交买入单占用 (约 {earlier_cash:.0f}, 可用 {acc['cash']:.0f})", account_id)
            return None
    if side == "sell":
        pos = load_positions(data_dir, account_id).get(symbol)
        avail = _available_of(pos, day, symbol, data_dir) if pos else 0
        if pos is None or pos["qty"] < qty or avail < qty:
            _expire(data_dir, order, f"可卖数量不足: 可卖 {avail}", account_id)
            return None
        # 超卖防护 (撮合侧兜底): 只计入 created_at 早于本单的其他 pending 卖出 —
        # 先到先得, 早单优先成交; 剩余额度不足则本单拒 (而非成交出负持仓)。
        pending_sell = sum(
            int(o["qty"]) for o in load_orders(data_dir, account_id)
            if o["status"] == "pending" and o["side"] == "sell" and o["symbol"] == symbol
            and o["id"] != order["id"]
            and _order_sort_key(o) < _order_sort_key(order)
        )
        if pending_sell + qty > avail:
            _expire(data_dir, order, f"可卖数量被更早的待成交卖出单占用: 可卖 {avail}, 先到 {pending_sell}", account_id)
            return None

    fill = {
        "seq": int(datetime.now().timestamp() * 1000),
        "ts": _now_iso(),
        "date": day,
        "order_id": order["id"],
        "symbol": symbol,
        "asset_type": asset_type,
        "side": side,
        "qty": qty,
        "price": price,
        "fee": fee,
        "kind": "fill",
    }
    if order.get("valid_before_ms") is not None or order["order_type"] == "limit":
        # 滑点前的实际撮合参考价可能与下单时的 ref_price 不同。
        fill["raw_price"] = raw_price
    _append_fill(data_dir, fill, account_id)
    _complete_order(data_dir, order, fill, account_id)
    _materialize(data_dir, account_id)

    # 成交落告警记录 (监控中心触发历史可见; source=paper 走前端通用渲染)
    try:
        label = "模拟盘" if account_id == DEFAULT_ACCOUNT_ID else f"模拟盘[{acc.get('name') or account_id}]"
        from app.services import alert_store
        alert_store.append_many(data_dir, [{
            "ts": int(datetime.now().timestamp() * 1000),
            "source": "paper",
            "type": "paper_fill",
            "rule_id": None,
            "rule_name": "",
            "strategy_id": None,
            "symbol": symbol,
            "name": "",
            "message": f"{label}{'买入' if side == 'buy' else '卖出'} {symbol} {qty}股 @ {price:.3f} (费 {fee:.2f})",
            "price": price,
            "change_pct": 0,
            "signals": [],
            "severity": "info",
            "conditions": [],
            "logic": "and",
        }])
    except Exception as e:
        logger.warning("paper 成交告警落盘失败 (不影响账务): %s", e)

    logger.info("paper filled: %s %s %d x %.3f fee %.2f", side, symbol, qty, price, fee)
    return fill


def _expire(data_dir: Path, order: dict, reason: str, account_id: str = DEFAULT_ACCOUNT_ID) -> None:
    """拒单置 expired 并立即落盘 (撮合拒绝必须留痕, 不允许静默丢弃)。"""
    order["status"] = "expired"
    order["reason"] = reason
    save_order(data_dir, order, account_id)


def _queue_or_expire(data_dir: Path, order: dict, acc: dict, reason: str, account_id: str = DEFAULT_ACCOUNT_ID) -> None:
    """涨跌停拒单处理: 排队开启 → 转 next_open 次日重试 (计顺延, 超限过期); 关 → 过期。"""
    postponed = int(order.get("postponed", 0))
    if (acc.get("queue_limit_orders") and order.get("valid_before_ms") is None
            and order["order_type"] != "limit"):
        if postponed < MAX_POSTPONE_DAYS:
            order["order_type"] = "next_open"
            order["postponed"] = postponed + 1
            order["reason"] = f"{reason}; 排队次日重试 ({postponed + 1}/{MAX_POSTPONE_DAYS})"
            # 排队时刻: 盘中排队的单不能按当日 (排队之前已打印的) 开盘价成交
            order["queued_at"] = _now_iso()
            save_order(data_dir, order, account_id)
            return
        reason = f"{reason}; 排队 {MAX_POSTPONE_DAYS} 日未成交, 过期"
    _expire(data_dir, order, reason, account_id)


def day_fill_events(data_dir: Path, day: str, account_id: str = DEFAULT_ACCOUNT_ID) -> list[dict]:
    """指定交易日的全部成交 → 推送事件。

    盘后结算路径 (daily_pipeline paper_settle) 用它把结算成交留痕到告警中心;
    盘中即时成交走 evaluate_intraday 返回值, 不经过本函数。
    """
    return [
        _fill_event(f, account_id)
        for f in load_fills(data_dir, account_id)
        if f.get("date") == day and f.get("kind") == "fill"
    ]


def _fill_event(fill: dict, account_id: str) -> dict:
    """成交台账行 → 推送事件。字段对齐监控告警 (AlertEvent), 供 SSE toast /
    语音播报 / 系统通知 / alert_store 留痕 / Webhook 复用, 前端无需新管道。
    ts 用 fill.seq (毫秒), 与 alert_store 的 ts 口径一致; 文案用中文可读措辞。
    """
    side_label = "买入" if fill["side"] == "buy" else "卖出"
    return {
        "source": "paper",
        "type": "fill",
        "severity": "info",
        "ts": int(fill["seq"]),
        "symbol": fill["symbol"],
        "side": fill["side"],
        "qty": fill["qty"],
        "price": fill["price"],
        "account_id": account_id,
        "message": f"模拟盘{side_label}成交 {fill['qty']}{'份' if fill.get('asset_type') == 'etf' else '股'} @ {fill['price']:.{3 if fill.get('asset_type') == 'etf' else 2}f}",
    }


def expire_day_limits(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID) -> None:
    """停机错过结算时，释放上一交易日限价单占用的可卖数量。"""
    with PAPER_LOCK:
        today = cn_today().isoformat()
        for order in load_orders(data_dir, account_id):
            if (order["status"] == "pending" and order["order_type"] == "limit"
                    and order["created_at"][:10] < today):
                _expire(data_dir, order, "当日限价委托已过期", account_id)


def _limit_sell_price(order: dict, last: float, bar: dict | None) -> float | None:
    """只触及限价不能推定排队成交。盘中补挂不回看开盘和日内最高价。"""
    limit = order["limit_price"]
    placed = datetime.fromisoformat(order["created_at"]).astimezone(CN_TZ)
    if bar and placed.time() < _time(9, 25):
        if _valid_price(bar.get("open")) and round(bar["open"], 2) > limit:
            return float(bar["open"])
        if _valid_price(bar.get("high")):
            last = max(last, bar["high"])
    return limit if round(last, 2) > limit else None


def evaluate_intraday(
    data_dir: Path, snapshot: dict[str, float], account_id: str = DEFAULT_ACCOUNT_ID,
    *, reference_prices: dict[str, float] | None = None, quote_times: dict[str, int] | None = None,
    stock_bars: pl.DataFrame | None = None,
) -> list[dict]:
    """盘中钩子: 用最新快照撮合即时单与当日限价卖单。返回本次成交事件列表。

    snapshot: {symbol: raw 最新价} (来自 enriched raw_close)。stock_bars 为同轮未复权股票行情。
    调用方 (quote_service) 已保证交易时段。无快照的挂单保留到下一轮。
    事件由调用方广播 (SSE/语音/系统通知/留痕/Webhook), 域模块只产出不投递。
    """
    events: list[dict] = []
    with PAPER_LOCK:
        today = cn_today().isoformat()
        key = data_dir, account_id
        if quote_times and _ETF_OPEN_CHECKED.get(key) != today:
            try:
                _etf_open(data_dir, today, account_id)
            except ValueError as exc:
                logger.warning("模拟盘 %s 开盘权益待核实 %s", account_id, exc)
            _ETF_OPEN_CHECKED[key] = today
        pending_orders = sorted(
            (o for o in load_orders(data_dir, account_id)
             if o["status"] == "pending" and o["order_type"] in ("market", "limit")),
            key=_order_sort_key,
        )
        for order in pending_orders:
            stamp = (quote_times or {}).get(order["symbol"])
            if order["order_type"] == "limit":
                if order["created_at"][:10] < today:
                    _expire(data_dir, order, "当日限价委托已过期", account_id)
                    continue
                now = cn_now()
                if (not isinstance(stamp, int) or not 0 <= int(now.timestamp() * 1000) - stamp <= 90_000
                        or stamp < now.replace(hour=9, minute=25, second=0, microsecond=0).timestamp() * 1000):
                    continue
            deadline = order.get("valid_before_ms")
            if deadline is not None:
                now_ms = int(cn_now().timestamp() * 1000)
                if now_ms >= deadline:
                    _expire(data_dir, order, "即时单信号有效期已过", account_id)
                    continue
                if not isinstance(stamp, int) or stamp > now_ms:
                    continue
            if stamp is not None and stamp < int(datetime.fromisoformat(order["created_at"]).timestamp() * 1000):
                continue  # 下单前已经发生的行情不能回填成交
            price = snapshot.get(order["symbol"])
            if price is None or not math.isfinite(price) or price <= 0:
                continue  # 无快照顺延
            if order["order_type"] == "limit":
                bar = None
                if stock_bars is not None and {"symbol", "quote_ts", "open", "high"} <= set(stock_bars.columns):
                    rows = stock_bars.filter(
                        pl.col("symbol") == order["symbol"], pl.col("quote_ts") == stamp,
                    )
                    if rows.height == 1:
                        bar = rows.row(0, named=True)
                price = _limit_sell_price(order, price, bar)
                if price is None:
                    continue
            try:
                fill = _fill_order(data_dir, order, float(price), today, account_id,
                                   reference_price=(reference_prices or {}).get(order["symbol"]))
            except ValueError as exc:
                if order.get("asset_type") != "etf":
                    raise
                logger.warning("模拟盘 %s 暂停撮合 %s，%s", account_id, order["symbol"], exc)
                continue
            if fill is not None:
                events.append(_fill_event(fill, account_id))
    return events


# ── 行情读取 (结算用, 与账户无关) ───────────────────────
def _valid_price(value: float | None) -> bool:
    return isinstance(value, (float, int)) and math.isfinite(value) and value > 0


def _daily_path(data_dir: Path, asset_type: str) -> Path:
    sub = "kline_etf_daily" if asset_type == "etf" else "kline_daily"
    return data_dir / sub


def read_daily_bar(
    data_dir: Path, symbol: str, asset_type: str, day: str, *, include_high: bool = False,
) -> dict | None:
    """读某标的当日未复权开收盘价，限价委托按需取最高价。无数据返回 None。"""
    target = _date.fromisoformat(day)
    try:
        bars = _daily_quotes(_daily_path(data_dir, asset_type), {symbol}, start=target, end=target)
        if bars is None:
            return None
        df = bars.select(["open", "close", "high"] if include_high else ["open", "close"]).collect()
    except (OSError, pl.exceptions.PolarsError, ValueError) as e:
        logger.warning("paper read_daily_bar failed %s %s: %s", symbol, day, e)
        return None
    if df.is_empty() or not _valid_price(df["open"][0]):
        return None
    return df.row(0, named=True)


def _prev_close(data_dir: Path, symbol: str, asset_type: str, day: str) -> float | None:
    """day 之前最近一个有效的交易日 raw close，不含当日。"""
    before = _date.fromisoformat(day) - timedelta(days=1)
    return latest_close_prices(data_dir, {symbol: asset_type}, as_of=before).get(symbol)


def _index_close(data_dir: Path, day: str) -> float | None:
    """沪深300 当日 raw close (基准对比); 指数日K缺失返回 None。"""
    target = _date.fromisoformat(day)
    try:
        query = _daily_quotes(data_dir / "kline_index_daily", {"000300.SH"}, start=target, end=target)
        if query is None:
            return None
        df = query.select("close").collect()
    except (OSError, pl.exceptions.PolarsError, ValueError) as e:
        logger.warning("paper index close read failed: %s", e)
        return None
    return None if df.is_empty() else float(df["close"][0])


def _factor_on(data_dir: Path, symbol: str, asset_type: str, day: str) -> float | None:
    """symbol 在 day 的除权因子 (无因子文件/无当日事件返回 None)。"""
    sub = "adj_factor_etf" if asset_type == "etf" else "adj_factor"
    p = data_dir / sub / "all.parquet"
    if not p.exists():
        return None
    try:
        df = (
            pl.scan_parquet(p.as_posix(), glob=False)
            .filter((pl.col("symbol") == symbol) & (pl.col("trade_date") == _date.fromisoformat(day)))
            .select("ex_factor")
            .collect()
        )
    except Exception as e:
        logger.warning("paper factor read failed %s: %s", symbol, e)
        return None
    if df.is_empty() or df["ex_factor"][0] is None:
        return None
    f = float(df["ex_factor"][0])
    return f if f > 0 else None


# ── 盘后结算 ────────────────────────────────────────────
def _placed_after_price_time(order: dict, day: str) -> bool:
    """订单 (盘中排队的按排队时刻) 是否晚于 day 结算价格的打印时刻。

    next_open 用当日 09:30 开盘价, close / market 兜底用当日 15:00 收盘价。下单或
    排队发生在同一交易日该时刻之后, 说明这个价格在下单时已经打印过, 按它成交等于
    拿已知价格回填 (次日开盘单的口径是次一交易日 raw_open), 应留到下一交易日结算。
    更早日期的订单不受影响; 时间戳缺失或无法解析时不拦截 (沿用原行为)。
    """
    stamp = order.get("queued_at") or order.get("created_at")
    try:
        ts = datetime.fromisoformat(str(stamp))
    except (TypeError, ValueError):
        return False
    if ts.tzinfo is not None:
        ts = ts.astimezone(CN_TZ)
    if ts.date().isoformat() != day:
        return False
    price_time = _SESSION_OPEN if order.get("order_type") == "next_open" else _SESSION_CLOSE
    return ts.time() >= price_time


def _closed(day: _date) -> bool:
    return day.weekday() >= 5 or day in announced_weekday_closures()


def settle_day(data_dir: Path, day: str, account_id: str = DEFAULT_ACCOUNT_ID) -> dict:
    """盘后管道阶段: ETF 权益登记 → 撮合顺延单 → 股票除权与红利到账 → 定版净值。

    当日限价单按可用成交区间核对，到期按委托指令退出或失效。
    close 单用 raw_close; next_open 单用 raw_open; 仍 pending 的
    market 单 (当日无快照) 也按 raw_close 兜底成交 — 避免停牌外无限顺延。
    当日开盘后才下 / 排队的 next_open 单, 以及收盘后才下的 close / market 单,
    当日不成交也不计顺延, 留到下一交易日 (见 _placed_after_price_time)。
    """
    summary = {"filled": 0, "expired": 0, "corp_actions": 0, "nav": None, "account": account_id}
    if _closed(_date.fromisoformat(day)):
        return summary
    with PAPER_LOCK:
        acc = get_account(data_dir, account_id)
        if acc is None:
            return summary
        summary["corp_actions"] += _etf_open(data_dir, day, account_id)
        pending_orders = sorted(
            (o for o in load_orders(data_dir, account_id) if o["status"] == "pending"),
            key=_order_sort_key,
        )
        for order in pending_orders:
            if _placed_after_price_time(order, day):
                continue  # 当日已无法成交，即使缺行情也不计顺延
            if order.get("valid_before_ms") is not None:
                _expire(data_dir, order, "即时单信号有效期已过", account_id)
                summary["expired"] += 1
                continue
            is_limit = order["order_type"] == "limit"
            if is_limit:
                if order["created_at"][:10] > day:
                    continue
                bar = (read_daily_bar(data_dir, order["symbol"], "stock", day, include_high=True)
                       if order["created_at"][:10] == day else None)
            else:
                bar = read_daily_bar(data_dir, order["symbol"], order.get("asset_type", "stock"), day)
            if bar is None:
                if is_limit:
                    _expire(data_dir, order, "当日限价委托无有效行情或已过期", account_id)
                    summary["expired"] += 1
                    continue
                if order.get("missing_price_day") == day:
                    continue
                order["missing_price_day"] = day
                order["postponed"] = int(order.get("postponed", 0)) + 1
                if order["postponed"] > MAX_POSTPONE_DAYS:
                    order["status"] = "expired"
                    order["reason"] = f"连续 {MAX_POSTPONE_DAYS} 个交易日无行情, 自动过期"
                    save_order(data_dir, order, account_id)
                    summary["expired"] += 1
                else:
                    save_order(data_dir, order, account_id)
                continue
            if is_limit:
                raw = _limit_sell_price(order, bar["close"], bar)
                if raw is None:
                    if not order["close_if_unfilled"]:
                        _expire(data_dir, order, "当日未穿过限价", account_id)
                        summary["expired"] += 1
                        continue
                    raw = bar["close"]
            else:
                raw = bar["open"] if order["order_type"] == "next_open" else bar["close"]
            before = order["status"]
            if _fill_order(data_dir, order, raw, day, account_id) is not None:
                summary["filled"] += 1
            elif before == "pending" and order["status"] == "expired":
                summary["expired"] += 1

        # 除权调整 (仅持仓标的; 幂等: 同一 symbol 同日只应用一次 — 重跑结算不二次乘因子)
        positions = load_positions(data_dir, account_id)
        applied = {
            (f["symbol"], f["date"])
            for f in load_fills(data_dir, account_id)
            if f.get("kind") == "corp_action"
        }
        for symbol, pos in positions.items():
            if pos["qty"] <= 0 or pos.get("asset_type") == "etf":
                continue
            factor = _factor_on(data_dir, symbol, pos.get("asset_type", "stock"), day)
            if factor is None or factor == 1.0 or (symbol, day) in applied:
                continue
            before_qty, before_cost = pos["qty"], pos["avg_cost"]
            _append_fill(data_dir, {
                "seq": int(datetime.now().timestamp() * 1000),
                "ts": _now_iso(),
                "date": day,
                "order_id": None,
                "symbol": symbol,
                "asset_type": pos.get("asset_type", "stock"),
                "side": "corp_action",
                "kind": "corp_action",
                "factor": factor,
                "qty_before": before_qty,
                "cost_before": before_cost,
            }, account_id)
            summary["corp_actions"] += 1
        if summary["corp_actions"]:
            _materialize(data_dir, account_id)
        payments = list(paper_etf.payments(load_fills(data_dir, account_id), day))
        _book_etf(data_dir, day, account_id, payments)

        # 定版净值 (幂等: 重写当日行); 顺带记录沪深300 收盘作基准对比
        nav = daily_nav(data_dir, day, account_id=account_id)
        if nav is not None:
            benchmark = _index_close(data_dir, day)
            if benchmark is not None:
                nav["benchmark_close"] = benchmark
            _write_nav_line(data_dir, day, nav, account_id)
            summary["nav"] = nav
    return summary


# ── 净值与总览 ──────────────────────────────────────────
def _daily_quotes(
    base: Path, symbols: set[str] | None, *, start: _date, end: _date,
) -> pl.LazyFrame | None:
    """按标的与日期投影未复权日线，排除无效价格和未收盘快照。"""
    from app.repository.daily_mixin import DailyQueryMixin

    if not base.exists():
        return None
    files = DailyQueryMixin._date_partition_files(base, start, end)
    if files == []:
        return None
    query = scan_daily_parquet(files or parquet_glob(base), glob=files is None)
    if symbols is not None:
        query = query.filter(pl.col("symbol").is_in(sorted(symbols)))
    # quote_ts 为空是批量历史数据。实时分区只有收盘后的快照能用于结算。
    ts = pl.from_epoch(pl.col("quote_ts"), time_unit="ms").dt.replace_time_zone("UTC").dt.convert_time_zone("Asia/Shanghai")
    return query.filter(
        pl.col("date").is_between(start, end),
        pl.col("date").dt.weekday() <= 5,
        ~pl.col("date").is_in(sorted(announced_weekday_closures())),
        pl.col("close").is_finite() & (pl.col("close") > 0),
        pl.col("quote_ts").is_null() | ((ts.dt.date() == pl.col("date")) & (ts.dt.time() >= _SESSION_CLOSE)),
    )


def has_settlement_prices(data_dir: Path, day: _date) -> bool:
    """当日至少有一条收盘行情才启动结算，兼容只同步 ETF 的配置。"""
    if _closed(day):
        return False
    for kind in ("stock", "etf"):
        query = _daily_quotes(_daily_path(data_dir, kind), None, start=day, end=day)
        if query is not None and not query.select("close").limit(1).collect().is_empty():
            return True
    return False


def latest_close_prices(
    data_dir: Path,
    symbols: list[tuple[str, str]] | dict[str, str],
    *,
    as_of: _date | None = None,
    dates: dict[str, str] | None = None,
) -> dict[str, float]:
    """每类资产批量读取截至指定日期的最近有效收盘价。"""
    by_asset: dict[str, set[str]] = {}
    for sym, asset_type in dict(symbols).items():
        if sym:
            by_asset.setdefault(asset_type or "stock", set()).add(sym)
    out: dict[str, float] = {}
    end = as_of or cn_today()
    recent = end - timedelta(days=7)
    for asset_type, syms in by_asset.items():
        # 先只扫最近一周的分区，长期停牌或长假时再为缺价标的查更早的收盘价。
        for start, until in ((recent, end), (_date.min, recent - timedelta(days=1))):
            missing = syms - out.keys()
            if not missing:
                break
            try:
                query = _daily_quotes(_daily_path(data_dir, asset_type), missing, start=start, end=until)
                if query is None:
                    continue
                df = query.select("date", "symbol", "close").sort("date").group_by("symbol").last().collect()
            except (OSError, pl.exceptions.PolarsError, ValueError) as e:
                logger.warning("paper latest_close_prices failed (%s): %s", asset_type, e)
                continue
            for row in df.iter_rows(named=True):
                out[row["symbol"]] = float(row["close"])
                if dates is not None:
                    dates[row["symbol"]] = row["date"].isoformat()
    return out


def account_closes(
    data_dir: Path, account_id: str, prices: dict[str, float], dates: dict[str, str], *, day: str | None = None,
) -> dict[str, float]:
    """已除权的股数不能乘除权前原价。过滤副本，避免影响其他账户的报价。"""
    day = day or cn_today().isoformat()
    if not any(d < day for d in dates.values()):
        return prices
    invalid = {
        f["symbol"] for f in load_fills(data_dir, account_id)
        if f.get("kind") == "corp_action" and dates.get(f["symbol"], day) < f["date"] <= day
    }
    return {s: v for s, v in prices.items() if s not in invalid} if invalid else prices


def _nav_point(day: str, cash: float, positions: dict, prices: dict, price_dates: dict,
               receivable: float = 0) -> dict:
    mv = 0.0
    estimates = []
    at_cost = []
    for symbol, pos in positions.items():
        if pos["qty"] <= 0:
            continue
        if symbol not in prices:
            at_cost.append(symbol)
        elif price_dates.get(symbol) != day:
            estimates.append(symbol)
        mv += pos["qty"] * prices.get(symbol, pos["avg_cost"])
    cash, mv = round(cash, 2), round(mv, 2)
    row = {"date": day, "cash": cash, "mv": mv, "nav": round(cash + mv + receivable, 2)}
    if round(receivable, 2):
        row["receivable"] = round(receivable, 2)
    if estimates:
        row["estimated_symbols"] = estimates
    if at_cost:
        row["cost_symbols"] = at_cost
    return row


def daily_nav(
    data_dir: Path,
    day: str,
    price_map: dict[str, float] | None = None,
    account_id: str = DEFAULT_ACCOUNT_ID,
) -> dict | None:
    """当日缺价沿用此前最近有效收盘价，完全无报价才按成本估算并标注。"""
    acc = get_account(data_dir, account_id)
    if acc is None:
        return None
    positions = load_positions(data_dir, account_id)
    held = {s: p.get("asset_type", "stock") for s, p in positions.items() if p["qty"] > 0}
    prices = {s: v for s, v in (price_map or {}).items() if _valid_price(v)}
    dates = dict.fromkeys(prices, day)
    missing = {s: kind for s, kind in held.items() if s not in prices}
    prices.update(latest_close_prices(data_dir, missing, as_of=_date.fromisoformat(day), dates=dates))
    prices = account_closes(data_dir, account_id, prices, dates, day=day)
    return _nav_point(day, float(acc["cash"]), positions, prices, dates, acc.get("receivable", 0))


def _write_nav_line(data_dir: Path, day: str, nav: dict, account_id: str = DEFAULT_ACCOUNT_ID) -> None:
    p = _nav_dir(data_dir, account_id) / "daily.jsonl"
    lines: list[str] = []
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                if json.loads(line).get("date") != day:
                    lines.append(line)
            except Exception:
                continue
    lines.append(json.dumps(nav, ensure_ascii=False))
    lines.sort(key=lambda s: json.loads(s)["date"])
    atomic_write_text(p, "\n".join(lines) + "\n")


def load_nav(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID) -> list[dict]:
    """旧版手动同步曾在休市日生成按成本估值的净值，不参与展示、统计或跟单。"""
    p = _nav_dir(data_dir, account_id) / "daily.jsonl"
    if not p.exists():
        return []
    by_day: dict[str, dict] = {}
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
            day = _date.fromisoformat(row["date"])
            if not _closed(day) and math.isfinite(row["nav"]) and row["nav"] >= 0:
                by_day[day.isoformat()] = row
        except (KeyError, ValueError, TypeError):
            continue
    return [by_day[d] for d in sorted(by_day)]


def nav_histories(data_dir: Path, account_ids: list[str]) -> dict[str, list[dict]]:
    """只读对账。限定在已有结算区间，各资产批量取一次行情，不改台账或历史文件。"""
    histories = {aid: load_nav(data_dir, aid) for aid in account_ids}
    nonempty = [rows for rows in histories.values() if rows]
    if not nonempty:
        return histories
    start = min(rows[0]["date"] for rows in nonempty)
    end = max(rows[-1]["date"] for rows in nonempty)
    ledgers = {aid: load_fills(data_dir, aid) for aid, rows in histories.items() if rows}
    symbols: dict[str, set[str]] = {"index": {"000300.SH"}}
    for fills in ledgers.values():
        for f in fills:
            if f["date"] <= end and f.get("side") == "buy":
                symbols.setdefault(f.get("asset_type", "stock"), set()).add(f["symbol"])

    closes: dict[str, dict[str, float]] = {}
    benchmark: dict[str, float] = {}
    for kind, syms in symbols.items():
        base = data_dir / "kline_index_daily" if kind == "index" else _daily_path(data_dir, kind)
        try:
            query = _daily_quotes(base, syms, start=_date.fromisoformat(start), end=_date.fromisoformat(end))
            if query is None:
                continue
            for day, symbol, close in query.select("date", "symbol", "close").collect().iter_rows():
                if kind == "index":
                    benchmark[day.isoformat()] = close
                else:
                    closes.setdefault(day.isoformat(), {})[symbol] = close
        except (OSError, pl.exceptions.PolarsError, ValueError) as e:
            logger.warning("paper 对账缺少 %s 日线，保留原结算记录: %s", kind, e)

    for aid, fills in ledgers.items():
        rows = histories[aid]
        for row in rows:
            if row["date"] in benchmark:
                row["benchmark_close"] = benchmark[row["date"]]
            elif not _valid_price(row.get("benchmark_close")):
                row.pop("benchmark_close", None)
        acc = _read_account(data_dir, aid)
        if acc and fills:
            histories[aid] = _reconcile_nav(rows, fills, float(acc["initial_cash"]), closes, benchmark)
    return histories


def _reconcile_nav(rows: list[dict], fills: list[dict], cash: float,
                   closes: dict[str, dict[str, float]], benchmark: dict[str, float]) -> list[dict]:
    """只使用当日及以前成交。老台账不完整时不能用推算结果覆盖已有结算。"""
    recorded = {r["date"]: r for r in rows}
    fills = sorted(fills, key=lambda f: f["date"])
    traded = {f["symbol"] for f in fills if f.get("side") == "buy"}
    quotes = {d: {s: v for s, v in daily.items() if s in traded} for d, daily in closes.items()
              if not traded.isdisjoint(daily)}
    dates = sorted(recorded.keys() | benchmark.keys() | quotes.keys())
    positions: dict[str, dict] = {}
    prices: dict[str, float] = {}
    price_dates: dict[str, str] = {}
    result = []
    receivable = 0.0
    i = 0
    for day in dates:
        if day < rows[0]["date"] or day > rows[-1]["date"]:
            continue
        first = i
        while i < len(fills) and fills[i]["date"] <= day:
            receivable += paper_etf.receivable_delta(fills[i])
            if fills[i].get("kind") == "corp_action":
                # 不拿除权前的原价给除权后的股数估值。
                prices.pop(fills[i]["symbol"], None)
            i += 1
        cash = _apply_fills(positions, cash, fills[first:i])
        old = recorded.get(day)
        if old and (not isinstance(old.get("cash"), (int, float)) or old["cash"] != round(cash, 2)):
            return rows
        today = quotes.get(day, {})
        prices.update(today)
        price_dates.update(dict.fromkeys(today, day))
        point = _nav_point(day, cash, positions, prices, price_dates, receivable)
        if point.get("cost_symbols"):
            if old:
                result.append(old)
            continue
        if old is None or point["nav"] != old["nav"]:
            point["reconstructed"] = True
        if day in benchmark:
            point["benchmark_close"] = benchmark[day]
        elif old and "benchmark_close" in old:
            point["benchmark_close"] = old["benchmark_close"]
        result.append(point)
    return result


def portfolio_totals(acc: dict, positions: dict, prices: dict[str, float]) -> dict:
    """榜单与详情共享估值公式，汇总时无需加载每个账户的挂单。"""
    cash = round(float(acc["cash"]), 2)
    mv = round(sum(
        p["qty"] * (prices[s] if _valid_price(prices.get(s)) else p["avg_cost"])
        for s, p in positions.items() if p["qty"] > 0
    ), 2)
    receivable = acc.get("receivable", 0)
    total = round(cash + mv + receivable, 2)
    return {"cash": cash, "market_value": mv, "total": total, "total_pnl": round(total - acc["initial_cash"], 2),
            **({"receivable": receivable} if receivable else {})}


def overview(
    data_dir: Path,
    price_map: dict[str, float] | None = None,
    account_id: str = DEFAULT_ACCOUNT_ID,
    *,
    estimating: bool | None = None,
) -> dict:
    """总览: 现金 + 持仓市值 + 估算/定版净值。"""
    acc = get_account(data_dir, account_id)
    if acc is None:
        return {"initialized": False}
    positions = load_positions(data_dir, account_id)
    today = cn_today().isoformat()
    holdings = []
    # 已实现按 FIFO 配对，未实现也用同一组剩余批次的总成本，避免每股先舍入。
    _, open_lots = _fifo(load_fills(data_dir, account_id))
    pending: dict[str, int] = {}
    for order in load_orders(data_dir, account_id):
        if order["status"] == "pending" and order["side"] == "sell":
            sym = order["symbol"]
            pending[sym] = pending.get(sym, 0) + int(order["qty"])
    for symbol, pos in sorted(positions.items()):
        if pos["qty"] <= 0:
            continue
        price = (price_map or {}).get(symbol)
        last = price if _valid_price(price) else pos["avg_cost"]
        lots = open_lots.get(symbol, [])
        cost = pos["qty"] * pos["avg_cost"]
        if math.isclose(sum(lot["qty"] for lot in lots), pos["qty"], abs_tol=1e-6):
            cost = sum(lot["cost"] for lot in lots)
        value = pos["qty"] * last
        income = sum(lot.get("income", 0) for lot in lots)
        holdings.append({
            "symbol": symbol,
            "asset_type": pos.get("asset_type", "stock"),
            "qty": pos["qty"],
            "avg_cost": round(cost / pos["qty"], 6),
            "last_price": round(last, 4),
            "at_cost": not _valid_price(price),
            "market_value": round(value, 2),
            "pnl": round(value + income - cost, 2),
            "pnl_pct": round(((value + income) / cost - 1) * 100, 2) if cost else 0.0,
            "sell_lag_sessions": _sell_lag(pos, symbol, today, data_dir),
            "available_qty": max(0, _available_of(pos, today, symbol, data_dir) - pending.get(symbol, 0)),
        })
    return {
        "initialized": True,
        "account_id": account_id,
        "account_name": acc.get("name", account_id),
        "status": acc["status"],
        "queue_limit_orders": bool(acc.get("queue_limit_orders")),
        **portfolio_totals(acc, positions, price_map or {}),
        "initial_cash": float(acc["initial_cash"]),
        "estimating": (price_map is not None) if estimating is None else bool(estimating),
        "holdings": holdings,
    }


# ── 回合统计 (FIFO) ─────────────────────────────────────
def round_trips(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID) -> list[dict]:
    """FIFO 配对的开→平回合: 入场价含买入费, 出场净额扣卖出费。"""
    return _fifo(load_fills(data_dir, account_id))[0]


def _fifo(fills: list[dict]) -> tuple[list[dict], dict[str, list[dict]]]:
    lots: dict[str, list[dict]] = {}
    rounds: list[dict] = []
    # 盘后才同步到的现金分红也归除息日开盘前的持有人，不能分给当日新买的批次。
    if any(f.get("dividend") for f in fills):
        fills = sorted(fills, key=lambda f: (f["date"], "qty_after" not in f))
    for f in fills:
        symbol = f["symbol"]
        if f.get("kind") == "corp_action":
            if "qty_after" in f:
                paper_etf.apportion(lots.get(symbol, []), f)
                continue
            # 除权改变剩余批次股数，已付总成本不变，与持仓重放一致。
            for lot in lots.get(symbol, []):
                lot["qty"] = round(lot["qty"] * float(f["factor"]), 6)
            continue
        if f.get("kind", "fill") != "fill":
            continue
        if f["side"] == "buy":
            lots.setdefault(symbol, []).append({
                "date": f["date"], "qty": int(f["qty"]),
                "cost": float(f["price"]) * int(f["qty"]) + float(f.get("fee", 0)),
            })
            continue
        remain = int(f["qty"])
        proceeds = round(float(f["price"]) * remain - float(f.get("fee", 0)), 2)
        pool = lots.get(symbol, [])
        while remain > 0 and pool:
            lot = pool[0]
            take = min(lot["qty"], remain)
            # 一笔卖单可跨若干批次。按分分配成本和净卖款，尾差留给剩余股数。
            cost_part = round(lot["cost"] * take / lot["qty"], 2)
            paid = round(proceeds * take / remain, 2)
            income = round(lot.get("income", 0) * take / lot["qty"], 2)
            pnl = paid + income - cost_part
            rounds.append({
                "symbol": symbol,
                "open_date": lot["date"],
                "close_date": f["date"],
                "qty": take,
                "pnl": round(pnl, 2),
                "pnl_pct": round(pnl / cost_part * 100, 2) if cost_part else 0.0,
                "holding_days": _days_between(lot["date"], f["date"]),
            })
            lot["qty"] -= take
            lot["cost"] = round(lot["cost"] - cost_part, 2)
            if income:
                lot["income"] = round(lot["income"] - income, 2)
            proceeds = round(proceeds - paid, 2)
            if lot["qty"] <= 0:
                pool.pop(0)
            remain -= take
    return rounds, lots


def max_drawdown(nav_values: list[float]) -> float | None:
    """定版净值序列的最大回撤 (0~1 小数; 空序列返回 None, 单点为 0)。"""
    peak: float | None = None
    mdd: float | None = None
    for v in nav_values:
        if v < 0 or not math.isfinite(v) or (peak is None and v == 0):
            continue
        peak = v if peak is None else max(peak, v)
        dd = (peak - v) / peak
        mdd = dd if mdd is None else max(mdd, dd)
    return mdd


def stats(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID, *, nav_rows: list[dict] | None = None) -> dict:
    """回合汇总: 胜率/盈亏比/平均持有天数/已实现盈亏/最大回撤(定版净值)。"""
    rounds = round_trips(data_dir, account_id)
    wins = [r for r in rounds if r["pnl"] > 0]
    losses = [r for r in rounds if r["pnl"] < 0]
    avg_win = sum(r["pnl"] for r in wins) / len(wins) if wins else 0.0
    avg_loss = abs(sum(r["pnl"] for r in losses) / len(losses)) if losses else 0.0
    if nav_rows is None:
        nav_rows = nav_histories(data_dir, [account_id])[account_id]
    mdd = max_drawdown([n["nav"] for n in nav_rows])
    return {
        "rounds": len(rounds),
        "win_rate": round(len(wins) / len(rounds) * 100, 2) if rounds else 0.0,
        "profit_loss_ratio": round(avg_win / avg_loss, 2) if avg_loss else None,
        "avg_holding_days": round(sum(r["holding_days"] for r in rounds) / len(rounds), 1) if rounds else 0.0,
        "realized_pnl": round(sum(r["pnl"] for r in rounds), 2),
        "max_drawdown": round(mdd * 100, 2) if mdd is not None else None,
    }


def _days_between(d1: str, d2: str) -> int:
    try:
        return (_date.fromisoformat(d2) - _date.fromisoformat(d1)).days
    except Exception:
        return 0
