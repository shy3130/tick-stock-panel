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
from app.strategy import monitor_rules
from app.strategy.monitor import MonitorRuleEngine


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


def test_edge_single_symbol_absence_then_return_fires_again():
    """review #641 问题③: 单标的监控, 恢复报价后不得漏报。

    仅监控 A (规则 symbols 只含 A), 四轮快照「A 未达标 → A 达标 → 仅有 B →
    A 仍达标」, 告警数应为 [0,1,0,1]。旧实现在 scoped 为空时提前返回,
    跳过了状态复位, 第 4 轮被旧 True 状态压掉 → [0,1,0,0]。
    """
    rule = _rule(symbols=["300418.SZ"])
    eng = MonitorRuleEngine()
    eng.set_rules([rule])
    df_a = _df(dev_300418=0.01, dev_600206=0.01)
    df_a_hit = _df(dev_300418=0.05, dev_600206=0.01)
    df_only_b = _df(dev_600206=0.01).filter(pl.col("symbol") == "600206.SH")
    assert _eval(eng, df_a) == []                       # 0: 未达标
    assert len(_eval(eng, df_a_hit)) == 1               # 1: 达标触发
    assert _eval(eng, df_only_b) == []                  # 0: A 缺席 (批次仍有效)
    events = _eval(eng, df_a_hit)                       # 1: A 恢复且仍达标 → 再触发
    assert [e["symbol"] for e in events] == ["300418.SZ"]
    # 持续达标不复读
    assert _eval(eng, df_a_hit) == []


def test_edge_bad_template_falls_back_and_keeps_alerting():
    """review #641 问题④: 模板写错 ({price.unit}) 不得丢告警。

    未达标 → 达标 → 持续达标, 告警数应为 [0,1,0]。旧实现 format 抛
    AttributeError (不在捕获清单) 且发生在状态已更新后 → 整条告警被吞。
    """
    eng = MonitorRuleEngine()
    eng.set_rules([_rule(message="现价 {price.unit} 偏离{vwap_dev:+.1%}")])
    assert _eval(eng, _df(dev_300418=0.01)) == []
    events = _eval(eng, _df(dev_300418=0.05))
    assert len(events) == 1
    # 属性访问占位符不可渲染 → 回退默认条件摘要文案 (无花括号原文)
    assert "{" not in events[0]["message"]
    assert "价均偏离>=0.035" in events[0]["message"]
    assert _eval(eng, _df(dev_300418=0.06)) == []  # 持续满足不复读


def test_edge_template_fallback_is_per_symbol():
    """review #641 问题④: 同一轮里某标的渲染失败只影响该标的。"""
    eng = MonitorRuleEngine()
    # 条件与 vwap_dev 无关, 但 message 引用 {vwap_dev}: 300418 有值可渲染,
    # 600206 值缺失 → 按条回退默认文案, 两只都照常告警
    eng.set_rules([_rule(
        conditions=[{"field": "close", "op": ">=", "value": 1}],
        message="偏离{vwap_dev:+.1%}",
    )])
    assert _eval(eng, _df(dev_300418=0.01, dev_600206=0.01, close=[0.5, 0.5])) == []
    events = _eval(eng, _df(dev_300418=0.04, dev_600206=None, close=[50.0, 50.0]))
    assert sorted(e["symbol"] for e in events) == ["300418.SZ", "600206.SH"]
    by_sym = {e["symbol"]: e for e in events}
    assert "偏离+4.0%" in by_sym["300418.SZ"]["message"]
    assert "{" not in by_sym["600206.SH"]["message"]  # 回退默认文案
    assert "收盘价>=1" in by_sym["600206.SH"]["message"]


def test_edge_price_uses_raw_close_when_present():
    """review #641 问题①: 事件现价与占位符 {price} 用未复权 raw_close。"""
    eng = MonitorRuleEngine()
    eng.set_rules([_rule(message="现价 {price} 偏离{vwap_dev:+.1%}")])
    assert _eval(eng, _df(dev_300418=0.01)) == []
    df = _df(dev_300418=0.04, close=[9.36, 41.5], raw_close=[10.40, 41.5])
    events = _eval(eng, df)
    assert len(events) == 1
    assert events[0]["price"] == 10.40  # raw_close, 而非复权 9.36
    assert "现价 10.4" in events[0]["message"]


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


