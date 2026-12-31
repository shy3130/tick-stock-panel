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


@pytest.mark.parametrize("edge", [False, True], ids=["cooldown", "edge"])
def test_boundary_exact_threshold_fires(tmp_path, edge):
    """两种模式: 首轮 10 元未命中 → 恰好 +3.5% / -3.5% 各提醒 1 次。"""
    pipe = _Pipeline(tmp_path)
    eng = MonitorRuleEngine()
    eng.set_rules([_rule("up", [VWAP_UP], edge=edge)])
    assert pipe.evaluate(eng, _today_frame(10.0)) == []          # 首轮未命中
    events = pipe.evaluate(eng, _today_frame(10.35))             # 恰好 +3.5%
    assert len(events) == 1 and events[0]["vwap_dev"] == 0.035

    eng2 = MonitorRuleEngine()
    eng2.set_rules([_rule("down", [VWAP_DOWN], edge=edge)])
    assert pipe.evaluate(eng2, _today_frame(10.0)) == []
    events = pipe.evaluate(eng2, _today_frame(9.65))             # 恰好 -3.5%
    assert len(events) == 1 and events[0]["vwap_dev"] == -0.035


@pytest.mark.parametrize("edge", [False, True], ids=["cooldown", "edge"])
def test_boundary_strict_comparison_kept(tmp_path, edge):
    """两种模式: 严格 > / < 的区分保留 (10.35 不命中、10.36 命中; 9.65 不命中、9.64 命中)。"""
    pipe = _Pipeline(tmp_path)
    eng = MonitorRuleEngine()
    eng.set_rules([_rule("up_strict", [VWAP_UP_STRICT], edge=edge)])
    assert pipe.evaluate(eng, _today_frame(10.0)) == []
    assert pipe.evaluate(eng, _today_frame(10.35)) == []         # 恰好等于, 严格 > 不命中
    assert len(pipe.evaluate(eng, _today_frame(10.36))) == 1     # 阈值外命中

    eng2 = MonitorRuleEngine()
    eng2.set_rules([_rule("down_strict", [VWAP_DOWN_STRICT], edge=edge)])
    assert pipe.evaluate(eng2, _today_frame(10.0)) == []
    assert pipe.evaluate(eng2, _today_frame(9.65)) == []
    assert len(pipe.evaluate(eng2, _today_frame(9.64))) == 1


@pytest.mark.parametrize("edge", [False, True], ids=["cooldown", "edge"])
def test_boundary_within_threshold_no_fire(tmp_path, edge):
    """两种模式: 阈值内 (10.30 / 9.70) 不触发。"""
    pipe = _Pipeline(tmp_path)
    eng = MonitorRuleEngine()
    eng.set_rules([_rule("up", [VWAP_UP], edge=edge)])
    assert pipe.evaluate(eng, _today_frame(10.0)) == []
    assert pipe.evaluate(eng, _today_frame(10.30)) == []
    eng2 = MonitorRuleEngine()
    eng2.set_rules([_rule("down", [VWAP_DOWN], edge=edge)])
    assert pipe.evaluate(eng2, _today_frame(10.0)) == []
    assert pipe.evaluate(eng2, _today_frame(9.70)) == []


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


@pytest.mark.parametrize("edge", [False, True], ids=["cooldown", "edge"])
def test_fixed_price_both_modes_judge_by_raw_price(tmp_path, edge):
    """两种模式按原价判断: 原价 10.40 (>10) 不触发跌至提醒, 跌到 9.98 触发;
    涨至 10 元方向原价 9.98→10.01 触发并展示 10.01。"""
    pipe = _Pipeline(tmp_path)
    eng = MonitorRuleEngine()
    eng.set_rules([_rule("fixed", [{"field": "close", "op": "<=", "value": 10}], edge=edge)])
    assert pipe.evaluate(eng, _today_frame(12.0, adj_factor=0.9, prev_close=12.0)) == []
    assert pipe.evaluate(eng, _today_frame(10.40, adj_factor=0.9, prev_close=12.0)) == []
    events = pipe.evaluate(eng, _today_frame(9.98, adj_factor=0.9, prev_close=12.0))
    assert len(events) == 1 and events[0]["price"] == 9.98

    eng2 = MonitorRuleEngine()
    eng2.set_rules([_rule("fixed_up", [{"field": "close", "op": ">=", "value": 10}], edge=edge)])
    assert pipe.evaluate(eng2, _today_frame(9.98, adj_factor=0.9, prev_close=9.98)) == []
    events = pipe.evaluate(eng2, _today_frame(10.01, adj_factor=0.9, prev_close=9.98))
    assert len(events) == 1 and events[0]["price"] == 10.01
    assert "现价 10.01" in events[0]["message"]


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


