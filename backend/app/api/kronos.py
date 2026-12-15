"""Kronos 量价预测 API。

路由前缀: /api/kronos

端点:
  GET  /status                          运行依赖、模型加载状态、时间周期与上下文限制
  POST /predict                         对指定标的生成未来 K 线与量价分析
  POST /backtest                        同步历史准确率回测（测试/脚本用）
  POST /backtest/jobs                   提交后台回测任务，立即返回 job_id
  GET  /backtest/jobs/{job_id}/stream   通过 SSE 读取 accepted/progress/done/error 事件
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.kronos import service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/kronos", tags=["kronos"])

# 单次回测推理预算 = max_windows × pred_len × sample_count。
# 默认 40×5×1 = 200；上限 1200 约为默认 6 倍，覆盖常见 40×20、60×5×3 等组合，
# 同时拒绝 120×20×10 = 24000 这类会长时间占住全局推理锁的请求。
BACKTEST_WORK_BUDGET = 1200
# Kronos 推理持有进程级 _INFER_LOCK，多个回测并发只会在锁上排队并占用任务槽；
# 因此同一时刻只允许 1 个后台回测，超出立即 429 而不是排队。
_MAX_CONCURRENT_BACKTEST_JOBS = 1
# 单个后台回测任务的最长存活时间（秒）；超时置位取消标记，服务在下一窗口开始前停止。
_BACKTEST_JOB_TIMEOUT_SECONDS = 30 * 60
# 任务完成/失败/取消后的结果保留时间（秒），用于 SSE 重连与结果读取。
_BACKTEST_JOB_RETENTION_SECONDS = 5 * 60
# 任务表上限；配合 TTL 清理防止字典无限增长。
_MAX_RETAINED_BACKTEST_JOBS = 32
_BACKTEST_STREAM_POLL_SECONDS = 0.1


@dataclass
class _BacktestJob:
    id: str
    symbol: str
    cancel_event: threading.Event = field(default_factory=threading.Event)
    progress: list[dict[str, Any]] = field(default_factory=list)
    result: dict[str, Any] | None = None
    error: str | None = None
    cancel_reason: str | None = None
    done: bool = False
    created_at: float = field(default_factory=time.monotonic)
    finished_at: float | None = None
    timeout_timer: threading.Timer | None = None
    expiry_timer: threading.Timer | None = None


_backtest_jobs: dict[str, _BacktestJob] = {}
_backtest_jobs_lock = threading.Lock()


def _sse_event(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


def _check_backtest_budget(req: BacktestRequest) -> None:
    units = req.max_windows * req.pred_len * req.sample_count
    if units <= BACKTEST_WORK_BUDGET:
        return
    per_window = req.pred_len * req.sample_count
    if per_window > BACKTEST_WORK_BUDGET:
        suggestion = (
            f"请同时降低预测根数与采样路径，使 pred_len × sample_count 不超过 {BACKTEST_WORK_BUDGET}"
        )
    else:
        suggested_windows = max(1, BACKTEST_WORK_BUDGET // per_window)
        suggestion = (
            f"建议将最大窗口降至 {suggested_windows}，或使用默认 40 窗口 × 5 根 × 1 采样路径"
            "（预算占用 200）"
        )
    raise HTTPException(
        status_code=400,
        detail=(
            f"回测参数组合过大: max_windows × pred_len × sample_count = {units}，"
            f"预算上限 {BACKTEST_WORK_BUDGET}；{suggestion}。"
        ),
    )


def _prune_backtest_jobs_locked(now: float | None = None) -> None:
    now = time.monotonic() if now is None else now
    for job_id, job in list(_backtest_jobs.items()):
        if (
            job.done
            and job.finished_at is not None
            and now - job.finished_at >= _BACKTEST_JOB_RETENTION_SECONDS
        ):
            _backtest_jobs.pop(job_id, None)
    finished = sorted(
        (job.finished_at or 0.0, job_id)
        for job_id, job in _backtest_jobs.items()
        if job.done
    )
    while len(_backtest_jobs) > _MAX_RETAINED_BACKTEST_JOBS and finished:
        _, job_id = finished.pop(0)
        _backtest_jobs.pop(job_id, None)


def _schedule_backtest_job_expiry(job: _BacktestJob) -> None:
    def _expire() -> None:
        with _backtest_jobs_lock:
            if _backtest_jobs.get(job.id) is job:
                _backtest_jobs.pop(job.id, None)

    timer = threading.Timer(_BACKTEST_JOB_RETENTION_SECONDS, _expire)
    timer.daemon = True
    with _backtest_jobs_lock:
        job.expiry_timer = timer
    timer.start()


def _append_backtest_progress(job: _BacktestJob, payload: dict[str, Any]) -> None:
    with _backtest_jobs_lock:
        if not job.done:
            job.progress.append(payload)


def _finish_backtest_job(
    job: _BacktestJob, *, result: dict[str, Any] | None = None, error: str | None = None,
) -> None:
    with _backtest_jobs_lock:
        if job.done:
            return
        job.result = result
        job.error = error
        job.done = True
        job.finished_at = time.monotonic()
        timeout_timer = job.timeout_timer
        job.timeout_timer = None
    if timeout_timer is not None:
        timeout_timer.cancel()
    _schedule_backtest_job_expiry(job)


def _mark_backtest_job_timed_out(job_id: str) -> None:
    with _backtest_jobs_lock:
        job = _backtest_jobs.get(job_id)
        if job is None or job.done:
            return
        if job.cancel_reason is None:
            job.cancel_reason = (
                f"Kronos 回测超过最长运行时间（{_BACKTEST_JOB_TIMEOUT_SECONDS} 秒），已取消"
            )
        job.cancel_event.set()


def _run_backtest_job(job: _BacktestJob, repo, req: BacktestRequest, symbol: str) -> None:
    try:
        result = service.backtest(
            repo,
            symbol,
            req.start_date,
            req.end_date,
            timeframe=req.timeframe,
            lookback=req.lookback,
            pred_len=req.pred_len,
            step=req.step,
            temperature=req.temperature,
            top_p=req.top_p,
            sample_count=req.sample_count,
            max_windows=req.max_windows,
            seed=req.seed,
            progress_callback=lambda payload: _append_backtest_progress(job, payload),
            cancel_event=job.cancel_event,
        )
    except service.KronosCancelledError:
        with _backtest_jobs_lock:
            reason = job.cancel_reason or "Kronos 回测已取消"
        _finish_backtest_job(job, error=reason)
    except service.KronosDataError as exc:
        _finish_backtest_job(job, error=str(exc))
    except service.KronosUnavailableError as exc:
        _finish_backtest_job(job, error=f"模型暂不可用：{exc}")
    except Exception as exc:  # 后台任务必须把异常转成 SSE error 事件
        logger.exception("Kronos 回测任务失败: job=%s symbol=%s", job.id, symbol)
        _finish_backtest_job(job, error=f"Kronos 回测失败: {exc}")
    else:
        _finish_backtest_job(job, result=result)


class BacktestRequest(BaseModel):
    symbol: str = Field(min_length=1, max_length=32, description="A 股正股代码")
    start_date: date
    end_date: date
    timeframe: Literal["1d"] = "1d"
    lookback: int = Field(default=120, ge=service.MIN_CONTEXT, le=service.MAX_CONTEXT)
    pred_len: int = Field(default=5, ge=1, le=service.MAX_BACKTEST_STEPS)
    step: int = Field(default=5, ge=1, le=60, description="窗口起点间隔(K 线根数)")
    temperature: float = Field(default=1.0, ge=0.1, le=2.0)
    top_p: float = Field(default=0.9, ge=0.1, le=1.0)
    sample_count: int = Field(default=1, ge=1, le=10)
    max_windows: int = Field(default=service.DEFAULT_BACKTEST_WINDOWS, ge=1, le=service.MAX_BACKTEST_WINDOWS)
    seed: int | None = Field(default=42, ge=0, le=2**31 - 1)


class PredictRequest(BaseModel):
    symbol: str = Field(min_length=1, max_length=32, description="标的代码, 如 600519.SH")
    timeframe: Literal["1m", "5m", "15m", "30m", "60m", "1d", "1M"] = "1d"
    lookback: int = Field(default=250, ge=service.MIN_CONTEXT, le=service.MAX_CONTEXT,
                          description="使用的最近 K 线根数")
    pred_len: int = Field(default=service.DEFAULT_PRED_LEN, ge=1, le=service.MAX_PRED_LEN,
                          description="预测未来 K 线根数")
    temperature: float = Field(default=1.0, ge=0.1, le=2.0)
    top_p: float = Field(default=0.9, ge=0.1, le=1.0)
    sample_count: int = Field(default=1, ge=1, le=10)


@router.get("/status")
def status() -> dict:
    return {
        **service.engine_status(),
        "min_context": service.MIN_CONTEXT,
        "max_context": service.MAX_CONTEXT,
        "max_pred_len": service.MAX_PRED_LEN,
        "timeframes": [
            {
                "value": key,
                "label": spec.label,
                "default_lookback": spec.default_lookback,
                "intraday": spec.intraday,
            }
            for key, spec in service.TIMEFRAMES.items()
        ],
    }


@router.post("/predict")
def predict(request: Request, req: PredictRequest):
    repo = getattr(request.app.state, "repo", None)
    if repo is None:
        raise HTTPException(503, "数据仓库尚未就绪")
    symbol = req.symbol.strip().upper()
    if not symbol:
        raise HTTPException(400, "symbol 不能为空")
    try:
        return service.predict(
            repo,
            symbol,
            timeframe=req.timeframe,
            lookback=req.lookback,
            pred_len=req.pred_len,
            temperature=req.temperature,
            top_p=req.top_p,
            sample_count=req.sample_count,
        )
    except service.KronosDataError as exc:
        raise HTTPException(400, str(exc)) from exc
    except service.KronosUnavailableError as exc:
        raise HTTPException(503, str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Kronos 预测失败: symbol=%s timeframe=%s", req.symbol, req.timeframe)
        raise HTTPException(500, f"Kronos 预测失败: {exc}") from exc


@router.post("/backtest")
def backtest(request: Request, req: BacktestRequest):
    repo = getattr(request.app.state, "repo", None)
    if repo is None:
        raise HTTPException(503, "数据仓库尚未就绪")
    symbol = req.symbol.strip().upper()
    if not symbol:
        raise HTTPException(400, "symbol 不能为空")
    _check_backtest_budget(req)
    try:
        return service.backtest(
            repo,
            symbol,
            req.start_date,
            req.end_date,
            timeframe=req.timeframe,
            lookback=req.lookback,
            pred_len=req.pred_len,
            step=req.step,
            temperature=req.temperature,
            top_p=req.top_p,
            sample_count=req.sample_count,
            max_windows=req.max_windows,
            seed=req.seed,
        )
    except service.KronosDataError as exc:
        raise HTTPException(400, str(exc)) from exc
    except service.KronosUnavailableError as exc:
        raise HTTPException(503, str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Kronos 回测失败: symbol=%s", req.symbol)
        raise HTTPException(500, f"Kronos 回测失败: {exc}") from exc


@router.post("/backtest/jobs", status_code=202)
def submit_backtest_job(request: Request, req: BacktestRequest):
    repo = getattr(request.app.state, "repo", None)
    if repo is None:
        raise HTTPException(503, "数据仓库尚未就绪")
    symbol = req.symbol.strip().upper()
    if not symbol:
        raise HTTPException(400, "symbol 不能为空")
    _check_backtest_budget(req)

    now = time.monotonic()
    active = 0
    with _backtest_jobs_lock:
        _prune_backtest_jobs_locked(now)
        active = sum(1 for job in _backtest_jobs.values() if not job.done)
        if active >= _MAX_CONCURRENT_BACKTEST_JOBS:
            raise HTTPException(
                status_code=429,
                detail="已有 Kronos 回测任务正在运行，请等待完成或取消后再试",
                headers={"Retry-After": "5"},
            )
        job = _BacktestJob(id=uuid.uuid4().hex[:12], symbol=symbol)
        _backtest_jobs[job.id] = job

    timeout_timer = threading.Timer(
        _BACKTEST_JOB_TIMEOUT_SECONDS,
        _mark_backtest_job_timed_out,
        args=(job.id,),
    )
    timeout_timer.daemon = True
    job.timeout_timer = timeout_timer
    timeout_timer.start()
    try:
        threading.Thread(
            target=_run_backtest_job,
            args=(job, repo, req, symbol),
            daemon=True,
            name=f"kronos-backtest-{job.id}",
        ).start()
    except RuntimeError as exc:
        _finish_backtest_job(job, error="无法启动 Kronos 回测任务，请稍后重试")
        raise HTTPException(503, "无法启动 Kronos 回测任务，请稍后重试") from exc
    return {"job_id": job.id, "status": "accepted"}


async def _backtest_job_events(request: Request, job: _BacktestJob):
    yield _sse_event("accepted", {
        "job_id": job.id,
        "symbol": job.symbol,
        "status": "accepted",
    })
    cursor = 0
    try:
        while True:
            with _backtest_jobs_lock:
                progress = job.progress[cursor:]
                cursor += len(progress)
                done = job.done
                error = job.error
                result = job.result
            for item in progress:
                yield _sse_event("progress", item)
            if done:
                if error:
                    yield _sse_event("error", {"message": error})
                elif result is not None:
                    yield _sse_event("done", result)
                else:
                    yield _sse_event("error", {"message": "Kronos 回测结束但未返回结果"})
                return
            if await request.is_disconnected():
                with _backtest_jobs_lock:
                    if not job.done:
                        if job.cancel_reason is None:
                            job.cancel_reason = "客户端断开连接，回测已取消"
                        job.cancel_event.set()
                return
            await asyncio.sleep(_BACKTEST_STREAM_POLL_SECONDS)
    except asyncio.CancelledError:
        with _backtest_jobs_lock:
            if not job.done:
                if job.cancel_reason is None:
                    job.cancel_reason = "客户端断开连接，回测已取消"
                job.cancel_event.set()
        raise


@router.get("/backtest/jobs/{job_id}/stream")
async def stream_backtest_job(request: Request, job_id: str):
    with _backtest_jobs_lock:
        _prune_backtest_jobs_locked()
        job = _backtest_jobs.get(job_id)
    if job is None:
        raise HTTPException(404, "Kronos 回测任务不存在或已过期")
    return StreamingResponse(
        _backtest_job_events(request, job),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
