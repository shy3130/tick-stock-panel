"""一键复现八步流程编排（v1）。

设计依据：docs/signal_freeze_design.md §7（verify 详细步骤）与 §3.4（7 档判定优先级）。

八步：
  ① 装载冻结（load_signal_freeze + signals.json）
  ② 静态预检（策略代码 / 配置 / 数据指纹）
  ③ 重建配置（按 dataclass 字段白名单 + params 归一化）
  ④ 重建策略视图（definition_versions + meta/children 快照）
  ⑤ 重跑（rerun=1 走 worker；rerun=0 纯静态，不触发回测引擎）
  ⑥ 重算 signal_sha256
  ⑦ diff_signal_rows 比对
  ⑧ 写入判定 + 归档（reproduce.jsonl）

每步异常都会写一条 status=error 的归档记录并阻断后续步骤。
判定优先级固定：code_diff → config_diff → data_drift → signal_diff →
identical → identical_runtime_diff → error。
"""
from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.backtest import signal_freeze as sf
from app.backtest.api import signal_freeze as freeze_api
from app.backtest.evidence import json_digest
from app.backtest.reproduce import (
    VERDICT_PRIORITY,
    ReproduceRecord,
    append_reproduce_entry,
    read_reproduce_history,
)

__all__ = [
    "PIPELINE_STEPS",
    "VERDICT_PRIORITY",
    "run_reproduce_pipeline",
]

PIPELINE_STEPS = (
    "load_freeze",
    "static_precheck",
    "rebuild_config",
    "rebuild_strategy_view",
    "rerun",
    "signal_sha256",
    "signal_diff",
    "verdict_archive",
)

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_MISSING_SHA = "0" * 64

RerunFn = Callable[[Mapping[str, Any], Path], tuple[dict, list]]


def _empty_differences() -> dict[str, Any]:
    return {
        "missing": 0,
        "extra": 0,
        "changed": 0,
        "examples": {"missing": [], "extra": [], "changed": []},
    }


def _sha(value: Any) -> str | None:
    return value if isinstance(value, str) and _SHA256.fullmatch(value) else None


def _runtime_view(raw: Any) -> dict[str, Any]:
    return sf._runtime_view(raw)


def _runtime_digest(raw: Any) -> str | None:
    if not isinstance(raw, Mapping):
        return None
    try:
        return json_digest(_runtime_view(raw))
    except (TypeError, ValueError):
        return None


def _candidate_hashes(evidence: Mapping[str, Any]) -> dict[str, str | None]:
    strategy = evidence.get("strategy")
    data = evidence.get("data")
    config_sha = _sha(evidence.get("config_sha256"))
    if config_sha is None and isinstance(evidence.get("config"), Mapping):
        config_sha = json_digest(evidence["config"])
    return {
        "code_hash": _sha(strategy.get("sha256")) if isinstance(strategy, Mapping) else None,
        "data_hash": _sha(data.get("sha256")) if isinstance(data, Mapping) else None,
        "config_hash": config_sha,
        "runtime_hash": _runtime_digest(evidence.get("runtime")),
    }


def _config_digest(cfg: Any, strategy_def: Any | None) -> str:
    from app.backtest.strategy import StrategyBacktestService

    effective = StrategyBacktestService._config_to_dict(cfg)
    if strategy_def is not None:
        effective["params"] = StrategyBacktestService._normalize_params(
            cfg.params or {}, strategy_def,
        )
    return json_digest(effective)


def _load_signal_rows(resolved: Path, freeze_id: str) -> list[list]:
    target = resolved / "signal_freezes" / freeze_id / "signals.json"
    document = json.loads(target.read_text(encoding="utf-8"))
    rows = document.get("rows") if isinstance(document, Mapping) else None
    if not isinstance(rows, list):
        raise ValueError("signals.json 缺少 rows")
    return [list(row) for row in rows]


