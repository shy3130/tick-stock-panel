"""仅开盘竞价选股的日线策略。用真实引擎覆盖监控、单跑、批跑及页面缓存。"""
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import polars as pl
import pytest

from app import market_time
from app.api import screener
from app.services import preferences, strategy_cache
from app.strategy import monitor
from app.strategy.engine import StrategyDataContext, StrategyEngine
from app.strategy.monitor import MonitorRuleEngine

SID = "early"
DAY = datetime(2026, 12, 3, 9, 25, 30, tzinfo=market_time.CN_TZ)
RULE = {
    "id": "r", "type": "strategy", "strategy_id": SID, "asset_type": "stock",
    "scope": "all", "notify_events": ["pool_entry", "pool_exit"],
}


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=DAY)
    monkeypatch.setattr(market_time, "cn_now", lambda: clock.now)
    monkeypatch.setattr(monitor, "cn_today", lambda: clock.now.date())
    monkeypatch.setattr(screener, "cn_today", lambda: clock.now.date())
    monkeypatch.setattr(preferences, "get_auction_strategy_window",
                        lambda: (True, "09:25:30", "09:30:00"))
    return clock


def _frame(rate=1.2, *, close=10.0, day=None):
    return pl.DataFrame({
        "symbol": ["000001.SZ"], "date": [day or DAY.date()], "close": [close], "turnover_rate": [rate],
        "change_pct": [0.02], "amount": [30_000_000.0],
    })


def _setup(tmp_path, *, mixed=False):
    root = tmp_path / "strategies" / "custom"
    root.mkdir(parents=True, exist_ok=True)
    (root / "early.py").write_text(
        'META = {"id":"early", "auction_only": True, "basic_filter":{"turnover_min": 1}}\n'
        'LOOKBACK_DAYS = 2\n'
        'def filter_history(df, params):\n    return df\n',
        encoding="utf-8",
    )
    (root / "ordinary.py").write_text(
        'import polars as pl\nMETA = {"id":"ordinary", "name":"其他竞价策略"}\n'
        'def filter(df, params):\n    return pl.col("turnover_rate") >= 1\n',
        encoding="utf-8",
    )
    engine = StrategyEngine([root])
    assert not engine.load_errors()
    rules = [RULE]
    if mixed:
        rules.append(dict(RULE, id="second", strategy_id="ordinary"))
    mon = MonitorRuleEngine()
    mon.set_strategy_engine(engine)
    mon.set_data_dir(tmp_path)
    mon.set_rules(rules)
    history = Mock(return_value=_frame(day=DAY.date() - timedelta(days=1)))
    mon.set_history_loader(history)
    return engine, mon, history


def _events(mon, df):
    return [(e["strategy_id"], e["type"]) for e in mon.evaluate(df)]


def test_auction_snapshot_shared_by_rules_but_alerts_follow_each_scope(tmp_path, clock):
    a, b = "000001.SZ", "600000.SH"
    df = pl.concat([_frame(), _frame().with_columns(symbol=pl.lit(b))])
    rules = [dict(RULE, id=rid, scope="symbols", symbols=[sym]) for rid, sym in (("a", a), ("b", b))]
    engine, mon, history = _setup(tmp_path)
    mon.set_rules(rules)
    events = mon.evaluate(df)
    assert [(e["rule_id"], e["symbol"], e["type"]) for e in events] == [
        ("a", a, "pool_entry"), ("b", b, "pool_entry"),
    ]
    history.assert_called_once()
    assert {r["symbol"] for r in engine.auction_results.get(SID, DAY.date())["rows"]} == {a, b}
    _, mon, _ = _setup(tmp_path)
    mon.set_rules(list(reversed(rules)))
    assert mon.evaluate(df) == []
    events = mon.evaluate(pl.concat([_frame(rate=0.1), df.tail(1)]))
    assert [(e["rule_id"], e["symbol"], e["type"]) for e in events] == [("a", a, "pool_exit")]


def test_auction_snapshot_below_score_threshold_does_not_trigger_exit(tmp_path, clock):
    engine, mon, _ = _setup(tmp_path)
    engine.auction_results.publish(SID, {
        "as_of": str(DAY.date()), "total": 1, "rows": [{"symbol": "000001.SZ", "score": 25}],
    })
    mon.set_rules([dict(RULE, score_min=80)])
    assert mon.evaluate(_frame(rate=0.1)) == []


