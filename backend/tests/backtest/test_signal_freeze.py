"""信号冻结核心单测：docs/signal_freeze_design.md §10.2 验收用例 1-8 + 规范化/存储/比对边界。"""
from __future__ import annotations

import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest

from app.backtest.evidence import definition_versions, json_digest, runtime_version
from app.backtest.signal_freeze import (
    MAX_SIGNAL_ROWS,
    SCREENER_CUSTOM_COLUMNS,
    SIGNAL_COLUMNS,
    FreezeAnchor,
    SignalFreezeError,
    build_freeze_record,
    canonical_json,
    canonical_signal_rows,
    compute_freeze_id,
    diff_signal_rows,
    evidence_anchor,
    list_signal_freezes,
    load_signal_freeze,
    reproduce_command,
    save_signal_freeze,
    signal_output_sha256,
    signal_rows_from_trades,
    verify_signal_freeze,
)

RUN_ID = "012345abcd"
STRATEGY_SOURCE = "META = {'id': 'demo', 'name': '演示策略'}\n"
RECORD_FIELDS = {
    "schema_version", "freeze_id", "created_at", "source", "scope", "run_id",
    "strategy", "data", "config", "runtime", "signal", "reproduce", "integrity",
}
REPRODUCE_FIELDS = {
    "at", "status", "signal_sha256", "expected_signal_sha256", "data_sha256",
    "runtime_match", "differences", "audit", "integrity",
}


def _dataset(sha: str = "d" * 64) -> dict:
    return {
        "sha256": sha,
        "fields": {"close": "f" * 64, "volume": "e" * 64},
        "rows": 12,
        "symbols": 2,
        "start": "2024-01-01",
        "end": "2024-01-12",
    }


def _strategy(data_dir: Path, *, source: str = STRATEGY_SOURCE) -> dict:
    path = data_dir / "strategies" / "demo.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    strategy = {
        "id": "demo",
        "backend": "matrix_native",
        "meta": {"id": "demo", "name": "演示策略", "params": []},
        "definitions": definition_versions(data_dir, SimpleNamespace(file_path=str(path))),
        "children": [],
        "changed_during_run": False,
    }
    strategy["sha256"] = json_digest(strategy)
    return strategy


def _config(**overrides) -> dict:
    config = {
        "strategy_id": "demo",
        "asset_type": "stock",
        "start": "2024-01-01",
        "end": "2024-02-01",
        "slippage_bps": 5.0,
        "params": {},
    }
    config.update(overrides)
    return config


def _evidence(
    data_dir: Path,
    *,
    datasets: dict | None = None,
    config: dict | None = None,
    strategy: dict | None = None,
    runtime: dict | None = None,
) -> dict:
    datasets = datasets if datasets is not None else {"daily_base": _dataset()}
    config = config if config is not None else _config()
    strategy = strategy if strategy is not None else _strategy(data_dir)
    runtime = runtime if runtime is not None else runtime_version()
    return {
        "schema_version": 1,
        "run_id": RUN_ID,
        "created_at": datetime.now(UTC).isoformat(),
        "runtime": runtime,
        "config": config,
        "config_sha256": json_digest(config),
        "strategy": strategy,
        "data": {
            "sha256": json_digest({key: value["sha256"] for key, value in sorted(datasets.items())}),
            "origin": "local_normalized_snapshot",
            "asset_type": "stock",
            "daily_price_basis": "qfq",
            "datasets": datasets,
        },
    }


def _signals() -> list[dict]:
    return [
        {
            "signal_date": "2024-01-05", "symbol": "600000.SH", "side": "buy",
            "signal_id": "涨停回踩", "score": 87.5, "price": 10.23456, "reason": "signal",
        },
        {
            "signal_date": "2024-01-05", "symbol": "000001.SZ", "side": "buy",
            "signal_id": "均线金叉", "score": 71.2, "price": 9.87, "reason": "signal",
        },
        {
            "signal_date": "2024-01-08", "symbol": "600000.SH", "side": "sell",
            "signal_id": "止损", "score": 0, "price": 9.5, "reason": "signal",
        },
    ]


def _build(data_dir: Path, evidence: dict | None = None, signals=None, **kwargs):
    evidence = evidence if evidence is not None else _evidence(data_dir)
    return build_freeze_record(
        anchor=evidence_anchor(evidence),
        signals=_signals() if signals is None else signals,
        scope=kwargs.pop("scope", "daily_signals"),
        source=kwargs.pop("source", "backtest_evidence"),
        run_id=kwargs.pop("run_id", RUN_ID),
        data_dir=data_dir,
        **kwargs,
    )


def _freeze_dir(data_dir: Path, freeze_id: str) -> Path:
    return data_dir / "signal_freezes" / freeze_id


# ---------------------------------------------------------------------------
# §10.2 用例 1：同一 evidence + 同一信号 -> 同一 freeze_id 与 signal_sha256
# ---------------------------------------------------------------------------


