"""review #641 第三轮回归: 完整 pipeline 下的边界/固定价/占位符独立性。

三条路径全部走生产同款链路: compute_enriched_today (含前复权与递推指标)
→ 价均偏离注入 (quote_service._inject_vwap_dev, 由 engine.uses_vwap_dev
门控) → MonitorRuleEngine.evaluate, 边沿与默认冷却两种模式都覆盖:

1. [P1] 恰好 ±3.5%: 累计 1000 手/100 万元 (均价 10), 现价 10.35 的偏离
   二进制浮点值为 0.03499...92, 修复后 >= +3.5% / <= -3.5% 按预期命中,
   且严格 > / < 的区分保留 (10.36 命中、10.35 不命中)。
2. [P1] 固定价提醒按未复权现价判断与展示: 前复权因子 0.9 时, close 条件
   (个股弹窗保存的固定价提醒) 用 raw_close 判定, 按未复权现价精确触发;
   技术指标 (ma5) 保持复权口径。
3. [P2] 消息里的 {vwap_dev} 不受其他规则开关影响: 条件引用与消息占位符
   都会触发列注入; 数据确实缺失 (无成交) 时仍按条回退默认文案。
"""
from __future__ import annotations

from datetime import date, timedelta

import polars as pl
import pytest

from app.indicators.pipeline import compute_enriched_today, compute_indicators
from app.services.quote_service import QuoteService
from app.strategy.monitor import MonitorRuleEngine
from app.tickflow.repository import DataStore, KlineRepository

TODAY = date(2026, 8, 3)
SYMBOL = "600001.SH"


def _history(close: float = 10.0) -> pl.DataFrame:
    """~80 个交易日等价 K 线, 供递推状态 (live_agg) 与 prev_enriched。

    (live_agg 窗口要求历史覆盖 latest-90 个日历日, 与 std parity 测试同款。)"""
    days: list[date] = []
    d = TODAY - timedelta(days=1)
    while len(days) < 80:
        if d.weekday() < 5:
            days.append(d)
        d -= timedelta(days=1)
    days = sorted(days)
    rows = [
        (SYMBOL, day, close, close + 0.1, close - 0.1, close, 1000.0, close * 1000.0 * 100.0)
        for day in days
    ]
    return pl.DataFrame(
        rows,
        schema=["symbol", "date", "open", "high", "low", "close", "volume", "amount"],
        orient="row",
    ).sort(["symbol", "date"])


def _today_frame(close: float, *, volume: float = 1000.0, adj_factor: float | None = None,
                 prev_close: float = 10.0, vwap: float = 10.0) -> pl.DataFrame:
    """今日 OHLCV 快照 (amount 单位元, volume 单位手 → VWAP = amount/(volume×100))。

    vwap 指定当日累计成交均价 (默认 10 元 = 1000 手 × 100 万成交额), 与现价
    独立 —— 现价偏离均价的场景才成立。"""
    amount = vwap * volume * 100.0 if volume else 0.0
    df = pl.DataFrame({
        "symbol": [SYMBOL],
        "date": [TODAY],
        "open": [close], "high": [close + 0.01], "low": [close - 0.01], "close": [close],
        "volume": [volume],
        "amount": [amount],
        "prev_close": [prev_close],
    })
    if adj_factor is not None:
        df = df.with_columns(pl.lit(adj_factor, dtype=pl.Float64).alias("_adj_factor"))
    return df


class _Pipeline:
    """按生产同款链路评估一轮: compute_enriched_today → (门控)注入 → evaluate。"""

    def __init__(self, tmp_path, history_close: float = 10.0):
        self.history = _history(history_close)
        self.history_indicators = compute_indicators(self.history)
        latest = self.history["date"].max()
        repo = KlineRepository(DataStore(tmp_path))
        repo._enriched_history_cache = self.history_indicators
        repo._build_live_agg(latest)
        self.live_agg = repo.get_live_agg()
        self.prev_enriched = self.history_indicators.filter(pl.col("date") == latest)

    def evaluate(self, engine: MonitorRuleEngine, today: pl.DataFrame) -> list[dict]:
        enriched = compute_enriched_today(self.live_agg, self.prev_enriched, today, None)
        assert not enriched.is_empty()
        eval_df = enriched
        if engine.uses_vwap_dev("stock"):
            eval_df = QuoteService._inject_vwap_dev(enriched)
        return engine.evaluate(eval_df, asset_type="stock", reset_strategy_results=False)

    def enriched_with_dev(self, today: pl.DataFrame) -> pl.DataFrame:
        enriched = compute_enriched_today(self.live_agg, self.prev_enriched, today, None)
        return QuoteService._inject_vwap_dev(enriched)


def _rule(rid, conditions, *, edge: bool, **over):
    rule = {
        "id": rid, "name": rid, "type": "price", "asset_type": "stock",
        "scope": "symbols", "symbols": [SYMBOL], "logic": "and",
        "conditions": conditions, "cooldown_seconds": 0,
        "edge_trigger": edge, "enabled": True, "severity": "warn",
        "webhook_channels": ["feishu"], "message": "",
    }
    rule.update(over)
    return rule


