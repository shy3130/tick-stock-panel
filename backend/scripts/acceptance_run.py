#!/usr/bin/env python
"""信号冻结 v1 真机验收脚本（独立运行，不依赖 pytest / 不依赖 pytest fixture）。

用法（仓库根目录）：
    python backend/scripts/acceptance_run.py

八步端到端链路（docs/signal_freeze_design.md §10.2 用例 3/4/5/13/18 的真机串联）：
  1. 建冻结 A（回测 evidence + 信号）
  2. 静态 verify A → identical
  3. 修改一个数据点 → verify → data_drift 且 differences.changed = 1
  4. 修改策略文件 → verify → code_diff
  5. 修改配置字段 → verify → config_diff
  6. 还原数据与策略 → verify → identical
  7. 对 A 执行 rerun=1 复现 → identical，reproduce.jsonl 新增一行
  8. 审计扫描干净冻结 B → 无 Issue

每一步打印步骤号、判定、耗时；任一步失败打印错误并以退出码 1 结束；
全部通过打印 "ALL 8 STEPS PASSED" 并以退出码 0 结束。
临时工作目录在 finally 中删除。

说明：第 7 步的 rerun=1 通过 `run_reproduce_pipeline(rerun_fn=...)` 注入重跑结果，
走的是与 `rerun_signal_freeze` 相同的 (evidence, signals) 契约，因此无需真实行情数据，
结果可重复。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import date
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def _missing_runtime() -> bool:
    try:
        import fastapi  # noqa: F401
        import polars  # noqa: F401
    except ImportError:
        return True
    return False


def _reexec_with_venv() -> int | None:
    """系统 python 缺依赖时，自动切换到 backend/.venv 解释器重跑本脚本。"""
    candidates = (
        BACKEND_DIR / ".venv" / "Scripts" / "python.exe",
        BACKEND_DIR / ".venv" / "bin" / "python",
    )
    current = Path(sys.executable).resolve()
    for candidate in candidates:
        if candidate.is_file() and candidate.resolve() != current:
            print(f"[bootstrap] 当前解释器缺少依赖，切换到 {candidate}", flush=True)
            return subprocess.run(
                [str(candidate), str(Path(__file__).resolve()), *sys.argv[1:]],
            ).returncode
    return None


if _missing_runtime():
    _code = _reexec_with_venv()
    if _code is None:
        print(
            "缺少运行依赖（polars/fastapi）；请使用 backend/.venv 解释器执行本脚本",
            file=sys.stderr,
        )
        sys.exit(1)
    sys.exit(_code)

from app.backtest import audit_bridge  # noqa: E402
from app.backtest.api import signal_freeze as freeze_api  # noqa: E402
from app.backtest.evidence import json_digest, runtime_version  # noqa: E402
from app.backtest.reproduce import read_reproduce_history  # noqa: E402
from app.backtest.reproduce_pipeline import run_reproduce_pipeline  # noqa: E402
from app.strategy.engine import StrategyEngine  # noqa: E402

TOTAL_STEPS = 8
RUN_ID = "012345abcd"
STRATEGY_ID = "demo"
STRATEGY_SOURCE = (
    "META = {'id': 'demo', 'name': '演示策略', "
    "'params': [{'id': 'lookback', 'type': 'int', 'default': 5}]}\n"
    "ENTRY_SIGNALS = ['sig_a']\n"
    "\n"
    "def filter(panel, params):\n"
    "    return panel['close'] > 0\n"
)


class AcceptanceStepError(AssertionError):
    """验收步骤判定失败。"""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise AcceptanceStepError(message)


def _signals(*, first_score: float = 87.5) -> list[dict]:
    return [
        {
            "signal_date": "2024-01-05", "symbol": "600000.SH", "side": "buy",
            "signal_id": "sig_a", "score": first_score, "price": 10.23456, "reason": "signal",
        },
        {
            "signal_date": "2024-01-05", "symbol": "000001.SZ", "side": "buy",
            "signal_id": "sig_a", "score": 71.2, "price": 9.87, "reason": "signal",
        },
        {
            "signal_date": "2024-01-08", "symbol": "600000.SH", "side": "sell",
            "signal_id": "sig_exit", "score": 0, "price": 9.5, "reason": "signal",
        },
    ]


def _config(**overrides) -> dict:
    from app.backtest.strategy import StrategyBacktestConfig, StrategyBacktestService

    values = {
        "strategy_id": STRATEGY_ID,
        "symbols": None,
        "start": date(2024, 1, 1),
        "end": date(2024, 2, 1),
        "params": {"lookback": 5},
        "overrides": {"score_min": 60},
        "slippage_bps": 5.0,
    }
    values.update(overrides)
    return StrategyBacktestService._config_to_dict(StrategyBacktestConfig(**values))


def _evidence(
    work_dir: Path,
    engine: StrategyEngine,
    *,
    data_sha: str = "d" * 64,
    config: dict | None = None,
) -> dict:
    snapshot = freeze_api.load_strategy_snapshot(work_dir, STRATEGY_ID, strategy_engine=engine)
    if snapshot is None:
        raise RuntimeError(f"无法加载策略快照: {STRATEGY_ID}")
    config = _config() if config is None else config
    datasets = {
        "daily_base": {
            "sha256": data_sha,
            "rows": 12,
            "symbols": 2,
            "start": "2024-01-01",
            "end": "2024-01-12",
            "fields": {"close": "f" * 64},
        },
    }
    return {
        "schema_version": 1,
        "run_id": RUN_ID,
        "created_at": "2026-12-25T00:00:00+00:00",
        "runtime": runtime_version(),
        "config": config,
        "config_sha256": json_digest(config),
        "strategy": snapshot,
        "data": {
            "sha256": json_digest({name: item["sha256"] for name, item in sorted(datasets.items())}),
            "origin": "local_normalized_snapshot",
            "asset_type": "stock",
            "daily_price_basis": "qfq",
            "datasets": datasets,
        },
    }


def _with_data_sha(evidence: dict, data_sha: str) -> dict:
    changed = json.loads(json.dumps(evidence))
    changed["data"]["datasets"]["daily_base"]["sha256"] = data_sha
    changed["data"]["sha256"] = json_digest({
        name: item["sha256"]
        for name, item in sorted(changed["data"]["datasets"].items())
    })
    return changed


def _with_config(evidence: dict, config: dict) -> dict:
    changed = json.loads(json.dumps(evidence))
    changed["config"] = config
    changed["config_sha256"] = json_digest(config)
    return changed


def _prepare(work_dir: Path) -> dict:
    strategy_path = work_dir / "strategies" / "custom" / f"{STRATEGY_ID}.py"
    strategy_path.parent.mkdir(parents=True, exist_ok=True)
    strategy_path.write_text(STRATEGY_SOURCE, encoding="utf-8")
    engine = StrategyEngine(
        strategy_dirs=[work_dir / "strategies" / "custom"],
        override_loader=lambda _sid: None,
    )
    evidence = _evidence(work_dir, engine)
    return {
        "work_dir": work_dir,
        "strategy_path": strategy_path,
        "engine": engine,
        "evidence": evidence,
        "signals": _signals(),
        "freeze_id": None,
        "signal_sha256": None,
    }


def _verify(state: dict, **kwargs) -> dict:
    return freeze_api.verify_freeze(
        state["work_dir"], state["freeze_id"], strategy_engine=state["engine"], **kwargs,
    )


# ---------------------------------------------------------------------------
# 八步验收
# ---------------------------------------------------------------------------


def _step1(state: dict) -> str:
    result = freeze_api.create_signal_freeze(state["work_dir"], {
        "evidence": state["evidence"],
        "signal_source": "explicit",
        "signals": state["signals"],
        "scope": "daily_signals",
        "source": "backtest_evidence",
        "run_id": RUN_ID,
    })
    _require(result["created"] is True, "冻结 A 应为新建（created=true）")
    freeze_id = result["freeze_id"]
    target = state["work_dir"] / "signal_freezes" / freeze_id
    _require(
        (target / "freeze.json").is_file() and (target / "signals.json").is_file(),
        "冻结快照文件缺失",
    )
    state["freeze_id"] = freeze_id
    state["signal_sha256"] = result["signal_sha256"]
    return (
        f"freeze_id={freeze_id[:12]}… signal_sha256={result['signal_sha256'][:12]}… "
        f"rows={result['row_count']}"
    )


def _step2(state: dict) -> str:
    result = _verify(state)
    _require(result["status"] == "identical", f"期望 identical，实际 {result['status']}")
    _require(result["signal_match"] is True, "signal_match 应为 true")
    return f"status={result['status']} runtime_match={result['runtime_match']}"


def _step3(state: dict) -> str:
    changed_evidence = _with_data_sha(state["evidence"], "e" * 64)
    changed_signals = _signals(first_score=99.0)
    result = _verify(state, evidence=changed_evidence, signals=changed_signals)
    differences = result.get("differences") or {}
    _require(result["status"] == "data_drift", f"期望 data_drift，实际 {result['status']}")
    _require(
        differences.get("changed") == 1,
        f"期望 differences.changed=1，实际 {differences.get('changed')}",
    )
    return f"status={result['status']} differences.changed={differences.get('changed')}"


def _step4(state: dict) -> str:
    state["strategy_path"].write_text(
        STRATEGY_SOURCE + "\n# changed by acceptance_run\n", encoding="utf-8",
    )
    result = _verify(state)
    _require(result["status"] == "code_diff", f"期望 code_diff，实际 {result['status']}")
    _require(result["code_match"] is False, "code_match 应为 false")
    return f"status={result['status']} code_match={result['code_match']}"


def _step5(state: dict) -> str:
    changed_evidence = _with_config(state["evidence"], _config(slippage_bps=9.0))
    result = _verify(state, evidence=changed_evidence, signals=state["signals"])
    _require(result["status"] == "config_diff", f"期望 config_diff，实际 {result['status']}")
    _require(result["config_match"] is False, "config_match 应为 false")
    return f"status={result['status']} config_match={result['config_match']}"


def _step6(state: dict) -> str:
    state["strategy_path"].write_text(STRATEGY_SOURCE, encoding="utf-8")
    result = _verify(state, evidence=state["evidence"], signals=state["signals"])
    _require(result["status"] == "identical", f"期望 identical，实际 {result['status']}")
    _require(result["data_match"] is True and result["code_match"] is True, "还原后 data/code 应匹配")
    return f"status={result['status']} data_match={result['data_match']} code_match={result['code_match']}"


def _step7(state: dict) -> str:
    work_dir = state["work_dir"]
    freeze_id = state["freeze_id"]
    before = len(read_reproduce_history(freeze_id, limit=1_000_000, data_dir=work_dir))
    result = run_reproduce_pipeline(
        freeze_id,
        data_dir=work_dir,
        rerun=True,
        strategy_engine=state["engine"],
        rerun_fn=lambda _freeze, _resolved: (state["evidence"], state["signals"]),
    )
    after = len(read_reproduce_history(freeze_id, limit=1_000_000, data_dir=work_dir))
    _require(result["status"] == "identical", f"期望 identical，实际 {result['status']}")
    _require(result["rerun_source"] == "worker", f"期望 rerun_source=worker，实际 {result['rerun_source']}")
    _require(after == before + 1, f"期望 reproduce.jsonl 新增一行，实际 {before} → {after}")
    return (
        f"status={result['status']} rerun_source={result['rerun_source']} "
        f"reproduce_lines={before}→{after}"
    )


def _step8(state: dict) -> str:
    work_dir = state["work_dir"]
    clean_evidence = _evidence(work_dir, state["engine"], config=_config(slippage_bps=6.0))
    result = freeze_api.create_signal_freeze(work_dir, {
        "evidence": clean_evidence,
        "signal_source": "explicit",
        "signals": state["signals"],
        "scope": "daily_signals",
        "source": "backtest_evidence",
        "run_id": RUN_ID,
    })
    clean_id = result["freeze_id"]
    _require(clean_id != state["freeze_id"], "干净冻结 B 应与冻结 A 不同号")
    issues = audit_bridge.scan_for_issues(clean_id, data_dir=work_dir)
    _require(issues == [], f"期望无 Issue，实际 {issues}")
    return f"freeze_id={clean_id[:12]}… issues={len(issues)}"


STEPS = (
    ("建冻结 A（回测 evidence + 信号）", _step1),
    ("静态 verify A → identical", _step2),
    ("修改一个数据点 → data_drift + differences.changed=1", _step3),
    ("修改策略文件 → code_diff", _step4),
    ("修改配置字段 → config_diff", _step5),
    ("还原数据与策略 → identical", _step6),
    ("对 A 执行 rerun=1 复现 → identical + reproduce.jsonl 新增一行", _step7),
    ("审计扫描干净冻结 B → 无 Issue", _step8),
)


def _run_step(index: int, title: str, fn, state: dict) -> bool:
    started = time.perf_counter()
    try:
        verdict = fn(state)
    except Exception as exc:  # noqa: BLE001 — 验收脚本汇总失败并给出退出码 1
        elapsed = time.perf_counter() - started
        print(
            f"STEP {index}/{TOTAL_STEPS} FAIL | {title} | "
            f"{type(exc).__name__}: {exc} | {elapsed:.3f}s",
            flush=True,
        )
        traceback.print_exc()
        return False
    elapsed = time.perf_counter() - started
    print(
        f"STEP {index}/{TOTAL_STEPS} PASS | {title} | {verdict} | {elapsed:.3f}s",
        flush=True,
    )
    return True


def _run_all(work_dir: Path) -> int:
    try:
        state = _prepare(work_dir)
    except Exception as exc:  # noqa: BLE001
        print(f"SETUP FAIL | {type(exc).__name__}: {exc}", flush=True)
        traceback.print_exc()
        return 1
    for index, (title, fn) in enumerate(STEPS, start=1):
        if not _run_step(index, title, fn, state):
            print("ACCEPTANCE FAILED", flush=True)
            return 1
    print("ALL 8 STEPS PASSED", flush=True)
    return 0


def main() -> int:
    work_dir = Path(tempfile.mkdtemp(prefix="signal-freeze-acceptance-"))
    try:
        return _run_all(work_dir)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        if work_dir.exists():
            print(f"[WARN] 临时目录未能删除: {work_dir}", file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
