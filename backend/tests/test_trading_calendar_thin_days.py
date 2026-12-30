"""交易日历瘦日过滤: 休市日残留的极少数占位 K 线不能造出假交易日。

背景 (2026-12-29 排查): 源库 kline_daily 在 2026-10-07 (国庆假期) 有 57 行
16xxxx 占位记录 (close=10 / volume=0), 其余交易日约 9400 行。只按
`SELECT DISTINCT trade_date` 取日历会把 10-07 当成交易日 → 完整性自检永远
报该日缺失、修补又拉不到数据 → 数据门禁 409 死锁 (面板 overview/screener/
kline 全被挡)。过滤规则: 某天行数不足前后各 10 个交易日行数中位数的 20%,
视为休市日。
"""
from __future__ import annotations

from datetime import date, timedelta

import duckdb

from app.services import trading_calendar


def _days(start: date, n: int) -> list[date]:
    return [start + timedelta(days=i) for i in range(n)]


def _write_db(path, rows_per_day: dict[date, int]) -> None:
    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE kline_daily (symbol VARCHAR, trade_date DATE)")
    payload = [
        (f"6005{i:02d}.SH", day)
        for day, n in rows_per_day.items()
        for i in range(max(1, n))
    ]
    con.executemany("INSERT INTO kline_daily VALUES (?, ?)", payload)
    con.close()


def test_thin_holiday_day_is_dropped(tmp_path, monkeypatch):
    """正常日 100 行、节假日在中间 5 行 → 只丢那一 天。"""
    from app.config import settings as app_settings

    days = _days(date(2026, 9, 1), 30)
    counts = {d: 100 for d in days}
    counts[days[15]] = 5
    db = tmp_path / "local.duckdb"
    _write_db(db, counts)

    monkeypatch.setattr(app_settings, "local_datasource_db", db)
    trading_calendar.reset_cache()
    try:
        got = trading_calendar.duckdb_trading_days()
    finally:
        trading_calendar.reset_cache()

    assert got == set(days) - {days[15]}


def test_uniform_thin_history_is_kept(tmp_path, monkeypatch):
    """早期年份全市场只有几只票 (逐日 3 行) → 不能被相对阈值误删。"""
    from app.config import settings as app_settings

    days = _days(date(2010, 1, 4), 30)
    db = tmp_path / "local.duckdb"
    _write_db(db, {d: 3 for d in days})

    monkeypatch.setattr(app_settings, "local_datasource_db", db)
    trading_calendar.reset_cache()
    try:
        got = trading_calendar.duckdb_trading_days()
    finally:
        trading_calendar.reset_cache()

    assert got == set(days)
