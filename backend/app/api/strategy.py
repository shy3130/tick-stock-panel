"""策略 API 路由 — HTTP 请求 → 调用策略模块 → 返回响应。

只做胶水，不含业务逻辑。
"""
from __future__ import annotations

import ast
import contextlib
import json
import logging
import math
import re
from dataclasses import asdict
from datetime import date
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.api.auth import require_management
from app.backtest.minute_trigger import MINUTE_EXIT_TRIGGER_SIGNALS
from app.services import strategy_pool
from app.services.ndjson_heartbeat import with_heartbeat
from app.strategy import config as strategy_config
from app.strategy.ai_generator import (
    AIStrategyGenerator,
    _strategy_execution_backend,
    find_meta_assignment,
)
from app.strategy.engine import StrategyDef, StrategyEngine
from app.strategy.monitor import StrategyMonitorService
from app.strategy.prompt_builder import build_step1, build_step2
from app.strategy.scoring import (
    SCORING_DIRECTIONS,
    effective_scoring,
    effective_scoring_directions,
)

router = APIRouter(prefix="/api/strategies", tags=["strategies"])
_MANAGE = [Depends(require_management)]
logger = logging.getLogger(__name__)

# ── Helpers ──────────────────────────────────────────────────────────


def _get_engine(request: Request) -> StrategyEngine:
    engine = getattr(request.app.state, "strategy_engine", None)
    if not engine:
        raise HTTPException(status_code=503, detail="策略引擎未初始化")
    return engine


