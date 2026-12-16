"""全局 HTTP 异常处理器注册。"""
from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.data_providers.base import ProviderRequestError
from app.data_providers.capability_set import CapabilityDenied
from app.services.daily_health import DailyIntegrityError
from app.services.heavy_job_limiter import HeavyJobLimitTimeoutError
from app.services.shared_work import WorkBusyError


async def shared_work_busy_handler(request: Request, exc: WorkBusyError) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={"detail": str(exc), "code": "work_busy"},
        headers={"Retry-After": "3"},
    )


async def capability_denied_handler(request: Request, exc: CapabilityDenied) -> JSONResponse:
    return JSONResponse(
        status_code=403,
        content={"detail": str(exc), "suggestion": exc.suggestion},
    )


async def daily_integrity_error_handler(request: Request, exc: DailyIntegrityError) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={"detail": str(exc), "code": "daily_integrity"},
    )


async def provider_request_error_handler(request: Request, exc: ProviderRequestError) -> JSONResponse:
    return JSONResponse(
        status_code=502,
        content={"detail": str(exc), "code": "provider_request"},
    )


def register_exception_handlers(app: FastAPI) -> None:
    """将业务与门控异常统一映射为规范 HTTP 状态码。"""
    app.add_exception_handler(WorkBusyError, shared_work_busy_handler)
    app.add_exception_handler(HeavyJobLimitTimeoutError, shared_work_busy_handler)
    app.add_exception_handler(CapabilityDenied, capability_denied_handler)
    app.add_exception_handler(DailyIntegrityError, daily_integrity_error_handler)
    app.add_exception_handler(ProviderRequestError, provider_request_error_handler)
