"""信号冻结接口层测试：REST API（§10.2 用例 9-11）+ CLI 四命令 smoke。

覆盖：
- 建冻结 201 + freeze_id + signal_sha256，同请求幂等 200；
- 读冻结 / 列表分页；
- verify：同输入 identical、改数据点 data_drift + differences、改策略文件 code_diff、
  改配置 config_diff、?rerun=1 走真实重跑入口；
- reproduce：追加 reproduce.jsonl 并返回摘要；
- 非法 freeze_id → 400；缺失 evidence → 400；signals.json 被篡改 → integrityMismatch；
- diff 接口 missing/extra/changed 与手工比对一致；
- CLI freeze / verify / reproduce / list smoke（CliRunner 调 main）。
"""
from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.backtest.api import router as api_router
from app.backtest.api import signal_freeze as api
from app.backtest.evidence import json_digest, runtime_version
from app.cli.signal_freeze import main as cli_main

RUN_ID = "012345abcd"
STRATEGY_SOURCE = (
    "META = {'id': 'demo', 'name': '演示策略', "
    "'params': [{'id': 'lookback', 'type': 'int', 'default': 5}]}\n"
    "ENTRY_SIGNALS = ['sig_a']\n"
    "\n"
    "def filter(panel, params):\n"
    "    return panel['close'] > 0\n"
)
RECORD_FIELDS = {
    "schema_version", "freeze_id", "created_at", "source", "scope", "run_id",
    "strategy", "data", "config", "runtime", "signal", "reproduce", "integrity",
}


# ---------------------------------------------------------------------------
# 夹具与数据构造
# ---------------------------------------------------------------------------


