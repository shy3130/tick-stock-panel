"""复现查询 API（v1）：最近一次复现 / 历史分页 / 聚合统计 / 审计扫描。

设计依据：docs/signal_freeze_design.md §4.3 / §7 / §8 与任务验收用例 13-20。
本文件只新增路由，不修改任何已有路由文件；挂载方式与 ``app.backtest.api`` 一致，
由调用方 ``app.include_router(reproduce.router)`` 即可（前缀 ``/api/v1/backtest``）。
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from app.backtest import audit_bridge
from app.backtest import reproduce as reproduce_store
from app.backtest.signal_freeze import (
    ERROR_ID_COLLISION,
    ERROR_INTEGRITY_MISMATCH,
    ERROR_INVALID_ID,
    ERROR_LOCKED,
    ERROR_NOT_FOUND,
    ERROR_TOO_LARGE,
    ERROR_TOO_MANY_SIGNALS,
    SignalFreezeError,
)

router = APIRouter(prefix="/api/v1/backtest", tags=["reproduce"])

_DEFAULT_LIMIT = 50
_MAX_TOTAL = 1_000_000
ERROR_INVALID_REQUEST = "reproduce.invalidRequest"

ERROR_STATUS: dict[str, int] = {
    ERROR_INVALID_ID: 400,
    ERROR_NOT_FOUND: 404,
    ERROR_INTEGRITY_MISMATCH: 409,
    ERROR_ID_COLLISION: 409,
    ERROR_TOO_MANY_SIGNALS: 400,
    ERROR_TOO_LARGE: 413,
    ERROR_LOCKED: 409,
}


def _error(code: str, message: str, *, status_code: int | None = None) -> HTTPException:
    resolved = status_code if status_code is not None else ERROR_STATUS.get(code, 500)
    return HTTPException(status_code=resolved, detail={"code": code, "message": message})


def _signal_freeze_http(exc: SignalFreezeError) -> HTTPException:
    message = str(exc)
    prefix = f"{exc.code}: "
    if message.startswith(prefix):
        message = message[len(prefix):]
    return _error(exc.code, message)


def _resolved(path: Path) -> Path:
    text = str(path.resolve())
    for prefix, replacement in (("\\\\?\\UNC\\", "\\\\"), ("\\\\?\\", "")):
        if text.startswith(prefix):
            text = replacement + text[len(prefix):]
            break
    return Path(text)


def _default_data_dir() -> Path:
    from app.config import settings

    return Path(settings.data_dir)


def _data_dir(request: Request) -> Path:
    repo = getattr(request.app.state, "repo", None)
    store = getattr(repo, "store", None)
    data_dir = getattr(store, "data_dir", None)
    if data_dir is not None:
        return _resolved(Path(data_dir))
    return _resolved(_default_data_dir())


def _raise_mapped(exc: Exception) -> None:
    if isinstance(exc, SignalFreezeError):
        raise _signal_freeze_http(exc) from exc
    if isinstance(exc, ValueError):
        raise _error(ERROR_INVALID_REQUEST, str(exc), status_code=400) from exc
    raise exc


@router.get("/reproduce/{freeze_id}")
def get_latest_reproduce(freeze_id: str, request: Request) -> dict[str, Any] | None:
    """最近一次复现摘要；无记录返回 null。"""
    try:
        return reproduce_store.latest_reproduce(freeze_id, data_dir=_data_dir(request))
    except Exception as exc:
        _raise_mapped(exc)
        raise  # pragma: no cover — _raise_mapped 必然抛出


@router.get("/reproduce/{freeze_id}/history")
def get_reproduce_history(
    freeze_id: str,
    request: Request,
    limit: int = Query(default=_DEFAULT_LIMIT),
    offset: int = Query(default=0),
) -> dict[str, Any]:
    """复现历史分页（created_at 倒序）。"""
    if limit < 0 or offset < 0:
        raise _error(ERROR_INVALID_REQUEST, "limit/offset 不能为负数", status_code=400)
    data_dir = _data_dir(request)
    try:
        items = reproduce_store.read_reproduce_history(
            freeze_id, limit=limit, offset=offset, data_dir=data_dir,
        )
        total = len(reproduce_store.read_reproduce_history(
            freeze_id, limit=_MAX_TOTAL, offset=0, data_dir=data_dir,
        ))
    except Exception as exc:
        _raise_mapped(exc)
        raise  # pragma: no cover
    return {
        "freeze_id": freeze_id,
        "items": items,
        "limit": limit,
        "offset": offset,
        "total": total,
    }


@router.get("/reproduce/{freeze_id}/summary")
def get_reproduce_summary(
    freeze_id: str,
    request: Request,
    recent_limit: int = Query(default=20),
) -> dict[str, Any]:
    """按 status 聚合计数 + 最近 N 次判定序列。"""
    if recent_limit < 0:
        raise _error(ERROR_INVALID_REQUEST, "recent_limit 不能为负数", status_code=400)
    try:
        return reproduce_store.reproduce_summary(
            freeze_id, data_dir=_data_dir(request), recent_limit=recent_limit,
        )
    except Exception as exc:
        _raise_mapped(exc)
        raise  # pragma: no cover


@router.post("/reproduce/{freeze_id}/scan")
def scan_reproduce_issues(freeze_id: str, request: Request) -> dict[str, Any]:
    """审计扫描：冻结记录 + 复现历史 + 信号快照 → Issue 清单。"""
    try:
        issues = audit_bridge.scan_for_issues(freeze_id, data_dir=_data_dir(request))
    except Exception as exc:
        _raise_mapped(exc)
        raise  # pragma: no cover
    by_kind = dict(Counter(str(issue.get("kind") or "") for issue in issues))
    by_severity = dict(Counter(str(issue.get("severity") or "") for issue in issues))
    return {
        "freeze_id": freeze_id,
        "count": len(issues),
        "issues": issues,
        "by_kind": by_kind,
        "by_severity": by_severity,
    }
