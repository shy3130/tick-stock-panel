"""回测接口层聚合路由。

新增路由只在新文件里通过 ``APIRouter.include_router`` 挂载，统一前缀 ``/api/v1/backtest``；
不修改现有 ``app/api/*`` 路由文件与 ``app/main.py``。
"""
from __future__ import annotations

from fastapi import APIRouter

from app.backtest.api import signal_freeze

router = APIRouter()
router.include_router(signal_freeze.router)

__all__ = ["router", "signal_freeze"]