@pytest.mark.parametrize("edge", [False, True], ids=["cooldown", "edge"])
def test_message_vwap_dev_independent_of_other_rule_toggle(tmp_path, edge):
    """两种模式: 规则 A (涨跌幅≥3%, 消息含 {vwap_dev}) 在 B 关/开/关 三次
    回放同一行情时, 都显示「偏离+4.0%」。"""
    pipe = _Pipeline(tmp_path)
    rule_a = _rule(
        "a", [{"field": "change_pct", "op": ">=", "value": 0.03}],
        edge=edge, message="偏离{vwap_dev:+.1%}")
    rule_b = _rule("b", [VWAP_UP], edge=True)
    # 同一组行情: 昨收 10 → 现价 10.40, 涨跌幅 +4%, VWAP 10 → 偏离 +4%
    today = _today_frame(10.40, prev_close=10.0)

    for rules in ([rule_a], [rule_a, rule_b], [rule_a]):
        eng = MonitorRuleEngine()
        eng.set_rules(rules)
        assert pipe.evaluate(eng, _today_frame(10.0, prev_close=10.0)) == []
        events = pipe.evaluate(eng, today)
        assert [e["rule_id"] for e in events if e["rule_id"] == "a"] == ["a"]
        a_event = next(e for e in events if e["rule_id"] == "a")
        assert a_event["message"] == "偏离+4.0%", a_event["message"]


@pytest.mark.parametrize("edge", [False, True], ids=["cooldown", "edge"])
def test_message_vwap_dev_falls_back_when_data_missing(tmp_path, edge):
    """两种模式: 数据确实缺失 (无成交 → vwap_dev null 且偏离规则不触发) 时,
    A 依涨跌幅条件触发并按条回退默认文案。"""
    pipe = _Pipeline(tmp_path)
    rule_a = _rule(
        "a", [{"field": "change_pct", "op": ">=", "value": 0.03}],
        edge=edge, message="偏离{vwap_dev:+.1%}")
    rule_b = _rule("b", [VWAP_UP], edge=True)
    eng = MonitorRuleEngine()
    eng.set_rules([rule_a, rule_b])
    assert pipe.evaluate(eng, _today_frame(10.0, prev_close=10.0)) == []
    # 无成交: volume=0 → vwap_dev 为 null, 偏离规则不触发
    no_trade = _today_frame(10.40, volume=0.0, prev_close=10.0)
    injected = QuoteService._inject_vwap_dev(pipe.enriched_with_dev(no_trade).drop("vwap_dev"))
    assert injected["vwap_dev"].to_list() == [None]
    events = pipe.evaluate(eng, no_trade)
    assert [e["rule_id"] for e in events] == ["a"]
    assert "{" not in events[0]["message"]
    assert "涨跌幅>=0.03" in events[0]["message"]


# ══ 4. 复审阻断项回归 ═════════════════════════════════════


