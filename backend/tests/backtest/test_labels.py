from __future__ import annotations

from datetime import date

import polars as pl
import pytest
from polars.testing import assert_frame_equal

from app.backtest.factor import FactorBacktestService, FactorBatchConfig
from app.backtest.labels import (
    DAILY_FORWARD_HORIZONS,
    LabelSpec,
    attach_labels,
)

_DATES = [
    date(2026, 1, 5),
    date(2026, 1, 6),
    date(2026, 1, 7),
    date(2026, 1, 8),
    date(2026, 1, 9),
    date(2026, 1, 12),
    date(2026, 1, 13),
    date(2026, 1, 14),
    date(2026, 1, 15),
    date(2026, 1, 16),
]


def _panel() -> pl.DataFrame:
    rows = []
    for index, current in enumerate(_DATES):
        for symbol, offset in (("A", 10.0), ("B", 20.0)):
            # A 在 index 3 停牌, B 在 index 6 停牌; B 在 index 2 收盘价无效。
            if (symbol == "A" and index == 3) or (symbol == "B" and index == 6):
                continue
            close = offset + index
            if symbol == "B" and index == 2:
                close = 0.0
            rows.append({
                "symbol": symbol,
                "date": current,
                "close": close,
                "turnover_rate": float(index + 1),
            })
    return pl.DataFrame(rows)


def _batch(rebalance: str, start: date, end: date) -> FactorBatchConfig:
    return FactorBatchConfig(
        factor_names=["turnover_rate"],
        symbols=None,
        start=start,
        end=end,
        rebalance=rebalance,  # type: ignore[arg-type]
    )


@pytest.mark.parametrize("rebalance", ["daily", "weekly", "monthly"])
def test_attach_labels_matches_existing_factor_implementation(rebalance):
    panel = _panel()
    start, end = _DATES[1], _DATES[-2]

    expected = FactorBacktestService._attach_shared_next_return(
        panel,
        _batch(rebalance, start, end),
        trading_dates=_DATES,
    )
    actual = attach_labels(
        panel,
        LabelSpec(horizon=1, rebalance=rebalance),  # type: ignore[arg-type]
        trading_dates=_DATES,
        start=start,
        end=end,
    )

    assert_frame_equal(
        actual.sort(["symbol", "date"]),
        expected.sort(["symbol", "date"]),
    )


def test_attach_labels_keeps_window_when_panel_has_warmup_rows():
    panel = _panel()
    start, end = _DATES[2], _DATES[-3]
    spec = LabelSpec(horizon=1)

    scoped = attach_labels(panel, spec, trading_dates=_DATES, start=start, end=end)
    explicit = attach_labels(panel, spec, trading_dates=_DATES)
    default_window = attach_labels(
        panel,
        spec,
        trading_dates=_DATES,
        start=_DATES[0],
        end=_DATES[-1],
    )

    assert scoped.filter(pl.col("date") < start)["_next_return"].null_count() == scoped.filter(
        pl.col("date") < start
    ).height
    assert explicit.equals(default_window)


def test_attach_labels_daily_next_return_follows_spec_horizon():
    panel = _panel()
    spec = LabelSpec(horizon=3)

    prepared = attach_labels(panel, spec, trading_dates=_DATES)

    rows = prepared.filter(pl.col("_next_return").is_not_null())
    assert rows.height > 0
    assert rows["_next_return"].to_list() == rows["_forward_return_3d"].to_list()


def test_attach_labels_is_idempotent_once_columns_exist():
    panel = _panel()
    spec = LabelSpec(horizon=5)

    first = attach_labels(panel, spec, trading_dates=_DATES)
    second = attach_labels(first, spec, trading_dates=_DATES)

    assert second.equals(first)


def test_attach_labels_forward_columns_cover_registered_horizons():
    prepared = attach_labels(_panel(), LabelSpec(horizon=1), trading_dates=_DATES)

    for horizon in DAILY_FORWARD_HORIZONS:
        assert f"_forward_return_{horizon}d" in prepared.columns


def test_excess_label_requires_benchmark_and_is_not_implemented():
    with pytest.raises(ValueError, match="benchmark"):
        LabelSpec(horizon=5, return_type="excess")

    spec = LabelSpec(horizon=5, return_type="excess", benchmark="000300.SH")
    with pytest.raises(NotImplementedError, match="excess"):
        attach_labels(_panel(), spec, trading_dates=_DATES)


def test_label_spec_serialization_is_stable():
    spec = LabelSpec(horizon=5, rebalance="weekly")

    assert spec.definition() == {
        "horizon": 5,
        "return_type": "simple",
        "benchmark": None,
        "rebalance": "weekly",
    }
    assert spec.canonical_key() == "simple:h5:weekly"
    assert spec == LabelSpec(horizon=5, rebalance="weekly")

    with pytest.raises(ValueError, match="horizon"):
        LabelSpec(horizon=2)
    with pytest.raises(ValueError, match="rebalance"):
        LabelSpec(horizon=5, rebalance="quarterly")  # type: ignore[arg-type]
