"""Polars parquet helpers."""
from __future__ import annotations

from contextlib import suppress
from glob import escape
from os.path import samestat
from pathlib import Path, PurePath
from typing import Any
from unicodedata import normalize

import polars as pl

DAILY_STORAGE_SCHEMA: dict[str, pl.DataType] = {
    "symbol": pl.Utf8,
    "date": pl.Date,
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "volume": pl.Float64,
    "amount": pl.Float64,
    "quote_ts": pl.Int64,
}

ENRICHED_STORAGE_SCHEMA: dict[str, pl.DataType] = {
    "symbol": pl.Utf8,
    "date": pl.Date,
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "volume": pl.Float64,
    "amount": pl.Float64,
    "raw_close": pl.Float64,
    "raw_high": pl.Float64,
    "raw_low": pl.Float64,
    "turnover_rate": pl.Float64,
    "consecutive_limit_ups": pl.UInt32,
    "consecutive_limit_downs": pl.UInt32,
    "quote_ts": pl.Int64,
    # 分红因子 (2026-12-11 并入标准 schema): 旧分区缺列由 missing_columns=
    # 'insert' 补 null, 与 ENRICHED_STORAGE_COLS / _select_storage_cols 对齐
    "dividend_yield": pl.Float64,
    "dividend_count": pl.Int64,
    "payout_ratio": pl.Float64,
}


def is_appledouble(path: PurePath) -> bool:
    """Return True for macOS AppleDouble resource-fork files (``._*``)."""
    return path.name.startswith("._")


def partition_parquet_files(directory: Path, pattern: str = "*.parquet") -> list[Path]:
    """枚举实际数据文件，排除 macOS 写在同目录的资源分支。"""
    return sorted(path for path in directory.glob(pattern) if not is_appledouble(path))


_PARQUET_TABLE_DIRS = frozenset({
    "kline_daily", "kline_etf_daily", "kline_index_daily",
    "kline_daily_enriched", "kline_etf_enriched", "kline_index_enriched",
    "kline_minute", "kline_etf_minute",
    "adj_factor", "adj_factor_etf",
    "instruments", "instruments_index", "instruments_etf", "instruments_ext",
    "kline_ext", "depth5",
})


def parquet_glob(directory: PurePath, pattern: str = "**/*.parquet") -> str:
    """Match a Parquet pattern beneath a literal directory on Windows and POSIX."""
    # DuckDB 和 Polars 的 * 均会匹配 macOS 外置盘的 ._part.parquet，统一跳过点开头侧车文件。
    if pattern == "**/*.parquet" and directory.name in _PARQUET_TABLE_DIRS:
        pattern = "**/[!.]*.parquet"
    elif pattern == "*.parquet" and directory.parent.name == "financials":
        pattern = "[!.]*.parquet"
    if isinstance(directory, Path):
        # Escaped components are still matched case-sensitively by the globber.
        parts = list(directory.parts)
        for index, part in enumerate(parts):
            if part == directory.anchor or escape(part) == part:
                continue
            parent = Path(*parts[:index])
            with suppress(OSError):
                expected = (parent / part).lstat()
                folded = normalize("NFC", part).casefold()
                for entry in parent.iterdir():
                    if entry.name == part:
                        break
                    if normalize("NFC", entry.name).casefold() == folded and samestat(
                        entry.lstat(), expected
                    ):
                        parts[index] = entry.name
                        break
        directory = Path(*parts)
    return f"{escape(directory.as_posix().rstrip('/'))}/{pattern}"


def scan_parquet_compat(source: Any, **kwargs: Any) -> pl.LazyFrame:
    """Scan partitioned parquet while tolerating additive schema changes."""
    kwargs.setdefault("missing_columns", "insert")
    kwargs.setdefault("extra_columns", "ignore")
    return pl.scan_parquet(source, **kwargs)


def scan_daily_parquet(source: Any, **kwargs: Any) -> pl.LazyFrame:
    kwargs.setdefault("schema", DAILY_STORAGE_SCHEMA)
    kwargs.setdefault("cast_options", pl.ScanCastOptions(integer_cast="allow-float"))
    return scan_parquet_compat(source, **kwargs)


def scan_enriched_parquet(source: Any, **kwargs: Any) -> pl.LazyFrame:
    kwargs.setdefault("schema", ENRICHED_STORAGE_SCHEMA)
    kwargs.setdefault("cast_options", pl.ScanCastOptions(integer_cast="allow-float"))
    return scan_parquet_compat(source, **kwargs)


def read_enriched_parquet(source: Any, **kwargs: Any) -> pl.DataFrame:
    """读 enriched 分区文件, 列集恒为标准 18 列 (分红因子并入前写下的旧 15 列
    分区由 missing_columns='insert' 自动补 null), 供 repository 等单分区直读点
    使用: 新旧分区混杂时既不会缺列, 也不会因额外列报 schema 冲突。
    """
    kwargs.setdefault("glob", False)
    return scan_enriched_parquet(source, **kwargs).collect()
