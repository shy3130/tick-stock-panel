"""信号冻结回归守护：把 test_evidence.py 的关键路径与信号冻结联动跑一遍。

覆盖三条既有哈希/持久化口径（`backend/app/backtest/evidence.py`）：
1. `json_digest`：键序无关 / `allow_nan=False` / `default=str`，以及 config_sha256 /
   strategy.sha256 / data.sha256 的取值口径；
2. `fingerprint_frame`：行序/列序打乱不改指纹、单点变化改指纹，并经 data.sha256
   传导到 freeze_id 与 verify 判定（data_drift）；
3. 快照持久化：`save_evidence/load_evidence` 往返保持 freeze 身份；`save_signal_freeze`
   落盘内容与 integrity.files 字节指纹一致、可读回并复算 signal_sha256。

目的：后续任何改动若破坏 evidence 哈希口径，本文件立即失败。只读调用现有实现，不改模块。
"""
from __future__ import annotations

import hashlib
import json
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest

from app.backtest import signal_freeze as sf
from app.backtest.api import signal_freeze as freeze_api
from app.backtest.evidence import (
    definition_versions,
    fingerprint_frame,
    json_digest,
    load_evidence,
    runtime_version,
    save_evidence,
)
from app.strategy.engine import StrategyEngine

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


def _panel() -> pl.DataFrame:
    return pl.DataFrame([
        {
            "symbol": symbol,
            "date": date(2024, 1, 1) + timedelta(days=i),
            "open": float(i + offset),
            "high": float(i + offset + 1),
            "low": float(i + offset - 1),
            "close": float(i + offset),
            "volume": float(100 + i),
        }
        for symbol, offset in [("600000.SH", 10), ("000001.SZ", 20)]
        for i in range(12)
    ]).sort(["symbol", "date"])


def _evidence_with_frame(
    data_dir: Path,
    frame: pl.DataFrame,
    *,
    config: dict | None = None,
    runtime: dict | None = None,
    run_id: str = RUN_ID,
) -> dict:
    datasets = {"panel": fingerprint_frame(frame)}
    config = _config() if config is None else config
    runtime = runtime_version() if runtime is None else runtime
    return {
        "schema_version": 1,
        "run_id": run_id,
        "created_at": "2026-12-25T00:00:00+00:00",
        "runtime": runtime,
        "config": config,
        "config_sha256": json_digest(config),
        "strategy": _strategy_snapshot(data_dir),
        "data": {
            "sha256": json_digest({
                name: item["sha256"] for name, item in sorted(datasets.items())
            }),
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
            "signal_date": "2024-01-08", "symbol": "600000.SH", "side": "sell",
            "signal_id": "sig_exit", "score": 0, "price": 9.5, "reason": "signal",
        },
    ]


def _build(data_dir: Path, evidence: dict, *, signals: list[dict] | None = None):
    return sf.build_freeze_record(
        anchor=sf.evidence_anchor(evidence),
        signals=_signals() if signals is None else signals,
        scope="daily_signals",
        source="backtest_evidence",
        run_id=evidence.get("run_id", RUN_ID),
        signal_source="explicit",
        data_dir=data_dir,
    )


# ---------------------------------------------------------------------------
# json_digest 口径 ↔ 冻结记录三要素
# ---------------------------------------------------------------------------


def test_json_digest_contract_and_freeze_record_three_elements(tmp_path):
    _write_strategy(tmp_path)
    config = _config()
    evidence = _evidence_with_frame(tmp_path, _panel(), config=config)

    # json_digest 既有口径：键序无关 / allow_nan=False / default=str（与 test_evidence 一致）
    assert json_digest({"a": 1, "b": [2, 3]}) == json_digest({"b": [2, 3], "a": 1})
    with pytest.raises(ValueError):
        json_digest({"bad": float("nan")})
    assert json_digest({"d": date(2024, 1, 5)}) == json_digest({"d": "2024-01-05"})

    # evidence 的 config_sha256 / strategy.sha256 / definitions.sha256 口径
    assert evidence["config_sha256"] == json_digest(config)
    snapshot = evidence["strategy"]
    assert snapshot["sha256"] == json_digest({
        key: value for key, value in snapshot.items() if key != "sha256"
    })
    strategy_path = tmp_path / "strategies" / "custom" / f"{STRATEGY_ID}.py"
    direct_definitions = definition_versions(tmp_path, SimpleNamespace(file_path=str(strategy_path)))
    assert snapshot["definitions"]["sha256"] == direct_definitions["sha256"]
    assert snapshot["definitions"]["files"] == direct_definitions["files"]

    # 冻结记录原样沿用 evidence 三要素指纹（不另立口径）
    record, _ = _build(tmp_path, evidence)
    assert record["config"]["sha256"] == json_digest(config)
    assert record["strategy"]["sha256"] == snapshot["sha256"]
    assert record["data"]["sha256"] == evidence["data"]["sha256"]


