"""瘦分区（覆盖度）自检：分区存在、行也合法，但只装了极小一部分标的。

2026-12-04 的股票分区只有 354 行（全是 920xxx.BJ，SH/SZ 一只没有），
inspect_daily_partition 只看「缺不缺 / 坏不坏 / 是不是盘中快照」→ 返回 None 一路放行。
这里锁住：邻域中位数的 20% 以下判 thin，并给出缺失标的清单（修补只补这些）。
"""
from __future__ import annotations

from datetime import date, timedelta

import polars as pl
import pytest

from app.services import data_integrity as di

SYMBOLS = [f"{600000 + i}.SH" for i in range(100)]


def _partition(root, day: date, symbols=SYMBOLS) -> None:
    part = root / "kline_daily" / f"date={day.isoformat()}"
    part.mkdir(parents=True, exist_ok=True)
    n = len(symbols)
    pl.DataFrame({
        "symbol": list(symbols),
        "date": [day] * n,
        "open": [10.0] * n, "high": [10.1] * n, "low": [9.9] * n, "close": [10.0] * n,
        "volume": [100.0] * n, "amount": [1000.0] * n, "quote_ts": [None] * n,
    }).write_parquet(part / "part.parquet")


def _days(n: int, start: date = date(2026, 11, 2)) -> list[date]:
    """n 个连续工作日（跳过周末），不依赖真实交易日历。"""
    out, cur = [], start
    while len(out) < n:
        if cur.weekday() < 5:
            out.append(cur)
        cur += timedelta(days=1)
    return out


def _scan(tmp_path, days, monkeypatch, tables=("kline_daily",)):
    monkeypatch.setattr(di, "_trading_calendar", lambda: set(days))
    today = days[-1] + timedelta(days=1)
    return di.scan_recent_integrity(tmp_path, today=today, lookback_days=len(days) + 5,
                                    tables=tables)


def test_thin_day_reports_missing_symbols(tmp_path, monkeypatch):
    days = _days(12)
    for d in days:
        _partition(tmp_path, d)
    thin = days[6]
    _partition(tmp_path, thin, SYMBOLS[:5])           # 只剩 5 行

    issues = _scan(tmp_path, days, monkeypatch)
    assert [(i.day, i.kind) for i in issues] == [(thin, "thin")]
    issue = issues[0]
    assert set(issue.symbols) == set(SYMBOLS[5:])     # 只列缺的 95 只
    assert "不足邻域中位数 100 行的 20%" in issue.reason


def test_normal_variance_is_not_thin(tmp_path, monkeypatch):
    days = _days(12)
    for i, d in enumerate(days):
        _partition(tmp_path, d, SYMBOLS[: 97 if i == 5 else 100])   # 少 3 只属正常波动
    assert _scan(tmp_path, days, monkeypatch) == []


def test_partial_gap_day_is_thin(tmp_path, monkeypatch):
    """行数还在邻域中位数的九成以上, 但少了几百只标的 (源丢批) → 也要报。"""
    days = _days(12)
    universe = [f"{600000 + i}.SH" for i in range(600)]
    for d in days:
        _partition(tmp_path, d, universe)
    gap = days[6]
    _partition(tmp_path, gap, universe[:400])          # 少了 200 只, 仍有 400 行

    issues = _scan(tmp_path, days, monkeypatch)
    assert [(i.day, i.kind) for i in issues] == [(gap, "thin")]
    issue = issues[0]
    assert set(issue.symbols) == set(universe[400:])   # 只列缺的 200 只
    assert "缺 200 只" in issue.reason


def test_isolated_suspension_is_not_thin(tmp_path, monkeypatch):
    """个别标的停牌 (前一日/后一日都没有) 不算覆盖度异常。"""
    days = _days(12)
    universe = [f"{600000 + i}.SH" for i in range(600)]
    for d in days:
        _partition(tmp_path, d, universe)
    _partition(tmp_path, days[6], universe[:595])      # 少 5 只
    assert _scan(tmp_path, days, monkeypatch) == []


def test_small_neighborhood_is_not_judged(tmp_path, monkeypatch):
    days = _days(3)                                   # 邻域样本 < 3
    for d in days:
        _partition(tmp_path, d)
    _partition(tmp_path, days[1], SYMBOLS[:2])
    assert _scan(tmp_path, days, monkeypatch) == []


def test_tiny_median_is_not_judged(tmp_path, monkeypatch):
    """早年小市场：邻域中位数本身只有十几行时不下判语。"""
    days = _days(12)
    for d in days:
        _partition(tmp_path, d, SYMBOLS[:12])          # 每天 12 行，中位数 < 50
    _partition(tmp_path, days[6], SYMBOLS[:2])
    assert _scan(tmp_path, days, monkeypatch) == []


def test_thin_day_without_neighbor_symbols_reports_counts_only(tmp_path, monkeypatch):
    """邻域分区没装标的列（读不出 symbols）→ 仍报 thin，但 symbols 为空。"""
    days = _days(12)
    for d in days:
        _partition(tmp_path, d)
    thin = days[6]
    part = tmp_path / "kline_daily" / f"date={thin.isoformat()}"
    pl.DataFrame({
        "symbol": SYMBOLS[:2], "date": [thin] * 2,
        "open": [10.0] * 2, "high": [10.1] * 2, "low": [9.9] * 2, "close": [10.0] * 2,
        "volume": [100.0] * 2, "amount": [1000.0] * 2, "quote_ts": [None] * 2,
    }).write_parquet(part / "part.parquet")

    issues = _scan(tmp_path, days, monkeypatch)
    assert [(i.day, i.kind) for i in issues] == [(thin, "thin")]
    assert "只有 2 行" in issues[0].reason
