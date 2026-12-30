"""data-hub 进程内调用 — 免起 :3022 独立服务。

平台后端可以直接 import data-hub 的 ``server.py`` (FastAPI app), 因此按路由路径
解析端点函数并同步调用即可, 不需要 HTTP 那一跳、也不需要单独起一个进程。
返回结构与 HTTP 层完全一致: ``{data, error, meta{source, dual_ok, cached, ts}}``。

本地加载失败时 (打包/容器里没有 data-hub 源码) ``call()`` 返回 ``None``,
调用方退回 ``settings.data_hub_url`` 的 HTTP 转发, 语义不变。
"""
from __future__ import annotations

import asyncio
import importlib.util
import inspect
import os
import sys
import threading
from pathlib import Path
from typing import Any

_HUB_ENV = "DATA_HUB_DIR"  # 显式指定 data-hub 目录 (默认: 仓库同级兄弟目录 ../data-hub)

_routes: dict[str, tuple[Any, inspect.Signature]] | None = None
_load_attempted = False


def _candidate_dirs() -> list[Path]:
    out: list[Path] = []
    env = os.environ.get(_HUB_ENV)
    if env:
        out.append(Path(env))
    # backend/app/services/data_hub_local.py → 仓库根 → 同级兄弟目录 data-hub
    repo_root = Path(__file__).resolve().parents[3]
    out.append(repo_root.parent / "data-hub")
    out.append(repo_root / "data-hub")
    return out


def _load() -> dict[str, tuple[Any, inspect.Signature]] | None:
    """首次调用时把 data-hub/server.py 加载进来, 建「路径 → 端点函数」表。"""
    global _routes, _load_attempted
    if _load_attempted:
        return _routes
    _load_attempted = True
    for base in _candidate_dirs():
        server_py = base / "server.py"
        if not server_py.is_file():
            continue
        try:
            src = str(base / "src")
            if src not in sys.path:
                sys.path.insert(0, src)
            spec = importlib.util.spec_from_file_location("data_hub_server", server_py)
            if spec is None or spec.loader is None:
                continue
            mod = importlib.util.module_from_spec(spec)
            sys.modules.setdefault("data_hub_server", mod)
            spec.loader.exec_module(mod)
            routes: dict[str, tuple[Any, inspect.Signature]] = {}
            for route in getattr(mod, "app").routes:
                path = getattr(route, "path", None)
                endpoint = getattr(route, "endpoint", None)
                if path and endpoint is not None:
                    routes[path] = (endpoint, inspect.signature(endpoint))
            if routes:
                _routes = routes
                return _routes
        except Exception:  # noqa: BLE001 — 加载失败就退回 HTTP 转发
            continue
    return None


def _run_coro(coro):
    """在线程里跑协程; 万一调用方线程已有事件循环, 另起线程执行。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    box: dict[str, Any] = {}

    def _target() -> None:
        try:
            box["value"] = asyncio.run(coro)
        except BaseException as e:  # noqa: BLE001
            box["error"] = e

    t = threading.Thread(target=_target, daemon=True)
    t.start()
    t.join()
    if "error" in box:
        raise box["error"]
    return box.get("value")


def available() -> bool:
    """data-hub 源码是否可进程内加载。"""
    return _load() is not None


def call(path: str, params: dict[str, Any] | None = None) -> dict | None:
    """按 data-hub 路由路径调用端点函数。

    返回 ``None`` 表示本地 data-hub 不可用 (调用方回退 HTTP), 否则返回
    ``{data, error, meta}`` 且任何异常都折叠成空数据 + error, 不抛 5xx。
    """
    routes = _load()
    if not routes:
        return None
    hit = routes.get(path)
    if hit is None:
        return None
    endpoint, sig = hit

    kwargs: dict[str, Any] = {}
    for key, value in (params or {}).items():
        if value is None:
            continue
        param = sig.parameters.get(key)
        if param is None:
            continue  # 端点不认的参数直接丢弃 (等价于 HTTP 侧 query 多余参数被忽略)
        ann = str(param.annotation)
        if "bool" in ann:
            kwargs[key] = str(value).strip().lower() not in ("0", "false", "no", "off", "")
        elif "int" in ann:
            try:
                kwargs[key] = int(value)
            except (TypeError, ValueError):
                continue  # 非法整数忽略, 用端点默认值
        else:
            kwargs[key] = value

    try:
        res = endpoint(**kwargs)
        if inspect.isawaitable(res):
            res = _run_coro(res)
    except Exception as e:  # noqa: BLE001 — 同 HTTP 层语义: 折叠成空数据 + error
        return {"data": [], "error": f"data-hub 本地调用失败: {type(e).__name__}: {e}", "meta": None}
    if isinstance(res, dict) and "data" in res:
        return res
    return {"data": [], "error": "data-hub 返回结构异常", "meta": None}