@pytest.mark.parametrize("kind", ["signal", "price"], ids=["signal", "price_mixed"])
def test_existing_close_and_indicator_rule_keeps_adjusted_basis(tmp_path, kind):
    """复审阻断项②: close 与指标混排的存量规则保留 close 的前复权语义。

    因子 0.9、原价 10.40 (前复权 9.36)、MA5 9.872: `close<=10 AND ma5<9.95`
    应命中 1 条 (按前复权 9.36 判定); 原价口径仅限固定价提醒形态
    (type=price 且条件全部为 close), 信号类型与混排条件不切换。
    """
    pipe = _Pipeline(tmp_path)
    conditions = [
        {"field": "close", "op": "<=", "value": 10.0},
        {"field": "ma5", "op": "<", "value": 9.95},
    ]
    rule = _rule("mix", conditions, edge=False)
    rule["type"] = kind
    # 走持久化路径 (save_one → load_all → set_rules) 覆盖存量规则加载
    from app.strategy import monitor_rules
    monitor_rules.validate(rule)
    monitor_rules.save_one(tmp_path, rule)
    eng = MonitorRuleEngine()
    eng.set_rules(monitor_rules.load_all(tmp_path))

    assert pipe.evaluate(eng, _today_frame(12.0, adj_factor=0.9, prev_close=12.0)) == []
    frame_today = _today_frame(10.40, adj_factor=0.9, prev_close=12.0)
    enriched = pipe.enriched_with_dev(frame_today)
    assert enriched["close"][0] == pytest.approx(9.36)   # 前复权
    assert enriched["raw_close"][0] == 10.40
    # MA5 复权口径: 历史 (因子1) 复权价 10.0 ×4 + 今日前复权 9.36
    assert enriched["ma5"][0] == pytest.approx((4 * 10.0 + 9.36) / 5)  # = 9.872
    events = pipe.evaluate(eng, frame_today)
    assert [e["rule_id"] for e in events] == ["mix"]


def test_bad_saved_message_does_not_drop_other_rules(tmp_path, monkeypatch):
    """复审阻断项①: 存量异常 message (非字符串) 不得中断整轮监控。

    经本地 validate → save_one → load_all 持久化 message=42 的启用规则
    (阈值不命中), 同轮正常规则已达标 —— 完整走 QuoteService._evaluate_monitors
    调用链, 正常规则必须照常广播, 不得因坏文案整轮丢弃。
    """
    from types import SimpleNamespace

    from app.services import quote_service as quote_service_module
    from app.strategy import paper

    bad = _rule("a_bad", [{"field": "close", "op": "<", "value": 1.0}], edge=False)
    bad["message"] = 42  # 本地路径可存入的非字符串文案
    good = _rule("b_good", [{"field": "change_pct", "op": ">=", "value": 0.03}], edge=False)
    from app.strategy import monitor_rules
    for entry in (bad, good):
        monitor_rules.validate(entry)
        monitor_rules.save_one(tmp_path, entry)

    pipe = _Pipeline(tmp_path)
    snapshot = pipe.enriched_with_dev(_today_frame(10.40, prev_close=10.0))
    engine = MonitorRuleEngine()
    engine.set_rules(monitor_rules.load_all(tmp_path))
    assert engine.uses_vwap_dev("stock") is False  # 坏文案门控安全返回

    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    sent: list[dict] = []
    service = object.__new__(QuoteService)
    service._app_state = SimpleNamespace(monitor_engine=engine, repo=repo)
    service._repo = None
    service._is_auction_strategy_window = lambda: False
    service._is_continuous_trading = lambda: True
    service.get_enriched_today = lambda: (snapshot, TODAY)
    service._enrich_alerts_ext = lambda events: None
    service._broadcast_alerts = sent.extend
    service._maybe_send_system_notifications = lambda events: None
    service._maybe_send_webhook = lambda events, engine: None
    monkeypatch.setattr(quote_service_module, "cn_today", lambda: TODAY)
    monkeypatch.setattr(paper, "list_account_ids", lambda data_dir: [])

    service._evaluate_monitors(pl.DataFrame(), None)
    assert [ev["rule_id"] for ev in sent] == ["b_good"]


def test_bad_saved_message_degrades_per_rule_when_hit(tmp_path):
    """复审阻断项① (命中路径): 坏文案规则自身命中时按条降级为默认文案。"""
    from app.strategy import monitor_rules

    bad = _rule("a_bad", [{"field": "close", "op": "<", "value": 11.0}], edge=False)
    bad["message"] = 42
    monitor_rules.validate(bad)
    monitor_rules.save_one(tmp_path, bad)
    eng = MonitorRuleEngine()
    eng.set_rules(monitor_rules.load_all(tmp_path))
    events = _Pipeline(tmp_path).evaluate(eng, _today_frame(10.40, prev_close=10.0))
    assert [e["rule_id"] for e in events] == ["a_bad"]
    assert "{" not in events[0]["message"]
    assert "收盘价<11" in events[0]["message"]


# ══ 5. round-4 复审: 点位提醒契约收窄与嵌套模板门控 ═════════


