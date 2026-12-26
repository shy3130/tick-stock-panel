"""信号冻结 v1 验收测试套件（docs/signal_freeze_design.md §10.2 用例 1-20）。

全部 20 条用例各对应一个测试函数并带 `@pytest.mark.acceptance` 标记；每个断言旁标注
设计文档章节号（`# §10.2 用例 N`）：
- 用例 1-8：核心模块（规范化 / 哈希 / 构建 / 存储 / 比对 / verify）；
- 用例 9-12：接口层（幂等 / run_id 与 audit / 审计不可用降级 / 受保护文件零改动）；
- 用例 13-20：复现链路 + 审计桥接（reproduce_pipeline / reproduce / audit_bridge）。

与设计稿的已实现口径说明（详见 docs/signal_freeze_v1_acceptance_report.md「已知局限」）：
- 用例 9：v1 接口层用「内容寻址幂等」实现设计 §6.2 的幂等语义——同 body 重放 200、
  同输入身份异内容 409（signalFreeze.idCollision）、写锁被占用 409（signalFreeze.locked）；
  未实现基于 Idempotency-Key 头的 pending/conflict 双键表。
- 用例 10：audit 摘要由调用方经 `build_freeze_record(audit=...)` 传入（含 audit_sha256），
  v1 不代算；run_id 无 evidence 的 404 由平台既有
  `GET /api/backtest/strategy/runs/{run_id}/evidence` 承担。
"""
from __future__ import annotations

import contextlib
import json
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.backtest import audit_bridge as bridge
from app.backtest import reproduce as reproduce_store
from app.backtest import signal_freeze as sf
from app.backtest.api import reproduce as reproduce_api
from app.backtest.api import router as backtest_api_router
from app.backtest.api import signal_freeze as freeze_api
from app.backtest.evidence import json_digest, runtime_version
from app.backtest.reproduce_pipeline import run_reproduce_pipeline
from app.strategy.engine import StrategyEngine

REPO_ROOT = Path(__file__).resolve().parents[3]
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

# §10.2 用例 12：明确不动的现有模块（设计 §9.1）
PROTECTED_EXISTING = (
    "backend/app/backtest/evidence.py",
    "backend/app/api/backtest.py",
    "backend/app/backtest/engine.py",
    "backend/app/backtest/strategy.py",
    "backend/app/backtest/matrix.py",
    "backend/app/backtest/worker.py",
)

# §10.2 用例 18：quant-signal-audit 5 类红旗（§8.1）
RED_FLAGS = [
    {"type": "DATA_MISMATCH", "code": "600000", "level": "-", "msg": "三级末日不齐"},
    {"type": "BI_STALE", "code": "600000", "level": "day", "msg": "末笔滞后 47 根"},
    {"type": "NOISE", "code": "000001", "level": "5min", "msg": "末笔幅度 0.50%<1.5%"},
    {"type": "DIVERGE", "code": "000001", "level": "day", "msg": "末笔=up 但近20根斜率 -0.42"},
    {"type": "ALGO_INCONSISTENT", "code": "300750", "level": "30min/5min", "msg": "方向矛盾"},
]


# ---------------------------------------------------------------------------
# 夹具与数据构造
# ---------------------------------------------------------------------------


def _write_strategy(data_dir: Path, source: str = STRATEGY_SOURCE) -> Path:
    path = data_dir / "strategies" / "custom" / f"{STRATEGY_ID}.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    return path


def _engine(data_dir: Path) -> StrategyEngine:
    return StrategyEngine(
        strategy_dirs=[data_dir / "strategies" / "custom"],
        override_loader=lambda _sid: None,
    )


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


def _strategy_snapshot(data_dir: Path, *, engine: StrategyEngine | None = None) -> dict:
    snapshot = freeze_api.load_strategy_snapshot(
        data_dir, STRATEGY_ID, strategy_engine=engine if engine is not None else _engine(data_dir),
    )
    assert snapshot is not None
    return snapshot


def _evidence(
    data_dir: Path,
    *,
    data_sha: str = "d" * 64,
    config: dict | None = None,
    strategy: dict | None = None,
    runtime: dict | None = None,
) -> dict:
    config = _config() if config is None else config
    strategy = _strategy_snapshot(data_dir) if strategy is None else strategy
    runtime = runtime_version() if runtime is None else runtime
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
        "runtime": runtime,
        "config": config,
        "config_sha256": json_digest(config),
        "strategy": strategy,
        "data": {
            "sha256": json_digest({name: item["sha256"] for name, item in sorted(datasets.items())}),
            "origin": "local_normalized_snapshot",
            "asset_type": "stock",
            "daily_price_basis": "qfq",
            "datasets": datasets,
        },
    }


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


