from __future__ import annotations

import polars as pl
import pytest

from app.indicators import pipeline
from app.services.quote_service import QuoteService


def _today_rows(turnover_rate: float | None = None) -> pl.DataFrame:
    row = {
        "symbol": "600000.SH",
        "open": 10.0,
        "high": 10.0,
        "low": 10.0,
        "close": 10.0,
        "raw_close": 10.0,
        "raw_high": 10.0,
        "raw_low": 10.0,
        "volume": 8000.0,
    }
    if turnover_rate is not None:
        row["turnover_rate"] = turnover_rate
    return pl.DataFrame([row])


def _instruments() -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": ["600000.SH"],
        "name": ["Test"],
        "float_shares": [100_000_000.0],
    })


def test_quote_extra_normalizes_realtime_turnover_fraction_to_percent_value():
    out = QuoteService._build_quote_extra([{"symbol": "600000.SH", "turnover_rate": 0.008}])

    assert out["turnover_rate"][0] == pytest.approx(0.8)


def test_realtime_turnover_rate_uses_api_value_directly_after_entry_normalization():
    out = pipeline._compute_limit_signals_today(_today_rows(0.8), _instruments())

    assert out["turnover_rate"][0] == pytest.approx(0.8)


@pytest.mark.parametrize("missing", [None, float("nan"), float("inf")])
def test_realtime_turnover_rate_falls_back_to_float_shares_when_missing(missing):
    out = pipeline._compute_limit_signals_today(_today_rows(missing), _instruments())

    assert out["turnover_rate"][0] == pytest.approx(0.8)


def test_realtime_turnover_rate_fills_null_rows_from_float_shares():
    rows = pl.DataFrame({
        "symbol": ["600000.SH", "000001.SZ"],
        "open": [10.0, 20.0],
        "high": [10.0, 20.0],
        "low": [10.0, 20.0],
        "close": [10.0, 20.0],
        "raw_close": [10.0, 20.0],
        "raw_high": [10.0, 20.0],
        "raw_low": [10.0, 20.0],
        "volume": [8000.0, 5000.0],
        "turnover_rate": [1.2, None],
    })
    instruments = pl.DataFrame({
        "symbol": ["600000.SH", "000001.SZ"],
        "name": ["A", "B"],
        "float_shares": [100_000_000.0, 100_000_000.0],
    })

    out = pipeline._compute_limit_signals_today(rows, instruments)

    assert out["turnover_rate"].to_list() == pytest.approx([1.2, 0.5])


def test_realtime_turnover_rate_emits_null_column_when_float_shares_missing():
    instruments_no_shares = pl.DataFrame({"symbol": ["600000.SH"], "name": ["Test"]})

    out = pipeline._compute_limit_signals_today(_today_rows(), instruments_no_shares)

    assert "turnover_rate" in out.columns
    assert out.schema["turnover_rate"] == pl.Float64
    assert out["turnover_rate"][0] is None


def test_compute_enriched_today_without_instruments_keeps_storage_columns_nullable():
    from datetime import date

    live_agg = pl.DataFrame({
        "symbol": ["600000.SH"],
        "ema5": [10.0], "ema10": [10.0], "ema20": [10.0], "ema30": [10.0], "ema60": [10.0],
        "macd_dea": [0.0], "kdj_k": [50.0], "kdj_d": [50.0], "atr_14": [0.2],
        "close": [10.0], "high": [10.0], "low": [10.0], "annual_vol_20d": [0.2],
        "_ema12": [10.0], "_ema26": [10.0],
        "_rsi_avg_gain_6": [0.1], "_rsi_avg_loss_6": [0.1],
        "_rsi_avg_gain_14": [0.1], "_rsi_avg_loss_14": [0.1],
        "_rsi_avg_gain_24": [0.1], "_rsi_avg_loss_24": [0.1],
        "_adj_factor": [1.0],
        "_vol_19d_pct_sum": [0.0], "_vol_19d_pct_sq_sum": [0.0],
        "_prev_consec_up": pl.Series([0], dtype=pl.UInt32),
        "_prev_consec_down": pl.Series([0], dtype=pl.UInt32),
        "_ma5_partial_sum": [40.0], "_ma10_partial_sum": [90.0], "_ma20_partial_sum": [190.0],
        "_ma30_partial_sum": [290.0], "_ma60_partial_sum": [590.0],
        "_boll_partial_sum": [190.0], "_boll_partial_sq_sum": [1900.0],
        "_high_59d": [10.0], "_low_59d": [10.0],
        "_close_5d_ago": [10.0], "_close_10d_ago": [10.0], "_close_20d_ago": [10.0],
        "_close_30d_ago": [10.0], "_close_60d_ago": [10.0],
        "_vol_ma5_partial_sum": [4000.0], "_vol_ma10_partial_sum": [9000.0],
        "_vol_ma5_prev_sum": [5000.0],
        "_kdj_8d_low": [9.5], "_kdj_8d_high": [10.5],
        "_window_len": [60],
    })
    today = pl.DataFrame({
        "symbol": ["600000.SH"],
        "date": [date(2026, 9, 1)],
        "open": [10.0], "high": [10.2], "low": [9.9], "close": [10.1],
        "volume": [1000.0], "amount": [10100.0],
    })

    out = pipeline.compute_enriched_today(live_agg, pl.DataFrame(), today, instruments=pl.DataFrame())

    assert out.schema["turnover_rate"] == pl.Float64
    assert out.schema["consecutive_limit_ups"] == pl.UInt32
    assert out.schema["consecutive_limit_downs"] == pl.UInt32
    assert out["turnover_rate"][0] is None
    assert out["consecutive_limit_ups"][0] is None
    assert out["consecutive_limit_downs"][0] is None