def test_same_evidence_and_signals_build_same_freeze_id_and_signal_sha256(tmp_path):
    evidence = _evidence(tmp_path)
    first, first_rows = _build(tmp_path, evidence)
    second, second_rows = _build(tmp_path, evidence)

    assert first["freeze_id"] == second["freeze_id"]
    assert first["signal"]["sha256"] == second["signal"]["sha256"]
    assert first_rows == second_rows

    # runtime 不进入 freeze_id：换运行时仍是同一冻结编号，但 runtime 字段不同
    other_runtime = {**evidence["runtime"], "python": "9.9.9", "code_sha256": "e" * 64}
    third, _ = _build(tmp_path, _evidence(tmp_path, runtime=other_runtime))
    assert third["freeze_id"] == first["freeze_id"]
    assert third["signal"]["sha256"] == first["signal"]["sha256"]
    assert third["runtime"] != first["runtime"]


def test_freeze_id_does_not_depend_on_run_id(tmp_path):
    evidence = _evidence(tmp_path)
    first, _ = _build(tmp_path, evidence, run_id="012345abcd")
    second, _ = _build(tmp_path, evidence, run_id="fedcba9876")
    assert first["freeze_id"] == second["freeze_id"]
    assert (first["run_id"], second["run_id"]) == ("012345abcd", "fedcba9876")
    # 同一冻结目录只能有一份记录：换 run_id 内容不同 -> idCollision
    rows = _build(tmp_path, evidence)[1]
    save_signal_freeze(tmp_path, first, rows)
    with pytest.raises(SignalFreezeError) as excinfo:
        save_signal_freeze(tmp_path, second, rows)
    assert excinfo.value.code == "signalFreeze.idCollision"

# ---------------------------------------------------------------------------
# §10.2 用例 2：行序/列序打乱但值相同 -> 同一 signal_sha256
# ---------------------------------------------------------------------------


def test_shuffled_rows_and_columns_hash_the_same(tmp_path):
    evidence = _evidence(tmp_path)
    base, base_rows = _build(tmp_path, evidence)
    base_sha = base["signal"]["sha256"]

    rows = _signals()
    # 行序反转 + 每行列序反转 + 大小写/空白/日期时间/浮点末位差异 + 额外列
    shuffled = [dict(reversed(list(row.items()))) for row in reversed(rows)]
    shuffled.append({
        "symbol": " 600000.sh ", "signal_date": "2024-01-05T09:35:00", "side": "BUY",
        "signal_id": "涨停回踩", "score": 87.5000000001, "price": 10.23456,
        "reason": "signal", "extra_column": "忽略",
    })
    # 重复行：去重保留最后一条，值相同不影响哈希
    shuffled.append(dict(rows[0]))
    record, canonical = _build(tmp_path, evidence, signals=shuffled)
    assert record["signal"]["sha256"] == base_sha
    assert canonical == base_rows

    # Polars DataFrame 列顺序不同、行序不同 -> 同一 signal_sha256
    frame = pl.DataFrame(rows).select(
        ["reason", "price", "score", "signal_id", "side", "symbol", "signal_date"]
    ).reverse()
    frame_record, frame_rows = _build(tmp_path, evidence, signals=frame)
    assert frame_record["signal"]["sha256"] == base_sha
    assert frame_rows == base_rows
    assert canonical_signal_rows(frame) == base_rows


# ---------------------------------------------------------------------------
# §10.2 用例 3：数据点变化 -> freeze_id 变；旧冻结 verify 返回 data_drift
# ---------------------------------------------------------------------------


def test_data_change_changes_freeze_id_and_old_freeze_reports_data_drift(tmp_path):
    evidence = _evidence(tmp_path)
    record, rows = _build(tmp_path, evidence)
    save_signal_freeze(tmp_path, record, rows)
    freeze_id = record["freeze_id"]

    changed = _evidence(tmp_path, datasets={"daily_base": _dataset("1" * 64)})
    assert changed["data"]["sha256"] != evidence["data"]["sha256"]
    assert _build(tmp_path, changed)[0]["freeze_id"] != freeze_id

    result = verify_signal_freeze(
        tmp_path, freeze_id, rerun=lambda freeze: (changed, _signals()),
    )
    assert result["status"] == "data_drift"
    assert result["data_match"] is False
    assert result["signal_match"] is True
    assert result["code_match"] is True and result["config_match"] is True

    # 同一份 evidence 重跑则判定 identical
    identical = verify_signal_freeze(
        tmp_path, freeze_id, rerun=lambda freeze: (evidence, _signals()),
    )
    assert identical["status"] == "identical"
    assert identical["runtime_match"] is True


# ---------------------------------------------------------------------------
# §10.2 用例 4：策略/定义目录任一文件变 -> code_diff
# ---------------------------------------------------------------------------


