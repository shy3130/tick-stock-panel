"""应用生命周期引导：分阶段启动与逆序优雅关闭。"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from functools import partial

from fastapi import FastAPI

from app import __version__
from app.config import settings
from app.enriched_generation import EnrichedGenerationUnavailableError
from app.extensions.loader import current_extension_context, start_backend_extensions
from app.jobs import daily_pipeline
from app.services.matrix_prewarm_owner import MatrixCachePrewarmOwner
from app.startup_diagnostics import startup_phase
from app.tickflow import client as tf_client
from app.tickflow.policy import detect_capabilities


def _bootstrap_storage_and_seeds(
    app: FastAPI,
    *,
    data_store_cls,
    repository_cls,
    log: logging.Logger,
):
    """阶段 1：线程池、访问引导、数据层、信号/因子种子、挖掘/守护管理器及后台预热。"""
    log.info(
        "Tick Stock Panel v%s starting (mode=%s)",
        __version__,
        tf_client.current_mode(),
    )

    # 同步路由线程池容量: Starlette 默认 40, 本地多标签页/自动刷新与长计算
    # 路由并存时容易排队。调大只影响空闲线程上限 (按需创建), 无常驻代价。
    try:
        import anyio.to_thread

        anyio.to_thread.current_default_thread_limiter().total_tokens = (
            settings.api_sync_thread_pool
        )
        log.info("sync route thread pool: %d", settings.api_sync_thread_pool)
    except Exception as e:  # noqa: BLE001
        log.warning("thread pool resize failed (ignored): %s", e)

    # 首次启动: 若配置了 AUTH_PASSWORD 环境变量且未设过密码, 用它初始化。
    # 公网部署免 SSH 端口转发; 已设过密码则不覆盖 (改密码走 UI)。
    try:
        with startup_phase(log, "auth bootstrap"):
            from app.services import auth as auth_service

            auth_service.bootstrap_from_env()
    except Exception as e:  # noqa: BLE001
        log.warning("auth bootstrap failed: %s", e)

    # 数据层
    with startup_phase(log, "data store initialization"):
        store = data_store_cls()
    with startup_phase(log, "repository initialization"):
        repo = repository_cls(store)
    app.state.datastore = store
    app.state.repo = repo

    # 去内置化种子迁移必须赶在下方 refresh_cache 之前: enriched 缓存构建时
    # 编译自定义信号表达式, 晚种会让本次启动的看板/梯队引用的 signal_limit_*
    # 列缺失 (跌停恒 0、连板梯队无数据), 直到下一次缓存刷新才自愈。
    seeded_signals = 0
    try:
        with startup_phase(log, "signal seeding"):
            from app.strategy import custom_signals as _cs_seed

            seeded_signals = _cs_seed.seed_if_empty(store.data_dir)
    except Exception as e:  # noqa: BLE001
        log.warning("signal seeding failed (ignored): %s", e)

    # 自定义/复合因子载入注册表 (P3); 单个失败只跳过该因子 (fail-隔离)
    with startup_phase(log, "custom factor module import"):
        from app.factors.store import load_runtime_registry

    try:
        with startup_phase(log, "custom factor registration"):
            loaded_factors = load_runtime_registry(store.data_dir)
        if loaded_factors:
            log.info("custom factors loaded: %s", len(loaded_factors))
    except Exception as exc:  # noqa: BLE001
        log.warning("custom factors load failed: %s", exc)

    with startup_phase(log, "mining manager initialization"):
        from app.services.mining_jobs import MiningRunStore
        from app.services.mining_manager import MiningJobManager

        mining_manager = MiningJobManager(store.data_dir)
    # A degraded instance must never rewrite another owner's live run manifests.
    with startup_phase(log, "mining run recovery"):
        recovered_mining_runs = (
            mining_manager.recover_interrupted() if app.state.mining_lock_acquired else 0
        )
    app.state.mining_manager = mining_manager
    if recovered_mining_runs:
        log.warning("recovered %d interrupted mining runs", recovered_mining_runs)

    # 策略守护复验: 复用挖掘的任务编排 (线程 + spawn 子进程 + 持久 run store),
    # 独立 namespace 存 run 记录; 与挖掘共用 heavy 槽 (避免双份全市场矩阵)。
    with startup_phase(log, "guardian manager initialization"):
        guardian_manager = MiningJobManager(
            store.data_dir,
            kind="guardian",
            store=MiningRunStore(store.data_dir, namespace="guardian"),
        )
    with startup_phase(log, "guardian run recovery"):
        recovered_guardian_runs = guardian_manager.recover_interrupted()
    app.state.guardian_manager = guardian_manager
    if recovered_guardian_runs:
        log.warning("recovered %d interrupted guardian runs", recovered_guardian_runs)

    # 在接受回测请求前固定 managed generation，避免首批并发 worker 各自创建版本。
    if settings.backtest_matrix_disk_cache_enabled:
        try:
            with startup_phase(log, "enriched generation initialization"):
                repo.get_matrix_data_generation("stock")
        except EnrichedGenerationUnavailableError as exc:
            log.warning("enriched generation requires a full rebuild: %s", exc)

    # 指标异步预热标志: enriched 缓存在后台线程构建, 完成后置 True
    app.state.indicators_ready = False
    repo._on_warmup_done = lambda: setattr(app.state, "indicators_ready", True)

    # Polars 缓存预热 — enriched 的重计算 (107万行 compute_indicators) 推后台,
    # instruments/index/ETF 仍同步 (毫秒级)。应用立即 ready, 指标算完后自动替换。
    repo.refresh_cache(background=True)
    return store, repo, seeded_signals


def _bootstrap_providers_and_extensions(
    app: FastAPI,
    store,
    repo,
    *,
    log: logging.Logger,
):
    """阶段 2：自定义数据源、能力探测、托管扩展启动与升级保护。"""
    # 自定义数据源配置(可选): 失败只记录错误, 不影响 TickFlow 基准路径。
    try:
        from app.data_providers import custom as custom_sources

        custom_sources.load_all()
        log.info("custom data sources loaded: %d", len(custom_sources.list_sources()))
    except Exception as e:  # noqa: BLE001
        log.warning("custom data sources init failed: %s", e)

    # 自定义源必须先注册, 能力探测才能补充其数据集能力。
    capset = detect_capabilities()
    app.state.capabilities = capset
    log.info("ready; %d capabilities active", len(capset.all()))

    # 各能力的生效源与可用性: 切换数据源后一眼看出路由落点, 无需回设置页对照
    try:
        from app.data_providers.capabilities import resolve_capability_sources
        from app.tickflow import policy

        for row in resolve_capability_sources(policy.base_tier_name()):
            log.info(
                "  能力路由 | %-8s ← %-12s %s",
                row["label"],
                row["source_display"],
                "可用" if row["usable"] else "不可用",
            )
    except Exception as e:  # noqa: BLE001 — 仅日志, 失败不影响启动
        log.warning("能力路由日志输出失败: %s", e)

    # 发布完整冻结快照后再启动行情与监控线程，避免首批事件使用未完成的注册表。
    from app.extensions.packages import start_managed_extensions

    start_managed_extensions(
        app,
        current_extension_context(data_dir=store.data_dir, repository=repo),
    )

    # 二次开发升级保护: 后台常备备份用户修改的程序文件 (无清单时自动停用)
    from app.services.upgrade_guard import UpgradeGuard

    upgrade_guard = UpgradeGuard(store.data_dir)
    app.state.upgrade_guard = upgrade_guard
    upgrade_guard.start_background_scan()
    return capset


async def _bootstrap_market_and_schedulers(
    app: FastAPI,
    store,
    repo,
    capset,
    *,
    quote_service_cls,
    log: logging.Logger,
):
    """阶段 3：行情、盘口、调度器、分钟刷新、自检自愈、扩展拉取与看门狗。"""
    # 全局行情服务
    qs = quote_service_cls()
    app.state.quote_service = qs
    qs.set_repo(repo)
    qs.boot_check()

    # QuoteService 需要访问 strategy_monitor 等单例
    # 先创建 strategy_monitor，再注入 app.state
    from app.strategy.monitor import StrategyMonitorService

    strategy_monitor = StrategyMonitorService()
    app.state.strategy_monitor = strategy_monitor
    qs.set_app_state(app.state)

    # 五档盘口 sealed 服务(真假涨停/跌停, 独立旁路线)
    from app.services.depth_service import DepthService

    depth_service = DepthService()
    depth_service.set_repo(repo)
    depth_service.set_app_state(app.state)
    app.state.depth_service = depth_service

    # 启动调度器(若 enriched 数据为空, 首次启动可手动 POST /api/pipeline/run)
    try:
        daily_pipeline.set_app_state(app.state)  # 供 depth_finalize job 访问 depth_service
        scheduler = daily_pipeline.start_scheduler(repo, capset)
        app.state.scheduler = scheduler
    except Exception as e:  # noqa: BLE001
        log.warning("scheduler not started: %s", e)
        app.state.scheduler = None

    # depth sealed: 启动补跑(当天文件不存在) + 盘中轮询(有能力时)
    try:
        depth_service.boot_check()
        depth_service.start_polling()
    except Exception as e:  # noqa: BLE001
        log.warning("depth_service init failed: %s", e)

    # 盘中分钟增量刷新 (Expert 专有): 线程常驻, 开关/时段/能力门控在循环内每轮判断
    try:
        from app.services.minute_refresh import MinuteRefreshService

        minute_refresh = MinuteRefreshService(repo)
        minute_refresh.set_app_state(app.state)
        app.state.minute_refresh = minute_refresh
        minute_refresh.start()
    except Exception as e:  # noqa: BLE001
        log.warning("minute_refresh init failed: %s", e)

    # 停机缺口自检: 延迟后台扫描, 发现最近交易日的盘中快照/缺口时自动创建修复任务
    try:
        import threading

        from app.services.data_integrity import boot_integrity_check

        timer = threading.Timer(30.0, boot_integrity_check, args=(app.state,))
        timer.daemon = True  # 不阻塞进程退出
        timer.start()
    except Exception as e:  # noqa: BLE001
        log.warning("integrity boot check scheduling failed: %s", e)

    # 启动自愈: 上次进程异常退出可能残留 enriched 发布标记 (state=publishing)
    try:
        from app.enriched_generation import recover_stale_publications

        recovered_publications = recover_stale_publications(store.data_dir)
        if recovered_publications:
            log.warning(
                "已恢复上次中断的 enriched 发布标记: %s",
                ", ".join(recovered_publications),
            )
    except Exception as e:  # noqa: BLE001
        log.warning("enriched 发布标记自愈失败 (不影响启动): %s", e)

    # 企业微信智能机器人长连接(可选通道, 失败不阻断启动)
    try:
        from app.services.wecom_bot_service import WecomBotService

        wecom_bot_service = WecomBotService()
        wecom_bot_service.set_app_state(app.state)
        app.state.wecom_bot_service = wecom_bot_service
        wecom_bot_service.boot_check()
    except Exception as e:  # noqa: BLE001
        log.warning("wecom_bot_service init failed: %s", e)

    # 内置扩展表 (概念/行业): 必须在 pull_scheduler.refresh() 之前执行
    try:
        from app.services.ext_presets import ensure_builtin_presets

        await ensure_builtin_presets(store.data_dir)
    except Exception as e:  # noqa: BLE001
        log.warning("内置扩展表初始化失败 (不影响启动): %s", e)

    # 扩展数据定时拉取: 在预设配置就绪后启动, 自动调度 enabled 的预设。
    from app.services.ext_pull import pull_scheduler

    pull_scheduler.set_app_state(app.state)
    pull_scheduler.start(store.data_dir)
    pull_scheduler.refresh(store.data_dir)
    app.state.pull_scheduler = pull_scheduler

    # 财务数据 (需 Expert 套餐): 仅初始化调度器供手动同步
    from app.services.financial_sync import financial_scheduler

    financial_scheduler.start(store.data_dir, capset)
    app.state.financial_scheduler = financial_scheduler

    # 自愈看门狗: 探测 polars 闸与写锁, 僵死时退出交由 supervisor 拉起
    from app.watchdog import start_watchdog

    app.state.watchdog = start_watchdog(app.state, repo)
    return pull_scheduler


def _bootstrap_strategies_and_monitors(
    app: FastAPI,
    store,
    repo,
    pull_scheduler,
    seeded_signals: int,
    *,
    log: logging.Logger,
) -> MatrixCachePrewarmOwner:
    """阶段 4：策略引擎、矩阵预热钩子、监控规则引擎、模拟盘绑定、二开启动钩子与引擎任务。"""
    from app.services import preferences
    from app.services.screener import ScreenerService
    from app.services.sector_monitor import SectorMonitorService
    from app.strategy import config as strategy_config
    from app.strategy import monitor_rules as mr_store
    from app.strategy.engine import StrategyEngine
    from app.strategy.monitor import MonitorRuleEngine

    _screener_svc = ScreenerService(repo)
    _etf_screener_svc = ScreenerService(repo, asset_type="etf")

    seeded_strategies = 0
    try:
        from app.strategy.strategy_seeds import seed_missing_builtins

        seeded_strategies = seed_missing_builtins(store.data_dir)
    except Exception as e:  # noqa: BLE001
        log.warning("strategy seeding failed (ignored): %s", e)

    from app.strategy_library import strategy_dirs

    strategy_engine = StrategyEngine(
        strategy_dirs=strategy_dirs(store.data_dir),
        override_loader=lambda sid: strategy_config.load_override(store.data_dir, sid),
    )

    legacy_migration: dict = {}
    try:
        from app.strategy.legacy_migrate import archive_unloadable_strategies

        if seeded_signals:
            legacy_migration["seeded_signals"] = seeded_signals
            log.info("legacy migrate: seeded %d default signals", seeded_signals)
        if seeded_strategies:
            legacy_migration["seeded_strategies"] = seeded_strategies
            log.info("legacy migrate: seeded %d builtin strategies", seeded_strategies)
        archived = archive_unloadable_strategies(strategy_engine.load_errors())
        if archived:
            strategy_engine.reload()
            legacy_migration["archived_files"] = archived
            log.info("legacy migrate: archived %d unloadable files", len(archived))
        if legacy_migration:
            app.state.legacy_migration = legacy_migration
    except Exception as e:  # noqa: BLE001
        log.warning("legacy migrate failed (ignored): %s", e)

    app.state.strategy_engine = strategy_engine
    log.info("strategy engine loaded: %d strategies", len(strategy_engine.list_strategies()))

    matrix_prewarm_owner = MatrixCachePrewarmOwner()

    def _schedule_matrix_cache_prewarm() -> None:
        if (
            not settings.backtest_matrix_disk_cache_enabled
            or not settings.backtest_matrix_cache_prewarm
        ):
            return

        def _prewarm() -> None:
            from app.backtest.engine import BacktestEngine
            from app.backtest.matrix import MatrixPrewarmCancelledError
            from app.backtest.strategy import prewarm_matrix_cache
            from app.services.heavy_job_limiter import (
                HeavyJobCancelledError,
                shared_heavy_job_limiter,
            )

            try:
                latest = repo.latest_enriched_date("stock")
                if latest is None:
                    log.info("matrix cache prewarm skipped: no stock enriched data")
                    return

                with shared_heavy_job_limiter.slot(
                    "exclusive",
                    cancel_event=matrix_prewarm_owner.cancel_event,
                ):
                    result = prewarm_matrix_cache(
                        BacktestEngine(repo),
                        strategy_engine,
                        asset_type="stock",
                        latest_date=latest,
                        years=settings.backtest_matrix_cache_prewarm_years,
                        cancel_event=matrix_prewarm_owner.cancel_event,
                    )
                log.info("matrix cache prewarm done: %s", result)
            except (HeavyJobCancelledError, MatrixPrewarmCancelledError):
                log.info("matrix cache prewarm cancelled")
            except Exception:
                log.exception("matrix cache prewarm failed")

        if not matrix_prewarm_owner.schedule(_prewarm):
            log.info("matrix cache prewarm already running or shutting down, skip")

    repo._on_refresh_done = _schedule_matrix_cache_prewarm
    if repo.enriched_ready:
        _schedule_matrix_cache_prewarm()

    # 通用监控规则引擎: 启动时 reload 规则到内存态
    monitor_engine = MonitorRuleEngine()
    sector_monitor_service = SectorMonitorService(repo)
    monitor_engine.set_strategy_engine(strategy_engine)
    monitor_engine.set_data_dir(store.data_dir)
    monitor_engine.set_sector_monitor_service(sector_monitor_service)
    monitor_engine.set_history_loader(partial(_screener_svc._load_enriched_history, include_target=False))
    monitor_engine.set_history_loader_etf(partial(_etf_screener_svc._load_enriched_history, include_target=False))

    try:
        if preferences.get_strategy_monitor_enabled():
            ids = preferences.get_strategy_monitor_ids()
            if ids:
                names = {s["id"]: s["name"] for s in strategy_engine.list_strategies()}
                mr_store.migrate_strategy_monitors(store.data_dir, ids, names)
                log.info("strategy monitor migrated: %d strategies", len(ids))
    except Exception as e:  # noqa: BLE001
        log.warning("strategy monitor migration failed: %s", e)

    try:
        rules = mr_store.load_all(store.data_dir)
        monitor_engine.set_rules(rules)
        log.info("monitor engine loaded: %d rules", monitor_engine.rule_count)
    except Exception as e:  # noqa: BLE001
        log.warning("monitor engine load failed: %s", e)

    try:
        from app.strategy import paper_watch

        synced = paper_watch.sync(store.data_dir, monitor_engine, strategy_engine)
        log.info("paper watch synced at startup: %d strategies", len(synced["watching"]))
    except Exception as e:  # noqa: BLE001
        log.warning("paper watch sync failed (ignored): %s", e)

    app.state.monitor_engine = monitor_engine
    app.state.sector_monitor_service = sector_monitor_service

    # 源码内二次开发启动钩子: 仅暴露稳定只读上下文, 单个扩展失败不影响核心启动。
    extension_registry = app.state.extension_registry
    start_backend_extensions(
        current_extension_context(data_dir=store.data_dir, repository=repo),
        extension_registry,
    )
    pull_scheduler.refresh(store.data_dir)

    from app.services.engine_jobs.manager import EngineJobManager

    try:
        app.state.engine_job_manager = EngineJobManager(store.data_dir)
    except Exception:  # noqa: BLE001 — optional engine service failure must not disable the host
        app.state.engine_job_manager = None
        log.error("独立引擎任务服务启动失败，已有功能继续运行", exc_info=False)

    return matrix_prewarm_owner


async def _shutdown_runtime(
    app: FastAPI,
    repo,
    matrix_prewarm_owner: MatrixCachePrewarmOwner,
    *,
    log: logging.Logger,
) -> None:
    """阶段 5：逆序优雅关闭全部后台任务、调度器与投递线程池。"""
    engine_manager = getattr(app.state, "engine_job_manager", None)
    if engine_manager and not engine_manager.shutdown():
        log.warning("独立引擎任务进程尚未退出，保留执行锁")
    repo._on_refresh_done = None
    wd = getattr(app.state, "watchdog", None)
    if wd:
        await wd.stop()
    if not matrix_prewarm_owner.shutdown(timeout=5.0):
        log.warning("matrix cache prewarm did not stop within 5 seconds")
    mmanager = getattr(app.state, "mining_manager", None)
    if mmanager:
        mmanager.shutdown()
    gmanager = getattr(app.state, "guardian_manager", None)
    if gmanager:
        gmanager.shutdown()
    if app.state.scheduler:
        app.state.scheduler.shutdown(wait=False)
    ps = getattr(app.state, "pull_scheduler", None)
    if ps:
        ps.stop()
    fsc = getattr(app.state, "financial_scheduler", None)
    if fsc:
        fsc.stop()
    qs = getattr(app.state, "quote_service", None)
    if qs:
        qs.stop()
    dsvc = getattr(app.state, "depth_service", None)
    if dsvc:
        dsvc.stop_polling()
    wbot = getattr(app.state, "wecom_bot_service", None)
    if wbot:
        wbot.stop()
    mrs = getattr(app.state, "minute_refresh", None)
    if mrs:
        mrs.stop()
    from app.services.quote_service import shutdown_delivery_executors

    shutdown_delivery_executors()
    log.info("shutdown")


@asynccontextmanager
async def run_application_lifespan(
    app: FastAPI,
    *,
    data_store_cls,
    repository_cls,
    quote_service_cls,
    log: logging.Logger,
):
    store, repo, seeded_signals = _bootstrap_storage_and_seeds(
        app,
        data_store_cls=data_store_cls,
        repository_cls=repository_cls,
        log=log,
    )
    capset = _bootstrap_providers_and_extensions(app, store, repo, log=log)
    pull_scheduler = await _bootstrap_market_and_schedulers(
        app,
        store,
        repo,
        capset,
        quote_service_cls=quote_service_cls,
        log=log,
    )
    matrix_prewarm_owner = _bootstrap_strategies_and_monitors(
        app,
        store,
        repo,
        pull_scheduler,
        seeded_signals,
        log=log,
    )
    try:
        yield
    finally:
        await _shutdown_runtime(app, repo, matrix_prewarm_owner, log=log)