VWAP_UP = {"field": "vwap_dev", "op": ">=", "value": 0.035}
VWAP_UP_STRICT = {"field": "vwap_dev", "op": ">", "value": 0.035}
VWAP_DOWN = {"field": "vwap_dev", "op": "<=", "value": -0.035}
VWAP_DOWN_STRICT = {"field": "vwap_dev", "op": "<", "value": -0.035}


# ══ 1. 恰好 ±3.5% 边界 (两种模式) ═══════════════════════════


def test_vwap_dev_injected_value_has_no_float_tail(tmp_path):
    """注入值 round(12): 10.35/10-1 的 0.03499...92 尾差被抹平。"""
    pipe = _Pipeline(tmp_path)
    out = pipe.enriched_with_dev(_today_frame(10.35))
    assert out["vwap_dev"][0] == 0.035
    out_down = pipe.enriched_with_dev(_today_frame(9.65))
    assert out_down["vwap_dev"][0] == -0.035


def test_edge_mode_boundary_exact_threshold_fires(tmp_path):
    """边沿模式: 首轮 10 元未命中 → 恰好 +3.5% / -3.5% 各提醒 1 次。"""
    pipe = _Pipeline(tmp_path)
    eng = MonitorRuleEngine()
    eng.set_rules([_rule("up", [VWAP_UP], edge=True)])
    assert pipe.evaluate(eng, _today_frame(10.0)) == []          # 首轮未命中
    events = pipe.evaluate(eng, _today_frame(10.35))             # 恰好 +3.5%
    assert len(events) == 1 and events[0]["vwap_dev"] == 0.035

    eng2 = MonitorRuleEngine()
    eng2.set_rules([_rule("down", [VWAP_DOWN], edge=True)])
    assert pipe.evaluate(eng2, _today_frame(10.0)) == []
    events = pipe.evaluate(eng2, _today_frame(9.65))             # 恰好 -3.5%
    assert len(events) == 1 and events[0]["vwap_dev"] == -0.035


def test_edge_mode_boundary_strict_comparison_kept(tmp_path):
    """严格 > / < 的区分保留: 10.35 不命中、10.36 命中; 9.65 不命中、9.64 命中。"""
    pipe = _Pipeline(tmp_path)
    eng = MonitorRuleEngine()
    eng.set_rules([_rule("up_strict", [VWAP_UP_STRICT], edge=True)])
    assert pipe.evaluate(eng, _today_frame(10.0)) == []
    assert pipe.evaluate(eng, _today_frame(10.35)) == []         # 恰好等于, 严格 > 不命中
    assert len(pipe.evaluate(eng, _today_frame(10.36))) == 1     # 阈值外命中

    eng2 = MonitorRuleEngine()
    eng2.set_rules([_rule("down_strict", [VWAP_DOWN_STRICT], edge=True)])
    assert pipe.evaluate(eng2, _today_frame(10.0)) == []
    assert pipe.evaluate(eng2, _today_frame(9.65)) == []
    assert len(pipe.evaluate(eng2, _today_frame(9.64))) == 1


def test_edge_mode_within_threshold_no_fire(tmp_path):
    """阈值内 (10.30 / 9.70) 不触发。"""
    pipe = _Pipeline(tmp_path)
    eng = MonitorRuleEngine()
    eng.set_rules([_rule("up", [VWAP_UP], edge=True)])
    assert pipe.evaluate(eng, _today_frame(10.0)) == []
    assert pipe.evaluate(eng, _today_frame(10.30)) == []
    eng2 = MonitorRuleEngine()
    eng2.set_rules([_rule("down", [VWAP_DOWN], edge=True)])
    assert pipe.evaluate(eng2, _today_frame(10.0)) == []
    assert pipe.evaluate(eng2, _today_frame(9.70)) == []


def test_normal_mode_boundary_exact_threshold_fires(tmp_path):
    """默认冷却模式: 恰好 ±3.5% 同样命中 (问题①在两种模式下都复现)。"""
    pipe = _Pipeline(tmp_path)
    eng = MonitorRuleEngine()
    eng.set_rules([_rule("up", [VWAP_UP], edge=False)])
    assert pipe.evaluate(eng, _today_frame(10.0)) == []
    assert len(pipe.evaluate(eng, _today_frame(10.35))) == 1
    eng2 = MonitorRuleEngine()
    eng2.set_rules([_rule("down", [VWAP_DOWN], edge=False)])
    assert pipe.evaluate(eng2, _today_frame(10.0)) == []
    assert len(pipe.evaluate(eng2, _today_frame(9.65))) == 1


# ══ 2. 固定价按未复权现价判断与展示 (两种模式) ═════════════


def _adjusted_scenario(tmp_path, rule_conditions, *, edge, first_close, second_close):
    """前复权因子 0.9 的两轮场景, 返回第二轮事件列表。"""
    pipe = _Pipeline(tmp_path)
    eng = MonitorRuleEngine()
    eng.set_rules([_rule("fixed", rule_conditions, edge=edge)])
    # 首轮: raw=first_close (前复权=×0.9), prev_close 同基准
    assert pipe.evaluate(
        eng, _today_frame(first_close, adj_factor=0.9, prev_close=first_close)) == []
    return pipe.evaluate(
        eng, _today_frame(second_close, adj_factor=0.9, prev_close=first_close))


