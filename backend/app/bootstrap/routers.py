"""核心路由注册、后端二开路由挂载与 OpenAPI Tier A 契约视图。"""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from app.api import (
    abnormal,
    alerts,
    analysis,
    backtest,
    chart_indicators,
    config_backup,
    data,
    definitions,
    engine_jobs,
    events,
    ext_data,
    ext_pages,
    factors,
    financials,
    guardian,
    import_center,
    indices,
    intraday,
    kline,
    kronos,
    lab,
    lots,
    market_recap,
    mining,
    monitor_rules,
    overview,
    pages_admin,
    paper,
    pipeline,
    position_policies,
    regime,
    rps,
    screener,
    sector_rotation,
    signals,
    stock_analysis,
    strategy,
    strategy_pool,
    task_registry,
    watchlist,
)
from app.api import auth as auth_api
from app.api import settings as settings_api
from app.api import upgrade_guard as upgrade_guard_api
from app.api.routes import router as core_router
from app.extensions.loader import configure_backend_extensions

CORE_ROUTERS = (
    # 核心与认证
    core_router,
    auth_api.router,
    # 行情、图表与自选
    kline.router,
    chart_indicators.router,
    watchlist.router,
    intraday.router,
    indices.router,
    overview.router,
    # 选股、回测、因子与挖掘
    screener.router,
    backtest.router,
    factors.router,
    definitions.router,
    mining.router,
    guardian.router,
    lab.router,
    # 市场分析与监控
    pages_admin.router,
    paper.router,
    abnormal.router,
    regime.router,
    analysis.router,
    rps.router,
    sector_rotation.router,
    stock_analysis.router,
    kronos.router,                # 本地特性: Kronos 量价预测, 上游无此路由
    market_recap.router,
    # 数据管道、扩展数据与引擎任务
    pipeline.router,
    position_policies.router,
    data.router,
    ext_data.router,
    ext_pages.router,
    task_registry.router,
    engine_jobs.router,
    financials.router,
    # 策略、信号、告警与系统设置
    settings_api.router,
    upgrade_guard_api.router,
    strategy.router,
    strategy_pool.router,
    signals.router,
    monitor_rules.router,
    config_backup.router,
    import_center.router,
    lots.router,
    alerts.router,
    events.router,
)


def register_routers(app: FastAPI) -> None:
    """挂载全部核心路由、源码二开路由以及 /api/openapi.json 契约视图。"""
    for router in CORE_ROUTERS:
        app.include_router(router)

    # 二次开发路由与小粒度策略在所有核心路由后注册, 禁止覆盖核心路径。
    extension_registry, extension_load_errors = configure_backend_extensions(app)
    app.state.extension_registry = extension_registry
    app.state.extension_load_errors = extension_load_errors

    @app.get("/api/openapi.json", include_in_schema=False)
    async def openapi_contract_view(tier: str = "a"):
        """Tier A 契约视图: 只保留对外开放 (Token 可达) 的端点 = 稳定承诺面。

        开放清单的权威来源是 api_gateway 的规则表 — 规则表即契约, 单源维护。
        二开方以此生成客户端; 未出现在此视图的端点属内部实现, 随时变化。
        """
        # 浅拷贝顶层 dict 避免原地篡改 app.openapi() 缓存, 否则 /docs 和 ?tier=all 会永久丢失非 Tier A 端点。
        spec = dict(app.openapi())
        if tier == "a":
            from app.services import api_gateway

            kept_paths: dict = {}
            for path, ops in spec.get("paths", {}).items():
                kept_ops = {}
                for method, op in ops.items():
                    if method in ("get", "post", "put", "delete", "patch") and api_gateway.required_scope(
                        method.upper(),
                        path,
                    ):
                        kept_ops[method] = op
                if kept_ops:
                    kept_paths[path] = kept_ops
            spec["paths"] = kept_paths
            spec["x-tier"] = "a"
        return JSONResponse(spec)