def test_strategy_file_change_reports_code_diff(tmp_path):
    evidence = _evidence(tmp_path)
    record, rows = _build(tmp_path, evidence)
    save_signal_freeze(tmp_path, record, rows)

    changed = _evidence(tmp_path, strategy=_strategy(tmp_path, source=STRATEGY_SOURCE + "SCORE = 1\n"))
    assert changed["strategy"]["sha256"] != evidence["strategy"]["sha256"]
    assert changed["data"]["sha256"] == evidence["data"]["sha256"]

    result = verify_signal_freeze(
        tmp_path, record["freeze_id"], rerun=lambda freeze: (changed, _signals()),
    )
    assert result["status"] == "code_diff"
    assert result["code_match"] is False
    assert result["data_match"] is True and result["signal_match"] is True


def test_definition_directory_change_reports_code_diff(tmp_path):
    evidence = _evidence(tmp_path)
    record, rows = _build(tmp_path, evidence)
    save_signal_freeze(tmp_path, record, rows)

    definition = tmp_path / "user_data" / "custom_signals" / "demo.json"
    definition.parent.mkdir(parents=True)
    definition.write_text('{"id": "demo", "signals": []}', encoding="utf-8")

    changed = _evidence(tmp_path, strategy=_strategy(tmp_path))
    assert changed["strategy"]["definitions"]["files"].keys() >= {"strategy", "custom_signals/demo.json"}
    assert changed["strategy"]["sha256"] != evidence["strategy"]["sha256"]

    result = verify_signal_freeze(
        tmp_path, record["freeze_id"], rerun=lambda freeze: (changed, _signals()),
    )
    assert result["status"] == "code_diff"


def test_changed_during_run_is_always_code_diff(tmp_path):
    drifted = _strategy(tmp_path)
    drifted["changed_during_run"] = True
    drifted["sha256"] = json_digest({key: value for key, value in drifted.items() if key != "sha256"})
    record, rows = _build(tmp_path, _evidence(tmp_path, strategy=drifted))
    save_signal_freeze(tmp_path, record, rows)

    result = verify_signal_freeze(
        tmp_path, record["freeze_id"], rerun=lambda freeze: (_evidence(tmp_path, strategy=drifted), _signals()),
    )
    assert result["status"] == "code_diff"
    assert result["code_match"] is False


# ---------------------------------------------------------------------------
# §10.2 用例 5：配置字段变 -> config_diff
# ---------------------------------------------------------------------------


def test_config_change_reports_config_diff(tmp_path):
    evidence = _evidence(tmp_path)
    record, rows = _build(tmp_path, evidence)
    save_signal_freeze(tmp_path, record, rows)

    changed = _evidence(tmp_path, config=_config(slippage_bps=12.0))
    assert changed["config_sha256"] != evidence["config_sha256"]
    assert _build(tmp_path, changed)[0]["freeze_id"] != record["freeze_id"]

    result = verify_signal_freeze(
        tmp_path, record["freeze_id"], rerun=lambda freeze: (changed, _signals()),
    )
    assert result["status"] == "config_diff"
    assert result["config_match"] is False
    assert result["code_match"] is True and result["data_match"] is True


# ---------------------------------------------------------------------------
# §10.2 用例 6：信号 1 行 score 变 -> signal_diff 且 differences.changed = 1
# ---------------------------------------------------------------------------


def test_single_score_change_reports_signal_diff_with_one_changed_row(tmp_path):
    evidence = _evidence(tmp_path)
    record, rows = _build(tmp_path, evidence)
    save_signal_freeze(tmp_path, record, rows)

    changed = _signals()
    changed[0]["score"] = 88.0
    result = verify_signal_freeze(
        tmp_path, record["freeze_id"], rerun=lambda freeze: (evidence, changed),
    )
    assert result["status"] == "signal_diff"
    assert result["signal_match"] is False
    assert result["data_match"] is True
    assert result["differences"]["changed"] == 1
    assert result["differences"]["missing"] == 0
    assert result["differences"]["extra"] == 0
    example = result["differences"]["examples"]["changed"][0]
    assert example["key"] == {
        "signal_date": "2024-01-05", "symbol": "600000.SH", "side": "buy", "signal_id": "涨停回踩",
    }
    assert example["expected"][4] == 87.5
    assert example["actual"][4] == 88.0

# ---------------------------------------------------------------------------
# §10.2 用例 7：并发写同一 freeze_id -> 只留一份、无临时文件残留
# ---------------------------------------------------------------------------


