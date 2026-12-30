"""自检记录清理: 非交易日的遗留 pending 条目必须被丢弃。

2026-10-07 (国庆假期) 是源端 57 行 16xxxx 占位 K 线造出来的假交易日, 完整性自检
把它记进 daily_integrity_state.json 后永远补不上 (那天不存在数据), 数据门禁就
一直 409。日历/候选日已修好不再产生新条目, 这里保证旧条目在下次自检时被清掉,
而真实缺失日 (如 2026-12-14 股票) 仍然保留。
"""
from __future__ import annotations

from datetime import date

from app.services import daily_health, data_integrity


def _issue(day: date, kind: str = "missing") -> data_integrity.IntegrityIssue:
    return data_integrity.IntegrityIssue(day, "kline_daily", kind, reason="交易日日K缺失")


def test_record_scan_prunes_entries_on_non_trading_days(tmp_path):
    daily_health.record_issues(tmp_path, [_issue(date(2026, 10, 7)), _issue(date(2026, 12, 14))])
    assert len(daily_health.snapshot(tmp_path)["entries"]) == 2

    # 已确认的交易日只有 2026-12-14; 2026-10-07 既不在日历里也没有任何分区
    daily_health.record_scan(
        tmp_path, [], assets=["stock"],
        start=date(2026, 11, 29), end=date(2026, 12, 28),
        known_days={"2026-12-14"},
    )

    days = [e["day"] for e in daily_health.snapshot(tmp_path)["entries"]]
    assert days == ["2026-12-14"]
    # 12-14 仍在窗口内 → needs_raw 已被这次自检降级, 但条目保留 (仍需重算)
    (entry,) = (e for e in daily_health.snapshot(tmp_path)["entries"] if e["day"] == "2026-12-14")
    assert entry["needs_raw"] is False and entry["needs_enriched"] is True


def test_record_scan_without_known_days_keeps_everything(tmp_path):
    """没有交易日依据 (空库/日历不可用) 时不能清条目, 否则会把真实问题一起抹掉。"""
    daily_health.record_issues(tmp_path, [_issue(date(2026, 10, 7))])

    daily_health.record_scan(
        tmp_path, [], assets=["stock"],
        start=date(2026, 11, 29), end=date(2026, 12, 28),
        known_days=None,
    )

    assert [e["day"] for e in daily_health.snapshot(tmp_path)["entries"]] == ["2026-10-07"]


def test_record_scan_keeps_other_assets_entries(tmp_path):
    """不在本次自检资产范围内的条目不动 (只清扫描过的资产)。"""
    daily_health.record_issues(tmp_path, [
        data_integrity.IntegrityIssue(date(2026, 10, 7), "kline_etf_daily", "missing",
                                      reason="交易日日K缺失"),
    ])

    daily_health.record_scan(
        tmp_path, [], assets=["stock"],
        start=date(2026, 11, 29), end=date(2026, 12, 28),
        known_days={"2026-12-14"},
    )

    assert [e["day"] for e in daily_health.snapshot(tmp_path)["entries"]] == ["2026-10-07"]