def _build(
    data_dir: Path,
    evidence: dict | None = None,
    *,
    signals=None,
    audit: dict | None = None,
    run_id: str = RUN_ID,
) -> tuple[dict, list[list]]:
    evidence = _evidence(data_dir) if evidence is None else evidence
    return sf.build_freeze_record(
        anchor=sf.evidence_anchor(evidence),
        signals=_signals() if signals is None else signals,
        scope="daily_signals",
        source="backtest_evidence",
        run_id=run_id,
        audit=audit,
        signal_source="explicit",
        data_dir=data_dir,
    )


def _save_freeze(
    data_dir: Path,
    *,
    data_sha: str = "d" * 64,
    config: dict | None = None,
    signals: list[dict] | None = None,
    audit: dict | None = None,
) -> tuple[str, dict, dict]:
    evidence = _evidence(data_dir, data_sha=data_sha, config=config)
    record, rows = _build(data_dir, evidence, signals=signals, audit=audit)
    sf.save_signal_freeze(data_dir, record, rows)
    return record["freeze_id"], record, evidence


def _create_payload(data_dir: Path, *, signals: list[dict] | None = None, **evidence_kwargs) -> dict:
    evidence = _evidence(data_dir, **evidence_kwargs)
    return {
        "evidence": evidence,
        "signal_source": "explicit",
        "signals": _signals() if signals is None else signals,
        "scope": "daily_signals",
        "source": "backtest_evidence",
        "run_id": RUN_ID,
    }


def _api_client(tmp_path: Path) -> TestClient:
    app = FastAPI()
    app.include_router(backtest_api_router)
    app.include_router(reproduce_api.router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    return TestClient(app)


def _history_lines(data_dir: Path, freeze_id: str) -> list[str]:
    path = data_dir / "signal_freezes" / freeze_id / "reproduce.jsonl"
    if not path.is_file():
        return []
    return path.read_text(encoding="utf-8").splitlines()


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )


# ---------------------------------------------------------------------------
# 用例 1-8：核心模块
# ---------------------------------------------------------------------------


@pytest.mark.acceptance
def test_case01_same_evidence_and_signals_same_freeze_id_and_signal_sha256(tmp_path):
    _write_strategy(tmp_path)
    evidence = _evidence(tmp_path)
    first, first_rows = _build(tmp_path, evidence)
    second, second_rows = _build(tmp_path, evidence)

    # §10.2 用例 1：同一 evidence + 同一信号 → 两次 build_freeze_record 得同一 freeze_id 与 signal_sha256
    assert first["freeze_id"] == second["freeze_id"]  # §10.2 用例 1
    assert first["signal"]["sha256"] == second["signal"]["sha256"]  # §10.2 用例 1
    assert first_rows == second_rows  # §10.2 用例 1

    # §3.2：runtime 与 run_id 不进入 freeze_id
    other_runtime = {**evidence["runtime"], "python": "9.9.9", "code_sha256": "e" * 64}
    third, _ = _build(tmp_path, _evidence(tmp_path, runtime=other_runtime), run_id="fedcba9876")
    assert third["freeze_id"] == first["freeze_id"]  # §3.2 freeze_id 不含 runtime / run_id
    assert third["signal"]["sha256"] == first["signal"]["sha256"]  # §3.2


@pytest.mark.acceptance
def test_case02_shuffled_rows_and_columns_same_signal_sha256(tmp_path):
    _write_strategy(tmp_path)
    evidence = _evidence(tmp_path)
    base, base_rows = _build(tmp_path, evidence)

    rows = _signals()
    shuffled = [dict(reversed(list(row.items()))) for row in reversed(rows)]
    shuffled.append({
        "symbol": " 600000.sh ", "signal_date": "2024-01-05T09:35:00", "side": "BUY",
        "signal_id": "sig_a", "score": 87.5000000001, "price": 10.23456,
        "reason": "signal", "extra_column": "忽略",
    })
    shuffled.append(dict(rows[0]))  # 重复行：去重保留最后一条
    record, canonical = _build(tmp_path, evidence, signals=shuffled)

    # §10.2 用例 2：行序打乱 / 列顺序不同但值相同 → 规范化后同一 signal_sha256
    assert record["signal"]["sha256"] == base["signal"]["sha256"]  # §10.2 用例 2
    assert canonical == base_rows  # §10.2 用例 2

    frame = pl.DataFrame(rows).select(list(reversed(sf.SIGNAL_COLUMNS))).reverse()
    frame_record, frame_rows = _build(tmp_path, evidence, signals=frame)
    assert frame_record["signal"]["sha256"] == base["signal"]["sha256"]  # §10.2 用例 2
    assert frame_rows == base_rows  # §10.2 用例 2


