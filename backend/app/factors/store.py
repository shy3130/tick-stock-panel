"""自定义/复合因子存储 (P3) — data/user_data/custom_factors/*.json。

持久化收口到统一契约 Store (app/definitions.py); 单文件损坏只禁用该因子并
告警, 不影响启动 (对齐 CONTRIBUTING 第 4 节插件隔离要求)。生命周期状态:
draft → active → watch → retired (P4 状态机, 存储字段就绪, 迁移逻辑见巡检设计)。
"""
from __future__ import annotations

import logging
import re
from contextlib import suppress
from datetime import datetime
from pathlib import Path

from app.definitions import DefinitionKind, JsonDefinitionStore, register_kind
from app.factors.dsl import compile_formula
from app.factors.py_expr import compile_python_expression
from app.factors.registry import (
    FactorSpec,
    factor_dependencies,
    factor_warmup_bars,
    get_factor,
    register_factor,
    unregister_factor,
)

logger = logging.getLogger(__name__)

CUSTOM_ID_PATTERN = re.compile(r"^uf_[a-z0-9_]{1,40}$")
COMPOSITE_ID_PATTERN = re.compile(r"^cf_[a-z0-9_]{1,40}$")
MAX_COMPOSITE_MEMBERS = 8
STATUSES = frozenset({"draft", "active", "watch", "retired"})

_STORE = JsonDefinitionStore("user_data/custom_factors", label="custom factor")


def load_all(data_dir: Path) -> list[dict]:
    """读取全部自定义/复合因子定义; 损坏文件跳过。"""
    return _STORE.load_all(data_dir)


def save_one(data_dir: Path, definition: dict) -> None:
    _STORE.save_one(data_dir, definition)


def delete_one(data_dir: Path, factor_id: str) -> bool:
    return _STORE.delete_one(data_dir, factor_id)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def to_spec(definition: dict) -> FactorSpec:
    """定义 → FactorSpec; 校验失败抛 ValueError (调用方 fail-closed)。

    custom: 依赖/预热由 DSL 编译推导 (编译失败即拒绝注册)。
    composite: 依赖 = 成员递归展开; 预热 = 成员最大值; 循环引用拒绝。
    """
    kind = str(definition.get("kind", "custom"))
    factor_id = str(definition.get("id", ""))
    label = str(definition.get("label", "")).strip()
    if not label:
        raise ValueError("label 不能为空")
    pattern = COMPOSITE_ID_PATTERN if kind == "composite" else CUSTOM_ID_PATTERN
    if not pattern.match(factor_id):
        raise ValueError(f"id 必须匹配 {pattern.pattern}")
    status = str(definition.get("status", "draft"))
    if status not in STATUSES:
        raise ValueError(f"status 必须是 {sorted(STATUSES)} 之一")

    if kind == "custom":
        formula = str(definition.get("formula", ""))
        lang = str(definition.get("lang", "dsl")).strip().lower()
        if lang not in ("dsl", "python"):
            raise ValueError(f"未知 lang: {lang} (可选 dsl / python)")
        if lang == "python":
            # T2 表达式级 Python (P3): 依赖由 ctx 构造期登记; 显式 warmup
            # 只允许增大 (推断值是安全下限, 少算会失真)。
            compiled = compile_python_expression(formula)
            if not compiled.ok:
                first = compiled.errors[0]
                raise ValueError(f"表达式无效 [{first.code}]: {first.message}")
            declared_warmup = int(definition.get("warmup_bars", 0) or 0)
            return FactorSpec(
                id=factor_id,
                label=label,
                group=str(definition.get("group", "自定义")),
                formula_text=formula,
                kind="custom",
                lang="python",
                version=int(definition.get("version", 1)),
                dependencies=compiled.dependencies,
                input_windows=compiled.input_windows,
                declared_warmup=max(1, declared_warmup),
                warmup_bars=max(declared_warmup, compiled.warmup_bars),
                direction=str(definition.get("direction", "none")),  # type: ignore[arg-type]
                stability="stable" if status == "active" else "experimental",
            )
        compiled = compile_formula(formula)
        if not compiled.ok:
            first = compiled.errors[0]
            raise ValueError(f"公式无效 [{first.code}]: {first.message}")
        return FactorSpec(
            id=factor_id,
            label=label,
            group=str(definition.get("group", "自定义")),
            formula_text=formula,
            kind="custom",
            version=int(definition.get("version", 1)),
            dependencies=frozenset(compiled.dependencies),
            input_windows=compiled.input_windows,
            warmup_bars=compiled.warmup_bars,
            direction=str(definition.get("direction", "none")),  # type: ignore[arg-type]
            stability="stable" if status == "active" else "experimental",
        )

    if kind != "composite":
        raise ValueError(f"未知 kind: {kind}")
    members_raw = definition.get("members")
    if not isinstance(members_raw, dict) or not (2 <= len(members_raw) <= MAX_COMPOSITE_MEMBERS):
        raise ValueError(f"composite 成员必须是 {2}~{MAX_COMPOSITE_MEMBERS} 个")
    from app.factors.dsl import BASE_COLUMNS

    components: list[tuple[str, float]] = []
    for member_id, weight in members_raw.items():
        member_id = str(member_id)
        if member_id == factor_id:
            raise ValueError("composite 不能引用自身")
        try:
            weight = float(weight)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"成员 {member_id} 权重必须是数字") from exc
        if not weight:
            raise ValueError(f"成员 {member_id} 权重不能为 0")
        # 成员 = 注册表因子 或 enriched 基准列 (已物化, 可直接参与组合)
        if get_factor(member_id) is None and member_id not in BASE_COLUMNS:
            raise ValueError(f"未知成员因子: {member_id}")
        components.append((member_id, weight))
    dependencies = factor_dependencies(members_raw)
    warmup = factor_warmup_bars(members_raw)
    formula_text = " + ".join(
        f"{weight:g}*zscore({member_id})" for member_id, weight in components
    )
    return FactorSpec(
        id=factor_id,
        label=label,
        group=str(definition.get("group", "组合")),
        formula_text=formula_text,
        kind="composite",
        version=int(definition.get("version", 1)),
        dependencies=dependencies,
        warmup_bars=warmup,
        direction=str(definition.get("direction", "none")),  # type: ignore[arg-type]
        components=tuple(components),
        stability="stable" if status == "active" else "experimental",
    )


