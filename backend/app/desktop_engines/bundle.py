"""Static release lock and immutable pure-Python engine versions for the desktop."""

from __future__ import annotations

import hashlib
import logging
import os
import platform
import shutil
import sqlite3
import stat
import sys
import sysconfig
import tempfile
from contextlib import closing
from email.parser import BytesParser
from pathlib import Path, PurePosixPath
from typing import Literal

from packaging.tags import sys_tags
from packaging.utils import parse_wheel_filename
from packaging.version import Version
from pydantic import Field, model_validator
from tivelo_contracts import API_MAJOR
from tivelo_contracts.base import Contract, Digest, Key, parse_json
from tivelo_contracts.engine_releases import RUNTIME_GENERATION
from tivelo_contracts.extension_archive import MAX_UPLOAD, read_archive

logger = logging.getLogger(__name__)

ENGINES = ("tivelo-data", "tivelo-backtest")
DISTRIBUTIONS = (*ENGINES, "tivelo-contracts", "tivelo-market-cn", "tivelo-extensions")
_NATIVE_DISTRIBUTIONS = frozenset({"tivelo-backtest"})
_PURE_WHEEL_SUFFIXES = {"", ".py", ".pyi", ".typed", ".txt", ".json", ".md"}
_NATIVE_WHEEL_SUFFIXES = _PURE_WHEEL_SUFFIXES | {".so", ".pyd", ".dll", ".dylib"}
REQUIREMENTS = (
    "tivelo-data[cn-http,cn-fuyao,cn-tdxquant,cn-tickflow,extensions]",
    "tivelo-backtest[extensions]",
    "tivelo-market-cn",
)


def runtime_requirements(*, legacy_cpu):
    packages = (*REQUIREMENTS, "polars[rtcompat]" if legacy_cpu else "polars")
    return (*packages, "tivelo-extensions[linux-desktop]") if sys.platform == "linux" else packages


def digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def read_limited(path: Path, limit: int = MAX_UPLOAD) -> bytes:
    with path.open("rb") as stream:
        value = stream.read(limit + 1)
    if len(value) > limit:
        raise ValueError("发行文件超过大小限制")
    return value


def target():
    return {
        "generation": RUNTIME_GENERATION,
        "python": platform.python_version(),
        "abi": sysconfig.get_config_var("SOABI") or sys.implementation.cache_tag,
        "platform": sys.platform,
        "machine": platform.machine().lower(),
    }


class Wheel(Contract):
    name: Literal[
        "tivelo-data",
        "tivelo-backtest",
        "tivelo-contracts",
        "tivelo-market-cn",
        "tivelo-extensions",
    ]
    version: Key
    filename: str = Field(max_length=180)
    sha256: Digest

    @model_validator(mode="after")
    def pure_wheel(self):
        if "/" in self.filename or "\\" in self.filename:
            raise ValueError("发行文件名、版本或平台标签不匹配")
        prefix = f"{self.name.replace('-', '_')}-{self.version}-"
        name, version, build, wheel_tags = parse_wheel_filename(self.filename)
        if name != self.name or str(version) != self.version or not self.filename.startswith(prefix):
            raise ValueError("发行文件名、版本或平台标签不匹配")
        if self.name not in _NATIVE_DISTRIBUTIONS:
            expected = f"{prefix}py3-none-any.whl"
            if self.filename != expected or build:
                raise ValueError("发行文件名、版本或平台标签不匹配")
        elif wheel_tags.isdisjoint(sys_tags()):
            raise ValueError("发行文件名、版本或平台标签不匹配")
        return self


class CompatibilityLock(Contract):
    format: Literal["tivelo-desktop-combination-v1"]
    workbench: Key
    runtime: dict[str, str]
    contracts_api: int = Field(strict=True)
    extension_api: Literal[1]
    research: Literal["tivelo-backtest"]
    extension_kinds: tuple[Literal["price_view", "dataset_provider"], ...]
    dependency_lock_sha256: Digest
    dependencies: dict[str, str]
    engine_requirements: dict[str, str]
    wheels: tuple[Wheel, ...]

    @model_validator(mode="after")
    def supported(self):
        if sorted(w.name for w in self.wheels) != sorted(DISTRIBUTIONS):
            raise ValueError("桌面组合缺少发行组件或重复声明组件")
        if self.contracts_api != API_MAJOR or self.runtime != target():
            raise ValueError("桌面组合与当前运行环境不匹配")
        if set(self.engine_requirements) != set(ENGINES):
            raise ValueError("发行清单缺少宿主的引擎兼容范围")
        if set(self.extension_kinds) != {"price_view", "dataset_provider"}:
            raise ValueError("扩展契约不匹配")
        return self


def load_bundle(folder):
    raw = read_limited(folder / "compatibility-lock.json", 128 * 1024)
    lock = CompatibilityLock.model_validate(parse_json(raw.decode("utf-8")))
    return digest(raw), lock


