"""审计桥接测试（docs/signal_freeze_design.md §8 + 验收用例 18）。

覆盖：
- 5 类红旗 ↔ 5 类 IntegrityIssue.kind 双向映射表（红旗名/严重度/触发条件/处置建议）；
- 5 类红旗各构造一个触发场景，断言 kind/严重度/处置建议均非空且每类恰好命中一次；
- 干净冻结不产生 Issue；
- 复现历史（data_drift 等）与信号异常可被扫描发现；
- 冻结记录完整性被破坏时扫描返回 corrupt Issue。
"""
from __future__ import annotations

import json
import pytest
from collections import Counter
from datetime import date
from pathlib import Path

from app.backtest import audit_bridge as bridge
from app.backtest import signal_freeze as sf
from app.backtest.api import signal_freeze as freeze_api
from app.backtest.evidence import json_digest, runtime_version
from app.backtest.reproduce import append_reproduce_entry

RUN_ID = "012345abcd"

RED_FLAGS = [
    {"type": "DATA_MISMATCH", "code": "600000", "level": "-", "msg": "三级末日不齐: {'day': '2026-09-10', '30min': '2026-09-11'}"},
    {"type": "BI_STALE", "code": "600000", "level": "day", "msg": "末笔止 2026-08-01 距末根 2026-09-11 滞后 47 根"},
    {"type": "NOISE", "code": "000001", "level": "5min", "msg": "末笔幅度 0.50%<1.5% 方向不可信"},
    {"type": "DIVERGE", "code": "000001", "level": "day", "msg": "末笔=up 但近20根斜率 -0.42(稳健=down)"},
    {"type": "ALGO_INCONSISTENT", "code": "300750", "level": "30min/5min", "msg": "30min末笔=up 但 5min末笔=down（方向矛盾）"},
]

AUDIT_DOC = {
    "source": "quant-signal-audit",
    "status": "flagged",
    "audited": 3,
    "flag_count": len(RED_FLAGS),
    "by_type": dict(Counter(flag["type"] for flag in RED_FLAGS)),
    "flags": RED_FLAGS,
    "report_date": "2026-12-25",
}

STRATEGY_SOURCE = (
    "META = {'id': 'demo', 'name': '演示策略', "
    "'params': [{'id': 'lookback', 'type': 'int', 'default': 5}]}\n"
    "ENTRY_SIGNALS = ['sig_a']\n"
    "\n"
    "def filter(panel, params):\n"
    "    return panel['close'] > 0\n"
)


def _write_strategy(data_dir: Path) -> Path:
    path = data_dir / "strategies" / "custom" / "demo.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(STRATEGY_SOURCE, encoding="utf-8")
    return path


def _config() -> dict:
    from app.backtest.strategy import StrategyBacktestConfig, StrategyBacktestService

    return StrategyBacktestService._config_to_dict(StrategyBacktestConfig(
        strategy_id="demo",
        symbols=None,
        start=date(2024, 1, 1),
        end=date(2024, 2, 1),
        params={"lookback": 5},
        overrides={"score_min": 60},
        slippage_bps=5.0,
    ))


def _evidence(data_dir: Path) -> dict:
    snapshot = freeze_api.load_strategy_snapshot(data_dir, "demo")
    assert snapshot is not None
    config = _config()
    datasets = {
        "daily_base": {
            "sha256": "d" * 64,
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
            "sha256": json_digest({"daily_base": "d" * 64}),
            "origin": "local_normalized_snapshot",
            "asset_type": "stock",
            "daily_price_basis": "qfq",
            "datasets": datasets,
        },
    }