def test_concurrent_writes_keep_one_copy_and_leave_no_temp_files(tmp_path):
    record, rows = _build(tmp_path)
    freeze_id = record["freeze_id"]

    def write(_):
        return save_signal_freeze(tmp_path, record, rows)

    with ThreadPoolExecutor(max_workers=8) as pool:
        paths = list(pool.map(write, range(16)))

    assert len(set(paths)) == 1
    assert paths[0] == _freeze_dir(tmp_path, freeze_id)
    freeze_dir = _freeze_dir(tmp_path, freeze_id)
    assert sorted(path.name for path in freeze_dir.iterdir()) == ["freeze.json", "signals.json"]
    root = tmp_path / "signal_freezes"
    leftovers = [
        path.name for path in root.iterdir()
        if path.is_file() and (path.name.endswith(".tmp") or path.name.endswith(".lock"))
    ]
    assert leftovers == []
    index_lines = (root / "index.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(index_lines) == 1
    assert json.loads(index_lines[0])["freeze_id"] == freeze_id
    assert load_signal_freeze(tmp_path, freeze_id) == record


def test_save_is_idempotent_for_same_content_and_rejects_different_content(tmp_path):
    record, rows = _build(tmp_path)
    target = save_signal_freeze(tmp_path, record, rows)

    # 独立重建（created_at 不同）但内容相同 -> 幂等返回既有目录
    again, again_rows = _build(tmp_path)
    assert save_signal_freeze(tmp_path, again, again_rows) == target
    assert load_signal_freeze(tmp_path, record["freeze_id"]) == record

    # 三要素相同（同一 freeze_id）但信号不同 -> idCollision，不覆盖既有记录
    other = _signals()
    other[0]["score"] = 66.0
    collision, collision_rows = _build(tmp_path, signals=other)
    assert collision["freeze_id"] == record["freeze_id"]
    with pytest.raises(SignalFreezeError) as excinfo:
        save_signal_freeze(tmp_path, collision, collision_rows)
    assert excinfo.value.code == "signalFreeze.idCollision"
    assert load_signal_freeze(tmp_path, record["freeze_id"]) == record


# ---------------------------------------------------------------------------
# §10.2 用例 8：非法 freeze_id -> invalidId；signals.json 被改 -> integrityMismatch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        "../" + "a" * 64,
        "a" * 63,
        "a" * 65,
        "A" * 64,
        "g" * 64,
        "",
        "not-a-freeze-id",
        "a" * 64 + "\n",
        None,
        123,
    ],
)
def test_invalid_freeze_id_is_rejected(tmp_path, bad):
    with pytest.raises(SignalFreezeError) as excinfo:
        load_signal_freeze(tmp_path, bad)
    assert excinfo.value.code == "signalFreeze.invalidId"

    with pytest.raises(SignalFreezeError) as excinfo:
        save_signal_freeze(tmp_path, {"freeze_id": bad}, [])
    assert excinfo.value.code == "signalFreeze.invalidId"


def test_tampered_signals_json_reports_integrity_mismatch(tmp_path):
    record, rows = _build(tmp_path)
    save_signal_freeze(tmp_path, record, rows)
    freeze_id = record["freeze_id"]
    path = _freeze_dir(tmp_path, freeze_id) / "signals.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["rows"][0][4] = 99.0
    path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(SignalFreezeError) as excinfo:
        load_signal_freeze(tmp_path, freeze_id)
    assert excinfo.value.code == "signalFreeze.integrityMismatch"


def test_tampered_freeze_json_reports_integrity_mismatch(tmp_path):
    record, rows = _build(tmp_path)
    save_signal_freeze(tmp_path, record, rows)
    freeze_id = record["freeze_id"]
    path = _freeze_dir(tmp_path, freeze_id) / "freeze.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["config"]["effective"]["slippage_bps"] = 0.0
    path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(SignalFreezeError) as excinfo:
        load_signal_freeze(tmp_path, freeze_id)
    assert excinfo.value.code == "signalFreeze.integrityMismatch"


def test_load_missing_freeze_reports_not_found(tmp_path):
    with pytest.raises(SignalFreezeError) as excinfo:
        load_signal_freeze(tmp_path, "a" * 64)
    assert excinfo.value.code == "signalFreeze.notFound"


def test_freeze_directory_symlink_is_rejected(tmp_path):
    record, rows = _build(tmp_path)
    root = tmp_path / "signal_freezes"
    root.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    try:
        (root / record["freeze_id"]).symlink_to(elsewhere, target_is_directory=True)
    except OSError:
        pytest.skip("当前环境不允许创建目录符号链接")

    with pytest.raises(SignalFreezeError) as excinfo:
        save_signal_freeze(tmp_path, record, rows)
    assert excinfo.value.code == "signalFreeze.invalidId"
    with pytest.raises(SignalFreezeError) as excinfo:
        load_signal_freeze(tmp_path, record["freeze_id"])
    assert excinfo.value.code == "signalFreeze.invalidId"

# ---------------------------------------------------------------------------
# §3.2 哈希公式与 §4.1 记录结构
# ---------------------------------------------------------------------------


