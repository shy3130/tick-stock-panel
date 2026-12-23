"""文件系统小工具 — 原子写等。

历史遗留: json_report_store / strategy_cache / kline_sync 等模块里各有一份内联的
同款原子写。新代码统一用本模块的 atomic_write_text, 一处实现一处维护。
"""
from __future__ import annotations

import errno
import os
import shutil
import time
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING

_WIN_TRANSIENT_REPLACE_ERRS = frozenset({5, 32})
_WIN_REPLACE_BACKOFFS = (0.02, 0.05, 0.1, 0.2, 0.4)

_UNSUPPORTED_LINK_ERRNOS = frozenset(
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

if TYPE_CHECKING:  # 只做类型标注; JSON 原子写的调用方 (preferences/secrets) 不必加载 polars
    import polars as pl


def replace_file_with_retry(src: Path, dst: Path) -> None:
    """``os.replace`` with brief Windows retry for transient Defender/indexer locks."""
    if os.name != "nt":
        os.replace(src, dst)
        return
    for delay in (*_WIN_REPLACE_BACKOFFS, None):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            winerr = getattr(exc, "winerror", None)
            if delay is None or (winerr is not None and winerr not in _WIN_TRANSIENT_REPLACE_ERRS):
                raise
            time.sleep(delay)


def atomic_write_text(path: Path, text: str, *, mode: int | None = None, durable: bool = False) -> None:
    """临时文件 + os.replace 原子替换, 避免读侧读到半截 JSON。

    `mode` 在替换*之前*打到临时文件上。凭证类文件如果先落盘再 chmod, 中间有一段
    以默认权限存在的窗口; 先改临时文件就没有这个窗口。Windows 上 chmod 只影响
    只读位, 失败不该让写入失败, 所以吞掉 OSError, 与原调用处的处理一致。
    `durable=True` 先同步临时文件，再替换；POSIX 下同时同步父目录。
    同步失败上抛，替换后的完整文件可能仍存在，调用方应核对提交标记。
    """
    tmp = path.with_suffix(path.suffix + ".tmp")
    if durable:
        with tmp.open("w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
    else:
        tmp.write_text(text, encoding="utf-8")
    if mode is not None and os.name != "nt":
        with suppress(OSError):
            os.chmod(tmp, mode)
    replace_file_with_retry(tmp, path)
    if durable and os.name != "nt":
        descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def atomic_write_parquet(df: pl.DataFrame, path: Path) -> None:
    """parquet 版原子写: 先写 `<name>.tmp` 再替换, 与 repository / kline_sync 的
    `_atomic_write_parquet` 同语义。

    直接 `df.write_parquet(path)` 在进程被 kill (dev.sh 清端口用 kill -9)、断电或
    磁盘写满时会留下半截文件, 之后读侧 `read_parquet` / `scan_parquet` 整条报错。
    `.tmp` 后缀不匹配 `*.parquet` glob, 不会被视图误读。Windows 下目标正被并发读取时
    由 `replace_with_retry` 短退避穿过。
    """
    from app.repository import replace_with_retry  # 惰性导入, 避免模块级环

    tmp = path.with_name(path.name + ".tmp")
    df.write_parquet(tmp)
    replace_with_retry(tmp, path)


def link_or_create_exclusive(src: Path, dest: Path, *, mode: int | None = None) -> bool:
    """Publish ``src`` to ``dest`` without ever overwriting an existing file.

    Uses ``os.link`` on POSIX (and ``Path.rename`` on Windows where rename fails if
    ``dest`` exists). When the target filesystem does not support hard links
    (e.g. exFAT / FAT32 external drives), falls back to ``O_CREAT | O_EXCL`` copy
    so the exact non-overwriting guarantee is preserved across filesystems.

    Returns ``True`` when published by this call, ``False`` if ``dest`` already exists.
    """
    if os.name == "nt":
        try:
            src.rename(dest)
            return True
        except FileExistsError:
            return False

    try:
        os.link(src, dest)
        return True
    except FileExistsError:
        return False
    except OSError as exc:
        if exc.errno not in _UNSUPPORTED_LINK_ERRNOS:
            raise

    open_mode = mode if mode is not None else 0o644
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(dest, flags, open_mode)
    except FileExistsError:
        return False
    try:
        with os.fdopen(fd, "wb") as out, src.open("rb") as incoming:
            shutil.copyfileobj(incoming, out)
            out.flush()
            os.fsync(out.fileno())
        if mode is not None:
            with suppress(OSError):
                os.chmod(dest, mode)
        return True
    except BaseException:
        with suppress(OSError):
            dest.unlink(missing_ok=True)
        raise