def _get_public_strategy(engine: StrategyEngine, strategy_id: str) -> StrategyDef:
    try:
        strategy = engine.get(strategy_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if strategy.meta.get("research_only"):
        raise HTTPException(status_code=404, detail=f"unknown strategy: {strategy_id}")
    return strategy


def _get_monitor(request: Request) -> StrategyMonitorService:
    mon = getattr(request.app.state, "strategy_monitor", None)
    if not mon:
        raise HTTPException(status_code=503, detail="策略监控未初始化")
    return mon


def _data_dir(request: Request) -> Path:
    return request.app.state.repo.store.data_dir


def _invalidate_strategy_runtime(request: Request) -> None:
    from app.services import strategy_cache

    strategy_cache.clear_cache(_data_dir(request))
    monitor_engine = getattr(request.app.state, "monitor_engine", None)
    if monitor_engine is not None:
        monitor_engine.invalidate_strategy_state()
    # 策略删除/失效 → 清掉指向它的模拟盘合成评估规则
    from app.strategy import paper_watch

    paper_watch.sync_from_state(request.app.state, _data_dir(request))


def _missing_custom_signals(data_dir: Path, required_features) -> list[str]:
    """required_features 中 csg_ 列对应信号未定义的部分 (保存策略前校验)。

    自定义信号列 (csg_ 前缀) 只有在 data/user_data/custom_signals/*.json
    有对应定义时才会被注入; 引用不存在的信号运行必报缺列错, 保存时早失败。
    """
    from app.strategy import custom_signals

    defined = {s.get("id") for s in custom_signals.load_all(data_dir)}
    return [
        name for name in (required_features or ())
        if isinstance(name, str) and name.startswith(custom_signals.PREFIX)
        and name[len(custom_signals.PREFIX):] not in defined
    ]


def _cleanup_deleted_strategy(request: Request, strategy_id: str) -> list[str]:
    """尽力清理删除后的派生状态, 清理失败不应把已成功的源文件删除变成 500。"""
    from app.services import preferences
    from app.strategy import monitor_rules

    data_dir = _data_dir(request)
    warnings: list[str] = []

    try:
        strategy_config.delete_override(data_dir, strategy_id)
    except Exception as e:
        warnings.append(f"覆盖配置清理失败: {e}")

    try:
        _invalidate_strategy_runtime(request)
    except Exception as e:
        warnings.append(f"运行缓存清理失败: {e}")

    try:
        monitored_ids = preferences.get_strategy_monitor_ids()
        if strategy_id in monitored_ids:
            preferences.set_realtime_monitor_config({
                "strategy_monitor_ids": [sid for sid in monitored_ids if sid != strategy_id],
            })
    except Exception as e:
        warnings.append(f"监控偏好清理失败: {e}")

    try:
        rules_changed = False
        for rule in monitor_rules.load_all(data_dir):
            if (
                rule.get("type") == "strategy"
                and rule.get("strategy_id") == strategy_id
                and rule.get("enabled", True)
            ):
                rule = dict(rule)
                rule["enabled"] = False
                monitor_rules.save_one(data_dir, rule)
                rules_changed = True

        monitor_engine = getattr(request.app.state, "monitor_engine", None)
        if rules_changed and monitor_engine is not None:
            monitor_engine.set_rules(monitor_rules.load_all(data_dir))
    except Exception as e:
        warnings.append(f"关联监控清理失败: {e}")

    for warning in warnings:
        logger.warning("delete strategy %s: %s", strategy_id, warning)
    return warnings


def _safe(result_dict: dict) -> dict:
    rows = result_dict.get("rows", [])
    for r in rows:
        for k, v in list(r.items()):
            if isinstance(v, float) and not math.isfinite(v):
                r[k] = None
    return result_dict


def _child_meta(engine: StrategyEngine | None, child_id: str) -> dict:
    """查询子策略的可读名称与来源; engine 缺失或子策略不存在时回退为 id/unknown。"""
    if engine is None:
        return {"name": child_id, "source": "unknown"}
    try:
        child = engine.get(child_id)
    except ValueError:
        return {"name": child_id, "source": "unknown"}
    return {"name": str(child.meta.get("name") or child_id), "source": child.source}


def _strategy_detail(
    s: StrategyDef,
    overrides: dict | None = None,
    engine: StrategyEngine | None = None,
) -> dict:
    """策略详情（含用户覆盖）"""
    bf = {**s.basic_filter}
    scoring = effective_scoring(s.meta.get("scoring"), overrides)
    scoring_directions = effective_scoring_directions(overrides)
    params_defaults = {p["id"]: p["default"] for p in s.meta.get("params", [])}
    max_hold_days = (overrides or {}).get("max_hold_days", s.max_hold_days)
    if max_hold_days is None and s.meta.get("minute_entry") == "next_minute_limit":
        max_hold_days = s.max_hold_days

    if overrides:
        if overrides.get("basic_filter"):
            bf.update(overrides["basic_filter"])
        # 用户保存的参数覆盖默认值: 合并进 params_defaults, 前端据此回显
        if overrides.get("params"):
            params_defaults.update(overrides["params"])

    # 名称/描述可被用户覆盖
    name = overrides.get("name", s.meta.get("name", "")) if overrides else s.meta.get("name", "")
    description = overrides.get("description", s.meta.get("description", "")) if overrides else s.meta.get("description", "")

    from app.strategy_library import display_options

    return {
        **display_options(s),
        "id": s.meta["id"],
        "name": name or s.meta.get("name", ""),
        "description": description or s.meta.get("description", ""),
        "tags": s.meta.get("tags", []),
        "source": s.source,
        "research_only": s.meta.get("research_only", False),
        "execution_backend": s.execution_backend,
        **({
            "etf_orders": (overrides or {}).get("etf_orders", s.meta.get("etf_orders", {})),
            "etf_exit_time": (overrides or {}).get("etf_exit_time", "14:50"),
        } if s.execution_backend == "minute_filter" and "etf" in s.meta.get("asset_types", []) else {}),
        **({
            "minute_entry": "next_minute_limit",
            "minute_position_limit": s.meta.get("minute_position_limit"),
            **({"minute_exit": s.meta["minute_exit"]} if s.meta.get("minute_exit") else {}),
            "exit_on_entry_seal": bool(s.meta.get("exit_on_entry_seal")),
        } if s.meta.get("minute_entry") == "next_minute_limit" else {}),
        **({"entry_execution": "post_auction"} if s.meta.get("entry_execution") == "post_auction" else {}),
        "asset_types": s.meta.get("asset_types", ["stock"]),
        "timeframes": s.meta.get("timeframes", ["1d"]),
        "version": s.meta.get("version", "1.0.0"),
        "basic_filter": bf,
        "params": s.meta.get("params", []),
        "params_defaults": params_defaults,
        "scoring": scoring,
        "scoring_directions": {
            name: direction
            for name, direction in scoring_directions.items()
            if name in scoring
        },
        "entry_signals": overrides.get("entry_signals", s.entry_signals) if overrides else s.entry_signals,
        "exit_signals": overrides.get("exit_signals", s.exit_signals) if overrides else s.exit_signals,
        # 叠加条件 (每策略 overlay 硬过滤); 无覆盖时空列表
        "overlay_filter": (overrides.get("overlay_filter") if overrides else None) or [],
        "minute_exit_trigger_supported_signals": sorted(MINUTE_EXIT_TRIGGER_SIGNALS),
        "stop_loss": overrides.get("stop_loss", s.stop_loss) if overrides else s.stop_loss,
        # 风控字段与 stop_loss 同口径: 用户保存的 override 优先, 否则回退策略定义值。
        # 否则策略设置里保存的止盈/移动止损不会回显, 回测页也无法继承。
        "take_profit": overrides.get("take_profit", getattr(s, "take_profit", None)) if overrides else getattr(s, "take_profit", None),
        "hold_limit_up": bool(overrides.get("hold_limit_up", getattr(s, "hold_limit_up", False))) if overrides else bool(getattr(s, "hold_limit_up", False)),
        "take_profit_mode": (overrides.get("take_profit_mode", getattr(s, "take_profit_mode", "intraday")) if overrides else getattr(s, "take_profit_mode", "intraday")) or "intraday",
        "trailing_stop": overrides.get("trailing_stop", getattr(s, "trailing_stop", None)) if overrides else getattr(s, "trailing_stop", None),
        "trailing_take_profit_activate": overrides.get("trailing_take_profit_activate", getattr(s, "trailing_take_profit_activate", None)) if overrides else getattr(s, "trailing_take_profit_activate", None),
        "trailing_take_profit_drawdown": overrides.get("trailing_take_profit_drawdown", getattr(s, "trailing_take_profit_drawdown", None)) if overrides else getattr(s, "trailing_take_profit_drawdown", None),
        "max_hold_days": max_hold_days,
        "order_by": s.meta.get("order_by", "score"),
        "descending": s.meta.get("descending", True),
        "limit": s.meta.get("limit", 30),
        "display_limit": overrides.get("display_limit") if overrides and "display_limit" in overrides else None,
        # 叠加策略: 子策略列表与权重(供前端展示)。override.children 可覆盖 META 固化值。
        "composite_children": (
            [
                {
                    "id": c["strategy_id"],
                    **_child_meta(engine, c["strategy_id"]),
                    "weight": c.get("weight", 1.0),
                }
                for c in (overrides.get("children") if overrides and isinstance(overrides.get("children"), list) else s.meta.get("children", []))
            ]
            if s.execution_backend == "composite"
            else None
        ),
    }


# ── Request Models ───────────────────────────────────────────────────


class RunRequest(BaseModel):
    strategy_id: str
    as_of: date | None = None
    pool: list[str] | None = None
    params: dict | None = None
    asset_type: str = "stock"
    timeframe: str = "1d"


class RunAllRequest(BaseModel):
    as_of: date | None = None
    asset_type: str = "stock"
    timeframe: str = "1d"


class SaveConfigRequest(BaseModel):
    strategy_id: str
    overrides: dict


class AIGenerateRequest(BaseModel):
    prompt: str


class AIIterateRequest(BaseModel):
    """AI 迭代请求 — 与 BuildRequest step1 同构, 复用 build_step1 拼 prompt"""
    name: str = ""
    description: str = ""
    direction: str = "long"
    rules: str = ""
    execution_backend: Literal["polars_expr", "matrix_native", "minute_filter"] = "polars_expr"
    max_rounds: int = Field(default=4, ge=1, le=10)


class AISaveRequest(BaseModel):
    code: str
    strategy_id: str
    name: str = ""
    description: str = ""


class StrategyCodeValidateRequest(BaseModel):
    code: str
    strategy_id: str = ""
    name: str = ""
    description: str = ""


class StrategyCodeSaveRequest(BaseModel):
    code: str
    strategy_id: str
    target_source: Literal["ai", "custom"] = "custom"
    mode: Literal["create", "update"] = "create"
    name: str = ""
    description: str = ""


class CompositeChildItem(BaseModel):
    strategy_id: str
    weight: float = 1.0


class StrategyCompositeSaveRequest(BaseModel):
    strategy_id: str
    name: str = ""
    description: str = ""
    children: list[CompositeChildItem]
    merge_mode: Literal["union", "intersect"] = "union"
    min_confirm: int = 0
    mode: Literal["create", "update"] = "create"


class MonitorStartRequest(BaseModel):
    strategy_id: str


# ── 列表 / 详情 ─────────────────────────────────────────────────────


@router.get("")
def list_strategies(
    request: Request,
    asset_type: str | None = None,
    timeframe: str | None = None,
    include_research: bool = False,
):
    engine = _get_engine(request)
    data_dir = _data_dir(request)
    all_overrides = strategy_config.list_overrides(data_dir)
    library = strategy_pool.library_metadata(data_dir)

    result = []
    # include_research=True 时返回 research_only 草稿(供前端「草稿」分区展示/发布)。
    # 默认 False 保持既有行为: 草稿不进公开列表。
    for meta in engine.list_strategies(include_research=include_research):
        if meta.get("research_only") and not include_research:
            continue
        if asset_type and asset_type not in meta.get("asset_types", ["stock"]):
            continue
        if timeframe and timeframe not in meta.get("timeframes", ["1d"]):
            continue
        sid = meta["id"]
        s = engine.get(sid)
        overrides = all_overrides.get(sid)
        result.append({**_strategy_detail(s, overrides, engine), "library": library.get(sid)})
    payload: dict = {"strategies": result, "load_errors": engine.load_errors()}
    # 去内置化一次性迁移摘要 (启动时执行过才有): 前端提示一次后本地记忆
    migration = getattr(request.app.state, "legacy_migration", None)
    if migration:
        payload["legacy_migration"] = migration
    return payload


@router.get("/{strategy_id}")
def get_strategy(strategy_id: str, request: Request):
    engine = _get_engine(request)
    s = _get_public_strategy(engine, strategy_id)
    overrides = strategy_config.load_override(_data_dir(request), strategy_id)
    library = strategy_pool.library_metadata(_data_dir(request))
    return {**_strategy_detail(s, overrides or None, engine), "library": library.get(strategy_id)}


# ── 执行策略 ─────────────────────────────────────────────────────────


@router.post("/run")
def run_strategy(req: RunRequest, request: Request):
    engine = _get_engine(request)
    _get_public_strategy(engine, req.strategy_id)
    data_dir = _data_dir(request)

    # 读取用户覆盖配置
    overrides = strategy_config.load_override(data_dir, req.strategy_id)
    params = req.params or {}
    # 合并用户保存的策略参数
    if overrides.get("params"):
        merged = dict(overrides["params"])
        merged.update(params)  # 请求里的优先
        params = merged

    # 确定日期
    as_of = req.as_of
    if not as_of:
        from app.services.screener import ScreenerService
        svc = ScreenerService(request.app.state.repo, asset_type=req.asset_type)
        as_of = svc.latest_date()
    if not as_of:
        raise HTTPException(status_code=400, detail="无可用数据日期")

    try:
        from app.services.screener import ScreenerService
        svc = ScreenerService(request.app.state.repo, asset_type=req.asset_type)
        context = svc.build_strategy_context(
            engine,
            as_of,
            [req.strategy_id],
            timeframe=req.timeframe,
            params_map={req.strategy_id: params},
            overrides_map={req.strategy_id: overrides or {}},
        )
        result = engine.run(
            req.strategy_id,
            context,
            pool=req.pool,
            params=params,
            overrides=overrides or None,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e

    return _safe(asdict(result))


@router.post("/run-all")
def run_all(req: RunAllRequest, request: Request):
    engine = _get_engine(request)
    data_dir = _data_dir(request)

    as_of = req.as_of
    if not as_of:
        from app.services.screener import ScreenerService
        svc = ScreenerService(request.app.state.repo, asset_type=req.asset_type)
        as_of = svc.latest_date()
    if not as_of:
        return {"as_of": None, "results": {}}

    all_overrides = strategy_config.list_overrides(data_dir)
    strategy_ids = [
        meta["id"]
        for meta in engine.list_strategies()
        if not meta.get("research_only")
        and req.asset_type in meta.get("asset_types", ["stock"])
        and req.timeframe in meta.get("timeframes", ["1d"])
    ]
    from app.services.screener import ScreenerService
    svc = ScreenerService(request.app.state.repo, asset_type=req.asset_type)
    params_map = {
        sid: dict((all_overrides.get(sid) or {}).get("params") or {})
        for sid in strategy_ids
    }
    context = svc.build_strategy_context(
        engine,
        as_of,
        strategy_ids,
        timeframe=req.timeframe,
        params_map=params_map,
        overrides_map={sid: all_overrides.get(sid, {}) for sid in strategy_ids},
    )
    results: dict[str, dict] = {}
    for sid, result in engine.run_all(
        context,
        params_map=params_map,
        overrides_map={sid: all_overrides.get(sid, {}) for sid in strategy_ids},
        strategy_ids=strategy_ids,
    ).items():
        results[sid] = {"total": result.total, "as_of": str(as_of)}

    return {"as_of": str(as_of), "results": results}


# ── 配置持久化 ───────────────────────────────────────────────────────


@router.post("/config")
def save_config(req: SaveConfigRequest, request: Request):
    engine = _get_engine(request)
    strategy = _get_public_strategy(engine, req.strategy_id)
    data_dir = _data_dir(request)

    _validate_scoring_config(req.overrides)
    _validate_change_params(strategy, req.overrides)
    _validate_overlay_filter(strategy, req.overrides)
    # 剥离与策略默认值相同的字段，只保存用户真正修改过的值
    overrides = _strip_defaults(req.strategy_id, req.overrides, engine)

    old = strategy_config.load_override(data_dir, req.strategy_id) or {}
    strategy_config.save_override(data_dir, req.strategy_id, overrides)
    # 叠加条件改变策略结果, 而策略结果缓存键不含 overrides → 变化时必须清,
    # 否则策略页读到旧缓存。仅在实际变化时清, 不波及普通保存。
    if _overlay_changed(old.get("overlay_filter"), overrides.get("overlay_filter")):
        _invalidate_strategy_runtime(request)
    return {"ok": True}


@router.patch("/config")
def patch_config(req: SaveConfigRequest, request: Request):
    engine = _get_engine(request)
    strategy = _get_public_strategy(engine, req.strategy_id)
    data_dir = _data_dir(request)
    overrides = strategy_config.load_override(data_dir, req.strategy_id)
    old_overlay = overrides.get("overlay_filter")
    overrides.update(req.overrides)
    _validate_scoring_config(overrides)
    _validate_change_params(strategy, overrides)
    _validate_overlay_filter(strategy, overrides)
    strategy_config.save_override(
        data_dir,
        req.strategy_id,
        _strip_defaults(req.strategy_id, overrides, engine),
    )
    if _overlay_changed(old_overlay, overrides.get("overlay_filter")):
        _invalidate_strategy_runtime(request)
    return {"ok": True}


def _overlay_changed(old, new) -> bool:
    """叠加条件是否实际变化 (None 与空列表等价为「未配置」)。"""
    def _norm(value) -> list:
        return value if isinstance(value, list) and value else []

    return _norm(old) != _norm(new)


# 叠加条件第一版只支持日线 polars_expr / matrix_native; composite 已有自身
# 的叠加合并语义, minute 帧不带 enriched 列 (ext_*/因子列不可见)。
_OVERLAY_UNSUPPORTED_BACKENDS = frozenset({"composite", "minute_filter"})


def _validate_change_params(strategy, overrides: dict) -> None:
    from app.strategy.field_units import validate_change_params

    values = overrides.get("params")
    if isinstance(values, dict):
        try:
            validate_change_params(strategy.meta, values)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc


def _validate_overlay_filter(strategy, overrides: dict) -> None:
    """叠加条件 (overlay_filter) 保存校验: 条件合法性 + 策略类型支持。

    键缺失或值为 None/空列表时跳过条件校验 (None/[] = 清空叠加条件)。
    """
    conditions = overrides.get("overlay_filter")
    if conditions is None:
        return
    if strategy.execution_backend in _OVERLAY_UNSUPPORTED_BACKENDS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"{strategy.execution_backend} 策略暂不支持叠加条件; "
                "composite 请对子策略单独配置, 分钟策略不支持"
            ),
        )
    from app.strategy import custom_signals

    try:
        custom_signals.validate_overlay_conditions(conditions)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