# ---------------------------------------------------------------------------
# fingerprint_frame ↔ data.sha256 ↔ freeze_id
# ---------------------------------------------------------------------------


def test_fingerprint_frame_stability_drives_freeze_id(tmp_path):
    _write_strategy(tmp_path)
    frame = _panel()
    base = fingerprint_frame(frame)

    # 行序 / 列序打乱不改指纹；单点变化只影响对应列指纹与总指纹
    reordered = frame.reverse().select(list(reversed(frame.columns)))
    assert fingerprint_frame(reordered)["sha256"] == base["sha256"]
    changed = frame.with_columns((pl.col("volume") + 1).alias("volume"))
    changed_fp = fingerprint_frame(changed)
    assert changed_fp["sha256"] != base["sha256"]
    assert changed_fp["fields"]["close"] == base["fields"]["close"]
    assert changed_fp["fields"]["volume"] != base["fields"]["volume"]

    ev_base = _evidence_with_frame(tmp_path, frame)
    ev_reordered = _evidence_with_frame(tmp_path, reordered)
    ev_changed = _evidence_with_frame(tmp_path, changed)

    # data.sha256 口径：json_digest({dataset: fingerprint.sha256})
    assert ev_base["data"]["sha256"] == json_digest({"panel": base["sha256"]})
    assert ev_reordered["data"]["sha256"] == ev_base["data"]["sha256"]
    assert ev_changed["data"]["sha256"] != ev_base["data"]["sha256"]

    # 传导到 freeze_id：重排同号、变值换号
    record_base, rows = _build(tmp_path, ev_base)
    record_reordered, _ = _build(tmp_path, ev_reordered)
    record_changed, _ = _build(tmp_path, ev_changed)
    assert record_reordered["freeze_id"] == record_base["freeze_id"]
    assert record_reordered["signal"]["sha256"] == record_base["signal"]["sha256"]
    assert record_changed["freeze_id"] != record_base["freeze_id"]

    # 落盘后旧冻结 verify 变值数据 → data_drift（不得 identical）
    sf.save_signal_freeze(tmp_path, record_base, rows)
    drift = sf.verify_signal_freeze(
        tmp_path, record_base["freeze_id"], rerun=lambda _freeze: (ev_changed, _signals()),
    )
    assert drift["status"] == "data_drift"
    assert drift["data_match"] is False
    same = sf.verify_signal_freeze(
        tmp_path, record_base["freeze_id"], rerun=lambda _freeze: (ev_base, _signals()),
    )
    assert same["status"] == "identical"


# ---------------------------------------------------------------------------
# 快照持久化：evidence 往返 + freeze 落盘完整性
# ---------------------------------------------------------------------------