def test_freeze_id_and_signal_sha256_match_design_formula(tmp_path):
    evidence = _evidence(tmp_path)
    record, rows = _build(tmp_path, evidence)

    expected_id = hashlib.sha256(canonical_json({
        "schema_version": 1,
        "source": "backtest_evidence",
        "scope": "daily_signals",
        "strategy_sha256": evidence["strategy"]["sha256"],
        "data_sha256": evidence["data"]["sha256"],
        "config_sha256": evidence["config_sha256"],
    })).hexdigest()
    assert record["freeze_id"] == expected_id
    assert record["freeze_id"] == compute_freeze_id(
        source="backtest_evidence",
        scope="daily_signals",
        strategy_sha256=evidence["strategy"]["sha256"],
        data_sha256=evidence["data"]["sha256"],
        config_sha256=evidence["config_sha256"],
    )
    assert record["signal"]["sha256"] == hashlib.sha256(canonical_json({
        "schema_version": 1,
        "source": "backtest_evidence",
        "scope": "daily_signals",
        "columns": list(SIGNAL_COLUMNS),
        "rows": rows,
    })).hexdigest()
    assert record["signal"]["sha256"] == signal_output_sha256(
        rows, source="backtest_evidence", scope="daily_signals",
    )

    # source / scope 是域分隔：换任一维度编号就变
    assert compute_freeze_id(
        source="screener_preset", scope="daily_signals",
        strategy_sha256=evidence["strategy"]["sha256"],
        data_sha256=evidence["data"]["sha256"],
        config_sha256=evidence["config_sha256"],
    ) != record["freeze_id"]
    assert compute_freeze_id(
        source="backtest_evidence", scope="minute_signals",
        strategy_sha256=evidence["strategy"]["sha256"],
        data_sha256=evidence["data"]["sha256"],
        config_sha256=evidence["config_sha256"],
    ) != record["freeze_id"]

    # columns 参与 signal_sha256
    assert signal_output_sha256(
        rows, source="backtest_evidence", scope="daily_signals", columns=SCREENER_CUSTOM_COLUMNS,
    ) != record["signal"]["sha256"]


def test_canonical_json_uses_fixed_separators_and_sort_keys():
    assert canonical_json({"b": 1, "a": "值"}) == b'{"a":"\xe5\x80\xbc","b":1}'
    with pytest.raises(ValueError):
        canonical_json({"value": float("nan")})


def test_record_has_exactly_the_schema_fields(tmp_path):
    record, rows = _build(tmp_path)

    assert set(record) == RECORD_FIELDS
    assert record["schema_version"] == 1
    assert record["source"] == "backtest_evidence"
    assert record["scope"] == "daily_signals"
    assert record["run_id"] == RUN_ID
    assert set(record["strategy"]) == {
        "sha256", "id", "backend", "definitions", "children", "changed_during_run",
    }
    assert "meta" not in record["strategy"]
    assert set(record["strategy"]["definitions"]) == {"sha256", "files"}
    assert set(record["data"]) == {"sha256", "asset_type", "daily_price_basis", "origin", "datasets"}
    assert set(record["data"]["datasets"]["daily_base"]) == {
        "sha256", "rows", "symbols", "start", "end", "fields",
    }
    assert set(record["config"]) == {"effective", "sha256"}
    assert record["config"]["effective"]["slippage_bps"] == 5.0
    assert set(record["runtime"]) == {
        "application", "python", "polars", "numpy", "code_sha256", "code_files",
    }
    assert set(record["signal"]) == {"sha256", "row_count", "columns", "file", "source"}
    assert record["signal"]["columns"] == list(SIGNAL_COLUMNS)
    assert record["signal"]["file"] == "signals.json"
    assert record["signal"]["source"] == "trades"
    assert record["signal"]["row_count"] == len(rows)
    assert set(record["reproduce"]) == {"command", "entry", "cwd"}
    assert record["reproduce"]["command"] == reproduce_command(record["freeze_id"], data_dir=tmp_path)
    assert set(record["integrity"]) == {"record_sha256", "files"}
    assert [entry["path"] for entry in record["integrity"]["files"]] == ["signals.json"]

    body = json.loads(json.dumps(record))
    body["integrity"]["record_sha256"] = None
    assert record["integrity"]["record_sha256"] == hashlib.sha256(canonical_json(body)).hexdigest()

    # audit 是可选字段：只有传入时才出现
    with_audit, _ = _build(tmp_path, audit={"status": "clean", "source": "quant-signal-audit"})
    assert set(with_audit) == RECORD_FIELDS | {"audit"}
    assert with_audit["audit"]["status"] == "clean"


def test_evidence_anchor_maps_evidence_fields(tmp_path):
    evidence = _evidence(tmp_path)
    anchor = evidence_anchor(evidence)
    assert isinstance(anchor, FreezeAnchor)
    assert anchor.strategy_sha256 == evidence["strategy"]["sha256"]
    assert anchor.data_sha256 == evidence["data"]["sha256"]
    assert anchor.config_sha256 == evidence["config_sha256"]
    assert anchor.strategy == evidence["strategy"]
    assert anchor.data == evidence["data"]
    assert anchor.config == {"effective": evidence["config"], "sha256": evidence["config_sha256"]}
    assert anchor.runtime == evidence["runtime"]

    with pytest.raises(ValueError):
        evidence_anchor({})