def _validate_scoring_config(overrides: dict) -> None:
    scoring = overrides.get("scoring")
    if scoring is not None:
        if not isinstance(scoring, dict):
            raise HTTPException(status_code=400, detail="策略权重必须是对象")
        for name, weight in scoring.items():
            if not isinstance(name, str) or not name:
                raise HTTPException(status_code=400, detail="评分因子名称无效")
            if isinstance(weight, bool) or not isinstance(weight, (int, float)) or not math.isfinite(weight) or weight < 0:
                raise HTTPException(status_code=400, detail=f"评分因子 {name} 的权重必须是非负数")
    directions = overrides.get("scoring_directions")
    if directions is not None:
        if not isinstance(directions, dict):
            raise HTTPException(status_code=400, detail="评分方向必须是对象")
        invalid = [name for name, direction in directions.items() if direction not in SCORING_DIRECTIONS]
        if invalid:
            raise HTTPException(status_code=400, detail=f"评分因子 {invalid[0]} 的方向无效")
    if "scoring_replace" in overrides and not isinstance(overrides["scoring_replace"], bool):
        raise HTTPException(status_code=400, detail="scoring_replace 必须是布尔值")
    if overrides.get("hold_limit_up") is not None and not isinstance(overrides["hold_limit_up"], bool):
        raise HTTPException(status_code=400, detail="hold_limit_up 必须是布尔值")
    tp_mode = overrides.get("take_profit_mode")
    if tp_mode is not None and tp_mode not in ("intraday", "close"):
        raise HTTPException(status_code=400, detail="take_profit_mode 仅支持 intraday / close")


