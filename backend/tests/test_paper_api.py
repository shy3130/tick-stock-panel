"""虚拟账户 API 契约测试 — 成功/无数据/错误响应 (per CONTRIBUTING API 契约矩阵)。

镜像 test_alerts_query_bounds.py: 只挂本路由的裸 FastAPI app, 不经过主应用
全局中间件 (访问密码门是部署层关注点, 不属于本契约)。
"""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.paper import router
from app.market_time import CN_TZ
from app.strategy import paper


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.state.repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        resolve_asset_type=lambda s: "etf" if s.split(".")[0].startswith(("51", "56", "58", "15")) else "stock",
    )
    return TestClient(app)


def test_overview_before_init(client: TestClient):
    r = client.get("/api/paper/overview")
    assert r.status_code == 200
    assert r.json() == {"initialized": False, "account_id": "default"}


def test_multi_account_isolation_and_settings(client: TestClient):
    """双账户隔离: 订单/概览互不可见; settings 端点切换涨跌停排队。"""
    client.post("/api/paper/account", json={"initial_cash": 1000000})  # default
    r = client.post("/api/paper/account", json={"initial_cash": 500000, "account_id": "acc_a", "name": "策略A"})
    assert r.status_code == 200 and r.json()["account"]["name"] == "策略A"

    # 账户列表
    ids = {a["id"] for a in client.get("/api/paper/accounts").json()["accounts"]}
    assert ids == {"default", "acc_a"}

    # 订单隔离: 同一笔下单只出现在对应账户
    assert client.post("/api/paper/orders?account=acc_a", json={"symbol": "600519.SH", "side": "buy", "qty": 100, "ref_price": 1500.0}).status_code == 200
    assert len(client.get("/api/paper/orders?account=acc_a").json()["orders"]) == 1
    assert len(client.get("/api/paper/orders").json()["orders"]) == 0

    # 概览隔离: acc_a 有 pending 单不影响 default 的现金展示
    assert client.get("/api/paper/overview?account=acc_a").json()["initial_cash"] == 500000
    assert client.get("/api/paper/overview").json()["initial_cash"] == 1000000

    # settings: 开启涨跌停排队 → 账户字段更新
    r = client.post("/api/paper/settings?account=acc_a", json={"queue_limit_orders": True})
    assert r.status_code == 200 and r.json()["account"]["queue_limit_orders"] is True
    assert client.get("/api/paper/overview?account=acc_a").json()["queue_limit_orders"] is True
    assert client.get("/api/paper/overview").json()["queue_limit_orders"] is False

    # 非法账户 id → 400 (路径穿越防护)
    assert client.get("/api/paper/overview?account=../x").status_code == 400


def test_account_create_idempotent(client: TestClient):
    r1 = client.post("/api/paper/account", json={"initial_cash": 500000})
    assert r1.status_code == 200
    r2 = client.post("/api/paper/account", json={"initial_cash": 900000})
    assert r2.status_code == 200
    assert r2.json()["account"]["cash"] == 500000  # 幂等: 不覆盖


def test_account_rejects_non_positive_cash(client: TestClient):
    assert client.post("/api/paper/account", json={"initial_cash": 0}).status_code == 400
    assert client.post("/api/paper/account", json={"initial_cash": -1}).status_code == 400


def test_order_create_list_cancel_flow(client: TestClient):
    client.post("/api/paper/account", json={"initial_cash": 1000000})
    r = client.post("/api/paper/orders", json={"symbol": "600519.SH", "side": "buy", "qty": 100, "ref_price": 1500.0})
    assert r.status_code == 200
    order = r.json()["order"]
    assert order["status"] == "pending"

    # 非百股整数倍 → 400
    assert client.post("/api/paper/orders", json={"symbol": "600519.SH", "side": "buy", "qty": 150}).status_code == 400
    # 超资金 → 400
    assert client.post("/api/paper/orders", json={"symbol": "600519.SH", "side": "buy", "qty": 100000, "ref_price": 1500.0}).status_code == 400
    # 卖出无持仓 → 400
    assert client.post("/api/paper/orders", json={"symbol": "600519.SH", "side": "sell", "qty": 100}).status_code == 400

    # 列表 + 撤单
    assert len(client.get("/api/paper/orders?status=pending").json()["orders"]) == 1
    r = client.delete(f"/api/paper/orders/{order['id']}")
    assert r.status_code == 200 and r.json()["order"]["status"] == "cancelled"
    # 已撤不可再撤
    assert client.delete(f"/api/paper/orders/{order['id']}").status_code == 400