def wheel_files(wheel: Wheel, data: bytes):
    if digest(data) != wheel.sha256:
        raise ValueError("引擎 wheel 摘要不匹配")
    native = wheel.name in _NATIVE_DISTRIBUTIONS
    files = read_archive(
        data,
        _NATIVE_WHEEL_SUFFIXES if native else _PURE_WHEEL_SUFFIXES,
        "引擎 wheel 文件类型不受支持",
    )
    namespace = wheel.name.replace("-", "_")
    dist_info = f"{namespace}-{wheel.version}.dist-info"
    directories = {}
    for key in files:
        path = PurePosixPath(key)
        if len(path.parts) < 2 or path.parts[0] not in (namespace, dist_info):
            raise ValueError("引擎 wheel 超出组件目录")
        for directory in path.parents:
            spelling = directory.as_posix()
            if directories.setdefault(spelling.casefold(), spelling) != spelling:
                raise ValueError("引擎 wheel 目录大小写冲突")
    try:
        meta = BytesParser().parsebytes(files[f"{dist_info}/METADATA"])
        tags = BytesParser().parsebytes(files[f"{dist_info}/WHEEL"])
        _, _, _, filename_tags = parse_wheel_filename(wheel.filename)
        declared_tags = tags.get_all("Tag") or []
        valid_tags = (
            tags["Root-Is-Purelib"] in ("true", "false")
            and set(declared_tags) == {str(tag) for tag in filename_tags}
            and not filename_tags.isdisjoint(sys_tags())
            if native
            else tags["Root-Is-Purelib"] == "true" and declared_tags == ["py3-none-any"]
        )
        if (
            meta["Name"] != wheel.name
            or Version(meta["Version"]) != Version(wheel.version)
            or not valid_tags
            or f"{dist_info}/RECORD" not in files
            or f"{namespace}/__init__.py" not in files
        ):
            raise ValueError("引擎 wheel 元数据与发行清单不匹配")
    except (KeyError, TypeError) as exc:
        raise ValueError("引擎 wheel 缺少必要元数据") from exc
    return files


def _redirected(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or (
        os.name == "nt" and info.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    )


def _version_state(
    tree: Path, files: dict[str, bytes]
) -> Literal["ready", "missing", "unreadable"]:
    try:
        root = tree.lstat()
    except FileNotFoundError:
        return "missing"
    except PermissionError:
        return "unreadable"
    if _redirected(root) or not stat.S_ISDIR(root.st_mode):
        raise ValueError("引擎版本路径无效")

    seen = set()
    expected_dirs = {str(parent) for key in files for parent in PurePosixPath(key).parents}
    unreadable = False

    def scan_error(error: OSError) -> None:
        nonlocal unreadable
        if not isinstance(error, (FileNotFoundError, PermissionError)):
            raise error
        unreadable = True

    for directory, subdirs, names in os.walk(tree, onerror=scan_error):
        parent = Path(directory)
        for name in (*subdirs, *names):
            path = parent / name
            key = path.relative_to(tree).as_posix()
            is_directory = name in subdirs
            try:
                info = path.lstat()
                if is_directory:
                    if (
                        key not in expected_dirs
                        or _redirected(info)
                        or not stat.S_ISDIR(info.st_mode)
                    ):
                        raise ValueError("引擎版本目录含未声明路径")
                    continue
                if (
                    key not in files
                    or _redirected(info)
                    or not stat.S_ISREG(info.st_mode)
                    or read_limited(path) != files[key]
                ):
                    raise ValueError("引擎版本目录内容发生变化")
                seen.add(key)
            except (FileNotFoundError, PermissionError):
                unreadable = True
                if is_directory:
                    subdirs.remove(name)
    if unreadable:
        return "unreadable"
    return "ready" if seen == files.keys() else "missing"


def _rebuild_version(tree: Path, files: dict[str, bytes], *, keep_unreadable: bool) -> None:
    staging = Path(tempfile.mkdtemp(prefix=".unpack-", dir=tree.parent))
    candidate, previous = staging / "tree", staging / "previous"
    published = False
    try:
        for name, content in files.items():
            destination = candidate / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(content)
        if _version_state(candidate, files) != "ready":
            raise ValueError("新解压的引擎版本目录不完整或不可读取")

        if tree.exists():
            tree.rename(previous)
        try:
            candidate.rename(tree)
            if _version_state(tree, files) != "ready":
                raise ValueError("重建后的引擎版本目录不完整或不可读取")
            published = True
        except BaseException:
            if not candidate.exists() and os.path.lexists(tree):
                tree.rename(candidate)
            if previous.exists():
                previous.rename(tree)
            raise
    finally:
        # Preserve the old copy if it could not be inspected or rollback itself failed.
        if previous.exists() and (keep_unreadable or not published):
            logger.warning("已保留原引擎版本目录：%s", previous)
        else:
            shutil.rmtree(staging, ignore_errors=True)


def version_tree(store: Path, wheel: Wheel, data: bytes) -> Path:
    """Mount verified wheel contents, rebuilding only the affected cache on demand."""
    files = wheel_files(wheel, data)
    versions = store / "versions"
    for directory in (store, versions):
        directory.mkdir(parents=True, exist_ok=True)
        if _redirected(directory.lstat()):
            raise ValueError("引擎版本目录不能是符号链接或重解析点")
    tree = versions / wheel.sha256

    # The lifetime lease on combinations.sqlite3 is already held by startup. Use
    # a separate short lock so no verifier has an open Windows handle during a swap.
    lock = store / ".version-cache.sqlite3"
    if os.path.lexists(lock) and (_redirected(lock.lstat()) or not lock.is_file()):
        raise ValueError("引擎版本目录锁路径无效")
    try:
        connection = sqlite3.connect(lock, timeout=30)
    except sqlite3.OperationalError:
        # A complete cache from an older, now read-only installation is still usable.
        if _version_state(tree, files) == "ready":
            return tree
        raise
    with closing(connection) as db:
        db.execute("BEGIN")
        db.execute("SELECT count(*) FROM sqlite_schema").fetchone()
        if _version_state(tree, files) == "ready":
            return tree
        db.rollback()
        db.execute("BEGIN EXCLUSIVE")
        state = _version_state(tree, files)
        if state != "ready":
            _rebuild_version(tree, files, keep_unreadable=state == "unreadable")
    return tree