def _strip_defaults(strategy_id: str, overrides: dict, engine) -> dict:
    """剥离与策略默认值相同的字段，避免默认值被固化到 override 中。

    核心问题: 前端把策略的默认 basic_filter 全量发回后端保存，
    导致隐含的默认过滤条件 (如 market_cap_min, amount_min) 被写入 override 文件。
    即使前端 UI 不展示这些字段，它们仍会在策略运行时生效。
    """
    s = engine.get(strategy_id)
    result = dict(overrides)

    # 处理 basic_filter: 只保留与策略默认值不同的键
    bf = result.get("basic_filter")
    if bf and isinstance(bf, dict):
        default_bf = s.basic_filter if s else {}
        stripped_bf = {}
        for k, v in bf.items():
            default_val = default_bf.get(k)
            # 保留与默认值不同的键，以及没有默认值的键
            if k not in default_bf or v != default_val:
                stripped_bf[k] = v
        if stripped_bf:
            result["basic_filter"] = stripped_bf
        else:
            del result["basic_filter"]

    return result


@router.delete("/config/{strategy_id}")
def reset_config(strategy_id: str, request: Request):
    _get_public_strategy(_get_engine(request), strategy_id)
    strategy_config.delete_override(_data_dir(request), strategy_id)
    return {"ok": True}


# ── AI 生成 ───────────────────────────────────────────────────────────

class BuildRequest(BaseModel):
    """两步策略构建请求"""
    step: int  # 1 / 2
    # step1 字段
    name: str = ""
    description: str = ""
    direction: str = "long"
    rules: str = ""
    strategy_id: str = ""
    execution_backend: Literal["polars_expr", "matrix_native", "minute_filter"] = "polars_expr"
    # 用户「默认基础参数」(策略页设置): 生成代码的 META.basic_filter 优先采用
    basic_filter: dict[str, Any] | None = None
    # step2 字段
    current_code: str = ""
    instruction: str = ""


def _py_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _find_meta_dict(code: str) -> ast.Dict:
    found = find_meta_assignment(code)
    if found is None:
        raise ValueError("找不到 META 字典")
    return found[1]


def _set_meta_string_field(block: str, field: str, value: str) -> str:
    pattern = re.compile(
        rf"(?m)^(\s*[\"']{re.escape(field)}[\"']\s*:\s*)([\"'])(?:\\.|[^\n\\])*?\2"
    )
    next_block, count = pattern.subn(
        lambda m: f"{m.group(1)}{_py_string(value)}",
        block,
        count=1,
    )
    if count:
        return next_block
    return _insert_meta_field(block, field, _py_string(value))


def _insert_meta_field(block: str, field: str, value_repr: str) -> str:
    """在 META 字典末尾(闭合 `}` 之前)插入一个字段。value_repr 已是 Python 源码。

    闭合 `}` 有两种写法, 两种都要认:
      - 独占一行 (`    }`): 直接插在它前面;
      - 跟在最后一个键的行尾 (`"params": []}`): 必须先把这一行拆成
        「内容,」+「新字段」+「}」, 否则新字段会落出字典之外, 生成非法代码
        (AST 报 unexpected indent)。AI 生成的策略常写这种内联多行形式。
    """
    lines = block.splitlines(keepends=True)
    key_indent = None
    for line in lines:
        m = re.match(r"^(\s*)[\"'][^\"']+[\"']\s*:", line)
        if m:
            key_indent = m.group(1)
            break
    # META = { 所在行的缩进: 拆出闭合 `}` 时用它对齐字典结束位置
    stmt_indent = re.match(r"^(\s*)", lines[0] if lines else "")
    stmt_prefix = stmt_indent.group(1) if stmt_indent else ""
    if key_indent is None:
        key_indent = stmt_prefix + "    "

    # 定位最后一个非空行: 它要么是 `}`, 要么以 `}` 结尾
    last = None
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].strip():
            last = i
            break
    insert_at = len(lines)
    if last is not None:
        body = lines[last].rstrip("\r\n")
        if body.lstrip().startswith("}"):
            insert_at = last
        else:
            brace = body.rfind("}")
            if brace >= 0:
                content = body[:brace].rstrip()
                if content and not content.endswith((",", "{")):
                    content += ","
                lines[last] = content + "\n"
                lines.insert(last + 1, f'{key_indent}"{field}": {value_repr},\n')
                lines.insert(last + 2, f"{stmt_prefix}}}\n")
                return "".join(lines)

    for i in range(insert_at - 1, -1, -1):
        if not lines[i].strip():
            continue
        body = lines[i].rstrip("\r\n")
        if body.rstrip() and not body.rstrip().endswith((",", "{")):
            newline = lines[i][len(body):]
            lines[i] = body.rstrip() + "," + newline
        break
    lines.insert(insert_at, f'{key_indent}"{field}": {value_repr},\n')
    return "".join(lines)


