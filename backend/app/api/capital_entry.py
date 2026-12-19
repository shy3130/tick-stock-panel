"""资金起量监控 API。

- /scan: 最新交易日全市场三类状态候选（按状态筛选、仅看监控池）
- /history/{symbol}: 单股信号历史
- /watch-pool: 用户监控池读写（存 data/user_data）
"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field

from app.services import capital_entry

router = APIRouter(prefix="/api/capital-entry", tags=["capital-entry"])


class WatchPoolBody(BaseModel):
    symbols: list[str] = Field(default_factory=list)


@router.get("/scan")
def scan(
    request: Request,
    status: Literal["watch", "confirmed", "vetoed"] | None = Query(None),
    pool_only: bool = Query(False),
    limit: int = Query(500, ge=1, le=2000),
):
    """最新交易日扫描: 疑似起量 / 确认入场 / 否决 候选行。"""
    return capital_entry.scan(
        request.app.state.repo, status=status, pool_only=pool_only, limit=limit,
    )


@router.get("/history/{symbol}")
def history(
    request: Request,
    symbol: str,
    days: int = Query(capital_entry.HISTORY_DAYS, ge=20, le=250),
):
    """单股近 N 个交易日的信号历史（只返回有状态的日期）。"""
    return capital_entry.history(request.app.state.repo, symbol, days=days)


@router.get("/watch-pool")
def get_watch_pool():
    return {"symbols": capital_entry.get_watch_pool()}


@router.put("/watch-pool")
def put_watch_pool(body: WatchPoolBody):
    return {"symbols": capital_entry.set_watch_pool(body.symbols)}
