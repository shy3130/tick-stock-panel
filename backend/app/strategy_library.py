"""Optional, operator-installed local strategies. No executable paths from imports or API data."""

from __future__ import annotations

import hashlib
import importlib
import json
import logging
import os
import sys
from functools import lru_cache
from pathlib import Path

_APP = Path(__file__).resolve().parent
_PROJECT = _APP.parents[1]


def library_config(project: Path = _PROJECT) -> Path:
    key = hashlib.sha256(os.fsencode(project.resolve())).hexdigest()
    return Path.home() / ".config" / "tick-stock-panel" / "libraries" / (key + ".json")


def _trusted(path: Path) -> None:
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("本地策略库需要绝对路径且不能使用链接")
    if os.name == "posix":
        info = path.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError("本地策略库只能由当前用户维护")


@lru_cache(maxsize=1)
def library_root() -> Path | None:
    if getattr(sys, "frozen", False):
        return None
    config = library_config()
    try:
        value = os.environ.get("TSP_STRATEGY_LIBRARY")
        if value is None:
            if not config.exists():
                return None
            _trusted(config.parent)
            _trusted(config)
            value = json.loads(config.read_text(encoding="utf-8"))["root"]
        if value == "":
            return None
        root = Path(value)
        _trusted(root)
        if root.is_relative_to(_PROJECT) or _PROJECT.is_relative_to(root):
            raise ValueError("本地策略库必须在项目目录之外")
        for path in (root / "data/strategies/custom", root / "backend/app/custom"):
            _trusted(path)
            if not path.is_dir():
                raise ValueError("本地策略库目录无效")
            for child in path.rglob("*"):
                if child.is_symlink():
                    raise ValueError("本地策略库不能包含链接")
                if child.is_dir() or child.suffix == ".py":
                    _trusted(child)
        return root
    except (OSError, TypeError, KeyError, ValueError) as exc:
        logging.getLogger(__name__).error("本地策略库未启用 (%s)", type(exc).__name__)
        return None


def strategy_dirs(data_dir: Path) -> list[Path]:
    dirs = [_APP / "strategy/research"]
    dirs.extend(data_dir / "strategies" / source for source in ("custom", "ai", "composite"))
    root = library_root()
    if root:
        dirs.append(root / "data/strategies/custom")
    return dirs


def is_local(path: Path | None) -> bool:
    root = library_root()
    return root is not None and path is not None and Path(path).resolve().is_relative_to(root)


@lru_cache(maxsize=1)
def provider():
    """Load only a fixed module from the trusted custom package, never a strategy-provided name."""
    root = library_root()
    if not root:
        return None
    path = root / "backend/app/custom/_strategy_provider.py"
    if not path.is_file():
        return None
    module = importlib.import_module("app.custom._strategy_provider")
    if Path(module.__file__).resolve() != path:
        raise ValueError("本地策略接口冲突")
    return module


def adapter(strategy):
    if not is_local(getattr(strategy, "file_path", None)):
        return None
    return provider()


def required_adapter(strategy):
    api = adapter(strategy)
    if api is None:
        raise ValueError("当前策略未安装对应的执行扩展")
    return api


def display_options(strategy) -> dict:
    api = adapter(strategy)
    return api.display_options(strategy.meta) if api else {}
