"""Compatibility for desktop bundles with older minute kernels."""

import polars as pl
import tivelo_backtest

try:
    import tivelo_backtest.minute as minute_engine
except ModuleNotFoundError as exc:
    if exc.name != "tivelo_backtest.minute":
        raise
    minute_engine = None

# a5/a6 pass Polars' run lengths directly to Rust's u32 arrays. Only the
# partition operations need the regular readers on 64-bit-index runtimes.
partition_engine = minute_engine
if pl.get_index_type() == pl.UInt64 and tivelo_backtest.__version__ in {"0.1.0a5", "0.1.0a6"}:
    partition_engine = None