def test_evidence_snapshot_persistence_roundtrip_keeps_freeze_identity(tmp_path):
    _write_strategy(tmp_path)
    evidence = _evidence_with_frame(tmp_path, _panel())
    save_evidence(tmp_path, evidence)
    loaded = load_evidence(tmp_path, RUN_ID)
    assert loaded == evidence

    # 内存 evidence 与落盘读回的 evidence 产生同一 freeze 身份
    record_memory, rows_memory = _build(tmp_path, evidence)
    record_disk, rows_disk = _build(tmp_path, loaded)
    assert record_disk["freeze_id"] == record_memory["freeze_id"]
    assert record_disk["signal"]["sha256"] == record_memory["signal"]["sha256"]
    assert rows_disk == rows_memory

    # 快照持久化守卫（与 test_evidence.py 同口径）：拒绝覆盖 / 拒绝非法编号 / 缺失报错
    with pytest.raises(FileExistsError):
        save_evidence(tmp_path, evidence)
    with pytest.raises(ValueError):
        load_evidence(tmp_path, "../../secrets")
    with pytest.raises(FileNotFoundError):
        load_evidence(tmp_path, "0000000000")

    # JSON 重新序列化（键序变化）不改变三要素哈希与 freeze_id
    reserialized = json.loads(json.dumps(evidence, sort_keys=True, ensure_ascii=False))
    record_reserialized, _ = _build(tmp_path, reserialized)
    assert record_reserialized["freeze_id"] == record_memory["freeze_id"]

    # 由落盘 evidence 建的冻结：读回完整且 verify identical
    sf.save_signal_freeze(tmp_path, record_disk, rows_disk)
    assert sf.load_signal_freeze(tmp_path, record_disk["freeze_id"]) == record_disk
    verify = sf.verify_signal_freeze(
        tmp_path, record_disk["freeze_id"], rerun=lambda _freeze: (loaded, _signals()),
    )
    assert verify["status"] == "identical"


def test_freeze_snapshot_persistence_and_hash_recompute(tmp_path):
    _write_strategy(tmp_path)
    evidence = _evidence_with_frame(tmp_path, _panel())
    record, rows = _build(tmp_path, evidence)
    freeze_id = record["freeze_id"]
    sf.save_signal_freeze(tmp_path, record, rows)

    target = tmp_path / "signal_freezes" / freeze_id
    freeze_doc = json.loads((target / "freeze.json").read_text(encoding="utf-8"))
    signals_doc = json.loads((target / "signals.json").read_text(encoding="utf-8"))
    assert freeze_doc == record
    assert signals_doc["rows"] == rows
    assert signals_doc["signal_sha256"] == record["signal"]["sha256"]
    assert signals_doc["row_count"] == record["signal"]["row_count"]

    # integrity.files 的 signals.json 指纹 = 落盘字节 SHA-256
    integrity = {
        item["path"]: item["sha256"] for item in freeze_doc["integrity"]["files"]
    }
    assert integrity["signals.json"] == hashlib.sha256(
        (target / "signals.json").read_bytes()
    ).hexdigest()

    # signal_sha256 可用 canonical 行复算；freeze_id 可由三要素按 §3.2 公式复算
    assert sf.signal_output_sha256(
        rows, source="backtest_evidence", scope="daily_signals",
    ) == record["signal"]["sha256"]
    assert freeze_id == sf.compute_freeze_id(
        source=record["source"],
        scope=record["scope"],
        strategy_sha256=evidence["strategy"]["sha256"],
        data_sha256=evidence["data"]["sha256"],
        config_sha256=evidence["config_sha256"],
    )
    assert freeze_id == hashlib.sha256(sf.canonical_json({
        "schema_version": 1,
        "source": record["source"],
        "scope": record["scope"],
        "strategy_sha256": evidence["strategy"]["sha256"],
        "data_sha256": evidence["data"]["sha256"],
        "config_sha256": evidence["config_sha256"],
    })).hexdigest()


def test_runtime_version_does_not_change_freeze_id_but_marks_verdict(tmp_path):
    _write_strategy(tmp_path)
    evidence = _evidence_with_frame(tmp_path, _panel())
    record, rows = _build(tmp_path, evidence)
    sf.save_signal_freeze(tmp_path, record, rows)

    # runtime 口径来自 evidence.runtime_version()；变化不改 freeze_id，只改 verify 判定
    other_runtime = {**runtime_version(), "python": "9.9.9", "code_sha256": "e" * 64}
    changed = _evidence_with_frame(tmp_path, _panel(), runtime=other_runtime)
    changed_record, _ = _build(tmp_path, changed)
    assert changed_record["freeze_id"] == record["freeze_id"]
    assert changed_record["runtime"] != record["runtime"]

    result = sf.verify_signal_freeze(
        tmp_path, record["freeze_id"], rerun=lambda _freeze: (changed, _signals()),
    )
    assert result["status"] == "identical_runtime_diff"
    assert result["runtime_match"] is False
    assert result["signal_match"] is True
    assert result["data_match"] is True