def test_order_amount_mode_auto_converts(client: TestClient):
    client.post("/api/paper/account", json={"initial_cash": 1000000})
    r = client.post("/api/paper/orders", json={"symbol": "600519.SH", "side": "buy", "amount": 200000, "ref_price": 1500.0})
    assert r.status_code == 200
    assert r.json()["order"]["qty"] == 100  # 20万 / 1500 = 133 股 → 向下取整百 = 100
    # 无参考价的金额单 → 400
    assert client.post("/api/paper/orders", json={"symbol": "600519.SH", "side": "buy", "amount": 100}).status_code == 400


def test_freeze_blocks_new_orders(client: TestClient):
    client.post("/api/paper/account", json={"initial_cash": 100000})
    assert client.post("/api/paper/freeze?frozen=true").status_code == 200
    r = client.post("/api/paper/orders", json={"symbol": "600519.SH", "side": "buy", "qty": 100, "ref_price": 10.0})
    assert r.status_code == 400 and "冻结" in r.json()["detail"]
    # 解冻恢复
    assert client.post("/api/paper/freeze?frozen=false").status_code == 200
    assert client.post("/api/paper/orders", json={"symbol": "600519.SH", "side": "buy", "qty": 100, "ref_price": 10.0}).status_code == 200


def test_freeze_before_init_rejected(client: TestClient):
    assert client.post("/api/paper/freeze?frozen=true").status_code == 400


def test_trades_nav_stats_empty(client: TestClient):
    client.post("/api/paper/account", json={"initial_cash": 100000})
    assert client.get("/api/paper/trades").json() == {"fills": []}
    assert client.get("/api/paper/nav").json() == {"nav": []}
    stats = client.get("/api/paper/stats").json()
    assert stats["rounds"] == 0 and stats["win_rate"] == 0.0


def test_settings_updates_fees(client: TestClient):
    """费用三参数可经 settings 端点调整; 超范围 → 400; 未知字段忽略。"""
    client.post("/api/paper/account", json={"initial_cash": 1000000})
    r = client.post("/api/paper/settings", json={
        "commission_pct": 0.0003, "stamp_tax_pct": 0.0005, "slippage_bps": 8,
    })
    assert r.status_code == 200
    acc = r.json()["account"]
    assert acc["commission_pct"] == 0.0003
    assert acc["stamp_tax_pct"] == 0.0005
    assert acc["slippage_bps"] == 8
    # 超范围
    r = client.post("/api/paper/settings", json={"commission_pct": 0.5})
    assert r.status_code == 400 and "超出合理范围" in r.json()["detail"]
    # 部分更新: 只改滑点, 佣金不动
    r = client.post("/api/paper/settings", json={"slippage_bps": 3})
    acc = r.json()["account"]
    assert acc["slippage_bps"] == 3 and acc["commission_pct"] == 0.0003


