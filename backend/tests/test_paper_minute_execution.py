"""分钟执行器只能来自本机可信库，限时委托不得延迟成交。"""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.custom.paper_execution import snapshot
from app.custom.paper_execution.service import ExecutionService
from app.market_time import CN_TZ
from app.strategy import paper
from app.strategy.engine import StrategyEngine

NOW = datetime(2026, 10, 26, 9, 40, 10, tzinfo=CN_TZ)
MS = int(NOW.timestamp() * 1000)
SYMBOL = "600001.SH"


@pytest.fixture
def account(tmp_path, monkeypatch):
    monkeypatch.setattr(paper, "cn_now", lambda: NOW)
    monkeypatch.setattr(paper, "cn_today", NOW.date)
    return paper.create_account(tmp_path, 100_000, queue_limit_orders=True)


def order(root, deadline=MS + 50_000, kind="market"):
    return paper.create_order(
        root, SYMBOL, "buy", qty=100, ref_price=10, order_type=kind, valid_before_ms=deadline
    )


def test_only_current_market_orders_accept_deadlines(tmp_path, account):
    for deadline in (MS - 1, MS, True, float("inf")):
        assert order(tmp_path, deadline)[1]
    assert order(tmp_path, kind="close")[1]
    assert order(tmp_path, kind="next_open")[1]
    assert not paper.load_orders(tmp_path)


def test_timed_order_requires_fresh_matching_quote(tmp_path, account, monkeypatch):
    assert order(tmp_path)[0]
    for stamps in (None, {SYMBOL: MS - 1}, {SYMBOL: MS + 1}, {SYMBOL: float("nan")}):
        assert not paper.evaluate_intraday(tmp_path, {SYMBOL: 10}, quote_times=stamps)
    monkeypatch.setattr(paper, "cn_now", lambda: NOW + timedelta(seconds=1))
    assert paper.evaluate_intraday(tmp_path, {SYMBOL: 10}, quote_times={SYMBOL: MS + 1000})
    assert paper.load_orders(tmp_path)[0]["status"] == "filled"


@pytest.mark.parametrize("path", ["timeout", "settle", "limit", "down"])
def test_timed_order_never_falls_back_to_close_or_next_open(tmp_path, account, monkeypatch, path):
    assert order(tmp_path)[0]
    if path == "settle":
        monkeypatch.setattr(paper, "read_daily_bar", lambda *a: {"open": 10, "close": 10})
        assert paper.settle_day(tmp_path, NOW.date().isoformat())["expired"] == 1
    elif path in {"limit", "down"}:
        paper.evaluate_intraday(
            tmp_path,
            {SYMBOL: 11 if path == "limit" else 9},
            quote_times={SYMBOL: MS},
            reference_prices={SYMBOL: 10},
        )
    else:
        monkeypatch.setattr(paper, "cn_now", lambda: NOW + timedelta(seconds=50))
        paper.evaluate_intraday(tmp_path, {SYMBOL: 10}, quote_times={SYMBOL: MS + 49_999})
    assert paper.load_orders(tmp_path)[0]["status"] == "expired"
    assert not paper.load_fills(tmp_path)


def test_minute_executor_requires_registration_and_checks_revision(tmp_path, account, monkeypatch):
    directory = tmp_path / "strategies/custom"
    directory.mkdir(parents=True)
    (directory / "demo.py").write_text(
        """META = {"id": "demo", "name": "示例", "timeframes": ["1m"], "asset_types": ["stock"]}
EXECUTION_BACKEND = "minute_filter"
def filter_minute_history(df, params):
    return df
"""
    )
    engine = StrategyEngine([directory])
    service = ExecutionService(tmp_path, engine, None)
    source = {"strategy_id": "demo"}
    with pytest.raises(ValueError, match="分钟策略"):
        service.preview(source)
    executor = SimpleNamespace(
        snapshot=lambda root, strategy, acc: {
            "fees": {k: acc[k] for k in ("slippage_bps", "commission_pct", "stamp_tax_pct")},
            "initial_capital": acc["initial_cash"],
            "differences": ["分钟撮合"],
        },
        verify=lambda *args: None,
        tick=lambda service, state, now, results: state.update(message="已检查分钟信号"),
    )
    local = SimpleNamespace(paper_execution=lambda strategy: executor)
    monkeypatch.setattr(snapshot, "adapter", lambda strategy: local)
    with pytest.raises(ValueError, match="当前策略配置"):
        service.preview({"config": source})
    result = service.preview(source)
    service.bind("default", source, result["revision"], now=NOW)
    service.tick(NOW)
    assert service.get("default")["message"] == "已检查分钟信号"
    assert service.get("default")["differences"] == ["分钟撮合"]
    service.set_enabled("default", False)
    service.tick(NOW)
    assert service.get("default")["status"] == "paused"
    service.set_enabled("default", True)
    local.paper_execution = lambda strategy: None
    service.tick(NOW)
    assert service.get("default")["status"] == "blocked"
    assert not service.get("default")["enabled"]
