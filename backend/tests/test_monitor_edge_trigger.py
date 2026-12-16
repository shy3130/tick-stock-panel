"""价均偏离 (vwap_dev) 运行时列 + 条件类规则边沿触发 (edge_trigger)。

背景 (2026-12-15 owner 拍板): 持仓「价均偏离 ≥ +3.5%」要即时秒推高抛提醒。
旧路径两个坑:
  1. 引擎没有「价均偏离」字段, 固定价规则差几分钱够不到阈值就全程静默;
  2. 组作用域电平规则是 1h 冷却整点复核, 满足「进入阈值发一次、回落再进入
     才再发」的边沿语义无法表达。
本文件覆盖:
  - vwap_dev 注入公式与 null 语义 (量/额缺失绝不伪装成 0);
  - edge_trigger 边沿: 首轮观测不触发 / 进入沿触发一次 / 持续满足不复读 /
    回落再进入才再发 / 跌出快照后状态回落;
  - message 占位符 ({price}/{vwap_dev} 等) 渲染与失败回退;
  - 校验: edge_trigger 布尔、vwap_dev 限个股、normalize 对非条件类型落回 False。
"""
from __future__ import annotations

import polars as pl

from app.services.quote_service import QuoteService
from app.strategy.monitor import MonitorRuleEngine
from app.strategy import monitor_rules


def _rule(rid="edge_dev", **over):
    rule = {
        "id": rid, "name": "持仓冲高偏离", "type": "price", "asset_type": "stock",
        "scope": "symbols", "symbols": ["300418.SZ", "600206.SH"], "logic": "and",
        "conditions": [{"field": "vwap_dev", "op": ">=", "value": 0.035}],
        "cooldown_seconds": 3600, "edge_trigger": True, "enabled": True,
        "message": "现价 {price} 偏离{vwap_dev:+.1%}｜冲高偏离+3.5%，看反抽力度决定高抛/反T",
    }
    rule.update(over)
    return rule


def _df(dev_300418=None, dev_600206=None, **over):
    base = {
        "symbol": ["300418.SZ", "600206.SH"],
        "close": [35.05, 41.50],
        "change_pct": [0.05, 0.02],
        "vwap_dev": [dev_300418, dev_600206],
    }
    base.update(over)
    return pl.DataFrame(base)


def _eval(eng, df):
    return eng.evaluate(df, asset_type="stock", reset_strategy_results=False)


def test_edge_fires_once_on_entry_and_rearms_after_fallback():
    eng = MonitorRuleEngine()
    eng.set_rules([_rule()])
    # 首轮观测 (已满足) 只建状态, 不触发 — 防新建规则瞬间刷屏
    assert _eval(eng, _df(dev_300418=0.04)) == []
    # 持续满足: 不复读
    assert _eval(eng, _df(dev_300418=0.05)) == []
    # 回落到阈值下: 状态复位 (不告警)
    assert _eval(eng, _df(dev_300418=0.02)) == []
    # 再次进入: 触发一次 (回落再进入才再发)
    events = _eval(eng, _df(dev_300418=0.044))
    assert len(events) == 1
    ev = events[0]
    assert ev["symbol"] == "300418.SZ"
    assert ev["edge_triggered"] is True
    assert ev["vwap_dev"] == 0.044
    # 再持续满足: 仍不复读
    assert _eval(eng, _df(dev_300418=0.05)) == []


def test_edge_independent_per_symbol_and_ignores_cooldown():
    eng = MonitorRuleEngine()
    eng.set_rules([_rule(cooldown_seconds=86400)])  # 边沿语义不受冷却压制
    assert _eval(eng, _df(dev_300418=0.01, dev_600206=0.01)) == []
    # 两只各自进入阈值, 各触发一次
    events = _eval(eng, _df(dev_300418=0.04, dev_600206=0.05))
    assert sorted(e["symbol"] for e in events) == ["300418.SZ", "600206.SH"]
    # 同一轮内 600206 回落又进入 → 下一轮再触发 (600206 边沿独立于 300418)
    assert _eval(eng, _df(dev_300418=0.04, dev_600206=0.01)) == []
    events = _eval(eng, _df(dev_300418=0.04, dev_600206=0.036))
    assert [e["symbol"] for e in events] == ["600206.SH"]


def test_edge_message_tokens_rendered_with_trigger_values():
    eng = MonitorRuleEngine()
    eng.set_name_map({"300418.SZ": "昆仑万维"})
    eng.set_rules([_rule()])
    assert _eval(eng, _df(dev_300418=0.01)) == []
    events = _eval(eng, _df(dev_300418=0.0438))
    assert len(events) == 1
    assert events[0]["name"] == "昆仑万维"
    assert "现价 35.05 偏离+4.4%" in events[0]["message"]
    assert "看反抽力度决定高抛/反T" in events[0]["message"]


def test_edge_message_falls_back_when_token_value_missing():
    """vwap_dev 为 null 时条件判 false 不触发; 渲染失败回退默认文案而非吞告警。"""
    eng = MonitorRuleEngine()
    eng.set_rules([_rule()])
    # 量额缺失 → vwap_dev=null → 条件不满足
    assert _eval(eng, _df(dev_300418=None)) == []
    # 占位符值缺失的兜底: 条件与 vwap_dev 无关, 但 message 引用 {vwap_dev} 且值为 null
    eng2 = MonitorRuleEngine()
    eng2.set_rules([_rule(
        conditions=[{"field": "close", "op": ">=", "value": 50}],
        message="涨{change_pct:+.1%} 偏{vwap_dev:+.1%}",
    )])
    assert _eval(eng2, _df(dev_300418=None, close=[30.0, 30.0])) == []
    events = _eval(eng2, _df(dev_300418=None, close=[60.0, 30.0]))
    assert len(events) == 1
    assert events[0]["symbol"] == "300418.SZ"
    # vwap_dev 为 null → 渲染失败 → 回退默认条件摘要文案 (不输出花括号原文)
    assert "{" not in events[0]["message"]
    assert "收盘价>=50" in events[0]["message"]