def test_signals_json_matches_design_document(tmp_path):
    record, rows = _build(tmp_path)
    save_signal_freeze(tmp_path, record, rows)
    document = json.loads(
        (_freeze_dir(tmp_path, record["freeze_id"]) / "signals.json").read_text(encoding="utf-8")
    )
    assert set(document) == {
        "schema_version", "freeze_id", "scope", "columns", "rows", "row_count", "signal_sha256",
    }
    assert document["freeze_id"] == record["freeze_id"]
    assert document["columns"] == list(SIGNAL_COLUMNS)
    assert document["rows"] == rows
    assert document["row_count"] == len(rows)
    assert document["signal_sha256"] == record["signal"]["sha256"]


def test_save_rejects_rows_that_do_not_match_the_record(tmp_path):
    record, rows = _build(tmp_path)
    tampered = [list(row) for row in rows]
    tampered[0][4] = 1.0
    with pytest.raises(SignalFreezeError) as excinfo:
        save_signal_freeze(tmp_path, record, tampered)
    assert excinfo.value.code == "signalFreeze.integrityMismatch"
    assert not _freeze_dir(tmp_path, record["freeze_id"]).exists()


def test_save_rejects_record_whose_digest_was_edited(tmp_path):
    record, rows = _build(tmp_path)
    edited = json.loads(json.dumps(record))
    edited["config"]["effective"]["slippage_bps"] = 0.0
    with pytest.raises(SignalFreezeError) as excinfo:
        save_signal_freeze(tmp_path, edited, rows)
    assert excinfo.value.code == "signalFreeze.integrityMismatch"

# ---------------------------------------------------------------------------
# §3.3 规范化与 trades 派生
# ---------------------------------------------------------------------------


def test_canonical_signal_rows_normalizes_and_deduplicates():
    rows = canonical_signal_rows([
        {
            "signal_date": "2024-01-08T14:30:00", "symbol": " 600000.sh ", "side": "SELL",
            "signal_id": None, "score": float("nan"), "price": float("inf"),
            "reason": None, "unused": 1,
        },
        {
            "signal_date": "2024-01-05", "symbol": "000001.sz", "side": "buy",
            "signal_id": "b", "score": 1.23456, "price": 2.0, "reason": "first",
        },
        {
            "signal_date": "2024-01-05", "symbol": "000001.sz", "side": "buy",
            "signal_id": "b", "score": 1.23456, "price": 2.0, "reason": "second",
        },
    ])
    assert rows == [
        ["2024-01-05", "000001.SZ", "buy", "b", 1.2346, 2.0, "second"],
        ["2024-01-08", "600000.SH", "sell", "", None, None, ""],
    ]
    # 规范化结果可直接参与 allow_nan=False 的哈希计算
    signal_output_sha256(rows, source="backtest_evidence", scope="daily_signals")


def test_canonical_signal_rows_sorts_none_scores_before_numbers():
    rows = canonical_signal_rows([
        {"signal_date": "2024-01-05", "symbol": "A", "side": "buy", "signal_id": "", "score": 1.0, "price": 1.0},
        {"signal_date": "2024-01-05", "symbol": "A", "side": "buy", "signal_id": "", "score": None, "price": 1.0},
    ])
    assert rows == [
        ["2024-01-05", "A", "buy", "", None, 1.0, ""],
        ["2024-01-05", "A", "buy", "", 1.0, 1.0, ""],
    ]


def test_canonical_signal_rows_minute_scope_keeps_time():
    rows = canonical_signal_rows(
        [{"signal_date": "2024-01-05 09:35:00", "symbol": "600000.SH", "side": "buy", "score": 1.0}],
        scope="minute_signals",
    )
    assert rows[0][0] == "2024-01-05T09:35:00"
    daily = canonical_signal_rows(
        [{"signal_date": "2024-01-05T09:35:00", "symbol": "600000.SH", "side": "buy", "score": 1.0}],
    )
    assert daily[0][0] == "2024-01-05"


def test_signal_output_sha256_rejects_nan_and_oversized_rows():
    with pytest.raises(ValueError):
        signal_output_sha256(
            [["2024-01-05", "600000", "buy", "", float("nan"), None, ""]],
            source="backtest_evidence", scope="daily_signals",
        )
    too_many = [["2024-01-05", f"{index:06d}", "buy", "", 1.0, 1.0, ""] for index in range(MAX_SIGNAL_ROWS + 1)]
    with pytest.raises(SignalFreezeError) as excinfo:
        signal_output_sha256(too_many, source="backtest_evidence", scope="daily_signals")
    assert excinfo.value.code == "signalFreeze.tooManySignals"


