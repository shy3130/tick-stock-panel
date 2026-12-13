"""策略页实时结果刷新 SSE 回归测试。"""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import polars as pl

from app.market_time import cn_today
from app.services import quote_service
from app.services.quote_service import QuoteService, QuoteSubscriber
from app.strategy.engine import StrategyEngine, StrategyResult
from app.strategy.monitor import MonitorRuleEngine


def _strategy_rule(scope: str = "all") -> dict:
    return {
        "id": "strategy_rule",
        "name": "策略监控",
        "type": "strategy",
        "asset_type": "stock",
        "strategy_id": "strategy_1",
        "scope": scope,
        "symbols": ["600000.SH"],
        "cooldown_seconds": 0,
    }


def _quote_df() -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": ["600000.SH"],
        "close": [10.0],
        "change_pct": [0.01],
    })


def test_strategy_result_subscriber_notification_is_coalesced():
    sub = QuoteSubscriber()

    sub.notify_strategy_results()
    sub.notify_strategy_results()

    assert sub.wait(timeout=0.01) is True
    data = sub.pop()
    assert data["strategy_results_updated"] is True
    assert data["quote_updated"] is False
    assert data["depth_updated"] is False
    assert sub.wait(timeout=0.01) is False


def test_stream_revisions_are_shared_and_restart_safe():
    service = QuoteService()
    first, second = service.subscribe(), service.subscribe()
    before = service.stream_versions()
    service._broadcast_quote_updated()
    assert service.stream_versions()["quote"] != before["quote"]
    assert first.pop()["quote_updated"] and second.pop()["quote_updated"]
    assert service.stream_versions()["subscribers"] == 2
    assert QuoteService().stream_versions()["quote"] != service.stream_versions()["quote"]


def test_many_sse_subscribers_wait_without_blocking_worker_threads():
    import asyncio
    import threading

    async def check():
        subscribers = [QuoteSubscriber() for _ in range(100)]
        tasks = [asyncio.create_task(sub.wait_async(1)) for sub in subscribers]
        await asyncio.sleep(0)
        thread = threading.Thread(target=lambda: [sub.notify_quote() for sub in subscribers])
        thread.start()
        assert all(await asyncio.gather(*tasks))
        thread.join(1)
        assert all(sub.pop()["quote_updated"] for sub in subscribers)
        assert await subscribers[0].wait_async(0.001) is False

    asyncio.run(check())


def test_strategy_result_notification_fans_out_to_all_subscribers():
    service = QuoteService()
    first = service.subscribe()
    second = service.subscribe()

    service.notify_strategy_results_updated()

    assert first.pop()["strategy_results_updated"] is True
    assert second.pop()["strategy_results_updated"] is True


class _EmptyResultStrategyEngine:
    def get(self, strategy_id: str):
        assert strategy_id == "strategy_1"
        return SimpleNamespace(meta={}, filter_history_fn=None, execution_backend="polars_expr")

    def run(self, strategy_id: str, context, **kwargs):
        assert strategy_id == "strategy_1"
        assert context.current.height == 1
        return StrategyResult(as_of=cn_today(), strategy_id=strategy_id)


class _FailingStrategyEngine(_EmptyResultStrategyEngine):
    def run(self, strategy_id: str, context, **kwargs):
        raise RuntimeError("strategy failed")


def test_successful_zero_match_strategy_marks_result_refresh():
    engine = MonitorRuleEngine()
    engine.set_strategy_engine(_EmptyResultStrategyEngine())
    engine.set_rules([_strategy_rule()])

    assert engine.evaluate(_quote_df()) == []
    assert engine.latest_strategy_results()["strategy_1"]["total"] == 0
    assert engine.consume_strategy_result_updates() is True
    assert engine.consume_strategy_result_updates() is False


def test_failed_or_skipped_strategy_does_not_mark_result_refresh():
    failed = MonitorRuleEngine()
    failed.set_strategy_engine(_FailingStrategyEngine())
    failed.set_rules([_strategy_rule()])

    assert failed.evaluate(_quote_df()) == []
    assert failed.latest_strategy_results() == {}
    assert failed.consume_strategy_result_updates() is False

    skipped = MonitorRuleEngine()
    skipped.set_strategy_engine(_EmptyResultStrategyEngine())
    skipped.set_rules([_strategy_rule(scope="symbols")])

    assert skipped.evaluate(pl.DataFrame({"symbol": ["000001.SZ"]})) == []
    assert skipped.latest_strategy_results() == {}
    assert skipped.consume_strategy_result_updates() is False