def test_multi_asset_strategy_never_replays_stock_auction_for_etf(tmp_path, clock):
    engine, mon, _ = _setup(tmp_path)
    engine.get(SID).meta["asset_types"] = ["stock", "etf"]
    mon.evaluate(_frame())
    clock.now = DAY.replace(hour=11)
    etf = _frame().with_columns(symbol=pl.lit("510300.SH"))
    ctx = StrategyDataContext("etf", "1d", DAY.date(), current=etf, history=etf)
    assert [r["symbol"] for r in engine.run(SID, ctx).rows] == ["510300.SH"]
    assert [r["symbol"] for r in engine.run_all(ctx, strategy_ids=[SID])[SID].rows] == ["510300.SH"]
    history = Mock(return_value=etf)
    mon.set_rules([dict(RULE, id="etf", asset_type="etf")])
    mon.set_history_loader_etf(history)
    mon.evaluate(etf, asset_type="etf", reset_strategy_results=False)
    history.assert_called_once()
    assert engine.auction_results.get(SID, DAY.date())["rows"][0]["symbol"] == "000001.SZ"


def test_late_turnover_never_enters_and_other_rules_continue(tmp_path, clock):
    engine, mon, history = _setup(tmp_path, mixed=True)
    assert _events(mon, _frame(0.034)) == []
    assert mon.latest_strategy_results()[SID]["total"] == 0
    clock.now = DAY.replace(minute=30, second=0)
    assert _events(mon, _frame(1.02)) == [("ordinary", "pool_entry")]
    clock.now = DAY.replace(hour=13)
    assert _events(mon, _frame(1.3)) == []
    history.assert_called_once()
    assert mon.latest_strategy_results()[SID]["total"] == 0
    assert mon.latest_strategy_results()["ordinary"]["total"] == 1
    ctx = StrategyDataContext("stock", "1d", DAY.date(), current=_frame(), history=_frame())
    assert engine.run(SID, ctx).rows == []
    assert engine.run_all(ctx, strategy_ids=[SID, "ordinary"])[SID].total == 0


def test_first_match_alert_once_and_last_success_survives_restart(tmp_path, clock):
    _, mon, _ = _setup(tmp_path)
    assert _events(mon, _frame()) == [(SID, "pool_entry")]
    assert _events(mon, _frame()) == []
    clock.now = DAY.replace(minute=29, second=59)
    assert _events(mon, _frame(close=11.0)) == []
    engine, mon, history = _setup(tmp_path)
    assert _events(mon, _frame(close=11.0)) == []
    assert mon.consume_strategy_result_updates()
    history.side_effect = RuntimeError("missing history")
    assert _events(mon, _frame()) == []
    assert mon.latest_strategy_results()[SID]["rows"][0]["close"] == 11.0
    clock.now = DAY.replace(hour=10)
    assert _events(mon, _frame(0.3)) == []
    assert not mon.consume_strategy_result_updates()
    assert history.call_count == 2
    engine, mon, history = _setup(tmp_path)
    assert _events(mon, _frame(0.1)) == []
    history.assert_not_called()
    assert mon.latest_strategy_results()[SID]["rows"][0]["close"] == 11.0
    ctx = StrategyDataContext("stock", "1d", DAY.date(), current=_frame(0.1))
    hit = engine.run(SID, ctx)
    assert hit.total == 1 and hit.rows[0]["close"] == 11.0
    assert engine.run(SID, ctx, pool=["600000.SH"]).rows == []
    hit.rows[0]["close"] = 42.0
    assert engine.run_all(ctx, strategy_ids=[SID])[SID].rows[0]["close"] == 11.0
    clock.now = DAY + timedelta(days=1)
    assert _events(mon, _frame(day=clock.now.date())) == [(SID, "pool_entry")]
    assert mon.latest_strategy_results()[SID]["as_of"] == str(clock.now.date())