def test_more_than_row_limit_is_rejected(tmp_path):
    too_many = [
        {
            "signal_date": "2024-01-05", "symbol": f"{index:06d}", "side": "buy",
            "signal_id": "", "score": 1.0, "price": 1.0,
        }
        for index in range(MAX_SIGNAL_ROWS + 1)
    ]
    with pytest.raises(SignalFreezeError) as excinfo:
        canonical_signal_rows(too_many)
    assert excinfo.value.code == "signalFreeze.tooManySignals"


def test_signal_rows_from_trades_maps_entry_and_exit_signal_rows():
    trades = [
        {
            "symbol": "600000.SH", "entry_signal_date": "2024-01-05T00:00:00",
            "entry_signal_id": "涨停回踩", "entry_score": 87.512345, "entry_price": 10.23456,
            "exit_reason": "signal", "exit_signal_date": "2024-01-08T00:00:00",
            "exit_signal_id": "止损", "exit_price": 9.5,
        },
        {
            "symbol": "000001.SZ", "entry_signal_date": "2024-01-05", "entry_signal_id": None,
            "entry_score": None, "entry_price": None,
            "exit_reason": "max_hold", "exit_signal_date": "2024-01-09", "exit_signal_id": "x",
        },
    ]
    rows = signal_rows_from_trades(trades)
    assert [row["side"] for row in rows] == ["buy", "sell", "buy"]
    assert rows[0] == {
        "signal_date": "2024-01-05", "symbol": "600000.SH", "side": "buy", "signal_id": "涨停回踩",
        "score": 87.5123, "price": 10.2346, "reason": "signal",
    }
    assert rows[1]["signal_date"] == "2024-01-08"
    assert rows[1]["signal_id"] == "止损"
    assert rows[1]["price"] == 9.5
    assert rows[2] == {
        "signal_date": "2024-01-05", "symbol": "000001.SZ", "side": "buy", "signal_id": "",
        "score": 0.0, "price": None, "reason": "signal",
    }
    minute = signal_rows_from_trades(trades[:1], scope="minute_signals")
    assert minute[0]["signal_date"] == "2024-01-05T00:00:00"


# ---------------------------------------------------------------------------
# §3.4 差异比对
# ---------------------------------------------------------------------------


def test_diff_signal_rows_reports_missing_extra_changed_and_tolerance():
    expected = canonical_signal_rows(_signals())
    assert expected[1][1] == "600000.SH" and expected[1][2] == "buy"

    actual = [list(row) for row in expected]
    actual[1][4] = 88.0                     # changed: 同键，score 变
    actual.pop(0)                           # missing: 000001.SZ buy
    actual.append(["2024-01-09", "300750.SZ", "buy", "新信号", 50.0, 100.0, "signal"])  # extra

    diff = diff_signal_rows(expected, actual)
    assert (diff["missing"], diff["extra"], diff["changed"]) == (1, 1, 1)
    assert diff["examples"]["missing"][0]["key"]["symbol"] == "000001.SZ"
    assert diff["examples"]["extra"][0]["key"]["symbol"] == "300750.SZ"
    changed = diff["examples"]["changed"][0]
    assert changed["key"]["signal_id"] == "涨停回踩"
    assert changed["expected"][4] == 87.5 and changed["actual"][4] == 88.0

    # 容差内（rtol=1e-6, atol=1e-7）不报差异
    tolerant = [list(row) for row in expected]
    tolerant[1][4] = expected[1][4] * (1 + 5e-7)
    assert diff_signal_rows(expected, tolerant)["changed"] == 0
    assert diff_signal_rows(expected, expected)["missing"] == 0

    # 仅 reason 变化也算 changed
    renamed = [list(row) for row in expected]
    renamed[1][6] = "other"
    assert diff_signal_rows(expected, renamed)["changed"] == 1

# ---------------------------------------------------------------------------
# §5 存储：列表、索引重建、复现历史
# ---------------------------------------------------------------------------


def test_list_signal_freezes_is_newest_first_and_paginates(tmp_path):
    first, first_rows = _build(tmp_path)
    save_signal_freeze(tmp_path, first, first_rows)
    time.sleep(0.02)  # 保证 created_at 可区分（Windows 上 datetime.now 粒度较粗）
    second, second_rows = _build(tmp_path, _evidence(tmp_path, config=_config(slippage_bps=9.0)))
    save_signal_freeze(tmp_path, second, second_rows)

    listed = list_signal_freezes(tmp_path)
    assert [item["freeze_id"] for item in listed] == [second["freeze_id"], first["freeze_id"]]
    assert set(listed[0]) == {
        "freeze_id", "created_at", "run_id", "scope", "signal_sha256", "row_count",
    }
    assert listed[0]["signal_sha256"] == second["signal"]["sha256"]
    assert listed[0]["row_count"] == second["signal"]["row_count"]
    assert listed[0]["scope"] == "daily_signals"
    assert listed[0]["run_id"] == RUN_ID

    assert [item["freeze_id"] for item in list_signal_freezes(tmp_path, limit=1, offset=1)] == [
        first["freeze_id"],
    ]
    assert list_signal_freezes(tmp_path, limit=1, offset=5) == []
    assert list_signal_freezes(tmp_path / "missing") == []


