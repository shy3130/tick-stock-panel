import threading
from datetime import datetime, timedelta
from types import SimpleNamespace

import polars as pl
import pytest

from app import watchdog
from app.api.data import _safe_aggregate_minute
from app.services import kline_sync, minute_coverage
from app.services.pipeline_jobs import JobCancelledError


def test_only_live_writer_with_same_lock_suppresses_lock_timeout(monkeypatch):
    lock = threading.Lock()
    other = threading.Lock()
    now = [1.0]
    monkeypatch.setattr(watchdog, "time", SimpleNamespace(monotonic=lambda: now[0]))
    with lock, other:
        with watchdog.minute_writer(lock):
            now[0] += 119
            watchdog.minute_partition_committed()
            now[0] += 60
            watchdog.default_probe(lock)
            assert not watchdog._writing_minutes(other)
            now[0] += 61
            with pytest.raises(TimeoutError):
                watchdog.default_probe(lock)
            watchdog.minute_partition_committed()
        assert not watchdog._writing_minutes(lock)


def test_minute_job_net_counts_coverage_and_stale_manifest(tmp_path):
    start = datetime(2026, 1, 5, 9, 31)
    folder = tmp_path / "kline_minute"
    part = folder / "date=2026-01-05" / "part.parquet"
    daily = tmp_path / "kline_daily" / part.parent.name / "part.parquet"
    daily.parent.mkdir(parents=True)
    symbols = ["600000.SH", "000001.SZ"]
    pl.DataFrame({"symbol": symbols, "volume": [100, 100], "amount": [10, 10]}).write_parquet(daily)
    audit = minute_coverage.MinuteAudit()
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    df = pl.DataFrame({
        "symbol": [symbols[0]] * 240,
        "datetime": [start + timedelta(minutes=i + (90 if i >= 120 else 0)) for i in range(240)],
        "close": [5.0] * 240,
    })
    for frame in (df, df, df.head(1).with_columns(pl.lit(6.0).alias("close"))):
        kline_sync._write_minute_partition(frame, folder, audit=audit)
    stats = audit.finish(symbols, None)
    assert stats["coverage_status"] == "partial"
    assert stats["symbols_missing"] == 1
    assert (stats["minute_added"], stats["minute_updated"], stats["minute_skipped"]) == (240, 1, 240)
    assert _safe_aggregate_minute(repo)["partial_days"] == 1
    kline_sync._write_minute_partition(df.with_columns(pl.lit(symbols[1]).alias("symbol")), folder, audit=audit)
    assert audit.finish(symbols, None)["coverage_status"] == "full"
    result = _safe_aggregate_minute(repo)
    assert (result["full_days"], result["symbols_covered"], result["rows"]) == (1, 2, 480)
    assert result["earliest_full"] == "2026-01-05"
    df.head(1).write_parquet(part)
    result = _safe_aggregate_minute(repo)
    assert result["full_days"] == 0 and result["unknown_days"] == 1


def test_audit_can_be_cancelled_and_excludes_pending_local_rows(tmp_path):
    folder = tmp_path / "kline_minute"
    day = datetime(2026, 1, 5, 9, 31)
    buffered = pl.DataFrame({
        "symbol": ["600000.SH", "000001.SZ"], "datetime": [day, day], "close": [12.0, 5.0],
    })
    audit = minute_coverage.MinuteAudit()
    kline_sync._write_minute_partition(buffered.head(1), folder, audit=audit, buffered=buffered)
    assert audit.received == 1 and audit.added == audit.updated == 0
    assert audit.symbols == {"600000.SH"}
    assert pl.read_parquet(next(iter(audit.parts))).height == 2

    def cancel(current, total):
        assert current == total == 1
        raise JobCancelledError("stop")

    with pytest.raises(JobCancelledError):
        audit.finish(["600000.SH"], None, cancel)
    assert not list(folder.glob("*/minute-coverage.json"))


def test_range_reports_days_missing_from_source(tmp_path):
    day = datetime(2026, 1, 5).date()
    part = tmp_path / "kline_daily" / f"date={day}" / "part.parquet"
    part.parent.mkdir(parents=True)
    pl.DataFrame({"symbol": ["600000.SH"]}).write_parquet(part)
    audit = minute_coverage.MinuteAudit(folders={tmp_path / "kline_minute"})
    stats = audit.finish(["600000.SH"], (day, day))
    assert stats["coverage_status"] == "partial" and stats["symbols_missing"] == 1
    assert stats["coverage_by_day"] == [{"asset_type": "stock", "date": str(day), "level": "missing", "rows": 0}]
    # 1 月 1 日到 4 日休市。6 日即使日线也缺失，仍须显示整日缺失。
    stats = audit.finish(["600000.SH"], (day - timedelta(days=4), day + timedelta(days=1)))
    assert [d["date"] for d in stats["coverage_by_day"]] == ["2026-01-05", "2026-01-06"]


@pytest.mark.parametrize("table", ["kline_etf_minute", "kline_minute"])
def test_missing_daily_cannot_hide_traded_minute_gap(tmp_path, table):
    folder = tmp_path / table
    day = datetime(2026, 12, 16, 9, 31)
    syms = ["510300.SH", "518880.SH"] if "etf" in table else ["000001.SZ", "600000.SH"]
    part = folder / "date=2026-12-16" / "part.parquet"
    daily = tmp_path / table.replace("minute", "daily") / part.parent.name / part.name
    daily.parent.mkdir(parents=True)
    pl.DataFrame({"symbol": syms[:1], "volume": [1], "amount": [10]}).write_parquet(daily)
    full = pl.DataFrame({
        "symbol": syms[0], "volume": 1, "amount": 10,
        "datetime": [day + timedelta(minutes=i + (90 if i >= 120 else 0)) for i in range(240)],
    })
    # 有开盘边界，盘中少一条，仍恰好有 240 行。
    broken = full.with_columns(pl.lit(syms[1]).alias("symbol")).with_row_index("i").with_columns(
        pl.when(pl.col("i") == 40).then(day - timedelta(minutes=1)).otherwise("datetime").alias("datetime"),
    ).drop("i")
    audit = minute_coverage.MinuteAudit()
    kline_sync._write_minute_partition(pl.concat([full, broken]), folder, audit=audit)
    state = audit.finish(syms, None)["coverage_by_day"][0]
    assert (state["level"], state["complete_symbols"], state["unverified_symbols"]) == ("partial", 1, 1)
    kline_sync._write_minute_partition(full.slice(40, 1).with_columns(pl.lit(syms[1]).alias("symbol")), folder, audit=audit)
    assert audit.finish(syms, None)["coverage_by_day"][0]["level"] == "unknown"
    pl.DataFrame({"symbol": syms, "volume": [1, 1], "amount": [10, 10]}).write_parquet(daily)
    assert audit.finish(syms, None)["coverage_status"] == "full"


def test_reload_accepts_only_roundoff():
    start = datetime(2026, 12, 16, 9, 30)
    sym = "518880.SH"
    rows = pl.DataFrame({
        "symbol": sym, "datetime": [start + timedelta(minutes=i) for i in range(5)],
        "open": 7.544, "close": [7.5440000000000005, 7.543999999999999, 7.545, 7.543, float("nan")],
        "high": 7.544, "low": 7.544, "volume": 100.0,
    })
    valid = kline_sync._valid_reload_minutes(rows, [sym], start, start + timedelta(hours=1))
    assert valid.height == 2
    assert valid["close"].equals(rows["close"].head(2))
    assert valid["high"][0] == valid["close"][0]
    assert valid["low"][1] == valid["close"][1]