def test_compare_accounts(client: TestClient):
    """/compare: 逐账户概览+统计+净值; 未初始化的空壳账户不出现。"""
    # 只有懒创建的空壳目录时 → 空列表
    assert client.get("/api/paper/compare").json()["accounts"] == []

    client.post("/api/paper/account", json={"initial_cash": 1000000, "name": "甲"})
    client.post("/api/paper/account", json={"initial_cash": 500000, "account_id": "acc_b", "name": "乙"})
    rows = client.get("/api/paper/compare").json()["accounts"]
    assert [r["account"] for r in rows] == ["default", "acc_b"]
    row = rows[0]
    assert row["name"] == "甲" and row["initial_cash"] == 1000000
    assert row["total"] == pytest.approx(1000000)
    assert row["pnl_pct"] == 0.0
    assert row["fees"]["commission_pct"] == pytest.approx(0.00025)
    assert row["rounds"] == 0 and row["win_rate"] == 0.0
    assert row["nav"] == []  # 尚无定版净值
    # 字段完整性 (对比表依赖)
    for key in ("cash", "market_value", "total_pnl", "profit_loss_ratio", "max_drawdown", "avg_holding_days", "realized_pnl"):
        assert key in row


def _closes(root, table, symbol, dates, prices):
    base = root / table
    base.mkdir(exist_ok=True)
    pl.DataFrame({
        "symbol": [symbol] * len(dates), "date": [date.fromisoformat(d) for d in dates], "close": prices,
    }).write_parquet(base / "prices.parquet")


def test_history_reconciles_raw_closes_and_skips_weekends_without_writing(client, tmp_path):
    days = ["2026-11-19", "2026-11-20", "2026-11-23"]
    paper.create_account(tmp_path, 2000)
    paper._append_fill(tmp_path, {
        "symbol": "600519.SH", "date": days[0], "side": "buy", "qty": 100, "price": 10, "fee": 5,
    })
    for day, value in [(days[0], 2000), ("2026-11-22", 2700), (days[2], 1895)]:
        paper._write_nav_line(tmp_path, day, {"date": day, "cash": 995, "mv": value - 995, "nav": value})
    path = tmp_path / "paper/accounts/default/nav/daily.jsonl"
    before = path.read_bytes()
    _closes(tmp_path, "kline_daily", "600519.SH", days, [10., 11., 9.])
    _closes(tmp_path, "kline_index_daily", "000300.SH", days, [4000., 4010., 4005.])
    nav = client.get("/api/paper/nav").json()["nav"]
    assert [n["date"] for n in nav] == days
    assert [n["nav"] for n in nav] == [1995, 2095, 1895]
    assert [n["benchmark_close"] for n in nav] == [4000, 4010, 4005]
    assert [n["date"] for n in nav if n.get("reconstructed")] == days[:2]
    row = client.get("/api/paper/compare").json()["accounts"][0]
    assert [n["nav"] for n in row["nav"]] == [1995, 2095, 1895]
    assert row["day_change_pct"] == -9.55
    assert row["max_drawdown"] == client.get("/api/paper/stats").json()["max_drawdown"] == 9.55
    assert path.read_bytes() == before
    # 盘后日线补正，重复请求取最新同日原价。
    _closes(tmp_path, "kline_daily", "600519.SH", days, [10., 10.5, 9.])
    assert client.get("/api/paper/nav").json()["nav"][1]["nav"] == 2045


def test_live_valuation_only_uses_valid_held_prices_in_session(client, tmp_path, monkeypatch):
    from app.api import paper as api

    day = date(2026, 11, 19)
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    paper.create_account(tmp_path, 2000)
    paper._append_fill(tmp_path, {
        "symbol": "600519.SH", "date": day.isoformat(), "side": "buy", "qty": 100, "price": 10, "fee": 5,
    })
    _closes(tmp_path, "kline_daily", "600519.SH", [day.isoformat()], [11.])
    paper.create_account(tmp_path, 2000, account_id="empty")
    for hour, price, total, estimating in [(10, 0., 2095, False), (10, None, 2095, False),
                                           (10, 12., 2195, True), (16, 12., 2095, False)]:
        monkeypatch.setattr(api, "cn_now", lambda hour=hour: datetime(2026, 11, 19, hour, tzinfo=CN_TZ))
        frame = pl.DataFrame({"symbol": ["600519.SH", "600000.SH"], "raw_close": [price, 13.]})
        client.app.state.quote_service = SimpleNamespace(get_enriched_today=lambda frame=frame: (frame, day))
        ov = client.get("/api/paper/overview").json()
        rows = {r["account"]: r for r in client.get("/api/paper/compare").json()["accounts"]}
        row = rows["default"]
        assert ov["estimating"] is row["estimating"] is estimating
        assert ov["total"] == (row["live_total"] if estimating else row["total"]) == total
        assert rows["empty"]["estimating"] is False