def test_list_signal_freezes_rebuilds_from_directories_when_index_is_missing(tmp_path):
    record, rows = _build(tmp_path)
    save_signal_freeze(tmp_path, record, rows)
    root = tmp_path / "signal_freezes"

    (root / "index.jsonl").unlink()
    listed = list_signal_freezes(tmp_path)
    assert [item["freeze_id"] for item in listed] == [record["freeze_id"]]
    assert listed[0]["signal_sha256"] == record["signal"]["sha256"]

    (root / "index.jsonl").write_text("{not json\n", encoding="utf-8")
    assert [item["freeze_id"] for item in list_signal_freezes(tmp_path)] == [record["freeze_id"]]

    # 索引里的陈旧条目（目录已不存在）被忽略
    (root / "index.jsonl").write_text(
        json.dumps({"freeze_id": "b" * 64, "created_at": "2099-01-01T00:00:00+00:00"}) + "\n",
        encoding="utf-8",
    )
    assert [item["freeze_id"] for item in list_signal_freezes(tmp_path)] == [record["freeze_id"]]


def test_verify_appends_reproduce_history(tmp_path):
    record, rows = _build(tmp_path)
    save_signal_freeze(tmp_path, record, rows)
    freeze_id = record["freeze_id"]

    verify_signal_freeze(tmp_path, freeze_id, rerun=lambda freeze: (_evidence(tmp_path), _signals()))
    verify_signal_freeze(
        tmp_path, freeze_id,
        rerun=lambda freeze: (_evidence(tmp_path, config=_config(slippage_bps=1.0)), _signals()),
    )
    lines = (_freeze_dir(tmp_path, freeze_id) / "reproduce.jsonl").read_text(
        encoding="utf-8"
    ).splitlines()
    assert len(lines) == 2
    first, second = (json.loads(line) for line in lines)
    assert set(first) == REPRODUCE_FIELDS
    assert first["status"] == "identical"
    assert first["signal_sha256"] == record["signal"]["sha256"]
    assert first["expected_signal_sha256"] == record["signal"]["sha256"]
    assert first["runtime_match"] is True
    assert first["differences"] == {"missing": 0, "extra": 0, "changed": 0}
    assert set(first["audit"]) == {"report_date", "flag_count"}
    assert set(first["integrity"]) == {"status", "flags"}
    assert second["status"] == "config_diff"


def test_verify_reports_identical_runtime_diff_when_only_runtime_changed(tmp_path):
    record, rows = _build(tmp_path)
    save_signal_freeze(tmp_path, record, rows)
    other_runtime = {**record["runtime"], "python": "9.9.9"}
    result = verify_signal_freeze(
        tmp_path, record["freeze_id"],
        rerun=lambda freeze: (_evidence(tmp_path, runtime=other_runtime), _signals()),
    )
    assert result["status"] == "identical_runtime_diff"
    assert result["runtime_match"] is False
    assert result["signal_match"] is True


def test_verify_reports_error_when_rerun_fails(tmp_path):
    record, rows = _build(tmp_path)
    save_signal_freeze(tmp_path, record, rows)

    def boom(freeze):
        raise RuntimeError("数据缺失")

    result = verify_signal_freeze(tmp_path, record["freeze_id"], rerun=boom)
    assert result["status"] == "error"
    assert "数据缺失" in result["error"]
    assert result["signal_match"] is False
    history = (_freeze_dir(tmp_path, record["freeze_id"]) / "reproduce.jsonl").read_text(
        encoding="utf-8"
    ).splitlines()
    assert json.loads(history[-1])["status"] == "error"


def test_verify_accepts_canonical_rows_from_rerun(tmp_path):
    record, rows = _build(tmp_path)
    save_signal_freeze(tmp_path, record, rows)
    result = verify_signal_freeze(
        tmp_path, record["freeze_id"],
        rerun=lambda freeze: (_evidence(tmp_path), [list(row) for row in rows]),
    )
    assert result["status"] == "identical"

def test_build_freeze_record_works_with_design_signature(tmp_path):
    evidence = _evidence(tmp_path)
    record, rows = build_freeze_record(
        anchor=evidence_anchor(evidence),
        signals=_signals(),
        scope="daily_signals",
        source="backtest_evidence",
        run_id=RUN_ID,
    )
    reference, reference_rows = _build(tmp_path, evidence)
    assert record["freeze_id"] == reference["freeze_id"]
    assert record["signal"]["sha256"] == reference["signal"]["sha256"]
    assert rows == reference_rows
    assert record["reproduce"]["command"].startswith(
        "cd backend && uv run python scripts/signal_freeze_cli.py verify "
    )
    assert record["reproduce"]["entry"] == "app.backtest.signal_freeze.verify_signal_freeze"