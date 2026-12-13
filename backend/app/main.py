"""FastAPI 入口。"""
from __future__ import annotations

import logging
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI

from app import __version__
from app.bootstrap.errors import (
    capability_denied_handler,
    daily_integrity_error_handler,
    provider_request_error_handler,
    register_exception_handlers,
    shared_work_busy_handler,
)
from app.bootstrap.lifespan import run_application_lifespan
from app.bootstrap.middleware import (
    auth_middleware,
    register_middlewares,
    workload_middleware,
)
from app.bootstrap.routers import register_routers
from app.bootstrap.static import _register_static_routes
from app.config import settings
from app.repository import DataStore, KlineRepository
from app.services.mining_process_lock import MiningProcessLock, MiningProcessLockError
from app.services.quote_service import QuoteService

logging.basicConfig(
    level=settings.log_level,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

# 追加文件日志: uvicorn (含 --reload 开发模式) 默认只有 StreamHandler, 同步/管道等
# 运行时日志仅出现在 dev 终端, 关掉或滚屏后即丢失, 排查「同步后日志没落」时无处可查。
# 落盘到 data/logs/backend.log 与桌面版 (desktop.py:_setup_logging → logs/desktop.log)
# 行为对齐, 事后可查。桌面版 (frozen) 已由 desktop.py 写 desktop.log, 此处跳过避免
# 重复落盘; 大小切割与旧位置迁移见 app/logfile.py。
if not getattr(sys, "frozen", False):
    from app.logfile import attach_rotating_log

    attach_rotating_log("backend.log", max_mb=10, backup_count=3)


@asynccontextmanager
async def _application_lifespan(app: FastAPI):
    async with run_application_lifespan(
        app,
        data_store_cls=DataStore,
        repository_cls=KlineRepository,
        quote_service_cls=QuoteService,
        log=logger,
    ):
        yield


@asynccontextmanager
async def lifespan(app: FastAPI):
    mining_process_lock = MiningProcessLock(settings.data_dir)
    lock_acquired = True
    try:
        mining_process_lock.acquire()
    except MiningProcessLockError:
        # 撞锁不再让整个后端起不来 (典型: 旧实例挂死在 shutdown 持锁不放):
        # 面板以降级模式启动 — 挖掘启动入口返回 409, 用户可在挖掘页查看
        # 持有者并 (满足陈旧判定时) 强制释放, 之后自动恢复。
        lock_acquired = False
        logger.warning(
            "挖掘锁被其他进程占用, 面板以降级模式启动 (挖掘功能暂不可用; "
            "可在挖掘页查看锁状态并强制释放)"
        )
    app.state.mining_process_lock = mining_process_lock
    app.state.mining_lock_acquired = lock_acquired
    try:
        async with _application_lifespan(app):
            yield
    finally:
        # 用 lock.acquired 而非启动时的 flag: 强制释放接管后同样要在退出时释放
        if mining_process_lock.acquired:
            mining_process_lock.release()


app = FastAPI(
    title="Tick Stock Panel",
    version=__version__,
    description="A 股策略 + 回测面板 — TickFlow 适配",
    lifespan=lifespan,
)

register_exception_handlers(app)
register_middlewares(app)
register_routers(app)

_static = Path(settings.static_dir)
if _static.exists():
    _register_static_routes(app, _static)

__all__ = [
    "DataStore",
    "KlineRepository",
    "MiningProcessLock",
    "QuoteService",
    "_application_lifespan",
    "_register_static_routes",
    "app",
    "auth_middleware",
    "capability_denied_handler",
    "daily_integrity_error_handler",
    "lifespan",
    "provider_request_error_handler",
    "shared_work_busy_handler",
    "workload_middleware",
]
