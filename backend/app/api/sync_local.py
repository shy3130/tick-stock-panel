"""本地接口数据同步 API (:3021 数据链) — 复用 pipeline job 机制(前端进度/取消/历史一致)。"""
from __future__ import annotations

import contextlib

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.api.pipeline import _submit_job
from app.services import local_import, preferences

router = APIRouter(prefix="/api/sync", tags=["sync-local"])


class LocalImportIn(BaseModel):
    datasets: list[str] = Field(min_length=1)
    codes: list[str] | None = None
    mode: str = "incremental"  # incremental | full


class DownloadChainIn(BaseModel):
    stages: list[str] | None = None  # None = 三段全跑


class LocalScheduleIn(BaseModel):
    enabled: bool
    hour: int = Field(ge=0, le=23)
    minute: int = Field(ge=0, le=59)


@router.post("/local")
async def run_local_import(body: LocalImportIn, request: Request) -> dict:
    """从 :3021 源库同步选定数据集进平台库 → job(前端轮询 /api/pipeline/jobs/{id})。"""
    repo = request.app.state.repo
    return await _submit_job(
        repo,
        getattr(request.app.state, "quote_service", None),
        lambda progress: (
            lambda: local_import.sync_local_datasets(
                repo, body.datasets, body.codes, body.mode, on_progress=progress),
        ),
    )


@router.post("/download")
async def run_download_chain(body: DownloadChainIn, request: Request) -> dict:
    """三段链: 下载(tdx_down, 无客户端) → 入库(sync.py) → 平台同步; stages 可单独触发。"""
    repo = request.app.state.repo
    return await _submit_job(
        repo,
        getattr(request.app.state, "quote_service", None),
        lambda progress: (
            lambda: local_import.run_download_chain(repo, body.stages, on_progress=progress),
        ),
    )


@router.get("/local/status")
def local_status(request: Request) -> dict:
    """源库/平台两侧数据概况 + 下载链环境自检(前端区块展示)。"""
    try:
        return local_import.local_import_status(request.app.state.repo)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.get("/download/schedule")
def get_download_schedule() -> dict:
    return preferences.get_local_download_schedule()


@router.put("/download/schedule")
def update_download_schedule(body: LocalScheduleIn, request: Request) -> dict:
    """保存本地数据链定时(软件内调度器执行, 无 OS 计划任务)并立即生效。"""
    sched = preferences.set_local_download_schedule(body.enabled, body.hour, body.minute)
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler:
        from app.jobs.daily_pipeline import register_local_download_job

        if sched["enabled"]:
            register_local_download_job(scheduler, request.app.state.repo,
                                        sched["hour"], sched["minute"])
            return {**sched, "scheduled": True}
        with contextlib.suppress(Exception):
            scheduler.remove_job("local_data_download")
        return {**sched, "scheduled": False}
    return {**sched, "scheduled": False}
