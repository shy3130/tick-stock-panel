"""封单监控只评估对应方向已确认的封单，金额按原价折算。"""
from datetime import date
from types import SimpleNamespace

import polars as pl

from app.services.depth_service import DepthService
from app.services.quote_service import QuoteService
from app.strategy.monitor import MonitorRuleEngine


def _snapshot():
    day = date(2026, 12, 24)
    depth = DepthService()
    depth._sealed_ready = True
    depth._sealed_date = day
    depth._sealed_cache = {
        "UP": {"sealed_up": True, "bid1_vol": 80, "ask1_vol": 0},
        "DOWN": {"sealed_down": True, "bid1_vol": 0, "ask1_vol": 50},
        "OPEN": {"sealed_up": False, "bid1_vol": 60, "ask1_vol": 70},
        "UNKNOWN": {"sealed_down": None, "bid1_vol": None, "ask1_vol": 90},
    }
    quotes = QuoteService()
    quotes._app_state = SimpleNamespace(depth_service=depth)
    stocks = pl.DataFrame({
        "symbol": ["UP", "DOWN", "OPEN", "UNKNOWN"],
        "close": [5., 6., 7., 8.],
        "raw_close": [10., 12., 14., 16.],
    })
    return quotes._inject_sealed_vol(stocks, day)


def _rule(direction, metric="sealed_vol", threshold=100):
    return {
        "id": direction, "type": "ladder", "scope": "all", "direction": direction,
        "metric": metric, "threshold": threshold, "cooldown_seconds": 0,
    }


def test_ladder_alerts_require_confirmation_and_match_direction():
    engine = MonitorRuleEngine()
    engine.set_rules([_rule("up"), _rule("down")])
    events = engine.evaluate(_snapshot())
    assert sorted((e["symbol"], e["type"], e["sealed_value"]) for e in events) == [
        ("DOWN", "翘板预警", 50), ("UP", "炸板预警", 80),
    ]


def test_ladder_amount_compares_and_reports_the_same_raw_price():
    engine = MonitorRuleEngine()
    snapshot = _snapshot().filter(pl.col("symbol") == "UP")
    engine.set_rules([_rule("up", "sealed_amount", 79_999)])
    assert engine.evaluate(snapshot) == []
    engine.set_rules([_rule("up", "sealed_amount", 80_000)])
    event, = engine.evaluate(snapshot)
    assert event["price"] == 10
    assert event["sealed_value"] == 80_000
    assert engine.evaluate(snapshot.with_columns(raw_close=pl.lit(None))) == []


def test_ladder_does_not_use_previous_seal_after_reopening_or_missing_depth():
    engine = MonitorRuleEngine()
    engine.set_rules([_rule("up"), _rule("down")])
    snapshot = _snapshot()
    assert not engine.evaluate(snapshot.with_columns(
        signal_limit_up=pl.lit(False), signal_limit_down=pl.lit(False),
    ))
    assert not engine.evaluate(QuoteService()._inject_sealed_vol(snapshot, date(2026, 12, 25)))
