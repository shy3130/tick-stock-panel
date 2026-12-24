from datetime import date, timedelta
from types import SimpleNamespace

import polars as pl
import pytest

from app.backtest.benchmark import benchmark_stats
from app.backtest.strategy import StrategyBacktestService


def curve(key, values):
    return [{"date": str(date(2026, 1, 5) + timedelta(days=i)), key: v} for i, v in enumerate(values)]


def test_alpha_is_annualized_intercept_not_excess_return():
    # 上证日收益 1%、-2%、0%，策略日收益为 2 倍市场收益加 0.1%。
    index = curve("close", [100, 101, 98.98, 98.98])
    equity = curve("value", [100, 102.1, 102.1 * .961, 102.1 * .961 * 1.001])
    equity.insert(1, {"date": "2026-01-06 10:00", "value": 10})
    total = equity[-1]["value"] / 100 - 1
    stats = benchmark_stats(equity, index, total)
    assert stats["benchmark_symbol"] == "000001.SH"
    assert stats["benchmark_return"] == pytest.approx(-.0102)
    assert stats["excess_return"] == pytest.approx(total + .0102, abs=1e-8)
    assert stats["alpha"] == pytest.approx(.252)


@pytest.mark.parametrize("index", [[], [100], [100, 110], [0, 100, 110], [100, 110, float("nan")]])
def test_incomplete_benchmark_is_not_zero(index):
    stats = benchmark_stats(curve("value", [1, 2, 3]), curve("close", index), 2)
    assert stats["benchmark_return"] is stats["excess_return"] is stats["excess"] is stats["alpha"] is None


def test_missing_middle_day_or_flat_market_allows_only_period_comparison():
    equity = curve("value", [1., 1.1, 1.2])
    for index in (curve("close", [100, 100, 100]), curve("close", [100, 120, 100])[::2]):
        stats = benchmark_stats(equity, index, .2)
        assert stats["benchmark_return"] == 0
        assert stats["excess"] == .2
        assert stats["alpha"] is None
    assert benchmark_stats(equity[:2], curve("close", [100, 101]), .1)["alpha"] is None


def test_conflicting_or_invalid_benchmark_days_are_missing():
    rows = pl.DataFrame({
        "date": ["2026-01-05", "2026-01-05", "2026-01-06", "2026-01-06", "2026-01-07", "2026-01-08"],
        "close": ["100", "100", "99", "101", "bad", "104"],
    })
    repo = SimpleNamespace(get_index_daily=lambda *args, **kwargs: rows)
    service = StrategyBacktestService(SimpleNamespace(repo=repo), None)
    result = SimpleNamespace(equity_curve=curve("value", [1., 1.1, 1.2, 1.3]), stats={"total_return": .3})
    index = service._attach_benchmark(result)
    assert [r["close"] for r in index] == [100., 104.]
    assert result.stats["benchmark_return"] == .04
    assert result.stats["excess_return"] == .26
    assert result.stats["alpha"] is None
    rows = rows.slice(2)
    service._attach_benchmark(result)
    assert result.stats["benchmark_return"] is result.stats["excess_return"] is None
