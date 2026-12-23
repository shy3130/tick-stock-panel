"""HTTP 中间件：性能埋点、访问认证、API Token 网关与 CORS。"""
from __future__ import annotations

import time

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api import auth as auth_api
from app.config import settings

# CORS 允许来源白名单: 默认为空 (仅同源访问, 防止任意恶意网页跨域读/写本机面板)。
# 生产/桌面/Docker/Vite 代理均天然同源; 确有独立外部前端需求时通过 CORS_ALLOW_ORIGINS 配置。
_CORS_ALLOW_ORIGINS = tuple(
    origin.strip().rstrip("/")
    for origin in settings.cors_allow_origins.split(",")
    if origin.strip() and origin.strip() != "*"
)
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# 访问认证白名单: /api/auth/* (设密码/登录本身)、/health 等探活。
_AUTH_WHITELIST_PREFIX = ("/api/auth/",)
_AUTH_WHITELIST_EXACT = (
    "/health",
    "/api/health",
    "/openapi.json",
    "/api/openapi.json",
    "/docs",
    "/redoc",
    # SSE 事件流: EventSource 带不了 Authorization 头, 凭证即 query 里的
    # 一次性票据, 端点内校验 (api/events.py); POST /api/events/ticket 不在
    # 白名单, 仍走网关 Bearer 通道
    "/api/events",
)


async def workload_middleware(request: Request, call_next):
    from app.services.workload import workload

    group = next(
        (
            name
            for name in ("screener", "kline", "overview", "watchlist", "backtest")
            if request.url.path == f"/api/{name}" or request.url.path.startswith(f"/api/{name}/")
        ),
        None,
    )
    if group is None:
        return await call_next(request)
    started = time.perf_counter()
    try:
        return await call_next(request)
    finally:
        workload.record(f"http.{group}", "request", elapsed_s=time.perf_counter() - started)


async def auth_middleware(request: Request, call_next):
    path = request.url.path
    # 仅 /api/ 走认证; 静态资源(前端页面/assets)放行, 由前端处理跳转
    if not path.startswith("/api/"):
        return await call_next(request)
    # CORS 预检不带凭据, 直接放行 (CORSMiddleware 在外层应答)
    if request.method == "OPTIONS":
        return await call_next(request)
    # 防跨站写请求 (CSRF / 恶意网页直打本机面板): 非 Bearer 写操作拒绝跨站 Origin / Sec-Fetch-Site
    authz = request.headers.get("authorization", "")
    if (
        request.method in _MUTATING_METHODS
        and not authz.startswith("Bearer ")
        and auth_api.is_cross_origin_request(request, _CORS_ALLOW_ORIGINS)
    ):
        return JSONResponse(status_code=403, content={"detail": "拒绝跨站写请求"})
    # 白名单放行(设密码/登录/探活本身不拦)
    if path.startswith(_AUTH_WHITELIST_PREFIX) or path in _AUTH_WHITELIST_EXACT:
        return await call_next(request)

    # ── API Token 通道 (外部调用方; 与密码会话并行, 见 open-platform-plan §4) ──
    if authz.startswith("Bearer "):
        from app.services import api_gateway, api_tokens

        # 网络门禁先行: 默认仅本机/内网可调 Token 通道 (API_TOKEN_LOCAL_ONLY=0 放开);
        # 先于 evaluate 拦截 → 不消耗限流额度, 公网探测者也拿不到 Token 有效性信号
        gate = api_gateway.token_network_verdict(auth_api._client_ip(request))
        if gate is not None:
            return JSONResponse(
                status_code=gate["status"],
                content={"detail": gate["detail"]},
            )
        # 本机 MCP 必须直连。即使转发的源地址为回环，也不信任代理请求。
        plaintext = authz[len("Bearer ") :].strip()
        direct_loopback = False
        if plaintext.startswith(api_tokens.MCP_TOKEN_PREFIX):
            direct_loopback = auth_api._is_local_setup(request) and not any(
                name in {"forwarded", "via", "x-real-ip"} or name.startswith("x-forwarded-")
                for name in request.headers
            )
        verdict = api_gateway.evaluate(
            settings.data_dir,
            request.method,
            path,
            plaintext,
            direct_loopback=direct_loopback,
        )
        if verdict["status"] is not None:
            return JSONResponse(
                status_code=verdict["status"],
                content={"detail": verdict["detail"]},
                headers=verdict["headers"],
            )
        response = await call_next(request)
        for k, v in verdict["headers"].items():
            response.headers[k] = v
        return response

    from app.services import auth as auth_service

    # 情况 1+2: 未设密码
    if not auth_service.is_configured():
        # 本机/内网 → 放行(服务器主人可访问, 并去 /login 设密码)
        if auth_api._is_local_network(auth_api._client_ip(request)):
            return await call_next(request)
        # 公网 → 拒绝。不裸奔, 也不给公网设密码的机会(防抢占)
        return JSONResponse(
            status_code=403,
            content={
                "detail": "面板尚未初始化访问密码,请通过 SSH/本机浏览器访问以设置密码",
                "code": "NOT_INITIALIZED",
            },
        )

    # 情况 3: 已设密码, 检查会话
    token = request.cookies.get(auth_api.COOKIE_NAME)
    if token and auth_service.is_valid_session(token):
        return await call_next(request)
    # 未登录: 401(前端跳登录页)
    return JSONResponse(status_code=401, content={"detail": "未登录或会话已过期"})


def register_middlewares(app: FastAPI) -> None:
    """按既有顺序挂载性能统计、认证与可选 CORS 中间件。"""
    app.middleware("http")(workload_middleware)
    app.middleware("http")(auth_middleware)
    if _CORS_ALLOW_ORIGINS:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(_CORS_ALLOW_ORIGINS),
            allow_credentials=False,
            allow_methods=["*"],
            allow_headers=["*"],
        )
