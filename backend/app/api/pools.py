"""四池 API — 池列表与池内表格(平台内自算评分)。

成员/入池价来自 Hermes trading_context SOT, 计算委托 pools_builder;
本层保持薄: 参数校验 + 未知池 404, 不做业务计算。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Request

from app.services import pools_builder

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/pools", tags=["pools"])


@router.get("")
def list_pools():
    """池列表 + 生成时间。文件缺失/池空返回空列表 (不抛 500)。"""
    return pools_builder.load_pools()


@router.get("/{pool_name}/rows")
def get_pool_rows(pool_name: str, request: Request):
    """池内表格行 (评分/入池价/现价等), 服务层带 TTL 缓存。"""
    try:
        return pools_builder.build_pool_rows(
            pool_name,
            request.app.state.repo.store.data_dir,
            etf_symbols=request.app.state.repo.get_etf_symbol_set(),
        )
    except KeyError:
        raise HTTPException(status_code=404, detail=f"未知池: {pool_name}") from None