@pytest.mark.acceptance
def test_case03_data_point_change_changes_freeze_id_and_verify_data_drift(tmp_path):
    _write_strategy(tmp_path)
    freeze_id, _record, evidence = _save_freeze(tmp_path)

    changed = _evidence(tmp_path, data_sha="e" * 64)
    # §10.2 用例 3：任一数据点变化 → evidence.data.sha256 变 → freeze_id 变
    assert changed["data"]["sha256"] != evidence["data"]["sha256"]  # §10.2 用例 3
    assert _build(tmp_path, changed)[0]["freeze_id"] != freeze_id  # §10.2 用例 3

    # §10.2 用例 3：用旧冻结 verify 返回 data_drift，不得返回 identical
    result = sf.verify_signal_freeze(
        tmp_path, freeze_id, rerun=lambda _freeze: (changed, _signals()),
    )
    assert result["status"] == "data_drift"  # §10.2 用例 3
    assert result["status"] != "identical"  # §10.2 用例 3
    assert result["data_match"] is False  # §10.2 用例 3
    assert result["code_match"] is True and result["config_match"] is True  # §3.4 判定优先级

    # 对照组：同一 evidence verify → identical
    same = sf.verify_signal_freeze(
        tmp_path, freeze_id, rerun=lambda _freeze: (evidence, _signals()),
    )
    assert same["status"] == "identical"  # §3.4 identical 判定


@pytest.mark.acceptance
def test_case04_strategy_and_definition_changes_report_code_diff(tmp_path):
    _write_strategy(tmp_path)
    freeze_id, record, _evidence_doc = _save_freeze(tmp_path)
    engine = _engine(tmp_path)
    strategy_path = tmp_path / "strategies" / "custom" / f"{STRATEGY_ID}.py"

    def verify_static() -> dict:
        return sf.verify_signal_freeze(
            tmp_path,
            freeze_id,
            rerun=lambda freeze: freeze_api.static_precheck(
                freeze, tmp_path, strategy_engine=engine,
            ),
        )

    # §10.2 用例 4：策略文件变化 → strategy.sha256 变 → code_diff
    strategy_path.write_text(STRATEGY_SOURCE + "\n# changed after freeze\n", encoding="utf-8")
    assert _strategy_snapshot(tmp_path, engine=engine)["sha256"] != record["strategy"]["sha256"]  # §10.2 用例 4
    assert verify_static()["status"] == "code_diff"  # §10.2 用例 4
    strategy_path.write_text(STRATEGY_SOURCE, encoding="utf-8")
    assert verify_static()["status"] == "identical"  # §10.2 用例 4（还原后恢复一致）

    # §10.2 用例 4：custom_factors / custom_signals / position_policies 任一文件变化 → code_diff
    for directory, filename in (
        ("custom_factors", "acceptance_factor.py"),
        ("custom_signals", "acceptance_signal.json"),
        ("position_policies", "acceptance_policy.json"),
    ):
        path = tmp_path / "user_data" / directory / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
        assert _strategy_snapshot(tmp_path, engine=engine)["sha256"] != record["strategy"]["sha256"]  # §10.2 用例 4
        assert verify_static()["status"] == "code_diff"  # §10.2 用例 4
        path.unlink()
        assert verify_static()["status"] == "identical"  # §10.2 用例 4


@pytest.mark.acceptance
def test_case05_config_field_change_reports_config_diff(tmp_path):
    _write_strategy(tmp_path)
    freeze_id, record, _evidence_doc = _save_freeze(tmp_path)
    changed = _evidence(tmp_path, config=_config(slippage_bps=9.0))

    # §10.2 用例 5：配置字段（如 slippage_bps）变化 → config_sha256 变 → config_diff
    assert changed["config_sha256"] != record["config"]["sha256"]  # §10.2 用例 5
    result = sf.verify_signal_freeze(
        tmp_path, freeze_id, rerun=lambda _freeze: (changed, _signals()),
    )
    assert result["status"] == "config_diff"  # §10.2 用例 5
    assert result["config_match"] is False  # §10.2 用例 5
    assert result["code_match"] is True and result["data_match"] is True  # §3.4 判定优先级


@pytest.mark.acceptance
def test_case06_single_signal_score_change_reports_signal_diff_changed_one(tmp_path):
    _write_strategy(tmp_path)
    freeze_id, record, evidence = _save_freeze(tmp_path)

    # §10.2 用例 6：信号 1 行 score 变化超过 round4 → signal_sha256 变 → signal_diff 且 differences.changed = 1
    changed_signals = _signals(first_score=87.6)
    changed_record, _ = _build(tmp_path, evidence, signals=changed_signals)
    assert changed_record["signal"]["sha256"] != record["signal"]["sha256"]  # §10.2 用例 6

    result = sf.verify_signal_freeze(
        tmp_path, freeze_id, rerun=lambda _freeze: (evidence, changed_signals),
    )
    assert result["status"] == "signal_diff"  # §10.2 用例 6
    assert result["signal_match"] is False  # §10.2 用例 6
    assert result["differences"]["changed"] == 1  # §10.2 用例 6
    assert result["differences"]["missing"] == 0 and result["differences"]["extra"] == 0  # §10.2 用例 6

    # §3.3：round4 以内的末位差异不改变 signal_sha256
    tiny_record, _ = _build(tmp_path, evidence, signals=_signals(first_score=87.5000001))
    assert tiny_record["signal"]["sha256"] == record["signal"]["sha256"]  # §3.3 round4 口径


