"""资金起量监控 — 在 60 日高点附近识别温和放量的疑似资金入场。

口径来自全市场日线实证研究（t 日收盘触发、t+1 开盘买入、5 日超额收益）:
- 确认入场: 首次 60 日新高 + 量比 1.5~3（金额比 1.5~3 同义）。
- 疑似起量: 距 60 日高点 ≤3% + 量比 1.2~2 + 收盘位置 >60% + 站上 MA20 且 MA60 上方。
- 否决/风险: 量比 >5（一日游）、放量且在 MA60 下方、突破布林上轨、
  连续放量后缩量滞涨；纯放量（量比≥2）是负 alpha, 只作否决信息。

本模块在 enriched 基础行情上自行计算指标, 不依赖可被用户改写的 ``signal_*``
自定义信号定义, 保证页面口径稳定、可复现。窗口按实际交易日取, 不混用自然日。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import date, timedelta
from typing import Any

import polars as pl

from app.repository import enriched_partition_dates
from app.services import preferences

logger = logging.getLogger(__name__)

CRITERIA_VERSION = 1

#: 计算 MA60 / 60 日高点所需的最短窗口（交易日）。
WINDOW_DAYS = 90
#: 个股信号历史默认回看交易日。
HISTORY_DAYS = 120

STATUS_LABELS = {
    "confirmed": "确认入场",
    "watch": "疑似起量",
    "vetoed": "否决",
}

_WATCH_POOL_KEY = "capital_entry_watch_pool"
_WATCH_POOL_MAX = 500

#: 只读取基础行情列; 指标全部由本模块自算, 避免依赖 enriched 缓存里的可配置信号列。
_BASE_COLUMNS = ["symbol", "date", "open", "high", "low", "close", "volume", "amount"]

_RISK_FLAGS = (
    ("risk_volume_spike", "量比>5（一日游）"),
    ("risk_below_ma60", "放量且在 MA60 下方"),
    ("risk_boll_upper", "突破布林上轨"),
    ("risk_shrink_after_volume", "连续放量后缩量滞涨"),
    ("risk_volume_only", "纯放量（负 alpha）"),
)


# ───────────────────────── 纯计算 ─────────────────────────

def with_metrics(df: pl.DataFrame) -> pl.DataFrame:
    """按 symbol 计算页面所需指标（输入需含基础 OHLCV 列, 输出保持原行序语义）。

    指标均为逐日截面可解释值:
    - vol_ratio / amount_ratio: 当日量/额 ÷ 前 5 日均量/额（不含当日）。
    - high_60d: 含当日的 60 日收盘新高价; dist_60d_high = (high_60d - close)/high_60d。
    - close_position: (close - low) / (high - low), 当日收盘在振幅中的位置。
    """
    if df.is_empty():
        return df
    df = df.sort(["symbol", "date"])
    by = "symbol"
    df = df.with_columns([
        pl.col("close").rolling_mean(20).over(by).alias("ma20"),
        pl.col("close").rolling_mean(60).over(by).alias("ma60"),
        pl.col("close").rolling_max(60).over(by).alias("high_60d"),
        (pl.col("volume") / pl.col("volume").rolling_mean(5).shift(1).over(by)).alias("vol_ratio"),
        (pl.col("amount") / pl.col("amount").rolling_mean(5).shift(1).over(by)).alias("amount_ratio"),
        pl.col("close").rolling_std(20).over(by).alias("_std20"),
        pl.col("close").shift(1).over(by).alias("_prev_close"),
    ])
    df = df.with_columns([
        (pl.col("ma20") + 2 * pl.col("_std20")).alias("boll_upper"),
        ((pl.col("close") - pl.col("low")) / (pl.col("high") - pl.col("low") + 1e-12)).alias("close_position"),
        ((pl.col("high_60d") - pl.col("close")) / pl.col("high_60d")).alias("dist_60d_high"),
        (pl.col("close") > pl.col("high_60d").shift(1).over(by)).fill_null(False).alias("is_new_high"),
        (pl.col("close") / pl.col("_prev_close") - 1).alias("change_pct"),
        pl.col("vol_ratio").shift(1).over(by).alias("_prev_vol_ratio"),
    ])
    return df.with_columns(
        (pl.col("is_new_high") & ~pl.col("is_new_high").shift(1).over(by).fill_null(False))
        .alias("first_new_high"),
    )


def classify(df: pl.DataFrame) -> pl.DataFrame:
    """在指标列基础上追加状态、风险标签和综合评分（纯函数, 便于单测）。"""
    if df.is_empty():
        return df
    if "ma20" not in df.columns:
        df = with_metrics(df)

    above_ma20 = (pl.col("close") > pl.col("ma20")).fill_null(False)
    above_ma60 = (pl.col("close") > pl.col("ma60")).fill_null(False)
    risk_volume_spike = (pl.col("vol_ratio") > 5).fill_null(False)
    risk_below_ma60 = (
        ((pl.col("vol_ratio") >= 1.5) | (pl.col("amount_ratio") >= 1.5)) & ~above_ma60
    ).fill_null(False)
    risk_boll_upper = (pl.col("close") > pl.col("boll_upper")).fill_null(False)
    risk_shrink_after_volume = (
        (pl.col("_prev_vol_ratio") >= 1.5)
        & (pl.col("vol_ratio") < pl.col("_prev_vol_ratio") * 0.7)
        & (pl.col("change_pct") <= 0.01)
    ).fill_null(False)
    risk_volume_only = (
        (pl.col("vol_ratio") >= 2)
        & ~pl.col("first_new_high")
        & (pl.col("dist_60d_high") > 0.03)
    ).fill_null(False)
    risk_any = (
        risk_volume_spike | risk_below_ma60 | risk_boll_upper
        | risk_shrink_after_volume | risk_volume_only
    )

    vol_in_band = pl.col("vol_ratio").is_between(1.5, 3).fill_null(False)
    amt_in_band = pl.col("amount_ratio").is_between(1.5, 3).fill_null(False)
    confirmed = (
        pl.col("first_new_high") & (vol_in_band | amt_in_band) & ~risk_any
    ).fill_null(False)
    watch = (
        (pl.col("dist_60d_high") <= 0.03).fill_null(False)
        & pl.col("vol_ratio").is_between(1.2, 2).fill_null(False)
        & (pl.col("close_position") > 0.6).fill_null(False)
        & above_ma20 & above_ma60
        & ~risk_any & ~confirmed
    ).fill_null(False)
    candidate = (
        pl.col("first_new_high").fill_null(False)
        | (pl.col("dist_60d_high") <= 0.05).fill_null(False)
        | (pl.col("vol_ratio") >= 2).fill_null(False)
    )
    vetoed = (~confirmed & ~watch & candidate & risk_any).fill_null(False)

    df = df.with_columns([
        above_ma20.alias("above_ma20"),
        above_ma60.alias("above_ma60"),
        risk_volume_spike.alias("risk_volume_spike"),
        risk_below_ma60.alias("risk_below_ma60"),
        risk_boll_upper.alias("risk_boll_upper"),
        risk_shrink_after_volume.alias("risk_shrink_after_volume"),
        risk_volume_only.alias("risk_volume_only"),
    ]).with_columns(
        pl.when(confirmed).then(pl.lit("confirmed"))
        .when(watch).then(pl.lit("watch"))
        .when(vetoed).then(pl.lit("vetoed"))
        .otherwise(None)
        .alias("status"),
    )

    risk_count = pl.sum_horizontal([pl.col(key).cast(pl.Int32) for key, _ in _RISK_FLAGS])
    base = (
        pl.when(pl.col("status") == "confirmed").then(40)
        .when(pl.col("status") == "watch").then(32)
        .when(pl.col("status") == "vetoed").then(10)
        .otherwise(0)
    )
    volume_score = (
        pl.when(pl.col("vol_ratio").is_between(1.5, 3))
        .then((20 - (pl.col("vol_ratio") - 2).abs() * 10).clip(0, 20))
        .when(pl.col("vol_ratio").is_between(1.2, 1.5, closed="left"))
        .then(pl.lit(8.0))
        .when(pl.col("vol_ratio").is_between(3, 5, closed="right"))
        .then(pl.lit(6.0))
        .otherwise(0.0)
    ).fill_null(0.0)
    proximity_score = (
        15 * (1 - pl.col("dist_60d_high") / 0.05)
    ).clip(0, 15).fill_null(0.0)
    close_position_score = (
        10 * (pl.col("close_position") - 0.5) / 0.5
    ).clip(0, 10).fill_null(0.0)
    trend_score = above_ma20.cast(pl.Int32) * 5 + above_ma60.cast(pl.Int32) * 5
    amount_score = (
        pl.when(pl.col("amount_ratio").is_between(1.5, 3)).then(5).otherwise(0)
    ).fill_null(0)
    risk_penalty = (risk_count * 10).clip(0, 30)

    df = df.with_columns(
        (base + volume_score + proximity_score + close_position_score
         + trend_score + amount_score - risk_penalty)
        .clip(0, 100).round(1).alias("score"),
    )
    flag_list = pl.concat_list([
        pl.when(pl.col(key)).then(pl.lit(label)).otherwise(None)
        for key, label in _RISK_FLAGS
    ]).list.drop_nulls()
    return df.with_columns(flag_list.alias("flags"))


# ───────────────────────── 数据窗口 ─────────────────────────

def _trading_dates(repo: Any) -> list[date]:
    data_dir = getattr(getattr(repo, "store", None), "data_dir", None)
    if data_dir is None:
        return []
    try:
        return enriched_partition_dates(data_dir, "stock")
    except Exception:  # noqa: BLE001 - 目录不可读时走 repo 最新日降级
        logger.debug("capital entry: enriched partition dates unavailable", exc_info=True)
        return []


def _scan_window(repo: Any, start: date, end: date) -> pl.DataFrame:
    """仓库缓存不覆盖时的慢路径: 只读基础列并裁剪到窗口。"""
    from app.parquet import parquet_glob, scan_enriched_parquet

    data_dir = repo.store.data_dir
    return (
        scan_enriched_parquet(parquet_glob(data_dir / "kline_daily_enriched"))
        .filter((pl.col("date") >= start) & (pl.col("date") <= end))
        .select(_BASE_COLUMNS)
        .collect()
    )


def _date_bounds(repo: Any, window_days: int) -> tuple[date | None, date | None]:
    """窗口起止日: 优先按已发布交易日计数, 无分区目录时按最新日回退自然日。"""
    dates = _trading_dates(repo)
    if dates:
        return dates[max(0, len(dates) - window_days)], dates[-1]
    latest = None
    getter = getattr(repo, "get_enriched_latest", None)
    if callable(getter):
        try:
            _frame, latest = getter()
        except Exception:  # noqa: BLE001
            latest = None
    if latest is None:
        return None, None
    return latest - timedelta(days=window_days * 2), latest


def load_window(repo: Any, *, window_days: int = WINDOW_DAYS) -> pl.DataFrame:
    """读取最近 ``window_days`` 个交易日的基础行情（交易日语义, 优先仓库内存缓存）。"""
    start, end = _date_bounds(repo, window_days)
    if start is None or end is None:
        return pl.DataFrame()

    df = None
    get_range = getattr(repo, "get_enriched_range", None)
    if callable(get_range):
        # 先看内存历史缓存是否已覆盖: 未覆盖时直接读 parquet 降级, 避免在
        # 请求线程触发 300 天全量指标重算（冷缓存首访可能 50s+）。
        span_getter = getattr(repo, "get_enriched_history_span", None)
        covered = True
        if callable(span_getter):
            try:
                span = span_getter()
                covered = span is not None and span[0] <= start and span[1] >= end
            except Exception:  # noqa: BLE001
                covered = True
        if covered:
            try:
                df = get_range(start, end, columns=_BASE_COLUMNS)
            except Exception:  # noqa: BLE001 - 缓存失败不应让页面整体不可用
                logger.debug("capital entry: enriched range unavailable", exc_info=True)
                df = None
    if df is None or df.is_empty():
        try:
            df = _scan_window(repo, start, end)
        except Exception:  # noqa: BLE001
            logger.warning("capital entry: scan enriched failed", exc_info=True)
            return pl.DataFrame()
    if df.is_empty():
        return df
    return df.select([c for c in _BASE_COLUMNS if c in df.columns])


def _name_map(repo: Any) -> dict[str, str]:
    getter = getattr(repo, "get_instruments", None)
    if not callable(getter):
        return {}
    try:
        inst = getter()
    except Exception:  # noqa: BLE001
        return {}
    if inst.is_empty() or "symbol" not in inst.columns or "name" not in inst.columns:
        return {}
    return {
        str(symbol): str(name)
        for symbol, name in zip(inst["symbol"].to_list(), inst["name"].to_list(), strict=False)
        if symbol and name
    }


# ───────────────────────── 监控池 ─────────────────────────

def _clean_symbols(symbols: Iterable[Any]) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in symbols:
        symbol = str(raw or "").strip().upper()
        if not symbol or symbol in seen or len(symbol) > 32:
            continue
        seen.add(symbol)
        cleaned.append(symbol)
        if len(cleaned) >= _WATCH_POOL_MAX:
            break
    return cleaned


def get_watch_pool() -> list[str]:
    """读取用户监控池（存于 data/user_data/preferences.json）。"""
    raw = preferences.load().get(_WATCH_POOL_KEY)
    return _clean_symbols(raw if isinstance(raw, list) else [])


def set_watch_pool(symbols: Iterable[Any]) -> list[str]:
    cleaned = _clean_symbols(symbols)
    preferences.save({_WATCH_POOL_KEY: cleaned})
    return cleaned


# ───────────────────────── 页面接口 ─────────────────────────

def _row_dict(row: dict[str, Any], names: dict[str, str], pool: set[str]) -> dict[str, Any]:
    def ratio(key: str, digits: int = 6) -> float | None:
        value = row.get(key)
        return None if value is None else round(float(value), digits)

    status = row.get("status")
    return {
        "symbol": row.get("symbol"),
        "name": names.get(str(row.get("symbol")), ""),
        "date": row["date"].isoformat() if row.get("date") else None,
        "close": row.get("close"),
        "change_pct": ratio("change_pct"),
        "dist_60d_high": ratio("dist_60d_high"),
        "vol_ratio": ratio("vol_ratio", 3),
        "amount_ratio": ratio("amount_ratio", 3),
        "close_position": ratio("close_position", 4),
        "above_ma20": bool(row.get("above_ma20")),
        "above_ma60": bool(row.get("above_ma60")),
        "status": status,
        "status_label": STATUS_LABELS.get(status or "", ""),
        "score": row.get("score"),
        "flags": row.get("flags") or [],
        "in_pool": str(row.get("symbol")) in pool,
        # v2 预留: 东财 fund_flow 二次确认, 未接入时为 null。
        "main_net_inflow_5d": None,
    }


def scan(
    repo: Any,
    *,
    status: str | None = None,
    pool_only: bool = False,
    limit: int = 500,
) -> dict[str, Any]:
    """全市场最新交易日扫描, 返回三类状态候选行。"""
    pool = get_watch_pool()
    pool_set = set(pool)
    window = load_window(repo)
    if window.is_empty() or "close" not in window.columns:
        return {
            "as_of": None, "price_basis": "daily_close", "criteria_version": CRITERIA_VERSION,
            "data_note": "暂无日线数据, 无法计算资金起量信号。",
            "counts": {}, "total": 0, "watch_pool": pool, "rows": [],
        }

    scored = classify(window)
    as_of = scored["date"].max()
    latest = scored.filter(pl.col("date") == as_of)
    names = _name_map(repo)
    counts: dict[str, int] = {}
    for key in ("confirmed", "watch", "vetoed"):
        counts[key] = latest.filter(pl.col("status") == key).height

    rows_df = latest.filter(pl.col("status").is_not_null())
    if status in STATUS_LABELS:
        rows_df = rows_df.filter(pl.col("status") == status)
    if pool_only:
        rows_df = rows_df.filter(pl.col("symbol").is_in(pool))
    rows_df = rows_df.sort(["score", "symbol"], descending=[True, False]).head(max(1, limit))
    rows = [_row_dict(row, names, pool_set) for row in rows_df.iter_rows(named=True)]

    return {
        "as_of": as_of.isoformat() if as_of else None,
        "price_basis": "daily_close",
        "criteria_version": CRITERIA_VERSION,
        "data_note": (
            f"按最新日线收盘数据计算（{as_of.isoformat() if as_of else '--'}）。"
            "交易时段页面每 60 秒自动刷新, 有新日线或实时快照落盘后更新; "
            "仅用日线时不会叠加盘中实时价。"
        ),
        "counts": counts,
        "total": sum(counts.values()),
        "watch_pool": pool,
        "rows": rows,
    }


def history(repo: Any, symbol: str, *, days: int = HISTORY_DAYS) -> dict[str, Any]:
    """单只标的近 ``days`` 个交易日的信号历史（只返回有状态的日期）。"""
    symbol = str(symbol or "").strip().upper()
    result: dict[str, Any] = {
        "symbol": symbol, "name": "", "as_of": None,
        "criteria_version": CRITERIA_VERSION, "rows": [],
    }
    if not symbol:
        return result

    dates = _trading_dates(repo)
    end = dates[-1] if dates else None
    start = None
    if dates:
        start = dates[max(0, len(dates) - (days + 70))]
    else:
        start, end = _date_bounds(repo, days + 70)
    df = pl.DataFrame()
    get_daily = getattr(repo, "get_daily", None)
    if callable(get_daily) and end is not None and start is not None:
        try:
            df = get_daily(symbol, start, end, columns=["date", "open", "high", "low", "close", "volume", "amount"])
        except Exception:  # noqa: BLE001 - 单股详情失败按空历史展示
            logger.debug("capital entry: daily history unavailable for %s", symbol, exc_info=True)
            df = pl.DataFrame()
    if (df is None or df.is_empty()) and end is not None and start is not None:
        window = load_window(repo)
        if not window.is_empty():
            df = window.filter(pl.col("symbol") == symbol)

    names = _name_map(repo)
    result["name"] = names.get(symbol, "")
    if df is None or df.is_empty():
        return result
    if "symbol" not in df.columns:
        df = df.with_columns(pl.lit(symbol).alias("symbol"))

    scored = classify(df.filter(pl.col("symbol") == symbol))
    if scored.is_empty():
        return result
    result["as_of"] = scored["date"].max().isoformat() if scored["date"].max() else None
    rows_df = scored.filter(pl.col("status").is_not_null()).tail(max(1, days))
    pool_set = set(get_watch_pool())
    result["rows"] = [_row_dict(row, names, pool_set) for row in rows_df.iter_rows(named=True)]
    return result
