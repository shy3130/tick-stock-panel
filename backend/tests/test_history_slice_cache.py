"""get_enriched_history 切片缓存与 screener 维表列附加复用的回归。"""
from __future__ import annotations

import math
from datetime import date, timedelta

import polars as pl
from app.services import screener
from app.services.screener import ScreenerService
from app.tickflow.repository import DataStore, KlineRepository

LOOKBACK = 20


def _days(n: int = 220) -> list[date]:
    out: list[date] = []
    d = date(2025, 11, 3)
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _cache(days: list[date]) -> pl.DataFrame:
    rows = [
        (symbol, day, round(10 + math.sin(i * 0.2 + phase), 2))
        for symbol, phase in (("600001.SH", 0.0), ("000002.SZ", 1.0))
        for i, day in enumerate(days)
    ]
    return pl.DataFrame(rows, schema=["symbol", "date", "close"], orient="row").sort(["symbol", "date"])


def _repo(tmp_path, cache: pl.DataFrame) -> KlineRepository:
    repo = KlineRepository(DataStore(tmp_path))
    repo._enriched_history_cache = cache
    return repo


def test_same_window_is_reused_and_equals_cold_result(tmp_path):
    days = _days()
    repo = _repo(tmp_path, _cache(days))
    target = days[-1]
    first = repo.get_enriched_history(target, LOOKBACK)
    second = repo.get_enriched_history(target, LOOKBACK)
    assert second is first
    want = [d for d in days if d <= target][-(LOOKBACK + 1):]
    assert second["date"].unique().sort().to_list() == want
    other = repo.get_enriched_history(days[-6], LOOKBACK)
    assert other is not first
    assert other["date"].max() == days[-6]


def test_slices_are_dropped_when_history_cache_is_replaced(tmp_path):
    days = _days()
    repo = _repo(tmp_path, _cache(days))
    old = repo.get_enriched_history(days[-1], LOOKBACK)
    repo._enriched_history_cache = _cache(days).with_columns((pl.col("close") + 1).alias("close"))
    new = repo.get_enriched_history(days[-1], LOOKBACK)
    assert new is not old
    assert new["close"].sum() > old["close"].sum()
    repo.clear_cache()
    assert repo.get_enriched_history(days[-1], LOOKBACK) is None


def test_slice_cache_is_bounded(tmp_path):
    days = _days()
    repo = _repo(tmp_path, _cache(days))
    for back in range(repo._HISTORY_SLICE_MAX_ENTRIES + 4):
        repo.get_enriched_history(days[-1 - back], LOOKBACK)
    assert len(repo._history_slice_state["slices"]) <= repo._HISTORY_SLICE_MAX_ENTRIES


def test_oversized_history_reuses_trading_dates_without_caching_frame(tmp_path, monkeypatch):
    days = _days()
    repo = _repo(tmp_path, _cache(days))
    monkeypatch.setattr(repo, "_HISTORY_SLICE_MAX_BYTES", 1)
    unique = pl.Series.unique
    scans = []

    def track_unique(series, *args, **kwargs):
        if series.name == "date":
            scans.append(series.len())
        return unique(series, *args, **kwargs)

    monkeypatch.setattr(pl.Series, "unique", track_unique)
    first = repo.get_enriched_history(days[-1], LOOKBACK)
    second = repo.get_enriched_history(days[-1], LOOKBACK)
    assert first.equals(second) and first is not second
    assert scans == [len(_cache(days))]
    assert not repo._history_slice_state["slices"]


def test_monitor_history_excludes_target_day_without_shifting_window(tmp_path):
    days = _days()
    svc = ScreenerService(_repo(tmp_path, _cache(days)))
    target = days[-6]
    monitor = svc._load_enriched_history(target, LOOKBACK, include_target=False)
    full = svc._load_enriched_history(target, LOOKBACK)

    assert monitor.equals(full.filter(pl.col("date") < target))
    assert monitor["date"].n_unique() == LOOKBACK
    assert full["date"].max() == target
    assert svc._load_enriched_history(target, LOOKBACK, include_target=False) is monitor


def test_attach_history_instruments_matches_left_join_and_is_reused():
    history = _cache(_days(30))
    instruments = pl.DataFrame({
        "symbol": ["600001.SH", "000002.SZ", "300999.SZ"],
        "name": ["甲", "乙", "丙"], "total_shares": [1.0, 2.0, 3.0], "float_shares": [0.5, 1.0, 1.5],
    })
    expected = history.join(instruments, on="symbol", how="left")
    got = screener._attach_history_instruments(history, instruments)
    assert got.columns == expected.columns
    assert got.equals(expected)
    assert screener._attach_history_instruments(history, instruments) is got


def test_attach_history_instruments_falls_back_on_duplicates_or_existing_columns():
    history = _cache(_days(5))
    dup = pl.DataFrame({"symbol": ["600001.SH", "600001.SH"], "name": ["a", "b"]})
    assert screener._attach_history_instruments(history, dup).equals(
        history.join(dup, on="symbol", how="left"))
    has_col = history.with_columns(pl.lit("x").alias("name"))
    inst = pl.DataFrame({"symbol": ["600001.SH"], "name": ["a"]})
    assert screener._attach_history_instruments(has_col, inst).equals(
        has_col.join(inst, on="symbol", how="left"))


def test_screener_load_history_uses_attached_columns(tmp_path):
    days = _days()
    repo = _repo(tmp_path, _cache(days))
    repo._instruments_cache = pl.DataFrame({
        "symbol": ["600001.SH", "000002.SZ"], "name": ["甲", "乙"],
        "total_shares": [1.0, 2.0], "float_shares": [0.5, 1.0],
    })
    svc = ScreenerService(repo)
    out = svc._load_enriched_history(days[-1], LOOKBACK)
    assert {"name", "total_shares", "float_shares"} <= set(out.columns)
    assert out.filter(pl.col("symbol") == "600001.SH")["name"].unique().to_list() == ["甲"]