def test_window_boundaries_and_missed_auction(tmp_path, clock, monkeypatch):
    engine, mon, history = _setup(tmp_path)
    clock.now = DAY - timedelta(seconds=1)
    assert _events(mon, _frame()) == []
    clock.now = DAY
    monkeypatch.setattr(preferences, "get_auction_strategy_window",
                        lambda: (False, "09:25:30", "09:30:00"))
    assert _events(mon, _frame()) == []
    clock.now = DAY.replace(minute=30, second=0)
    monkeypatch.setattr(preferences, "get_auction_strategy_window",
                        lambda: (True, "09:25:30", "10:00:00"))
    assert _events(mon, _frame()) == []
    history.assert_not_called()
    ctx = StrategyDataContext("stock", "1d", DAY.date(), current=_frame(), history=_frame())
    assert engine.run(SID, ctx).total == 0
    # 明确指定过去的日期，原有历史查询仍可用。
    ctx.as_of -= timedelta(days=1)
    ctx.history = ctx.current = _frame(day=ctx.as_of)
    assert engine.run(SID, ctx).total == 1


def test_evaluation_finishing_after_open_cannot_emit_or_replace(tmp_path, clock):
    engine, mon, _ = _setup(tmp_path)
    assert _events(mon, _frame(0.1)) == []
    clock.now = DAY.replace(minute=29, second=59)

    def slow_filter(df, _params):
        clock.now = DAY.replace(minute=30, second=0)
        return df

    engine.get(SID).filter_history_fn = slow_filter
    assert _events(mon, _frame()) == []
    assert mon.latest_strategy_results()[SID]["total"] == 0


def test_page_uses_only_today_auction_even_with_stale_live_cache(tmp_path, clock):
    _, mon, _ = _setup(tmp_path)
    mon.evaluate(_frame())
    clock.now = DAY.replace(hour=10)
    engine, mon, _ = _setup(tmp_path)
    day = str(DAY.date())
    stale = {"total": 1, "as_of": day, "rows": [{"symbol": "600000.SH", "close": 50.0}]}
    ordinary = {"total": 1, "as_of": day, "rows": [{"symbol": "000001.SZ", "close": 9.0}]}
    strategy_cache.write_cache(tmp_path, day, {SID: stale, "ordinary": ordinary})
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path),
                           get_enriched_latest=lambda: (_frame(close=12.0), DAY.date()))
    state = SimpleNamespace(repo=repo, monitor_engine=mon, strategy_engine=engine)
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    args = {"as_of": DAY.date(), "ext_columns": None}
    page = screener.get_cached(request, **args)
    assert page["results"][SID]["rows"][0]["close"] == 10.0
    assert page["results"]["ordinary"]["rows"][0]["close"] == 12.0
    assert page.get("today_ever_rows", {}).get(SID, {}).get("600000.SH") is None
    assert screener.get_cached_result(SID, request, **args)["result"]["rows"][0]["close"] == 10.0
    assert SID not in screener.get_cached(request, strategy_ids="ordinary", **args)["results"]
    assert strategy_cache.read_cache(tmp_path)["results"][SID] == stale
    strategy_cache.clear_cache(tmp_path)
    assert screener.get_cached_summary(request, as_of=DAY.date())["results"][SID]["total"] == 1


def test_missed_auction_does_not_resurrect_intraday_or_yesterday(tmp_path, clock, monkeypatch):
    engine, mon, _ = _setup(tmp_path)
    mon.evaluate(_frame())
    clock.now = (DAY + timedelta(days=1)).replace(hour=13)
    today = clock.now.date()
    stale = {"total": 1, "as_of": str(today), "rows": [{"symbol": "600000.SH"}]}
    strategy_cache.write_cache(tmp_path, str(today), {SID: stale})
    engine, mon, history = _setup(tmp_path)
    assert _events(mon, _frame(day=today)) == []
    history.assert_not_called()
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    state = SimpleNamespace(repo=repo, monitor_engine=mon, strategy_engine=engine)
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    page = screener.get_cached(request, as_of=today, ext_columns=None)
    assert page["results"][SID]["rows"] == []
    assert SID not in page["today_ever_rows"]
    assert SID not in page["today_ever_matched"]
    monkeypatch.setattr(screener, "_admit_submission", lambda *_: None)
    monkeypatch.setattr(screener.ScreenerService, "_load_enriched_for_date",
                        Mock(side_effect=AssertionError("盘中不再加载行情")))
    monkeypatch.setattr(screener.ScreenerService, "_load_enriched_history",
                        Mock(side_effect=AssertionError("盘中不再预热历史")))
    preset = screener.PresetRequest(strategy_id=SID, as_of=today)
    assert screener.run_preset(preset, request)["rows"] == []
    body = {"strategy_ids": [SID], "as_of": str(today)}
    assert screener.run_all(request, body)["results"][SID]["total"] == 0