def test_market_and_scoped_strategies_refresh_alongside_price_rules():
    monitor = MonitorRuleEngine()
    strategies = SimpleNamespace(
        get=lambda sid: SimpleNamespace(
            meta={},
            execution_backend="matrix_native" if sid == "strategy_1" else "polars_expr",
            filter_history_fn=None,
        ),
        required_history_bars=lambda *_a, **_kw: 1,
        prepare_realtime_matrix=Mock(return_value=object()),
        run=Mock(side_effect=lambda sid, *_a, **_kw: StrategyResult(as_of=cn_today(), strategy_id=sid)),
    )
    monitor.set_strategy_engine(strategies)
    monitor.set_history_loader(lambda *_a: pl.DataFrame())
    price_rule = {
        "id": "price", "type": "price", "scope": "all", "cooldown_seconds": 0,
        "conditions": [{"field": "close", "op": ">=", "value": 9}],
    }
    monitor.set_rules([_strategy_rule(), dict(_strategy_rule("symbols"), id="scoped", strategy_id="scoped"), price_rule])

    def evaluate():
        assert [event["rule_id"] for event in monitor.evaluate(_quote_df())] == ["price"]

    evaluate()
    cached = monitor.latest_strategy_results()["strategy_1"]
    assert strategies.prepare_realtime_matrix.call_count == 1
    assert monitor.consume_strategy_result_updates()

    evaluate()
    assert [call.args[0] for call in strategies.run.call_args_list] == ["strategy_1", "scoped"] * 2
    assert strategies.prepare_realtime_matrix.call_count == 2
    assert monitor.latest_strategy_results()["strategy_1"] is not cached
    assert monitor.consume_strategy_result_updates()

    monitor.remove_rule("scoped")
    evaluate()
    assert strategies.prepare_realtime_matrix.call_count == 3
    assert "scoped" not in monitor.latest_strategy_results()


def test_market_strategy_sees_one_quote_signal_after_auction(monkeypatch, tmp_path):
    """连续竞价第二轮短暂命中，下一轮已经消失，必须及时通知并更新结果。"""
    engine = MonitorRuleEngine()
    engine.set_rules([dict(_strategy_rule(), notify_events=["buy_signal"])])
    strategies = _EmptyResultStrategyEngine()
    day = cn_today()

    def run(sid, context, **kwargs):
        rows = context.current.filter(pl.col("close") > 10).to_dicts()
        return StrategyResult(
            as_of=day, strategy_id=sid, rows=rows, total=len(rows),
            entry_signal_hits=[{"symbol": row["symbol"], "signals": ["breakout"]} for row in rows],
        )

    monkeypatch.setattr(strategies, "run", run)
    engine.set_strategy_engine(strategies)
    repo = SimpleNamespace(get_name_map=lambda: {}, store=SimpleNamespace(data_dir=tmp_path))
    service = QuoteService()
    subscriber = service.subscribe()
    service.set_app_state(SimpleNamespace(monitor_engine=engine, repo=repo))
    monkeypatch.setattr(service, "get_enriched_today", lambda: (snapshot, day))
    monkeypatch.setattr(service, "_inject_intraday_signals", lambda df, *_: df)
    monkeypatch.setattr(service, "_maybe_send_system_notifications", Mock())
    monkeypatch.setattr(service, "_maybe_send_webhook", Mock())
    monkeypatch.setattr(service, "_enrich_alerts_ext", Mock())
    monkeypatch.setattr(service, "_is_continuous_trading", lambda: continuous)
    monkeypatch.setattr(service, "_is_auction_strategy_window", lambda: not continuous)

    for continuous, price in [(False, 10.0), (False, 10.0), (True, 10.0), (True, 10.1), (True, 10.0)]:
        snapshot = _quote_df().with_columns(close=pl.lit(price), raw_close=pl.lit(price))
        service._evaluate_monitors(pl.DataFrame(), None)
        update = subscriber.pop()
        assert update["strategy_results_updated"], (continuous, price)
        assert engine.latest_strategy_results()["strategy_1"]["total"] == int(price > 10)
        expected = [("buy_signal", "600000.SH", 10.1)] if price > 10 else []
        assert [(a["type"], a["symbol"], a["price"]) for a in update["alerts"]] == expected


