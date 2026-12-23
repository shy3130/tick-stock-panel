from datetime import date

import polars as pl

from app.parquet import (
    ENRICHED_STORAGE_SCHEMA,
    parquet_glob,
    read_enriched_parquet,
    scan_daily_parquet,
    scan_enriched_parquet,
)

# 分红因子并入标准 schema 之前写下的 enriched 分区只有这 15 列
_LEGACY_ENRICHED_COLS = [
    "symbol", "date", "open", "high", "low", "close", "volume", "amount",
    "raw_close", "raw_high", "raw_low", "turnover_rate",
    "consecutive_limit_ups", "consecutive_limit_downs", "quote_ts",
]
_DIVIDEND_FACTOR_COLS = ["dividend_yield", "dividend_count", "payout_ratio"]


def test_partitioned_daily_scan_tolerates_added_quote_ts(tmp_path):
    old_part = tmp_path / "kline_daily" / "date=2026-07-08" / "part.parquet"
    new_part = tmp_path / "kline_daily" / "date=2026-07-09" / "part.parquet"
    old_part.parent.mkdir(parents=True)
    new_part.parent.mkdir(parents=True)

    pl.DataFrame({
        "symbol": ["600000.SH"],
        "date": [date(2026, 7, 8)],
        "open": [10.0],
        "high": [10.5],
        "low": [9.8],
        "close": [10.2],
        "volume": [1000.0],
        "amount": [10200.0],
    }).write_parquet(old_part)

    pl.DataFrame({
        "symbol": ["600000.SH"],
        "date": [date(2026, 7, 9)],
        "open": [10.2],
        "high": [10.8],
        "low": [10.1],
        "close": [10.6],
        "volume": [1200],
        "amount": [12720.0],
        "quote_ts": [1783560600000],
    }).write_parquet(new_part)

    df = scan_daily_parquet(str(tmp_path / "kline_daily" / "**" / "*.parquet")).sort("date").collect()

    assert df.height == 2
    assert df.schema["volume"] == pl.Float64
    assert df.schema["quote_ts"] == pl.Int64
    assert df["quote_ts"].to_list() == [None, 1783560600000]


def test_partitioned_enriched_scan_tolerates_added_quote_ts(tmp_path):
    base = tmp_path / "kline_daily_enriched"
    old_part = base / "date=2026-07-08" / "part.parquet"
    new_part = base / "date=2026-07-09" / "part.parquet"
    old_part.parent.mkdir(parents=True)
    new_part.parent.mkdir(parents=True)

    common_old = {
        "symbol": ["600000.SH"],
        "date": [date(2026, 7, 8)],
        "open": [10.0],
        "high": [10.5],
        "low": [9.8],
        "close": [10.2],
        "volume": [1000.0],
        "amount": [10200.0],
        "raw_close": [10.2],
        "raw_high": [10.5],
        "raw_low": [9.8],
        "turnover_rate": [1.1],
        "consecutive_limit_ups": pl.Series([0], dtype=pl.UInt32),
        "consecutive_limit_downs": pl.Series([0], dtype=pl.UInt32),
    }
    pl.DataFrame(common_old).write_parquet(old_part)

    common_new = dict(common_old)
    common_new["date"] = [date(2026, 7, 9)]
    common_new["volume"] = [1200]
    common_new["quote_ts"] = [1783560600000]
    pl.DataFrame(common_new).write_parquet(new_part)

    df = scan_enriched_parquet(str(base / "**" / "*.parquet")).sort("date").collect()

    assert df.height == 2
    assert df.schema["volume"] == pl.Float64
    assert df.schema["quote_ts"] == pl.Int64
    assert df["quote_ts"].to_list() == [None, 1783560600000]


def _legacy_enriched_frame(day: date) -> pl.DataFrame:
    """旧 15 列 enriched 分区帧 (无分红因子 3 列)。"""
    return pl.DataFrame({
        "symbol": ["600000.SH"],
        "date": [day],
        "open": [10.0],
        "high": [10.5],
        "low": [9.8],
        "close": [10.0],
        "volume": [1000.0],
        "amount": [10200.0],
        "raw_close": [10.0],
        "raw_high": [10.5],
        "raw_low": [9.8],
        "turnover_rate": [1.0],
        "consecutive_limit_ups": pl.Series([0], dtype=pl.UInt32),
        "consecutive_limit_downs": pl.Series([0], dtype=pl.UInt32),
        "quote_ts": [1783560600000],
    })


def test_read_enriched_parquet_fills_dividend_cols_for_legacy_partition(tmp_path):
    """单分区直读旧 15 列分区: 列集仍是标准 18 列, 分红因子列以 null 补齐。"""
    part = tmp_path / "kline_daily_enriched" / "date=2026-03-30" / "part.parquet"
    part.parent.mkdir(parents=True)
    _legacy_enriched_frame(date(2026, 3, 30)).write_parquet(part)

    # 磁盘上仍是旧 schema (未补列), 读端按标准 schema 输出
    assert pl.read_parquet(part).columns == _LEGACY_ENRICHED_COLS

    df = read_enriched_parquet(part)
    assert df.columns == list(ENRICHED_STORAGE_SCHEMA)
    assert df["dividend_yield"].to_list() == [None]
    assert df["dividend_count"].to_list() == [None]
    assert df["payout_ratio"].to_list() == [None]


def test_enriched_scan_mixed_legacy_and_patched_partitions(tmp_path):
    """旧 15 列分区 + 已补列的 18 列分区混放: 标准 18 列可读, 新因子值可见。"""
    base = tmp_path / "kline_daily_enriched"
    old_part = base / "date=2026-03-30" / "part.parquet"
    new_part = base / "date=2026-03-31" / "part.parquet"
    old_part.parent.mkdir(parents=True)
    new_part.parent.mkdir(parents=True)
    _legacy_enriched_frame(date(2026, 3, 30)).write_parquet(old_part)

    patched = _legacy_enriched_frame(date(2026, 3, 31)).with_columns([
        pl.lit(3.0).alias("dividend_yield"),
        pl.lit(1).cast(pl.Int64).alias("dividend_count"),
        pl.lit(None, dtype=pl.Float64).alias("payout_ratio"),
    ])
    patched.write_parquet(new_part)

    df = scan_enriched_parquet(parquet_glob(base)).sort("date").collect()

    assert df.columns == list(ENRICHED_STORAGE_SCHEMA)
    assert df.height == 2
    # 旧分区新列为 null, 补列分区的因子值原样可见
    assert df["dividend_yield"].to_list() == [None, 3.0]
    assert df["dividend_count"].to_list() == [None, 1]
    assert df["payout_ratio"].to_list() == [None, None]