def test_edge_symbol_dropped_from_snapshot_rearms_state():
    """标的跌出快照 (停牌) 状态置 False; 恢复且再次满足时可再触发。"""
    eng = MonitorRuleEngine()
    eng.set_rules([_rule()])
    assert _eval(eng, _df(dev_300418=0.01)) == []
    events = _eval(eng, _df(dev_300418=0.05))
    assert len(events) == 1
    # 300418 停牌 (跌出快照)
    assert _eval(eng, _df(dev_600206=0.01).filter(pl.col("symbol") == "600206.SH")) == []
    # 复牌后仍高于阈值: 上一轮状态已被置 False → 再进入沿触发
    events = _eval(eng, _df(dev_300418=0.05, dev_600206=0.01))
    assert [e["symbol"] for e in events] == ["300418.SZ"]


def test_edge_state_reset_on_rule_change():
    """规则条件变更 (签名变化) 后边沿状态清零, 重新走首轮观测。"""
    eng = MonitorRuleEngine()
    eng.set_rules([_rule()])
    assert _eval(eng, _df(dev_300418=0.01)) == []
    assert len(_eval(eng, _df(dev_300418=0.05))) == 1
    eng.set_rules([_rule(conditions=[{"field": "vwap_dev", "op": ">=", "value": 0.03}])])
    # 签名变化 → 状态清零 → 首轮观测不触发
    assert _eval(eng, _df(dev_300418=0.05)) == []
    assert len(_eval(eng, _df(dev_300418=0.02))) == 0
    assert len(_eval(eng, _df(dev_300418=0.05))) == 1


def test_non_edge_rule_keeps_cooldown_semantics():
    """未开 edge_trigger 的规则保持原 cooldown 语义 (回归保护)。"""
    eng = MonitorRuleEngine()
    eng.set_rules([_rule(edge_trigger=False, message="")])
    assert _eval(eng, _df(dev_300418=0.05)) != []  # 电平: 首轮即触发
    events = _eval(eng, _df(dev_300418=0.06))  # 冷却 3600s 内不重复
    assert events == []


def test_uses_vwap_dev_detection():
    eng = MonitorRuleEngine()
    assert eng.uses_vwap_dev("stock") is False
    eng.set_rules([_rule()])
    assert eng.uses_vwap_dev("stock") is True
    # ETF 规则引用不算股票轮 (校验层也会拦, 这里验证注入判定的资产过滤)
    eng.set_rules([_rule(asset_type="etf")])
    assert eng.uses_vwap_dev("stock") is False


def test_inject_vwap_dev_formula_and_null_semantics():
    """vwap_dev = close / (amount / (volume×100)) - 1; 量/额非正时为 null。"""
    df = pl.DataFrame({
        "symbol": ["A", "B", "C"],
        "close": [11.0, 20.0, 5.0],
        "volume": [1000.0, 0.0, 500.0],   # 手
        "amount": [1_000_000.0, 123.0, 0.0],  # 元
    })
    out = QuoteService._inject_vwap_dev(df)
    # A: VWAP = 1000000 / (1000×100) = 10 → dev = 0.1
    assert out["vwap_dev"][0] == pl.DataFrame({"v": [out["vwap_dev"][0]]})["v"][0]  # 非 null
    assert abs(out["vwap_dev"][0] - 0.1) < 1e-9
    # B/C: 无有效量/额 → null, 绝不伪装成 0
    assert out["vwap_dev"][1] is None
    assert out["vwap_dev"][2] is None
    # 缺 volume/amount 列: 原样返回 (规则安全降级)
    df2 = pl.DataFrame({"symbol": ["A"], "close": [1.0]})
    assert QuoteService._inject_vwap_dev(df2).columns == ["symbol", "close"]


def test_monitor_rules_validation_edge_trigger():
    # 非布尔拒绝
    import pytest

    with pytest.raises(ValueError, match="edge_trigger"):
        monitor_rules.validate(_rule(edge_trigger="yes"))
    # vwap_dev 限个股
    with pytest.raises(ValueError, match="vwap_dev"):
        monitor_rules.validate(_rule(asset_type="etf"))
    # 合法规则通过
    monitor_rules.validate(_rule())
    # normalize: 非条件类型强制 False / 条件类型补默认 False
    assert monitor_rules.normalize({"id": "x", "name": "x", "type": "date"})["edge_trigger"] is False
    assert monitor_rules.normalize({"id": "x", "name": "x", "type": "price", "conditions": []})["edge_trigger"] is False


def test_options_expose_vwap_dev_label():
    from app.api.monitor_rules import get_options  # noqa: F401 — 仅验证可导入; 标签断言见下

    # 标签映射在 get_options 内部, 直接验证字段已进白名单 + 中文名存在
    from app.strategy.custom_signals import ALLOWED_FIELDS
    from app.strategy.monitor import _SIGNAL_CN

    assert "vwap_dev" in ALLOWED_FIELDS
    assert _SIGNAL_CN["vwap_dev"] == "价均偏离"
