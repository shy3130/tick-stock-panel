"""回测 API — 信号回测 + 因子回测 + 策略回测。"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import weakref
from dataclasses import asdict
from datetime import date, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, ValidationError
from tivelo_contracts.base import Digest

from app.api.auth import COOKIE_NAME
from app.backtest.entry_inputs import EntryFilters
from app.backtest.price_basis import BacktestPriceBasis
from app.config import settings
from app.enriched_generation import EnrichedGenerationUnavailableError
from app.market_time import cn_today
from app.services.backtest import BacktestConfig, BacktestService
from app.services.daily_health import DailyIntegrityError
from app.services.engine_jobs.daily_snapshot import DailySnapshotRef
from app.services.workload import admit_request, workload

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/backtest", tags=["backtest"])

FACTOR_DEFAULT_DAYS = 180
STRATEGY_DEFAULT_DAYS = 365 * 3
BACKTEST_MAX_SERVER_DAYS = 186
FACTOR_MAX_SYMBOLS = 1000
BACKTEST_SERVER_GUARD_MESSAGE = (
    "当前服务器内存约 1.8GB，回测区间最多支持 6 个月；"
    "更长周期容易触发 OOM，建议在 8GB 以上内存环境或本机运行。"
)


def _get_engine(request: Request):
    """获取或创建 BacktestEngine (单例，PanelCache 跨请求生效)。"""
    from app.backtest.engine import BacktestEngine
    engine = getattr(request.app.state, "backtest_engine", None)
    if engine is None:
        engine = BacktestEngine(request.app.state.repo)
        request.app.state.backtest_engine = engine
    return engine


def _resolve_start(req: BaseModel, end: date, default_days: int) -> date:
    """未传 start 使用默认区间；显式传 null/空值表示全部历史。"""
    start = getattr(req, "start")
    if start is not None:
        return start
    if "start" in req.model_fields_set:
        return date(1900, 1, 1)
    return end - timedelta(days=default_days)


def _guard_server_backtest_range(start: date, end: date):
    if not settings.backtest_range_guard:
        return
    days = (end - start).days + 1
    if days > BACKTEST_MAX_SERVER_DAYS:
        raise HTTPException(status_code=400, detail=BACKTEST_SERVER_GUARD_MESSAGE)


# ================================================================
# 状态
# ================================================================

@router.get("/status")
def status():
    """前端可用此接口判断回测页是否要灰显。"""
    return {"available": True}


# ================================================================
# 信号回测 (现有接口，保持不变)
# ================================================================

class BacktestRequest(BaseModel):
    symbols: list[str] = Field(..., min_length=1)
    start: date | None = None
    end: date | None = None
    entries: list[str] = []
    exits: list[str] = []
    stop_loss_pct: float | None = None
    max_hold_days: int | None = None
    fees_pct: float = 0.0002
    slippage_bps: float = 5
    matching: Literal["close_t", "open_t", "open_t+1"] = "close_t"
    asset_type: str = "stock"


@router.post("/run")
def run(req: BacktestRequest, request: Request):
    """信号回测 — 现有接口，向后兼容。"""
    repo = request.app.state.repo
    svc = BacktestService(repo)
    end = req.end or cn_today()
    start = req.start or (end - timedelta(days=365 * 3))

    cfg = BacktestConfig(
        symbols=req.symbols,
        start=start,
        end=end,
        entries=req.entries,
        exits=req.exits,
        stop_loss_pct=req.stop_loss_pct,
        max_hold_days=req.max_hold_days,
        fees_pct=req.fees_pct,
        slippage_bps=req.slippage_bps,
        matching=req.matching,
        asset_type=req.asset_type,
    )
    admit_request(request, COOKIE_NAME)
    return _stamp_daily_data(svc.run(cfg))


# ================================================================
# 因子回测
# ================================================================

class FactorColumnsResponse(BaseModel):
    columns: list[dict]


@router.get("/factor/columns")
def factor_columns(request: Request, asset_type: Literal["stock", "etf"] | None = None):
    """返回可用的因子列列表 (含运行期注册的自定义/复合因子)。"""
    from app.factors import store
    from app.factors.readiness import factor_readiness
    from app.factors.registry import all_factors

    data_dir = request.app.state.repo.store.data_dir
    # 保留已选因子，切换资产后对不适用的因子显示原因。
    specs = all_factors()
    readiness = factor_readiness(specs, data_dir, asset_type)
    archived = {item["id"]: item.get("archived") is True
                for item in store.load_all(data_dir)}
    return {"columns": [{**spec.column_view(), "archived": archived.get(spec.id, False), **readiness[spec.id]}
                        for spec in specs]}


class FactorBacktestRequest(BaseModel):
    factor_name: str = Field(..., min_length=1, max_length=64)
    symbols: list[str] | None = None
    start: date | None = None
    end: date | None = None
    n_groups: int = Field(5, ge=2, le=10)
    rebalance: Literal["daily", "weekly", "monthly"] = "monthly"
    weight: Literal["equal", "factor_weight"] = "equal"
    fees_pct: float = 0.0002
    slippage_bps: float = 5.0
    asset_type: str = "stock"


@router.post("/factor/run")
def factor_run(req: FactorBacktestRequest, request: Request):
    """因子回测 — IC/IR 分析 + 分层回测。"""
    from app.backtest.factor import FactorBacktestService, FactorConfig
    from app.factors.registry import missing_factor_ids

    invalid = missing_factor_ids([req.factor_name])
    if invalid:
        raise HTTPException(status_code=400, detail=f"不支持的因子: {', '.join(invalid)}")

    engine = _get_engine(request)
    svc = FactorBacktestService(engine)

    end = req.end or cn_today()
    start = _resolve_start(req, end, FACTOR_DEFAULT_DAYS)
    _guard_server_backtest_range(start, end)
    symbols = req.symbols if req.symbols else None
    if symbols is not None and len(symbols) > FACTOR_MAX_SYMBOLS:
        raise HTTPException(
            status_code=400,
            detail=f"指定标的最多支持 {FACTOR_MAX_SYMBOLS} 只，请缩小标的范围。",
        )

    cfg = FactorConfig(
        factor_name=req.factor_name,
        symbols=symbols,
        start=start,
        end=end,
        n_groups=req.n_groups,
        rebalance=req.rebalance,
        weight=req.weight,
        fees_pct=req.fees_pct,
        slippage_bps=req.slippage_bps,
        asset_type=req.asset_type,
    )
    try:
        admit_request(request, COOKIE_NAME)
        result = svc.run(cfg)
    except DailyIntegrityError:
        raise
    except EnrichedGenerationUnavailableError as exc:
        # 盘中实时刷新换新 generation, 重试后仍撞上发布 (api/mining.py 同款映射)
        raise HTTPException(
            status_code=400,
            detail="行情数据正在更新(盘中实时刷新), 请稍后重试",
        ) from exc
    return _stamp_daily_data(result)


class FactorBatchRequest(BaseModel):
    factor_names: list[str] = Field(..., min_length=1, max_length=96)  # 目录 77 + 自定义余量
    symbols: list[str] | None = None
    start: date | None = None
    end: date | None = None
    n_groups: int = Field(5, ge=2, le=10)
    rebalance: Literal["daily", "weekly", "monthly"] = "monthly"
    weight: Literal["equal", "factor_weight"] = "equal"
    fees_pct: float = 0.0002
    slippage_bps: float = 5.0
    asset_type: str = "stock"


@router.post("/factor/batch")
def factor_batch(req: FactorBatchRequest, request: Request):
    """批量筛选因子, 同一批次只加载并计算一次数据面板。"""
    from app.backtest.factor import (
        FactorBacktestService,
        FactorBatchConfig,
    )
    from app.factors.registry import missing_factor_ids

    factor_names = list(dict.fromkeys(req.factor_names))
    invalid = missing_factor_ids(factor_names)
    if invalid:
        raise HTTPException(status_code=400, detail=f"不支持的因子: {', '.join(invalid)}")

    end = req.end or cn_today()
    start = _resolve_start(req, end, FACTOR_DEFAULT_DAYS)
    _guard_server_backtest_range(start, end)
    symbols = req.symbols if req.symbols else None
    if symbols is not None and len(symbols) > FACTOR_MAX_SYMBOLS:
        raise HTTPException(
            status_code=400,
            detail=f"指定标的最多支持 {FACTOR_MAX_SYMBOLS} 只, 请缩小标的范围。",
        )

    svc = FactorBacktestService(_get_engine(request))
    try:
        admit_request(request, COOKIE_NAME)
        result = svc.run_batch(FactorBatchConfig(
            factor_names=factor_names,
            symbols=symbols,
            start=start,
            end=end,
            n_groups=req.n_groups,
            rebalance=req.rebalance,
            weight=req.weight,
            fees_pct=req.fees_pct,
            slippage_bps=req.slippage_bps,
            asset_type=req.asset_type,
        ))
    except DailyIntegrityError:
        raise
    except EnrichedGenerationUnavailableError as exc:
        raise HTTPException(
            status_code=400,
            detail="行情数据正在更新(盘中实时刷新), 请稍后重试",
        ) from exc
    return _stamp_daily_data(result)


# ================================================================
# 研究候选方案
# ================================================================

class CandidateCreateRequest(BaseModel):
    kind: Literal["factor", "strategy"]
    name: str = Field(..., min_length=1, max_length=80)
    source_id: str = Field(..., min_length=1, max_length=120)
    config: dict = Field(default_factory=dict)
    metrics: dict = Field(default_factory=dict)
    data_as_of: date | None = None
    status: Literal["pending", "validated", "rejected"] = "pending"


class CandidateUpdateRequest(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=80)
    status: Literal["pending", "validated", "rejected"] | None = None


def _candidate_store():
    from app.backtest.candidates import CandidateStore

    return CandidateStore(settings.data_dir)


def _raise_candidate_error(exc: Exception) -> None:
    from app.backtest.candidates import CandidateValidationError

    status_code = 400 if isinstance(exc, CandidateValidationError) else 500
    raise HTTPException(status_code=status_code, detail=str(exc)) from exc


@router.get("/candidates")
def candidates_list():
    try:
        return {"items": _candidate_store().list()}
    except Exception as exc:
        _raise_candidate_error(exc)


@router.post("/candidates")
def candidate_create(req: CandidateCreateRequest):
    try:
        return _candidate_store().create(
            kind=req.kind,
            name=req.name,
            source_id=req.source_id,
            config=req.config,
            metrics=req.metrics,
            data_as_of=req.data_as_of.isoformat() if req.data_as_of else None,
            status=req.status,
        )
    except Exception as exc:
        _raise_candidate_error(exc)


@router.patch("/candidates/{candidate_id}")
def candidate_update(candidate_id: str, req: CandidateUpdateRequest):
    if req.name is None and req.status is None:
        raise HTTPException(status_code=400, detail="至少提供一个需要更新的字段")
    try:
        return _candidate_store().update(candidate_id, name=req.name, status=req.status)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="候选方案不存在") from exc
    except Exception as exc:
        _raise_candidate_error(exc)


@router.delete("/candidates/{candidate_id}")
def candidate_delete(candidate_id: str):
    try:
        _candidate_store().delete(candidate_id)
        return {"ok": True}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="候选方案不存在") from exc
    except Exception as exc:
        _raise_candidate_error(exc)


# ================================================================
# 策略回测
# ================================================================

class StrategyBacktestRequest(BaseModel):
    strategy_id: str
    symbols: list[str] | None = None
    start: date | None = None
    end: date | None = None
    params: dict | None = None
    overrides: dict | None = None
    # matching 向后兼容; 显式传 entry_fill/exit_fill 时以二者为准。
    matching: Literal["close_t", "open_t", "open_t+1"] = "open_t+1"
    entry_fill: Literal["close_t", "open_t", "open_t+1"] | None = None
    exit_fill: Literal["close_t", "open_t+1", "signal_next_minute"] | None = None
    fees_pct: float = 0.0002
    commission_pct: float | None = None
    stamp_tax_pct: float | None = None
    slippage_bps: float = 5.0
    max_positions: int = 10
    max_exposure_pct: float = 1.0
    initial_capital: float = 1_000_000.0
    position_sizing: Literal["equal", "score_weight", "policy"] = "equal"
    # 自定义仓位策略: 注册表 id + 请求级参数覆盖 (不存在时 400, 不静默回退)
    position_policy: str | None = None
    position_policy_params: dict[str, float | int | bool | str] | None = None
    mode: Literal["position", "full"] = "position"
    holding_days: int = 5
    asset_type: str = "stock"
    minute_fill: bool = False
    regime_filter: dict | None = None
    price_basis: BacktestPriceBasis = "qfq"
    snapshot: DailySnapshotRef | None = None
    entry_filters: EntryFilters | None = None
    filter_data_version: Digest | None = None
    audit_future_leak: bool = True


def _etf_minute_start(request: Request, strategy_id: str, end: date) -> date | None:
    """只在未给出起点时使用基金分钟分区，避免从股票日线推断可回测区间。"""
    engine = getattr(request.app.state, "strategy_engine", None)
    if engine is None:
        return None
    try:
        strategy = engine.get(strategy_id)
    except ValueError:
        return None
    if strategy is None or strategy.execution_backend != "minute_filter":
        return None
    dates = request.app.state.repo.list_minute_dates(date.min, end, "etf")
    if not dates:
        raise HTTPException(400, "回测区间内无 ETF 分钟K数据，请先同步 ETF 分钟K")
    return dates[0]


def _guard_minute_strategy_backtest(
    request: Request, strategy_id: str, start: date, asset_type: str,
) -> None:
    """按所选资产检查已落盘的分钟K覆盖范围。"""
    engine = getattr(request.app.state, "strategy_engine", None)
    if engine is None:
        return
    try:
        s = engine.get(strategy_id)
    except ValueError:
        return
    if s is None or s.execution_backend != "minute_filter":
        return
    from app.backtest.strategy import validate_minute_backtest_coverage

    try:
        validate_minute_backtest_coverage(
            s, request.app.state.repo, start, asset_type,
        )
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc


def _guard_snapshot_request(snapshot, start, end, asset_type, price_basis, minute_fill, exit_fill):
    if snapshot is None:
        return
    if not start or not end:
        raise HTTPException(400, "快照回测需要明确的开始和结束日期")
    if asset_type != "stock" or price_basis != "qfq":
        raise HTTPException(400, "此快照支持 A 股前复权日线回测")
    if minute_fill or exit_fill == "signal_next_minute":
        raise HTTPException(400, "日线快照缺少分钟K，请选择日线成交方式")


def _guard_position_policy(sizing: str, mode: str, policy_id: str | None, params: dict | None) -> None:
    if sizing not in ("equal", "score_weight", "policy"):
        raise HTTPException(400, "不支持的买入权重")
    if sizing != "policy":
        return
    if mode != "position":
        raise HTTPException(400, "自定义仓位策略请使用仓位模拟")
    from app.backtest.position_policies import resolve_policy

    try:
        resolve_policy(settings.data_dir, policy_id, params)
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc


@router.post("/strategy/run")
def strategy_run(req: StrategyBacktestRequest, request: Request):
    """策略回测 — 复用 StrategyDef 体系做全周期回测。"""
    from app.backtest.strategy import StrategyBacktestConfig
    from app.backtest.worker import BacktestWorkerError, make_worker_task, run_worker_task

    _guard_snapshot_request(
        req.snapshot, req.start, req.end, req.asset_type, req.price_basis, req.minute_fill, req.exit_fill,
    )
    end = req.end or cn_today()
    start = _resolve_start(req, end, FACTOR_DEFAULT_DAYS)
    if req.asset_type == "etf" and not req.start:
        start = _etf_minute_start(request, req.strategy_id, end) or start
    _guard_server_backtest_range(start, end)
    if req.snapshot is None:
        _guard_minute_strategy_backtest(request, req.strategy_id, start, req.asset_type)

    _guard_position_policy(req.position_sizing, req.mode, req.position_policy, req.position_policy_params)
    cfg = StrategyBacktestConfig(
        strategy_id=req.strategy_id,
        symbols=req.symbols if req.symbols else None,
        start=start,
        end=end,
        params=req.params,
        overrides=req.overrides,
        matching=req.matching,
        entry_fill=req.entry_fill,
        exit_fill=req.exit_fill,
        fees_pct=req.fees_pct,
        commission_pct=req.commission_pct,
        stamp_tax_pct=req.stamp_tax_pct,
        slippage_bps=req.slippage_bps,
        max_positions=req.max_positions,
        max_exposure_pct=req.max_exposure_pct,
        initial_capital=req.initial_capital,
        position_sizing=req.position_sizing,
        position_policy=req.position_policy,
        position_policy_params=req.position_policy_params,
        mode=req.mode,
        holding_days=req.holding_days,
        asset_type=req.asset_type,
        minute_fill=req.minute_fill,
        regime_filter=req.regime_filter,
        price_basis=req.price_basis,
        snapshot=req.snapshot,
        entry_filters=req.entry_filters,
        filter_data_version=req.filter_data_version,
        audit_future_leak=req.audit_future_leak,
    )
    task = make_worker_task("backtest", settings.data_dir, cfg)
    from app.services.heavy_job_limiter import shared_heavy_job_limiter

    admit_request(request, COOKIE_NAME)
    with shared_heavy_job_limiter.slot("normal"):
        workload.record("backtest.task", "executed")
        try:
            result = run_worker_task(task)
        except BacktestWorkerError as exc:
            if exc.code == "SNAPSHOT_UNAVAILABLE":
                raise HTTPException(409, str(exc)) from exc
            raise
        return _stamp_daily_data(result, {} if req.snapshot else None)


# ── SSE 流式回测 (实时进度 + 可取消 + 支持重连) ───────────────────

import hashlib
import time


def _daily_data_revisions() -> dict[str, str]:
    from app.services.daily_health import ASSET_LABELS, revision

    return {asset: revision(settings.data_dir, asset) for asset in ASSET_LABELS}


def _stamp_daily_data(result, revisions=None) -> dict:
    payload = result if isinstance(result, dict) else asdict(result)
    return {**payload, "daily_data_revisions": revisions if revisions is not None else _daily_data_revisions()}


@router.get("/strategy/runs/{run_id}/evidence")
def strategy_run_evidence(run_id: str):
    from app.backtest.evidence import load_evidence

    try:
        return load_evidence(settings.data_dir, run_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, detail="该回测没有版本记录，旧结果可重新回测生成") from exc
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(503, detail="暂时无法读取回测版本记录") from exc


class _BacktestJob:
    """单个回测任务的状态, 存模块级供重连使用。"""
    __slots__ = ("key", "cancel_event", "progress", "result", "error", "done", "finish_ts",
                 "daily_data_revisions", "started", "expiry_timer", "__weakref__")

    def __init__(self, key: str, *, pinned_daily: bool = False):
        self.key = key
        self.cancel_event = threading.Event()
        self.progress: list[dict] = []   # 进度历史 (新连接可回放)
        self.result = None               # 完成后的结果
        self.error: str | None = None
        self.done = False
        self.started = False
        self.expiry_timer = None
        self.finish_ts: float = 0.0
        self.daily_data_revisions = {} if pinned_daily else _daily_data_revisions()


# 模块级任务表: key -> _BacktestJob
_running_jobs: dict[str, _BacktestJob] = {}
_jobs_lock = threading.Lock()
_JOB_TTL = 300  # 完成后保留 5 分钟
_MAX_ACTIVE_JOBS = 32
_MAX_FINISHED_JOBS = 16


def _drop_job(key: str) -> None:
    """Caller holds _jobs_lock; evict timers along with their cache entries."""
    job = _running_jobs.pop(key, None)
    if job is not None and job.expiry_timer is not None:
        job.expiry_timer.cancel()


def _cleanup_stale_jobs():
    """清理过期任务 (完成超过 TTL 的)。全程持 _jobs_lock: 迭代+pop 与其他访问互斥。"""
    now = time.time()
    revisions = _daily_data_revisions()
    with _jobs_lock:
        stale = [k for k, j in _running_jobs.items() if j.done and (
            now - j.finish_ts > _JOB_TTL
            or (j.daily_data_revisions and j.daily_data_revisions != revisions)
        )]
        for k in stale:
            _drop_job(k)
        completed = sorted((j.finish_ts, k) for k, j in _running_jobs.items() if j.done)
        for _, key in completed[:-_MAX_FINISHED_JOBS]:
            _drop_job(key)


def _acquire_or_evict_job(
    job_key: str, *, force: bool, on_submit=None, pinned_daily: bool = False,
) -> tuple[_BacktestJob, bool]:
    """获取或创建任务, 返回 (job, is_new)。

    force 强制重跑: 同 key 已完成任务 (5 分钟 TTL 内) 直接丢弃重建, 不回放旧
    结果/旧报错 — force 任务自己的结果同样进任务缓存, 不丢弃的话 TTL 内重复
    强制重跑只是重放上一次。运行中的任务仍允许订阅 (重连/取消按同 key 对齐,
    语义不变); 非 force 连接保持既有缓存复用行为。
    """
    with _jobs_lock:
        job = _running_jobs.get(job_key)
        if job is not None and force and job.done:
            job = None
        if job is None:
            if sum(not current.done for current in _running_jobs.values()) >= _MAX_ACTIVE_JOBS:
                from app.services.shared_work import WorkBusyError

                workload.record("backtest.task", "rejected")
                raise WorkBusyError("回测与优化等待队列已满，请稍后重试")
            if on_submit is not None:
                on_submit()
            _drop_job(job_key)
            job = _BacktestJob(job_key, pinned_daily=pinned_daily)
            _running_jobs[job_key] = job
            return job, True
        workload.record("backtest.task", "cache_hit" if job.done else "shared")
        return job, False


def _claim_job_start(job: _BacktestJob) -> bool:
    """A disconnected creator must not prevent another subscriber starting the job."""
    with _jobs_lock:
        if job.done or job.started:
            return False
        job.started = True
        return True


def _discard_unstarted_job(job: _BacktestJob) -> None:
    with _jobs_lock:
        if not job.started and _running_jobs.get(job.key) is job:
            _running_jobs.pop(job.key, None)


def _start_job_thread(job: _BacktestJob, target) -> None:
    try:
        threading.Thread(target=target, daemon=True).start()
    except RuntimeError:
        _finish_job(job, error="无法启动计算任务，请稍后重试")


def _finish_job(job: _BacktestJob, *, result=None, error: str | None = None) -> None:
    """Publish the terminal state and proactively drop the reconnect entry after TTL."""
    finished_at = time.time()
    if result is not None and job.daily_data_revisions and job.daily_data_revisions != _daily_data_revisions():
        result = None
        error = "日K数据已修正, 请重新运行计算"
    with _jobs_lock:
        job.result = result
        job.error = error
        job.done = True
        job.finish_ts = finished_at
    workload.record("backtest.task", "failed" if error else "completed")

    reference, key = weakref.ref(job), job.key

    def _expire() -> None:
        with _jobs_lock:
            current = _running_jobs.get(key)
            if current is not None and current is reference() and current.done and current.finish_ts == finished_at:
                _running_jobs.pop(key, None)

    timer = threading.Timer(_JOB_TTL, _expire)
    timer.daemon = True
    with _jobs_lock:
        if _running_jobs.get(key) is not job:
            return
        if job.expiry_timer is not None:
            job.expiry_timer.cancel()
        job.expiry_timer = timer
    timer.start()
    _cleanup_stale_jobs()


def _make_job_key(
    strategy_id: str, symbols: str | None, start: str | None, end: str | None,
    matching: str, entry_fill: str | None, exit_fill: str | None,
    fees_pct: float, slippage_bps: float,
    max_positions: int, max_exposure_pct: float, initial_capital: float, position_sizing: str,
    params: str | None, overrides: str | None,
    mode: str = "position", holding_days: int = 5,
    commission_pct: float | None = None, stamp_tax_pct: float | None = None,
    asset_type: str = "stock",
    minute_fill: bool = False,
    regime_filter: str | None = None,
    position_policy: str | None = None,
    position_policy_params: str | None = None,
    force: bool = False,
    price_basis: BacktestPriceBasis = "qfq",
    snapshot: str | None = None,
    entry_filters: str | None = None,
    filter_data_version: str | None = None,
    request_id: str | None = None,
    audit_future_leak: bool = True,
) -> str:
    raw = f"{strategy_id}|{symbols}|{start}|{end}|{matching}|{entry_fill}|{exit_fill}|{fees_pct}|{slippage_bps}|{max_positions}|{max_exposure_pct}|{initial_capital}|{position_sizing}|{params}|{overrides}|{mode}|{holding_days}|{commission_pct}|{stamp_tax_pct}|{asset_type}|{minute_fill}|{regime_filter}|{position_policy}|{position_policy_params}|force={force}"
    if asset_type == "etf":
        from app.etf_rules import etf_rules

        raw += f"|etf_rules={etf_rules().fingerprint}"
    if price_basis != "qfq":
        raw += f"|price_basis={price_basis}"
    if not audit_future_leak:
        raw += "|audit_future_leak=0"
    if snapshot:
        raw += f"|snapshot={snapshot}"
    if entry_filters or filter_data_version or request_id:
        raw += "|" + json.dumps([entry_filters, filter_data_version, request_id])
    return hashlib.md5(raw.encode()).hexdigest()[:12]


@router.get("/strategy/stream")
async def strategy_stream(
    request: Request,
    strategy_id: str,
    symbols: str | None = None,
    start: str | None = None,
    end: str | None = None,
    matching: str = "open_t+1",
    entry_fill: str | None = None,
    exit_fill: str | None = None,
    fees_pct: float = 0.0002,
    commission_pct: float | None = None,
    stamp_tax_pct: float | None = None,
    slippage_bps: float = 5.0,
    max_positions: int = 10,
    max_exposure_pct: float = 1.0,
    initial_capital: float = 1_000_000.0,
    position_sizing: str = "equal",
    position_policy: str | None = None,
    position_policy_params: str | None = None,
    params: str | None = None,
    overrides: str | None = None,
    mode: str = "position",
    holding_days: int = 5,
    asset_type: str = "stock",
    minute_fill: bool = False,
    regime_filter: str | None = None,
    force: bool = False,
    price_basis: BacktestPriceBasis = "qfq",
    snapshot: str | None = None,
    entry_filters: str | None = None,
    filter_data_version: Digest | None = None,
    request_id: Annotated[str | None, Query(pattern=r"^[a-zA-Z0-9_-]{1,80}$")] = None,
    audit_future_leak: bool = True,
):
    """SSE 流式策略回测: 实时推送进度, 完成后推送结果, 支持重连 (刷新/切页后恢复)。

    - 相同参数的任务只启动一次, 多次连接订阅同一个任务
    - 断开连接不会取消任务 (除非显式调用 cancel)
    - 结果保留 5 分钟供重连
    - force=1: 掺入 job_key 使其不命中普通 (非 force) 参数的结果缓存;
      同 key 已完成的 force 任务也会被丢弃重建 — 5 分钟内重复强制重跑
      都真正重算 (重连/取消仍按 qs 重算同一 key, 语义不变)

    事件类型:
      - progress: {day, total, date, equity}
      - done: {result} (完整回测结果)
      - error: {message}
    """
    from app.backtest.strategy import StrategyBacktestConfig
    from app.backtest.worker import make_worker_task, run_worker_task

    try:
        snapshot_ref = DailySnapshotRef.model_validate_json(snapshot) if snapshot else None
    except ValidationError as exc:
        raise HTTPException(400, "回测快照标识无效") from exc
    try:
        extension_filters = EntryFilters.model_validate_json(entry_filters) if entry_filters else None
    except ValidationError as exc:
        raise HTTPException(400, "扩展回测过滤条件无效") from exc
    _guard_snapshot_request(snapshot_ref, start, end, asset_type, price_basis, minute_fill, exit_fill)
    try:
        end_date = date.fromisoformat(end) if end else cn_today()
        start_date = date.fromisoformat(start) if start else None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"日期格式错误: {e}") from e
    if start_date is None and asset_type == "etf":
        start_date = _etf_minute_start(request, strategy_id, end_date)
    if start_date is None:
        # 空 start = 全部历史: 用本地最早日K日期, 查不到再回退到默认窗口
        earliest = request.app.state.repo.earliest_daily_date()
        start_date = earliest or (end_date - timedelta(days=FACTOR_DEFAULT_DAYS))
    if snapshot_ref is None:
        _guard_minute_strategy_backtest(request, strategy_id, start_date, asset_type)

    # 服务端范围保护
    guard_violated = False
    if settings.backtest_range_guard:
        days = (end_date - start_date).days + 1
        if days > BACKTEST_MAX_SERVER_DAYS:
            guard_violated = True

    job_key = _make_job_key(
        strategy_id, symbols, start, end,
        matching, entry_fill, exit_fill,
        fees_pct, slippage_bps, max_positions, max_exposure_pct, initial_capital, position_sizing,
        params, overrides,
        mode, holding_days,
        commission_pct, stamp_tax_pct,
        asset_type=asset_type,
        minute_fill=minute_fill,
        regime_filter=regime_filter,
        position_policy=position_policy,
        position_policy_params=position_policy_params,
        force=force,
        price_basis=price_basis,
        snapshot=snapshot,
        entry_filters=entry_filters,
        filter_data_version=filter_data_version,
        request_id=request_id,
        audit_future_leak=audit_future_leak,
    )

    _cleanup_stale_jobs()

    for raw in (params, overrides, regime_filter):
        if raw:
            try:
                json.loads(raw)
            except json.JSONDecodeError as exc:
                raise HTTPException(400, "回测参数必须是有效 JSON") from exc
    try:
        policy_params = json.loads(position_policy_params) if position_policy_params else None
    except json.JSONDecodeError as exc:
        raise HTTPException(400, "仓位策略参数必须是有效 JSON") from exc
    # 预检和重连复用已受理的任务，策略后来被编辑或删除也能接收原结果。
    if position_sizing not in ("equal", "score_weight"):
        with _jobs_lock:
            existing = _running_jobs.get(job_key)
            reuse = existing is not None and not (force and request_id is None and existing.done)
        if not reuse:
            await asyncio.to_thread(_guard_position_policy, position_sizing, mode, position_policy, policy_params)
    job, _ = (_BacktestJob(job_key), False) if guard_violated else _acquire_or_evict_job(
        job_key, force=force and request_id is None, on_submit=lambda: admit_request(request, COOKIE_NAME),
        pinned_daily=snapshot_ref is not None,
    )

    async def event_generator():
        # 范围保护: 直接报错
        if guard_violated:
            yield f"event: error\ndata: {json.dumps({'message': BACKTEST_SERVER_GUARD_MESSAGE}, ensure_ascii=False)}\n\n"
            return

        # 精确回测需要分钟 K 能力和足够的本地历史。
        if minute_fill:
            capset = request.app.state.capabilities
            from app.data_providers.capability_set import Cap, capability_hint
            if not capset.has(Cap.KLINE_MINUTE_BATCH):
                _discard_unstarted_job(job)
                msg = "精确回测" + capability_hint(Cap.KLINE_MINUTE_BATCH)
                yield f"event: error\ndata: {json.dumps({'message': msg}, ensure_ascii=False)}\n\n"
                return
            # 检查本地分钟K历史是否覆盖回测区间
            repo = request.app.state.repo
            earliest_minute = repo.earliest_minute_date() if hasattr(repo, "earliest_minute_date") else None
            if earliest_minute is not None and start_date < earliest_minute:
                msg = (f"本地分钟K历史最早到 {earliest_minute}, 无法覆盖回测起始日 {start_date}。"
                       f"请先用「扩展分钟K历史」功能拉取更多数据, 或缩小回测区间。")
                _discard_unstarted_job(job)
                yield f"event: error\ndata: {json.dumps({'message': msg}, ensure_ascii=False)}\n\n"
                return

        # 如果是新任务, 启动回测线程
        if _claim_job_start(job):
            cfg = StrategyBacktestConfig(
                strategy_id=strategy_id,
                symbols=[s.strip() for s in symbols.split(",") if s.strip()] if symbols else None,
                start=start_date,
                end=end_date,
                params=json.loads(params) if params else None,
                overrides=json.loads(overrides) if overrides else None,
                matching=matching,
                entry_fill=entry_fill,
                exit_fill=exit_fill,
                fees_pct=fees_pct,
                commission_pct=commission_pct,
                stamp_tax_pct=stamp_tax_pct,
                slippage_bps=slippage_bps,
                max_positions=int(max_positions),
                max_exposure_pct=float(max_exposure_pct),
                initial_capital=float(initial_capital),
                position_sizing=position_sizing,
                position_policy=position_policy,
                position_policy_params=policy_params,
                mode=mode,
                holding_days=int(holding_days),
                asset_type=asset_type,
                minute_fill=minute_fill,
                regime_filter=json.loads(regime_filter) if regime_filter else None,
                price_basis=price_basis,
                snapshot=snapshot_ref,
                entry_filters=extension_filters,
                filter_data_version=filter_data_version,
                audit_future_leak=audit_future_leak,
            )

            def _run_backtest():
                from app.services.heavy_job_limiter import (
                    HeavyJobCancelledError,
                    shared_heavy_job_limiter,
                )

                try:
                    with shared_heavy_job_limiter.slot(
                        "normal",
                        cancel_event=job.cancel_event,
                    ):
                        task = make_worker_task("backtest", settings.data_dir, cfg)
                        workload.record("backtest.task", "executed")
                        result = run_worker_task(
                            task,
                            lambda d: job.progress.append(d),
                            job.cancel_event,
                        )
                    _finish_job(job, result=result)
                except HeavyJobCancelledError:
                    _finish_job(job, error="回测已取消")
                except Exception as e:
                    _finish_job(job, error=str(e))

            # 启动后台线程 (不阻塞事件循环)
            _start_job_thread(job, _run_backtest)

        # 订阅进度: 用读指针读 job.progress 列表 (多连接互不干扰)
        cursor = 0
        tick = 0

        try:
            while True:
                # 已完成: 推送最终结果/错误并退出
                if job.done:
                    if job.error:
                        yield f"event: error\ndata: {json.dumps({'message': job.error}, ensure_ascii=False)}\n\n"
                    elif job.result is not None:
                        r = job.result
                        error = r.get("error") if isinstance(r, dict) else getattr(r, "error", None)
                        if error == "cancelled":
                            yield f"event: error\ndata: {json.dumps({'message': '回测已取消'}, ensure_ascii=False)}\n\n"
                        elif error:
                            yield f"event: error\ndata: {json.dumps({'message': error}, ensure_ascii=False)}\n\n"
                        else:
                            payload = _stamp_daily_data(r, job.daily_data_revisions)
                            yield f"event: done\ndata: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"
                    return

                # 断开检测: 每 4 轮检查一次 (降低 GIL 抢占频率)
                tick += 1
                if tick % 4 == 0 and await request.is_disconnected():
                    break

                # 推送新进度 (从 cursor 开始读)
                prog_list = job.progress
                while cursor < len(prog_list):
                    msg = prog_list[cursor]
                    cursor += 1
                    yield f"event: progress\ndata: {json.dumps(msg, ensure_ascii=False, default=str)}\n\n"

                await asyncio.sleep(0.5)

        except asyncio.CancelledError:
            raise

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@router.post("/strategy/cancel")
async def strategy_cancel(request: Request):
    """取消正在运行的回测任务 (前端传 query string, 后端算 job_key)。"""
    body = await request.json()
    qs = body.get("qs", "")
    # 解析 qs 得到参数
    from urllib.parse import parse_qs
    p = parse_qs(qs)
    def _get(key: str, default: str = "") -> str:
        return p.get(key, [default])[0]
    def _get_opt_float(key: str) -> float | None:
        # 可选成本参数: 缺省或空串 → None (与 stream 侧 float | None 口径一致, 保证 job_key 对齐)。
        v = _get(key)
        return float(v) if v else None
    def _get_opt_bool(key: str, default: bool = False) -> bool:
        # 与 FastAPI/pydantic v2 查询参数 bool 解析口径一致 (真值别名集合),
        # 否则 stream/cancel 两端算出不同 job_key, 停止按钮失效
        return _get(key, str(default)).lower() in ("1", "true", "on", "yes", "t", "y")
    job_key = _make_job_key(
        _get("strategy_id"),
        _get("symbols") or None,
        _get("start") or None,
        _get("end") or None,
        _get("matching", "open_t+1"),
        _get("entry_fill") or None,
        _get("exit_fill") or None,
        float(_get("fees_pct", "0.0002")),
        float(_get("slippage_bps", "5")),
        int(_get("max_positions", "10")),
        float(_get("max_exposure_pct", "1")),
        float(_get("initial_capital", "1000000")),
        _get("position_sizing", "equal"),
        _get("params") or None,
        _get("overrides") or None,
        _get("mode", "position"),
        int(_get("holding_days", "5")),
        commission_pct=_get_opt_float("commission_pct"),
        stamp_tax_pct=_get_opt_float("stamp_tax_pct"),
        asset_type=_get("asset_type", "stock"),
        minute_fill=_get_opt_bool("minute_fill"),
        regime_filter=_get("regime_filter") or None,
        position_policy=_get("position_policy") or None,
        position_policy_params=_get("position_policy_params") or None,
        force=_get_opt_bool("force"),
        price_basis=_get("price_basis", "qfq"),
        snapshot=_get("snapshot") or None,
        entry_filters=_get("entry_filters") or None,
        filter_data_version=_get("filter_data_version") or None,
        request_id=_get("request_id") or None,
        audit_future_leak=_get_opt_bool("audit_future_leak", True),
    )
    # 持锁读任务表: 与 _cleanup_stale_jobs 的 pop、stream 的写入互斥
    with _jobs_lock:
        job = _running_jobs.get(job_key)
    if job and not job.done:
        job.cancel_event.set()
        return {"ok": True}
    return {"ok": False, "message": "任务不存在或已完成"}


# ══════════════════════════════════════════════════════════════
# 参数网格优化器 — 复用 _BacktestJob SSE 框架 (多组参数并行回测 + 排序)
# ══════════════════════════════════════════════════════════════

def _json_safe(obj):
    """递归把 nan/inf 置 None —— json.dumps(default=str) 处理不了它们, 会输出非法 JSON
    字面量 NaN/Infinity 让前端 JSON.parse 崩。优化器/WF 结果嵌套深 (逐组/逐折的
    sortino 等零波动场景可能算出 nan), 序列化前统一清洗。"""
    import math
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_json_safe(v) for v in obj]
    return obj


# 透传给每组回测的 StrategyBacktestConfig 字段 (作为 backtest_kwargs)。
_OPT_BT_FIELDS = [
    "matching", "fees_pct", "commission_pct", "stamp_tax_pct", "slippage_bps",
    "max_positions", "max_exposure_pct", "initial_capital", "position_sizing",
    "mode", "holding_days",
]


def _make_opt_job_key(
    strategy_id,
    symbols,
    start,
    end,
    param_grid,
    objective,
    direction,
    bt_sig,
    params=None,
    overrides=None,
    matrix_cache_max_mb=512,
) -> str:
    raw = (
        f"OPT|{strategy_id}|{symbols}|{start}|{end}|{param_grid}|{objective}|"
        f"{direction}|{bt_sig}|{params}|{overrides}|cache={matrix_cache_max_mb}"
    )
    return hashlib.md5(raw.encode()).hexdigest()[:12]


def _opt_backtest_kwargs(
    matching, fees_pct, commission_pct, stamp_tax_pct, slippage_bps,
    max_positions, max_exposure_pct, initial_capital, position_sizing, mode, holding_days,
) -> dict:
    return {
        "matching": matching,
        "fees_pct": fees_pct,
        "commission_pct": commission_pct,
        "stamp_tax_pct": stamp_tax_pct,
        "slippage_bps": slippage_bps,
        "max_positions": int(max_positions),
        "max_exposure_pct": float(max_exposure_pct),
        "initial_capital": float(initial_capital),
        "position_sizing": position_sizing,
        "mode": mode,
        "holding_days": int(holding_days),
    }


@router.get("/optimize-robust/preview")
async def optimize_robust_preview(
    start: str,
    end: str,
    k_segments: int = 4,
):
    """稳健优化折预览: 运行前查看 K 段验证窗切分与告警 (不回测)。"""
    from app.backtest.robust_optimizer import split_validation_windows

    try:
        start_date = date.fromisoformat(start)
        end_date = date.fromisoformat(end)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"日期格式错误: {e}") from e
    if end_date < start_date:
        raise HTTPException(status_code=400, detail="结束日期不能早于起始日期")
    try:
        windows = split_validation_windows(start_date, end_date, int(k_segments))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    warnings: list[str] = []
    if len(windows) < 3:
        warnings.append(f"验证段数 {len(windows)} < 3, 稳健分统计意义不足, 建议扩大区间")
    return {
        "k_segments": len(windows),
        "windows": [
            {"start": ws.isoformat(), "end": we.isoformat(), "days": (we - ws).days + 1}
            for ws, we in windows
        ],
        "warnings": warnings,
    }


@router.get("/walkforward/preview")
async def walkforward_preview(
    start: str,
    end: str,
    train_days: int = 252,
    test_days: int = 63,
    step_days: int = 63,
):
    """滚动样本外检验折预览: 运行前查看折数/窗口切分与告警 (不回测)。"""
    from app.backtest.walkforward import generate_folds

    try:
        start_date = date.fromisoformat(start)
        end_date = date.fromisoformat(end)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"日期格式错误: {e}") from e
    if end_date < start_date:
        raise HTTPException(status_code=400, detail="结束日期不能早于起始日期")
    try:
        folds = generate_folds(start_date, end_date, int(train_days), int(test_days), int(step_days))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    warnings: list[str] = []
    if len(folds) < 3:
        warnings.append(f"折数 {len(folds)} < 3, 聚合统计意义不足, 建议扩大区间或减小 step")
    return {
        "n_folds": len(folds),
        "folds": [
            {
                "index": f.index,
                "train_start": f.train_start.isoformat(),
                "train_end": f.train_end.isoformat(),
                "test_start": f.test_start.isoformat(),
                "test_end": f.test_end.isoformat(),
            }
            for f in folds
        ],
        "warnings": warnings,
    }


@router.get("/optimize-robust/stream")
async def optimize_robust_stream(
    request: Request,
    strategy_id: str,
    param_grid: str,
    objective: str = "sortino",
    direction: str | None = None,
    k_segments: int = 4,
    min_trades_total: int = 30,
    stage2_top_n: int = 20,
    max_workers: int = 4,
    matrix_cache_max_mb: int = 512,
    params: str | None = None,
    overrides: str | None = None,
    symbols: str | None = None,
    start: str | None = None,
    end: str | None = None,
    matching: str = "open_t+1",
    fees_pct: float = 0.0002,
    commission_pct: float | None = None,
    stamp_tax_pct: float | None = None,
    slippage_bps: float = 5.0,
    max_positions: int = 10,
    max_exposure_pct: float = 1.0,
    initial_capital: float = 1_000_000.0,
    position_sizing: str = "equal",
    mode: str = "position",
    holding_days: int = 5,
):
    """SSE 流式稳健优化: 每组参数在 K 个互不重叠验证段上评估, 按稳健分排名。

    设计: docs/robust-optimizer-plan.md。事件类型与 /optimize/stream 同形:
      - job / progress(robust_optimizer_progress) / done / error
    """
    from app.backtest.robust_optimizer import RobustOptimizeConfig
    from app.backtest.worker import make_worker_task, run_worker_task

    try:
        end_date = date.fromisoformat(end) if end else cn_today()
        start_date = date.fromisoformat(start) if start else None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"日期格式错误: {e}") from e
    if start_date is None:
        earliest = request.app.state.repo.earliest_daily_date()
        start_date = earliest or (end_date - timedelta(days=FACTOR_DEFAULT_DAYS))

    # 主目标白名单 (护栏): 稳健排名不容退化目标
    try:
        from app.backtest.guards import validate_primary_objective
        validate_primary_objective(objective)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    from app.backtest.robust_optimizer import split_validation_windows

    try:
        split_validation_windows(start_date, end_date, int(k_segments))  # 仅校验可切窗
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    guard_violated = False
    if settings.backtest_range_guard and (end_date - start_date).days + 1 > BACKTEST_MAX_SERVER_DAYS:
        guard_violated = True

    direction = direction or None
    bt_kwargs = _opt_backtest_kwargs(
        matching, fees_pct, commission_pct, stamp_tax_pct, slippage_bps,
        max_positions, max_exposure_pct, initial_capital, position_sizing, mode, holding_days,
    )
    bt_sig = "|".join(f"{k}={bt_kwargs[k]}" for k in _OPT_BT_FIELDS)
    job_key = "robust:" + _make_opt_job_key(
        strategy_id, symbols, start, end, param_grid, objective, direction,
        bt_sig, params, overrides, matrix_cache_max_mb,
    ) + f"|k={int(k_segments)}|mt={int(min_trades_total)}|s2={int(stage2_top_n)}"

    _cleanup_stale_jobs()
    job, _ = (_BacktestJob(job_key), False) if guard_violated else _acquire_or_evict_job(
        job_key, force=False, on_submit=lambda: admit_request(request, COOKIE_NAME),
    )

    async def event_generator():
        yield f"event: job\ndata: {json.dumps({'key': job_key}, ensure_ascii=False)}\n\n"

        if guard_violated:
            yield f"event: error\ndata: {json.dumps({'message': BACKTEST_SERVER_GUARD_MESSAGE}, ensure_ascii=False)}\n\n"
            return

        if _claim_job_start(job):
            try:
                grid = json.loads(param_grid)
            except (json.JSONDecodeError, TypeError):
                grid = None
            if not isinstance(grid, dict) or not grid:
                _finish_job(job, error="param_grid 必须是非空的参数网格对象")
                grid = None

            if grid is not None:
                try:
                    base_params = json.loads(params) if params else {}
                except (json.JSONDecodeError, TypeError):
                    logger.warning("optimize-robust: params JSON 解析失败, 降级为空: %r", params)
                    base_params = {}
                try:
                    ov = json.loads(overrides) if overrides else None
                except (json.JSONDecodeError, TypeError):
                    logger.warning("optimize-robust: overrides JSON 解析失败, 降级为 None: %r", overrides)
                    ov = None
                rcfg = RobustOptimizeConfig(
                    strategy_id=strategy_id,
                    symbols=[s.strip() for s in symbols.split(",") if s.strip()] if symbols else None,
                    start=start_date,
                    end=end_date,
                    param_grid=grid,
                    objective=objective,
                    direction=direction,
                    k_segments=int(k_segments),
                    min_trades_total=int(min_trades_total),
                    stage2_top_n=int(stage2_top_n),
                    max_workers=int(max_workers),
                    matrix_cache_max_mb=int(matrix_cache_max_mb),
                    base_params=base_params if isinstance(base_params, dict) else {},
                    overrides=ov if isinstance(ov, dict) else None,
                    backtest_kwargs=bt_kwargs,
                )

                def _run_robust():
                    from app.services.heavy_job_limiter import (
                        HeavyJobCancelledError,
                        shared_heavy_job_limiter,
                    )

                    try:
                        with shared_heavy_job_limiter.slot(
                            "normal",
                            cancel_event=job.cancel_event,
                        ):
                            task = make_worker_task("robust_optimize", settings.data_dir, rcfg)
                            workload.record("backtest.task", "executed")
                            result = run_worker_task(
                                task,
                                lambda d: job.progress.append(d),
                                job.cancel_event,
                            )
                        _finish_job(job, result=result)
                    except HeavyJobCancelledError:
                        _finish_job(job, error="优化已取消")
                    except Exception as e:
                        _finish_job(job, error=str(e))

                _start_job_thread(job, _run_robust)

        cursor = 0
        tick = 0
        try:
            while True:
                if job.done:
                    if job.error:
                        yield f"event: error\ndata: {json.dumps({'message': job.error}, ensure_ascii=False)}\n\n"
                    elif job.cancel_event.is_set():
                        yield f"event: error\ndata: {json.dumps({'message': '优化已取消'}, ensure_ascii=False)}\n\n"
                    elif job.result is not None:
                        yield f"event: done\ndata: {json.dumps(_json_safe(_stamp_daily_data(job.result, job.daily_data_revisions)), ensure_ascii=False, default=str)}\n\n"
                    return
                tick += 1
                if tick % 4 == 0 and await request.is_disconnected():
                    break
                while cursor < len(job.progress):
                    msg = job.progress[cursor]
                    cursor += 1
                    yield f"event: progress\ndata: {json.dumps(msg, ensure_ascii=False, default=str)}\n\n"
                await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            raise

    return StreamingResponse(event_generator(), media_type="text/event-stream")


def _make_wf_job_key(
    strategy_id,
    symbols,
    start,
    end,
    param_grid,
    objective,
    direction,
    windows,
    bt_sig,
    params=None,
    overrides=None,
    matrix_cache_max_mb=512,
) -> str:
    raw = (
        f"WF|{strategy_id}|{symbols}|{start}|{end}|{param_grid}|{objective}|"
        f"{direction}|{windows}|{bt_sig}|{params}|{overrides}|cache={matrix_cache_max_mb}"
    )
    return hashlib.md5(raw.encode()).hexdigest()[:12]


@router.get("/walkforward/stream")
async def walkforward_stream(
    request: Request,
    strategy_id: str,
    param_grid: str,
    objective: str = "sortino",
    direction: str | None = None,
    train_days: int = 252,
    test_days: int = 63,
    step_days: int = 63,
    max_workers: int = 4,
    matrix_cache_max_mb: int = 512,
    params: str | None = None,       # JSON: 未扫描参数固定为用户当前值 (base_params)
    overrides: str | None = None,    # JSON: 策略当前的 basic_filter/signals/风控等覆盖
    symbols: str | None = None,
    start: str | None = None,
    end: str | None = None,
    matching: str = "open_t+1",
    fees_pct: float = 0.0002,
    commission_pct: float | None = None,
    stamp_tax_pct: float | None = None,
    slippage_bps: float = 5.0,
    max_positions: int = 10,
    max_exposure_pct: float = 1.0,
    initial_capital: float = 1_000_000.0,
    position_sizing: str = "equal",
    mode: str = "position",
    holding_days: int = 5,
):
    """SSE 流式 walk-forward: 每折训练区间网格优化 -> 测试区间 OOS 回测。

    事件: job {key} / progress {type:walkforward_progress,done,total,fold} / done {result} / error {message}
    """
    from app.backtest.walkforward import WalkForwardConfig
    from app.backtest.worker import make_worker_task, run_worker_task

    direction = direction or None

    # 主目标白名单 (共享护栏): 与稳健优化同口径, 退化目标不作滚动检验主目标
    from app.backtest.guards import validate_primary_objective

    try:
        validate_primary_objective(objective)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    try:
        end_date = date.fromisoformat(end) if end else cn_today()
        start_date = date.fromisoformat(start) if start else None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"日期格式错误: {e}") from e
    if start_date is None:
        earliest = request.app.state.repo.earliest_daily_date()
        start_date = earliest or (end_date - timedelta(days=STRATEGY_DEFAULT_DAYS))

    bt_kwargs = _opt_backtest_kwargs(
        matching, fees_pct, commission_pct, stamp_tax_pct, slippage_bps,
        max_positions, max_exposure_pct, initial_capital, position_sizing, mode, holding_days,
    )
    bt_sig = "|".join(f"{k}={bt_kwargs[k]}" for k in _OPT_BT_FIELDS)
    windows = f"{train_days}/{test_days}/{step_days}"
    job_key = _make_wf_job_key(
        strategy_id,
        symbols,
        start,
        end,
        param_grid,
        objective,
        direction,
        windows,
        bt_sig,
        params,
        overrides,
        matrix_cache_max_mb,
    )

    # guard 作用于单折窗口 (每折训练/测试各是一次回测), 而非总区间 —— WF 总区间可长达数年,
    # 按总区间拦会误杀; 真正的 OOM 风险在单折窗口过大。
    wf_guard_violated = (
        settings.backtest_range_guard
        and max(int(train_days), int(test_days)) > BACKTEST_MAX_SERVER_DAYS
    )

    _cleanup_stale_jobs()
    job, _ = (_BacktestJob(job_key), False) if wf_guard_violated else _acquire_or_evict_job(
        job_key, force=False, on_submit=lambda: admit_request(request, COOKIE_NAME),
    )

    async def event_generator():
        yield f"event: job\ndata: {json.dumps({'key': job_key}, ensure_ascii=False)}\n\n"

        if wf_guard_violated:
            msg = f"单折窗口最多 {BACKTEST_MAX_SERVER_DAYS} 天 (当前 train/test 更大), 请减小训练/测试窗口或在更大内存环境运行。"
            yield f"event: error\ndata: {json.dumps({'message': msg}, ensure_ascii=False)}\n\n"
            return

        if _claim_job_start(job):
            try:
                grid = json.loads(param_grid)
            except (json.JSONDecodeError, TypeError):
                grid = None
            if not isinstance(grid, dict) or not grid:
                job.error = "param_grid 必须是非空的参数网格对象"
                job.done = True
                job.finish_ts = time.time()
                grid = None

            if grid is not None:
                try:
                    base_params = json.loads(params) if params else {}
                except (json.JSONDecodeError, TypeError):
                    # 静默降级会让"用户配置丢失"变成无声 bug: 至少 warn 供诊断 (前端应传合法 JSON)。
                    logger.warning("walkforward: params JSON 解析失败, 降级为空 params: %r", params)
                    base_params = {}
                try:
                    ov = json.loads(overrides) if overrides else None
                except (json.JSONDecodeError, TypeError):
                    logger.warning("walkforward: overrides JSON 解析失败, 降级为 None: %r", overrides)
                    ov = None
                wf_cfg = WalkForwardConfig(
                    strategy_id=strategy_id,
                    symbols=[s.strip() for s in symbols.split(",") if s.strip()] if symbols else None,
                    start=start_date,
                    end=end_date,
                    param_grid=grid,
                    objective=objective,
                    direction=direction,
                    train_days=int(train_days),
                    test_days=int(test_days),
                    step_days=int(step_days),
                    max_workers=int(max_workers),
                    base_params=base_params if isinstance(base_params, dict) else {},
                    overrides=ov if isinstance(ov, dict) else None,
                    backtest_kwargs=bt_kwargs,
                    matrix_cache_max_mb=int(matrix_cache_max_mb),
                )

                def _run_wf():
                    from app.services.heavy_job_limiter import (
                        HeavyJobCancelledError,
                        shared_heavy_job_limiter,
                    )

                    try:
                        with shared_heavy_job_limiter.slot(
                            "normal",
                            cancel_event=job.cancel_event,
                        ):
                            task = make_worker_task("walkforward", settings.data_dir, wf_cfg)
                            workload.record("backtest.task", "executed")
                            result = run_worker_task(
                                task,
                                lambda d: job.progress.append(d),
                                job.cancel_event,
                            )
                        _finish_job(job, result=result)
                    except HeavyJobCancelledError:
                        _finish_job(job, error="walk-forward 已取消")
                    except Exception as e:
                        _finish_job(job, error=str(e))

                _start_job_thread(job, _run_wf)

        cursor = 0
        tick = 0
        try:
            while True:
                if job.done:
                    if job.error:
                        yield f"event: error\ndata: {json.dumps({'message': job.error}, ensure_ascii=False)}\n\n"
                    elif job.cancel_event.is_set():
                        yield f"event: error\ndata: {json.dumps({'message': 'walk-forward 已取消'}, ensure_ascii=False)}\n\n"
                    elif job.result is not None:
                        yield f"event: done\ndata: {json.dumps(_json_safe(_stamp_daily_data(job.result, job.daily_data_revisions)), ensure_ascii=False, default=str)}\n\n"
                    return
                tick += 1
                if tick % 4 == 0 and await request.is_disconnected():
                    break
                while cursor < len(job.progress):
                    msg = job.progress[cursor]
                    cursor += 1
                    yield f"event: progress\ndata: {json.dumps(msg, ensure_ascii=False, default=str)}\n\n"
                await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            raise

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@router.post("/optimize-robust/cancel")
async def optimize_robust_cancel(request: Request):
    """取消稳健优化任务 — 与 /optimize/cancel 同机制 (回吐 job_key 查表)。"""
    body = await request.json()
    job_key = body.get("job_key", "")
    job = _running_jobs.get(job_key)
    if job and not job.done:
        job.cancel_event.set()
        return {"ok": True}
    return {"ok": False, "message": "任务不存在或已完成"}


@router.post("/walkforward/cancel")
async def walkforward_cancel(request: Request):
    """取消 walk-forward 任务 — 传 stream 首事件回吐的 job_key。"""
    body = await request.json()
    job_key = body.get("job_key", "")
    job = _running_jobs.get(job_key)
    if job and not job.done:
        job.cancel_event.set()
        return {"ok": True}
    return {"ok": False, "message": "任务不存在或已完成"}