@pytest.mark.acceptance
def test_case07_concurrent_save_same_freeze_id_single_copy_no_temp_files(tmp_path):
    _write_strategy(tmp_path)
    evidence = _evidence(tmp_path)
    record, rows = _build(tmp_path, evidence)
    freeze_id = record["freeze_id"]

    # §10.2 用例 7：并发写同一 freeze_id → 只保留一份、无临时文件残留
    with ThreadPoolExecutor(max_workers=8) as pool:
        targets = list(pool.map(
            lambda _index: sf.save_signal_freeze(tmp_path, record, rows), range(16),
        ))

    root = tmp_path / "signal_freezes"
    target = root / freeze_id
    assert all(path == target for path in targets)  # §10.2 用例 7
    assert sorted(path.name for path in target.iterdir()) == ["freeze.json", "signals.json"]  # §10.2 用例 7
    assert list(root.glob("*.tmp")) == [] and list(root.glob(".*.tmp")) == []  # §10.2 用例 7
    assert list(target.glob("*.tmp")) == [] and list(target.glob(".*.tmp")) == []  # §10.2 用例 7
    assert list(root.glob("*.lock")) == []  # §10.2 用例 7（锁文件已清理）
    index_lines = (root / "index.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(index_lines) == 1  # §10.2 用例 7（索引只保留一条）
    assert sf.load_signal_freeze(tmp_path, freeze_id)["freeze_id"] == freeze_id  # §10.2 用例 7（读回完整）


@pytest.mark.acceptance
def test_case08_invalid_freeze_id_and_tampered_signals_are_rejected(tmp_path):
    _write_strategy(tmp_path)
    freeze_id, _record, _evidence_doc = _save_freeze(tmp_path)

    # §10.2 用例 8：非法 freeze_id（../、非 64 位 hex）→ signalFreeze.invalidId
    for bad in ("../secrets", "../" + "a" * 61, "a" * 63, "a" * 65, "A" * 64, "g" * 64, "not-a-hash"):
        with pytest.raises(sf.SignalFreezeError) as excinfo:
            sf.load_signal_freeze(tmp_path, bad)
        assert excinfo.value.code == "signalFreeze.invalidId"  # §10.2 用例 8
    with pytest.raises(sf.SignalFreezeError) as excinfo:
        sf.reproduce_command("../secrets", data_dir=tmp_path)
    assert excinfo.value.code == "signalFreeze.invalidId"  # §10.2 用例 8

    client = _api_client(tmp_path)
    api_bad = client.get("/api/v1/backtest/freeze/not-a-hash")
    assert api_bad.status_code == 400  # §10.2 用例 8
    assert api_bad.json()["detail"]["code"] == "signalFreeze.invalidId"  # §10.2 用例 8
    api_traversal = client.get("/api/v1/backtest/freeze/..%5C..%5Cetc")
    assert api_traversal.status_code == 400  # §10.2 用例 8
    assert api_traversal.json()["detail"]["code"] == "signalFreeze.invalidId"  # §10.2 用例 8

    # §10.2 用例 8：signals.json 被改 → signalFreeze.integrityMismatch
    signals_path = tmp_path / "signal_freezes" / freeze_id / "signals.json"
    document = json.loads(signals_path.read_text(encoding="utf-8"))
    document["rows"][0][4] = 1.0
    signals_path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(sf.SignalFreezeError) as excinfo:
        sf.load_signal_freeze(tmp_path, freeze_id)
    assert excinfo.value.code == "signalFreeze.integrityMismatch"  # §10.2 用例 8
    tampered = client.get(f"/api/v1/backtest/freeze/{freeze_id}")
    assert tampered.status_code == 409  # §10.2 用例 8
    assert tampered.json()["detail"]["code"] == "signalFreeze.integrityMismatch"  # §10.2 用例 8


# ---------------------------------------------------------------------------
# 用例 9-12：接口层
# ---------------------------------------------------------------------------


@pytest.mark.acceptance
def test_case09_idempotent_replay_conflict_and_in_progress(tmp_path, monkeypatch):
    _write_strategy(tmp_path)
    client = _api_client(tmp_path)
    payload = _create_payload(tmp_path)
    headers = {"Idempotency-Key": "freeze-acceptance-0001"}

    # §10.2 用例 9：同 key 同 body 重放 200
    first = client.post("/api/v1/backtest/freeze", json=payload, headers=headers)
    assert first.status_code == 201  # §10.2 用例 9
    freeze_id = first.json()["freeze_id"]
    replay = client.post("/api/v1/backtest/freeze", json=payload, headers=headers)
    assert replay.status_code == 200  # §10.2 用例 9
    assert replay.json()["created"] is False  # §10.2 用例 9
    assert replay.json()["freeze_id"] == freeze_id  # §10.2 用例 9
    assert replay.json()["signal_sha256"] == first.json()["signal_sha256"]  # §10.2 用例 9

    # §10.2 用例 9：同 key 异 body → 409（v1 内容寻址：同 freeze_id 异内容拒绝覆盖 = conflict 语义）
    conflict_payload = {**payload, "signals": _signals(first_score=99.0)}
    conflict = client.post("/api/v1/backtest/freeze", json=conflict_payload, headers=headers)
    assert conflict.status_code == 409  # §10.2 用例 9
    assert conflict.json()["detail"]["code"] == "signalFreeze.idCollision"  # §10.2 用例 9（v1 conflict 等价码）

    # §10.2 用例 9：进行中（写锁被占用）→ 409（v1 pending 等价码 signalFreeze.locked）
    real_lock = sf._exclusive_lock

    @contextlib.contextmanager
    def short_lock(lock_path, *, timeout=0.05):
        with real_lock(lock_path, timeout=0.05):
            yield

    monkeypatch.setattr(sf, "_exclusive_lock", short_lock)
    lock_path = tmp_path / "signal_freezes" / f".{freeze_id}.lock"
    lock_path.write_text("", encoding="utf-8")
    try:
        pending = client.post("/api/v1/backtest/freeze", json=payload, headers=headers)
    finally:
        lock_path.unlink(missing_ok=True)
    assert pending.status_code == 409  # §10.2 用例 9
    assert pending.json()["detail"]["code"] == "signalFreeze.locked"  # §10.2 用例 9（v1 pending 等价码）


@pytest.mark.acceptance
def test_case10_missing_run_evidence_404_and_audit_summary(tmp_path):
    _write_strategy(tmp_path)
    client = _api_client(tmp_path)

    # §10.2 用例 10：run_id 无对应 evidence → 404（平台既有 evidence 读取路由）
    from app.api.backtest import router as platform_backtest_router

    platform = FastAPI()
    platform.include_router(platform_backtest_router)
    missing = TestClient(platform).get(f"/api/backtest/strategy/runs/{RUN_ID}/evidence")
    assert missing.status_code == 404  # §10.2 用例 10

    # §10.2 用例 10：audit 缺失不阻塞（建冻结成功，verify 仍 identical）
    payload = _create_payload(tmp_path)
    created = client.post("/api/v1/backtest/freeze", json=payload)
    assert created.status_code == 201  # §10.2 用例 10
    freeze_id = created.json()["freeze_id"]
    assert created.json()["record"].get("audit") is None  # §10.2 用例 10
    verified = client.post(
        f"/api/v1/backtest/verify/{freeze_id}",
        json={"evidence": payload["evidence"], "signals": payload["signals"]},
    )
    assert verified.status_code == 200  # §10.2 用例 10
    assert verified.json()["status"] == "identical"  # §10.2 用例 10

    # §10.2 用例 10：audit 存在时 audit_sha256 正确写入（随记录持久化、可读回）
    audit_doc = {
        "source": "quant-signal-audit", "status": "clean", "audited": 3,
        "flag_count": 0, "by_type": {}, "flags": [], "report_date": "2026-12-25",
    }
    audit_sha = json_digest(audit_doc)
    audit_summary = {**audit_doc, "audit_sha256": audit_sha}
    audit_evidence = _evidence(tmp_path, config=_config(slippage_bps=6.0))
    audit_record, audit_rows = _build(tmp_path, audit_evidence, audit=audit_summary)
    assert audit_record["audit"]["audit_sha256"] == audit_sha  # §10.2 用例 10
    assert json_digest({
        key: value for key, value in audit_record["audit"].items() if key != "audit_sha256"
    }) == audit_sha  # §10.2 用例 10
    sf.save_signal_freeze(tmp_path, audit_record, audit_rows)
    loaded = client.get(f"/api/v1/backtest/freeze/{audit_record['freeze_id']}")
    assert loaded.status_code == 200  # §10.2 用例 10
    assert loaded.json()["audit"]["audit_sha256"] == audit_sha  # §10.2 用例 10


@pytest.mark.acceptance
def test_case11_unavailable_audit_does_not_block_freeze_or_verify(tmp_path):
    _write_strategy(tmp_path)
    audit = {
        "source": "quant-signal-audit", "status": "unavailable",
        "audit_sha256": None, "audited": 0, "flag_count": 0,
        "by_type": {}, "flags": [], "report_date": None,
    }

    # §10.2 用例 11：quant-signal-audit 脚本不可用 → audit.status="unavailable"，冻结仍正常
    freeze_id, record, evidence = _save_freeze(tmp_path, audit=audit)
    assert record["audit"]["status"] == "unavailable"  # §10.2 用例 11
    assert sf.load_signal_freeze(tmp_path, freeze_id)["audit"]["status"] == "unavailable"  # §10.2 用例 11

    # §10.2 用例 11：verify 判定仍正常
    result = sf.verify_signal_freeze(
        tmp_path, freeze_id, rerun=lambda _freeze: (evidence, _signals()),
    )
    assert result["status"] == "identical"  # §10.2 用例 11
    assert result["audit"] is None  # §10.2 用例 11（外部审计旁路，不参与判定）

    # §10.2 用例 11：审计不可用不产生 Issue
    assert bridge.scan_for_issues(freeze_id, data_dir=tmp_path) == []  # §10.2 用例 11


@pytest.mark.acceptance
def test_case12_protected_existing_files_have_empty_diff():
    # §10.2 用例 12：未改动的现有文件在 diff 中为空
    changed = _git("diff", "--name-only", "HEAD", "--", *PROTECTED_EXISTING).stdout.split()
    assert changed == []  # §10.2 用例 12（六个受保护后端模块 diff 为空）

    # frontend/**：工作区存在一条与信号冻结无关的既有改动（api.ts 超时参数，非本次交付），
    # 这里断言 frontend diff 中不含任何信号冻结相关标识。
    frontend_diff = _git("diff", "-U0", "HEAD", "--", "frontend").stdout
    for marker in ("signal_freeze", "signal-freeze", "signalFreeze", "freeze_id", "signal_freezes"):
        assert marker not in frontend_diff  # §10.2 用例 12（frontend 无信号冻结改动）

    # 受保护路径的工作区状态保持干净（无新增/修改/删除）
    status = _git("status", "--porcelain", "--", *PROTECTED_EXISTING).stdout
    assert status.strip() == ""  # §10.2 用例 12


# ---------------------------------------------------------------------------
# 用例 13-20：复现 + 审计
# ---------------------------------------------------------------------------


@pytest.mark.acceptance
def test_case13_rerun_returns_identical_and_appends_reproduce_line(tmp_path):
    _write_strategy(tmp_path)
    freeze_id, record, evidence = _save_freeze(tmp_path)
    engine = _engine(tmp_path)
    before = _history_lines(tmp_path, freeze_id)

    # §10.2 用例 13：同输入重跑返回 identical，且 reproduce.jsonl 新增一行
    result = run_reproduce_pipeline(
        freeze_id, data_dir=tmp_path, rerun=True, strategy_engine=engine,
        rerun_fn=lambda _freeze, _resolved: (evidence, _signals()),
    )
    after = _history_lines(tmp_path, freeze_id)

    assert result["status"] == "identical"  # §10.2 用例 13
    assert result["verdict"] == "identical"  # §10.2 用例 13
    assert result["rerun_source"] == "worker"  # §10.2 用例 13（rerun=1 走重跑分支）
    assert len(after) == len(before) + 1  # §10.2 用例 13
    assert json.loads(after[-1])["status"] == "identical"  # §10.2 用例 13
    assert json.loads(after[-1])["signal_hash"] == record["signal"]["sha256"]  # §10.2 用例 13


@pytest.mark.acceptance
def test_case14_data_point_change_reports_data_drift_with_counts(tmp_path):
    _write_strategy(tmp_path)
    freeze_id, _record, _evidence_doc = _save_freeze(tmp_path)
    engine = _engine(tmp_path)
    changed_evidence = _evidence(tmp_path, data_sha="e" * 64)
    changed_signals = _signals(first_score=99.0)

    # §10.2 用例 14：改一个数据点 → data_drift + differences 计数正确
    result = run_reproduce_pipeline(
        freeze_id, data_dir=tmp_path, rerun=False, strategy_engine=engine,
        evidence=changed_evidence, signals=changed_signals,
    )
    assert result["status"] == "data_drift"  # §10.2 用例 14
    assert result["verdict"] == "data_drift"  # §10.2 用例 14
    assert result["matches"]["data_match"] is False  # §10.2 用例 14
    assert result["matches"]["signal_match"] is False  # §10.2 用例 14
    assert result["matches"]["code_match"] is True  # §10.2 用例 14
    assert result["differences"]["changed"] == 1  # §10.2 用例 14
    assert result["differences"]["missing"] == 0  # §10.2 用例 14
    assert result["differences"]["extra"] == 0  # §10.2 用例 14
    assert result["data_hash"] == changed_evidence["data"]["sha256"]  # §10.2 用例 14


@pytest.mark.acceptance
def test_case15_strategy_change_reports_code_diff_and_blocks_rerun(tmp_path):
    _write_strategy(tmp_path)
    freeze_id, _record, _evidence_doc = _save_freeze(tmp_path)
    engine = _engine(tmp_path)
    strategy_path = tmp_path / "strategies" / "custom" / f"{STRATEGY_ID}.py"
    strategy_path.write_text(STRATEGY_SOURCE + "\n# changed after freeze\n", encoding="utf-8")
    rerun_calls: list[str] = []

    def forbidden_rerun(_freeze, _resolved):
        rerun_calls.append("called")
        raise AssertionError("code_diff 预检未通过时不得进入重跑")

    # §10.2 用例 15：改策略文件 → code_diff，阻断后续重跑
    result = run_reproduce_pipeline(
        freeze_id, data_dir=tmp_path, rerun=True, strategy_engine=engine,
        rerun_fn=forbidden_rerun,
    )
    assert result["status"] == "code_diff"  # §10.2 用例 15
    assert result["matches"]["code_match"] is False  # §10.2 用例 15
    assert result["rerun_source"] == "worker"  # §10.2 用例 15
    assert rerun_calls == []  # §10.2 用例 15（重跑被阻断）
    lines = _history_lines(tmp_path, freeze_id)
    assert json.loads(lines[-1])["status"] == "code_diff"  # §10.2 用例 15


@pytest.mark.acceptance
def test_case16_config_change_reports_config_diff_via_pipeline(tmp_path):
    _write_strategy(tmp_path)
    freeze_id, _record, _evidence_doc = _save_freeze(tmp_path)
    engine = _engine(tmp_path)
    changed_evidence = _evidence(tmp_path, config=_config(slippage_bps=9.0))

    # §10.2 用例 16：改配置字段 → config_diff
    result = run_reproduce_pipeline(
        freeze_id, data_dir=tmp_path, rerun=False, strategy_engine=engine,
        evidence=changed_evidence, signals=_signals(),
    )
    assert result["status"] == "config_diff"  # §10.2 用例 16
    assert result["matches"]["config_match"] is False  # §10.2 用例 16
    assert result["matches"]["code_match"] is True  # §10.2 用例 16
    assert result["config_hash"] == changed_evidence["config_sha256"]  # §10.2 用例 16


@pytest.mark.acceptance
def test_case17_reproduce_history_pagination_and_latest(tmp_path):
    _write_strategy(tmp_path)
    freeze_id, _record, _evidence_doc = _save_freeze(tmp_path)
    engine = _engine(tmp_path)

    statuses = ["identical", "data_drift", "identical", "config_diff", "identical"]
    created_at: list[str] = []
    for status in statuses:
        if status == "identical":
            result = run_reproduce_pipeline(
                freeze_id, data_dir=tmp_path, rerun=False, strategy_engine=engine,
            )
        elif status == "data_drift":
            result = run_reproduce_pipeline(
                freeze_id, data_dir=tmp_path, rerun=False, strategy_engine=engine,
                evidence=_evidence(tmp_path, data_sha="e" * 64),
                signals=_signals(first_score=99.0),
            )
        else:
            result = run_reproduce_pipeline(
                freeze_id, data_dir=tmp_path, rerun=False, strategy_engine=engine,
                evidence=_evidence(tmp_path, config=_config(slippage_bps=9.0)),
                signals=_signals(),
            )
        assert result["status"] == status  # §10.2 用例 17（构造历史）
        created_at.append(result["created_at"])

    # §10.2 用例 17：reproduce history 分页正确，latest 始终指向最近一条
    full = reproduce_store.read_reproduce_history(freeze_id, limit=100, offset=0, data_dir=tmp_path)
    assert [entry["status"] for entry in full] == list(reversed(statuses))  # §10.2 用例 17
    page1 = reproduce_store.read_reproduce_history(freeze_id, limit=2, offset=0, data_dir=tmp_path)
    page2 = reproduce_store.read_reproduce_history(freeze_id, limit=2, offset=2, data_dir=tmp_path)
    page3 = reproduce_store.read_reproduce_history(freeze_id, limit=2, offset=4, data_dir=tmp_path)
    assert [entry["status"] for entry in page1] == ["identical", "config_diff"]  # §10.2 用例 17
    assert [entry["status"] for entry in page2] == ["identical", "data_drift"]  # §10.2 用例 17
    assert [entry["status"] for entry in page3] == ["identical"]  # §10.2 用例 17
    paged = [entry["created_at"] for entry in (*page1, *page2, *page3)]
    assert paged == list(reversed(created_at))  # §10.2 用例 17（分页无重叠、倒序完整）
    latest = reproduce_store.latest_reproduce(freeze_id, data_dir=tmp_path)
    assert latest["created_at"] == created_at[-1]  # §10.2 用例 17
    assert latest["status"] == "identical"  # §10.2 用例 17
    summary = reproduce_store.reproduce_summary(freeze_id, data_dir=tmp_path)
    assert summary["total"] == 5  # §10.2 用例 17
    assert summary["by_status"] == {"identical": 3, "data_drift": 1, "config_diff": 1}  # §10.2 用例 17


@pytest.mark.acceptance
def test_case18_audit_scan_hits_each_of_five_red_flags_once(tmp_path):
    _write_strategy(tmp_path)
    audit = {
        "source": "quant-signal-audit",
        "status": "flagged",
        "audited": 3,
        "flag_count": len(RED_FLAGS),
        "by_type": dict(Counter(flag["type"] for flag in RED_FLAGS)),
        "flags": RED_FLAGS,
        "report_date": "2026-12-25",
    }
    freeze_id, _record, _evidence_doc = _save_freeze(tmp_path, audit=audit)

    # §10.2 用例 18：审计扫描 5 类红旗各命中一次，kind/严重度/处置建议均非空
    issues = bridge.scan_for_issues(freeze_id, data_dir=tmp_path)
    assert len(issues) == 5  # §10.2 用例 18
    counts = Counter(issue["flag"] for issue in issues)
    assert counts == {
        "DATA_MISMATCH": 1, "BI_STALE": 1, "NOISE": 1, "DIVERGE": 1, "ALGO_INCONSISTENT": 1,
    }  # §10.2 用例 18
    assert {issue["kind"] for issue in issues} == {
        "snapshot", "missing", "corrupt", "invalid", "unconfirmed",
    }  # §10.2 用例 18（§8.2 五类 IntegrityIssue.kind）
    for issue in issues:
        assert issue["issue_code"] == issue["kind"]  # §8.2 issue_code 与 IntegrityIssue.kind 一致
        assert issue["severity"] in {"critical", "high", "medium", "low"}  # §10.2 用例 18
        assert issue["detail"].strip()  # §10.2 用例 18
        assert issue["suggested_action"].strip()  # §10.2 用例 18


@pytest.mark.acceptance
def test_case19_concurrent_reproduce_same_freeze_no_interleaving(tmp_path):
    _write_strategy(tmp_path)
    freeze_id, _record, _evidence_doc = _save_freeze(tmp_path)
    engine = _engine(tmp_path)

    def run_once(_index: int) -> dict:
        return run_reproduce_pipeline(
            freeze_id, data_dir=tmp_path, rerun=False, strategy_engine=engine,
        )

    # §10.2 用例 19：并发复现同一 freeze_id → 归档不交错、无临时文件残留
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(run_once, range(8)))

    assert all(result["status"] == "identical" for result in results)  # §10.2 用例 19
    target_dir = tmp_path / "signal_freezes" / freeze_id
    lines = (target_dir / "reproduce.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 8  # §10.2 用例 19
    parsed = [json.loads(line) for line in lines]
    assert all(
        item["freeze_id"] == freeze_id and item["status"] == "identical" for item in parsed
    )  # §10.2 用例 19
    assert len(reproduce_store.read_reproduce_history(
        freeze_id, limit=100, data_dir=tmp_path,
    )) == 8  # §10.2 用例 19
    assert list(target_dir.glob("*.tmp")) == [] and list(target_dir.glob(".*.tmp")) == []  # §10.2 用例 19
    assert sorted(path.name for path in target_dir.glob("reproduce*.jsonl")) == ["reproduce.jsonl"]  # §10.2 用例 19


@pytest.mark.acceptance
def test_case20_static_path_never_calls_backtest_engine(tmp_path, monkeypatch):
    _write_strategy(tmp_path)
    freeze_id, _record, _evidence_doc = _save_freeze(tmp_path)
    engine = _engine(tmp_path)

    import app.backtest.worker as worker_mod

    def forbidden(*_args, **_kwargs):
        raise AssertionError("静态路径（rerun=0）不应调用回测引擎/worker")

    monkeypatch.setattr(worker_mod, "make_worker_task", forbidden)
    monkeypatch.setattr(worker_mod, "run_worker_task", forbidden)
    monkeypatch.setattr(freeze_api, "rerun_signal_freeze", forbidden)

    # §10.2 用例 20：静态路径（rerun=0）不调用回测引擎即返回判定
    result = run_reproduce_pipeline(
        freeze_id, data_dir=tmp_path, rerun=False, strategy_engine=engine,
    )
    assert result["status"] == "identical"  # §10.2 用例 20
    assert result["rerun_source"] == "static"  # §10.2 用例 20
    assert result["matches"] == {
        "code_match": True,
        "config_match": True,
        "data_match": True,
        "signal_match": True,
        "runtime_match": True,
    }  # §10.2 用例 20
