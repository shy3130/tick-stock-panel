"""Bootstrap storage configuration for desktop data directory pinning and migration.

This module intentionally uses only the Python standard library plus ``fs_utils`` so
desktop startup can inspect/validate the pinned data directory *before* importing
``app.main``, ``DataStore``, or ``DesktopStore`` (which would otherwise create
directories or acquire locks under an unmounted/wrong path).
"""
from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import threading
import uuid
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from typing import Any

from app.services.fs_utils import replace_file_with_retry

logger = logging.getLogger(__name__)

STORAGE_SCHEMA_VERSION = 1
MIGRATION_MARKER = ".tsp-migration.in-progress.json"
DIRECTORY_ID = ".tsp-storage-id"
_CONFIG_FILENAME = "desktop_storage.json"
_MIGRATION_LOG_FILENAME = "migration.log"
_VALID_MODES = frozenset({"migrate", "rebind"})
_VALID_PENDING_STATES = frozenset({"requested", "copying", "verifying"})


class StorageBootstrapError(RuntimeError):
    """Raised when the desktop storage bootstrap file is corrupt or unreadable."""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def bootstrap_config_dir() -> Path:
    """Return the fixed per-user directory holding desktop bootstrap config.

    Crucially, this directory is *outside* every platform's default ``data_dir``
    and application install directory so upgrading the app or deleting an old
    data directory after migration never destroys the pointer file:
      - macOS: ``~/Library/Application Support/TSP-Config``
        (default data_dir is ``~/Library/Application Support/TSP``)
      - Windows: ``%LOCALAPPDATA%\\TSP``
        (default install is ``D:\\TSP`` or ``%LOCALAPPDATA%\\Programs\\TSP``)
      - Linux: ``${XDG_CONFIG_HOME:-~/.config}/tick-stock-panel``
    """
    override = os.environ.get("TSP_STORAGE_CONFIG_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "TSP-Config"
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA", "").strip()
        if base:
            return Path(base) / "TSP"
        return Path.home() / "AppData" / "Local" / "TSP"
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base_dir = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base_dir / "tick-stock-panel"


def bootstrap_config_path() -> Path:
    return bootstrap_config_dir() / _CONFIG_FILENAME


def migration_log_path() -> Path:
    """Offline migration log lives outside both source and target data dirs."""
    return bootstrap_config_dir() / _MIGRATION_LOG_FILENAME


_state_lock = threading.RLock()
_local = threading.local()


@contextmanager
def storage_transaction():
    """Serialize binding, resume and cleanup across threads and app instances."""
    with _state_lock:
        if getattr(_local, "locked", False):
            yield
            return
        root = bootstrap_config_dir()
        root.mkdir(parents=True, exist_ok=True)
        path = root / ".storage.lock"
        if path.is_symlink():
            raise StorageBootstrapError("存储配置锁路径无效")
        with path.open("a+b") as stream:
            try:
                if os.name == "nt":
                    import msvcrt

                    if not path.stat().st_size:
                        stream.write(b"0")
                        stream.flush()
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise StorageBootstrapError("另一个进程正在切换或清理数据目录，请稍后重试") from exc
            _local.locked = True
            try:
                yield
            finally:
                _local.locked = False


def _serialized(fn):
    @wraps(fn)
    def guarded(*args, **kwargs):
        with storage_transaction():
            return fn(*args, **kwargs)
    return guarded


def write_storage_text(path: Path, text: str) -> None:
    """Atomic UTF-8 update. Never truncate a sibling .tmp file or follow its symlinks."""
    fd, name = tempfile.mkstemp(prefix=".mig-", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(text.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        replace_file_with_retry(temporary, path)
        if os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def directory_identity(root: Path) -> str:
    """Detect replacement between preflight and execution (even at the same path)."""
    info = root.stat()
    return f"{info.st_dev}:{info.st_ino}:{getattr(info, 'st_birthtime_ns', 0)}"


def directory_token(root: Path, *, create: bool = False, expected: str | None = None) -> str | None:
    """The private random marker survives a legitimate removable volume remount."""
    marker = root / DIRECTORY_ID
    if marker.is_symlink():
        raise StorageBootstrapError("数据目录身份文件不能是符号链接")
    if create and not marker.exists():
        token = expected if expected is not None else uuid.uuid4().hex
        if not isinstance(token, str) or len(token) != 32 or any(c not in "0123456789abcdef" for c in token):
            raise StorageBootstrapError("数据目录身份文件无效")
        with marker.open("x", encoding="ascii") as f:
            f.write(token)
            f.flush()
            os.fsync(f.fileno())
    if not marker.exists():
        return None
    if not marker.is_file() or marker.stat().st_size != 32:
        raise StorageBootstrapError("数据目录身份文件无效")
    token = marker.read_text(encoding="ascii")
    if len(token) != 32 or any(c not in "0123456789abcdef" for c in token):
        raise StorageBootstrapError("数据目录身份文件无效")
    if expected is not None and expected != token:
        raise StorageBootstrapError("目录身份发生变化，已停止切换")
    return token


def _binding_info(raw: dict) -> dict:
    token, receipt = raw.get("active_token"), raw.get("migration_receipt")
    if token is not None and (not isinstance(token, str) or not token):
        raise StorageBootstrapError("绑定目录身份记录无效")
    if receipt is not None:
        fields = ("id", "source", "target", "source_identity", "digest", "ticket", "source_snapshot")
        if (not isinstance(receipt, dict) or not token
                or not all(isinstance(receipt.get(k), str) and receipt[k] for k in fields)
                or not isinstance(receipt.get("started"), bool)
                or not isinstance(receipt.get("required_dirs"), list)
                or not all(isinstance(name, str) and Path(name).name == name and name != ".."
                           for name in receipt["required_dirs"])
                or raw.get("pinned") is not True or not isinstance(raw.get("previous_cleanup_pending"), bool)
                or receipt.get("target") != raw.get("active_data_dir")
                or receipt.get("source") != raw.get("previous_data_dir")):
            raise StorageBootstrapError("目录迁移校验记录无效，请检查存储配置")
    return {"active_token": token, "migration_receipt": receipt}


def _default_record() -> dict[str, Any]:
    return {
        "schema_version": STORAGE_SCHEMA_VERSION,
        "active_data_dir": None,
        "pinned": False,
        "previous_data_dir": None,
        "previous_cleanup_pending": False,
        "updated_at": None,
        "pending_migration": None,
        "active_token": None,
        "migration_receipt": None,
    }


def _normalize_optional_path(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise StorageBootstrapError("存储引导配置中的路径字段必须是字符串")
    text = value.strip()
    return text or None


def _normalize_pending(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise StorageBootstrapError("存储引导配置中的 pending_migration 格式无效")
    mig_id = value.get("id")
    mode = value.get("mode")
    source = value.get("source")
    target = value.get("target")
    state = value.get("state")
    if (
        not isinstance(mig_id, str)
        or not mig_id.strip()
        or mode not in _VALID_MODES
        or not isinstance(source, str)
        or not source.strip()
        or not isinstance(target, str)
        or not target.strip()
        or state not in _VALID_PENDING_STATES
    ):
        raise StorageBootstrapError("存储引导配置中的迁移任务记录不完整")
    return {
        "id": mig_id.strip(),
        "mode": mode,
        "source": source.strip(),
        "target": target.strip(),
        "created_at": str(value.get("created_at") or _now_iso()),
        "state": state,
        "source_identity": value.get("source_identity"),
        "target_parent": value.get("target_parent"),
        "target_parent_identity": value.get("target_parent_identity"),
    }


def load_storage_config(*, strict: bool = True) -> dict[str, Any]:
    """Load desktop storage bootstrap configuration.

    When ``strict=True`` (default), a corrupt existing file raises
    ``StorageBootstrapError`` rather than silently falling back to an empty
    default directory.
    """
    path = bootstrap_config_path()
    if path.is_symlink():
        if strict:
            raise StorageBootstrapError(f"存储引导配置文件不能是符号链接：{path}")
        return _default_record()
    if not path.exists():
        return _default_record()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        if strict:
            raise StorageBootstrapError(f"无法读取存储引导配置 {path}：{exc}") from exc
        logger.warning("desktop_storage.json unreadable (%s), ignoring during early import", exc)
        return _default_record()
    if not isinstance(raw, dict):
        if strict:
            raise StorageBootstrapError(f"存储引导配置格式无效：{path}")
        return _default_record()
    version = raw.get("schema_version", STORAGE_SCHEMA_VERSION)
    if version != STORAGE_SCHEMA_VERSION:
        if strict:
            raise StorageBootstrapError(f"存储引导配置版本 {version!r} 不受当前程序支持")
        return _default_record()
    try:
        record = _default_record()
        record["active_data_dir"] = _normalize_optional_path(raw.get("active_data_dir"))
        record["pinned"] = bool(raw.get("pinned", False)) and record["active_data_dir"] is not None
        record["previous_data_dir"] = _normalize_optional_path(raw.get("previous_data_dir"))
        record["previous_cleanup_pending"] = (
            bool(raw.get("previous_cleanup_pending", False))
            and record["previous_data_dir"] is not None
        )
        record.update(_binding_info(raw))
        record["updated_at"] = raw.get("updated_at") if isinstance(raw.get("updated_at"), str) else None
        record["pending_migration"] = _normalize_pending(raw.get("pending_migration"))
        return record
    except StorageBootstrapError:
        if strict:
            raise
        logger.warning("desktop_storage.json invalid schema, ignoring during early import")
        return _default_record()


@_serialized
def save_storage_config(record: dict[str, Any]) -> Path:
    """Persist desktop storage bootstrap config durably (atomic replace + fsync)."""
    path = bootstrap_config_path()
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with suppress(OSError):
            os.chmod(parent, 0o700)
    if path.is_symlink():
        raise StorageBootstrapError(f"存储引导配置文件不能是符号链接：{path}")

    normalized = _default_record()
    normalized["active_data_dir"] = _normalize_optional_path(record.get("active_data_dir"))
    normalized["pinned"] = bool(record.get("pinned", False)) and normalized["active_data_dir"] is not None
    normalized["previous_data_dir"] = _normalize_optional_path(record.get("previous_data_dir"))
    normalized["previous_cleanup_pending"] = (
        bool(record.get("previous_cleanup_pending", False))
        and normalized["previous_data_dir"] is not None
    )
    normalized.update(_binding_info(record))
    normalized["updated_at"] = _now_iso()
    normalized["pending_migration"] = _normalize_pending(record.get("pending_migration"))

    write_storage_text(path, json.dumps(normalized, ensure_ascii=False, indent=2) + "\n")
    return path


def configured_desktop_data_dir() -> Path | None:
    """Return the configured desktop data directory, or None if not pinned/set."""
    if not getattr(sys, "frozen", False) or os.environ.get("TSP_DOCKER") == "1":
        return None
    record = load_storage_config(strict=False)
    active = record.get("active_data_dir")
    if not active:
        return None
    return Path(active).expanduser()


def is_desktop_data_dir_pinned() -> bool:
    """Return True when desktop startup uses an explicitly pinned data directory."""
    if not getattr(sys, "frozen", False) or os.environ.get("TSP_DOCKER") == "1":
        return False
    if os.environ.get("DATA_DIR", "").strip():
        return False
    record = load_storage_config(strict=False)
    return bool(record.get("pinned") and record.get("active_data_dir"))


@_serialized
def set_pending_migration(
    *,
    migration_id: str,
    mode: str,
    source: Path,
    target: Path,
    state: str = "requested",
) -> dict[str, Any]:
    """Record a migration intent without altering active_data_dir yet."""
    record = load_storage_config(strict=True)
    source = source.expanduser().resolve(strict=True)
    target = target.expanduser().resolve()
    ancestor = next(parent for parent in (target, *target.parents) if parent.is_dir())
    if record["pinned"] and record["active_data_dir"] != str(source):
        raise StorageBootstrapError("当前目录已变化，请重新打开设置")
    record["pending_migration"] = {
        "source_identity": directory_identity(source),
        "target_parent": str(ancestor),
        "target_parent_identity": directory_identity(ancestor),
        "id": migration_id,
        "mode": mode,
        "source": str(Path(source).expanduser().resolve()),
        "target": str(Path(target).expanduser().resolve()),
        "created_at": _now_iso(),
        "state": state,
    }
    save_storage_config(record)
    return record


@_serialized
def update_pending_migration_state(migration_id: str, state: str) -> dict[str, Any]:
    record = load_storage_config(strict=True)
    pending = record.get("pending_migration")
    if not pending or pending.get("id") != migration_id:
        raise StorageBootstrapError("待执行迁移记录不存在或已被更新")
    pending["state"] = state
    save_storage_config(record)
    return record


@_serialized
def clear_pending_migration(migration_id: str | None = None) -> dict[str, Any]:
    record = load_storage_config(strict=True)
    pending = record.get("pending_migration")
    if migration_id and (not pending or pending["id"] != migration_id):
        raise StorageBootstrapError("该迁移计划已失效，请重新启动")
    if pending:
        source = Path(pending["source"])
        if (not source.is_absolute() or not source.is_dir() or source.resolve() != source
                or (pending["source_identity"] and directory_identity(source) != pending["source_identity"])):
            raise StorageBootstrapError("无法确认原目录身份，已保留迁移计划。请接回原磁盘后重试")
        if record["pinned"]:
            verify_bound_directory(record, source)
    record["pending_migration"] = None
    save_storage_config(record)
    return record


@_serialized
def commit_migration_target(
    *,
    target: Path,
    previous: Path | None,
    cleanup_pending: bool = True,
    receipt: dict | None = None,
    target_token: str | None = None,
) -> dict[str, Any]:
    """Atomically bind active_data_dir to target and clear pending_migration."""
    record = load_storage_config(strict=True)
    resolved_target = str(Path(target).expanduser().resolve())
    resolved_prev = str(Path(previous).expanduser().resolve()) if previous is not None else None
    if resolved_prev is not None and os.path.normcase(resolved_prev) == os.path.normcase(resolved_target):
        resolved_prev = None
        cleanup_pending = False
    if receipt:
        pending = record.get("pending_migration") or {}
        if (not all(pending.get(k) == receipt[k] for k in ("id", "source", "target", "source_identity"))
                or pending.get("mode") != "migrate" or pending.get("state") != "verifying"
                or directory_token(target) != target_token or not target_token):
            raise StorageBootstrapError("迁移计划或目录身份已变化，已停止切换")
    else:
        if (target / MIGRATION_MARKER).exists() or (target / MIGRATION_MARKER).is_symlink():
            raise StorageBootstrapError("不能绑定尚未完成迁移的目录")
        target_token = directory_token(target, create=True)
    record["migration_receipt"] = receipt
    record["active_token"] = target_token
    record["active_data_dir"] = resolved_target
    record["pinned"] = True
    record["previous_data_dir"] = resolved_prev
    record["previous_cleanup_pending"] = bool(cleanup_pending and receipt and resolved_prev is not None)
    record["pending_migration"] = None
    save_storage_config(record)
    return record


def set_direct_binding(target: Path, *, previous: Path | None = None) -> dict[str, Any]:
    """Bind active_data_dir directly to an existing directory without copying."""
    return commit_migration_target(target=target, previous=previous, cleanup_pending=False)


@_serialized
def reset_to_default_data_dir() -> dict[str, Any]:
    """Clear pinned custom directory and return to the platform default."""
    record = load_storage_config(strict=True)
    record["active_data_dir"] = None
    record["active_token"] = None
    record["migration_receipt"] = None
    record["previous_data_dir"] = None
    record["pinned"] = False
    record["pending_migration"] = None
    record["previous_cleanup_pending"] = False
    save_storage_config(record)
    return record


@_serialized
def mark_previous_cleanup_done() -> dict[str, Any]:
    record = load_storage_config(strict=True)
    record["previous_cleanup_pending"] = False
    save_storage_config(record)
    return record


def verify_bound_directory(record: dict, target: Path) -> None:
    if not target.is_dir() or target.is_symlink() or str(target.resolve()) != record["active_data_dir"]:
        raise StorageBootstrapError("目录缺失或路径已改变")
    token = record.get("active_token")
    if token and directory_token(target) != token:
        raise StorageBootstrapError("绑定目录身份不匹配，可能更换了磁盘或目录")
    marker = target / MIGRATION_MARKER
    receipt = record.get("migration_receipt")
    if marker.exists() or marker.is_symlink():
        # Crash after committing the pointer but before removing the migration marker.
        if marker.is_symlink() or not receipt:
            raise StorageBootstrapError("当前目录仍有未完成的迁移")
        data = json.loads(marker.read_text(encoding="utf-8"))
        if (not isinstance(data, dict) or data.get("id") != receipt["id"]
                or data.get("digest") != receipt["digest"] or data.get("token") != token):
            raise StorageBootstrapError("未完成的迁移与当前绑定不一致")
        marker.unlink()
    if receipt:
        if not any(p.name not in {DIRECTORY_ID, ".DS_Store", ".desktop.lock", ".mining_process.lock"}
                   and not p.name.startswith("._") for p in target.iterdir()):
            raise StorageBootstrapError("迁移后的目录缺少数据，已停止启动")
        if not receipt["started"]:
            for name in receipt["required_dirs"]:
                if not (target / name).is_dir() or (target / name).is_symlink():
                    raise StorageBootstrapError(f"首次启动前发现迁移目录缺失或已改变：{name}")


@_serialized
def confirm_desktop_start(target: Path) -> None:
    """Called only once the server has actually started on the selected root."""
    record = load_storage_config()
    receipt = record.get("migration_receipt")
    if receipt and record["previous_cleanup_pending"] and not receipt.get("started"):
        verify_bound_directory(record, target)
        receipt["started"] = True
        save_storage_config(record)


def check_pinned_data_dir_ready() -> tuple[bool, str | None, Path | None]:
    """Verify a pinned custom desktop data_dir is mounted and writable before boot.

    Never creates missing directories (fail-closed) so an unplugged external drive
    can never silently initialize an empty database.
    """
    if os.environ.get("DATA_DIR", "").strip() or os.environ.get("TSP_DOCKER") == "1":
        return True, None, None
    record = load_storage_config(strict=True)
    if not record.get("pinned") or not record.get("active_data_dir"):
        return True, None, None

    target = Path(record["active_data_dir"]).expanduser()
    if not target.is_absolute():
        return False, f"绑定的数据目录不是绝对路径：{target}", target
    if target.is_symlink():
        return False, f"绑定的数据目录不能是符号链接：{target}", target
    if not target.exists():
        return (
            False,
            f"绑定的数据目录不存在或所在磁盘未挂载：{target}\n"
            "请先连接外置硬盘（若 Windows 盘符变化，可点击「重新定位目录」重新指向该文件夹）。",
            target,
        )
    if not target.is_dir():
        return False, f"绑定的数据路径不是文件夹：{target}", target

    try:
        verify_bound_directory(record, target)
    except (OSError, ValueError, StorageBootstrapError) as exc:
        return False, f"绑定目录校验失败：{exc}", target
    probe = target / f".tsp_boot_probe_{uuid.uuid4().hex}"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
    except OSError as exc:
        perm_hint = (
            "请检查磁盘只读状态、或 macOS「系统设置 → 隐私与安全性 → 文件与文件夹」权限。"
            if sys.platform == "darwin"
            else "请检查磁盘只读状态、文件夹写入权限或安全软件拦截。"
        )
        return (
            False,
            f"绑定的数据目录不可写：{target}\n原因：{exc}\n{perm_hint}",
            target,
        )
    return True, None, target