def test_fixed_price_classifier_matches_frontend_contract():
    """_is_fixed_price_rule 与前端 parsePointPriceAlert 契约逐字段一致:
    仅 type=price + 单标的 + 单 close 条件 + >=/<= + 有限正阈值识别为点位提醒。"""
    from app.strategy.monitor import _is_fixed_price_rule

    def _shape(**over):
        rule = _rule("r", [{"field": "close", "op": "<=", "value": 10.0}], edge=False)
        rule.update(over)
        return rule

    assert _is_fixed_price_rule(_shape()) is True                       # 弹窗保存形态
    assert _is_fixed_price_rule(_shape(conditions=[{"field": "close", "op": ">=", "value": 10.0}])) is True
    # 前端不识别为点位提醒的形态 (round-4 复审 6 反例的分类器面)
    assert _is_fixed_price_rule(_shape(scope="all", symbols=[])) is False          # 全市场
    assert _is_fixed_price_rule(_shape(conditions=[{"field": "close", "op": "<", "value": 10.0}])) is False   # 严格比较
    assert _is_fixed_price_rule(_shape(conditions=[
        {"field": "close", "op": ">", "value": 9.30},
        {"field": "close", "op": "<=", "value": 10.0}])) is False                 # 区间
    assert _is_fixed_price_rule(_shape(symbols=["600001.SH", "000002.SZ"])) is False  # 多标的
    assert _is_fixed_price_rule(_shape(conditions=[{"field": "close", "op": "<=", "value": -1.0}])) is False  # 非正阈值
    assert _is_fixed_price_rule(_shape(conditions=[{"field": "close", "op": "<=", "value": "x"}])) is False   # 非数值
    assert _is_fixed_price_rule(_shape(type="signal")) is False                   # 信号类型
    assert _is_fixed_price_rule(_shape(conditions=[{"field": "ma5", "op": "<=", "value": 10.0}])) is False    # 非价格字段


@pytest.mark.parametrize("edge", [False, True], ids=["cooldown", "edge"])
@pytest.mark.parametrize("shape", ["market_scope", "strict", "close_range"])
def test_non_point_price_rules_keep_adjusted_close(tmp_path, edge, shape):
    """round-4 复审阻断项: 前端不识别为点位提醒的三类价格规则保留复权语义。

    因子 0.9、原价 12→10.40 (复权 10.80→9.36): 全市场 close<=10、单标的严格
    close<10、单标的区间 close>9.30 AND close<=10 均按复权价命中 1 条
    (基线/merge 行为), 不得被切成原价判定变成 0 条。
    """
    from app.strategy import monitor_rules

    conditions = [{"field": "close", "op": "<=", "value": 10.0}]
    if shape == "strict":
        conditions = [{"field": "close", "op": "<", "value": 10.0}]
    if shape == "close_range":
        conditions = [
            {"field": "close", "op": ">", "value": 9.30},
            {"field": "close", "op": "<=", "value": 10.0},
        ]
    entry = _rule("generic_price", conditions, edge=edge)
    if shape == "market_scope":
        entry.update(scope="all", symbols=[])
    monitor_rules.validate(entry)
    monitor_rules.save_one(tmp_path, entry)
    pipe = _Pipeline(tmp_path)
    eng = MonitorRuleEngine()
    eng.set_rules(monitor_rules.load_all(tmp_path))
    assert pipe.evaluate(eng, _today_frame(12.0, adj_factor=0.9, prev_close=12.0)) == []
    events = pipe.evaluate(eng, _today_frame(10.40, adj_factor=0.9, prev_close=12.0))
    assert [e["rule_id"] for e in events] == ["generic_price"]


@pytest.mark.parametrize("edge", [False, True], ids=["cooldown", "edge"])
def test_nested_template_vwap_dev_reference_is_gated(tmp_path, edge):
    """round-4 复审 P3: 嵌套格式规格 {price:{vwap_dev}f} 的引用同样触发注入,
    B 关→开→关三次回放渲染结果一致 (渲染器与门控范围统一)。"""
    pipe = _Pipeline(tmp_path)
    template = "{price:{vwap_dev}f}"
    rule_a = _rule("a", [{"field": "change_pct", "op": ">=", "value": 0.03}],
                   edge=edge, message=template)
    rule_b = _rule("b", [VWAP_UP], edge=True)
    assert MonitorRuleEngine._render_message(template, {"price": 10.4, "vwap_dev": 0.04}) == "10.4000"
    texts = []
    for rules in ([rule_a], [rule_a, rule_b], [rule_a]):
        eng = MonitorRuleEngine()
        eng.set_rules(rules)
        assert pipe.evaluate(eng, _today_frame(10.0, prev_close=10.0)) == []
        events = pipe.evaluate(eng, _today_frame(10.40, prev_close=10.0))
        texts.extend(e["message"] for e in events if e["rule_id"] == "a")
    assert texts == ["10.4000"] * 3, texts