@pytest.mark.parametrize("cross_open", [False, True])
def test_dispatch_respects_cutoff_even_if_another_rule_is_slow(tmp_path, clock, monkeypatch, cross_open):
    from app.services import alert_store, quote_service

    engine, mon, _ = _setup(tmp_path)
    day = DAY.date()
    clock.now = DAY.replace(minute=29, second=59)
    service = quote_service.QuoteService()
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path), get_name_map=lambda: {})
    service.set_app_state(SimpleNamespace(repo=repo, monitor_engine=mon, strategy_engine=engine))
    subscriber = service.subscribe()
    monkeypatch.setattr(quote_service, "cn_today", lambda: day)
    monkeypatch.setattr(quote_service, "cn_now", lambda: clock.now)
    monkeypatch.setattr(service, "get_enriched_today",
                        lambda: (_frame().with_columns(raw_close=pl.col("close")), day))
    saved = Mock()
    monkeypatch.setattr(alert_store, "append_many", saved)
    monkeypatch.setattr(service, "_maybe_send_system_notifications", Mock())
    monkeypatch.setattr(service, "_maybe_send_webhook", Mock())
    monkeypatch.setattr(service, "_enrich_alerts_ext", Mock())
    evaluate = mon.evaluate

    def evaluate_round(*args, **kwargs):
        events = evaluate(*args, **kwargs)
        if cross_open:
            clock.now = DAY.replace(minute=30, second=0)
        return events

    monkeypatch.setattr(mon, "evaluate", evaluate_round)
    service._evaluate_monitors(pl.DataFrame(), None)
    data = subscriber.pop()
    assert data["strategy_results_updated"]
    assert [e["strategy_id"] for e in data["alerts"]] == ([] if cross_open else [SID])
    assert saved.call_count == int(not cross_open)
    assert service._maybe_send_system_notifications.call_count == int(not cross_open)
    assert service._maybe_send_webhook.call_count == int(not cross_open)


def test_regular_scans_cannot_change_saved_auction_results(tmp_path, clock, monkeypatch):
    engine, mon, _ = _setup(tmp_path)
    mon.evaluate(_frame())
    clock.now = DAY.replace(hour=11)
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    state = SimpleNamespace(repo=repo, monitor_engine=mon, strategy_engine=engine)
    req = SimpleNamespace(app=SimpleNamespace(state=state))
    monkeypatch.setattr(screener, "_admit_submission", lambda *_: None)
    strategy_cache.clear_cache(tmp_path)
    preset = screener.PresetRequest(strategy_id=SID, as_of=DAY.date())
    assert screener.run_preset(preset, req)["rows"][0]["close"] == 10.0
    body = {"strategy_ids": [SID], "as_of": str(DAY.date())}
    assert screener.run_all(req, body)["results"][SID]["total"] == 1
    assert screener.get_cached_result(SID, req, ext_columns=None)["result"]["total"] == 1
    assert screener.get_cached_result(SID, req, ext_columns=None,
                                      as_of=DAY.date() - timedelta(days=1))["result"] is None


def test_last_empty_auction_replaces_hits_and_corrupt_cache_is_ignored(tmp_path, clock):
    _, mon, _ = _setup(tmp_path)
    assert _events(mon, _frame()) == [(SID, "pool_entry")]
    assert _events(mon, _frame(0.2)) == [(SID, "pool_exit")]
    clock.now = DAY.replace(hour=14)
    engine, mon, history = _setup(tmp_path)
    assert _events(mon, _frame()) == []
    assert mon.latest_strategy_results()[SID]["total"] == 0
    history.assert_not_called()
    (tmp_path / "cache" / "auction_results" / f"{SID}.json").write_text(
        '{"id":"early","result":{"as_of":"2026-12-03","rows":[{}],"total":1}}', encoding="utf-8",
    )
    engine, mon, history = _setup(tmp_path)
    assert _events(mon, _frame()) == []
    history.assert_not_called()
    assert not mon.latest_strategy_results()
    assert engine.run(SID, StrategyDataContext("stock", "1d", DAY.date(), current=_frame())).total == 0