@pytest.fixture
def api_client(tmp_path):
    app = FastAPI()
    app.include_router(api_router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    return TestClient(app)


def _write_strategy(data_dir: Path, source: str = STRATEGY_SOURCE) -> Path:
    path = data_dir / "strategies" / "custom" / "demo.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    return path


def _strategy_snapshot(data_dir: Path) -> dict:
    snapshot = api.load_strategy_snapshot(data_dir, "demo")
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


def _create_payload(data_dir: Path, *, signals: list[dict] | None = None, **evidence_kwargs) -> dict:
    evidence = _evidence(data_dir, **evidence_kwargs)
    return {
        "evidence": evidence,
        "strategy": evidence["strategy"],
        "config": evidence["config"],
        "signal_source": "explicit",
        "signals": _signals() if signals is None else signals,
        "scope": "daily_signals",
        "source": "backtest_evidence",
    }


def _create_freeze(client: TestClient, data_dir: Path, **kwargs) -> tuple[str, dict]:
    response = client.post("/api/v1/backtest/freeze", json=_create_payload(data_dir, **kwargs))
    assert response.status_code == 201, response.text
    body = response.json()
    return body["freeze_id"], body


# ---------------------------------------------------------------------------
# 用例 9：建冻结 201 / 幂等 200 + 读 + verify identical + 列表
# ---------------------------------------------------------------------------


def test_create_read_verify_and_list_happy_path(api_client, tmp_path):
    _write_strategy(tmp_path)
    payload = _create_payload(tmp_path)

    created = api_client.post("/api/v1/backtest/freeze", json=payload)
    assert created.status_code == 201
    body = created.json()
    freeze_id = body["freeze_id"]
    assert re.fullmatch(r"[0-9a-f]{64}", freeze_id)
    assert body["created"] is True
    assert body["row_count"] == 3
    assert body["signal_sha256"] == body["record"]["signal"]["sha256"]
    # 冻结记录字段与 §4.1 完全一致
    assert set(body["record"]) == RECORD_FIELDS

    # 同请求幂等：200 + 同 freeze_id
    replay = api_client.post("/api/v1/backtest/freeze", json=payload)
    assert replay.status_code == 200
    assert replay.json()["freeze_id"] == freeze_id
    assert replay.json()["created"] is False
    assert replay.json()["signal_sha256"] == body["signal_sha256"]

    # 读取
    fetched = api_client.get(f"/api/v1/backtest/freeze/{freeze_id}")
    assert fetched.status_code == 200
    record = fetched.json()
    assert record["freeze_id"] == freeze_id
    assert record["signal"]["sha256"] == body["signal_sha256"]
    assert record["reproduce"]["entry"] == "app.backtest.signal_freeze.verify_signal_freeze"

    # verify：提交同一 evidence + signals → identical
    verified = api_client.post(
        f"/api/v1/backtest/verify/{freeze_id}",
        json={"evidence": payload["evidence"], "signals": _signals()},
    )
    assert verified.status_code == 200
    verdict = verified.json()
    assert verdict["status"] == "identical"
    assert verdict["freeze_id"] == freeze_id
    assert verdict["signal_match"] is True
    assert verdict["data_match"] is True
    assert verdict["config_match"] is True
    assert verdict["code_match"] is True
    assert verdict["runtime_match"] is True
    assert verdict["signal_sha256"] == body["signal_sha256"]
    assert verdict["differences"] == {
        "missing": 0, "extra": 0, "changed": 0,
        "examples": {"missing": [], "extra": [], "changed": []},
    }

    # verify 无请求体（静态预检）：策略文件与配置未变 → identical
    static = api_client.post(f"/api/v1/backtest/verify/{freeze_id}")
    assert static.status_code == 200
    assert static.json()["status"] == "identical"

    # 列表含该条目
    listed = api_client.get("/api/v1/backtest/freezes")
    assert listed.status_code == 200
    listing = listed.json()
    assert listing["total"] == 1
    assert listing["limit"] == 50
    assert listing["offset"] == 0
    assert [item["freeze_id"] for item in listing["items"]] == [freeze_id]
    assert listing["items"][0]["signal_sha256"] == body["signal_sha256"]
    assert listing["items"][0]["row_count"] == 3


def test_create_from_trades_derives_signal_rows(api_client, tmp_path):
    _write_strategy(tmp_path)
    trades = [
        {
            "symbol": "600000.SH", "entry_signal_date": "2024-01-05", "entry_signal_id": "sig_a",
            "entry_score": 87.5, "entry_price": 10.23, "exit_signal_date": "2024-01-08",
            "exit_reason": "signal", "exit_signal_id": "sig_exit", "exit_price": 9.5,
        },
    ]
    evidence = _evidence(tmp_path)
    payload = {
        "evidence": evidence,
        "signal_source": "trades",
        "trades": trades,
    }
    response = api_client.post("/api/v1/backtest/freeze", json=payload)
    assert response.status_code == 201
    assert response.json()["row_count"] == 2


# ---------------------------------------------------------------------------
# 用例 10：verify 判定（data_drift / code_diff / config_diff）与 rerun 入口
# ---------------------------------------------------------------------------


def test_verify_reports_data_drift_with_differences(api_client, tmp_path):
    _write_strategy(tmp_path)
    freeze_id, _ = _create_freeze(api_client, tmp_path)

    changed_evidence = _evidence(tmp_path, data_sha="e" * 64)
    changed_signals = _signals(first_score=99.0)  # 改一个数据点
    response = api_client.post(
        f"/api/v1/backtest/verify/{freeze_id}",
        json={"evidence": changed_evidence, "signals": changed_signals},
    )
    assert response.status_code == 200
    verdict = response.json()
    assert verdict["status"] == "data_drift"
    assert verdict["data_match"] is False
    assert verdict["signal_match"] is False
    assert verdict["differences"]["changed"] == 1
    assert verdict["differences"]["missing"] == 0
    assert verdict["differences"]["extra"] == 0


def test_verify_reports_code_diff_when_strategy_file_changes(api_client, tmp_path):
    _write_strategy(tmp_path)
    freeze_id, _ = _create_freeze(api_client, tmp_path)

    # 策略文件变化 → 静态预检重算 definition_versions → code_diff
    strategy_path = tmp_path / "strategies" / "custom" / "demo.py"
    strategy_path.write_text(STRATEGY_SOURCE + "\n# changed after freeze\n", encoding="utf-8")

    response = api_client.post(f"/api/v1/backtest/verify/{freeze_id}")
    assert response.status_code == 200
    verdict = response.json()
    assert verdict["status"] == "code_diff"
    assert verdict["code_match"] is False
    assert verdict["signal_match"] is True


def test_verify_reports_config_diff(api_client, tmp_path):
    _write_strategy(tmp_path)
    freeze_id, _ = _create_freeze(api_client, tmp_path)

    changed_evidence = _evidence(tmp_path, config=_config(slippage_bps=9.0))
    response = api_client.post(
        f"/api/v1/backtest/verify/{freeze_id}",
        json={"evidence": changed_evidence, "signals": _signals()},
    )
    assert response.status_code == 200
    verdict = response.json()
    assert verdict["status"] == "config_diff"
    assert verdict["config_match"] is False
    assert verdict["code_match"] is True


def test_verify_with_rerun_query_uses_backtest_rerun(api_client, tmp_path, monkeypatch):
    _write_strategy(tmp_path)
    freeze_id, _ = _create_freeze(api_client, tmp_path)
    calls: list[str] = []

    def fake_rerun(freeze, data_dir):
        calls.append(str(freeze["freeze_id"]))
        return _evidence(tmp_path), _signals()

    monkeypatch.setattr(api, "rerun_signal_freeze", fake_rerun)
    response = api_client.post(f"/api/v1/backtest/verify/{freeze_id}?rerun=1")
    assert response.status_code == 200
    assert response.json()["status"] == "identical"
    assert calls == [freeze_id]


def test_reproduce_appends_reproduce_jsonl(api_client, tmp_path, monkeypatch):
    _write_strategy(tmp_path)
    freeze_id, _ = _create_freeze(api_client, tmp_path)
    monkeypatch.setattr(
        api, "rerun_signal_freeze", lambda freeze, data_dir: (_evidence(tmp_path), _signals()),
    )

    first = api_client.post(f"/api/v1/backtest/reproduce/{freeze_id}")
    assert first.status_code == 200
    body = first.json()
    assert body["status"] == "identical"
    assert body["reproduce"]["file"] == "reproduce.jsonl"
    assert body["reproduce"]["entries"] == 1
    assert body["reproduce"]["last"]["status"] == "identical"

    second = api_client.post(f"/api/v1/backtest/reproduce/{freeze_id}")
    assert second.status_code == 200
    assert second.json()["reproduce"]["entries"] == 2

    lines = (tmp_path / "signal_freezes" / freeze_id / "reproduce.jsonl").read_text(
        encoding="utf-8",
    ).splitlines()
    assert len(lines) == 2
    entry = json.loads(lines[0])
    assert entry["status"] == "identical"
    assert entry["differences"] == {"missing": 0, "extra": 0, "changed": 0}


# ---------------------------------------------------------------------------
# 异常路径：400 / 404 / integrityMismatch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["not-a-hash", "a" * 63, "g" * 64, "A" * 64, "0" * 65])
def test_invalid_freeze_id_returns_400(api_client, tmp_path, bad):
    _write_strategy(tmp_path)
    for method, url in (
        ("get", f"/api/v1/backtest/freeze/{bad}"),
        ("post", f"/api/v1/backtest/verify/{bad}"),
        ("post", f"/api/v1/backtest/reproduce/{bad}"),
    ):
        response = getattr(api_client, method)(url)
        assert response.status_code == 400, (method, url, response.text)
        detail = response.json()["detail"]
        assert detail["code"] == "signalFreeze.invalidId"
    # 非法 ID 不得落盘
    assert not (tmp_path / "signal_freezes").exists()


def test_path_traversal_freeze_id_returns_400(api_client, tmp_path):
    response = api_client.get("/api/v1/backtest/freeze/..%5C..%5Cetc")
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "signalFreeze.invalidId"


def test_create_without_evidence_returns_400(api_client, tmp_path):
    missing = api_client.post(
        "/api/v1/backtest/freeze",
        json={"signal_source": "explicit", "signals": _signals()},
    )
    assert missing.status_code == 400
    assert missing.json()["detail"]["code"] == "signalFreeze.invalidRequest"

    empty = api_client.post("/api/v1/backtest/freeze", json={})
    assert empty.status_code == 400
    assert empty.json()["detail"]["code"] == "signalFreeze.invalidRequest"

    no_body = api_client.post("/api/v1/backtest/freeze")
    assert no_body.status_code == 400


def test_tampered_signals_returns_integrity_mismatch(api_client, tmp_path):
    _write_strategy(tmp_path)
    freeze_id, _ = _create_freeze(api_client, tmp_path)
    signals_path = tmp_path / "signal_freezes" / freeze_id / "signals.json"
    document = json.loads(signals_path.read_text(encoding="utf-8"))
    document["rows"][0][4] = 1.0
    signals_path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")

    fetched = api_client.get(f"/api/v1/backtest/freeze/{freeze_id}")
    assert fetched.status_code == 409
    assert fetched.json()["detail"]["code"] == "signalFreeze.integrityMismatch"

    verified = api_client.post(f"/api/v1/backtest/verify/{freeze_id}")
    assert verified.status_code == 409
    assert verified.json()["detail"]["code"] == "signalFreeze.integrityMismatch"


def test_unknown_freeze_id_returns_404(api_client):
    missing = api_client.get(f"/api/v1/backtest/freeze/{'a' * 64}")
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "signalFreeze.notFound"


# ---------------------------------------------------------------------------
# 用例 11：list 分页 + diff 计数
# ---------------------------------------------------------------------------


def test_list_paginates_without_overlap(api_client, tmp_path):
    _write_strategy(tmp_path)
    freeze_ids = []
    for index in range(3):
        # freeze_id 是输入身份（策略+数据+配置），用不同数据指纹得到三条不同冻结
        freeze_id, _ = _create_freeze(api_client, tmp_path, data_sha=f"{index + 1}" * 64)
        freeze_ids.append(freeze_id)
    assert len(set(freeze_ids)) == 3

    page1 = api_client.get("/api/v1/backtest/freezes", params={"limit": 2, "offset": 0}).json()
    page2 = api_client.get("/api/v1/backtest/freezes", params={"limit": 2, "offset": 2}).json()
    assert page1["total"] == 3
    assert page2["total"] == 3
    assert len(page1["items"]) == 2
    assert len(page2["items"]) == 1
    seen = [item["freeze_id"] for item in page1["items"] + page2["items"]]
    assert sorted(seen) == sorted(freeze_ids)

    beyond = api_client.get("/api/v1/backtest/freezes", params={"limit": 2, "offset": 5}).json()
    assert beyond["items"] == []
    assert beyond["total"] == 3

    negative = api_client.get("/api/v1/backtest/freezes", params={"limit": -1})
    assert negative.status_code == 400


def test_diff_endpoint_matches_manual_counts(api_client):
    expected = _signals()
    actual = [
        {**expected[0], "score": 90.0},                      # changed
        expected[1],                                         # same
        {                                                 # extra
            "signal_date": "2024-01-09", "symbol": "300750.SZ", "side": "buy",
            "signal_id": "sig_new", "score": 50.0, "price": 200.0, "reason": "signal",
        },
    ]
    response = api_client.post(
        "/api/v1/backtest/diff",
        json={"expected": expected, "actual": actual, "scope": "daily_signals"},
    )
    assert response.status_code == 200
    diff = response.json()
    assert diff["missing"] == 1       # expected[2] 不在 actual
    assert diff["extra"] == 1         # 新行
    assert diff["changed"] == 1       # 同键 score 变化
    assert diff["missing"] == len(diff["examples"]["missing"])
    assert diff["extra"] == len(diff["examples"]["extra"])
    assert diff["changed"] == len(diff["examples"]["changed"])
    assert diff["examples"]["changed"][0]["key"] == {
        "signal_date": "2024-01-05", "symbol": "600000.SH",
        "side": "buy", "signal_id": "sig_a",
    }

    # 规范行数组（list[list]）输入同样可用；完全一致 → 全 0
    same = api_client.post(
        "/api/v1/backtest/diff",
        json={"expected": expected, "actual": expected},
    )
    assert same.status_code == 200
    assert same.json()["missing"] == same.json()["extra"] == same.json()["changed"] == 0


# ---------------------------------------------------------------------------
# CLI 四命令 smoke
# ---------------------------------------------------------------------------


def _write_json(path: Path, value) -> Path:
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return path


def _output_field(output: str, name: str) -> str:
    match = re.search(rf"^{re.escape(name)}:\s*(\S+)\s*$", output, flags=re.MULTILINE)
    assert match is not None, output
    return match.group(1)


def test_cli_four_commands_smoke(tmp_path, monkeypatch):
    _write_strategy(tmp_path)
    evidence = _evidence(tmp_path)
    files = {
        "evidence": _write_json(tmp_path / "evidence.json", evidence),
        "strategy": _write_json(tmp_path / "strategy.json", evidence["strategy"]),
        "config": _write_json(tmp_path / "config.json", evidence["config"]),
        "signal": _write_json(tmp_path / "signals.json", {"rows": _signals()}),
    }
    runner = CliRunner()

    frozen = runner.invoke(cli_main, [
        "freeze",
        f"--evidence={files['evidence']}",
        f"--strategy={files['strategy']}",
        f"--config={files['config']}",
        f"--signal={files['signal']}",
        f"--data-dir={tmp_path}",
    ])
    assert frozen.exit_code == 0, frozen.output
    freeze_id = _output_field(frozen.output, "freeze_id")
    assert re.fullmatch(r"[0-9a-f]{64}", freeze_id)
    assert _output_field(frozen.output, "signal_sha256")
    assert "created: true" in frozen.output

    verified = runner.invoke(cli_main, [
        "verify", f"--freeze-id={freeze_id}", f"--data-dir={tmp_path}",
    ])
    assert verified.exit_code == 0, verified.output
    assert "identical" in verified.output
    assert freeze_id in verified.output

    monkeypatch.setattr(
        api, "rerun_signal_freeze", lambda freeze, data_dir: (evidence, _signals()),
    )
    reproduced = runner.invoke(cli_main, [
        "reproduce", f"--freeze-id={freeze_id}", f"--data-dir={tmp_path}",
    ])
    assert reproduced.exit_code == 0, reproduced.output
    assert "identical" in reproduced.output
    entries_match = re.search(r"reproduce\.jsonl: entries=(\d+)", reproduced.output)
    assert entries_match is not None, reproduced.output
    assert int(entries_match.group(1)) >= 1

    listed = runner.invoke(cli_main, ["list", "--limit=10", "--offset=0", f"--data-dir={tmp_path}"])
    assert listed.exit_code == 0, listed.output
    assert "freeze_id  created_at  scope  signal_sha256  row_count" in listed.output
    assert freeze_id in listed.output
    assert "total: 1" in listed.output


def test_cli_accepts_positional_freeze_id(tmp_path):
    _write_strategy(tmp_path)
    evidence = _evidence(tmp_path)
    files = {
        "evidence": _write_json(tmp_path / "evidence.json", evidence),
        "strategy": _write_json(tmp_path / "strategy.json", evidence["strategy"]),
        "config": _write_json(tmp_path / "config.json", evidence["config"]),
        "signal": _write_json(tmp_path / "signals.json", _signals()),
    }
    runner = CliRunner()
    frozen = runner.invoke(cli_main, [
        "freeze",
        f"--evidence={files['evidence']}",
        f"--strategy={files['strategy']}",
        f"--config={files['config']}",
        f"--signal={files['signal']}",
        f"--data-dir={tmp_path}",
    ])
    assert frozen.exit_code == 0, frozen.output
    freeze_id = _output_field(frozen.output, "freeze_id")

    verify = runner.invoke(cli_main, ["verify", freeze_id, f"--data-dir={tmp_path}"])
    assert verify.exit_code == 0, verify.output
    assert "identical" in verify.output