# ══ 6. round-5 复审: 超深嵌套格式规格不丢整轮告警 ═══════════


@pytest.mark.parametrize("edge", [False, True], ids=["cooldown", "edge"])
def test_overdeep_nested_template_degrades_per_rule(tmp_path, monkeypatch, edge):
    """round-5 复审 P1: 超过渲染器支持深度的嵌套格式规格不得丢整轮告警。

    门控递归限定在 _TEMPLATE_MAX_SPEC_DEPTH 内, 超深规格判为不可渲染
    (不注入、不引用); 渲染路径按条回退默认文案 —— 同轮正常规则照常广播。
    """
    import sys as _sys
    from types import SimpleNamespace

    from app.services import quote_service as quote_service_module
    from app.strategy import paper

    depth = _sys.getrecursionlimit() + 20
    bad_template = ("{price:" * depth) + "{vwap_dev}" + ("}" * depth)
    # 渲染器对超深规格安全返回原文 (不可渲染)
    assert MonitorRuleEngine._render_message(bad_template, {"price": 10.4}) == bad_template
    # 门控对超深规格安全返回 False (不下钻、不误判引用)
    assert MonitorRuleEngine._message_references_vwap_dev({"message": bad_template}) is False

    checks = [{"field": "change_pct", "op": ">=", "value": 0.03}]
    bad = _rule("a_bad", checks, edge=edge, message=bad_template)
    good = _rule("b_good", checks, edge=edge, message="正常提醒")
    from app.strategy import monitor_rules
    for entry in (bad, good):
        monitor_rules.validate(entry)
        monitor_rules.save_one(tmp_path, entry)
    engine = MonitorRuleEngine()
    engine.set_rules(monitor_rules.load_all(tmp_path))
    assert engine.uses_vwap_dev("stock") is False

    pipe = _Pipeline(tmp_path)
    miss_snapshot = pipe.enriched_with_dev(_today_frame(10.0, prev_close=10.0))
    hit_snapshot = pipe.enriched_with_dev(_today_frame(10.40, prev_close=10.0))
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    sent: list[dict] = []
    service = object.__new__(QuoteService)
    service._app_state = SimpleNamespace(monitor_engine=engine, repo=repo)
    service._repo = None
    service._is_auction_strategy_window = lambda: False
    service._is_continuous_trading = lambda: True
    service._enrich_alerts_ext = lambda events: None
    service._broadcast_alerts = sent.extend
    service._maybe_send_system_notifications = lambda events: None
    service._maybe_send_webhook = lambda events, engine: None
    monkeypatch.setattr(quote_service_module, "cn_today", lambda: TODAY)
    monkeypatch.setattr(paper, "list_account_ids", lambda data_dir: [])

    # 两轮快照: 未命中 (边沿首轮只建状态) → 命中 (两种模式都应发出)
    for frame in (miss_snapshot, hit_snapshot):
        service.get_enriched_today = lambda frame=frame: (frame, TODAY)
        service._evaluate_monitors(pl.DataFrame(), None)
    assert {ev["rule_id"]: ev["message"] for ev in sent} == {
        "a_bad": "涨跌幅>=0.03 · 现价 10.4 · +4.0%",   # 坏模板按条降级默认文案
        "b_good": "正常提醒",                             # 无关规则照常执行
    }