def test_edge_threshold_change_from_miss_to_hit_no_false_alert():
    """review #641 问题②: 偏离持续 4%, 阈值从 5% 改到 3.5% 后首轮不得误报。

    旧签名不含 conditions → set_rules 保留旧状态 (False); 新阈值下条件
    已满足, 会被当成「回落再进入」误发 1 条。条件语义变化必须重置状态,
    首轮只记录 → 0 条。
    """
    eng = MonitorRuleEngine()
    eng.set_rules([_rule(conditions=[{"field": "vwap_dev", "op": ">=", "value": 0.05}])])
    # 偏离 4% < 阈值 5%: 未命中, 状态 False
    assert _eval(eng, _df(dev_300418=0.04)) == []
    # 阈值降到 3.5%: 条件语义变化 → 状态重置 → 首轮只记录, 不告警
    eng.set_rules([_rule()])
    assert _eval(eng, _df(dev_300418=0.04)) == []
    # 之后回落再进入才正常触发
    assert _eval(eng, _df(dev_300418=0.02)) == []
    assert len(_eval(eng, _df(dev_300418=0.04))) == 1


def test_edge_group_scope_change_resets_state():
    """作用域绑定 (分组) 变化同样重置状态 (签名含 group_id)。"""
    eng = MonitorRuleEngine()
    base = _rule(scope="watchlist_group", group_id="g1", symbols=[])
    eng.set_rules([base])
    assert _eval(eng, _df(dev_300418=0.04)) == []
    assert len(_eval(eng, _df(dev_300418=0.04))) == 0  # 持续满足不复读
    eng.set_rules([dict(base, group_id="g2")])
    # 分组变化 → 重置 → 首轮只记录
    assert _eval(eng, _df(dev_300418=0.04)) == []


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
    """vwap_dev = raw_close / (amount / (volume×100)) - 1; 量/额非正时为 null。"""
    df = pl.DataFrame({
        "symbol": ["A", "B", "C"],
        "close": [11.0, 20.0, 5.0],
        "raw_close": [11.0, 20.0, 5.0],
        "volume": [1000.0, 0.0, 500.0],   # 手
        "amount": [1_000_000.0, 123.0, 0.0],  # 元
    })
    out = QuoteService._inject_vwap_dev(df)
    # A: VWAP = 1000000 / (1000×100) = 10 → dev = 0.1
    assert out["vwap_dev"][0] is not None
    assert abs(out["vwap_dev"][0] - 0.1) < 1e-9
    # B/C: 无有效量/额 → null, 绝不伪装成 0
    assert out["vwap_dev"][1] is None
    assert out["vwap_dev"][2] is None
    # 缺 volume/amount/raw_close 列: 原样返回 (规则安全降级)
    df2 = pl.DataFrame({"symbol": ["A"], "close": [1.0]})
    assert QuoteService._inject_vwap_dev(df2).columns == ["symbol", "close"]
    df3 = pl.DataFrame({"symbol": ["A"], "close": [1.0], "volume": [1.0], "amount": [100.0]})
    assert QuoteService._inject_vwap_dev(df3).columns == ["symbol", "close", "volume", "amount"]


def test_inject_vwap_dev_uses_raw_price_not_adjusted():
    """review #641 问题①: 复权 close 对未复权成交均价会把偏离算反。

    维护者复现场景: 原价 10.40, 成交 1000 手, 成交额 100 万元 (均价 10),
    前复权因子 0.9 → 前复权 close 9.36。偏离应为 +4%; 用复权价会算出 -6.4%,
    漏掉 ≥+3.5% 的高抛告警。
    """
    df = pl.DataFrame({
        "symbol": ["A"],
        "close": [9.36],          # 前复权 (10.40 × 0.9)
        "raw_close": [10.40],     # 原价
        "volume": [1000.0],       # 手
        "amount": [1_000_000.0],  # 元 → VWAP 10
    })
    out = QuoteService._inject_vwap_dev(df)
    assert out["vwap_dev"][0] is not None
    assert abs(out["vwap_dev"][0] - 0.04) < 1e-9  # +4%, 而非 -6.4%
    # raw_close 缺失 (null): 安全跳过 → null, 不用复权价兜底
    df_null = df.with_columns(pl.lit(None, dtype=pl.Float64).alias("raw_close"))
    assert QuoteService._inject_vwap_dev(df_null)["vwap_dev"][0] is None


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

    # vwap_dev 只在监控条件入口放行 (监控专属集), 不进公共白名单;
    # 中文名存在于字段标签映射
    from app.strategy.custom_signals import ALLOWED_FIELDS
    from app.strategy.monitor import _SIGNAL_CN
    from app.strategy.monitor_rules import MONITOR_ONLY_FIELDS

    assert "vwap_dev" not in ALLOWED_FIELDS
    assert "vwap_dev" in MONITOR_ONLY_FIELDS
    assert _SIGNAL_CN["vwap_dev"] == "价均偏离"