def test_matrix_strategy_monitor_reuses_live_matrix_and_updates_last_row():
    target = cn_today()
    start = target - timedelta(days=61)
    rows = []
    for offset in range(62):
        for symbol, base in (("000001.SZ", 10.0), ("600000.SH", 20.0)):
            close = base + offset * 0.05
            rows.append({
                "symbol": symbol,
                "name": symbol,
                "date": start + timedelta(days=offset),
                "open": close,
                "high": close * 1.01,
                "low": close * 0.99,
                "close": close,
                "volume": 1_000_000.0,
                "amount": 100_000_000.0,
                "total_shares": 1_000_000_000.0,
                "float_shares": 800_000_000.0,
            })
    panel = pl.DataFrame(rows)
    history = panel.filter(pl.col("date") < target)
    current = panel.filter(pl.col("date") == target)
    load_calls = []

    def load_history(as_of, lookback):
        load_calls.append((as_of, lookback))
        return history

    strategy_engine = StrategyEngine(
        strategy_dirs=[Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "strategies"],
    )
    overrides = {
        "params": {"require_macd_golden": False, "use_volume_filter": False},
        "basic_filter": {"enabled": False},
    }
    monitor = MonitorRuleEngine()
    monitor.set_strategy_engine(strategy_engine)
    monitor.set_data_dir(Path("test-data"))
    monitor.set_history_loader(load_history)
    monitor.set_rules([{
        "id": "matrix_macd",
        "name": "MACD",
        "type": "strategy",
        "asset_type": "stock",
        "strategy_id": "macd_golden",
        "scope": "all",
        "symbols": [],
        "cooldown_seconds": 0,
    }])

    with patch("app.strategy.monitor._strategy_config.load_override", return_value=overrides):
        assert monitor.evaluate(current) == []
        assert monitor.latest_strategy_results()["macd_golden"]["total"] == 2
        first_stats = strategy_engine.realtime_matrix_stats("monitor:stock")
        assert first_stats["build_count"] == 1
        assert len(load_calls) == 1

        updated = current.with_columns((pl.col("close") + 1.0).alias("close"))
        assert monitor.evaluate(updated) == []
        second_stats = strategy_engine.realtime_matrix_stats("monitor:stock")
        assert second_stats["build_count"] == 1
        assert second_stats["update_count"] == 1
        assert len(load_calls) == 1


class _MonitorWithUpdate:
    rule_count = 1

    def __init__(self, updated: bool):
        self.updated = updated

    def set_name_map(self, name_map):
        pass

    def has_rule_type(self, rtype: str) -> bool:
        return False

    def has_asset_rules(self, asset_type: str) -> bool:
        return False

    def evaluate(self, df, asset_type: str, **kwargs):
        assert asset_type == "stock"
        return []

    def consume_strategy_result_updates(self) -> bool:
        return self.updated


def test_quote_service_notifies_only_after_strategy_result_update():
    service = QuoteService()
    subscriber = service.subscribe()
    service.set_app_state(SimpleNamespace(monitor_engine=_MonitorWithUpdate(updated=True)))
    service.get_enriched_today = lambda: (_quote_df(), quote_service.cn_today())

    with patch.object(QuoteService, "_is_continuous_trading", return_value=True):
        service._evaluate_monitors(pl.DataFrame(), None)

    assert subscriber.pop()["strategy_results_updated"] is True


def test_quote_service_skips_notification_without_strategy_result_update():
    service = QuoteService()
    subscriber = service.subscribe()
    service.set_app_state(SimpleNamespace(monitor_engine=_MonitorWithUpdate(updated=False)))
    service.get_enriched_today = lambda: (_quote_df(), quote_service.cn_today())

    with patch.object(QuoteService, "_is_continuous_trading", return_value=True):
        service._evaluate_monitors(pl.DataFrame(), None)

    assert subscriber.pop()["strategy_results_updated"] is False