def test_nested_template_within_depth_limit_still_gated():
    """深度上限内的合法嵌套引用仍被门控识别 (round-4 P3 行为保留)。"""
    assert MonitorRuleEngine._message_references_vwap_dev(
        {"message": "{price:{vwap_dev}f}"}) is True
    assert MonitorRuleEngine._message_references_vwap_dev(
        {"message": "{a:{b:{c:{vwap_dev}}}}"}) is True      # 3 层 (上限内)
    deep4 = "{a:{b:{c:{d:{vwap_dev}}}}}"                    # 4 层 (超上限) → 不识别
    assert MonitorRuleEngine._message_references_vwap_dev({"message": deep4}) is False
    # 超上限模板整体不可渲染 → 渲染按条回退, 不上抛
    rendered = MonitorRuleEngine._render_message(deep4, {"a": 1, "b": 2, "c": 3, "d": 4, "vwap_dev": 0.04})
    assert rendered == deep4 or "{" not in rendered


# ══ 7. 与主线竞价策略改动共存 (round-6: 同步 32d4624d 后回归) ═══


def test_vwap_dev_rule_coexists_with_auction_strategy(tmp_path, monkeypatch):
    """主线为 _match_strategy 引入 df/auction_runs (竞价策略窗口与每轮缓存);
    本 PR 的 vwap_dev 条件事件 7 元组与 None 占位与之共存 —— 同一轮里
    竞价策略 pool_entry 与 vwap_dev 边沿告警互不干扰。"""
    from datetime import datetime
    from unittest.mock import Mock

    from app import market_time
    from app.api import screener
    from app.services import preferences
    from app.strategy import monitor as monitor_module
    from app.strategy.engine import StrategyEngine

    day = datetime(2026, 12, 3, 9, 26, 0, tzinfo=market_time.CN_TZ)
    monkeypatch.setattr(market_time, "cn_now", lambda: day)
    monkeypatch.setattr(monitor_module, "cn_today", lambda: day.date())
    monkeypatch.setattr(screener, "cn_today", lambda: day.date())
    monkeypatch.setattr(
        preferences, "get_auction_strategy_window",
        lambda: (True, "09:25:30", "09:30:00"))

    root = tmp_path / "strategies" / "custom"
    root.mkdir(parents=True, exist_ok=True)
    (root / "early.py").write_text(
        'META = {"id":"early", "auction_only": True, "basic_filter":{"turnover_min": 1}}\n'
        'LOOKBACK_DAYS = 2\n'
        'def filter_history(df, params):\n    return df\n',
        encoding="utf-8",
    )
    strategy_engine = StrategyEngine([root])
    assert not strategy_engine.load_errors()

    auction_rule = {
        "id": "r_auction", "type": "strategy", "strategy_id": "early",
        "asset_type": "stock", "scope": "all",
        "notify_events": ["pool_entry", "pool_exit"],
    }
    dev_rule = _rule("r_dev", [VWAP_UP], edge=True)

    engine = MonitorRuleEngine()
    engine.set_strategy_engine(strategy_engine)
    engine.set_data_dir(tmp_path)
    engine.set_rules([auction_rule, dev_rule])
    history = Mock(return_value=pl.DataFrame({
        "symbol": [SYMBOL], "date": [day.date() - timedelta(days=1)],
        "close": [10.0], "turnover_rate": [1.2], "change_pct": [0.0],
        "amount": [30_000_000.0],
    }))
    engine.set_history_loader(history)

    def _auction_frame(dev_value: float | None):
        # 竞价定型盘帧 (turnover 过滤通过) + vwap_dev 注入列 (模拟 quote_service 注入后)
        return pl.DataFrame({
            "symbol": [SYMBOL],
            "date": [day.date()],
            "close": [10.0],
            "raw_close": [10.0],
            "change_pct": [0.02],
            "amount": [30_000_000.0],
            "turnover_rate": [1.2],
            "vwap_dev": [dev_value],
        })

    # 首轮: vwap_dev 未达标 (边沿建状态), 竞价策略入选 → pool_entry
    events = engine.evaluate(_auction_frame(0.01), asset_type="stock")
    kinds = {(e["rule_id"], e["type"]) for e in events}
    assert ("r_auction", "pool_entry") in kinds
    assert all(e["rule_id"] != "r_dev" for e in events)

    # 次轮: vwap_dev 进入阈值 (边沿触发), 竞价策略持续入选不复读
    events = engine.evaluate(_auction_frame(0.04), asset_type="stock")
    by_rule = {e["rule_id"]: e for e in events}
    assert "r_dev" in by_rule and by_rule["r_dev"]["vwap_dev"] == 0.04
    assert all(e["rule_id"] != "r_auction" for e in events)  # pool 不变不重复