def test_fixed_price_down_alert_judges_by_raw_price(tmp_path):
    """跌至 10 元提醒: 原价 12→10.40 (前复权 10.80→9.36) 不得提醒。"""
    events = _adjusted_scenario(
        tmp_path, [{"field": "close", "op": "<=", "value": 10}],
        edge=True, first_close=12.0, second_close=10.40)
    assert events == []                                          # 原价未跌到 10


def test_fixed_price_down_alert_fires_when_raw_reaches(tmp_path):
    """原价跌到 9.98 (前复权 8.982) 才提醒, 现价显示原价。"""
    events = _adjusted_scenario(
        tmp_path, [{"field": "close", "op": "<=", "value": 10}],
        edge=True, first_close=12.0, second_close=9.98)
    assert len(events) == 1
    assert events[0]["price"] == 9.98
    assert "现价 9.98" in events[0]["message"]
    assert "收盘价<=10" in events[0]["message"]


def test_fixed_price_up_alert_fires_when_raw_reaches(tmp_path):
    """涨至 10 元提醒: 原价 9.98→10.01 (前复权 9.009) 应提醒 1 次。"""
    events = _adjusted_scenario(
        tmp_path, [{"field": "close", "op": ">=", "value": 10}],
        edge=True, first_close=9.98, second_close=10.01)
    assert len(events) == 1
    assert events[0]["price"] == 10.01


def test_fixed_price_normal_mode_judges_by_raw_price(tmp_path):
    """默认冷却模式同样按原价判断: 原价 10.40 (>10) 不触发跌至提醒。"""
    pipe = _Pipeline(tmp_path)
    eng = MonitorRuleEngine()
    eng.set_rules([_rule("fixed", [{"field": "close", "op": "<=", "value": 10}], edge=False)])
    assert pipe.evaluate(eng, _today_frame(12.0, adj_factor=0.9, prev_close=12.0)) == []
    assert pipe.evaluate(eng, _today_frame(10.40, adj_factor=0.9, prev_close=12.0)) == []
    events = pipe.evaluate(eng, _today_frame(9.98, adj_factor=0.9, prev_close=12.0))
    assert len(events) == 1 and events[0]["price"] == 9.98


def test_indicators_keep_adjusted_basis(tmp_path):
    """技术指标保持复权口径: 因子 0.9 时 ma5 由前复权 close 参与, 不受 close 条件映射影响。"""
    pipe = _Pipeline(tmp_path)
    enriched = pipe.enriched_with_dev(_today_frame(10.40, adj_factor=0.9, prev_close=12.0))
    adjusted_close = 10.40 * 0.9
    expected_ma5 = (4 * 10.0 + adjusted_close) / 5   # 昨日 4 根复权前 10 + 今日复权价
    assert enriched["close"][0] == adjusted_close
    assert enriched["raw_close"][0] == 10.40
    assert enriched["ma5"][0] == pytest.approx(expected_ma5)


# ══ 3. 占位符不受其他规则开关影响 ═══════════════════════════


def test_message_vwap_dev_independent_of_other_rule_toggle(tmp_path):
    """规则 A (涨跌幅≥3%, 消息含 {vwap_dev}): B 开/关/开 三次回放同一行情,
    A 三次都显示「偏离+4.0%」。"""
    pipe = _Pipeline(tmp_path)
    rule_a = _rule(
        "a", [{"field": "change_pct", "op": ">=", "value": 0.03}],
        edge=False, message="偏离{vwap_dev:+.1%}")
    rule_b = _rule("b", [VWAP_UP], edge=True)
    # 同一组行情: 昨收 10 → 现价 10.40, 涨跌幅 +4%, VWAP 10 → 偏离 +4%
    today = _today_frame(10.40, prev_close=10.0)

    for rules in ([rule_a], [rule_a, rule_b], [rule_a]):
        eng = MonitorRuleEngine()
        eng.set_rules(rules)
        events = pipe.evaluate(eng, today)
        assert len(events) == 1
        assert events[0]["rule_id"] == "a"
        assert events[0]["message"] == "偏离+4.0%", events[0]["message"]


def test_message_vwap_dev_falls_back_when_data_missing(tmp_path):
    """数据确实缺失 (无成交 → vwap_dev null) 时按条回退默认文案。"""
    pipe = _Pipeline(tmp_path)
    rule_a = _rule(
        "a", [{"field": "change_pct", "op": ">=", "value": 0.03}],
        edge=False, message="偏离{vwap_dev:+.1%}")
    eng = MonitorRuleEngine()
    eng.set_rules([rule_a])
    # 无成交: volume=0 → 涨跌幅条件满足但 vwap_dev 为 null
    events = pipe.evaluate(eng, _today_frame(10.40, volume=0.0, prev_close=10.0))
    assert len(events) == 1
    assert "{" not in events[0]["message"]
    assert "涨跌幅>=0.03" in events[0]["message"]
