"""竞价数据集 API — 标准路由 (Cap.AUCTION_PROCESS / AUCTION_MATCH 门控语义)。

竞价是插件专属数据集 (TickFlow 不提供): 生效源按 preferences 路由, 无可用源时
503 明说, 不静默返回空。行结构对齐 ext_auction_process 采集器落盘口径:
time / kind(process|match) / price / matched_volume / unmatched_volume /
unmatched_dir / order_count / collected_at。
"""
from __future__ import annotations

import logging
from datetime import date as calendar_date
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from app.data_providers.capabilities import resolve_capability_sources

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auction", tags=["auction"])


def _resolve_provider(dataset: str) -> str:
    """竞价数据集的生效源; 无可用源抛 503 (独立状态, 不伪装成空数据)。"""
    route = next(row for row in resolve_capability_sources() if row["id"] == dataset)
    provider = route["source"]
    if not route["usable"]:
        raise HTTPException(
            status_code=503,
            detail=(
                f"竞价数据集 {dataset} 无可用数据源 (当前生效: {provider or 'tickflow'})。"
                "请在设置 → 数据源中配置并选择支持该数据集的可用插件。"
            ),
        )
    return provider


def _parse_date(date: str | None) -> str | None:
    if date in (None, ""):
        return None
    text = date.strip()
    try:
        if calendar_date.fromisoformat(text).isoformat() == text:
            return text
    except ValueError:
        pass
    raise HTTPException(status_code=400, detail=f"date 需为 YYYY-MM-DD, 得到: {date!r}")


def _call(dataset: str, method: str, *args: Any) -> tuple[str, list[dict]]:
    from app.data_providers import custom as custom_sources
    from app.data_providers.base import ProviderRequestError

    provider_name = _resolve_provider(dataset)
    try:
        provider = custom_sources.get_provider(provider_name)
        rows = getattr(provider, method)(*args)
    except ProviderRequestError as exc:
        raise HTTPException(
            status_code=502, detail=f"竞价数据源 {provider_name} 请求失败: {exc}") from exc
    except Exception as exc:
        logger.warning("竞价数据源 %s 调用 %s 失败 (%s)", provider_name, method, type(exc).__name__)
        raise HTTPException(status_code=502, detail=f"竞价数据源 {provider_name} 请求失败") from exc
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise HTTPException(
            status_code=502, detail=f"竞价数据源 {provider_name} 应返回字典列表")
    return provider_name, rows


@router.get("/process")
def auction_process(
    symbol: str = Query(..., min_length=6, max_length=12),
    date: str | None = None,
) -> dict:
    """单标的某交易日完整竞价过程 (09:15-09:25 逐笔 + 09:25 撮合行)。"""
    day = _parse_date(date)
    provider_name, rows = _call("auction_process", "get_auction_process", symbol.strip().upper(), day)
    n_match = sum(1 for r in rows if r.get("kind") == "match")
    return {
        "provider": provider_name,
        "dataset": "auction_process",
        "symbol": symbol.strip().upper(),
        "date": day,
        "count": len(rows),
        "match_rows": n_match,
        "rows": rows,
    }


@router.get("/match")
def auction_match(
    symbols: str = Query(..., min_length=6, max_length=2000),
    date: str | None = None,
) -> dict:
    """标的列表某交易日 09:25 竞价撮合终态。"""
    day = _parse_date(date)
    sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    if not sym_list:
        raise HTTPException(status_code=400, detail="symbols 不能为空")
    provider_name, rows = _call("auction_match", "get_auction_match", sym_list, day)
    return {
        "provider": provider_name,
        "dataset": "auction_match",
        "symbols": sym_list,
        "date": day,
        "count": len(rows),
        "rows": rows,
    }