def _signals(*, side: str = "buy") -> list[dict]:
    return [
        {
            "signal_date": "2024-01-05", "symbol": "600000.SH", "side": side,
            "signal_id": "sig_a", "score": 87.5, "price": 10.23456, "reason": "signal",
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
    audit: dict | None = None,
    signals: list[dict] | None = None,
) -> str:
    _write_strategy(data_dir)
    evidence = _evidence(data_dir)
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
    return record["freeze_id"]


# ---------------------------------------------------------------------------
# 用例 18：5 类红旗各命中一次
# ---------------------------------------------------------------------------


def test_scan_five_red_flags_each_hit_once(tmp_path):
    freeze_id = _save_freeze(tmp_path, audit=AUDIT_DOC)
    issues = bridge.scan_for_issues(freeze_id, data_dir=tmp_path)

    assert len(issues) == 5
    assert [issue["flag"] for issue in issues] == [flag["type"] for flag in RED_FLAGS]
    counts = Counter(issue["flag"] for issue in issues)
    assert all(counts[flag["type"]] == 1 for flag in RED_FLAGS)

    assert {issue["kind"] for issue in issues} == {
        "snapshot", "missing", "corrupt", "invalid", "unconfirmed",
    }
    assert {issue["issue_code"] for issue in issues} == {issue["kind"] for issue in issues}
    assert {issue["issue_code"] for issue in issues} == {code.value for code in bridge.IssueCode}

    for issue in issues:
        assert issue["kind"] in {code.value for code in bridge.IssueCode}
        assert issue["severity"] in {severity.value for severity in bridge.Severity}
        assert issue["detail"].strip()
        assert issue["suggested_action"].strip()
        assert issue["source"] == "quant-signal-audit"


def test_mapping_table_is_bidirectional_and_complete():
    table = bridge.mapping_table()
    assert len(table) == 5
    assert {row["flag"] for row in table} == {
        "DATA_MISMATCH", "BI_STALE", "NOISE", "DIVERGE", "ALGO_INCONSISTENT",
    }
    assert {row["issue_code"] for row in table} == {
        "snapshot", "missing", "corrupt", "invalid", "unconfirmed",
    }
    assert len(bridge.FLAG_TO_MAPPING) == 5
    assert len(bridge.ISSUE_TO_MAPPING) == 5
    for row in table:
        assert row["severity"].strip()
        assert row["trigger"].strip()
        assert row["suggested_action"].strip()
        forward = bridge.mapping_for_flag(row["flag"])
        backward = bridge.mapping_for_issue(row["issue_code"])
        assert forward is not None and backward is not None
        assert forward is backward
        assert forward.issue_code.value == row["issue_code"]
        assert backward.flag == row["flag"]

    assert bridge.mapping_for_flag("DATA_***").flag == "DATA_MISMATCH"
    assert bridge.mapping_for_flag("UNKNOWN_FLAG") is None
    assert bridge.mapping_for_issue("recompute") is None


# ---------------------------------------------------------------------------
# 干净场景 / 历史 / 信号异常 / 完整性破坏
# ---------------------------------------------------------------------------


def test_scan_clean_freeze_returns_no_issues(tmp_path):
    freeze_id = _save_freeze(tmp_path)
    assert bridge.scan_for_issues(freeze_id, data_dir=tmp_path) == []


def test_scan_detects_reproduce_history_data_drift(tmp_path):
    freeze_id = _save_freeze(tmp_path)
    append_reproduce_entry(freeze_id, {
        "freeze_id": freeze_id,
        "freeze_version": 1,
        "status": "data_drift",
        "verdict": "data_drift",
        "created_at": "2026-12-26T00:00:00+00:00",
        "started_at": "2026-12-26T00:00:00+00:00",
        "finished_at": "2026-12-26T00:00:00+00:00",
        "differences": {"missing": 0, "extra": 0, "changed": 0},
        "issues": [],
    }, data_dir=tmp_path)

    issues = bridge.scan_for_issues(freeze_id, data_dir=tmp_path)
    assert len(issues) == 1
    issue = issues[0]
    assert issue["kind"] == "missing"
    assert issue["issue_code"] == "missing"
    assert "data_drift" in issue["detail"]
    assert issue["severity"] == "high"
    assert issue["suggested_action"].strip()
    assert issue["source"] == "reproduce_history"


def test_scan_detects_invalid_signal_row(tmp_path):
    freeze_id = _save_freeze(tmp_path, signals=_signals(side="hold"))
    issues = bridge.scan_for_issues(freeze_id, data_dir=tmp_path)
    assert len(issues) == 1
    issue = issues[0]
    assert issue["kind"] == "invalid"
    assert issue["severity"] == "medium"
    assert "side" in issue["detail"]
    assert issue["suggested_action"].strip()


def test_scan_reports_integrity_mismatch_as_corrupt_issue(tmp_path):
    freeze_id = _save_freeze(tmp_path)
    freeze_path = tmp_path / "signal_freezes" / freeze_id / "freeze.json"
    document = json.loads(freeze_path.read_text(encoding="utf-8"))
    document["config"]["effective"]["slippage_bps"] = 99.0
    freeze_path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")

    issues = bridge.scan_for_issues(freeze_id, data_dir=tmp_path)
    assert len(issues) == 1
    assert issues[0]["kind"] == "corrupt"
    assert issues[0]["severity"] == "high"
    assert issues[0]["detail"].strip()
    assert issues[0]["suggested_action"].strip()


# ---------------------------------------------------------------------------
# R5 补测：复现判定其余 4 条状态 + by_type 分支 + 未知旗标 + signals 缺失
# ---------------------------------------------------------------------------

_HISTORY_STATUS_CASES = [
    ("signal_diff", "invalid", "high"),
    ("code_diff", "unconfirmed", "high"),
    ("config_diff", "unconfirmed", "medium"),
    ("error", "corrupt", "high"),
]


@pytest.mark.parametrize("status, expected_kind, expected_severity", _HISTORY_STATUS_CASES)
def test_scan_detects_reproduce_history_all_statuses(
    tmp_path, status, expected_kind, expected_severity,
):
    """_HISTORY_STATUS_ISSUES 5 条状态全部命中（原只测了 data_drift）。"""
    freeze_id = _save_freeze(tmp_path)
    append_reproduce_entry(freeze_id, {
        "freeze_id": freeze_id,
        "freeze_version": 1,
        "status": status,
        "verdict": status,
        "created_at": "2026-12-26T00:00:00+00:00",
        "started_at": "2026-12-26T00:00:00+00:00",
        "finished_at": "2026-12-26T00:00:00+00:00",
        "differences": {"missing": 0, "extra": 0, "changed": 0},
        "issues": [],
    }, data_dir=tmp_path)

    issues = bridge.scan_for_issues(freeze_id, data_dir=tmp_path)
    assert len(issues) == 1, f"{status} 应产出 1 条 issue"
    issue = issues[0]
    assert issue["kind"] == expected_kind
    assert issue["severity"] == expected_severity
    assert issue["source"] == "reproduce_history"
    assert status in issue["detail"]


def test_scan_audit_by_type_without_flags(tmp_path):
    """外部审计只给 by_type 计数、不给 flags 明细时仍能产出 issue。"""
    freeze_id = _save_freeze(tmp_path, audit={
        "source": "quant-signal-audit",
        "status": "flagged",
        "audited": 3,
        "flag_count": 2,
        "by_type": {"DATA_MISMATCH": 1, "NOISE": 1},
        "report_date": "2026-12-26",
    })
    issues = bridge.scan_for_issues(freeze_id, data_dir=tmp_path)
    kinds = sorted(i["kind"] for i in issues)
    assert kinds == ["invalid", "missing"]
    assert all(i["source"] == "quant-signal-audit" for i in issues)
    assert all("外部审计报告计数" in i["detail"] for i in issues)


def test_scan_unknown_flag_falls_back_to_unconfirmed(tmp_path):
    """外部审计旗标不在 5 类映射中 → 降级为 UNCONFIRMED + LOW，不丢弃。"""
    freeze_id = _save_freeze(tmp_path, audit={
        "source": "quant-signal-audit",
        "flags": [{"type": "SOME_NEW_FLAG", "code": "600000", "msg": "新旗标"}],
    })
    issues = bridge.scan_for_issues(freeze_id, data_dir=tmp_path)
    assert len(issues) == 1
    assert issues[0]["kind"] == "unconfirmed"
    assert issues[0]["severity"] == "low"
    assert "未在 5 类红旗映射表中的外部旗标" in issues[0]["detail"]


def test_scan_missing_signals_json(tmp_path):
    """signals.json 缺失 → 完整性校验报告 corrupt issue，不抛异常。"""
    freeze_id = _save_freeze(tmp_path)
    signals_path = tmp_path / "signal_freezes" / freeze_id / "signals.json"
    assert signals_path.is_file()
    signals_path.unlink()

    issues = bridge.scan_for_issues(freeze_id, data_dir=tmp_path)
    # P2-2 修复后：integrity mismatch（freeze.json 自校验失败）+ signals.json 缺失 两条都报
    assert len(issues) == 2
    assert all(i["kind"] == "corrupt" for i in issues)
    assert any("冻结记录完整性校验失败" in i["detail"] for i in issues)
    assert any("signals.json" in i["detail"] for i in issues)


# ---------------------------------------------------------------------------
# 红队 v2 回归：P1 flags/by_type 合并 + P1 不可哈希行 + P2 完整性不丢诊断
# ---------------------------------------------------------------------------

def test_scan_flags_and_by_type_merge_reports_truncated_part(tmp_path):
    """P1：flags 明细与 by_type 计数并存时，只报被截断的差值部分。

    红队发现原实现 flags 非空即提前 return，by_type 聚合整体消失。
    """
    freeze_id = _save_freeze(tmp_path, audit={
        "source": "quant-signal-audit",
        "status": "flagged",
        "audited": 9,
        "flag_count": 2,
        "by_type": {"DATA_MISMATCH": 1, "NOISE": 5, "BI_STALE": 3},
        "flags": [
            {"type": "DATA_MISMATCH", "code": "600000", "level": "-", "msg": "明细1"},
            {"type": "NOISE", "code": "000001", "level": "5min", "msg": "明细2"},
        ],
    })
    issues = bridge.scan_for_issues(freeze_id, data_dir=tmp_path)
    kinds = sorted(i["kind"] for i in issues)
    # DATA_MISMATCH 计数=1 与明细一致 → 不重复报；NOISE 明细 1 条 + 截断差值 1 条；
    # BI_STALE 3 条无明细 → 报 1 条差值汇总。
    assert kinds == ["invalid", "invalid", "missing", "snapshot"]
    noise_issue = next(i for i in issues if "NOISE" in i["detail"] and "被截断" in i["detail"])
    assert "有 4 条被截断未展示" in noise_issue["detail"]
    stale_issue = next(i for i in issues if i["kind"] == "snapshot")
    assert "BI_STALE" in stale_issue["detail"] and "有 3 条被截断未展示" in stale_issue["detail"]


def test_scan_unhashable_signal_row_reports_corrupt(tmp_path):
    """P1：signals.json 行内含 list/dict 等不可哈希值 → 报 corrupt，不崩溃。"""
    bad_row = [
        "2024-01-05", "600000.SH", "buy", "sig_a", 0.5, 10.0, ["嵌套值"],
    ]
    freeze_id = _save_freeze(tmp_path)
    # 直接篡改 signals.json 的 rows：把第二行换成含 list 的行
    signals_path = tmp_path / "signal_freezes" / freeze_id / "signals.json"
    doc = json.loads(signals_path.read_text(encoding="utf-8"))
    doc["rows"][1] = bad_row
    doc["row_count"] = len(doc["rows"])
    signals_path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

    issues = bridge.scan_for_issues(freeze_id, data_dir=tmp_path)
    corrupt = [i for i in issues if i["kind"] == "corrupt" and i["source"] == "signals"]
    assert corrupt, "不可哈希行应产出 corrupt issue"
    assert "不可哈希" in corrupt[0]["detail"]


def test_scan_integrity_failure_still_scans_other_sources(tmp_path):
    """P2：冻结记录完整性失败时不再提前 return，其余诊断仍输出。"""
    freeze_id = _save_freeze(tmp_path, audit=AUDIT_DOC)
    # 篡改 freeze.json 触发完整性校验失败
    freeze_path = tmp_path / "signal_freezes" / freeze_id / "freeze.json"
    doc = json.loads(freeze_path.read_text(encoding="utf-8"))
    doc["config"]["effective"]["slippage_bps"] = 99.0
    freeze_path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

    issues = bridge.scan_for_issues(freeze_id, data_dir=tmp_path)
    kinds = {i["kind"] for i in issues}
    # freeze_record 的 corrupt + flags 明细的 5 类红旗都应出现
    assert "corrupt" in kinds
    assert {"snapshot", "missing", "invalid", "unconfirmed"} <= kinds
    freeze_issue = next(i for i in issues if i["source"] == "freeze_record")
    assert "冻结记录完整性校验失败" in freeze_issue["detail"]


def test_scan_sha_unrecomputable_reports_corrupt(tmp_path):
    """P2：signal_sha256 无法重算（source/scope 非法）→ 报 corrupt，不静默放过。"""
    freeze_id = _save_freeze(tmp_path)
    _write_strategy(tmp_path)
    evidence = _evidence(tmp_path)
    record, rows = sf.build_freeze_record(
        anchor=sf.evidence_anchor(evidence),
        signals=_signals(),
        scope="daily_signals",
        source="backtest_evidence",
        run_id=RUN_ID,
        signal_source="explicit",
        data_dir=tmp_path,
    )
    # 内存里把 source 改成非法值（绕过 build 期校验），直接传 record 给扫描
    record["source"] = "bad source with spaces"
    issues = bridge.scan_for_issues(freeze_id, data_dir=tmp_path, record=record)
    corrupt = [i for i in issues if i["kind"] == "corrupt" and i["source"] == "signals"]
    assert corrupt, "指纹无法重算应产出 corrupt issue"
    assert "signal_sha256 无法重算" in corrupt[0]["detail"]
