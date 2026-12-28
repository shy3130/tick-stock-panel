"""指数 API (核心四只固定清单, 浏览/搜索全量指数已下线; 仅保留详情读数与同步)。"""
from __future__ import annotations

import logging
import math
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

import polars as pl
from fastapi import APIRouter, HTTPException, Query, Request

from app.data_providers.capability_set import Cap
from app.indicators.pipeline import compute_enriched
from app.market_time import cn_now, cn_today
from app.services import (
    index_equal_weight,
    index_sync,
    kline_sync,
    preferences,
    trading_day,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/index", tags=["index"])

# 指数分钟结果进程内缓存: 吸收板块切换卡片/指数页轮询与重挂载的重复请求
_INDEX_MINUTE_CACHE_TTL = 10.0
_INDEX_MINUTE_CACHE_MAX = 32
_index_minute_cache: dict[tuple[str, str, str], tuple[float, pl.DataFrame]] = {}
_index_minute_cache_lock = threading.Lock()


def _index_info(repo, symbol: str) -> dict:
    df = repo.get_index_instruments()
    if df.is_empty() or "symbol" not in df.columns:
        return {}
    hit = df.filter(pl.col("symbol") == symbol).head(1)
    if hit.is_empty():
        return {}
    return hit.to_dicts()[0]



@router.get("/daily")
def get_index_daily(
    request: Request,
    symbol: str = Query(..., description="指数代码, 如 000001.SH"),
    days: int = Query(120, ge=10, le=2000),
    start_date: Optional[str] = Query(None, description="起始日期 YYYY-MM-DD, 优先于 days"),
    end_date: Optional[str] = Query(None, description="截止日期 YYYY-MM-DD, 默认今天"),
):
    """读取指数日 K。指数数据使用独立 kline_index_* parquet。"""
    repo = request.app.state.repo
    # 未传 end_date 时用北京今天。实时注入只在内存缓存命中时补当日 K,
    # 缓存冷时 parquet 当日行能否进结果取决于这个窗口右端。
    end = date.fromisoformat(end_date) if end_date else cn_today()
    start = date.fromisoformat(start_date) if start_date else end - timedelta(days=days)
    info = _index_info(repo, symbol)

    df = repo.get_index_daily(symbol, start, end)
    if not df.is_empty():
        from app.api.kline import _maybe_inject_live_candle
        rows = _maybe_inject_live_candle(request, symbol, df.to_dicts(), "index")
        return {"symbol": symbol, "name": info.get("name"), "index_info": info, "rows": rows, "source": "index_enriched"}

    capset = request.app.state.capabilities
    if not capset.has(Cap.KLINE_DAILY_BATCH):
        return {"symbol": symbol, "name": info.get("name"), "index_info": info, "rows": [], "source": "none"}

    try:
        raw = kline_sync.sync_daily_batch([symbol], count=days + 150)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"TickFlow fetch failed: {e}") from e
    if raw.is_empty():
        return {"symbol": symbol, "name": info.get("name"), "index_info": info, "rows": [], "source": "none"}

    enriched = compute_enriched(raw, factors=None, instruments=None)
    rows = enriched.filter((pl.col("date") >= start) & (pl.col("date") <= end)).to_dicts()
    return {"symbol": symbol, "name": info.get("name"), "index_info": info, "rows": rows, "source": "live"}


def _index_prev_close(repo, symbol: str, day: date) -> float | None:
    """读取指数目标交易日前最近一根日K收盘价，缺失或异常时返回 None。"""
    try:
        daily = repo.get_index_daily(symbol, day - timedelta(days=30), day, columns=["date", "close"])
        if daily.is_empty() or "date" not in daily.columns or "close" not in daily.columns:
            return None
        prev_df = daily.filter(pl.col("date") < day).sort("date")
        if prev_df.is_empty():
            return None
        val = float(prev_df["close"][-1])
        return val if math.isfinite(val) and val > 0 else None
    except Exception:  # noqa: BLE001 — 昨收缺失时继续返回分时
        logger.debug("指数昨收不可用 %s %s", symbol, day, exc_info=True)
        return None


