"""指数日内分时等权黄线聚合 (按需读取全市场当日 kline_minute)。"""
from __future__ import annotations

import math
import threading
import time
from pathlib import Path

import polars as pl

from app.services.sector_rotation import _minute_pcts

_CACHE_TTL_S = 15.0
_CACHE_MAX = 16
_cache: dict[tuple[str, str], tuple[float, dict[str, list[dict]]]] = {}
_cache_lock = threading.Lock()


def _scope_for_index(symbol: str) -> str:
    """将指数代码映射为对应成分市场的个股池范围。"""
    s = (symbol or "").upper()
    if s == "000001.SH":
        return "sh"
    if s == "399001.SZ":
        return "sz"
    if s == "399006.SZ":
        return "chinext"
    if s == "000680.SH":
        return "star"
    return "all"


def _scope_exprs() -> dict[str, pl.Expr]:
    sym = pl.col("symbol").cast(pl.String)
    is_sz = sym.str.ends_with(".SZ")
    is_star = (sym.str.starts_with("688") | sym.str.starts_with("689")) & sym.str.ends_with(".SH")
    is_sh = (sym.str.starts_with("60") & sym.str.ends_with(".SH")) | is_star
    is_chinext = sym.str.starts_with("30") & is_sz
    return {
        "all": pl.lit(True),
        "sh": is_sh,
        "sz": is_sz,
        "chinext": is_chinext,
        "star": is_star,
    }


def _agg_series(df: pl.DataFrame, expr: pl.Expr) -> list[dict]:
    sub = df.filter(expr)
    if sub.is_empty():
        return []
    agg = (
        sub.group_by("datetime")
        .agg(pl.col("_pct").mean().alias("pct"))
        .sort("datetime")
    )
    rows: list[dict] = []
    for row in agg.iter_rows(named=True):
        dt = row["datetime"]
        pct = row["pct"]
        if dt is None or pct is None:
            continue
        pct_f = float(pct)
        if not math.isfinite(pct_f):
            continue
        dt_str = dt.strftime("%Y-%m-%d %H:%M:%S") if hasattr(dt, "strftime") else str(dt)
        rows.append({"datetime": dt_str, "pct": round(pct_f, 6)})
    return rows


def clear_cache() -> None:
    """清空等权分时聚合缓存 (主要用于测试隔离)。"""
    with _cache_lock:
        _cache.clear()


def get_index_equal_weight_intraday(
    data_dir: Path, symbol: str, trade_date: str, *, pending: pl.DataFrame | None = None,
) -> list[dict]:
    """返回指定指数在 trade_date 的等权分钟涨跌幅序列 [{datetime, pct}]。

    直接复用当日 kline_minute 分区与前收盘基准 (sector_rotation._minute_pcts)。
    无分区或无有效数据时返回 []；结果按 (data_dir, trade_date) 带 15s 进程内缓存。
    """
    minute_dir = data_dir / "kline_minute"
    part_path = minute_dir / f"date={trade_date}" / "part.parquet"
    if not part_path.is_file() and (pending is None or pending.is_empty()):
        return []

    cache_key = (str(minute_dir.resolve()), trade_date)
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(cache_key)
    if hit is not None and now - hit[0] < _CACHE_TTL_S:
        by_scope = hit[1]
    else:
        pcts_df, _basis, _has_amount = _minute_pcts(minute_dir, trade_date, pending)
        if pcts_df is None or pcts_df.is_empty():
            return []
        by_scope = {
            scope: _agg_series(pcts_df, expr)
            for scope, expr in _scope_exprs().items()
        }
        with _cache_lock:
            _cache[cache_key] = (time.monotonic(), by_scope)
            while len(_cache) > _CACHE_MAX:
                oldest = min(_cache, key=lambda k: _cache[k][0])
                del _cache[oldest]

    scope = _scope_for_index(symbol)
    return list(by_scope.get(scope) or [])
