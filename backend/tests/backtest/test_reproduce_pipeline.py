"""复现链路闭环集成测试（docs/signal_freeze_design.md §7 / §10.2 用例 13-20）。

覆盖：
- 完整链路：建冻结 → 静态 identical → 改数据 data_drift → 改策略 code_diff → 还原 identical；
- 同输入重跑 identical，reproduce.jsonl 行数 +1，latest 指向最新行；
- 配置字段变化 config_diff，优先级 code > config > data > signal；
- 静态路径（rerun=0）不调用回测 worker/引擎；
- rerun=1 复用 worker 重跑入口，worker 异常写 error 归档并阻断；
- reproduce history 分页、latest、summary，损坏行/损坏索引容错；
- 并发复现同一 freeze_id：归档不交错、无临时文件残留；
- 复现查询 API 四个路由 smoke。
"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.backtest import reproduce as store
from app.backtest import signal_freeze as sf
from app.backtest.api import reproduce as reproduce_api
from app.backtest.api import signal_freeze as freeze_api
from app.backtest.evidence import json_digest, runtime_version
from app.backtest.reproduce_pipeline import run_reproduce_pipeline

RUN_ID = "012345abcd"
STRATEGY_SOURCE = (
    "META = {'id': 'demo', 'name': '演示策略', "
    "'params': [{'id': 'lookback', 'type': 'int', 'default': 5}]}\n"
    "ENTRY_SIGNALS = ['sig_a']\n"
    "\n"
    "def filter(panel, params):\n"
    "    return panel['close'] > 0\n"
)


# ---------------------------------------------------------------------------
# 夹具与数据构造
# ---------------------------------------------------------------------------


def _write_strategy(data_dir: Path, source: str = STRATEGY_SOURCE) -> Path:
    path = data_dir / "strategies" / "custom" / "demo.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    return path


def _strategy_snapshot(data_dir: Path) -> dict:
    snapshot = freeze_api.load_strategy_snapshot(data_dir, "demo")
    assert snapshot is not None
    return snapshot


def _config(**overrides) -> dict:
    from app.backtest.strategy import StrategyBacktestConfig, StrategyBacktestService

    values = {
        "strategy_id": "demo",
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
    data_dir: Path,
    *,
    data_sha: str = "d" * 64,
    config: dict | None = None,
    strategy: dict | None = None,
    runtime: dict | None = None,
) -> dict:
    config = config if config is not None else _config()
    strategy = strategy if strategy is not None else _strategy_snapshot(data_dir)
    runtime = runtime if runtime is not None else runtime_version()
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
            "sha256": json_digest({"daily_base": data_sha}),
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


def _save_freeze(
    data_dir: Path,
    *,
    data_sha: str = "d" * 64,
    config: dict | None = None,
    strategy: dict | None = None,
    signals: list[dict] | None = None,
    audit: dict | None = None,
) -> tuple[str, dict]:
    evidence = _evidence(data_dir, data_sha=data_sha, config=config, strategy=strategy)
    record, rows = sf.build_freeze_record(
        anchor=sf.evidence_anchor(evidence),
        signals=_signals() if signals is None else signals,
        scope="daily_signals",
        source="backtest_evidence",
        run_id=RUN_ID,
        audit=audit,
        signal_source="explicit",
        data_dir=data_dir,
    )
    sf.save_signal_freeze(data_dir, record, rows)
    return record["freeze_id"], record


def _history_lines(data_dir: Path, freeze_id: str) -> list[str]:
    path = data_dir / "signal_freezes" / freeze_id / "reproduce.jsonl"
    return path.read_text(encoding="utf-8").splitlines()


def _entry(freeze_id: str, index: int, status: str = "identical") -> dict:
    stamp = f"2026-12-26T00:00:{index:02d}+00:00"
    return {
        "freeze_id": freeze_id,
        "freeze_version": 1,
        "status": status,
        "verdict": status,
        "rerun_source": "static",
        "command": "cd backend && uv run python scripts/signal_freeze_cli.py verify",
        "started_at": stamp,
        "finished_at": stamp,
        "elapsed_s": 0.01,
        "data_hash": "d" * 64,
        "code_hash": "c" * 64,
        "config_hash": "f" * 64,
        "signal_hash": "a" * 64,
        "runtime_hash": "b" * 64,
        "differences": {"missing": 0, "extra": 0, "changed": 0},
        "issues": [],
        "created_at": stamp,
    }


# ---------------------------------------------------------------------------
# 用例 13-16 / 20：完整链路 + 判定优先级 + 静态不触发引擎
# ---------------------------------------------------------------------------


def test_full_chain_identical_data_drift_code_diff_restore(tmp_path, monkeypatch):
    _write_strategy(tmp_path)
    freeze_id, _ = _save_freeze(tmp_path)

    import app.backtest.worker as worker_mod

    worker_calls: list[dict] = []

    def fail_worker(task):
        worker_calls.append(task)
        raise AssertionError("静态路径不应调用回测 worker")

    monkeypatch.setattr(worker_mod, "run_worker_task", fail_worker)
    monkeypatch.setattr(worker_mod, "make_worker_task", fail_worker)

    # 静态 identical：不触发回测引擎，reproduce.jsonl 新增一行
    first = run_reproduce_pipeline(freeze_id, data_dir=tmp_path, rerun=False)
    assert first["status"] == "identical"
    assert first["verdict"] == "identical"
    assert first["rerun_source"] == "static"
    assert first["matches"] == {
        "code_match": True,
        "config_match": True,
        "data_match": True,
        "signal_match": True,
        "runtime_match": True,
    }
    assert first["differences"]["missing"] == 0
    assert first["differences"]["extra"] == 0
    assert first["differences"]["changed"] == 0
    assert worker_calls == []
    assert len(_history_lines(tmp_path, freeze_id)) == 1
    assert store.latest_reproduce(freeze_id, data_dir=tmp_path)["created_at"] == first["created_at"]

    # 改一个数据点 → data_drift + differences.changed == 1
    changed_evidence = _evidence(tmp_path, data_sha="e" * 64)
    changed_signals = _signals(first_score=99.0)
    second = run_reproduce_pipeline(
        freeze_id, data_dir=tmp_path, rerun=False,
        evidence=changed_evidence, signals=changed_signals,
    )
    assert second["status"] == "data_drift"
    assert second["verdict"] == "data_drift"
    assert second["matches"]["data_match"] is False
    assert second["matches"]["signal_match"] is False
    assert second["matches"]["code_match"] is True
    assert second["matches"]["config_match"] is True
    assert second["differences"]["changed"] == 1
    assert second["differences"]["missing"] == 0
    assert second["differences"]["extra"] == 0
    assert second["data_hash"] == changed_evidence["data"]["sha256"]
    assert len(_history_lines(tmp_path, freeze_id)) == 2
    assert worker_calls == []

    # 改策略文件 → code_diff，且阻断 rerun=1 的后续重跑
    strategy_path = tmp_path / "strategies" / "custom" / "demo.py"
    strategy_path.write_text(STRATEGY_SOURCE + "\n# changed after freeze\n", encoding="utf-8")
    third = run_reproduce_pipeline(freeze_id, data_dir=tmp_path, rerun=True)
    assert third["status"] == "code_diff"
    assert third["matches"]["code_match"] is False
    assert third["rerun_source"] == "worker"
    assert worker_calls == []  # 预检不通过，阻断 worker
    assert len(_history_lines(tmp_path, freeze_id)) == 3

    # 还原策略文件 → identical
    strategy_path.write_text(STRATEGY_SOURCE, encoding="utf-8")
    fourth = run_reproduce_pipeline(freeze_id, data_dir=tmp_path, rerun=False)
    assert fourth["status"] == "identical"
    assert len(_history_lines(tmp_path, freeze_id)) == 4
    latest = store.latest_reproduce(freeze_id, data_dir=tmp_path)
    assert latest["created_at"] == fourth["created_at"]
    assert latest["status"] == "identical"
    assert latest["signal_hash"] == fourth["signal_hash"]


def test_config_diff_and_priority_order(tmp_path):
    _write_strategy(tmp_path)
    freeze_id, _ = _save_freeze(tmp_path)

    # 改配置字段 → config_diff（code 仍匹配）
    changed_config = _evidence(tmp_path, config=_config(slippage_bps=9.0))
    config_result = run_reproduce_pipeline(
        freeze_id, data_dir=tmp_path, rerun=False,
        evidence=changed_config, signals=_signals(),
    )
    assert config_result["status"] == "config_diff"
    assert config_result["matches"]["config_match"] is False
    assert config_result["matches"]["code_match"] is True
    assert config_result["config_hash"] == changed_config["config_sha256"]

    # 优先级：code > config > data > signal
    strategy_path = tmp_path / "strategies" / "custom" / "demo.py"
    strategy_path.write_text(STRATEGY_SOURCE + "\n# change\n", encoding="utf-8")
    code_result = run_reproduce_pipeline(
        freeze_id, data_dir=tmp_path, rerun=False,
        evidence=_evidence(tmp_path, data_sha="e" * 64, config=_config(slippage_bps=9.0)),
        signals=_signals(first_score=1.0),
    )
    assert code_result["status"] == "code_diff"
    assert code_result["matches"]["code_match"] is False
    assert code_result["matches"]["config_match"] is False
    assert code_result["matches"]["data_match"] is False
    assert code_result["matches"]["signal_match"] is False


def test_runtime_difference_reports_identical_runtime_diff(tmp_path):
    _write_strategy(tmp_path)
    freeze_id, _ = _save_freeze(tmp_path)
    changed_runtime = {**runtime_version(), "python": "9.9.9", "code_sha256": "e" * 64}
    candidate = _evidence(tmp_path, runtime=changed_runtime)
    result = run_reproduce_pipeline(
        freeze_id, data_dir=tmp_path, rerun=False,
        evidence=candidate, signals=_signals(),
    )
    assert result["status"] == "identical_runtime_diff"
    assert result["matches"]["runtime_match"] is False
    assert result["matches"]["signal_match"] is True
    assert result["matches"]["data_match"] is True


def test_static_path_does_not_call_backtest_engine(tmp_path, monkeypatch):
    _write_strategy(tmp_path)
    freeze_id, _ = _save_freeze(tmp_path)

    import app.backtest.worker as worker_mod

    def forbidden(*args, **kwargs):
        raise AssertionError("静态路径（rerun=0）不应调用回测引擎/worker")

    monkeypatch.setattr(worker_mod, "make_worker_task", forbidden)
    monkeypatch.setattr(worker_mod, "run_worker_task", forbidden)
    monkeypatch.setattr(freeze_api, "rerun_signal_freeze", forbidden)

    result = run_reproduce_pipeline(freeze_id, data_dir=tmp_path, rerun=False)
    assert result["status"] == "identical"
    assert result["rerun_source"] == "static"


# ---------------------------------------------------------------------------
# 用例 13-15：rerun=1 复用 worker 入口 + 异常写 error 并阻断
# ---------------------------------------------------------------------------


def test_rerun_path_uses_worker_and_archives_error(tmp_path, monkeypatch):
    _write_strategy(tmp_path)
    freeze_id, _ = _save_freeze(tmp_path)
    calls: list[str] = []

    def fake_rerun(freeze, data_dir):
        calls.append(str(freeze["freeze_id"]))
        return _evidence(tmp_path), _signals()

    monkeypatch.setattr(freeze_api, "rerun_signal_freeze", fake_rerun)
    identical = run_reproduce_pipeline(freeze_id, data_dir=tmp_path, rerun=True)
    assert identical["status"] == "identical"
    assert identical["rerun_source"] == "worker"
    assert calls == [freeze_id]

    def drift_rerun(freeze, data_dir):
        return _evidence(tmp_path, data_sha="e" * 64), _signals(first_score=99.0)

    monkeypatch.setattr(freeze_api, "rerun_signal_freeze", drift_rerun)
    drift = run_reproduce_pipeline(freeze_id, data_dir=tmp_path, rerun=True)
    assert drift["status"] == "data_drift"
    assert drift["differences"]["changed"] == 1

    def boom(freeze, data_dir):
        raise RuntimeError("worker failed")

    monkeypatch.setattr(freeze_api, "rerun_signal_freeze", boom)
    failed = run_reproduce_pipeline(freeze_id, data_dir=tmp_path, rerun=True)
    assert failed["status"] == "error"
    assert failed["verdict"] == "error"
    assert failed["error"].startswith("rerun:")
    assert "worker failed" in failed["error"]
    assert store.latest_reproduce(freeze_id, data_dir=tmp_path)["status"] == "error"


def test_step_failure_writes_error_and_blocks_subsequent_steps(tmp_path, monkeypatch):
    _write_strategy(tmp_path)
    freeze_id, _ = _save_freeze(tmp_path)
    freeze_path = tmp_path / "signal_freezes" / freeze_id / "freeze.json"
    document = json.loads(freeze_path.read_text(encoding="utf-8"))
    document["config"]["effective"]["slippage_bps"] = 99.0
    freeze_path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")

    import app.backtest.worker as worker_mod

    calls: list[dict] = []
    monkeypatch.setattr(worker_mod, "run_worker_task", lambda task: calls.append(task))

    result = run_reproduce_pipeline(freeze_id, data_dir=tmp_path, rerun=True)
    assert result["status"] == "error"
    assert result["error"].startswith("load_freeze:")
    assert "integrityMismatch" in result["error"]
    assert calls == []
    assert store.latest_reproduce(freeze_id, data_dir=tmp_path)["status"] == "error"


def test_missing_freeze_archives_error_record(tmp_path):
    missing_id = "a" * 64
    result = run_reproduce_pipeline(missing_id, data_dir=tmp_path, rerun=False)
    assert result["status"] == "error"
    assert "signalFreeze.notFound" in result["error"]
    assert len(_history_lines(tmp_path, missing_id)) == 1


# ---------------------------------------------------------------------------
# 用例 17：历史分页 / latest / summary / 损坏行与损坏索引容错
# ---------------------------------------------------------------------------


def test_history_pagination_latest_summary_and_corruption_tolerance(tmp_path):
    _write_strategy(tmp_path)
    freeze_id, _ = _save_freeze(tmp_path)
    for index in range(5):
        status = "identical" if index % 2 == 0 else "data_drift"
        store.append_reproduce_entry(freeze_id, _entry(freeze_id, index, status), data_dir=tmp_path)

    page1 = store.read_reproduce_history(freeze_id, limit=2, offset=0, data_dir=tmp_path)
    page2 = store.read_reproduce_history(freeze_id, limit=2, offset=2, data_dir=tmp_path)
    page3 = store.read_reproduce_history(freeze_id, limit=2, offset=4, data_dir=tmp_path)
    assert [item["created_at"] for item in page1] == [
        "2026-12-26T00:00:04+00:00", "2026-12-26T00:00:03+00:00",
    ]
    assert [item["created_at"] for item in page2] == [
        "2026-12-26T00:00:02+00:00", "2026-12-26T00:00:01+00:00",
    ]
    assert [item["created_at"] for item in page3] == ["2026-12-26T00:00:00+00:00"]
    assert store.read_reproduce_history(freeze_id, limit=2, offset=9, data_dir=tmp_path) == []
    latest = store.latest_reproduce(freeze_id, data_dir=tmp_path)
    assert latest["created_at"] == "2026-12-26T00:00:04+00:00"
    assert latest["status"] == "identical"

    summary = store.reproduce_summary(freeze_id, data_dir=tmp_path, recent_limit=3)
    assert summary["total"] == 5
    assert summary["by_status"] == {"identical": 3, "data_drift": 2}
    assert summary["recent_statuses"] == ["identical", "data_drift", "identical"]
    assert summary["latest_status"] == "identical"

    # 单行损坏不影响其他行与读取
    history_file = tmp_path / "signal_freezes" / freeze_id / "reproduce.jsonl"
    lines = history_file.read_text(encoding="utf-8").splitlines()
    lines.insert(2, "{broken json")
    history_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tolerant = store.read_reproduce_history(freeze_id, limit=10, data_dir=tmp_path)
    assert len(tolerant) == 5
    assert store.latest_reproduce(freeze_id, data_dir=tmp_path)["created_at"] == "2026-12-26T00:00:04+00:00"

    # 全局索引损坏 → 从目录扫描补齐（只读）
    index_file = tmp_path / "signal_freezes" / "reproduce_index.jsonl"
    index_file.write_text("not json\n{\"freeze_id\": \"x\"}\n", encoding="utf-8")
    assert len(store.read_reproduce_history(freeze_id, limit=10, data_dir=tmp_path)) == 5
    assert store.latest_reproduce(freeze_id, data_dir=tmp_path)["status"] == "identical"


def test_append_reproduce_entry_is_atomic_and_isolates_corrupt_line(tmp_path):
    freeze_id = "b" * 64
    store.append_reproduce_entry(freeze_id, _entry(freeze_id, 0, "identical"), data_dir=tmp_path)
    target_dir = tmp_path / "signal_freezes" / freeze_id
    history_file = target_dir / "reproduce.jsonl"
    assert len(history_file.read_text(encoding="utf-8").splitlines()) == 1

    # 手工写入一条无换行的损坏行，再追加：损坏行保留，新行独立成行
    with history_file.open("a", encoding="utf-8") as handle:
        handle.write("{corrupt")
    store.append_reproduce_entry(freeze_id, _entry(freeze_id, 1, "data_drift"), data_dir=tmp_path)

    lines = history_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    assert lines[1] == "{corrupt"
    assert json.loads(lines[0])["status"] == "identical"
    assert json.loads(lines[2])["status"] == "data_drift"

    entries = store.read_reproduce_history(freeze_id, limit=10, data_dir=tmp_path)
    assert [entry["status"] for entry in entries] == ["data_drift", "identical"]
    assert list(target_dir.glob("*.tmp")) == []
    assert list(target_dir.glob(".*.tmp")) == []


# ---------------------------------------------------------------------------
# 用例 19：并发复现同一 freeze_id → 归档不交错、无临时文件残留
# ---------------------------------------------------------------------------


def test_concurrent_pipeline_reproduce_same_freeze_id(tmp_path):
    _write_strategy(tmp_path)
    freeze_id, _ = _save_freeze(tmp_path)
    engine = freeze_api.load_strategy_engine(tmp_path)

    def run_once(_index: int) -> dict:
        return run_reproduce_pipeline(
            freeze_id, data_dir=tmp_path, rerun=False, strategy_engine=engine,
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(run_once, range(8)))

    assert all(result["status"] == "identical" for result in results)
    target_dir = tmp_path / "signal_freezes" / freeze_id
    lines = (target_dir / "reproduce.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 8
    parsed = [json.loads(line) for line in lines]
    assert all(item["freeze_id"] == freeze_id and item["status"] == "identical" for item in parsed)
    assert len(store.read_reproduce_history(freeze_id, limit=100, data_dir=tmp_path)) == 8
    assert list(target_dir.glob("*.tmp")) == []
    assert list(target_dir.glob(".*.tmp")) == []
    # 只留一条归档文件
    assert sorted(path.name for path in target_dir.glob("reproduce*.jsonl")) == ["reproduce.jsonl"]


def test_concurrent_append_entries_no_interleaving(tmp_path):
    freeze_id = "c" * 64

    def append(index: int) -> dict:
        return store.append_reproduce_entry(
            freeze_id, _entry(freeze_id, index, "identical"), data_dir=tmp_path,
        )

    with ThreadPoolExecutor(max_workers=10) as pool:
        list(pool.map(append, range(12)))

    entries = store.read_reproduce_history(freeze_id, limit=100, data_dir=tmp_path)
    assert len(entries) == 12
    assert {entry["created_at"] for entry in entries} == {
        f"2026-12-26T00:00:{index:02d}+00:00" for index in range(12)
    }
    target_dir = tmp_path / "signal_freezes" / freeze_id
    assert list(target_dir.glob("*.tmp")) == []
    assert list(target_dir.glob(".*.tmp")) == []


# ---------------------------------------------------------------------------
# 复现查询 API 四个路由 smoke
# ---------------------------------------------------------------------------


def _api_client(tmp_path: Path) -> TestClient:
    app = FastAPI()
    app.include_router(reproduce_api.router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    return TestClient(app)


def test_reproduce_query_api_routes(tmp_path):
    _write_strategy(tmp_path)
    freeze_id, _ = _save_freeze(tmp_path)
    client = _api_client(tmp_path)

    # 无记录 → null
    empty = client.get(f"/api/v1/backtest/reproduce/{freeze_id}")
    assert empty.status_code == 200
    assert empty.json() is None

    # 产生两条记录
    first = run_reproduce_pipeline(freeze_id, data_dir=tmp_path, rerun=False)
    second = run_reproduce_pipeline(
        freeze_id, data_dir=tmp_path, rerun=False,
        evidence=_evidence(tmp_path, data_sha="e" * 64),
        signals=_signals(first_score=99.0),
    )
    assert first["status"] == "identical"
    assert second["status"] == "data_drift"

    latest = client.get(f"/api/v1/backtest/reproduce/{freeze_id}")
    assert latest.status_code == 200
    assert latest.json()["status"] == "data_drift"
    assert latest.json()["created_at"] == second["created_at"]

    history = client.get(
        f"/api/v1/backtest/reproduce/{freeze_id}/history",
        params={"limit": 1, "offset": 0},
    )
    assert history.status_code == 200
    body = history.json()
    assert body["total"] == 2
    assert body["limit"] == 1
    assert body["offset"] == 0
    assert [item["status"] for item in body["items"]] == ["data_drift"]

    page2 = client.get(
        f"/api/v1/backtest/reproduce/{freeze_id}/history",
        params={"limit": 1, "offset": 1},
    )
    assert [item["status"] for item in page2.json()["items"]] == ["identical"]

    summary = client.get(f"/api/v1/backtest/reproduce/{freeze_id}/summary")
    assert summary.status_code == 200
    assert summary.json()["total"] == 2
    assert summary.json()["by_status"] == {"identical": 1, "data_drift": 1}

    scanned = client.post(f"/api/v1/backtest/reproduce/{freeze_id}/scan")
    assert scanned.status_code == 200
    scan_body = scanned.json()
    assert scan_body["freeze_id"] == freeze_id
    assert scan_body["count"] == len(scan_body["issues"])
    assert any(issue["kind"] == "missing" for issue in scan_body["issues"])

    invalid = client.get("/api/v1/backtest/reproduce/not-a-valid-id")
    assert invalid.status_code == 400
    assert invalid.json()["detail"]["code"] == "signalFreeze.invalidId"