@router.get("/minute")
def get_index_minute(
    request: Request,
    symbol: str = Query(..., description="指数代码, 如 000001.SH"),
    trade_date: date | None = Query(None, alias="date", description="交易日期, 休市时默认最近本地指数交易日"),
    equal_weight: bool = False,
):
    """实时读取指数分钟 K。不写入股票分钟 parquet。

    历史深度由当前分钟源决定, 显式日期不会因空数据而替换。
    未指定日期且确认休市时使用最近本地指数日 K 的日期。
    结果带 10s 进程内缓存, 不同指数、日期和分钟源分别缓存。
    """
    repo = request.app.state.repo
    capset = request.app.state.capabilities
    info = _index_info(repo, symbol)
    today = cn_today()
    day = trade_date or today
    if trade_date is None and trading_day.is_trading_day() is False:
        daily = repo.get_index_daily(symbol, today - timedelta(days=366), today, columns=["date"])
        if not daily.is_empty():
            day = daily["date"].max() or today
    include_equal_weight = equal_weight is True
    if day > today:
        payload = {
            "symbol": symbol,
            "name": info.get("name"),
            "index_info": info,
            "date": str(day),
            "rows": [],
            "source": "future",
        }
        if include_equal_weight:
            payload["equal_weight_enabled"] = preferences.get_index_intraday_equal_weight_enabled()
            payload["equal_weight_rows"] = []
            payload["prev_close"] = None
        return payload
    cache_key = (symbol, day.isoformat(), kline_sync._selected_minute_provider_name())
    now = time.monotonic()
    with _index_minute_cache_lock:
        hit = _index_minute_cache.get(cache_key)
    if hit is not None and now - hit[0] < _INDEX_MINUTE_CACHE_TTL:
        df = hit[1]
    else:
        df = kline_sync.fetch_minute_single(symbol, day, asset_type="index", capset=capset)
        with _index_minute_cache_lock:
            _index_minute_cache[cache_key] = (time.monotonic(), df)
            while len(_index_minute_cache) > _INDEX_MINUTE_CACHE_MAX:
                oldest = min(_index_minute_cache, key=lambda k: _index_minute_cache[k][0])
                del _index_minute_cache[oldest]
    payload = {
        "symbol": symbol,
        "name": info.get("name"),
        "index_info": info,
        "date": str(day),
        "rows": df.to_dicts(),
        "source": "live" if not df.is_empty() else "none",
    }
    if include_equal_weight:
        ew_enabled = preferences.get_index_intraday_equal_weight_enabled()
        ew_rows: list[dict] = []
        if ew_enabled and not df.is_empty():
            data_dir = getattr(getattr(repo, "store", None), "data_dir", None)
            if data_dir is not None:
                try:
                    pending = repo.get_pending_stock_minutes(day)
                    ew_rows = index_equal_weight.get_index_equal_weight_intraday(
                        Path(data_dir), symbol, day.isoformat(), pending=pending,
                    )
                except Exception:  # noqa: BLE001 — 个股数据异常不阻断指数行情
                    logger.warning("等权分时不可用，保留指数分时 %s %s", symbol, day, exc_info=True)
        payload["equal_weight_enabled"] = ew_enabled
        payload["equal_weight_rows"] = ew_rows
        payload["prev_close"] = _index_prev_close(repo, symbol, day)
    return payload


@router.post("/sync_instruments")
def sync_index_instruments(request: Request):
    """同步 CN_Index 指数标的列表。"""
    repo = request.app.state.repo
    count = index_sync.sync_index_instruments(repo, pull_etf=False)
    return {"status": "ok", "count": count}


@router.post("/sync_daily")
def sync_index_daily(
    request: Request,
    days: int = Query(365, ge=30, le=5000),
):
    """同步指数日K到独立 parquet。"""
    repo = request.app.state.repo
    capset = request.app.state.capabilities
    if not kline_sync.daily_batch_available(capset):
        raise HTTPException(status_code=403, detail="请配置可用的批量日K数据源")
    end = cn_now()
    start = end - timedelta(days=days)
    count = index_sync.sync_index_instruments(repo, pull_etf=False)
    try:
        coverage = {}
        rows = index_sync.sync_and_persist_index_daily(
            repo, capset, start_date=start, end_date=end, coverage=coverage,
        )
    except kline_sync.ProviderRequestError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    status = "partial" if coverage.get("status") == "partial" else "ok" if rows else "empty"
    return {"status": status, "index_count": count, "rows_written": rows, "custom_coverage": coverage or None}
