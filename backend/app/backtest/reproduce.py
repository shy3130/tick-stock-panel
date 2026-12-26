"""复现归档服务（v1）：reproduce.jsonl 的原子追加、历史读取、最新摘要与聚合统计。

设计依据：docs/signal_freeze_design.md §4.3（reproduce.jsonl）、§5（存储布局）、
§7（一键复现八步流程）与 §10.2 验收用例 13-20。

约定：
- 每次复现写一行独立 JSON 到 `<data_dir>/signal_freezes/<freeze_id>/reproduce.jsonl`；
- 追加采用「文件锁 + 唯一临时文件 + os.replace」原子替换，避免并发写交错与半截行；
- 单行损坏只跳过该行，不影响其他行读取；
- `<data_dir>/signal_freezes/reproduce_index.jsonl` 只是列表加速索引，不是事实来源；
  索引缺失/损坏时按目录扫描补齐（只读，不修改任何冻结记录）。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from collections import Counter
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.backtest.signal_freeze import (
    ERROR_INVALID_ID,
    ERROR_LOCKED,
    SignalFreezeError,
)

__all__ = [
    "REPRODUCE_FILE",
    "REPRODUCE_INDEX_FILE",
    "STATUSES",
    "VERDICT_PRIORITY",
    "ReproduceRecord",
    "append_reproduce_entry",
    "latest_reproduce",
    "read_reproduce_history",
    "reproduce_summary",
]

REPRODUCE_FILE = "reproduce.jsonl"
REPRODUCE_INDEX_FILE = "reproduce_index.jsonl"
_REPRODUCE_LOCK = ".reproduce.lock"
_REPRODUCE_INDEX_LOCK = ".reproduce_index.lock"

# 7 档判定（§3.4）；VERDICT_PRIORITY 为固定优先级，不得颠倒。
STATUSES = (
    "identical",
    "identical_runtime_diff",
    "signal_diff",
    "data_drift",
    "config_diff",
    "code_diff",
    "error",
)
VERDICT_PRIORITY = (
    "code_diff",
    "config_diff",
    "data_drift",
    "signal_diff",
    "identical",
    "identical_runtime_diff",
    "error",
)

_FREEZE_ID = re.compile(r"^[0-9a-f]{64}$")
_LOCK_TIMEOUT_SECONDS = 30.0
_LOCK_STALE_SECONDS = 120.0
_LOCK_POLL_SECONDS = 0.005
_REPLACE_ATTEMPTS = 25
_REPLACE_DELAY_SECONDS = 0.01
_MAX_HISTORY_LIMIT = 1_000_000


@dataclass
class ReproduceRecord:
    """一次复现的归档记录；字段对应任务要求的 ReproduceRecord。"""

    freeze_id: str
    freeze_version: int
    status: str
    verdict: str = ""
    rerun_source: str = "static"
    command: str = ""
    started_at: str = ""
    finished_at: str = ""
    elapsed_s: float = 0.0
    data_hash: str | None = None
    code_hash: str | None = None
    config_hash: str | None = None
    signal_hash: str | None = None
    runtime_hash: str | None = None
    differences: dict[str, Any] = field(default_factory=dict)
    issues: list[dict[str, Any]] = field(default_factory=list)
    created_at: str | None = None
    expected: dict[str, Any] = field(default_factory=dict)
    matches: dict[str, bool] = field(default_factory=dict)
    error: str | None = None
    audit: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if not self.verdict:
            self.verdict = self.status
        if not self.created_at:
            self.created_at = self.finished_at or self.started_at or datetime.now(UTC).isoformat()
        if self.differences is None:
            self.differences = {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "freeze_id": self.freeze_id,
            "freeze_version": int(self.freeze_version),
            "status": self.status,
            "verdict": self.verdict or self.status,
            "rerun_source": self.rerun_source,
            "command": self.command,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed_s": float(self.elapsed_s),
            "data_hash": self.data_hash,
            "code_hash": self.code_hash,
            "config_hash": self.config_hash,
            "signal_hash": self.signal_hash,
            "runtime_hash": self.runtime_hash,
            "differences": dict(self.differences or {}),
            "issues": list(self.issues or []),
            "created_at": self.created_at,
            "expected": dict(self.expected or {}),
            "matches": dict(self.matches or {}),
            "error": self.error,
            "audit": self.audit,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> ReproduceRecord:
        known = {item.name for item in fields(cls)}
        payload = {key: item for key, item in value.items() if key in known}
        payload.setdefault("freeze_id", str(value.get("freeze_id") or ""))
        payload.setdefault("freeze_version", int(value.get("freeze_version") or 1))
        payload.setdefault("status", str(value.get("status") or "error"))
        if "verdict" not in payload or not payload["verdict"]:
            payload["verdict"] = payload["status"]
        if "created_at" not in payload or not payload.get("created_at"):
            payload["created_at"] = (
                value.get("created_at")
                or value.get("finished_at")
                or value.get("started_at")
                or value.get("at")
            )
        return cls(**payload)


# ---------------------------------------------------------------------------
# 路径 / 锁 / 原子写
# ---------------------------------------------------------------------------


def _default_data_dir() -> Path:
    from app.config import settings

    return Path(settings.data_dir)


def _resolved(path: Path) -> Path:
    # 与 evidence._resolved / signal_freeze._resolved 同口径：去掉 Windows \\?\ 前缀。
    text = str(path.resolve())
    for prefix, replacement in (("\\\\?\\UNC\\", "\\\\"), ("\\\\?\\", "")):
        if text.startswith(prefix):
            text = replacement + text[len(prefix):]
            break
    return Path(text)


def _store_data_dir(data_dir: Path | str | None) -> Path:
    return _resolved(Path(data_dir)) if data_dir is not None else _resolved(_default_data_dir())


def _validate_freeze_id(freeze_id: Any) -> str:
    if not isinstance(freeze_id, str) or not _FREEZE_ID.fullmatch(freeze_id):
        raise SignalFreezeError(ERROR_INVALID_ID, f"冻结编号无效: {freeze_id!r}")
    return freeze_id


def _freeze_root(data_dir: Path | str | None) -> Path:
    return _store_data_dir(data_dir) / "signal_freezes"


def _freeze_dir(data_dir: Path | str | None, freeze_id: str) -> Path:
    _validate_freeze_id(freeze_id)
    root = _freeze_root(data_dir)
    path = root / freeze_id
    if _resolved(path) != path:
        raise SignalFreezeError(ERROR_INVALID_ID, f"冻结目录无效: {freeze_id}")
    return path


@contextmanager
def _exclusive_lock(lock_path: Path, *, timeout: float = _LOCK_TIMEOUT_SECONDS) -> Iterator[None]:
    """O_EXCL 文件锁（跨线程/跨进程）；崩溃遗留的过期锁会被清理。"""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    while True:
        try:
            descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            try:
                age = time.time() - lock_path.stat().st_mtime
            except OSError:
                age = 0.0
            if age > _LOCK_STALE_SECONDS:
                lock_path.unlink(missing_ok=True)
                continue
            if time.monotonic() > deadline:
                raise SignalFreezeError(ERROR_LOCKED, f"等待写锁超时: {lock_path.name}") from None
            time.sleep(_LOCK_POLL_SECONDS)
        except PermissionError:
            if time.monotonic() > deadline:
                raise SignalFreezeError(ERROR_LOCKED, f"等待写锁超时: {lock_path.name}") from None
            time.sleep(_LOCK_POLL_SECONDS)
        else:
            os.close(descriptor)
            break
    try:
        yield
    finally:
        lock_path.unlink(missing_ok=True)


def _replace_with_retry(source: Path, target: Path) -> None:
    """Windows 上目标正被并发读取时 os.replace 会短暂 PermissionError，短退避重试。"""
    last: OSError | None = None
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(source, target)
            return
        except PermissionError as exc:
            last = exc
            if attempt + 1 < _REPLACE_ATTEMPTS:
                time.sleep(_REPLACE_DELAY_SECONDS)
    assert last is not None
    raise last


def _read_text_retry(path: Path) -> str:
    last: OSError | None = None
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""
        except PermissionError as exc:
            last = exc
            if attempt + 1 < _REPLACE_ATTEMPTS:
                time.sleep(_REPLACE_DELAY_SECONDS)
    assert last is not None
    raise last


def _atomic_replace_text(path: Path, text: str) -> None:
    """唯一临时文件 + fsync + os.replace；失败时清理临时文件，不留下 .tmp 残留。"""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_retry(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _dump_line(value: Mapping[str, Any]) -> str:
    # allow_nan=False 与冻结记录同口径；default=str 兜底非原生类型；单行无换行。
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
        default=str,
    )


# ---------------------------------------------------------------------------
# 追加 / 索引
# ---------------------------------------------------------------------------


def _normalize_entry(freeze_id: str, entry: Mapping[str, Any] | ReproduceRecord) -> dict[str, Any]:
    if isinstance(entry, ReproduceRecord):
        payload = entry.to_dict()
    elif isinstance(entry, Mapping):
        payload = dict(entry)
    else:
        raise ValueError("entry 必须是映射或 ReproduceRecord")
    existing_id = payload.get("freeze_id")
    if existing_id is not None and existing_id != freeze_id:
        raise ValueError(f"entry.freeze_id 与参数不一致: {existing_id!r} != {freeze_id!r}")
    payload["freeze_id"] = freeze_id
    status = payload.get("status")
    if status not in STATUSES:
        raise ValueError(f"status 无效: {status!r}")
    if not payload.get("verdict"):
        payload["verdict"] = status
    created = (
        payload.get("created_at")
        or payload.get("finished_at")
        or payload.get("started_at")
        or payload.get("at")
        or datetime.now(UTC).isoformat()
    )
    payload["created_at"] = str(created)
    return payload


def _index_summary(payload: Mapping[str, Any]) -> dict[str, Any]:
    differences = payload.get("differences")
    if isinstance(differences, Mapping):
        diff_counts = {
            "missing": int(differences.get("missing", 0)),
            "extra": int(differences.get("extra", 0)),
            "changed": int(differences.get("changed", 0)),
        }
    else:
        diff_counts = {"missing": 0, "extra": 0, "changed": 0}
    return {
        "freeze_id": payload.get("freeze_id"),
        "created_at": payload.get("created_at"),
        "started_at": payload.get("started_at"),
        "finished_at": payload.get("finished_at"),
        "status": payload.get("status"),
        "verdict": payload.get("verdict"),
        "rerun_source": payload.get("rerun_source"),
        "data_hash": payload.get("data_hash"),
        "code_hash": payload.get("code_hash"),
        "config_hash": payload.get("config_hash"),
        "signal_hash": payload.get("signal_hash"),
        "runtime_hash": payload.get("runtime_hash"),
        "differences": diff_counts,
        "error": payload.get("error"),
    }


def _append_index(resolved: Path, payload: Mapping[str, Any]) -> None:
    """追加全局复现索引；索引只是列表加速，失败不阻塞归档。"""
    root = _freeze_root(resolved)
    index_path = root / REPRODUCE_INDEX_FILE
    line = _dump_line(_index_summary(payload))
    try:
        root.mkdir(parents=True, exist_ok=True)
        with (
            _exclusive_lock(root / _REPRODUCE_INDEX_LOCK),
            index_path.open("a", encoding="utf-8", newline="\n") as handle,
        ):
            handle.write(line + "\n")
            handle.flush()
    except (OSError, SignalFreezeError):
        # 索引缺失/损坏时读取侧会回退到目录扫描（只读），不影响事实来源。
        return


def append_reproduce_entry(
    freeze_id: str,
    entry: Mapping[str, Any] | ReproduceRecord,
    *,
    data_dir: Path | str | None = None,
) -> dict[str, Any]:
    """追加一条复现记录到 reproduce.jsonl（原子写，单行独立 JSON）。

    - 用每 freeze 文件锁串行化读-改-写，避免并发追加丢行/交错；
    - 写唯一临时文件后 os.replace，目标路径不会出现半截内容；
    - 既有文件内容原样保留（含损坏行），新行独立成行。
    """
    _validate_freeze_id(freeze_id)
    payload = _normalize_entry(freeze_id, entry)
    line = _dump_line(payload)
    resolved = _store_data_dir(data_dir)
    target = _freeze_dir(resolved, freeze_id)
    target.mkdir(parents=True, exist_ok=True)
    path = target / REPRODUCE_FILE
    with _exclusive_lock(target / _REPRODUCE_LOCK):
        existing = _read_text_retry(path) if path.is_file() else ""
        if existing and not existing.endswith("\n"):
            existing += "\n"
        _atomic_replace_text(path, existing + line + "\n")
    _append_index(resolved, payload)
    return payload


# ---------------------------------------------------------------------------
# 读取 / 最新 / 汇总
# ---------------------------------------------------------------------------


def _parse_lines(text: str) -> tuple[list[dict[str, Any]], bool]:
    """逐行独立解析；返回 (有效条目, 是否存在损坏行)。"""
    entries: list[dict[str, Any]] = []
    corrupt = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except ValueError:
            corrupt = True
            continue
        if isinstance(value, dict):
            entries.append(value)
        else:
            corrupt = True
    return entries, corrupt


def _entry_key(entry: Mapping[str, Any]) -> tuple:
    return (
        str(entry.get("created_at") or entry.get("at") or ""),
        str(entry.get("status") or ""),
        str(entry.get("signal_hash") or entry.get("signal_sha256") or ""),
        str(entry.get("data_hash") or entry.get("data_sha256") or ""),
        str(entry.get("started_at") or ""),
    )


def _read_history_all(freeze_id: str, resolved: Path) -> list[dict[str, Any]]:
    """读取某 freeze 的全部复现历史（已按 created_at 倒序）。

    事实来源是 `<freeze_dir>/reproduce.jsonl`；全局索引仅作加速/兜底。
    索引缺失或含损坏行时，只读扫描 signal_freezes/*/reproduce.jsonl 补齐。
    """
    root = _freeze_root(resolved)
    collected: list[tuple[int, dict[str, Any]]] = []
    seen: set[tuple] = set()
    order = 0

    def add(entry: Mapping[str, Any], *, require_freeze_id: bool) -> None:
        nonlocal order
        if not isinstance(entry, Mapping):
            return
        entry_freeze_id = entry.get("freeze_id")
        if entry_freeze_id is None:
            if require_freeze_id:
                return
        elif entry_freeze_id != freeze_id:
            return
        payload = dict(entry)
        payload.setdefault("freeze_id", freeze_id)
        key = _entry_key(payload)
        if key in seen:
            return
        seen.add(key)
        collected.append((order, payload))
        order += 1

    # 1) 事实来源：该 freeze 自己的 reproduce.jsonl（单行损坏跳过，不影响其他行）
    target_file = _freeze_dir(resolved, freeze_id) / REPRODUCE_FILE
    file_missing = True
    if target_file.is_file():
        file_missing = False
        entries, _ = _parse_lines(_read_text_retry(target_file))
        for entry in entries:
            add(entry, require_freeze_id=False)

    # 2) 全局索引（加速）；损坏/缺失则标记需要目录扫描补齐
    index_path = root / REPRODUCE_INDEX_FILE
    index_needs_scan = True
    if index_path.is_file():
        index_entries, index_corrupt = _parse_lines(_read_text_retry(index_path))
        index_needs_scan = index_corrupt
        for entry in index_entries:
            if entry.get("freeze_id") == freeze_id:
                add(entry, require_freeze_id=True)

    # 3) 索引损坏/缺失（或事实文件缺失）→ 只读扫描目录补齐
    if (index_needs_scan or file_missing) and root.is_dir():
        for child in sorted(root.iterdir()):
            if not child.is_dir() or not _FREEZE_ID.fullmatch(child.name):
                continue
            candidate = child / REPRODUCE_FILE
            if not candidate.is_file():
                continue
            entries, _ = _parse_lines(_read_text_retry(candidate))
            own_dir = child.name == freeze_id
            for entry in entries:
                add(entry, require_freeze_id=not own_dir)

    # created_at 倒序；时间戳相同时后写入的行（order 更大）视为更新。
    collected.sort(
        key=lambda item: (
            str(item[1].get("created_at") or item[1].get("at") or ""),
            item[0],
        ),
        reverse=True,
    )
    return [entry for _, entry in collected]


def read_reproduce_history(
    freeze_id: str,
    limit: int = 50,
    offset: int = 0,
    *,
    data_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """按 created_at 倒序分页读取复现历史；单行损坏不影响其他行。"""
    _validate_freeze_id(freeze_id)
    if limit < 0 or offset < 0:
        raise ValueError("limit/offset 不能为负数")
    resolved = _store_data_dir(data_dir)
    entries = _read_history_all(freeze_id, resolved)
    return entries[offset:offset + limit]


def latest_reproduce(
    freeze_id: str,
    *,
    data_dir: Path | str | None = None,
) -> dict[str, Any] | None:
    """最近一次复现摘要；无记录返回 None。"""
    history = read_reproduce_history(freeze_id, limit=1, offset=0, data_dir=data_dir)
    return history[0] if history else None


def reproduce_summary(
    freeze_id: str,
    *,
    data_dir: Path | str | None = None,
    recent_limit: int = 20,
) -> dict[str, Any]:
    """按 status 聚合计数 + 最近 N 次判定序列（倒序，最新在前）。"""
    _validate_freeze_id(freeze_id)
    resolved = _store_data_dir(data_dir)
    entries = _read_history_all(freeze_id, resolved)
    by_status = dict(Counter(str(entry.get("status") or "unknown") for entry in entries))
    count = max(int(recent_limit), 0)
    recent_statuses = [
        str(entry.get("status") or "unknown") for entry in entries[:count]
    ]
    latest = entries[0] if entries else None
    return {
        "freeze_id": freeze_id,
        "total": len(entries),
        "by_status": by_status,
        "recent_statuses": recent_statuses,
        "latest": latest,
        "latest_status": latest.get("status") if latest else None,
        "first_at": entries[-1].get("created_at") if entries else None,
        "last_at": latest.get("created_at") if latest else None,
    }
