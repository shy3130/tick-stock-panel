"""信号冻结接口层（v1）—— 冻结 / 读取 / 验证 / 复现 / 列表 / 差异。

设计依据：docs/signal_freeze_design.md §3.4 / §4.1 / §6 / §7 与 §10.2 用例 9-11。
本模块只新增接口层：哈希、存储与比对复用 ``app.backtest.signal_freeze``，
不修改回测引擎、证据记录器与现有路由文件；挂载入口见 ``app.backtest.api``。

路由（前缀 ``/api/v1/backtest``）与字段契约：
- ``POST /freeze``          请求 ``{evidence, strategy?, config?, signal_source?, signals?, trades?,
  scope?, source?, run_id?}``；201 新建 / 200 同内容幂等；
  响应 ``{created, freeze_id, signal_sha256, row_count, record}``（``record`` 即 §4.1 冻结记录）。
- ``GET  /freeze/{id}``     §4.1 冻结记录（读时完整性校验）。
- ``POST /verify/{id}``     请求可选 ``{evidence?, signals?, trades?, with_audit?}``，query ``?rerun=1``；
  响应 §3.4 判定（``{freeze_id, status, *_match, signal_sha256, expected_signal_sha256,
  data_sha256, differences, audit, at}``，异常时为 ``error``）。
- ``POST /reproduce/{id}``  同上判定 + ``reproduce: {file, entries, last}``（reproduce.jsonl 摘要）。
- ``GET  /freezes``         ``{items, limit, offset, total}``，items 为 index 条目
  （``{freeze_id, created_at, run_id, scope, signal_sha256, row_count}``）。
- ``POST /diff``            ``{expected, actual, scope?}`` → §3.4 ``{missing, extra, changed, examples}``。

verify / reproduce 的复算来源有三档（优先级从高到低）：
1. ``rerun=True``（API ``?rerun=1`` / CLI ``--rerun``）：按 §7 重建配置并在 worker 中重跑回测；
2. 请求体提供 ``evidence``（+ 可选 ``signals`` / ``trades``）：直接与该候选 evidence 比对；
3. 其余情况：静态预检（按 §7 步骤 3-4 复核策略定义、配置与运行时，不重跑）。
   静态预检无法感知数据层漂移，数据漂移需真实重跑或提交新 evidence。
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import fields as dataclass_fields
from datetime import date
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from app.backtest.evidence import definition_versions, json_digest
from app.backtest.signal_freeze import (
    ERROR_ID_COLLISION,
    ERROR_INTEGRITY_MISMATCH,
    ERROR_INVALID_ID,
    ERROR_LOCKED,
    ERROR_NOT_FOUND,
    ERROR_TOO_LARGE,
    ERROR_TOO_MANY_SIGNALS,
    SIGNAL_COLUMNS,
    SignalFreezeError,
    build_freeze_record,
    canonical_signal_rows,
    diff_signal_rows,
    evidence_anchor,
    list_signal_freezes,
    load_signal_freeze,
    save_signal_freeze,
    signal_rows_from_trades,
    verify_signal_freeze,
)

router = APIRouter(prefix="/api/v1/backtest", tags=["signal-freeze"])

_FREEZE_ID = re.compile(r"^[0-9a-f]{64}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
# 无法从磁盘复算策略（策略已删除/无法加载）时使用的哨兵指纹：必然与冻结记录不一致 → code_diff。
_MISSING_SHA = "0" * 64
_DEFAULT_LIMIT = 50
_MAX_LIST_TOTAL = 1_000_000
ERROR_INVALID_REQUEST = "signalFreeze.invalidRequest"

ERROR_STATUS: dict[str, int] = {
    ERROR_INVALID_ID: 400,
    ERROR_NOT_FOUND: 404,
    ERROR_INTEGRITY_MISMATCH: 409,
    ERROR_ID_COLLISION: 409,
    ERROR_TOO_MANY_SIGNALS: 400,
    ERROR_TOO_LARGE: 413,
    ERROR_LOCKED: 409,
}

Rerun = Callable[[dict], tuple[dict, list]]


# ---------------------------------------------------------------------------
# 错误封装：统一 HTTPException(status_code, detail={code, message})
# ---------------------------------------------------------------------------


def _error(code: str, message: str, *, status_code: int | None = None) -> HTTPException:
    resolved = status_code if status_code is not None else ERROR_STATUS.get(code, 500)
    return HTTPException(status_code=resolved, detail={"code": code, "message": message})


def _signal_freeze_http(exc: SignalFreezeError) -> HTTPException:
    message = str(exc)
    prefix = f"{exc.code}: "
    if message.startswith(prefix):
        message = message[len(prefix):]
    return _error(exc.code, message)


@contextmanager
def _mapped_errors() -> Iterator[None]:
    try:
        yield
    except SignalFreezeError as exc:
        raise _signal_freeze_http(exc) from exc
    except ValueError as exc:
        raise _error(ERROR_INVALID_REQUEST, str(exc), status_code=400) from exc


def _require_freeze_id(freeze_id: str) -> str:
    """路由层直接拒绝非法 freeze_id（400），不穿透到存储层。"""
    if not isinstance(freeze_id, str) or not _FREEZE_ID.fullmatch(freeze_id):
        raise _error(ERROR_INVALID_ID, f"冻结编号无效: {freeze_id!r}")
    return freeze_id


def _resolved(path: Path) -> Path:
    text = str(path.resolve())
    for prefix, replacement in (("\\\\?\\UNC\\", "\\\\"), ("\\\\?\\", "")):
        if text.startswith(prefix):
            text = replacement + text[len(prefix):]
            break
    return Path(text)


def _freeze_dir(data_dir: Path, freeze_id: str) -> Path:
    return _resolved(Path(data_dir)) / "signal_freezes" / freeze_id


def _store_data_dir(data_dir: Path | str | None) -> Path:
    return _resolved(Path(data_dir)) if data_dir is not None else _resolved(_default_data_dir())


def _default_data_dir() -> Path:
    from app.config import settings

    return Path(settings.data_dir)


def _data_dir(request: Request) -> Path:
    repo = getattr(request.app.state, "repo", None)
    store = getattr(repo, "store", None)
    data_dir = getattr(store, "data_dir", None)
    return _store_data_dir(data_dir) if data_dir is not None else _store_data_dir(None)


# ---------------------------------------------------------------------------
# 载荷规范化
# ---------------------------------------------------------------------------


def _with_sha256(value: Mapping[str, Any]) -> dict[str, Any]:
    """strategy 快照缺 sha256 时按 evidence 口径补算（json_digest 不含 sha256 自身）。"""
    existing = value.get("sha256")
    if isinstance(existing, str) and _SHA256.fullmatch(existing):
        return dict(value)
    payload = {key: item for key, item in value.items() if key != "sha256"}
    return {**payload, "sha256": json_digest(payload)}


def _anchor_evidence(
    evidence: Mapping[str, Any],
    strategy: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """把请求体 evidence / strategy / config 合成为 evidence_anchor 可消费的 evidence。"""
    merged = dict(evidence)
    if strategy is not None:
        if not isinstance(strategy, Mapping):
            raise ValueError("strategy 必须是对象")
        merged["strategy"] = _with_sha256(strategy)
    if config is not None:
        if not isinstance(config, Mapping):
            raise ValueError("config 必须是对象")
        merged["config"] = dict(config)
        merged["config_sha256"] = json_digest(config)
    elif isinstance(merged.get("config"), Mapping) and not isinstance(merged.get("config_sha256"), str):
        merged["config_sha256"] = json_digest(merged["config"])
    return merged


def _canonical_rows(rows: Sequence[Any], scope: str) -> list[list]:
    items = list(rows)
    if not items:
        return []
    if isinstance(items[0], Mapping):
        return canonical_signal_rows(items, scope=scope)
    return [list(row) for row in items]


def _stored_rows(data_dir: Path, freeze_id: str) -> list[list]:
    path = _freeze_dir(data_dir, freeze_id) / "signals.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    rows = document.get("rows") if isinstance(document, Mapping) else None
    if not isinstance(rows, list):
        raise ValueError("signals.json 缺少 rows")
    return [list(row) for row in rows]



# ---------------------------------------------------------------------------
# 建冻结 / 读 / 列表
# ---------------------------------------------------------------------------


def create_signal_freeze(data_dir: Path | str, payload: Mapping[str, Any]) -> dict[str, Any]:
    """§7 建冻结：evidence / strategy / config / signal_source → build + save（同内容幂等）。"""
    if not isinstance(payload, Mapping):
        raise ValueError("请求体必须是对象")
    evidence = payload.get("evidence")
    if not isinstance(evidence, Mapping):
        raise ValueError("缺少 evidence（必须为对象）")
    strategy = payload.get("strategy")
    config = payload.get("config")
    scope = str(payload.get("scope") or "daily_signals")
    source = str(payload.get("source") or "backtest_evidence")
    signal_source = payload.get("signal_source")
    signals = payload.get("signals")
    trades = payload.get("trades")

    if signal_source is None:
        signal_source = "explicit" if signals is not None else "trades"
    if signal_source == "explicit":
        if signals is None:
            raise ValueError("signal_source=explicit 需要提供 signals")
        if not isinstance(signals, Sequence) or isinstance(signals, (str, bytes)):
            raise ValueError("signals 必须是数组")
        rows_payload: list[Any] = list(signals)
        if rows_payload and not isinstance(rows_payload[0], Mapping):
            # 规范行数组（list[list]）→ 按固定列序还原为行映射后交给 build_freeze_record 再规范化。
            rows_payload = [
                dict(zip(SIGNAL_COLUMNS, row, strict=False)) for row in rows_payload
            ]
    elif signal_source == "trades":
        if not isinstance(trades, Sequence) or isinstance(trades, (str, bytes)):
            raise ValueError("signal_source=trades 需要提供 trades 数组")
        rows_payload = signal_rows_from_trades(list(trades), scope=scope)
    else:
        raise ValueError(f"signal_source 无效: {signal_source!r}")

    anchor_evidence = _anchor_evidence(evidence, strategy, config)
    run_id = payload.get("run_id")
    if run_id is None:
        candidate = anchor_evidence.get("run_id")
        run_id = candidate if isinstance(candidate, str) else None
    # §8.1 对接点 1：调用方（回测链路/外部审计工具）可在请求体带 audit 摘要，
    # 桥接扫描据此产出红旗 Issue；不传则 audit 链路为空（不产生审计类 issue）。
    audit = payload.get("audit")
    if audit is not None and not isinstance(audit, Mapping):
        raise ValueError("audit 必须是对象")

    record, rows = build_freeze_record(
        anchor=evidence_anchor(anchor_evidence),
        signals=rows_payload,
        scope=scope,
        source=source,
        run_id=run_id,
        audit=audit,
        signal_source=str(signal_source),
        data_dir=_store_data_dir(data_dir),
    )
    freeze_id = record["freeze_id"]
    created = not (_freeze_dir(data_dir, freeze_id) / "freeze.json").is_file()
    save_signal_freeze(_store_data_dir(data_dir), record, rows)
    return {
        "created": created,
        "freeze_id": freeze_id,
        "signal_sha256": record["signal"]["sha256"],
        "row_count": record["signal"]["row_count"],
        "record": record,
    }


def read_signal_freeze(data_dir: Path | str, freeze_id: str) -> dict[str, Any]:
    _require_freeze_id(freeze_id)
    return load_signal_freeze(_store_data_dir(data_dir), freeze_id)


def list_freeze_index(data_dir: Path | str, *, limit: int = _DEFAULT_LIMIT, offset: int = 0) -> dict[str, Any]:
    if limit < 0 or offset < 0:
        raise ValueError("limit/offset 不能为负数")
    root = _store_data_dir(data_dir)
    items = list_signal_freezes(root, limit=limit, offset=offset)
    total = len(list_signal_freezes(root, limit=_MAX_LIST_TOTAL, offset=0))
    return {"items": items, "limit": limit, "offset": offset, "total": total}


def diff_rows_payload(expected: Sequence[Any], actual: Sequence[Any], *, scope: str = "daily_signals") -> dict[str, Any]:
    expected_rows = _canonical_rows(expected, scope)
    actual_rows = _canonical_rows(actual, scope)
    return diff_signal_rows(expected_rows, actual_rows)


# ---------------------------------------------------------------------------
# §7 复算：策略定义解析、配置重建与静态预检
# ---------------------------------------------------------------------------


def _strategy_dirs(data_dir: Path) -> list[Path]:
    # 与 app.backtest.worker._strategy_dirs 同口径：研究模板 + 用户策略目录。
    app_dir = Path(__file__).resolve().parents[2]
    return [
        app_dir / "strategy" / "research",
        Path(data_dir) / "strategies" / "custom",
        Path(data_dir) / "strategies" / "ai",
        Path(data_dir) / "strategies" / "composite",
    ]


def load_strategy_engine(data_dir: Path | str):
    """按 worker 同一策略目录口径构造 StrategyEngine。"""
    from app.strategy import config as strategy_config
    from app.strategy.engine import StrategyEngine

    resolved = _store_data_dir(data_dir)
    return StrategyEngine(
        strategy_dirs=_strategy_dirs(resolved),
        override_loader=lambda sid: strategy_config.load_override(resolved, sid),
    )


def load_strategy_snapshot(
    data_dir: Path | str,
    strategy_id: str,
    *,
    strategy_engine: Any | None = None,
) -> dict[str, Any] | None:
    """按 EvidenceRecorder.finish 的字段口径，从磁盘重建 strategy 快照（含 sha256）。"""
    resolved = _store_data_dir(data_dir)
    engine = strategy_engine if strategy_engine is not None else load_strategy_engine(resolved)
    if not engine.has(strategy_id):
        return None
    strategy = engine.get(strategy_id)
    children: list[dict[str, Any]] = []
    if strategy.composite is not None:
        for child in strategy.composite.children:
            child_def = engine.get(child.strategy_id)
            children.append({
                "id": child.strategy_id,
                "weight": child.weight,
                "definitions": definition_versions(resolved, child_def),
            })
    snapshot: dict[str, Any] = {
        "id": strategy_id,
        "backend": strategy.execution_backend,
        "meta": dict(strategy.meta),
        "definitions": definition_versions(resolved, strategy),
        "children": children,
        "changed_during_run": False,
    }
    snapshot["sha256"] = json_digest(snapshot)
    return snapshot


def _rebuild_config(freeze: Mapping[str, Any], strategy_def: Any | None = None):
    """§7 步骤 2：由 freeze.config.effective 重建 StrategyBacktestConfig。"""
    from app.backtest.strategy import StrategyBacktestConfig, StrategyBacktestService

    config = freeze.get("config")
    effective = config.get("effective") if isinstance(config, Mapping) else None
    if not isinstance(effective, Mapping):
        raise ValueError("冻结记录缺少 config.effective")
    allowed = {field.name for field in dataclass_fields(StrategyBacktestConfig)}
    values = {key: value for key, value in effective.items() if key in allowed}
    for key in ("start", "end"):
        raw = values.get(key)
        if isinstance(raw, str):
            try:
                values[key] = date.fromisoformat(raw)
            except ValueError as exc:
                raise ValueError(f"config.effective.{key} 不是合法日期: {raw!r}") from exc
    cfg = StrategyBacktestConfig(**values)
    if strategy_def is not None:
        cfg.params = StrategyBacktestService._normalize_params(cfg.params or {}, strategy_def)
    return cfg


def _config_sha(freeze: Mapping[str, Any], strategy_def: Any | None = None) -> str:
    """§7 步骤 4：config_sha256 = json_digest(_config_to_dict(cfg) 且 params 归一化)。"""
    from app.backtest.strategy import StrategyBacktestService

    cfg = _rebuild_config(freeze, strategy_def)
    effective = StrategyBacktestService._config_to_dict(cfg)
    if strategy_def is not None:
        effective["params"] = StrategyBacktestService._normalize_params(cfg.params or {}, strategy_def)
    return json_digest(effective)


def _freeze_strategy_id(freeze: Mapping[str, Any]) -> str | None:
    strategy = freeze.get("strategy")
    if isinstance(strategy, Mapping) and isinstance(strategy.get("id"), str):
        return str(strategy["id"])
    config = freeze.get("config")
    effective = config.get("effective") if isinstance(config, Mapping) else None
    if isinstance(effective, Mapping) and isinstance(effective.get("strategy_id"), str):
        return str(effective["strategy_id"])
    return None


def static_precheck(
    freeze: Mapping[str, Any],
    data_dir: Path | str,
    *,
    strategy_engine: Any | None = None,
) -> tuple[dict, list]:
    """§7 步骤 3-4：不重跑回测，只按磁盘当前内容复核策略定义、配置与运行时。"""
    from app.backtest.evidence import runtime_version

    resolved = _store_data_dir(data_dir)
    freeze_id = str(freeze["freeze_id"])
    expected_rows = _stored_rows(resolved, freeze_id)
    strategy_id = _freeze_strategy_id(freeze)

    strategy_def = None
    strategy_sha = _MISSING_SHA
    try:
        engine = strategy_engine if strategy_engine is not None else load_strategy_engine(resolved)
        if strategy_id is not None and engine.has(strategy_id):
            snapshot = load_strategy_snapshot(resolved, strategy_id, strategy_engine=engine)
            if snapshot is not None:
                strategy_def = engine.get(strategy_id)
                strategy_sha = snapshot["sha256"]
    except Exception:  # noqa: BLE001 — 策略已删除/无法加载 → 按代码变更处理（code_diff）
        strategy_def = None
        strategy_sha = _MISSING_SHA

    try:
        config_sha: str | None = _config_sha(freeze, strategy_def)
    except Exception:  # noqa: BLE001 — 配置无法重建 → config_match=False（config_diff）
        config_sha = None

    evidence = {
        "run_id": freeze.get("run_id"),
        "runtime": runtime_version(),
        "strategy": {"sha256": strategy_sha},
        "data": {"sha256": freeze["data"]["sha256"]},
        "config_sha256": config_sha,
    }
    return evidence, expected_rows


def rerun_signal_freeze(freeze: Mapping[str, Any], data_dir: Path | str) -> tuple[dict, list]:
    """§7 步骤 2-6：重建配置 → 预检 code/config → worker 重跑 → 返回 (evidence, signals)。"""
    from app.backtest.evidence import runtime_version
    from app.backtest.worker import make_worker_task, run_worker_task

    resolved = _store_data_dir(data_dir)
    freeze_id = str(freeze["freeze_id"])
    expected_rows = _stored_rows(resolved, freeze_id)
    strategy_id = _freeze_strategy_id(freeze)

    strategy_def = None
    strategy_snapshot: dict[str, Any] | None = None
    try:
        engine = load_strategy_engine(resolved)
        if strategy_id is not None and engine.has(strategy_id):
            strategy_def = engine.get(strategy_id)
            strategy_snapshot = load_strategy_snapshot(resolved, strategy_id, strategy_engine=engine)
    except Exception:  # noqa: BLE001 — 策略已删除/无法加载 → 预检直接判 code_diff，不启动重跑
        strategy_def = None
        strategy_snapshot = None

    cfg = _rebuild_config(freeze, strategy_def)
    code_sha = strategy_snapshot["sha256"] if strategy_snapshot is not None else _MISSING_SHA
    config_sha = _config_sha(freeze, strategy_def)
    precheck = {
        "run_id": freeze.get("run_id"),
        "runtime": runtime_version(),
        "strategy": {"sha256": code_sha},
        "data": {"sha256": freeze["data"]["sha256"]},
        "config_sha256": config_sha,
    }
    if (
        strategy_snapshot is None
        or bool(freeze["strategy"].get("changed_during_run"))
        or code_sha != freeze["strategy"]["sha256"]
        or config_sha != freeze["config"]["sha256"]
    ):
        # §7 步骤 3-4：代码/配置不一致阻断重跑；信号行沿用冻结快照，避免误报 missing。
        return precheck, expected_rows

    task = make_worker_task("backtest", resolved, cfg)
    result = run_worker_task(task)
    if not isinstance(result, Mapping):
        raise ValueError("worker 结果格式无效")
    if result.get("error"):
        raise RuntimeError(f"复算失败: {result['error']}")
    evidence = result.get("evidence")
    if not isinstance(evidence, Mapping):
        raise ValueError("复算结果缺少 evidence")
    trades = result.get("trades") or []
    signals = signal_rows_from_trades(list(trades), scope=str(freeze["scope"]))
    return dict(evidence), signals


# ---------------------------------------------------------------------------
# verify / reproduce
# ---------------------------------------------------------------------------


def _candidate_rerun(
    data_dir: Path,
    evidence: Mapping[str, Any] | None,
    signals: Sequence[Any] | None,
    trades: Sequence[Any] | None,
) -> Rerun | None:
    if evidence is None:
        return None
    if not isinstance(evidence, Mapping):
        raise ValueError("evidence 必须是对象")
    candidate = dict(evidence)

    def rerun(freeze: Mapping[str, Any]) -> tuple[dict, list]:
        scope = str(freeze["scope"])
        if signals is not None:
            rows = _canonical_rows(signals, scope)
        elif trades is not None:
            rows = signal_rows_from_trades(list(trades), scope=scope)
        else:
            rows = _stored_rows(data_dir, str(freeze["freeze_id"]))
        return candidate, rows

    return rerun


def reproduce_summary(data_dir: Path | str, freeze_id: str) -> dict[str, Any]:
    path = _freeze_dir(data_dir, freeze_id) / "reproduce.jsonl"
    entries: list[dict[str, Any]] = []
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                entries.append(value)
    return {"file": "reproduce.jsonl", "entries": len(entries), "last": entries[-1] if entries else None}


def verify_freeze(
    data_dir: Path | str,
    freeze_id: str,
    *,
    rerun: bool = False,
    evidence: Mapping[str, Any] | None = None,
    signals: Sequence[Any] | None = None,
    trades: Sequence[Any] | None = None,
    with_audit: bool = False,
    strategy_engine: Any | None = None,
) -> dict[str, Any]:
    """验证复现：``rerun=True`` 真实重跑；提供 evidence 则直接比对；否则静态预检。"""
    _require_freeze_id(freeze_id)
    resolved = _store_data_dir(data_dir)
    rerun_fn: Rerun | None
    if rerun:
        rerun_fn = lambda freeze: rerun_signal_freeze(freeze, resolved)  # noqa: E731
    else:
        rerun_fn = _candidate_rerun(resolved, evidence, signals, trades)
        if rerun_fn is None:
            rerun_fn = lambda freeze: static_precheck(  # noqa: E731
                freeze, resolved, strategy_engine=strategy_engine,
            )
    return verify_signal_freeze(resolved, freeze_id, rerun=rerun_fn, with_audit=with_audit)


def reproduce_freeze(
    data_dir: Path | str,
    freeze_id: str,
    *,
    evidence: Mapping[str, Any] | None = None,
    signals: Sequence[Any] | None = None,
    trades: Sequence[Any] | None = None,
    with_audit: bool = False,
) -> dict[str, Any]:
    """一键复现：真实重跑（缺省）或与给定 evidence 比对，并追加 reproduce.jsonl。"""
    _require_freeze_id(freeze_id)
    resolved = _store_data_dir(data_dir)
    rerun_fn = _candidate_rerun(resolved, evidence, signals, trades)
    if rerun_fn is None:
        rerun_fn = lambda freeze: rerun_signal_freeze(freeze, resolved)  # noqa: E731
    result = verify_signal_freeze(resolved, freeze_id, rerun=rerun_fn, with_audit=with_audit)
    return {**result, "reproduce": reproduce_summary(resolved, freeze_id)}


# ---------------------------------------------------------------------------
# 请求体模型与路由
# ---------------------------------------------------------------------------


class FreezeCreateRequest(BaseModel):
    evidence: dict[str, Any] | None = None
    strategy: dict[str, Any] | None = None
    config: dict[str, Any] | None = None
    signal_source: str | None = None
    signals: list[Any] | None = None
    trades: list[dict[str, Any]] | None = None
    scope: str = "daily_signals"
    source: str = "backtest_evidence"
    run_id: str | None = None


class VerifyRequest(BaseModel):
    evidence: dict[str, Any] | None = None
    signals: list[Any] | None = None
    trades: list[dict[str, Any]] | None = None
    with_audit: bool = False


class DiffRequest(BaseModel):
    expected: list[Any] = Field(default_factory=list)
    actual: list[Any] = Field(default_factory=list)
    scope: str = "daily_signals"


@router.post("/freeze")
def create_freeze(request: Request, response: Response, req: FreezeCreateRequest | None = None) -> dict[str, Any]:
    """新建信号冻结（201 + freeze_id + signal_sha256）；同内容重复请求 200 幂等。"""
    data_dir = _data_dir(request)
    payload = {} if req is None else req.model_dump()
    with _mapped_errors():
        result = create_signal_freeze(data_dir, payload)
    response.status_code = 201 if result["created"] else 200
    return result


@router.get("/freeze/{freeze_id}")
def get_freeze(freeze_id: str, request: Request) -> dict[str, Any]:
    """读取冻结记录（freeze.json + 读时完整性校验）。"""
    _require_freeze_id(freeze_id)
    data_dir = _data_dir(request)
    with _mapped_errors():
        return load_signal_freeze(data_dir, freeze_id)


@router.post("/verify/{freeze_id}")
def verify_freeze_route(
    freeze_id: str,
    request: Request,
    rerun: bool = Query(default=False),
    req: VerifyRequest | None = None,
) -> dict[str, Any]:
    """验证复现：默认静态预检；请求体带 evidence 则与其比对；``?rerun=1`` 真实重跑。"""
    _require_freeze_id(freeze_id)
    data_dir = _data_dir(request)
    engine = getattr(request.app.state, "strategy_engine", None)
    body = req or VerifyRequest()
    with _mapped_errors():
        return verify_freeze(
            data_dir,
            freeze_id,
            rerun=rerun,
            evidence=body.evidence,
            signals=body.signals,
            trades=body.trades,
            with_audit=body.with_audit,
            strategy_engine=engine,
        )


@router.post("/reproduce/{freeze_id}")
def reproduce_freeze_route(
    freeze_id: str,
    request: Request,
    req: VerifyRequest | None = None,
) -> dict[str, Any]:
    """一键复现：重跑回测 + 比对 + 追加 reproduce.jsonl，返回判定与 reproduce.jsonl 摘要。"""
    _require_freeze_id(freeze_id)
    data_dir = _data_dir(request)
    body = req or VerifyRequest()
    with _mapped_errors():
        return reproduce_freeze(
            data_dir,
            freeze_id,
            evidence=body.evidence,
            signals=body.signals,
            trades=body.trades,
            with_audit=body.with_audit,
        )


@router.get("/freezes")
def list_freezes(
    request: Request,
    limit: int = Query(default=_DEFAULT_LIMIT),
    offset: int = Query(default=0),
) -> dict[str, Any]:
    """分页列出冻结记录（按 created_at 倒序）。"""
    if limit < 0 or offset < 0:
        raise _error(ERROR_INVALID_REQUEST, "limit/offset 不能为负数", status_code=400)
    data_dir = _data_dir(request)
    with _mapped_errors():
        return list_freeze_index(data_dir, limit=limit, offset=offset)


@router.post("/diff")
def diff_rows(req: DiffRequest) -> dict[str, Any]:
    """两组信号行比对：按 (signal_date, symbol, side, signal_id) 对齐返回 missing/extra/changed。"""
    with _mapped_errors():
        return diff_rows_payload(req.expected, req.actual, scope=req.scope)



