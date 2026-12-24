"""The workbench supplies recorded, closed index prices to the independent engine."""

from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

import polars as pl
import pytest

from app.backtest.engine import SimResult
from app.backtest.strategy import StrategyBacktestService


@pytest.mark.parametrize("available", [True, False])
def test_workbench_supplies_equity_window_and_records_source(available):
    prices = pl.DataFrame({"date": ["2026-01-05", "2026-01-08"], "close": [100., 104.]})
    get_daily = Mock(return_value=prices, side_effect=None if available else OSError("missing"))
    engine = SimpleNamespace(repo=SimpleNamespace(get_index_daily=get_daily), _evidence=Mock())
    service = StrategyBacktestService(engine, None)
    result = SimResult(
        equity_curve=[{"date": "2026-01-05", "value": 1.}, {"date": "2026-01-08", "value": 1.3}],
        stats={"total_return": .3}, drawdown_curve=[], trades=[], per_symbol_stats=[],
    )
    index = service._attach_benchmark(result)
    get_daily.assert_called_once_with(
        "000001.SH", date(2026, 1, 5), date(2026, 1, 8), columns=["date", "close"], include_live=False,
    )
    if available:
        engine._evidence.record_frame.assert_called_once_with("benchmark", prices)
        assert [r["close"] for r in index] == [100., 104.]
        assert result.stats["benchmark_return"] == .04
    else:
        engine._evidence.record_frame.assert_not_called()
        assert index == []
        assert result.stats["benchmark_return"] is result.stats["excess_return"] is None