def _set_meta_bool_field(code: str, field: str, value: bool) -> str:
    """设置 META 里的布尔字段(纯文本改写, 不执行代码): 存在则替换, 不存在则追加。"""
    found = find_meta_assignment(code)
    if found is None:
        raise ValueError("找不到 META 字典")
    meta_node = found[1]
    lines = code.splitlines(keepends=True)
    start = meta_node.lineno - 1
    end = meta_node.end_lineno or meta_node.lineno
    block = "".join(lines[start:end])

    value_repr = "True" if value else "False"
    key_pattern = re.compile(
        rf"(?m)^(\s*[\"']{re.escape(field)}[\"']\s*:\s*)(?:True|False|[\"'][^\"'\n]*[\"'])"
    )
    next_block, count = key_pattern.subn(
        lambda m: f"{m.group(1)}{value_repr}",
        block,
        count=1,
    )
    if not count:
        next_block = _insert_meta_field(block, field, value_repr)
    lines[start:end] = next_block.splitlines(keepends=True)
    return "".join(lines)


def _normalize_strategy_meta(code: str, strategy_id: str,
                             name: str | None = None,
                             description: str | None = None) -> str:
    """Force persisted strategy identity to match the caller-owned identity."""
    found = find_meta_assignment(code)
    if found is None:
        raise ValueError("找不到 META 字典")
    target, meta_node = found
    if target.id != "META":
        lines = code.splitlines(keepends=True)
        index = target.lineno - 1
        raw_line = lines[index].encode("utf-8")
        lines[index] = (
            raw_line[:target.col_offset]
            + b"META"
            + raw_line[target.end_col_offset:]
        ).decode("utf-8")
        code = "".join(lines)
        meta_node = _find_meta_dict(code)

    lines = code.splitlines(keepends=True)
    start = meta_node.lineno - 1
    end = meta_node.end_lineno or meta_node.lineno
    block = "".join(lines[start:end])

    fields = {"id": strategy_id}
    if name:
        fields["name"] = name
    if description:
        fields["description"] = description
    for field, value in fields.items():
        block = _set_meta_string_field(block, field, value)

    lines[start:end] = block.splitlines(keepends=True)
    return "".join(lines)


def _normalize_build_result(result: dict, strategy_id: str, name: str = "",
                            description: str = "") -> dict:
    if not result.get("valid") or not strategy_id:
        return result
    try:
        code = _normalize_strategy_meta(
            result.get("code", ""),
            strategy_id,
            name.strip() or None,
            description.strip() or None,
        )
        return {**result, "code": code, "meta": AIStrategyGenerator._extract_meta(code)}
    except Exception as e:
        return {**result, "valid": False, "error": f"规范化 META 失败: {e}"}