def test_missing_close_uses_only_previous_price_and_marks_estimate(client, tmp_path):
    days = ["2026-11-20", "2026-11-23", "2026-11-24"]
    paper.create_account(tmp_path, 2000)
    paper._append_fill(tmp_path, {
        "symbol": "510300.SH", "asset_type": "etf", "date": days[0], "side": "buy",
        "qty": 100, "price": 10, "fee": 5,
    })
    _closes(tmp_path, "kline_etf_daily", "510300.SH", days, [9., 0., 12.])
    _closes(tmp_path, "kline_index_daily", "000300.SH", days, [4000., 0., 4005.])
    for day, value in zip(days, [1895, 2000, 2195], strict=True):
        paper._write_nav_line(tmp_path, day, {"date": day, "cash": 995, "mv": value - 995, "nav": value})
    for row in [paper.daily_nav(tmp_path, days[1]), client.get("/api/paper/nav").json()["nav"][1]]:
        assert row["nav"] == 1895
        assert row["estimated_symbols"] == ["510300.SH"]
        assert "benchmark_close" not in row


def test_batch_history_ignores_unrelated_dates_and_keeps_unreconciled_cash(tmp_path):
    first, extra, last = "2026-11-18", "2026-11-19", "2026-11-20"
    for aid, sym, cash in (("a", "600519.SH", 995), ("b", "510300.SH", 990)):
        paper.create_account(tmp_path, 2000, account_id=aid)
        paper._append_fill(tmp_path, {
            "date": first, "symbol": sym, "asset_type": "stock" if aid == "a" else "etf",
            "side": "buy", "qty": 100, "price": 10, "fee": 5,
        }, aid)
        for day in (first, last):
            paper._write_nav_line(tmp_path, day, {"date": day, "cash": cash, "mv": 1000, "nav": cash + 1000}, aid)
    _closes(tmp_path, "kline_daily", "600519.SH", [first, last], [10., 11.])
    _closes(tmp_path, "kline_etf_daily", "510300.SH", [first, extra, last], [9., 11., 12.])
    histories = paper.nav_histories(tmp_path, ["a", "b"])
    assert histories["a"] == paper.nav_histories(tmp_path, ["a"])["a"]
    assert [row["nav"] for row in histories["a"]] == [1995, 2095]
    assert [row["nav"] for row in histories["b"]] == [1990, 1990]


def test_post_split_quantity_does_not_use_pre_split_price(client, tmp_path, monkeypatch):
    first, split = "2026-11-19", "2026-11-20"
    monkeypatch.setattr(paper, "cn_today", lambda: date.fromisoformat(split))
    paper.create_account(tmp_path, 2000)
    symbol = "600519.SH"
    paper._append_fill(tmp_path, {
        "symbol": symbol, "date": first, "side": "buy", "qty": 100, "price": 10, "fee": 5,
    })
    paper._append_fill(tmp_path, {"date": split, "symbol": symbol, "kind": "corp_action", "factor": 2})
    _closes(tmp_path, "kline_daily", symbol, [first], [10.])
    assert paper.daily_nav(tmp_path, split)["cost_symbols"] == [symbol]
    assert client.get("/api/paper/positions").json()["holdings"][0]["at_cost"]
    assert client.get("/api/paper/overview").json()["total"] == 2000
    assert client.get("/api/paper/compare").json()["accounts"][0]["total"] == 2000
    _closes(tmp_path, "kline_daily", symbol, [first, split], [10., 5.1])
    assert client.get("/api/paper/overview").json()["total"] == 2015
