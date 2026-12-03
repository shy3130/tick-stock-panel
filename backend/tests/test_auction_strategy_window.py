"""集合竞价策略评估窗口 (9:25:30~9:30)。

用户需求: 竞价策略要在开盘前（约 9:26）出结果并推送飞书，留出决策时间。
原实现里 _is_continuous_trading() 只覆盖 9:30-11:30 / 13:00-15:00，集合竞价
时段整个监控评估直接 return，竞价策略永远不会在盘前触发。

修复: 新增 _is_auction_strategy_window()，该窗口内只评估 type=strategy 规则
（竞价策略读的是 9:25 撮合定型盘，口径正确），价格/信号/板块/异动类仍锁定
连续竞价时段，避免用竞价指示价触发误报。
"""
from __future__ import annotations

import datetime as dt
from unittest.mock import patch

import pytest

from app.services import quote_service as qs


# 固定时区, 不调用被 patch 的 cn_now (会递归)
_BJ_TZ = dt.timezone(dt.timedelta(hours=8))


def _bj(hh: int, mm: int, ss: int = 0) -> dt.datetime:
    return dt.datetime(2026, 12, 3, hh, mm, ss, tzinfo=_BJ_TZ)


def _window_at(hh: int, mm: int, ss: int = 0) -> bool:
    with patch.object(qs, "cn_now", lambda: _bj(hh, mm, ss)):
        return qs.QuoteService._is_auction_strategy_window()


def _continuous_at(hh: int, mm: int, ss: int = 0) -> bool:
    with patch.object(qs, "cn_now", lambda: _bj(hh, mm, ss)):
        return qs.QuoteService._is_continuous_trading()


# ===== 窗口边界 =====

@pytest.mark.parametrize("hh,mm,ss,expected", [
    (9, 15, 0, False),   # 竞价刚开始，数据源还没定型
    (9, 25, 0, False),   # 刚撮合，逐股结果还在刷新 (数据源要 30~45s)
    (9, 25, 29, False),
    (9, 25, 30, True),   # 窗口起点: 给数据源刷新 + 本地 15s 增量留余量
    (9, 26, 0, True),    # 目标时刻
    (9, 27, 0, True),
    (9, 29, 59, True),   # 窗口终点前
    (9, 30, 0, False),   # 交给连续竞价时段
    (10, 0, 0, False),
    (14, 0, 0, False),
])
def test_auction_strategy_window_boundaries(hh, mm, ss, expected):
    assert _window_at(hh, mm, ss) is expected


def test_auction_window_excludes_weekend():
    saturday = dt.datetime(2026, 12, 5, 9, 26, tzinfo=_BJ_TZ)
    with patch.object(qs, "cn_now", lambda: saturday):
        assert qs.QuoteService._is_auction_strategy_window() is False


# ===== 与连续竞价窗口互补, 不重叠 =====

@pytest.mark.parametrize("hh,mm,ss", [
    (9, 15, 0), (9, 25, 0), (9, 25, 30), (9, 26, 0), (9, 29, 59),
    (9, 30, 0), (11, 30, 0), (13, 0, 0), (15, 0, 0),
])
def test_windows_never_both_true(hh, mm, ss):
    """两个窗口互斥: 同一时刻不会同时进入竞价策略轮和连续竞价轮。"""
    auction = _window_at(hh, mm, ss)
    continuous = _continuous_at(hh, mm, ss)
    assert not (auction and continuous), f"{hh}:{mm}:{ss} 两个窗口同时为真"


def test_auction_window_fills_the_gap_before_open():
    """9:25:30~9:30 原本两个窗口都 False (竞价策略无法运行), 现在由竞价窗口补上。"""
    for hh, mm, ss in ((9, 26, 0), (9, 27, 30), (9, 29, 0)):
        assert _continuous_at(hh, mm, ss) is False, "连续竞价窗口不该覆盖盘前"
        assert _window_at(hh, mm, ss) is True, "竞价窗口必须覆盖盘前决策时段"


# ===== evaluate 的 rule_types 过滤 =====

def test_evaluate_rule_types_filters_to_strategy_only():
    """rule_types={"strategy"} 时只评估策略规则, 价格类规则不触发。

    这是竞价窗口的核心保护: 竞价指示价不是成交价, 不能用来触发止损/突破告警。
    """
    from app.strategy.monitor import MonitorRuleEngine

    engine = MonitorRuleEngine()
    engine.set_rules([
        {"id": "r_price", "type": "price", "enabled": True, "asset_type": "stock",
         "conditions": [{"field": "close", "op": ">", "value": 0}]},
        {"id": "r_signal", "type": "signal", "enabled": True, "asset_type": "stock",
         "conditions": [{"field": "signal_limit_up", "op": "=", "value": True}]},
    ])

    import polars as pl
    df = pl.DataFrame({
        "symbol": ["600519.SH"],
        "close": [1600.0],
        "signal_limit_up": [True],
        "date": [dt.date(2026, 12, 3)],
    })
    # 全类型: 两条规则都可能命中
    all_events = engine.evaluate(df, asset_type="stock")
    # 只策略: 上面两条都不是 strategy, 应为空
    only_strategy = engine.evaluate(df, asset_type="stock", rule_types=frozenset({"strategy"}))
    assert only_strategy == [], "rule_types 过滤后不该评估非策略规则"
    assert len(all_events) >= len(only_strategy)


# ===== 可配置窗口 (系统设置) =====

def test_window_reads_preference_override():
    """窗口时刻来自 preferences, 不是写死: 改成 09:27 后 09:26 不再触发。"""
    from app.services import preferences

    original = preferences.get_auction_strategy_window()
    try:
        preferences.set_auction_strategy_window(start="09:27:00", end="09:29:00")
        assert _window_at(9, 26, 30) is False, "改窗口后 09:26 应被排除"
        assert _window_at(9, 27, 30) is True, "新窗口内应命中"
        assert _window_at(9, 29, 30) is False, "超过新 end 应排除"
    finally:
        preferences.set_auction_strategy_window(
            enabled=original[0], start=original[1], end=original[2])


def test_window_disabled_by_preference():
    """总开关关闭时不评估 (即使当前时刻在默认窗口内)。"""
    from app.services import preferences

    original = preferences.get_auction_strategy_window()
    try:
        preferences.set_auction_strategy_window(enabled=False)
        assert _window_at(9, 26, 0) is False
    finally:
        preferences.set_auction_strategy_window(
            enabled=original[0], start=original[1], end=original[2])


def test_window_accepts_hhmm_and_hhmmss():
    """配置允许 HH:MM 与 HH:MM:SS 两种写法, 统一归一到秒。"""
    from app.services import preferences

    original = preferences.get_auction_strategy_window()
    try:
        _, start, end = preferences.set_auction_strategy_window(
            start="09:26", end="09:29:30")
        assert start == "09:26:00"
        assert end == "09:29:30"
        assert _window_at(9, 26, 0) is True
        assert _window_at(9, 25, 59) is False
    finally:
        preferences.set_auction_strategy_window(
            enabled=original[0], start=original[1], end=original[2])


def test_window_invalid_clock_falls_back_to_default():
    """非法时刻归一为默认值 (fail-safe: 宁可回到已知可用窗口)。"""
    from app.services import preferences

    original = preferences.get_auction_strategy_window()
    try:
        _, start, end = preferences.set_auction_strategy_window(
            start="25:99", end="not-a-time")
        assert (start, end) == ("09:25:30", "09:30:00")
    finally:
        preferences.set_auction_strategy_window(
            enabled=original[0], start=original[1], end=original[2])