def _validate_strategy_id(strategy_id: str) -> str:
    sid = (strategy_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", sid):
        raise ValueError("strategy_id 仅允许字母、数字、下划线、短横线")
    return sid


def _target_dir(data_dir: Path, source: str) -> Path:
    if source not in {"ai", "custom", "composite"}:
        raise ValueError("target_source 必须是 ai、custom 或 composite")
    return data_dir / "strategies" / source


def _prepare_strategy_code(req: StrategyCodeValidateRequest | StrategyCodeSaveRequest) -> dict:
    sid = _validate_strategy_id(req.strategy_id) if req.strategy_id else ""
    code = req.code
    if sid:
        current_meta = AIStrategyGenerator._extract_meta(code)
        needs_normalize = (
            current_meta.get("id") != sid
            or bool(req.name.strip())
            or bool(req.description.strip())
        )
        if needs_normalize:
            code = _normalize_strategy_meta(
                code,
                sid,
                req.name.strip() or None,
                req.description.strip() or None,
            )
    # 安全校验始终执行 (此前 strict 字段可被客户端设 false 绕过, 已移除)
    AIStrategyGenerator._validate_safety(code)
    meta = AIStrategyGenerator._extract_meta(code)
    AIStrategyGenerator._validate_meta_semantics(code, meta)
    return {"code": code, "meta": meta}


def _restore_strategy_file(path: Path, previous_code: str | None) -> None:
    if previous_code is None:
        path.unlink(missing_ok=True)
    else:
        path.write_text(previous_code, encoding="utf-8")


def _save_strategy_code(req: StrategyCodeSaveRequest, request: Request, *, legacy_ai_path: bool = False) -> dict:
    engine = _get_engine(request)
    data_dir = _data_dir(request)
    result = save_strategy_code_core(req, engine, data_dir, legacy_ai_path=legacy_ai_path)
    _invalidate_strategy_runtime(request)
    return result


def save_strategy_code_core(
    req: StrategyCodeSaveRequest,
    engine: StrategyEngine,
    data_dir: Path,
    *,
    legacy_ai_path: bool = False,
) -> dict:
    """策略落盘 + 校验的**唯一**实现 (API 端点与 AI 助手工具共用)。

    校验链: ID 前缀 → 目标目录 → 安全校验与 META 语义 → 写盘 → engine.reload()
    核对能加载且来源正确 → 引用的自定义信号必须已定义。任何一步失败都回滚文件,
    不留下半截状态。调用方负责清缓存 (端点走 _invalidate_strategy_runtime)。
    """
    sid = _validate_strategy_id(req.strategy_id)
    if legacy_ai_path:
        if not (sid.startswith("ai_") or sid.startswith("custom_")):
            raise ValueError("策略 ID 必须以 ai_ 或 custom_ 开头")

    existing: StrategyDef | None = None
    try:
        existing = engine.get(sid)
    except ValueError:
        existing = None

    from app.strategy_library import is_local

    if existing is not None and is_local(existing.file_path):
        raise ValueError("本机策略由外部目录维护，不能在这里修改源码")
    if not legacy_ai_path and req.mode == "create":
        if req.target_source == "ai" and not sid.startswith("ai_"):
            raise ValueError("AI 策略 ID 必须以 ai_ 开头")
        if req.target_source == "custom" and not sid.startswith("custom_"):
            raise ValueError("自定义策略 ID 必须以 custom_ 开头")

    if legacy_ai_path:
        out_dir = _target_dir(data_dir, "ai")
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"{sid}.py"
        expected_source = "ai"
    elif req.mode == "update":
        if existing is None:
            raise ValueError(f"策略 {sid} 不存在")
        path = existing.file_path
        expected_source = existing.source
    else:
        if existing is not None:
            raise ValueError(f"策略 {sid} 已存在，请改用修改模式或换一个策略 ID")
        source_dir = "ai" if legacy_ai_path else req.target_source
        out_dir = _target_dir(data_dir, source_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"{sid}.py"
        expected_source = "ai" if legacy_ai_path else req.target_source

    if path is None:
        raise ValueError("策略源文件不存在")
    path.parent.mkdir(parents=True, exist_ok=True)

    prepared = _prepare_strategy_code(req)

    # AI 新建策略默认草稿态(research_only=True): 不进公开列表、不可运行, 需显式 publish。
    # 仅 create 注入; update 保留既有 research_only, 避免静默取消已发布状态。
    if expected_source == "ai" and (legacy_ai_path or req.mode == "create"):
        prepared["code"] = _set_meta_bool_field(prepared["code"], "research_only", True)
        prepared["meta"] = AIStrategyGenerator._extract_meta(prepared["code"])

    previous_code = path.read_text(encoding="utf-8") if path.exists() else None
    path.write_text(prepared["code"], encoding="utf-8")

    try:
        engine.reload()
        loaded = engine.get(sid)
        if loaded.file_path is None or loaded.file_path.resolve() != path.resolve():
            raise ValueError("策略加载到了非预期文件，请检查是否存在重复 strategy_id")
        if loaded.source != expected_source:
            raise ValueError(f"策略来源异常: 期望 {expected_source}, 实际 {loaded.source}")
        # 自定义信号存在性校验: REQUIRED_FEATURES 里 csg_ 列必须已有定义,
        # 否则运行必报缺列错。早失败并恢复文件, 提示用户先创建信号。
        missing = _missing_custom_signals(data_dir, loaded.required_features)
        if missing:
            raise ValueError(
                "策略引用了未定义的自定义信号: " + ", ".join(sorted(missing))
                + " — 请先在「自定义信号」管理中创建对应信号后再保存"
            )
    except Exception as e:
        _restore_strategy_file(path, previous_code)
        engine.reload()
        raise ValueError(f"策略保存失败: {e}") from e

    # 登记加入时间 (策略库「按加入时间排序」的依据; 幂等, 已登记不动)
    with contextlib.suppress(Exception):
        strategy_pool.register(sid)

    return {
        "ok": True,
        "strategy_id": sid,
        "source": expected_source,
        "path": str(path),
        "meta": prepared["meta"],
        "research_only": prepared["meta"].get("research_only", False),
    }


@router.get("/ai/status")
def ai_status(request: Request):
    """Check whether the selected AI provider is configured."""
    from app import secrets_store
    from app.services.ai_provider import (
        ai_configured,
        current_ai_model,
        current_ai_provider,
        supports_ai_tools,
    )

    has_key = bool(secrets_store.get_ai_key())
    model = current_ai_model()
    provider = current_ai_provider()
    return {
        "configured": ai_configured(provider) and bool(model or provider == "codex_cli"),
        "has_key": has_key,
        "has_model": bool(model),
        "provider": provider,
        "supports_tools": supports_ai_tools(provider),
    }


@router.get("/{strategy_id}/source")
def get_strategy_source(strategy_id: str, request: Request):
    """获取策略源文件内容（用于 AI 修改）"""

    # 先查 StrategyEngine 获取文件路径
    engine = _get_engine(request)
    s = _get_public_strategy(engine, strategy_id)

    from app.strategy_library import is_local

    path = s.file_path
    if is_local(path):
        raise HTTPException(status_code=403, detail="本机策略由外部目录维护，不提供源码下载")
    if not path or not path.exists():
        raise HTTPException(status_code=404, detail="策略源文件不存在")

    return {"code": path.read_text(encoding="utf-8"), "source": s.source}


# ── 策略包 (bundle): 依赖感知的导出/检查/导入 ────────────────────────

_BUNDLE_FILE = File(...)  # 模块级单例, 与 config_backup._UPLOAD_FILE 同模式


def _bundle_service():
    from app.services import strategy_bundle

    return strategy_bundle


@router.get("/{strategy_id}/bundle")
def export_strategy_bundle(strategy_id: str, request: Request):
    """导出策略包 ZIP: 策略 .py + 引用的信号/因子定义 + 用户调参 (依赖闭包)。"""
    import io

    engine = _get_engine(request)
    _get_public_strategy(engine, strategy_id)  # research_only 404 口径与源码端点一致
    from app.config import settings

    try:
        data, filename, _summary = _bundle_service().build_bundle(
            settings.data_dir, engine, strategy_id
        )
    except _bundle_service().StrategyBundleError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return StreamingResponse(
        io.BytesIO(data),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/bundle/inspect")
async def inspect_strategy_bundle(file: UploadFile = _BUNDLE_FILE):
    """导入预览: 条目清单 (create/conflict) + 缺失依赖预警, 不落盘。"""
    data = await file.read()
    try:
        return await run_in_threadpool(_bundle_service().inspect_bundle, data)
    except _bundle_service().StrategyBundleError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.post("/bundle/apply", dependencies=_MANAGE)
async def apply_strategy_bundle(
    request: Request, file: UploadFile = _BUNDLE_FILE, allow_overwrite: bool = Form(False)
):
    """导入策略包: 复用配置备份的校验/写盘/导入即冒烟/热重载管线。"""
    data = await file.read()
    return await run_in_threadpool(_apply_strategy_bundle, request, data, allow_overwrite)


def _apply_strategy_bundle(request: Request, data: bytes, allow_overwrite: bool):
    service = _bundle_service()
    try:
        result = service.apply_bundle(data, allow_overwrite=allow_overwrite)
    except service.StrategyBundleError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    from app.api.config_backup import reload_backup_states

    reload_backup_states(request, result.get("reload_hints") or {})
    return result


@router.post("/ai/test")
async def ai_test(request: Request):
    """Send a small prompt through the selected AI provider."""
    from app.services.ai_provider import current_ai_model, current_ai_provider, generate_ai_text

    try:
        text = await generate_ai_text(
            [{"role": "user", "content": "Reply exactly: OK"}],
            temperature=0,
            max_tokens=8,
            timeout=15,
        )
        return {"ok": True, "model": current_ai_model() or current_ai_provider(), "response": text[:80]}
    except Exception as e:
        return {
            "ok": False,
            "error": str(e) or repr(e),
            "error_type": type(e).__name__,
        }


def _build_prompt(req: BuildRequest) -> str:
    if req.step == 1:
        return build_step1(
            req.name,
            req.description,
            req.direction,
            req.rules,
            req.strategy_id,
            req.execution_backend,
            basic_filter=req.basic_filter,
        )
    if req.step == 2:
        return build_step2(req.current_code, req.instruction)
    raise ValueError(f"无效步骤: {req.step}")


def _build_execution_backend(req: BuildRequest) -> str:
    # 旧客户端修改策略未传后端时，按已有代码保留分钟/矩阵契约。
    if req.step == 2 and "execution_backend" not in req.model_fields_set:
        try:
            meta = AIStrategyGenerator._extract_meta(req.current_code)
            return _strategy_execution_backend(ast.parse(req.current_code), meta)
        except (SyntaxError, ValueError):
            pass
    return req.execution_backend


@router.post("/build")
async def build_strategy(req: BuildRequest, request: Request):
    """两步策略构建。
    step1: name + description + direction + rules → 完整策略
    step2: current_code + instruction → 修改任意部分
    """
    gen = AIStrategyGenerator(execution_backend=_build_execution_backend(req), data_dir=_data_dir(request))

    try:
        prompt = _build_prompt(req)
        result = await gen.generate(prompt)
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if req.step == 1:
        result = _normalize_build_result(result, req.strategy_id, req.name, req.description)
    elif req.strategy_id:
        result = _normalize_build_result(result, req.strategy_id)
    return result


@router.post("/build/stream")
async def build_strategy_stream(req: BuildRequest, request: Request):
    try:
        prompt = _build_prompt(req)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    async def event_generator():
        gen = AIStrategyGenerator(execution_backend=_build_execution_backend(req), data_dir=_data_dir(request))
        chunks: list[str] = []
        yield json.dumps({"type": "meta", "strategy_id": req.strategy_id, "step": req.step}, ensure_ascii=False)
        try:
            async for chunk in gen.stream(prompt):
                chunks.append(chunk)
                yield json.dumps({"type": "delta", "content": chunk}, ensure_ascii=False)
            result = gen.validate_code("".join(chunks))
            if gen.needs_structural_repair(result):
                result = await gen.repair_code(result["code"], result["error"])
            if req.step == 1:
                result = _normalize_build_result(result, req.strategy_id, req.name, req.description)
            elif req.strategy_id:
                result = _normalize_build_result(result, req.strategy_id)
            yield json.dumps({"type": "result", **result}, ensure_ascii=False)
        except RuntimeError as e:
            yield json.dumps({"type": "error", "message": str(e)}, ensure_ascii=False)
        except Exception as e:
            yield json.dumps({"type": "error", "message": f"AI生成失败: {e}"}, ensure_ascii=False)

    # 与复盘/个股/财务/轮动的流式端点同口径: 事件行不带换行, 由外层统一补换行。
    # with_heartbeat 插入的 ping 行本身不带换行, 事件行若自带换行, ping 会与下一行粘成一行。
    async def stream_gen():
        async for line in with_heartbeat(event_generator()):
            yield line + "\n"

    return StreamingResponse(
        stream_gen(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )



@router.post("/ai/generate")
async def ai_generate(req: AIGenerateRequest, request: Request):
    try:
        gen = AIStrategyGenerator(data_dir=_data_dir(request))
        result = await gen.generate(req.prompt)
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"AI生成失败: {e}") from e
    return result


@router.post("/ai/iterate")
async def ai_iterate(req: AIIterateRequest, request: Request):
    """生成→回测→诊断→修改 的有界闭环 (只读回测, 产物为 ai_ 草稿, 不自动上线)。"""
    from app.services.ai_provider import AIToolProtocolError, supports_ai_tools
    from app.strategy.ai_iterator import AIStrategyIterator

    if not supports_ai_tools():
        raise HTTPException(
            status_code=400,
            detail="当前 AI 接入不支持工具调用，请选择支持工具调用的 AI 接入方式",
        )

    engine = _get_engine(request)
    data_dir = _data_dir(request)
    try:
        prompt = build_step1(
            req.name, req.description, req.direction, req.rules,
            strategy_id="", execution_backend=req.execution_backend,
        )
        iterator = AIStrategyIterator(max_rounds=req.max_rounds)
        result = await iterator.iterate(
            prompt, engine=engine, data_dir=str(data_dir), execution_backend=req.execution_backend,
            repo=request.app.state.repo,
        )
    except (ValueError, RuntimeError, AIToolProtocolError) as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception:
        # 内部异常详情只进日志, 不透给客户端 (§8)
        logger.exception("AI 迭代失败")
        raise HTTPException(status_code=500, detail="AI 迭代失败, 请稍后重试")
    return result


@router.post("/code/validate")
def validate_strategy_code(req: StrategyCodeValidateRequest, request: Request):
    try:
        prepared = _prepare_strategy_code(req)
        return {"valid": True, "error": None, **prepared}
    except Exception as e:
        return {"valid": False, "error": str(e), "code": req.code, "meta": {}}


@router.post("/code/save", dependencies=_MANAGE)
def save_strategy_code(req: StrategyCodeSaveRequest, request: Request):
    try:
        return _save_strategy_code(req, request)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


def _render_composite_code(
    sid: str,
    name: str,
    description: str,
    children: list[dict],
    merge_mode: str,
    min_confirm: int,
) -> str:
    """渲染声明式 composite 策略 .py 文件内容。

    composite 不含业务代码, 仅通过 META.children 引用子策略 + EXECUTION_BACKEND 声明。
    权重固化在 META; merge_mode/min_confirm 作为 params(可经 override 轻量调整)。
    """
    import json as _json

    children_json = ",\n        ".join(
        _json.dumps({"strategy_id": c["strategy_id"], "weight": c["weight"]}, ensure_ascii=False)
        for c in children
    )
    safe_name = name or sid
    return f'''"""叠加策略 {sid}（自动生成, 请勿手改业务逻辑）。"""
META = {{
    "id": {sid!r},
    "name": {safe_name!r},
    "description": {description!r},
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [
        {{"id": "merge_mode", "label": "合并模式", "type": "select",
          "options": ["union", "intersect"], "default": {merge_mode!r}}},
        {{"id": "min_confirm", "label": "交集最少确认数", "type": "int",
          "default": {int(min_confirm)!r}, "min": 0}},
    ],
    "scoring": {{}},
    "order_by": "score",
    "descending": True,
    "limit": 100,
    "children": [
        {children_json}
    ],
}}
EXECUTION_BACKEND = "composite"
'''


def _save_composite_strategy(req: StrategyCompositeSaveRequest, request: Request) -> dict:
    """保存叠加策略: 渲染声明式 .py → 写盘 → reload → 校验。"""
    sid = _validate_strategy_id(req.strategy_id)
    if not sid.startswith("composite_"):
        raise ValueError("叠加策略 ID 必须以 composite_ 开头")

    engine = _get_engine(request)
    data_dir = _data_dir(request)

    existing: StrategyDef | None = None
    try:
        existing = engine.get(sid)
    except ValueError:
        existing = None

    if req.mode == "create":
        if existing is not None:
            raise ValueError(f"策略 {sid} 已存在，请改用修改模式或换一个策略 ID")
    else:  # update
        if existing is None:
            raise ValueError(f"策略 {sid} 不存在")
        # 只允许覆盖 composite 策略(防止把普通策略覆盖成 composite)
        if existing.execution_backend != "composite":
            raise ValueError("目标策略不是叠加策略，无法以叠加模式覆盖")

    if not req.children:
        raise ValueError("叠加策略至少需要一个子策略")

    children = [{"strategy_id": c.strategy_id, "weight": c.weight} for c in req.children]
    # 子策略存在性预检(给出清晰错误, 而非等到 reload 后孤儿移除的笼统报错)。
    for c in children:
        try:
            child_def = _get_public_strategy(engine, c["strategy_id"])
        except HTTPException as exc:
            raise ValueError(f"子策略 {c['strategy_id']!r} 不存在") from exc
        if child_def.execution_backend == "composite":
            raise ValueError(f"子策略 {c['strategy_id']!r} 也是叠加策略; 首版禁止嵌套叠加")

    code = _render_composite_code(
        sid, req.name, req.description, children, req.merge_mode, req.min_confirm
    )

    out_dir = _target_dir(data_dir, "composite")
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{sid}.py"
    previous_code = path.read_text(encoding="utf-8") if path.exists() else None
    path.write_text(code, encoding="utf-8")

    try:
        engine.reload()
        loaded = engine.get(sid)
        if loaded.file_path is None or loaded.file_path.resolve() != path.resolve():
            raise ValueError("策略加载到了非预期文件，请检查是否存在重复 strategy_id")
        if loaded.source != "composite":
            raise ValueError(f"策略来源异常: 期望 composite, 实际 {loaded.source}")
        if loaded.execution_backend != "composite":
            raise ValueError("策略后端异常: 期望 composite")
    except Exception as e:
        _restore_strategy_file(path, previous_code)
        engine.reload()
        raise ValueError(f"叠加策略保存失败: {e}") from e

    _invalidate_strategy_runtime(request)

    # 登记加入时间 (同自定义策略保存路径; 幂等)
    with contextlib.suppress(Exception):
        strategy_pool.register(sid)

    return {
        "ok": True,
        "strategy_id": sid,
        "source": "composite",
        "path": str(path),
    }


@router.post("/composite/save")
def save_composite_strategy(req: StrategyCompositeSaveRequest, request: Request):
    try:
        return _save_composite_strategy(req, request)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.post("/ai/save", dependencies=_MANAGE)
async def ai_save(req: AISaveRequest, request: Request):
    try:
        save_req = StrategyCodeSaveRequest(
            code=req.code,
            strategy_id=req.strategy_id,
            target_source="ai",
            mode="create",
            name=req.name,
            description=req.description,
            strict=True,
        )
        result = _save_strategy_code(save_req, request, legacy_ai_path=True)
        return {"ok": True, "path": result["path"]}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.post("/{strategy_id}/publish")
def publish_ai_strategy(strategy_id: str, request: Request):
    """把 research_only 的 AI 草稿策略翻转为公开(research_only=False)。

    门 = 人的显式动作: 只有 AI 来源且仍处于草稿态的策略才能被发布。
    发布后即进入公开列表、可 run、可监控。
    """
    sid = _validate_strategy_id(strategy_id)
    engine = _get_engine(request)
    try:
        s = engine.get(sid)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=f"策略 {sid} 不存在") from e

    if s.source != "ai":
        raise HTTPException(status_code=400, detail="仅 AI 策略可经发布端点上线")
    if not s.meta.get("research_only"):
        raise HTTPException(status_code=400, detail="该策略已是公开状态")

    path = s.file_path
    if path is None:
        raise HTTPException(status_code=400, detail="策略源文件路径无效, 无法发布")
    previous_code = path.read_text(encoding="utf-8")
    path.write_text(_set_meta_bool_field(previous_code, "research_only", False), encoding="utf-8")

    try:
        engine.reload()
        loaded = engine.get(sid)
        if loaded.meta.get("research_only"):
            raise ValueError("发布后策略仍为草稿态")
    except Exception as e:
        _restore_strategy_file(path, previous_code)
        engine.reload()
        raise HTTPException(status_code=500, detail=f"策略发布失败: {e}") from e

    _invalidate_strategy_runtime(request)
    # 发布即进入公开库, 登记加入时间 (幂等)
    with contextlib.suppress(Exception):
        strategy_pool.register(sid)
    return {"ok": True, "strategy_id": sid}


@router.delete("/{strategy_id}", dependencies=_MANAGE)
def delete_strategy(strategy_id: str, request: Request):
    """删除自定义策略 — 清除源文件、运行时注册和关联状态。"""

    engine = _get_engine(request)
    try:
        s = engine.get(strategy_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=f"策略 {strategy_id} 不存在") from e

    # 研究模板是挖掘功能的内部依赖, 不允许从策略接口删除。
    if s.meta.get("research_only"):
        raise HTTPException(status_code=403, detail="研究模板不可删除")

    # 删除被引用的子策略会令叠加策略加载失败; 删除前 fail-closed 阻止。
    dependents = engine.find_dependents(strategy_id)
    if dependents:
        raise HTTPException(
            status_code=409,
            detail=f"该策略被叠加策略 {dependents} 引用，请先解除引用后再删除",
        )

    path = s.file_path
    data_dir = _data_dir(request)
    if path is None or s.source not in {"custom", "ai", "composite"}:
        raise HTTPException(status_code=400, detail="策略源文件路径无效, 无法删除")

    try:
        allowed_dir = (data_dir / "strategies" / s.source).resolve()
        resolved_path = path.resolve()
    except (OSError, RuntimeError) as e:
        raise HTTPException(status_code=409, detail=f"无法访问策略文件: {e}") from e
    if not resolved_path.is_relative_to(allowed_dir):
        raise HTTPException(status_code=400, detail="策略源文件不在用户策略目录, 拒绝删除")

    try:
        resolved_path.unlink(missing_ok=True)
    except OSError as e:
        reason = e.strerror or str(e)
        raise HTTPException(
            status_code=409,
            detail=(
                f"无法删除策略文件 {resolved_path.name}: {reason}。"
                "请确认数据目录可写; Docker 部署请检查数据卷不是只读挂载。"
            ),
        ) from e

    # 删除只影响当前策略, 全量 reload 会让其他损坏或重复 ID 的文件阻塞本次删除。
    engine.unregister(strategy_id)
    warnings = _cleanup_deleted_strategy(request, strategy_id)
    return {"ok": True, "warnings": warnings}


# ── 监控 ─────────────────────────────────────────────────────────────
# 注: 策略监控已统一迁移到 MonitorRuleEngine (监控通知页), 旧的 start/stop/status
# 路由已移除。StrategyMonitorService 类保留 (其 _check_signals 被 MonitorRuleEngine 复用)。


# ── 热重载 ───────────────────────────────────────────────────────────


@router.post("/reload")
def reload_strategies(request: Request):
    engine = _get_engine(request)
    try:
        engine.reload()
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    _invalidate_strategy_runtime(request)
    return {"ok": True, "count": len(engine.list_strategies())}