def register_definition(definition: dict) -> FactorSpec:
    """定义 → spec → 注册 (重复 id 版本未升时由注册表拒绝)。"""
    spec = to_spec(definition)
    register_factor(spec)
    return spec


def load_runtime_registry(data_dir: Path) -> list[str]:
    """启动时先同步扩展列, 再编译引用这些列的因子。"""
    from app.factors.ext_factors import ensure_synced

    ensure_synced(data_dir)
    return load_into_registry(data_dir)


def reload_runtime_registry(data_dir: Path) -> list[str]:
    """配置备份恢复等盘上更新后刷新扩展因子与动态自定义/复合因子注册表。

    支持同名同版本覆盖导入: 先注销将被重装的动态因子 (保留旧快照供失败回滚),
    再按依赖拓扑多轮注册, 避免 register_factor 因版本未升而静默保留旧定义。
    """
    from app.factors import materialize_cache
    from app.factors.ext_factors import ensure_synced, invalidate_ext_caches

    invalidate_ext_caches(data_dir, keep_strategy_cache=True)
    ensure_synced(data_dir)
    disk_defs = list(load_all(data_dir))
    previous: dict[str, FactorSpec] = {}
    for definition in disk_defs:
        fid = str(definition.get("id") or "")
        if not fid or not (CUSTOM_ID_PATTERN.match(fid) or COMPOSITE_ID_PATTERN.match(fid)):
            continue
        existing = get_factor(fid)
        if existing is not None:
            previous[fid] = existing
            unregister_factor(fid)

    loaded = load_into_registry(data_dir)
    loaded_set = set(loaded)
    for fid, old_spec in previous.items():
        if fid not in loaded_set and get_factor(fid) is None:
            with suppress(ValueError):
                register_factor(old_spec)
    materialize_cache.invalidate()
    return loaded


def load_into_registry(data_dir: Path) -> list[str]:
    """启动期把存储中的因子注册进注册表; 单个失败只跳过并告警。

    多轮加载: custom/复合成员可能引用字母序靠后的定义; 有进展时继续加载,
    无进展时记录剩余错误, 不依赖文件名顺序或固定重试轮数。
    """
    loaded: list[str] = []
    pending = list(load_all(data_dir))
    while pending:
        deferred: list[dict] = []
        errors: list[tuple[dict, ValueError]] = []
        for definition in pending:
            try:
                register_definition(definition)
                loaded.append(str(definition["id"]))
            except ValueError as exc:
                deferred.append(definition)
                errors.append((definition, exc))
            except Exception as exc:  # noqa: BLE001 — 单个损坏定义只隔离自身, 不阻断其余因子加载
                logger.warning("custom factor 注册失败 %s: %s", definition.get("id"), exc)
        if len(deferred) == len(pending):
            for definition, exc in errors:
                logger.warning("custom factor 注册失败 %s: %s", definition.get("id"), exc)
            break
        pending = deferred
    return loaded


# ── 统一定义契约注册 (P1b) ───────────────────────────────
_FACTOR_ID_PATTERN = re.compile(r"^(uf|cf)_[a-z0-9_]{1,40}$")


def _validate_definition(definition: dict) -> None:
    """统一契约校验器 = to_spec (id/label/DSL/复合成员全量校验, 非法抛 ValueError)。"""
    to_spec(definition)


def _definition_dependencies(definition: dict) -> frozenset[str]:
    """因子定义 → 输入列 (统一契约的依赖提取器) = DSL/复合成员编译依赖, 与 to_spec 同源。"""
    return to_spec(definition).dependencies


register_kind(DefinitionKind(
    kind="factor",
    store=_STORE,
    id_pattern=_FACTOR_ID_PATTERN,
    validate=_validate_definition,
    dependencies=_definition_dependencies,
))