def _canonical_rows(signals: Any, scope: str) -> list[list]:
    items = list(signals)
    if items and not isinstance(items[0], Mapping):
        items = [dict(zip(sf.SIGNAL_COLUMNS, row, strict=False)) for row in items]
    return sf.canonical_signal_rows(items, scope=scope)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _expected_hashes(freeze: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(freeze, Mapping):
        return {}
    try:
        return {
            "data_hash": freeze["data"]["sha256"],
            "code_hash": freeze["strategy"]["sha256"],
            "config_hash": freeze["config"]["sha256"],
            "signal_hash": freeze["signal"]["sha256"],
            "runtime_hash": json_digest(freeze["runtime"]),
        }
    except (KeyError, TypeError, ValueError):
        return {}


def _freeze_version(freeze: Mapping[str, Any] | None) -> int:
    if isinstance(freeze, Mapping):
        try:
            return int(freeze.get("schema_version") or 1)
        except (TypeError, ValueError):
            return 1
    return 1


def _archive_error(
    *,
    freeze_id: str,
    resolved: Path,
    rerun_source: str,
    command: str,
    started_at: str,
    started_mono: float,
    step: str,
    exc: BaseException,
    freeze: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    finished_at = _now_iso()
    expected = _expected_hashes(freeze)
    record = ReproduceRecord(
        freeze_id=freeze_id,
        freeze_version=_freeze_version(freeze),
        status="error",
        verdict="error",
        rerun_source=rerun_source,
        command=command,
        started_at=started_at,
        finished_at=finished_at,
        elapsed_s=round(time.perf_counter() - started_mono, 6),
        data_hash=expected.get("data_hash"),
        code_hash=expected.get("code_hash"),
        config_hash=expected.get("config_hash"),
        signal_hash=expected.get("signal_hash"),
        runtime_hash=expected.get("runtime_hash"),
        differences=_empty_differences(),
        issues=[],
        created_at=finished_at,
        expected=expected,
        matches={
            "code_match": False,
            "config_match": False,
            "data_match": False,
            "signal_match": False,
            "runtime_match": False,
        },
        error=f"{step}: {type(exc).__name__}: {exc}",
    ).to_dict()
    append_reproduce_entry(freeze_id, record, data_dir=resolved)
    return record


def _verdict(
    *,
    code_match: bool,
    config_match: bool,
    data_match: bool,
    signal_match: bool,
    runtime_match: bool,
) -> str:
    """§3.4 固定优先级：code → config → data → signal → identical → identical_runtime_diff。"""
    if not code_match:
        return "code_diff"
    if not config_match:
        return "config_diff"
    if not data_match:
        return "data_drift"
    if not signal_match:
        return "signal_diff"
    if runtime_match:
        return "identical"
    return "identical_runtime_diff"


def run_reproduce_pipeline(
    freeze_id: str,
    *,
    data_dir: Path | str | None = None,
    rerun: bool = False,
    evidence: Mapping[str, Any] | None = None,
    signals: Sequence[Any] | None = None,
    trades: Sequence[Any] | None = None,
    with_audit: bool = False,
    strategy_engine: Any | None = None,
    rerun_fn: RerunFn | None = None,
) -> dict[str, Any]:
    """按 §7 八步执行一次复现，写入 reproduce.jsonl 并返回归档记录。

    - ``rerun=False``：纯静态路径，不触发回测引擎/worker；可传 ``evidence``/``signals``/
      ``trades`` 作为候选当前状态参与比对，否则以冻结记录自身指纹做静态预检。
    - ``rerun=True``：预检通过后复用 ``app.backtest.api.signal_freeze.rerun_signal_freeze``
      （内部走既有 worker 接口 ``make_worker_task`` + ``run_worker_task``）真实重跑。
    """
    sf._validate_freeze_id(freeze_id)
    resolved = sf._resolved(Path(data_dir)) if data_dir is not None else sf._resolved(
        sf._default_data_dir(),
    )
    command = sf.reproduce_command(freeze_id, data_dir=resolved)
    started_at = _now_iso()
    started_mono = time.perf_counter()
    if evidence is not None and not isinstance(evidence, Mapping):
        raise ValueError("evidence 必须是对象")
    candidate = dict(evidence) if isinstance(evidence, Mapping) else None
    if signals is not None and (isinstance(signals, (str, bytes)) or not isinstance(signals, Sequence)):
        raise ValueError("signals 必须是数组")
    if trades is not None and (isinstance(trades, (str, bytes)) or not isinstance(trades, Sequence)):
        raise ValueError("trades 必须是数组")
    rerun_source = (
        "worker" if rerun
        else "candidate" if (candidate is not None or signals is not None or trades is not None)
        else "static"
    )

    # ① 装载冻结 + 信号快照
    freeze: dict[str, Any] | None = None
    expected_rows: list[list]
    try:
        freeze = sf.load_signal_freeze(resolved, freeze_id)
        expected_rows = _load_signal_rows(resolved, freeze_id)
    except Exception as exc:  # noqa: BLE001 — 步骤失败写 error 归档并阻断
        return _archive_error(
            freeze_id=freeze_id, resolved=resolved, rerun_source=rerun_source,
            command=command, started_at=started_at, started_mono=started_mono,
            step="load_freeze", exc=exc, freeze=freeze,
        )

    expected = _expected_hashes(freeze)
    scope = str(freeze["scope"])
    source = str(freeze["source"])
    columns = list(freeze["signal"]["columns"])

    # ② 静态预检：策略定义指纹（code）与磁盘当前策略视图
    strategy_id = freeze_api._freeze_strategy_id(freeze)
    strategy_def = None
    strategy_snapshot: dict[str, Any] | None = None
    try:
        engine = (
            strategy_engine if strategy_engine is not None
            else freeze_api.load_strategy_engine(resolved)
        )
        if strategy_id is not None and engine.has(strategy_id):
            strategy_def = engine.get(strategy_id)
            strategy_snapshot = freeze_api.load_strategy_snapshot(
                resolved, strategy_id, strategy_engine=engine,
            )
    except Exception:  # noqa: BLE001 — 策略已删除/无法加载 → 按代码变更处理（code_diff）
        strategy_def = None
        strategy_snapshot = None

    # ③ 重建配置（字段白名单 + start/end 日期 + params 归一化）
    try:
        rebuilt_cfg = freeze_api._rebuild_config(freeze, strategy_def)
        rebuilt_config_sha = _config_digest(rebuilt_cfg, strategy_def)
    except Exception as exc:  # noqa: BLE001 — 设计 §7：重建失败 → error，不重算
        return _archive_error(
            freeze_id=freeze_id, resolved=resolved, rerun_source=rerun_source,
            command=command, started_at=started_at, started_mono=started_mono,
            step="rebuild_config", exc=exc, freeze=freeze,
        )

    # ④ 重建策略视图（definition_versions + meta/children）
    try:
        rebuilt_code_sha = (
            strategy_snapshot["sha256"]
            if isinstance(strategy_snapshot, Mapping)
            and isinstance(strategy_snapshot.get("sha256"), str)
            else _MISSING_SHA
        )
        from app.backtest import evidence as evidence_mod

        runtime_now = evidence_mod.runtime_version()
        runtime_now_hash = _runtime_digest(runtime_now) or ""
    except Exception as exc:  # noqa: BLE001
        return _archive_error(
            freeze_id=freeze_id, resolved=resolved, rerun_source=rerun_source,
            command=command, started_at=started_at, started_mono=started_mono,
            step="rebuild_strategy_view", exc=exc, freeze=freeze,
        )

    changed_during_run = bool(freeze["strategy"].get("changed_during_run"))
    rebuilt_code_match = (
        strategy_snapshot is not None
        and not changed_during_run
        and rebuilt_code_sha == expected.get("code_hash")
    )
    rebuilt_config_match = rebuilt_config_sha == expected.get("config_hash")

    # ⑤ 重跑 / 候选状态 / 纯静态
    try:
        if rerun:
            if not rebuilt_code_match or not rebuilt_config_match:
                # 代码/配置预检不通过：阻断 worker 重跑，直接给 code_diff / config_diff。
                code_hash = rebuilt_code_sha
                config_hash = rebuilt_config_sha
                data_hash = str(expected.get("data_hash") or "")
                runtime_hash = runtime_now_hash
                code_match = rebuilt_code_match
                config_match = rebuilt_config_match
                data_match = True
                runtime_match = runtime_hash == expected.get("runtime_hash")
                signal_hash = str(expected.get("signal_hash") or "")
                signal_match = True
                differences = _empty_differences()
            else:
                runner: RerunFn = rerun_fn if rerun_fn is not None else freeze_api.rerun_signal_freeze
                rerun_evidence, rerun_signals = runner(freeze, resolved)
                if not isinstance(rerun_evidence, Mapping):
                    raise ValueError("rerun 未返回 evidence")
                hashes = _candidate_hashes(rerun_evidence)
                code_hash = hashes["code_hash"] or rebuilt_code_sha
                config_hash = hashes["config_hash"] or rebuilt_config_sha
                data_hash = hashes["data_hash"] or str(expected.get("data_hash") or "")
                runtime_hash = hashes["runtime_hash"] or runtime_now_hash
                code_match = rebuilt_code_match and code_hash == expected.get("code_hash")
                config_match = rebuilt_config_match and config_hash == expected.get("config_hash")
                data_match = data_hash == expected.get("data_hash")
                runtime_match = runtime_hash == expected.get("runtime_hash")
                actual_rows = _canonical_rows(rerun_signals, scope)
                signal_hash = sf.signal_output_sha256(
                    actual_rows, source=source, scope=scope, columns=columns,
                )
                signal_match = signal_hash == expected.get("signal_hash")
                differences = (
                    _empty_differences() if signal_match
                    else sf.diff_signal_rows(expected_rows, actual_rows)
                )
        else:
            if candidate is not None:
                hashes = _candidate_hashes(candidate)
                code_hash = hashes["code_hash"] or rebuilt_code_sha
                config_hash = hashes["config_hash"] or rebuilt_config_sha
                data_hash = hashes["data_hash"] or str(expected.get("data_hash") or "")
                runtime_hash = hashes["runtime_hash"] or runtime_now_hash
                code_match = rebuilt_code_match and code_hash == expected.get("code_hash")
                config_match = rebuilt_config_match and config_hash == expected.get("config_hash")
                data_match = data_hash == expected.get("data_hash")
                runtime_match = runtime_hash == expected.get("runtime_hash")
            else:
                # 纯静态：无候选 evidence/worker 时，数据层只能沿用冻结指纹（无法感知漂移）。
                code_hash = rebuilt_code_sha
                config_hash = rebuilt_config_sha
                data_hash = str(expected.get("data_hash") or "")
                runtime_hash = runtime_now_hash
                code_match = rebuilt_code_match
                config_match = rebuilt_config_match
                data_match = True
                runtime_match = runtime_hash == expected.get("runtime_hash")

            actual_signals: Any | None = None
            if signals is not None:
                actual_signals = signals
            elif trades is not None:
                actual_signals = sf.signal_rows_from_trades(list(trades), scope=scope)
            if actual_signals is None:
                signal_hash = str(expected.get("signal_hash") or "")
                signal_match = True
                differences = _empty_differences()
            else:
                actual_rows = _canonical_rows(actual_signals, scope)
                signal_hash = sf.signal_output_sha256(
                    actual_rows, source=source, scope=scope, columns=columns,
                )
                signal_match = signal_hash == expected.get("signal_hash")
                differences = (
                    _empty_differences() if signal_match
                    else sf.diff_signal_rows(expected_rows, actual_rows)
                )
    except Exception as exc:  # noqa: BLE001 — 步骤失败写 error 归档并阻断
        return _archive_error(
            freeze_id=freeze_id, resolved=resolved, rerun_source=rerun_source,
            command=command, started_at=started_at, started_mono=started_mono,
            step="rerun" if rerun else "signal_compare", exc=exc, freeze=freeze,
        )

    status = _verdict(
        code_match=code_match,
        config_match=config_match,
        data_match=data_match,
        signal_match=signal_match,
        runtime_match=runtime_match,
    )
    finished_at = _now_iso()
    elapsed_s = round(time.perf_counter() - started_mono, 6)

    # ⑧ 审计扫描（可选）+ 写入判定 + 归档
    issues: list[dict[str, Any]] = []
    if with_audit:
        try:
            from app.backtest.audit_bridge import scan_for_issues

            history = read_reproduce_history(
                freeze_id, limit=1_000_000, offset=0, data_dir=resolved,
            )
            current = {
                "freeze_id": freeze_id,
                "status": status,
                "verdict": status,
                "created_at": finished_at,
            }
            issues = scan_for_issues(
                freeze_id, data_dir=resolved, record=freeze, history=[current, *history],
            )
        except Exception:  # noqa: BLE001 — 审计是旁路，不阻塞复现判定
            issues = []

    record = ReproduceRecord(
        freeze_id=freeze_id,
        freeze_version=_freeze_version(freeze),
        status=status,
        verdict=status,
        rerun_source=rerun_source,
        command=command,
        started_at=started_at,
        finished_at=finished_at,
        elapsed_s=elapsed_s,
        data_hash=data_hash,
        code_hash=code_hash,
        config_hash=config_hash,
        signal_hash=signal_hash,
        runtime_hash=runtime_hash,
        differences=differences,
        issues=issues,
        created_at=finished_at,
        expected=expected,
        matches={
            "code_match": bool(code_match),
            "config_match": bool(config_match),
            "data_match": bool(data_match),
            "signal_match": bool(signal_match),
            "runtime_match": bool(runtime_match),
        },
        error=None,
    ).to_dict()
    append_reproduce_entry(freeze_id, record, data_dir=resolved)
    return record
