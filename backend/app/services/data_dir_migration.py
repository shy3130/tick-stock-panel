"""Data directory preflight validation, offline quiescent migration, and cleanup.

Design principles:
  1. Never copy a live, actively-written data directory. Offline migration acquires
     exclusive locks (desktop lock, mining process lock, engine owner lock, and
     SQLite IMMEDIATE/EXCLUSIVE locks) before reading a single byte.
  2. Never copy SQLite databases with raw file copy; always use ``sqlite3.backup()``
     and verify with ``PRAGMA quick_check``.
  3. Stream-hash every regular file with SHA-256 and write via same-dir temp +
     ``fsync`` + ``os.replace``. Already-verified target files are skipped on resume.
  4. Commit ``desktop_storage.json`` *only* after all files pass verification and
     post-copy source drift check succeeds. Never delete source during migration.
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import ExitStack, closing, nullcontext, suppress
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from typing import Any, Literal

from app.services.fs_utils import replace_file_with_retry
from app.services.mining_process_lock import MiningProcessLock, MiningProcessLockError
from app.services.storage_bootstrap import (
    DIRECTORY_ID,
    MIGRATION_MARKER,
    StorageBootstrapError,
    bootstrap_config_dir,
    commit_migration_target,
    directory_identity,
    directory_token,
    load_storage_config,
    mark_previous_cleanup_done,
    storage_transaction,
    update_pending_migration_state,
    verify_bound_directory,
    write_storage_text,
)

logger = logging.getLogger(__name__)

DEFAULT_SUBDIR_NAME = "TSP-Data"
WINDOWS_MAX_ROOT_LEN = 90
CROSS_DISK_HEADROOM_RATIO = 1.15
CROSS_DISK_HEADROOM_BYTES = 512 * 1024 * 1024
_FAT32_MAX_FILE_BYTES = (1 << 32) - 1  # 4 GiB - 1 byte
_WINDOWS_INVALID_CHARS = frozenset('<>:"|?*')
_WINDOWS_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})

_SQLITE_HEADER = b"SQLite format 3\x00"
_COPY_CHUNK_BYTES = 1024 * 1024  # 1 MiB
_CANCEL_CHECK_INTERVAL_BYTES = 16 * 1024 * 1024

_TSP_SIGNATURE_ENTRIES = frozenset({
    "user_data",
    "kline_daily",
    "kline_daily_enriched",
    "strategies",
    "tivelo-desktop",
    "instruments",
    "ext_data",
    "financials",
    "research",
})

_CLOUD_SYNC_HINTS = (
    "mobile documents",
    "icloud",
    "onedrive",
    "dropbox",
    "google drive",
    "googledrive",
    "nutstore",
    "坚果云",
    "baidusyncdisk",
    "百度网盘",
    "synologydrive",
)

_EXCLUDED_EXACT = frozenset({
    ".desktop.lock",
    ".mining_process.lock",
    ".mining_process_lock",
    ".backtest_matrix_cache",
    "research/engine/owner/.mining_process.lock",
    "research/engine/data/reader-locks",
    "tivelo-desktop/.version-cache.sqlite3",
    "tivelo-desktop/.version-cache.sqlite3-wal",
    "tivelo-desktop/.version-cache.sqlite3-shm",
    "tivelo-desktop/.version-cache.sqlite3-journal",
    "tivelo-desktop/workspace-staging",
    "tivelo-desktop/versions",
    "webview/SingletonLock",
    "webview/SingletonSocket",
    "webview/SingletonCookie",
    MIGRATION_MARKER,
    DIRECTORY_ID,
})

_WEBVIEW_CACHE_NAMES = frozenset({
    "Cache",
    "Code Cache",
    "GPUCache",
    "DawnCache",
    "DawnWebGPUCache",
    "DawnGraphiteCache",
    "GrShaderCache",
    "ShaderCache",
    "Service Worker",
    "Crashpad",
})

_IGNORED_BASENAMES = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})

_HARDLINK_UNSUPPORTED_ERRNOS = frozenset(
    code
    for code in (
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
        getattr(errno, "EPERM", None),
        getattr(errno, "EACCES", None),
        getattr(errno, "EXDEV", None),
    )
    if code is not None
)


class DataDirMigrationError(RuntimeError):
    """Raised when preflight, migration, or cleanup cannot proceed safely."""


class DataDirMigrationCancelledError(DataDirMigrationError):
    """Raised when the user cancels an in-progress offline migration."""


@dataclass(slots=True)
class MigrationProgress:
    stage: str
    copied_files: int
    total_files: int
    copied_bytes: int
    total_bytes: int
    reused_files: int
    databases_done: int
    total_databases: int
    current_file: str
    elapsed_s: float
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        pct = 100.0 if self.total_bytes <= 0 else min(100.0, round(self.copied_bytes * 100.0 / self.total_bytes, 1))
        return {**asdict(self), "percent": pct}


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _sync_dir(path: Path) -> None:
    if os.name != "nt":
        try:
            fd = os.open(path, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)


def _is_excluded_relative(relative: str) -> bool:
    # Managed desktop slots have their own locks and caches.
    match = re.fullmatch(r"tivelo-desktop/workspaces/[0-9a-f]{64}/data/(.+)", relative)
    if match:
        relative = match[1]
    if relative in _EXCLUDED_EXACT:
        return True
    parts = relative.split("/")
    name = parts[-1]
    if (
        name in _IGNORED_BASENAMES
        or name.startswith("._")
        or name.endswith(".tmp")
        or name == ".write_probe"
        or name.startswith(".tsp_boot_probe_")
        or name.startswith(".tsp_preflight_probe_")
        or name.startswith(".mig-")
    ):
        return True
    if relative.startswith("research/engine/jobs/") and name == ".mining_process.lock":
        return True
    return parts[0] == "webview" and any(part in _WEBVIEW_CACHE_NAMES for part in parts[1:])


def _canonical_path(raw: str) -> tuple[Path, Path]:
    """Return (expanded_raw, resolved_canonical) without touching disk."""
    cleaned = raw.strip().strip('"').strip("'")
    expanded = Path(cleaned).expanduser()
    resolved = expanded.resolve(strict=False)
    return expanded, resolved


def _same_path(a: Path | str, b: Path | str) -> bool:
    """Case- and separator-normalized path equality (handles Windows drive/case differences)."""
    try:
        pa = os.path.normcase(str(Path(a).expanduser().resolve(strict=False)))
        pb = os.path.normcase(str(Path(b).expanduser().resolve(strict=False)))
        return pa == pb
    except OSError:
        return os.path.normcase(os.path.normpath(str(a))) == os.path.normcase(os.path.normpath(str(b)))


def _is_symlink_or_reparse(path: Path) -> bool:
    """Detect POSIX symlinks as well as Windows directory junctions / reparse points."""
    if path.is_symlink():
        return True
    if os.name == "nt":
        try:
            info = path.lstat()
        except OSError:
            return False
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        return bool(reparse_flag and (getattr(info, "st_file_attributes", 0) & reparse_flag))
    return False


def _validate_windows_path(raw: str) -> tuple[str, str] | None:
    """Validate Windows-specific path rules (drive-relative, illegal chars, reserved names).

    Uses ``PureWindowsPath`` so validation logic is deterministic and unit-testable
    on every platform while invoked at runtime on ``sys.platform == 'win32'``.
    """
    cleaned = raw.strip().strip('"').strip("'")
    if not cleaned:
        return None
    if re.match(r"^[A-Za-z]:(?![\\/])", cleaned):
        drive = cleaned[:2]
        return (
            "NOT_ABSOLUTE",
            f"Windows 路径缺少盘符后的反斜杠（{cleaned}），请输入完整绝对路径，例如 {drive}\\TSP-Data",
        )
    win_path = PureWindowsPath(cleaned)
    if not win_path.is_absolute():
        return ("NOT_ABSOLUTE", "Windows 数据目录必须是完整绝对路径（例如 D:\\TSP-Data）")
    # Skip anchor/drive (parts[0], e.g. 'D:\\' or '\\\\server\\share\\') and inspect segments.
    for seg in win_path.parts[1:]:
        if any(ch in _WINDOWS_INVALID_CHARS or ord(ch) < 32 for ch in seg):
            return (
                "INVALID_WIN_CHARS",
                f"路径片段「{seg}」包含 Windows 不允许的字符（< > : \" | ? * 或控制字符）",
            )
        if seg.endswith((" ", ".")):
            return (
                "INVALID_WIN_SEGMENT",
                f"Windows 文件夹名不能以空格或句点结尾：「{seg}」",
            )
        stem = seg.split(".", 1)[0].upper()
        if stem in _WINDOWS_RESERVED_NAMES:
            return (
                "INVALID_WIN_RESERVED",
                f"路径片段「{seg}」使用了 Windows 系统保留名称，请改用其他目录名",
            )
    return None


def _is_volume_or_drive_root(path: Path) -> bool:
    if path == path.parent:
        return True
    if sys.platform == "darwin" and path.parent == Path("/Volumes"):
        return True
    if sys.platform.startswith("linux") and path.parent in {Path("/mnt"), Path("/media")}:
        return True
    return False


def _has_visible_entries(directory: Path) -> bool:
    try:
        for entry in os.scandir(directory):
            if entry.name in _IGNORED_BASENAMES or entry.name.startswith("._"):
                continue
            return True
    except OSError:
        return False
    return False


def _read_migration_marker(directory: Path) -> dict[str, Any] | None:
    marker = directory / MIGRATION_MARKER
    if not marker.is_file() or marker.is_symlink():
        return None
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, UnicodeError):
        return None


def _is_forbidden_target(target: Path, *, default_data_dir: Path | None = None) -> str | None:
    resolved = target.resolve(strict=False)
    if resolved == resolved.parent:
        return "不能直接将磁盘根目录设为数据目录，请选择或新建子目录"

    if sys.platform == "win32":
        norm = os.path.normcase(str(resolved))
        win_roots = [
            os.environ.get("WINDIR", r"C:\Windows"),
            os.environ.get("PROGRAMFILES", r"C:\Program Files"),
            os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
            os.environ.get("PROGRAMDATA", r"C:\ProgramData"),
        ]
        for forbidden in win_roots:
            if not forbidden:
                continue
            f_norm = os.path.normcase(str(Path(forbidden).resolve(strict=False)))
            if norm == f_norm or norm.startswith(f_norm + os.sep):
                return f"不能将数据目录放在系统受保护目录内：{forbidden}"
    else:
        posix_forbidden = (
            Path("/System"),
            Path("/Library"),
            Path("/Applications"),
            Path("/usr"),
            Path("/bin"),
            Path("/sbin"),
            Path("/etc"),
            Path("/dev"),
            Path("/proc"),
            Path("/sys"),
        )
        for forbidden in posix_forbidden:
            if resolved == forbidden or resolved.is_relative_to(forbidden):
                return f"不能将数据目录放在系统目录内：{forbidden}"

    # Never overlap with the bootstrap config directory itself.
    boot_dir = bootstrap_config_dir().resolve(strict=False)
    if resolved == boot_dir or resolved.is_relative_to(boot_dir) or boot_dir.is_relative_to(resolved):
        return f"数据目录不能与系统引导配置目录重叠：{boot_dir}"

    # Frozen desktop checks: never place inside .app bundle, _MEIPASS, or executable folder.
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            mp = Path(meipass).resolve(strict=False)
            if resolved == mp or resolved.is_relative_to(mp):
                return "不能将数据目录放在程序临时运行目录内"
        exe_dir = Path(sys.executable).resolve(strict=False).parent
        if sys.platform == "darwin":
            for ancestor in (exe_dir, *exe_dir.parents):
                if ancestor.suffix == ".app":
                    if resolved == ancestor or resolved.is_relative_to(ancestor):
                        return "macOS 下不能将数据目录放在 .app 应用包内部，否则覆盖升级会丢失数据"
                    break
        else:
            allowed_default = (default_data_dir or (exe_dir / "data")).resolve(strict=False)
            if (resolved == exe_dir or resolved.is_relative_to(exe_dir)) and resolved != allowed_default:
                return "不能将数据目录放在程序安装目录内部的其他位置，请在安装目录外新建目录"
    return None


def _deepest_existing_ancestor(path: Path) -> Path | None:
    current = path
    while True:
        if current.exists():
            return current
        parent = current.parent
        if parent == current:
            return None
        current = parent


def _check_volume_mounted(target: Path) -> str | None:
    if sys.platform == "darwin" and len(target.parts) >= 3 and target.parts[0] == "/" and target.parts[1] == "Volumes":
        volume_root = Path("/Volumes") / target.parts[2]
        if not volume_root.exists() or not volume_root.is_dir():
            return f"外置磁盘未挂载：{volume_root}"
        if not os.path.ismount(volume_root):
            return f"目标路径所在的挂载点未处于有效挂载状态：{volume_root}"
    if sys.platform == "win32" and target.drive:
        drive_root = Path(target.drive + "\\")
        if not drive_root.exists():
            return f"目标盘符不可访问：{target.drive}"
    return None


def _detect_macos_fs_type(path: Path) -> str | None:
    if sys.platform != "darwin":
        return None
    mount = path.resolve(strict=False)
    while mount != mount.parent and not os.path.ismount(mount):
        mount = mount.parent
    try:
        proc = subprocess.run(
            ["diskutil", "info", str(mount)],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                if "File System Personality:" in line or "Type (Bundle):" in line:
                    return line.split(":", 1)[1].strip().lower()
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def _detect_windows_fs_type(path: Path) -> str | None:
    if sys.platform != "win32":
        return None
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        target = str(path.resolve(strict=False))
        vol_buf = ctypes.create_unicode_buffer(261)
        if not kernel32.GetVolumePathNameW(target, vol_buf, len(vol_buf)):
            anchor = Path(target).anchor
            vol_root = anchor if anchor else target
        else:
            vol_root = vol_buf.value
        fs_buf = ctypes.create_unicode_buffer(261)
        serial = ctypes.c_ulong()
        max_comp = ctypes.c_ulong()
        flags = ctypes.c_ulong()
        ok = kernel32.GetVolumeInformationW(
            vol_root,
            None,
            0,
            ctypes.byref(serial),
            ctypes.byref(max_comp),
            ctypes.byref(flags),
            fs_buf,
            len(fs_buf),
        )
        if ok and fs_buf.value:
            return fs_buf.value.strip().lower()
    except Exception:  # noqa: BLE001
        return None
    return None


def _detect_fs_type(path: Path) -> str | None:
    if sys.platform == "darwin":
        return _detect_macos_fs_type(path)
    if sys.platform == "win32":
        return _detect_windows_fs_type(path)
    return None


def _try_os_lock_file(stream) -> None:
    if os.name == "nt":
        import msvcrt

        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _probe_target_filesystem(probe_parent: Path) -> dict[str, Any]:
    """Run real write, atomic replace, SQLite WAL, OS lock, and hardlink probes."""
    result: dict[str, Any] = {
        "writable": False,
        "sqlite_wal_ok": False,
        "file_lock_ok": False,
        "supports_hardlink": True,
        "fs_type": _detect_fs_type(probe_parent),
        "error": None,
    }
    probe_dir = None
    try:
        probe_dir = Path(tempfile.mkdtemp(prefix=".tsp_preflight_probe_", dir=probe_parent))
        # 1. Write + atomic replace probe
        tmp = probe_dir / "probe.tmp"
        dst = probe_dir / "probe.txt"
        tmp.write_text("ok", encoding="utf-8")
        os.replace(tmp, dst)
        if dst.read_text(encoding="utf-8") != "ok":
            raise OSError("probe content mismatch")
        result["writable"] = True

        # 2. OS file lock probe
        lock_file = probe_dir / "probe.lock"
        with lock_file.open("a+b") as stream:
            stream.write(b"0")
            stream.flush()
            _try_os_lock_file(stream)
        result["file_lock_ok"] = True

        # 3. SQLite WAL + transaction probe
        db_path = probe_dir / "probe.sqlite3"
        with closing(sqlite3.connect(db_path, timeout=3, isolation_level=None)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("CREATE TABLE probe (id INTEGER PRIMARY KEY)")
            conn.execute("INSERT INTO probe VALUES (1)")
            conn.commit()
            if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise sqlite3.DatabaseError("quick_check failed")
        result["sqlite_wal_ok"] = True

        # 4. Hardlink probe (POSIX; on Windows NTFS supports hardlinks too)
        src_link = probe_dir / "hl_src"
        dst_link = probe_dir / "hl_dst"
        src_link.write_bytes(b"1")
        try:
            os.link(src_link, dst_link)
            result["supports_hardlink"] = True
        except OSError as exc:
            if exc.errno in _HARDLINK_UNSUPPORTED_ERRNOS or os.name == "nt":
                result["supports_hardlink"] = False
            else:
                result["supports_hardlink"] = False
    except sqlite3.Error as exc:
        result["error"] = f"SQLite 校验失败：{exc}"
    except PermissionError as exc:
        hint = (
            "（macOS 请检查「系统设置 → 隐私与安全性 → 文件与文件夹」是否允许访问该磁盘）"
            if sys.platform == "darwin"
            else ""
        )
        result["error"] = f"目标目录无写入权限：{exc}{hint}"
    except OSError as exc:
        result["error"] = f"目标目录文件系统探测失败：{exc}"
    finally:
        if probe_dir is not None:
            shutil.rmtree(probe_dir, ignore_errors=True)
    return result


def scan_data_dir_size(source: Path) -> dict[str, int]:
    """Fast scandir sizing of files that participate in migration."""
    total_bytes = 0
    total_files = 0
    max_file_bytes = 0
    root = source.resolve(strict=False)
    if not root.is_dir():
        return {"bytes": 0, "files": 0, "max_file_bytes": 0}

    def _walk(directory: Path, rel_prefix: str) -> None:
        nonlocal total_bytes, total_files, max_file_bytes
        try:
            with os.scandir(directory) as it:
                for entry in it:
                    rel = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
                    if _is_excluded_relative(rel):
                        continue
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            _walk(Path(entry.path), rel)
                        elif entry.is_file(follow_symlinks=False):
                            sz = entry.stat(follow_symlinks=False).st_size
                            total_files += 1
                            total_bytes += sz
                            if sz > max_file_bytes:
                                max_file_bytes = sz
                    except OSError:
                        continue
        except OSError:
            return

    _walk(root, "")
    return {"bytes": total_bytes, "files": total_files, "max_file_bytes": max_file_bytes}


def inspect_target_contents(target: Path) -> dict[str, Any]:
    """Inspect whether target is empty or already looks like a TSP data directory."""
    if not target.exists():
        return {
            "exists": False,
            "is_empty": True,
            "has_tsp_signature": False,
            "matched_entries": [],
            "entry_count": 0,
            "resumable_marker": None,
        }
    if not target.is_dir():
        return {
            "exists": True,
            "is_empty": False,
            "has_tsp_signature": False,
            "matched_entries": [],
            "entry_count": 0,
            "resumable_marker": None,
        }
    names: list[str] = []
    try:
        for entry in os.scandir(target):
            if entry.name in _IGNORED_BASENAMES or entry.name.startswith("._"):
                continue
            names.append(entry.name)
    except OSError:
        pass
    matched = sorted(n for n in names if n in _TSP_SIGNATURE_ENTRIES)
    marker = _read_migration_marker(target)
    return {
        "exists": True,
        "is_empty": len(names) == 0,
        "has_tsp_signature": len(matched) > 0,
        "matched_entries": matched,
        "entry_count": len(names),
        "resumable_marker": marker,
    }


def collect_active_tasks(app_state: Any = None) -> list[dict[str, str]]:
    """Collect currently active background tasks that write to data_dir."""
    tasks: list[dict[str, str]] = []

    # 1. Pipeline sync jobs
    try:
        from app.services.pipeline_jobs import job_store

        active = job_store.active_status()
        if active is not None:
            tasks.append({
                "kind": "pipeline",
                "label": "数据同步任务",
                "detail": str(active.get("job_id") or active.get("stage") or "运行中"),
            })
    except Exception:  # noqa: BLE001
        pass

    # 2. Backtest / optimize / walkforward jobs
    try:
        from app.api import backtest as backtest_api

        with backtest_api._jobs_lock:
            running_bt = [k for k, j in backtest_api._running_jobs.items() if not j.done]
        if running_bt:
            tasks.append({
                "kind": "backtest",
                "label": "回测 / 优化任务",
                "detail": f"{len(running_bt)} 个任务运行中",
            })
    except Exception:  # noqa: BLE001
        pass

    if app_state is None:
        return tasks

    # 3. Mining manager
    mmanager = getattr(app_state, "mining_manager", None)
    if mmanager is not None:
        try:
            from app.services.mining_jobs import ACTIVE_RUN_STATUSES

            active_runs = [
                r for r in mmanager.store.list_runs(limit=20)
                if r.get("status") in ACTIVE_RUN_STATUSES
            ]
            if active_runs:
                tasks.append({
                    "kind": "mining",
                    "label": "策略挖掘任务",
                    "detail": f"{len(active_runs)} 个运行中",
                })
        except Exception:  # noqa: BLE001
            pass

    # 4. Guardian manager
    gmanager = getattr(app_state, "guardian_manager", None)
    if gmanager is not None:
        try:
            from app.services.mining_jobs import ACTIVE_RUN_STATUSES

            active_runs = [
                r for r in gmanager.store.list_runs(limit=20)
                if r.get("status") in ACTIVE_RUN_STATUSES
            ]
            if active_runs:
                tasks.append({
                    "kind": "guardian",
                    "label": "策略守护任务",
                    "detail": f"{len(active_runs)} 个运行中",
                })
        except Exception:  # noqa: BLE001
            pass

    # 5. Independent engine jobs
    engine_mgr = getattr(app_state, "engine_job_manager", None)
    if engine_mgr is not None:
        try:
            active_ids = engine_mgr.store.active_ids()
            if active_ids:
                tasks.append({
                    "kind": "engine_jobs",
                    "label": "研究引擎任务",
                    "detail": f"{len(active_ids)} 个排队或运行中",
                })
        except Exception:  # noqa: BLE001
            pass

    # 6. External data pull scheduler
    pull_sched = getattr(app_state, "pull_scheduler", None)
    if pull_sched is not None:
        try:
            running_pulls = list(getattr(pull_sched, "_running", set()))
            if running_pulls:
                tasks.append({
                    "kind": "ext_pull",
                    "label": "扩展数据拉取任务",
                    "detail": f"{len(running_pulls)} 个拉取中",
                })
        except Exception:  # noqa: BLE001
            pass

    return tasks


def _format_gb(num_bytes: int) -> str:
    return f"{num_bytes / (1024**3):.2f} GB"


def preflight_data_dir_change(
    source_dir: Path,
    target_raw: str,
    *,
    mode: Literal["migrate", "rebind"] = "migrate",
    active_tasks: list[dict[str, str]] | None = None,
    auto_append_subdir: bool = True,
    default_data_dir: Path | None = None,
) -> dict[str, Any]:
    """Validate a proposed data directory migration or rebinding without modifying data."""
    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    tasks = list(active_tasks or [])

    if mode not in ("migrate", "rebind"):
        errors.append({"code": "INVALID_MODE", "message": f"不支持的操作模式：{mode}"})
        return {"ok": False, "errors": errors, "warnings": warnings, "active_tasks": tasks}

    if not isinstance(target_raw, str) or not target_raw.strip():
        errors.append({"code": "EMPTY_PATH", "message": "请输入或选择目标数据目录路径"})
        return {"ok": False, "errors": errors, "warnings": warnings, "active_tasks": tasks}

    if sys.platform == "win32":
        win_err = _validate_windows_path(target_raw)
        if win_err is not None:
            code, msg = win_err
            errors.append({"code": code, "message": msg})
            return {
                "ok": False,
                "mode": mode,
                "requested_target": target_raw,
                "resolved_target": target_raw.strip(),
                "auto_appended_subdir": False,
                "errors": errors,
                "warnings": warnings,
                "active_tasks": tasks,
            }

    expanded, resolved = _canonical_path(target_raw)
    source_resolved = Path(source_dir).expanduser().resolve()
    if (source_resolved / MIGRATION_MARKER).exists() or (source_resolved / MIGRATION_MARKER).is_symlink():
        errors.append({"code": "INCOMPLETE_SOURCE", "message": "源目录含有未完成的迁移，不能用作完整数据源"})

    if not expanded.is_absolute():
        errors.append({"code": "NOT_ABSOLUTE", "message": "数据目录必须是绝对路径"})
        return {
            "ok": False,
            "mode": mode,
            "requested_target": target_raw,
            "resolved_target": str(expanded),
            "auto_appended_subdir": False,
            "errors": errors,
            "warnings": warnings,
            "active_tasks": tasks,
        }

    if _is_symlink_or_reparse(expanded):
        errors.append({
            "code": "TARGET_SYMLINK",
            "message": "目标目录不能是符号链接或目录联接，请直接选择真实磁盘目录",
        })

    # Auto-append TSP-Data when user selects a volume root or a non-empty non-resumable folder in migrate mode.
    auto_appended = False
    if mode == "migrate" and auto_append_subdir and not errors:
        marker = _read_migration_marker(resolved)
        is_matching_resume = bool(
            marker and marker.get("source") and _same_path(str(marker["source"]), source_resolved)
        )
        if (
            not is_matching_resume
            and resolved.name.lower() != DEFAULT_SUBDIR_NAME.lower()
            and (_is_volume_or_drive_root(resolved) or (resolved.is_dir() and _has_visible_entries(resolved)))
        ):
            child = resolved / DEFAULT_SUBDIR_NAME
            if _is_symlink_or_reparse(child):
                errors.append({"code": "TARGET_SYMLINK", "message": "自动创建的子目录不能是链接"})
            resolved = child.resolve(strict=False)
            auto_appended = True

    if resolved.exists() and _is_symlink_or_reparse(resolved):
        errors.append({
            "code": "TARGET_SYMLINK",
            "message": f"目标路径是符号链接或目录联接：{resolved}",
        })
    elif resolved.exists() and not resolved.is_dir():
        errors.append({
            "code": "TARGET_NOT_DIR",
            "message": f"目标路径已存在且不是文件夹：{resolved}",
        })

    # Same / nested checks
    same_dir = resolved == source_resolved
    if not same_dir and resolved.exists() and source_resolved.exists():
        with suppress(OSError):
            same_dir = os.path.samefile(resolved, source_resolved)
    if same_dir:
        errors.append({"code": "SAME_DIRECTORY", "message": "目标目录与当前数据目录相同，无需切换"})
    elif resolved.is_relative_to(source_resolved):
        errors.append({"code": "NESTED_IN_SOURCE", "message": "目标目录不能位于当前数据目录内部"})
    elif source_resolved.is_relative_to(resolved):
        errors.append({"code": "CONTAINS_SOURCE", "message": "目标目录不能包含当前数据目录"})

    forbidden_msg = _is_forbidden_target(resolved, default_data_dir=default_data_dir)
    if forbidden_msg:
        errors.append({"code": "FORBIDDEN_TARGET", "message": forbidden_msg})

    if sys.platform == "win32" and len(str(resolved)) > WINDOWS_MAX_ROOT_LEN:
        errors.append({
            "code": "PATH_TOO_LONG",
            "message": (
                f"Windows 目标路径长度 {len(str(resolved))} 超过建议上限 {WINDOWS_MAX_ROOT_LEN} 字符，"
                "深层研究工作区文件可能触及 260 字符限制，请改选更浅目录（例如 D:\\TSP-Data）。"
            ),
        })

    vol_err = _check_volume_mounted(resolved)
    if vol_err:
        errors.append({"code": "VOLUME_UNMOUNTED", "message": vol_err})

    target_info = inspect_target_contents(resolved)
    if mode == "rebind":
        if (resolved / MIGRATION_MARKER).exists() or (resolved / MIGRATION_MARKER).is_symlink():
            errors.append({"code": "INCOMPLETE_MIGRATION", "message": "目标含未完成的迁移，请先续传，不能直接绑定"})
        if not target_info["exists"]:
            errors.append({"code": "REBIND_MISSING", "message": f"要绑定的目录不存在：{resolved}"})
        elif target_info["is_empty"]:
            warnings.append({
                "code": "REBIND_EMPTY_DIR",
                "message": "该目录目前为空：直接绑定并重启后将以全新空库启动，不会搬移当前数据。",
            })
        elif not target_info["has_tsp_signature"]:
            warnings.append({
                "code": "REBIND_UNRECOGNIZED",
                "message": "该目录中未发现典型 TSP 数据结构（如 user_data / kline_daily），请确认没有少选一层 data 目录。",
            })
    else:
        marker = target_info.get("resumable_marker")
        is_matching_resume = bool(
            marker and marker.get("source") and _same_path(str(marker["source"]), source_resolved)
        )
        if target_info["exists"] and not target_info["is_empty"] and not is_matching_resume:
            errors.append({
                "code": "TARGET_NOT_EMPTY",
                "message": f"迁移目标目录非空：{resolved}。请选择空目录或新建子目录，避免覆盖已有文件。",
            })
        elif is_matching_resume:
            warnings.append({
                "code": "RESUME_MIGRATION",
                "message": "检测到该目录存在上次未完成的迁移记录，继续执行将自动断点续传并校验已拷贝文件。",
            })

    # Cloud sync hint
    lowered_target = str(resolved).lower()
    if any(hint in lowered_target for hint in _CLOUD_SYNC_HINTS):
        warnings.append({
            "code": "CLOUD_SYNC_DIR",
            "message": "目标目录似乎位于云盘同步文件夹内（iCloud/OneDrive/Dropbox 等），持续同步极易导致 SQLite 与 Parquet 损坏，强烈建议改选本地磁盘或直连外置硬盘。",
        })

    # Active tasks block both migrate and rebind to prevent torn writes during shutdown.
    if tasks:
        names = "、".join(t["label"] for t in tasks)
        errors.append({
            "code": "ACTIVE_TASKS",
            "message": f"当前存在运行中的后台任务（{names}），请等待完成或取消后再迁移/切换目录。",
        })

    # Source stats & filesystem probe
    source_stats = scan_data_dir_size(source_resolved)
    probe: dict[str, Any] | None = None
    disk_stats: dict[str, Any] = {
        "target_free_bytes": None,
        "target_total_bytes": None,
        "required_bytes": None,
        "same_device": None,
    }

    probe_parent = resolved if resolved.is_dir() else _deepest_existing_ancestor(resolved)
    if probe_parent is not None and probe_parent.is_dir() and not vol_err:
        if not any(e["code"] in {"FORBIDDEN_TARGET", "TARGET_NOT_DIR", "TARGET_SYMLINK"} for e in errors):
            probe = _probe_target_filesystem(probe_parent)
            if probe.get("error"):
                errors.append({"code": "FS_PROBE_FAILED", "message": str(probe["error"])})
            elif not probe.get("file_lock_ok") or not probe.get("sqlite_wal_ok"):
                errors.append({
                    "code": "FS_LOCK_UNSUPPORTED",
                    "message": "目标文件系统不支持 SQLite WAL 或文件锁（常见于部分网络盘 SMB/NFS），不能作为数据目录。",
                })
            else:
                fs_type = str(probe.get("fs_type") or "").lower()
                is_fat32 = "fat32" in fs_type or fs_type in ("fat", "msdos")
                if is_fat32 and mode == "migrate" and source_stats.get("max_file_bytes", 0) >= _FAT32_MAX_FILE_BYTES:
                    errors.append({
                        "code": "FAT32_FILE_TOO_LARGE",
                        "message": "目标磁盘为 FAT32 格式（单文件上限 4GB），而源数据包含超过 4GB 的文件，无法迁移；请改用 NTFS / APFS / exFAT 磁盘。",
                    })
                is_exfat_like = (not probe.get("supports_hardlink", True)) or ("exfat" in fs_type) or is_fat32
                if is_exfat_like:
                    fat_note = " FAT32 单文件上限为 4GB，大库建议改用 NTFS 或 APFS。" if is_fat32 else ""
                    extra = (
                        " macOS 在 exFAT 盘上会生成 ._ 隐藏文件且断电更易丢数据，强烈建议改用 APFS 格式。"
                        if sys.platform == "darwin"
                        else " 建议优先使用 NTFS / APFS / ext4 本地文件系统以获得更佳性能与可靠性。"
                    )
                    warnings.append({
                        "code": "EXFAT_OR_NO_HARDLINK",
                        "message": f"目标磁盘不支持硬链接（可能为 exFAT/FAT32，检测类型：{fs_type or '未知'}）。程序已做兼容兜底，但拔盘前务必安全弹出。{fat_note}{extra}",
                    })

        with suppress(OSError):
            usage = shutil.disk_usage(probe_parent)
            src_dev = source_resolved.stat().st_dev if source_resolved.exists() else 0
            dst_dev = probe_parent.stat().st_dev
            if src_dev and dst_dev:
                same_device = src_dev == dst_dev
            elif sys.platform == "win32" and source_resolved.drive and probe_parent.drive:
                same_device = source_resolved.drive.lower() == probe_parent.drive.lower()
            else:
                same_device = False
            required_bytes = (
                int(source_stats["bytes"] * CROSS_DISK_HEADROOM_RATIO) + CROSS_DISK_HEADROOM_BYTES
                if mode == "migrate"
                else 0
            )
            disk_stats = {
                "target_free_bytes": usage.free,
                "target_total_bytes": usage.total,
                "required_bytes": required_bytes,
                "same_device": same_device,
            }
            if mode == "migrate" and usage.free < required_bytes:
                errors.append({
                    "code": "INSUFFICIENT_SPACE",
                    "message": (
                        f"目标磁盘剩余空间不足：当前数据约 {_format_gb(source_stats['bytes'])}，"
                        f"含安全冗余需至少 {_format_gb(required_bytes)}，"
                        f"目标磁盘仅剩 {_format_gb(usage.free)}。"
                    ),
                })

    return {
        "ok": len(errors) == 0,
        "mode": mode,
        "source_dir": str(source_resolved),
        "requested_target": target_raw,
        "resolved_target": str(resolved),
        "auto_appended_subdir": auto_appended,
        "errors": errors,
        "warnings": warnings,
        "source_stats": source_stats,
        "target_info": target_info,
        "disk_stats": disk_stats,
        "fs_probe": probe,
        "active_tasks": tasks,
    }


def _inventory(root: Path, *, source: bool) -> dict[str, tuple[Any, ...]]:
    """Build deterministic inventory of directories, regular files, and safe internal symlinks."""
    entries: dict[str, tuple[Any, ...]] = {}

    def _raise(err: OSError) -> None:
        raise err

    for folder, dirs, files in os.walk(root, followlinks=False, onerror=_raise):
        kept_dirs: list[str] = []
        for name in sorted(dirs):
            path = Path(folder) / name
            rel = path.relative_to(root).as_posix()
            if _is_excluded_relative(rel):
                continue
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                link = os.readlink(path)
                resolved = path.resolve(strict=False)
                if source and (os.path.isabs(link) or not resolved.is_relative_to(root)):
                    raise DataDirMigrationError(f"源目录包含指向外部的符号链接，拒绝迁移：{rel}")
                entries[rel] = ("link", link, True)
                continue
            if getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
                raise DataDirMigrationError(f"源目录包含不支持的重解析路径：{rel}")
            entries[rel] = ("dir",)
            kept_dirs.append(name)
        dirs[:] = kept_dirs

        for name in sorted(files):
            path = Path(folder) / name
            rel = path.relative_to(root).as_posix()
            if _is_excluded_relative(rel):
                continue
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                link = os.readlink(path)
                resolved = path.resolve(strict=False)
                if source and (os.path.isabs(link) or not resolved.is_relative_to(root)):
                    raise DataDirMigrationError(f"源目录包含指向外部的符号链接，拒绝迁移：{rel}")
                entries[rel] = ("link", link, False)
            elif _is_symlink_or_reparse(path):
                raise DataDirMigrationError(f"目录包含不支持的重解析文件：{rel}")
            elif stat.S_ISREG(info.st_mode):
                entries[rel] = (
                    "file",
                    info.st_dev,
                    info.st_ino,
                    info.st_size,
                    info.st_mtime_ns,
                    info.st_mode,
                    info.st_ctime_ns,
                )
            else:
                raise DataDirMigrationError(f"源目录包含非普通文件：{rel}")
    return entries


def _detect_sqlite_files(root: Path, entries: dict[str, tuple[Any, ...]]) -> set[str]:
    dbs: set[str] = set()
    for rel, info in entries.items():
        if info[0] != "file":
            continue
        if rel == "tivelo-desktop/combinations.sqlite3" or rel.endswith("/tivelo-desktop/combinations.sqlite3"):
            dbs.add(rel)
            continue
        if info[3] >= len(_SQLITE_HEADER):
            try:
                with (root / rel).open("rb") as stream:
                    if stream.read(len(_SQLITE_HEADER)) == _SQLITE_HEADER:
                        dbs.add(rel)
            except OSError as exc:
                raise DataDirMigrationError(f"无法读取源文件 {rel}：{exc}") from exc
    return dbs


def _sqlite_sidecars(databases: set[str]) -> set[str]:
    return {db + suffix for db in databases for suffix in ("-wal", "-shm", "-journal")}


def _sha256_file(path: Path, *, limit: int | None = None) -> bytes:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while limit is None or limit > 0:
            size = _COPY_CHUNK_BYTES if limit is None else min(limit, _COPY_CHUNK_BYTES)
            chunk = stream.read(size)
            if not chunk:
                break
            digest.update(chunk)
            if limit is not None:
                limit -= len(chunk)
    return digest.digest()


def _is_active_volatile_relative(relative: str) -> bool:
    """Paths in the live active directory that legitimately rewrite, rotate, or compact after boot."""
    match = re.fullmatch(r"tivelo-desktop/workspaces/[0-9a-f]{64}/data/(.+)", relative)
    if match:
        relative = match[1]
    top = relative.split("/", 1)[0]
    if top in {"webview", "logs", "cache", "ai_cache", ".staging", ".daily_repair_staging"}:
        return True
    if relative in {
        "capabilities.json",
        ".integrity_repair_backoff.json",
        "user_data/daily_health.json",
        "user_data/daily_integrity_state.json",
        "user_data/integrity_report.json",
        "user_data/strategy_cache.json",
        "user_data/strategy_run_timings.json",
    }:
        return True
    if relative.startswith("user_data/upgrade_guard/"):
        return True
    return bool(re.fullmatch(r"\.matrix_generation_[^/]+\.(?:json|lock)", relative))


def _acquire_desktop_lock(source: Path, stack: ExitStack) -> None:
    lock_path = source / ".desktop.lock"
    if lock_path.is_symlink():
        raise DataDirMigrationError("源目录桌面锁文件是符号链接，停止迁移")
    stream = lock_path.open("a+b")
    try:
        os.set_inheritable(stream.fileno(), False)
        if os.name == "nt":
            import msvcrt

            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        stream.close()
        raise DataDirMigrationError("检测到 TSP 桌面实例仍在运行，请完全退出后再迁移") from exc
    stack.callback(stream.close)


def _acquire_source_locks(source: Path, stack: ExitStack) -> None:
    """Exclude desktop and engine workers before inspecting source files."""
    for root in _workspace_roots(source):
        _lock_one_root(root, stack)


def _workspace_roots(source: Path):
    yield source
    slots = source / "tivelo-desktop" / "workspaces"
    if _is_symlink_or_reparse(slots.parent) or _is_symlink_or_reparse(slots):
        raise DataDirMigrationError("托管工作区目录不能是链接")
    if slots.is_dir():
        for slot in sorted(slots.iterdir()):
            if not re.fullmatch(r"[0-9a-f]{64}", slot.name):
                continue
            root = slot / "data"
            if _is_symlink_or_reparse(slot) or _is_symlink_or_reparse(root):
                raise DataDirMigrationError("托管工作区目录不能是链接")
            if root.is_dir():
                yield root


def _lock_one_root(source: Path, stack: ExitStack) -> None:
    def check_lock(root: Path) -> None:
        lock = root / ".mining_process.lock"
        if _is_symlink_or_reparse(lock) or (lock.exists() and (not lock.is_file() or lock.stat().st_nlink > 1)):
            raise DataDirMigrationError("进程锁不能是链接或特殊文件")

    check_lock(source)
    _acquire_desktop_lock(source, stack)

    mining_lock = MiningProcessLock(source)
    try:
        mining_lock.acquire(role="data-dir-migration")
    except MiningProcessLockError as exc:
        raise DataDirMigrationError(
            "源数据目录正被另一个 TSP 后端或挖掘进程占用，请先停止该进程后重试"
        ) from exc
    stack.callback(mining_lock.release)

    engine_owner = source / "research" / "engine" / "owner"
    if any(_is_symlink_or_reparse(p) for p in (
        source / "research", engine_owner.parent, engine_owner, engine_owner / ".mining_process.lock",
    )):
        raise DataDirMigrationError("研究引擎锁路径不能含链接")
    if engine_owner.is_dir():
        check_lock(engine_owner)
        owner_lock = MiningProcessLock(engine_owner)
        try:
            owner_lock.acquire(role="data-dir-migration")
        except MiningProcessLockError as exc:
            raise DataDirMigrationError(
                "源数据目录的研究引擎任务进程仍在运行，请等待任务完成后重试"
            ) from exc
        stack.callback(owner_lock.release)

    # Check surviving workers after taking the scheduler owner lock. Orphaned
    # nodes may still hold their own lock after the owner process has exited.
    jobs = engine_owner.parent / "jobs"
    if _is_symlink_or_reparse(jobs):
        raise DataDirMigrationError("研究任务目录不能是链接")
    if jobs.is_dir():
        for path in jobs.rglob(".mining_process.lock"):
            if path.parent.resolve() != path.parent:
                raise DataDirMigrationError("研究任务锁路径不能含链接")
            check_lock(path.parent)
            try:
                with path.open("r+b") as stream:
                    _try_os_lock_file(stream)
            except OSError as exc:
                raise DataDirMigrationError("研究任务进程仍在运行或任务锁无法访问") from exc


def _copy_sqlite_database(
    source_path: Path,
    target_path: Path,
) -> bytes:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target_path.parent, prefix=".mig-db-") as tmp_dir:
        staged = Path(tmp_dir) / "snapshot.sqlite3"
        with (
            closing(sqlite3.connect(source_path.as_uri() + "?mode=ro", uri=True, timeout=3)) as original,
            closing(sqlite3.connect(staged)) as dest_conn,
        ):
            original.backup(dest_conn)
            dest_conn.execute("PRAGMA journal_mode=DELETE")
            check = dest_conn.execute("PRAGMA quick_check").fetchall()
            if check != [("ok",)]:
                raise DataDirMigrationError(f"SQLite 完整性校验失败：{source_path.name} ({check})")
        if os.name != "nt":
            with suppress(OSError):
                staged.chmod(stat.S_IMODE(source_path.stat().st_mode) & 0o777)
        with staged.open("r+b") as stream:
            os.fsync(stream.fileno())
        digest = _sha256_file(staged)
        replace_file_with_retry(staged, target_path)
        return digest


def _copy_regular_file(
    source_path: Path,
    target_path: Path,
    info: tuple[Any, ...],
    *,
    cancel_event: threading.Event | None,
    on_bytes: Callable[[int], None],
) -> tuple[bool, bytes]:
    """Return reuse status and the source digest for final verification."""
    expected_size = int(info[3])
    expected_mtime_ns = int(info[4])
    mode = stat.S_IMODE(int(info[5])) & 0o777

    # Resumable fast path: if target exists with exact size & matching SHA-256, reuse it.
    if target_path.is_file() and not target_path.is_symlink():
        try:
            t_stat = target_path.stat()
            if t_stat.st_size == expected_size and _sha256_file(target_path) == (digest := _sha256_file(source_path)):
                on_bytes(expected_size)
                return True, digest
        except OSError:
            pass

    target_path.parent.mkdir(parents=True, exist_ok=True)
    staged = target_path.parent / f".mig-{uuid.uuid4().hex}.tmp"
    src_hash = hashlib.sha256()
    written = 0
    since_cancel_check = 0
    try:
        with source_path.open("rb") as src, staged.open("xb") as out:
            while chunk := src.read(_COPY_CHUNK_BYTES):
                if cancel_event is not None and cancel_event.is_set():
                    raise DataDirMigrationCancelledError("用户已取消迁移，原数据目录保持不变")
                src_hash.update(chunk)
                out.write(chunk)
                chunk_len = len(chunk)
                written += chunk_len
                since_cancel_check += chunk_len
                on_bytes(chunk_len)
                if since_cancel_check >= _CANCEL_CHECK_INTERVAL_BYTES:
                    since_cancel_check = 0
                    if cancel_event is not None and cancel_event.is_set():
                        raise DataDirMigrationCancelledError("用户已取消迁移，原数据目录保持不变")
            out.flush()
            os.fsync(out.fileno())

        if written != expected_size or _sha256_file(staged) != src_hash.digest():
            raise DataDirMigrationError(f"文件校验不一致：{source_path.name}")
        with suppress(OSError):
            os.utime(staged, ns=(expected_mtime_ns, expected_mtime_ns))
        if os.name != "nt":
            with suppress(OSError):
                staged.chmod(mode)
        replace_file_with_retry(staged, target_path)
    finally:
        staged.unlink(missing_ok=True)
    return False, src_hash.digest()


def _write_migration_marker(target: Path, payload: dict[str, Any]) -> None:
    write_storage_text(target / MIGRATION_MARKER, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _lock_databases(src: Path, databases: set[str], locks: ExitStack) -> None:
    # On POSIX closing *any* ordinary descriptor for an inode can release the
    # process's SQLite byte-range locks. Detect headers before BEGIN IMMEDIATE,
    # then use SQLite exclusively for those files until the transaction ends.
    for db_rel in sorted(databases):
        db_path = src / db_rel
        if not db_path.is_file() or db_path.resolve() != db_path:
            raise DataDirMigrationError(f"数据库路径无效：{db_rel}")
        for name in {db_rel} | _sqlite_sidecars({db_rel}):
            path = src / name
            if _is_symlink_or_reparse(path) or (path.exists() and (not path.is_file() or path.stat().st_nlink > 1)):
                raise DataDirMigrationError(f"数据库及日志文件不能是链接或特殊文件：{name}")
        try:
            conn = sqlite3.connect(db_path.as_uri() + "?mode=rw", uri=True, timeout=0, isolation_level=None)
            locks.callback(conn.close)
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise DataDirMigrationError(f"数据库 {db_rel} 正被其他进程占用，请退出相关程序后重试") from exc


def _manifest(entries, hashes) -> str:
    """Seal relative names, entry types, link targets and file contents, independently of volume."""
    digest = hashlib.sha256()
    for name, info in sorted(entries.items()):
        item = (name, "file", hashes[name].hex()) if info[0] == "file" else (name, *info)
        digest.update(json.dumps(item, ensure_ascii=True).encode("ascii") + b"\n")
    return digest.hexdigest()


def _check_target(dst: Path, expected: dict, *, resume: bool = False) -> dict:
    """Never traverse redirected directories or silently merge leftovers from a stale copy."""
    actual = _inventory(dst, source=True)
    for rel, value in actual.items():
        source = expected.get(rel)
        if source is None or source[0] != value[0] or (source[0] == "link" and source != value):
            raise DataDirMigrationError(f"目标有多余文件或路径类型已改变：{rel}。请保留并另选空目录")
    if not resume and actual.keys() != expected.keys():
        raise DataDirMigrationError("目标目录缺少文件，已停止切换")
    return actual


def _check_cancel(cancel_event):
    if cancel_event is not None and cancel_event.is_set():
        raise DataDirMigrationCancelledError("用户已取消迁移，原始数据已保留")


def _check_plan(mig_id: str, src: Path, dst: Path) -> None:
    record = load_storage_config()
    plan = record.get("pending_migration") or {}
    if (plan.get("id") != mig_id or plan.get("mode") != "migrate"
            or not plan.get("target_parent") or not plan.get("target_parent_identity")
            or plan.get("source") != str(src) or plan.get("target") != str(dst)
            or plan.get("source_identity") != directory_identity(src)):
        raise DataDirMigrationError("迁移任务或源目录已改变，拒绝使用旧任务，请重新预检")
    parent = Path(plan["target_parent"])
    if (not dst.is_relative_to(parent) or not parent.is_dir()
            or directory_identity(parent) != plan["target_parent_identity"]):
        raise DataDirMigrationError("目标磁盘或目录已改变，请重新预检")
    if record["pinned"]:
        verify_bound_directory(record, src)


def _check_disks(src: Path, dst: Path) -> None:
    for root in (src, dst):
        error = _check_volume_mounted(root)
        if error:
            raise DataDirMigrationError(error)
        if _is_symlink_or_reparse(root) or root.resolve() != root:
            raise DataDirMigrationError(f"迁移路径已改变：{root}")
    forbidden = _is_forbidden_target(dst)
    if forbidden:
        raise DataDirMigrationError(forbidden)


def _validate_resume_marker(src: Path, dst: Path) -> dict | None:
    if not dst.exists():
        return None
    if not dst.is_dir():
        raise DataDirMigrationError(f"目标路径不是目录：{dst}")
    if not _has_visible_entries(dst):
        return None
    marker = _read_migration_marker(dst)
    if (not marker or marker.get("source") != str(src) or marker.get("target") != str(dst)
            or marker.get("source_identity") != directory_identity(src)
            or marker.get("target_identity") != directory_identity(dst)
            or directory_token(dst) not in (None, marker.get("token"))):
        raise DataDirMigrationError(f"目标目录非空且无匹配续传标记，拒绝覆盖：{dst}")
    return marker


def execute_offline_migration(
    source: Path,
    target: Path,
    *,
    migration_id: str | None = None,
    progress_cb: Callable[[MigrationProgress], None] | None = None,
    cancel_event: threading.Event | None = None,
    commit_bootstrap: bool = True,
    env_file: Path | None = None,
) -> dict[str, Any]:
    """Execute a crash-safe, verified offline migration from ``source`` to ``target``."""
    mig_id = migration_id or f"mig_{uuid.uuid4().hex[:12]}"
    started = time.monotonic()

    src_raw = Path(source).expanduser()
    dst_raw = Path(target).expanduser()
    if _is_symlink_or_reparse(src_raw) or _is_symlink_or_reparse(dst_raw):
        raise DataDirMigrationError("源目录或目标目录不能是符号链接或目录联接")

    src = src_raw.resolve(strict=True)
    dst = dst_raw.resolve(strict=False)
    if not src.is_dir():
        raise DataDirMigrationError(f"源数据目录不存在：{src}")
    if _same_path(src, dst) or dst.is_relative_to(src) or src.is_relative_to(dst):
        raise DataDirMigrationError("源目录与目标目录不能相同或互相包含")

    _check_disks(src, dst)
    source_identity = directory_identity(src)
    marker = _validate_resume_marker(src, dst)
    if commit_bootstrap and migration_id:
        _check_plan(mig_id, src, dst)

    def emit(
        stage: str,
        *,
        copied_files: int = 0,
        total_files: int = 0,
        copied_bytes: int = 0,
        total_bytes: int = 0,
        reused_files: int = 0,
        databases_done: int = 0,
        total_databases: int = 0,
        current_file: str = "",
        message: str = "",
    ) -> None:
        if progress_cb is not None:
            progress_cb(
                MigrationProgress(
                    stage=stage,
                    copied_files=copied_files,
                    total_files=total_files,
                    copied_bytes=copied_bytes,
                    total_bytes=total_bytes,
                    reused_files=reused_files,
                    databases_done=databases_done,
                    total_databases=total_databases,
                    current_file=current_file,
                    elapsed_s=round(time.monotonic() - started, 2),
                    message=message,
                )
            )

    emit("locking", message="正在获取源目录独占锁并校验静止状态…")
    with ExitStack() as locks:
        _acquire_source_locks(src, locks)
        if commit_bootstrap:
            _check_plan(mig_id, src, dst)

        if (src / MIGRATION_MARKER).exists() or (src / MIGRATION_MARKER).is_symlink():
            raise DataDirMigrationError("源目录含有未完成的迁移，不能用作完整数据源")
        emit("scanning", message="正在扫描源文件清单…")
        entries = _inventory(src, source=True)
        databases = _detect_sqlite_files(src, entries)
        sidecars = _sqlite_sidecars(databases)
        expected = {k: v for k, v in entries.items() if k not in sidecars}

        # Lock every discovered SQLite database so no external writer can mutate during copy.
        _lock_databases(src, databases, locks)

        # Re-inventory under all locks: allow SQLite files themselves to reflect WAL
        # recovery on open, while ensuring no new DB appeared and no non-DB file changed.
        locked_all = _inventory(src, source=True)
        if any(db not in locked_all or locked_all[db][:3] != expected[db][:3] for db in databases):
            raise DataDirMigrationError("源数据库在加锁期间发生变化，请重试")
        locked_baseline = {k: v for k, v in locked_all.items() if k not in sidecars}
        non_db_before = {k: v for k, v in expected.items() if k not in databases}
        non_db_after = {k: v for k, v in locked_baseline.items() if k not in databases}
        if non_db_before != non_db_after:
            raise DataDirMigrationError("源目录在加锁期间发生变化，请重试")
        expected = locked_baseline

        file_items = [(rel, info) for rel, info in expected.items() if info[0] == "file"]
        regular_items = [(rel, info) for rel, info in file_items if rel not in databases]
        total_files = len(file_items)
        total_databases = len(databases)
        total_bytes = sum(int(info[3]) for _, info in file_items)

        if not total_files:
            raise DataDirMigrationError("源目录没有可迁移的数据，已停止切换")
        _check_cancel(cancel_event)
        _check_disks(src, dst)
        dst.mkdir(parents=True, exist_ok=True)
        if marker != _validate_resume_marker(src, dst):
            raise DataDirMigrationError("迁移目标已改变，拒绝覆盖")
        target_identity = directory_identity(dst)
        _check_target(dst, expected, resume=True)
        hashes: dict[str, bytes] = {}

        # Space check right before copying (subtracting bytes already present in target for resume).
        already_in_target = scan_data_dir_size(dst)["bytes"]
        remaining_needed = max(0, total_bytes - already_in_target)
        free_bytes = shutil.disk_usage(dst).free
        min_free = int(remaining_needed * 1.05) + 128 * 1024 * 1024
        if free_bytes < min_free:
            raise DataDirMigrationError(
                f"目标磁盘空间不足：尚需约 {_format_gb(min_free)}，剩余 {_format_gb(free_bytes)}"
            )

        if commit_bootstrap:
            update_pending_migration_state(mig_id, "copying")
        marker = {
            "id": mig_id, "source": str(src), "target": str(dst),
            "source_identity": source_identity, "target_identity": target_identity,
            "started_at": _now_iso(), "total_files": total_files, "total_bytes": total_bytes,
            "token": (marker or {}).get("token"),
        }
        _write_migration_marker(dst, marker)

        # Create directory skeleton first.
        created_dirs = [dst]
        for rel, info in expected.items():
            if info[0] == "dir":
                d = dst / rel
                d.mkdir(parents=True, exist_ok=True)
                created_dirs.append(d)

        # Copy internal relative symlinks (if any).
        for rel, info in expected.items():
            if info[0] == "link":
                link_dst = dst / rel
                if not link_dst.is_symlink():
                    link_dst.symlink_to(info[1], target_is_directory=bool(info[2]))

        copied_files = 0
        copied_bytes = 0
        reused_files = 0
        databases_done = 0

        # 1. Copy all SQLite databases via online backup + quick_check.
        for db_rel in sorted(databases):
            if cancel_event is not None and cancel_event.is_set():
                raise DataDirMigrationCancelledError("用户已取消迁移，原数据目录保持不变")
            emit(
                "copying",
                copied_files=copied_files,
                total_files=total_files,
                copied_bytes=copied_bytes,
                total_bytes=total_bytes,
                reused_files=reused_files,
                databases_done=databases_done,
                total_databases=total_databases,
                current_file=db_rel,
                message=f"正在备份并校验数据库：{db_rel}",
            )
            hashes[db_rel] = _copy_sqlite_database(src / db_rel, dst / db_rel)
            databases_done += 1
            copied_files += 1
            copied_bytes += int(expected[db_rel][3])

        # 2. Copy all regular files with streaming SHA-256 and resume support.
        last_emit = 0.0
        for rel, info in regular_items:
            if cancel_event is not None and cancel_event.is_set():
                raise DataDirMigrationCancelledError("用户已取消迁移，原数据目录保持不变")

            def _on_bytes(
                delta: int,
                _rel: str = rel,
                _copied_files: int = copied_files,
                _reused_files: int = reused_files,
            ) -> None:
                nonlocal copied_bytes, last_emit
                copied_bytes += delta
                now = time.monotonic()
                if now - last_emit >= 0.15:
                    last_emit = now
                    emit(
                        "copying",
                        copied_files=_copied_files,
                        total_files=total_files,
                        copied_bytes=copied_bytes,
                        total_bytes=total_bytes,
                        reused_files=_reused_files,
                        databases_done=databases_done,
                        total_databases=total_databases,
                        current_file=_rel,
                        message=f"正在迁移：{_rel}",
                    )

            reused, hashes[rel] = _copy_regular_file(
                src / rel,
                dst / rel,
                info,
                cancel_event=cancel_event,
                on_bytes=_on_bytes,
            )
            if reused:
                reused_files += 1
            copied_files += 1

        # 3. Verify phase: fsync directories & verify source did not drift.
        emit(
            "verifying",
            copied_files=copied_files,
            total_files=total_files,
            copied_bytes=copied_bytes,
            total_bytes=total_bytes,
            reused_files=reused_files,
            databases_done=databases_done,
            total_databases=total_databases,
            message="正在复核完整性并提交绑定…",
        )
        if commit_bootstrap:
            update_pending_migration_state(mig_id, "verifying")

        for directory in reversed(created_dirs):
            _sync_dir(directory)

        final_inventory = {
            k: v for k, v in _inventory(src, source=True).items() if k not in sidecars
        }
        if final_inventory != expected:
            raise DataDirMigrationError("源目录在迁移过程中被外部修改，已中止切换以保护原数据")

        _check_cancel(cancel_event)
        actual = _check_target(dst, expected)
        last_verify_emit = 0.0
        for verified_files, (rel, digest) in enumerate(hashes.items()):
            _check_cancel(cancel_event)
            now = time.monotonic()
            if now - last_verify_emit >= 0.15:
                last_verify_emit = now
                emit(
                    "verifying",
                    copied_files=copied_files,
                    total_files=total_files,
                    copied_bytes=copied_bytes,
                    total_bytes=total_bytes,
                    reused_files=reused_files,
                    databases_done=databases_done,
                    total_databases=total_databases,
                    current_file=rel,
                    message=f"正在复核目标文件（{verified_files}/{total_files}）：{rel}",
                )
            if _sha256_file(dst / rel) != digest:
                raise DataDirMigrationError(f"目标文件复核失败：{rel}，已保留原目录")
        # Raw reads of the destination are finished. Prevent a writer from
        # changing a verified database during the pointer switch.
        _lock_databases(dst, databases, locks)
        if actual != _check_target(dst, expected):
            raise DataDirMigrationError("目标目录在复核中发生变化，已停止切换")
        marker["digest"] = _manifest(expected, hashes)
        snapshot = _cleanup_snapshot(src, databases) if commit_bootstrap else None
        _check_cancel(cancel_event)
        emit("committing", copied_files=copied_files, total_files=total_files, copied_bytes=copied_bytes,
             total_bytes=total_bytes, message="正在提交已校验的目录，此阶段不可取消…")
        _check_cancel(cancel_event)
        with storage_transaction() if commit_bootstrap else nullcontext():
            _check_disks(src, dst)
            if source_identity != directory_identity(src) or target_identity != directory_identity(dst):
                raise DataDirMigrationError("迁移期间卷或目录已更换")
            if commit_bootstrap:
                _check_plan(mig_id, src, dst)
            if (actual != _check_target(dst, expected)
                    or {k: v for k, v in _inventory(src, source=True).items() if k not in sidecars} != expected):
                raise DataDirMigrationError("迁移数据在提交前被外部修改，已停止切换")
            if commit_bootstrap:
                # Keep the verified marker until the binding is durable. Startup can
                # finish removing it if the app was interrupted after the commit.
                # Reserve the identity in the journal *before* creating the file.
                # Either side of that write is now a resumable state.
                marker["token"] = marker["token"] or uuid.uuid4().hex
                _write_migration_marker(dst, marker)
                directory_token(dst, create=True, expected=marker["token"])
                _sync_dir(dst)
                receipt = {key: marker[key] for key in ("id", "source", "target", "source_identity", "digest")}
                receipt.update(
                    ticket=uuid.uuid4().hex,
                    started=False,
                    source_snapshot=snapshot,
                    required_dirs=sorted(name for name in _TSP_SIGNATURE_ENTRIES if expected.get(name) == ("dir",)),
                )
                commit_migration_target(target=dst, previous=src, receipt=receipt, target_token=marker["token"])
            elif env_file is not None:
                _update_dotenv_data_dir(env_file, dst)
            try:
                (dst / MIGRATION_MARKER).unlink(missing_ok=True)
                _sync_dir(dst)
            except OSError:
                if not commit_bootstrap:
                    raise
                # The pointer is durable. Returning to the old plan here would
                # contradict it. Startup only removes our matching sealed marker.
                logger.warning("已完成迁移，重启时将重试清除续传标记", exc_info=True)

    summary = {
        "ok": True,
        "migration_id": mig_id,
        "source": str(src),
        "target": str(dst),
        "files": copied_files,
        "reused_files": reused_files,
        "databases": databases_done,
        "bytes": total_bytes,
        "elapsed_s": round(time.monotonic() - started, 2),
    }
    emit(
        "completed",
        copied_files=copied_files,
        total_files=total_files,
        copied_bytes=total_bytes,
        total_bytes=total_bytes,
        reused_files=reused_files,
        databases_done=databases_done,
        total_databases=total_databases,
        message="迁移校验完成，正在重启应用…",
    )
    return summary


def _check_active_integrity(
    active: Path,
    old_files: dict[str, tuple[Any, ...]],
    old_databases: set[str],
    receipt: dict[str, Any],
) -> None:
    """Verify the live active directory is intact without requiring it to stay frozen after boot.

    Offline migration already proved byte-for-byte parity before switching the binding.
    Once the app boots and runs on ``active``, startup/runtime files (such as
    ``capabilities.json``, ``webview/*``, logs, and ``.matrix_generation_*.json``) and
    user-edited files/SQLite rows legitimately evolve. Here we verify structural
    completeness, non-empty durable files, and SQLite ``PRAGMA quick_check`` health.
    """
    for name in receipt.get("required_dirs") or ():
        req_dir = active / name
        if not req_dir.is_dir() or _is_symlink_or_reparse(req_dir):
            raise DataDirMigrationError(f"新目录缺少关键目录，保留旧目录：{name}")

    for rel, meta in old_files.items():
        if _is_active_volatile_relative(rel):
            continue
        target = active / rel
        kind = meta[0]
        if kind == "dir":
            if not target.is_dir() or _is_symlink_or_reparse(target):
                raise DataDirMigrationError(f"新目录缺失目录或结构变化，保留旧目录：{rel}")
            continue
        if kind == "link":
            if not target.is_symlink() or os.readlink(target) != meta[1]:
                raise DataDirMigrationError(f"新目录缺失链接或指向变化，保留旧目录：{rel}")
            continue
        if _is_symlink_or_reparse(target) or not target.is_file():
            raise DataDirMigrationError(f"新目录缺失文件或结构变化，保留旧目录：{rel}")
        if rel in old_databases:
            if target.resolve() != target:
                raise DataDirMigrationError(f"新目录数据库路径无效，保留旧目录：{rel}")
            try:
                with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True, timeout=3)) as conn:
                    check = conn.execute("PRAGMA quick_check").fetchall()
            except sqlite3.Error as exc:
                raise DataDirMigrationError(f"新目录数据库无法读取或已损坏，保留旧目录：{rel} ({exc})") from exc
            if check != [("ok",)]:
                raise DataDirMigrationError(f"新目录数据库完整性校验失败，保留旧目录：{rel} ({check})")
        elif int(meta[3]) > 0 and target.stat().st_size == 0:
            raise DataDirMigrationError(f"新目录文件被清空，保留旧目录：{rel}")


def _check_backup_contents(
    old: Path, active: Path, receipt: dict, locks: ExitStack,
):
    """Verify the old backup is still untouched since migration and active is healthy."""
    _acquire_source_locks(old, locks)
    entries = _inventory(old, source=True)
    databases = _detect_sqlite_files(old, entries)
    _lock_databases(old, databases, locks)
    sidecars = _sqlite_sidecars(databases)
    files = {k: v for k, v in _inventory(old, source=True).items() if k not in sidecars}
    hashes: dict[str, bytes] = {}
    with tempfile.TemporaryDirectory(prefix="tsp-cleanup-check-") as tmp:
        for idx, rel in enumerate(sorted(files, key=databases.__contains__)):
            meta = files[rel]
            if meta[0] != "file":
                continue
            if rel in databases:
                # Include committed WAL pages so newly written rows in old are detected.
                original = Path(tmp) / f"source_{idx}.sqlite"
                digest = _copy_sqlite_database(old / rel, original)
            else:
                digest = _sha256_file(old / rel)
            hashes[rel] = digest
    if not hashes or _manifest(files, hashes) != receipt["digest"]:
        raise DataDirMigrationError("旧目录内容已变化，无法确认所有数据都有副本，已保留")
    if files != {k: v for k, v in _inventory(old, source=True).items() if k not in sidecars}:
        raise DataDirMigrationError("核对期间旧目录内容变化，已停止清理")
    _check_active_integrity(active, files, databases, receipt)
    return files, databases


def _cleanup_snapshot(
    root: Path, databases: set[str], *, removal_plan: dict[Path, os.stat_result] | None = None,
) -> str:
    """Include excluded caches in the backup guard. Never cross a mount or junction."""
    digest = hashlib.sha256()
    device = root.stat().st_dev
    # SQLite checkpoints change main-file size and timestamps without changing
    # the rows. The full logical snapshot is already sealed by _manifest.
    sqlite_files = databases | _sqlite_sidecars(databases)

    def scan(folder: Path) -> None:
        for item in sorted(folder.iterdir()):
            rel = item.relative_to(root).as_posix()
            st = item.lstat()
            if stat.S_ISLNK(st.st_mode):
                item_state = (rel, "link", os.readlink(item))
            elif _is_symlink_or_reparse(item) or st.st_dev != device:
                raise DataDirMigrationError(f"旧目录包含其他挂载或目录联接，保留备份：{rel}")
            elif stat.S_ISDIR(st.st_mode):
                item_state = (rel, "dir")
                scan(item)
            elif stat.S_ISREG(st.st_mode):
                item_state = (rel, "file", st.st_size, st.st_mtime_ns)
            else:
                raise DataDirMigrationError(f"旧目录有特殊文件，保留备份：{rel}")
            # Postorder permits removing only verified entries, children first.
            if removal_plan is not None:
                removal_plan[item] = st
            if stat.S_ISREG(st.st_mode) and (
                rel in sqlite_files or item.name in (".desktop.lock", ".mining_process.lock", ".DS_Store")
            ):
                continue
            digest.update(json.dumps(item_state).encode("ascii") + b"\n")

    scan(root)
    return digest.hexdigest()


def _remove_verified_backup(root: Path, plan: dict[Path, os.stat_result]) -> None:
    """Do not recursively remove a live tree. New or replaced entries must survive."""
    for item, checked in plan.items():
        if item.parent.resolve(strict=True) != item.parent:
            raise DataDirMigrationError("清理期间目录指向已改变")
        try:
            now = item.lstat()
        except FileNotFoundError:
            # Closing SQLite on Windows can remove a transient journal file.
            continue
        if not os.path.samestat(checked, now) or now.st_mode != checked.st_mode:
            raise DataDirMigrationError("清理期间发现被替换的文件或目录")
        if stat.S_ISDIR(now.st_mode):
            item.rmdir()  # Never sweep new files created after verification.
        else:
            if (now.st_size, now.st_mtime_ns) != (checked.st_size, checked.st_mtime_ns):
                raise DataDirMigrationError("清理期间文件内容发生变化")
            item.unlink()
    root.rmdir()


def cleanup_previous_data_dir(
    *,
    active_data_dir: Path,
    ticket: str | None = None,
    dismiss_only: bool = False,
) -> dict[str, Any]:
    """Consume a single successful migration's confirmation, never a path supplied by a caller."""
    with storage_transaction(), ExitStack() as locks:
        record = load_storage_config()
        receipt = record.get("migration_receipt")
        active = active_data_dir.resolve(strict=True)
        if (not record["previous_cleanup_pending"] or record["pending_migration"]
                or not record["pinned"] or not receipt or not ticket or ticket != receipt["ticket"]
                or not receipt.get("started") or str(active) != receipt["target"]
                or os.environ.get("DATA_DIR", "").strip() or os.environ.get("TSP_DOCKER") == "1"):
            raise DataDirMigrationError("没有匹配的待清理迁移记录或确认已失效，已保留旧目录")
        old = Path(receipt["source"])
        if dismiss_only:
            mark_previous_cleanup_done()
            return {"ok": True, "action": "dismissed", "previous_data_dir": str(old)}

        # A crash between detaching the backup and consuming the ticket must
        # leave a discoverable copy. Never resume a destructive action on boot.
        guard = old.parent / (".tsp-cleanup-" + hashlib.sha256(ticket.encode()).hexdigest()[:24])
        isolated = guard / "backup"
        if guard.exists() or guard.is_symlink():
            raise DataDirMigrationError(f"检测到中断的清理，请核对保留的备份：{isolated}")
        if (not old.is_absolute() or not old.is_dir() or _is_symlink_or_reparse(old)
                or old.resolve() != old or directory_identity(old) != receipt["source_identity"]
                or old.is_relative_to(active) or active.is_relative_to(old)
                or old.samefile(active) or old.is_mount() or _is_volume_or_drive_root(old)
                or _is_forbidden_target(old) or not inspect_target_contents(old)["has_tsp_signature"]):
            raise DataDirMigrationError("旧目录已变化、路径不安全或缺少 TSP 数据特征，拒绝清理")
        verify_bound_directory(record, active)
        _check_disks(old, active)
        files, databases = _check_backup_contents(old, active, receipt, locks)
        sidecars = _sqlite_sidecars(databases)
        if _cleanup_snapshot(old, databases) != receipt.get("source_snapshot"):
            raise DataDirMigrationError("旧目录中新增或更改了文件，拒绝清理")
        # Detach under the same parent while holding the locks. A new app opening
        # the old pathname can never be swept into the subsequent tree removal.
        guard.mkdir(mode=0o700)
        removal_plan: dict[Path, os.stat_result] = {}
        try:
            if os.name == "nt":
                # Windows denies renames with open lock handles. Close only inside
                # the process-wide transaction, then check the isolated path again.
                locks.close()
            verify_bound_directory(record, active)
            if directory_identity(old) != receipt["source_identity"]:
                raise DataDirMigrationError("旧目录已更换，拒绝清理")
            old.rename(isolated)
            try:
                if os.name == "nt":
                    _check_backup_contents(isolated, active, receipt, locks)
                    # Windows denies deletion with open handles. Flush diagnostic
                    # lock writes before sealing the final removal plan.
                    locks.close()
                if (directory_identity(isolated) != receipt["source_identity"]
                        or _cleanup_snapshot(isolated, databases, removal_plan=removal_plan) != receipt["source_snapshot"]
                        or {k: v for k, v in _inventory(isolated, source=True).items()
                            if k not in sidecars} != files):
                    raise DataDirMigrationError("旧目录内容发生变化，拒绝清理")
                verify_bound_directory(record, active)
                _check_active_integrity(active, files, databases, receipt)
                mark_previous_cleanup_done()
            except BaseException:
                locks.close()
                if old.exists() or old.is_symlink():
                    raise DataDirMigrationError(f"旧路径已被占用，原始备份保留在 {isolated}") from None
                try:
                    isolated.rename(old)
                except OSError as exc:
                    raise DataDirMigrationError(f"未能还原旧路径，原始备份保留在 {isolated}") from exc
                raise
            try:
                _remove_verified_backup(isolated, removal_plan)
            except (OSError, DataDirMigrationError) as exc:
                return {"ok": False, "action": "partial", "previous_data_dir": str(isolated),
                        "message": f"清理中止（{exc}），剩余文件保留在 {isolated}"}
        finally:
            with suppress(OSError):
                guard.rmdir()
        return {"ok": True, "action": "deleted", "previous_data_dir": str(old)}


def _format_dotenv_data_dir(target: Path | str) -> str:
    """Format a ``DATA_DIR=...`` line safe for both python-dotenv and uvicorn --env-file.

    In double-quoted .env values, python-dotenv unescapes ``\\t`` / ``\\n`` / ``\\r``,
    which corrupts Windows paths like ``D:\\My Data\\tsp`` when passed to
    ``uvicorn --env-file .env``. Converting backslashes to forward slashes inside
    quoted values preserves exact Windows resolution across Python, Polars, DuckDB,
    and uvicorn without escape ambiguity.
    """
    value = str(target)
    if any(ch in value for ch in (" ", "#", "'", '"')):
        if "\\" in value:
            normalized = re.sub(r"[/\\]+", "/", value)
            if value.startswith(("\\\\", "//")):
                normalized = "/" + normalized
            value = normalized
        escaped = value.replace('"', '\\"')
        return f'DATA_DIR="{escaped}"'
    return f"DATA_DIR={value}"


def _update_dotenv_data_dir(env_file: Path, target: Path | str) -> None:
    """Update or append DATA_DIR=<target> in a source-mode .env file without clobbering keys."""
    from io import StringIO

    from dotenv import dotenv_values
    from dotenv.parser import parse_stream

    if env_file.is_symlink() or any(c in str(target) for c in ("\n", "\r", "\0", "${")):
        raise ValueError("配置文件不能是链接，数据目录不能含换行符或变量插值")
    formatted = _format_dotenv_data_dir(target)
    expected = dotenv_values(stream=StringIO(formatted))["DATA_DIR"]
    if expected != str(target) and not (
        re.match(r"^(?:[a-zA-Z]:|\\\\)", str(target))
        and _format_dotenv_data_dir(str(target)) == f'DATA_DIR="{expected}"'
    ):
        raise ValueError("目录路径无法在 .env 中无损表示")

    # Parse complete bindings. A line that looks like DATA_DIR=... inside a
    # different multi-line value is not a key. Replace every actual occurrence.
    before = env_file.read_bytes() if env_file.exists() else b""
    text = before.decode("utf-8-sig")
    parts = []
    replaced = False
    for binding in parse_stream(StringIO(text)):
        if binding.error:
            raise ValueError(f".env 第 {binding.original.line} 行无法解析，已保留原文件")
        raw = binding.original.string
        if binding.key and binding.key.upper() == "DATA_DIR":
            leading = raw[:len(raw) - len(raw.lstrip())]
            raw = leading + formatted + ("\r\n" if raw.endswith("\r\n") else "\n")
            replaced = True
        parts.append(raw)
    if not replaced:
        if text and not text.endswith(("\n", "\r")):
            parts.append("\n")
        parts.append(formatted + "\n")
    updated = "".join(parts)
    if dotenv_values(stream=StringIO(updated)).get("DATA_DIR") != expected:
        raise ValueError("写入前校验 DATA_DIR 失败")
    if (env_file.read_bytes() if env_file.exists() else b"") != before:
        raise ValueError("配置已被修改，请重新预检")
    write_storage_text(env_file, updated)
    if dotenv_values(env_file).get("DATA_DIR") != expected:
        raise ValueError("写入后 DATA_DIR 不一致，请检查 .env")


def _cli_main(argv: list[str] | None = None) -> int:
    """Standalone CLI for source-mode users: migrate data_dir offline and optionally update .env."""
    parser = argparse.ArgumentParser(
        prog="python -m app.services.data_dir_migration",
        description="离线迁移 Tick Stock Panel 数据目录（请先停止运行中的服务）",
    )
    parser.add_argument("--from", dest="source", type=Path, default=None, help="源数据目录（默认当前配置的 DATA_DIR）")
    parser.add_argument("--to", dest="target", required=True, help="目标数据目录（绝对路径）")
    parser.add_argument("--update-env", action="store_true", help="迁移成功后自动更新项目根 .env 中的 DATA_DIR")
    args = parser.parse_args(argv)

    from app.config import _ENV_FILE, settings

    if args.update_env and os.environ.get("DATA_DIR", "").strip():
        print("进程环境变量 DATA_DIR 将覆盖 .env，请先取消环境变量后再执行迁移", file=sys.stderr)
        return 1
    source = args.source or settings.data_dir
    preflight = preflight_data_dir_change(source, args.target, mode="migrate")
    for warn in preflight.get("warnings", []):
        print(f"[警告] {warn['message']}", file=sys.stderr)
    if not preflight["ok"]:
        for err in preflight.get("errors", []):
            print(f"[错误] {err['message']}", file=sys.stderr)
        return 1

    resolved_target = Path(preflight["resolved_target"])
    print(f"开始迁移：{source} -> {resolved_target}")

    in_copy_line = False

    def _print_progress(p: MigrationProgress) -> None:
        nonlocal in_copy_line
        if p.stage in ("locking", "scanning", "verifying", "completed"):
            if in_copy_line:
                print()
                in_copy_line = False
            print(f"[{p.stage}] {p.message}")
        else:
            in_copy_line = True
            print(
                f"\r[copying] {p.copied_files}/{p.total_files} 文件 "
                f"({_format_gb(p.copied_bytes)}/{_format_gb(p.total_bytes)})",
                end="",
                flush=True,
            )

    try:
        summary = execute_offline_migration(
            source,
            resolved_target,
            progress_cb=_print_progress,
            commit_bootstrap=False,
            env_file=_ENV_FILE if args.update_env else None,
        )
    except (DataDirMigrationError, StorageBootstrapError, OSError, ValueError, sqlite3.Error) as exc:
        print(f"\n[失败] {exc}", file=sys.stderr)
        return 1

    print(
        f"\n迁移完成：{summary['files']} 个文件（含 {summary['databases']} 个数据库，"
        f"复用 {summary['reused_files']} 个），共 {_format_gb(summary['bytes'])}，"
        f"耗时 {summary['elapsed_s']}s。"
    )
    if args.update_env:
        print(f"已更新 {_ENV_FILE} 中的 DATA_DIR={resolved_target}，重新启动服务即可生效。")
    else:
        print(f"请在 .env 中设置：\nDATA_DIR={resolved_target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main())
