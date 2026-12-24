"""竞价数据集 API — 标准路由 (Cap.AUCTION_PROCESS / AUCTION_MATCH 门控语义)。

竞价是插件专属数据集 (TickFlow 不提供): 生效源按 preferences 路由, 无可用源时
503 明说, 不静默返回空。行结构对齐 ext_auction_process 采集器落盘口径:
time / kind(process|match) / price / matched_volume / unmatched_volume /
unmatched_dir / order_count / collected_at。
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Query

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auction", tags=["auction"])


def _resolve_provider(dataset: str) -> str:
    """竞价数据集的生效源; 无可用源抛 503 (独立状态, 不伪装成空数据)。"""
    from app.data_providers import custom as custom_sources
    from app.services import preferences

    getter = (preferences.get_auction_process_provider if dataset == "auction_process"
              else preferences.get_auction_match_provider)
    provider = getter()
    if provider == "tickflow" or not custom_sources.provider_has_dataset(provider, dataset):
        raise HTTPException(
            status_code=503,
            detail=(
                f"竞价数据集 {dataset} 无可用数据源 (当前生效: {provider or 'tickflow'})。"
                "TickFlow 不提供竞价数据; 请安装并路由声明该数据集的插件"
                " (如 eltdx_rpc: 设置 → 数据源 → 竞价过程/竞价撮合)。"
            ),
        )
    return provider


def _parse_date(date: str | None) -> str | None:
    if date in (None, ""):
        return None
    text = str(date).strip()
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        return text
    raise HTTPException(status_code=400, detail=f"date 需为 YYYY-MM-DD, 得到: {date!r}")


def _call(dataset: str, method: str, *args: Any) -> tuple[str, list[dict]]:
    from app.data_providers import custom as custom_sources
    from app.data_providers.base import ProviderRequestError

    provider_name = _resolve_provider(dataset)
    provider = custom_sources.get_provider(provider_name)
    try:
        rows = getattr(provider, method)(*args)
    except ProviderRequestError as exc:
        raise HTTPException(
            status_code=502, detail=f"竞价数据源 {provider_name} 请求失败: {exc}") from exc
    if rows is None:
        raise HTTPException(
            status_code=502, detail=f"竞价数据源 {provider_name} 返回未知状态 (None)")
    return provider_name, [r for r in rows if isinstance(r, dict)]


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