def test_vwap_dev_rejected_outside_monitor_conditions():
    """review #641 问题⑤: 日线信号与叠加条件入口拒绝 vwap_dev (运行期无该列)。"""
    import pytest

    from app.strategy import custom_signals

    daily_sig = {
        "id": "daily_vwap_dev", "name": "日线价均偏离", "kind": "both",
        "timeframe": "daily", "enabled": True,
        "conditions": [{"left": "vwap_dev", "op": ">", "right": "0.03",
                        "leftDays": 0, "rightDays": 0}],
    }
    with pytest.raises(ValueError, match="白名单"):
        custom_signals.validate(daily_sig)

    with pytest.raises(ValueError, match="白名单"):
        custom_signals.validate_overlay_conditions(
            [{"left": "vwap_dev", "op": ">", "right": "0.03"}]
        )

    # 监控规则条件正常放行
    monitor_rules.validate(_rule())


# ══ review #641 第二轮: 默认冷却模式 (edge_trigger=false) 现价口径与占位符渲染 ══


def _eval_normal(eng, df):
    return eng.evaluate(df, asset_type="stock", reset_strategy_results=False)


def test_normal_mode_price_uses_raw_close():
    """问题①: 默认冷却模式现价统一取原价 raw_close (与边沿模式一致)。

    原价 10.40、前复权 9.36: 事件 price 与默认文案「现价」均显示 10.4。
    """
    eng = MonitorRuleEngine()
    eng.set_rules([_rule(edge_trigger=False, message="")])
    df = _df(dev_300418=0.05, close=[9.36, 41.5], raw_close=[10.40, 41.5])
    events = _eval_normal(eng, df)
    assert len(events) == 1
    assert events[0]["price"] == 10.40
    assert "现价 10.4" in events[0]["message"]


def test_normal_mode_default_message_without_rule_message():
    """默认文案: message 留空 → 条件摘要 + 现价/涨跌幅尾部。"""
    eng = MonitorRuleEngine()
    eng.set_rules([_rule(edge_trigger=False, message="")])
    events = _eval_normal(eng, _df(dev_300418=0.05))
    assert len(events) == 1
    assert "价均偏离>=0.035" in events[0]["message"]
    assert "现价 35.05" in events[0]["message"]


def test_normal_mode_template_renders_tokens():
    """问题②: 默认冷却模式的 rule.message 同样渲染占位符。"""
    eng = MonitorRuleEngine()
    eng.set_rules([_rule(
        edge_trigger=False,
        message="现价 {price} 偏离{vwap_dev:+.1%}｜冲高偏离+3.5%，看反抽力度决定高抛/反T",
    )])
    events = _eval_normal(eng, _df(dev_300418=0.0438))
    assert len(events) == 1
    assert "现价 35.05 偏离+4.4%" in events[0]["message"]
    assert "看反抽力度决定高抛/反T" in events[0]["message"]


def test_normal_mode_bad_template_falls_back_to_default():
    """问题②: 错误模板 ({price.unit}) 在默认模式下按条回退默认文案, 不丢告警。"""
    eng = MonitorRuleEngine()
    eng.set_rules([_rule(edge_trigger=False, message="现价 {price.unit}")])
    events = _eval_normal(eng, _df(dev_300418=0.05))
    assert len(events) == 1
    assert "{" not in events[0]["message"]
    assert "价均偏离>=0.035" in events[0]["message"]


def test_normal_mode_template_fallback_is_per_symbol():
    """问题②: 同一轮某标的占位符值缺失只影响该标的 (默认模式)。"""
    eng = MonitorRuleEngine()
    eng.set_rules([_rule(
        edge_trigger=False,
        conditions=[{"field": "close", "op": ">=", "value": 1}],
        message="偏离{vwap_dev:+.1%}",
    )])
    events = _eval_normal(eng, _df(dev_300418=0.04, dev_600206=None))
    assert sorted(e["symbol"] for e in events) == ["300418.SZ", "600206.SH"]
    by_sym = {e["symbol"]: e for e in events}
    assert "偏离+4.0%" in by_sym["300418.SZ"]["message"]
    assert "{" not in by_sym["600206.SH"]["message"]
    assert "收盘价>=1" in by_sym["600206.SH"]["message"]


def test_normal_mode_cooldown_suppresses_repeat():
    """冷却期内不重复推送; 电平持续满足只在冷却窗口外再次触发。"""
    import time as _time

    eng = MonitorRuleEngine()
    eng.set_rules([_rule(edge_trigger=False, cooldown_seconds=60)])
    df = _df(dev_300418=0.05)
    assert len(_eval_normal(eng, df)) == 1          # 首轮触发
    assert _eval_normal(eng, df) == []               # 冷却 60s 内不重复
    # 时间推进越过冷却窗口后, 电平仍满足 → 再次触发
    real_now = _time.time
    try:
        _time.time = lambda: real_now() + 61
        assert len(_eval_normal(eng, df)) == 1
    finally:
        _time.time = real_now
