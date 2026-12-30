"""分钟策略回测端到端集成测试 (三期 v1)。

用合成的分钟K分区 + 合成日线面板 + 专用测试策略, 完整跑通
StrategyBacktestService.run() 的 minute_filter 分支:
逐日回放 (与实盘策略同一条 StrategyEngine.run 路径) → 信号分钟收盘入场
→ 涨停拒买 → 日K矩阵离场 → 交易记录携带分钟时间戳。

核心断言:
- 日线窗口因果性: T 日的日线条件窗口只含 T-1 及更早 (测试策略内置守卫,
  窗口含 T 则拒绝命中 — 若回放器传错窗口, 全部用例的信号归零);
- 入场价 = 触发分钟收盘价 (entry_price_override 机制);
- 涨停拒买: 触发分钟收盘 >= 当日涨停价 (T-1 收盘 + 板块规则) 不成交;
- 缺分钟分区的交易日显式跳过 (不回退最近分区);
- 离场复用日K口径 (max_hold → 次日开盘)。
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest

from app.backtest import dynamic_daily
from app.backtest.engine import BacktestEngine
from app.backtest.strategy import StrategyBacktestConfig, StrategyBacktestService
from app.strategy.engine import StrategyEngine

# ── 测试策略: 内置因果性守卫 ──────────────────────────────────────
# 命中条件: 当日某分钟 close > T-1 close * 1.05, 触发分钟 = 首根满足条件的K。
# daily 窗口的最后一个日期必须 < 触发日, 否则返回空 (回放器传错窗口时信号归零)。
TEST_STRATEGY_SOURCE = '''
import polars as pl

META = {
    "id": "test_minute_ping",
    "name": "test_minute_ping",
    "asset_types": ["stock"],
    "timeframes": ["1m"],
    "daily_history_bars": 5,
    "order_by": "close",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "minute_filter"


def filter_minute_history(df, params, *, daily=None):
    if daily is None or daily.is_empty():
        return pl.DataFrame()
    trigger_day = df.select(pl.col("datetime").max()).item().date()
    # 因果性守卫: 日线窗口不得包含触发日。
    if daily.get_column("date").max() >= trigger_day:
        return pl.DataFrame()
    prev = (
        daily.sort("date").group_by("symbol").last()
        .select(pl.col("symbol"), pl.col("close").alias("prev_close"))
    )
    joined = df.join(prev, on="symbol", how="inner")
    hits = joined.filter(pl.col("close") > pl.col("prev_close") * 1.05)
    # 截断到触发分钟前时，空结果也要保留 symbol 等列供基础行情联表。
    return (
        hits.sort("datetime").group_by("symbol").first()
        .select(
            pl.col("symbol"),
            pl.col("datetime").alias("last_datetime"),
            pl.col("close"),
        )
    )
'''


# ── 合成数据 ─────────────────────────────────────────────────────
def _trading_days(n: int, start: date = date(2026, 7, 1)) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < n:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _daily_panel(days: list[date], symbols: list[str]) -> pl.DataFrame:
    """合成日线面板: 三个符号的慢涨走势, raw_close == close (复权因子 1)。"""
    rows = []
    for sym_idx, sym in enumerate(symbols):
        base = 10.0 + sym_idx * 4.0
        for t, day in enumerate(days):
            close = round(base * (1 + t * 0.002), 3)
            open_p = round(close - 0.05, 3)
            rows.append({
                "symbol": sym,
                "date": day,
                "open": open_p,
                "high": round(close + 0.08, 3),
                "low": round(open_p - 0.06, 3),
                "close": close,
                "raw_close": close,
                # 成交额需过 DEFAULT_BASIC_FILTER.amount_min (2e8) — 命中行的
                # amount 由 T-1 enriched 快照联表注入 (与实盘同路径)。
                "volume": 2e7,
                "amount": round(close * 2e7, 3),
                "name": f"股票{sym_idx}",
                "total_shares": 5e8,
                "float_shares": 4e8,
                "signal_limit_up": False,
                "signal_limit_down": False,
            })
    return pl.DataFrame(rows).sort(["symbol", "date"]).with_columns(
        pl.col("date").cast(pl.Date),
    )


def _minute_frame(day: date, bars: list[tuple[str, str, float]]) -> pl.DataFrame:
    """bars: (symbol, "HH:MM"(北京), close)。分区 datetime 为 naive-UTC 存储 (北京 - 8h)。"""
    rows = []
    for sym, hm, close in bars:
        local = datetime(day.year, day.month, day.day, int(hm[:2]), int(hm[3:]))
        rows.append({
            "symbol": sym,
            "datetime": local - timedelta(hours=8),
            "open": close - 0.01,
            "high": close + 0.01,
            "low": close - 0.02,
            "close": close,
            "volume": 1000.0,
            "amount": close * 1000.0,
        })
    return pl.DataFrame(rows).sort(["symbol", "datetime"]).with_columns(
        pl.col("datetime").cast(pl.Datetime("us")),
    )


class _FakeMinuteRepo:
    """仅实现分钟回测所需的最小 repo 接口。"""

    def __init__(self, minute_frames: dict[date, pl.DataFrame]) -> None:
        self.minute_frames = minute_frames
        self.store = None

    def list_minute_dates(self, start, end, asset_type="stock"):
        return sorted(d for d in self.minute_frames if start <= d <= end)

    def get_minute_by_dates(self, symbols, dates, asset_type="stock"):
        frames = [self.minute_frames[d] for d in dates if d in self.minute_frames]
        if not frames:
            return pl.DataFrame(
                schema={"symbol": pl.Utf8, "datetime": pl.Datetime("us"),
                        "open": pl.Float64, "high": pl.Float64, "low": pl.Float64,
                        "close": pl.Float64, "volume": pl.Float64, "amount": pl.Float64},
            )
        df = pl.concat(frames)
        if symbols:
            df = df.filter(pl.col("symbol").is_in(list(symbols)))
        return df.sort(["symbol", "datetime"])

    def earliest_minute_date(self):
        return min(self.minute_frames) if self.minute_frames else None

    def get_index_daily(self, *args, **kwargs) -> pl.DataFrame:
        return pl.DataFrame()


def _make_service(
    tmp_path: Path, panel: pl.DataFrame, minute_frames: dict[date, pl.DataFrame],
) -> StrategyBacktestService:
    strat_dir = tmp_path / "strategies"
    strat_dir.mkdir(exist_ok=True)
    (strat_dir / "test_minute_ping.py").write_text(TEST_STRATEGY_SOURCE, encoding="utf-8")
    strategy_engine = StrategyEngine(strategy_dirs=[strat_dir])

    repo = _FakeMinuteRepo(minute_frames)
    bt_engine = BacktestEngine(repo)

    def _load_panel(self, symbols, start, end, feature_plan, asset_type="stock", **kw):
        df = panel.filter((pl.col("date") >= start) & (pl.col("date") <= end))
        if symbols:
            df = df.filter(pl.col("symbol").is_in(list(symbols)))
        keep = set(feature_plan.base_columns) | set(feature_plan.instrument_columns) | {"symbol", "date"}
        # 与生产 _LIMIT_BASE_COLUMNS 注入对齐: 面板始终保留原始价列
        keep |= {"raw_close", "_backtest_cum_factor"} & set(df.columns)
        return df.select(sorted(c for c in df.columns if c in keep))

    bt_engine.load_panel_for_backtest = _load_panel.__get__(bt_engine)
    return StrategyBacktestService(bt_engine, strategy_engine)


def _config(start: date, end: date, **kw) -> StrategyBacktestConfig:
    defaults = dict(
        strategy_id="test_minute_ping",
        symbols=None,
        start=start,
        end=end,
        exit_fill="open_t+1",
        max_positions=10,
        mode="position",
        holding_days=1,
        overrides={"max_hold_days": 1},
    )
    defaults.update(kw)
    return StrategyBacktestConfig(**defaults)


@pytest.fixture()
def scenario(tmp_path: Path):
    """三个符号 x 三个回测日。面板共 30 个交易日 (指数慢涨, 涨停价按 T-1 收盘 +10%)。

    - 000001.SZ: T1 触发 (close 10.72 > prev 10.19*1.05), T2/T3 不再触发;
    - 000002.SZ: 三天都不触发 (涨幅不足 5%);
    - 600000.SH: T2 触发但触发分钟收盘已达涨停价 → 拒买; T3 正常触发。
    """
    days = _trading_days(30)
    t1, t2, t3 = days[-4], days[-3], days[-2]  # 留一天做 T+1 离场
    symbols = ["000001.SZ", "000002.SZ", "600000.SH"]
    panel = _daily_panel(days, symbols)

    def _prev_close(sym: str, before: date) -> float:
        return panel.filter(
            (pl.col("symbol") == sym) & (pl.col("date") < before)
        ).sort("date").get_column("close")[-1]

    minute_frames = {
        t1: _minute_frame(t1, [
            ("000001.SZ", "09:31", round(_prev_close("000001.SZ", t1) * 1.005, 3)),
            ("000001.SZ", "09:35", round(_prev_close("000001.SZ", t1) * 1.07, 3)),  # 触发
            ("000002.SZ", "09:31", round(_prev_close("000002.SZ", t1) * 1.01, 3)),
            ("600000.SH", "09:31", round(_prev_close("600000.SH", t1) * 1.01, 3)),
        ]),
        t2: _minute_frame(t2, [
            ("000001.SZ", "09:31", round(_prev_close("000001.SZ", t2) * 1.004, 3)),
            ("000002.SZ", "09:31", round(_prev_close("000002.SZ", t2) * 1.01, 3)),
            # 涨停拒买: 触发分钟收盘 = T-1收盘 * 1.10 (主板涨停价, 半进位后相等)
            ("600000.SH", "09:40", round(_prev_close("600000.SH", t2) * 1.10, 3)),
        ]),
        t3: _minute_frame(t3, [
            ("000001.SZ", "09:31", round(_prev_close("000001.SZ", t3) * 1.004, 3)),
            ("000002.SZ", "09:31", round(_prev_close("000002.SZ", t3) * 1.01, 3)),
            ("600000.SH", "09:50", round(_prev_close("600000.SH", t3) * 1.06, 3)),  # 触发
        ]),
    }
    service = _make_service(tmp_path, panel, minute_frames)
    return service, panel, {"t1": t1, "t2": t2, "t3": t3, "t4": days[-1]}, minute_frames


def test_entry_at_trigger_minute_price(scenario):
    service, panel, days, _ = scenario
    result = service.run(_config(days["t1"], days["t3"]))
    assert not result.error, result.error
    entries = [t for t in result.trades if t["symbol"] == "000001.SZ"]
    assert len(entries) == 1
    trade = entries[0]
    # 入场价 = 触发分钟 (09:35) 收盘价, 入场时间戳精确到分钟
    prev_close = panel.filter(
        (pl.col("symbol") == "000001.SZ") & (pl.col("date") < days["t1"])
    ).sort("date").get_column("close")[-1]
    expected_price = round(prev_close * 1.07, 3)
    assert trade["entry_price"] == pytest.approx(expected_price, abs=1e-6)
    assert trade["entry_date"].startswith(f"{days['t1']} 09:35")


@pytest.mark.parametrize("mode", ["position", "full"])
def test_stock_minute_costs_keep_trigger_and_t1(scenario, mode):
    service, _, days, _ = scenario
    cfg = _config(days["t1"], days["t3"], mode=mode)
    original = service.run(cfg)
    cfg.overrides["execution_costs"] = {"slippage_model": "ticks", "slippage_ticks": 2}
    changed = service.run(cfg)
    assert not changed.error, changed.error
    old, new = original.trades[0], changed.trades[0]
    assert old["entry_date"] == new["entry_date"] == f'{days["t1"]} 09:35'
    assert old["exit_date"] == new["exit_date"] == str(days["t2"])
    assert new["entry_price"] == pytest.approx(old["entry_price"] + .02)
    assert new["exit_price"] == pytest.approx(old["exit_price"] - .02)
    costs = changed.stats["execution_costs"]
    assert costs["net_pnl"] == pytest.approx(sum(t["pnl_amount"] for t in changed.trades))
    assert costs["slippage"] == pytest.approx(.04 * sum(t["shares"] for t in changed.trades))


def test_daily_window_strictly_before_trigger_day(scenario):
    """因果性: 测试策略拒绝含触发日的日线窗口 — 有信号即证明窗口止于 T-1。"""
    service, _, days, _ = scenario
    result = service.run(_config(days["t1"], days["t3"]))
    assert not result.error, result.error
    assert result.trades, "日线窗口若含触发日, 测试策略会拒绝命中 — 信号归零"


def test_limit_up_entry_rejected(scenario):
    service, _, days, _ = scenario
    result = service.run(_config(days["t1"], days["t3"]))
    assert not result.error, result.error
    # T2 的 600000.SH 触发分钟收盘 = 涨停价 → 拒买; T3 才有它的成交
    entries_600000 = [t for t in result.trades if t["symbol"] == "600000.SH"]
    assert all(t["entry_date"][:10] == str(days["t3"]) for t in entries_600000)
    execution = result.stats.get("execution", {})
    assert execution.get("buy_limit_up", 0) >= 1
    replay_stats = result.stats.get("minute_replay", {})
    assert replay_stats.get("replayed_days") == 3


@pytest.mark.parametrize("mode", ["position", "full"])
@pytest.mark.parametrize("exit_fill", ["open_t+1", "close_t"])
def test_minute_entry_uses_the_traded_bar_before_a_later_seal(tmp_path, mode, exit_fill):
    days = _trading_days(12)
    symbol, day = "000001.SZ", days[-3]
    is_entry = pl.col("date") == day
    panel = _daily_panel(days, [symbol]).with_columns(
        is_entry.alias("signal_limit_up"),
        *(pl.when(is_entry).then(11.18).otherwise(pl.col(col)).alias(col)
          for col in ("high", "close", "raw_close")),
    )
    bars = _minute_frame(day, [(symbol, "09:35", 10.70), (symbol, "15:00", 11.18)])
    service = _make_service(tmp_path, panel, {day: bars})
    result = service.run(_config(day, days[-1], mode=mode, exit_fill=exit_fill))
    assert not result.error, result.error
    trade, = result.trades
    assert trade["entry_date"] == f"{day} 09:35"
    assert trade["entry_price"] == pytest.approx(10.70)
    assert trade["exit_date"] == str(days[-2])
    field = "open" if exit_fill == "open_t+1" else "close"
    assert trade["exit_price"] == pytest.approx(panel.filter(pl.col("date") == days[-2])[field].item())
    assert result.stats["execution"].get("buy_limit_up", 0) == 0


@pytest.mark.parametrize("bad_bar", ["missing", "duplicate", "zero_volume", "invalid_close"])
def test_signal_minute_must_have_one_tradable_quote(bad_bar):
    from app.backtest.minute_replay import _signal_minute_close

    day, symbol = date(2026, 1, 12), "000001.SZ"
    bars = _minute_frame(day, [(symbol, "09:35", 10.70)])
    row = {"symbol": symbol, "last_datetime": bars["datetime"].item(), "close": 10.01}
    # 撮合取真实分钟收盘价，不能用策略返回的另一价格绕过涨停核验。
    assert _signal_minute_close(row, bars) == (row["last_datetime"], 10.70)
    if bad_bar == "missing":
        bars = bars.with_columns(pl.lit("000002.SZ").alias("symbol"))
    elif bad_bar == "duplicate":
        bars = pl.concat([bars, bars])
    elif bad_bar == "zero_volume":
        bars = bars.with_columns(pl.lit(0).alias("volume"))
    else:
        bars = bars.with_columns(pl.lit(float("nan")).alias("close"))
    assert _signal_minute_close(row, bars) is None


def test_missing_partition_day_skipped(tmp_path):
    days = _trading_days(30)
    t1, t2, t3 = days[-4], days[-3], days[-2]
    symbols = ["000001.SZ"]
    panel = _daily_panel(days, symbols)

    def _prev(before: date) -> float:
        return panel.filter(
            (pl.col("symbol") == "000001.SZ") & (pl.col("date") < before)
        ).sort("date").get_column("close")[-1]

    frames = {
        t1: _minute_frame(t1, [("000001.SZ", "09:35", round(_prev(t1) * 1.07, 3))]),
        t3: _minute_frame(t3, [("000001.SZ", "09:35", round(_prev(t3) * 1.06, 3))]),
        # t2 无分区 → 应被跳过, 而不是回退到 t1/t3 的数据
    }
    service = _make_service(tmp_path, panel, frames)
    result = service.run(_config(t1, t3))
    assert not result.error, result.error
    replay_stats = result.stats.get("minute_replay", {})
    assert replay_stats.get("replayed_days") == 2
    assert str(t2) in replay_stats.get("skipped_days", [])
    entry_days = {t["entry_date"][:10] for t in result.trades}
    assert str(t2) not in entry_days


def test_exit_reuses_daily_next_open(scenario):
    """离场复用日K口径: max_hold=1 → 次日开盘卖出。"""
    service, panel, days, _ = scenario
    result = service.run(_config(days["t1"], days["t3"]))
    assert not result.error, result.error
    trade = next(t for t in result.trades if t["symbol"] == "000001.SZ")
    entry_day = date.fromisoformat(trade["entry_date"][:10])
    exit_day = date.fromisoformat(str(trade["exit_date"])[:10])
    assert exit_day > entry_day
    next_open = panel.filter(
        (pl.col("symbol") == "000001.SZ") & (pl.col("date") == exit_day)
    ).get_column("open")[0]
    assert trade["exit_price"] == pytest.approx(next_open, abs=1e-6)


@pytest.mark.parametrize("mode", ["position", "full"])
@pytest.mark.parametrize(("exit_on_seal", "sealed", "overrides", "exit_delay"), [
    (False, True, {}, 1),
    (False, True, {"max_hold_days": 3}, 3),
    (False, False, {"max_hold_days": 2}, 2),
    (True, True, {}, 1),
    (True, False, {}, 2),
    (True, False, {"max_hold_days": 1}, 1),
    (True, True, {"max_hold_days": 3}, 1),
    (True, False, {"max_hold_days": 3}, 3),
    (True, False, {"max_hold_days": None}, 2),
])
def test_next_minute_limit_and_seal_exit(tmp_path, mode, exit_on_seal, sealed, overrides, exit_delay):
    days = _trading_days(12)
    day = days[7]
    symbol = "000001.SZ"
    panel = _daily_panel(days, [symbol]).with_columns(
        ((pl.col("date") == day) & pl.lit(sealed)).alias("signal_limit_up")
    )
    bars = _minute_frame(day, [(symbol, "09:34", 10.35), (symbol, "09:35", 10.23)])
    service = _make_service(tmp_path, panel, {day: bars})
    s = service.strategy_engine.get("test_minute_ping")
    s.meta.update(minute_entry="next_minute_limit", exit_on_entry_seal=exit_on_seal, minute_position_limit=2)
    s.max_hold_days = 2 if exit_on_seal else 1

    def candidate(df, params, *, daily=None):
        return df.head(1).select(
            "symbol", "close", pl.col("datetime").alias("last_datetime"),
            signal_price=pl.lit(10.35), limit_price=pl.lit(10.27),
            upper_price=pl.lit(11.15), reference_shares=pl.lit(1900),
        )

    s.filter_minute_history_fn = candidate
    config = _config(day, days[-1], overrides=overrides, holding_days=5, mode=mode)
    result = service.run(config)
    assert not result.error, result.error
    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade["entry_date"].startswith(f"{day} 09:35")
    assert trade["entry_price"] == pytest.approx(10.27, abs=1e-6)
    assert trade["exit_date"][:10] == str(days[7 + exit_delay])
    assert trade["duration"] == exit_delay
    effective_days = overrides.get("max_hold_days") or s.max_hold_days
    assert result.strategy_info["max_hold_days"] == effective_days
    assert result.strategy_info["full_horizon_days"] == effective_days
    assert s.max_hold_days == (2 if exit_on_seal else 1)
    assert result.config["max_positions"] == 2
    # Two slots instead of ten must not turn a 10% ticket into a 50% ticket.
    assert result.config["max_exposure_pct"] == pytest.approx(.2)
    service.engine.repo.minute_frames[day] = bars.head(1)
    assert not service.run(config).trades


@pytest.mark.parametrize(("cap", "slots"), [(4, 4), (4, 2), (9, 9), (10, 10), (True, 1)])
def test_local_minute_exit_position_cap(scenario, tmp_path, monkeypatch, cap, slots):
    service, _, days, _ = scenario
    service.engine.repo.store = SimpleNamespace(data_dir=tmp_path)
    strategy = service.strategy_engine.get("test_minute_ping")
    strategy.meta.update(minute_entry="next_minute_limit", minute_position_limit=cap)
    config = _config(days["t1"], days["t3"], max_positions=slots)
    assert "最大持仓数" in service.run(config).error

    def run(panel, matcher, **kwargs):
        assert matcher.max_positions == min(slots, cap)
        assert matcher.max_exposure_pct == pytest.approx(min(slots, cap) / slots)
        raise ValueError("reached portfolio runner")

    adapter = SimpleNamespace(
        validate_exit=lambda meta, days: None,
        minute_symbols=lambda meta, root: None,
        minute_inputs=lambda meta, root, params: None,
        minute_runner=lambda *args: run,
    )
    monkeypatch.setattr("app.strategy_library.adapter", lambda s: adapter)
    strategy.meta["minute_exit"] = "test_portfolio"
    result = service.run(config)
    assert ("reached portfolio runner" if type(cap) is int and cap <= 9 else "最大持仓数") in result.error


@pytest.mark.parametrize("invalid", [0, -2, 1.5, True, "3"])
def test_next_minute_limit_rejects_invalid_holding_days(scenario, invalid):
    service, _, days, _ = scenario
    strategy = service.strategy_engine.get("test_minute_ping")
    strategy.meta.update(minute_entry="next_minute_limit", minute_position_limit=1)
    strategy.max_hold_days = 1
    result = service.run(_config(days["t1"], days["t3"], overrides={"max_hold_days": invalid}))
    assert "最长持仓" in (result.error or "")


def test_full_minute_holding_window_overflow_is_reported(scenario):
    service, _, days, _ = scenario
    result = service.run(_config(days["t1"], days["t3"], mode="full", overrides={"max_hold_days": 10**9}))
    assert "超出可回测的日期范围" in (result.error or "")


def test_guards(scenario, tmp_path):
    service, panel, days, _ = scenario
    # 信号触发卖出离场口径不支持 (通用校验或分钟分支守卫, 任一拒绝即可)
    result = service.run(_config(days["t1"], days["t3"], exit_fill="signal_next_minute"))
    assert result.error and "分钟" in result.error
    # 无分钟分区 → 明确报错
    empty_service = _make_service(tmp_path, panel, {})
    result = empty_service.run(_config(days["t1"], days["t3"]))
    assert "分钟K" in (result.error or "")


def test_dynamic_minute_replay_requires_the_ordinary_worker_and_keeps_fill_guards(scenario, tmp_path):
    service, _, days, _ = scenario
    service.engine.repo.store = SimpleNamespace(data_dir=tmp_path)
    cfg = _config(days["t1"], days["t3"], price_basis="dynamic")
    assert "独立回测工作进程" in service.run(cfg).error
    cfg.minute_fill = True
    assert "关闭「分钟 K 成交」" in service.run(cfg).error
    cfg.minute_fill = False
    cfg.exit_fill = "signal_next_minute"
    assert "日线成交口径" in service.run(cfg).error


@pytest.fixture()
def dynamic_minute(tmp_path, monkeypatch):
    """两次除权分别落在入场和出场日。前复权输入故意与当日交易价格不同。"""
    days = _trading_days(12)
    entry, exit_day = days[-3:-1]
    symbol = "000001.SZ"
    factor = (pl.when(pl.col("date") >= exit_day).then(4.0)
              .when(pl.col("date") >= entry).then(2.0).otherwise(1.0))
    price = (pl.when(pl.col("date") >= exit_day).then(5.4)
             .when(pl.col("date") >= entry).then(10.6).otherwise(20.0))
    panel = _daily_panel(days, [symbol]).with_columns(
        *[(price * factor / 8).alias(name) for name in dynamic_daily.OHLC],
        price.alias("raw_close"), price.alias("raw_high"), price.alias("raw_low"),
        pl.lit(0.01).alias("turnover_rate"), pl.lit(False).alias("signal_broken_limit_up"),
    )
    quotes = panel.select("symbol", "date", *[price.alias(c) for c in dynamic_daily.PRICE_COLUMNS])
    frames = {entry: _minute_frame(entry, [(symbol, "09:35", 10.60)])}
    service = _make_service(tmp_path, panel, frames)
    engine = service.engine
    repo = engine.repo
    repo.store = SimpleNamespace(data_dir=tmp_path)
    repo.get_backtest_raw_daily = lambda *_: quotes
    repo.get_instruments_asset = lambda *_: pl.DataFrame()
    repo.get_minute_for_backtest = repo.get_minute_by_dates
    repo.get_minute_by_dates = lambda *_: pytest.fail("动态复权不能读图表前复权分钟")
    # 走实际的原始日 K 关联与特征计算，只替换磁盘读取和签名扩展。
    del engine.load_panel_for_backtest
    engine.load_panel = lambda *_, **kw: panel
    engine.data_generation = lambda *_: "stable"

    class Replay:
        extension_reference = SimpleNamespace(model_dump=lambda **_: {"version": "0.1.0a2"})

        def check(self):
            pass

        def continuous_panel(self, frame, *_):
            return frame.with_columns(
                factor.alias(dynamic_daily.REPLAY_SCALE),
                *[(pl.col(f"raw_{c}") * factor).alias(c) for c in dynamic_daily.OHLC],
            )

        def execution_panel(self, frame, scale_col):
            return frame.with_columns(pl.col(dynamic_daily.REPLAY_SCALE).alias(scale_col))

    @contextmanager
    def open_replay(_):
        replay = Replay()
        token = dynamic_daily._REPLAY.set(replay)
        try:
            yield replay
        finally:
            dynamic_daily._REPLAY.reset(token)

    monkeypatch.setattr(dynamic_daily, "open_dynamic_replay", open_replay)
    return service, _config(entry, days[-1], price_basis="dynamic", commission_pct=0,
                            stamp_tax_pct=0, slippage_bps=0, fees_pct=0), frames


@pytest.mark.parametrize("mode", ["position", "full"])
def test_dynamic_minute_uses_today_factor_for_history_and_raw_prices_for_fills(dynamic_minute, mode):
    service, cfg, _ = dynamic_minute
    cfg.mode = mode
    result = service.run(cfg)
    assert not result.error, result.error
    trade, = result.trades
    assert trade["entry_date"] == f"{cfg.start} 09:35"
    assert trade["exit_date"] == str(cfg.start + timedelta(days=1))
    assert trade["entry_price"] == pytest.approx(10.60)
    assert trade["exit_price"] == pytest.approx(5.40)
    assert trade["pnl_pct"] == pytest.approx(5.40 * 2 / 10.60 - 1, abs=1e-5)
    assert result.stats["execution_price_basis"] == "raw_minute_entry_daily_exit"
    assert result.config["price_basis"] == "dynamic"


@pytest.mark.parametrize("mode", ["full", "position"])
def test_tick_costs_use_share_count_after_split(dynamic_minute, mode):
    service, cfg, _ = dynamic_minute
    cfg.mode = mode
    cfg.overrides["execution_costs"] = {"slippage_model": "ticks"}
    result = service.run(cfg)
    assert not result.error, result.error
    trade, = result.trades
    assert (trade["entry_price"], trade["exit_price"]) == (10.61, 5.39)
    assert trade["pnl_amount"] == pytest.approx(.17 * trade["shares"])
    costs = result.stats["execution_costs"]
    assert costs["slippage"] == pytest.approx(.03 * trade["shares"])
    assert costs["gross_pnl"] == pytest.approx(.20 * trade["shares"])


def test_dynamic_minute_rejects_limit_up_on_the_effective_day(dynamic_minute):
    service, cfg, frames = dynamic_minute
    frames[cfg.start] = _minute_frame(cfg.start, [("000001.SZ", "09:35", 11.00)])
    assert "未产生买入信号" in service.run(cfg).error


def test_dynamic_minute_delegates_execution_to_installed_engine(dynamic_minute, monkeypatch):
    from tivelo_backtest import __version__ as engine_version
    from tivelo_backtest.legacy import minute_strategy

    service, cfg, _ = dynamic_minute
    calls = []
    execute = minute_strategy.run_minute_backtest

    def observe(panel, matcher, **options):
        assert options["price_view"] is dynamic_daily.current_replay()
        assert options["minute_prices_are_raw"]
        assert not matcher.minute_fill
        run = execute(panel, matcher, **options)
        calls.append(run)
        return run

    monkeypatch.setattr(minute_strategy, "run_minute_backtest", observe)
    result = service.run_with_evidence(cfg)
    assert not result.error, result.error
    run, = calls
    assert result.trades[0]["entry_price"] == run.simulation.trades[0].entry_price
    assert result.trades[0]["pnl_pct"] == run.simulation.trades[0].pnl_pct
    assert result.evidence["runtime"]["tivelo_backtest"] == engine_version


def test_dynamic_minute_keeps_exchange_price_precision_at_lot_boundary(dynamic_minute):
    service, cfg, _ = dynamic_minute
    cfg.initial_capital = 106_000
    cfg.max_positions = 1
    result = service.run(cfg)
    assert not result.error, result.error
    trade, = result.trades
    assert trade["shares"] == 10_000
    assert trade["entry_value"] == 106_000


def test_dynamic_minute_charges_fees_and_slippage_once_across_split(dynamic_minute):
    service, cfg, _ = dynamic_minute
    cfg.initial_capital = 110_000
    cfg.max_positions = 1
    cfg.commission_pct, cfg.stamp_tax_pct, cfg.slippage_bps = 0.0002, 0.001, 5
    result = service.run(cfg)
    assert not result.error, result.error
    trade, = result.trades
    buy = 10_300 * 10.60 * (1 + 0.0002 + 0.0005)
    sell = 20_600 * 5.40 * (1 - 0.0002 - 0.001 - 0.0005)
    assert trade["entry_value"] == round(buy, 2)
    assert trade["exit_value"] == round(sell, 2)
    assert trade["pnl_pct"] == pytest.approx(sell / buy - 1, abs=1e-6)


def test_dynamic_minute_audits_a_signal_day_even_when_calendar_samples_miss_it(dynamic_minute, monkeypatch):
    from app.backtest.evidence import EvidenceRecorder

    service, cfg, frames = dynamic_minute
    frames[cfg.start] = _minute_frame(cfg.start, [
        ("000001.SZ", "09:34", 10.10), ("000001.SZ", "09:35", 10.60), ("000001.SZ", "09:36", 10.65),
    ])
    monkeypatch.setattr(EvidenceRecorder, "minute_sample_days", staticmethod(lambda days: set()))
    result = service.run_with_evidence(cfg)
    assert not result.error, result.error
    assert result.evidence["data"]["daily_price_basis"] == "dynamic"
    assert "raw_execution_quotes" in result.evidence["data"]["datasets"]
    assert result.evidence["lookahead"]["status"] == "passed"
    assert any(check["compared_values"] > 0 for check in result.evidence["lookahead"]["checks"])


def test_dynamic_minute_rejects_missing_raw_daily_bar(dynamic_minute):
    service, cfg, _ = dynamic_minute
    repo = service.engine.repo
    quotes = repo.get_backtest_raw_daily().filter(pl.col("date") != cfg.start)
    repo.get_backtest_raw_daily = lambda *_: quotes
    assert "原始日 K" in service.run(cfg).error


def test_dynamic_minute_reloads_both_price_inputs_after_generation_change(dynamic_minute, monkeypatch):
    from app.enriched_generation import EnrichedGenerationUnavailableError

    service, cfg, _ = dynamic_minute
    engine = service.engine
    quotes = engine.repo.get_backtest_raw_daily()
    checks = []

    def verify_generation(asset_type, generation):
        checks.append((asset_type, generation))
        if len(checks) == 1:
            # 第一批原价有偏差，重试后必须丢弃。
            raise EnrichedGenerationUnavailableError("publishing")

    def read_quotes(*_):
        return quotes if checks else quotes.with_columns(pl.lit(8.0).alias("raw_open"))

    monkeypatch.setattr(engine, "assert_data_generation", verify_generation)
    monkeypatch.setattr(engine.repo, "get_backtest_raw_daily", read_quotes)
    result = service.run(cfg)
    assert not result.error, result.error
    assert len(checks) == 2
    assert result.trades[0]["exit_price"] == 5.40


def test_adjusted_panel_entry_price_not_double_discounted(tmp_path):
    """复权因子 ≠ 1 时: 入场价不得双重复权, 涨停拒买按原始价口径比对。

    面板 close = raw_close × 0.8 (前复权), 分钟K为复权口径 (get_minute_by_dates
    读取路径已投影):
    - 触发分钟 close (qfq) 直接作为入场价 — 旧实现再乘 0.8, 入场价被压低 f 倍,
      与日线出场价 (qfq) 不再同尺度, 每笔虚增 1/f-1 收益;
    - 涨停比对: minute_qfq / f 还原到原始价后对比 T-1 raw_close 的涨停价 —
      旧实现拿 qfq 价直接比 raw 口径涨停价, f<1 时封板股照常"买入"。
    """
    days = _trading_days(30)
    t1, t2 = days[-4], days[-3]
    f = 0.8
    panel = _daily_panel(days, ["000001.SZ"]).with_columns(
        pl.col("open") * f, pl.col("high") * f, pl.col("low") * f, pl.col("close") * f,
        # raw_close 保留原始价 (enriched: close 前复权 / raw_close 不复权)
    )

    def _prev_qfq(before: date) -> float:
        return panel.filter(
            (pl.col("symbol") == "000001.SZ") & (pl.col("date") < before)
        ).sort("date").get_column("close")[-1]

    def _prev_raw(before: date) -> float:
        return panel.filter(
            (pl.col("symbol") == "000001.SZ") & (pl.col("date") < before)
        ).sort("date").get_column("raw_close")[-1]

    # t2 触发分钟 qfq 收盘 = 涨停价(raw 口径) × f: 还原后恰为涨停 → 拒买
    limit_up_qfq = round(_prev_raw(t2) * 1.10, 3) * f
    frames = {
        t1: _minute_frame(t1, [("000001.SZ", "09:35", round(_prev_qfq(t1) * 1.07, 3))]),
        t2: _minute_frame(t2, [("000001.SZ", "09:35", round(limit_up_qfq, 3))]),
    }
    service = _make_service(tmp_path, panel, frames)
    result = service.run(_config(t1, t2))
    assert not result.error, result.error

    entries = [t for t in result.trades if t["symbol"] == "000001.SZ"]
    assert len(entries) == 1, "涨停日应被拒买, 只剩 t1 一笔入场"
    trade = entries[0]
    expected = round(_prev_qfq(t1) * 1.07, 3)
    assert trade["entry_price"] == pytest.approx(expected, abs=1e-6)
    assert trade["entry_date"][:10] == str(t1)
    execution = result.stats.get("execution", {})
    assert execution.get("buy_limit_up", 0) >= 1


@pytest.mark.parametrize("price_basis", ["qfq", "hfq"])
def test_ex_div_day_limit_up_uses_exchange_reference(tmp_path, price_basis):
    """除权日涨停拒买必须按除权参考价 (与 matrix/pipeline 同口径)。

    事件: T 日除权 (f 0.64→0.80, ex_factor 1.25), 之后另有一次事件未入窗。
    T-1 raw 10.00 / qfq 6.40; T raw 8.80 / qfq 7.04。
    交易所参考价 = 10 × 0.64/0.80 = 8.00 → 涨停价 8.80, 触发分钟 raw 8.80
    恰封板 → 拒买。旧口径直接拿 T-1 raw 10 当参考 → 涨停价 11.00,
    8.80 未及 → 除权日封板股照常"买入" (拒买漏检)。T+1 正常触发作对照。
    """
    days = _trading_days(12)
    t_ex, t_next, t_exit = days[-3], days[-2], days[-1]
    f_prev, f_today = 0.64, 0.8
    # T 前所有日 raw 10.00/qfq 6.40; T 除权 raw 8.80/qfq 7.04; 其后 f 保持 0.80
    raw_map = {d: (8.80 if d == t_ex else (9.30 if d == t_next else (9.20 if d == t_exit else 10.0))) for d in days}

    def _f(d: date) -> float:
        return f_today if d >= t_ex else f_prev

    # OHLC 全列按当日复权比例折算到 qfq 口径 (raw_close 保留原始价) — 只折
    # close 会造成 close < low 的无效单元格, 矩阵 present 判定会丢弃该格。
    rows = []
    for day in days:
        raw = raw_map[day]
        f = _f(day)
        rows.append({
            "symbol": "000001.SZ", "date": day,
            "open": round((raw - 0.05) * f, 3), "high": round((raw + 0.08) * f, 3),
            "low": round((raw - 0.11) * f, 3), "close": round(raw * f, 3),
            "raw_close": raw, "volume": 3e7, "amount": raw * 3e7,
            "name": "股票0", "total_shares": 5e8, "float_shares": 4e8,
            "signal_limit_up": False, "signal_limit_down": False,
        })
    panel = pl.DataFrame(rows).sort(["symbol", "date"])

    # T (除权日): 分钟 qfq 7.04 > prev 6.40 × 1.05 → 命中, 但 raw 8.80 恰为
    # 涨停价 (参考价 8.00 × 1.1) → 拒买。
    # T+1: 分钟 qfq 7.45 > prev 7.04 × 1.05 → 命中, raw 9.3125 < 涨停价 9.68 → 成交
    frames = {
        t_ex: _minute_frame(t_ex, [("000001.SZ", "09:35", round(8.80 * f_today, 3))]),
        t_next: _minute_frame(t_next, [("000001.SZ", "09:35", 7.45)]),
    }
    service = _make_service(tmp_path, panel, frames)
    # 终点延到 t_exit: t_next 的建仓需要后续交易日离场 (末日无出场机会不建仓)
    if price_basis == "hfq":
        from tivelo_backtest.research.matrix import LEGACY_PRICE_SCALE

        # 把合成前复权价 / 前复权分钟回放夹具投影到对应的后复权日线 / 原始分钟。
        factor = pl.when(pl.col("date") >= t_ex).then(1.25).otherwise(1.0)
        panel = panel.with_columns(
            pl.col("open", "high", "low", "close") / f_prev,
            factor.alias(LEGACY_PRICE_SCALE),
        )
        raw_minutes = {
            day: frame.with_columns(pl.col("open", "high", "low", "close", "amount") / f_today)
            for day, frame in frames.items()
        }
        service = _make_service(tmp_path, panel, raw_minutes)
        repo = service.engine.repo
        repo.get_minute_for_backtest = repo.get_minute_by_dates
    result = service.run(_config(t_ex, t_exit, price_basis=price_basis))
    assert not result.error, result.error

    entries = [t for t in result.trades if t["symbol"] == "000001.SZ"]
    assert len(entries) == 1, "除权日封板分钟应被拒买, 只剩 T+1 一笔"
    assert entries[0]["entry_date"][:10] == str(t_next)
    if price_basis == "hfq":
        assert entries[0]["entry_price"] == pytest.approx(7.45 / f_today, abs=0.01)
    execution = result.stats.get("execution", {})
    assert execution.get("buy_limit_up", 0) >= 1


@pytest.mark.parametrize("mode", ["position", "full"])
def test_etf_minute_same_account_lag_and_raw_minute_clocks(tmp_path, mode):
    days = _trading_days(8)
    day, tomorrow = days[-2:]
    gold, normal = "518880.SH", "159919.SZ"
    panel = _daily_panel(days, [gold, normal])
    bars = {
        day: _minute_frame(
            day,
            [
                (s, hm, px)
                for s, base in [(gold, 10.7), (normal, 14.95)]
                for hm, px in [
                    ("09:40", base),
                    ("09:41", base + 0.01),
                    ("14:50", base),
                    ("14:51", base - 0.01),
                ]
            ],
        ),
        tomorrow: _minute_frame(tomorrow, [(normal, "09:30", 14.12)]),
    }
    service = _make_service(tmp_path, panel, bars)
    strategy = service.strategy_engine.get("test_minute_ping")
    strategy.meta["asset_types"] = ["etf"]
    repo = service.engine.repo
    read = repo.get_minute_by_dates

    def etf_only(symbols, dates, asset_type):
        assert asset_type == "etf"
        return read(symbols, dates, asset_type)

    repo.get_minute_by_dates = etf_only
    repo.get_minute_for_backtest = etf_only
    result = service.run(
        _config(
            day,
            tomorrow,
            asset_type="etf",
            mode=mode,
            slippage_bps=0,
            commission_pct=0.0002,
            stamp_tax_pct=0.001,
        )
    )
    assert not result.error, result.error
    assert result.config["stamp_tax_pct"] == 0
    assert result.stats["same_day_trades"] == 1
    assert len(result.trades) == 2
    by_symbol = {r["symbol"]: r for r in result.trades}
    t = by_symbol[gold]
    assert t["entry_date"] == f"{day} 09:41"
    assert t["entry_signal_time"] == "09:40"
    assert t["exit_date"] == f"{day} 14:51"
    assert t["duration"] == 0
    assert t["exit_reason"] == "etf_timed"
    assert t["entry_price"] == 10.7 and t["exit_price"] == 10.68
    assert t["pnl_amount"] == pytest.approx(
        t["shares"] * ((10.68 - 10.7) - 0.0002 * (10.7 + 10.68)), abs=0.01
    )
    assert by_symbol[normal]["exit_date"] == f"{tomorrow} 09:30"
    assert by_symbol[normal]["duration"] == 1
    if mode == "position":
        assert result.equity_curve[-1]["value"] == pytest.approx(
            1e6 + sum(t["pnl_amount"] for t in result.trades), abs=0.01
        )
    from app.backtest.evidence import audit_trade_timing

    assert audit_trade_timing(result.trades, result.config, "minute_filter")["status"] == "passed"

    # 即使成交记录伪造了 T+0 标记，仍须按买入日规则复核。
    forged = dict(
        by_symbol[normal],
        sell_lag_sessions=0,
        exit_date=f"{day} 14:51",
        exit_fills=[{"date":str(day),"time":"14:51"}],
        exit_fill_time="14:51",
        exit_signal_date=str(day),
        exit_signal_time="14:50",
        duration=0,
    )
    assert audit_trade_timing([forged], result.config, "minute_filter")["status"] == "failed"


def test_etf_minute_quantity_rounds_buy_slippage_up_before_sizing():
    from decimal import Decimal

    from app.backtest.etf_minute import _buy_quantity

    assert _buy_quantity(Decimal("100000"), 0.915, 5, 0.0002) == 109100


def _etf_run(tmp_path, bars, *, symbol="518880.SH", next_bars=None, overrides=None, first_day=date(2026, 7, 1), signal_fields=(), **kwargs):
    days = _trading_days(8, first_day)
    day, tomorrow = days[-2:]
    panel = _daily_panel(days, [symbol]).with_columns(
        pl.lit(10.0).alias("close"), pl.lit(10.0).alias("raw_close")
    )

    def frame(d, values):
        return _minute_frame(d, [(symbol, hm, price) for hm, price, vol in values]).with_columns(
            pl.Series("volume", [vol for hm, price, vol in values], dtype=pl.Float64),
            pl.col("close").alias("open"),
        )

    minutes = {day: frame(day, bars)}
    if next_bars:
        minutes[tomorrow] = frame(tomorrow, next_bars)
    service = _make_service(tmp_path, panel, minutes)
    service.engine.repo.store = SimpleNamespace(data_dir=tmp_path)
    s = service.strategy_engine.get("test_minute_ping")
    s.meta["asset_types"] = ["etf"]
    # 同一标的可在平仓后再次触发。提前返回当日多条信号，检验撮合按时间排序。
    s.filter_minute_history_fn = lambda df, params, daily: df.filter(
        pl.col("datetime").dt.minute().is_in([35, 45])
    ).select("symbol", "close", pl.col("datetime").alias("last_datetime"), *signal_fields)
    return service.run(
        _config(
            day,
            tomorrow if next_bars else day,
            asset_type="etf",
            overrides={"max_hold_days": 1, **(overrides or {})},
            slippage_bps=kwargs.pop("slippage_bps", 0),
            **kwargs,
        )
    )


@pytest.mark.parametrize(
    "model,buy,sell,slip",
    [("rounded", 10.007, 9.995, 1.2), ("bps", 10.001, 10.001, 1), ("ticks", 10.003, 9.999, 0.4)],
)
def test_etf_costs_reconcile_single_lot(tmp_path, model, buy, sell, slip):
    result = _etf_run(
        tmp_path,
        [("09:35", 10, 100), ("09:36", 10.001, 100), ("14:51", 10.001, 100)],
        overrides={"etf_orders": {"slippage_model": model, "slippage_ticks": 2}},
        max_positions=1, initial_capital=1100, slippage_bps=5, commission_pct=0.0002,
    )
    assert not result.error, result.error
    (t,) = result.trades
    assert (t["entry_price"], t["exit_price"]) == pytest.approx((buy, sell))
    assert t["entry_fills"][0]["reference_price"] == t["exit_fills"][0]["reference_price"] == 10.001
    assert t["pnl_amount"] == pytest.approx(-slip - 0.4)
    costs = result.stats["etf_costs"]
    assert costs["net_pnl"] == pytest.approx(result.equity_curve[-1]["cash"] - 1100)
    assert costs["gross_pnl"] == costs["intraday_pnl"] == costs["overnight_pnl"] == 0
    assert costs["commission"] == 0.4 and costs["slippage"] == slip
    assert costs["effective_slippage_bps"] == pytest.approx(10000 * slip / 2000.2)


def test_etf_proportional_slippage_reserves_cash_and_marks_open_lots(tmp_path):
    result = _etf_run(
        tmp_path, [("09:35", 10, 100), ("09:36", 10, 100)],
        max_positions=1, initial_capital=2001, slippage_bps=5, commission_pct=0.0002,
        overrides={"etf_orders": {"slippage_model": "bps"}},
    )
    assert not result.error, result.error
    assert not result.trades and result.stats["pending_shares"] == 100
    assert result.equity_curve[-1]["cash"] == 1000.3
    assert result.stats["etf_costs"]["net_pnl"] == -0.7
    assert result.stats["etf_costs"]["slippage"] == 0.5
    assert result.stats["etf_costs"]["commission"] == 0.2


@pytest.mark.parametrize("model", ["bps", "ticks"])
def test_etf_slippage_respects_both_limit_prices_and_partial_fills(tmp_path, model):
    options = {
        "buy": {"price": 10.001}, "sell": {"price": 9.999}, "slippage_model": model,
        "slippage_ticks": 5, "queue": "estimate", "participation_pct": 10,
    }
    result = _etf_run(
        tmp_path,
        [("09:35", 10, 100), ("09:36", 10, 10), ("09:37", 10, 10),
         ("14:50", 10, 100), ("14:51", 10, 10)],
        overrides={"etf_orders": options}, slippage_bps=5,
        max_positions=1, initial_capital=2100, commission_pct=0,
    )
    assert not result.error, result.error
    (lot,) = result.stats["etf_open_positions"]
    assert lot["remaining_shares"] == 100 and not result.trades
    assert [f["slippage"] for f in lot["entry_fills"] + lot["exit_fills"]] == [0.1] * 3
    assert result.stats["etf_costs"]["net_pnl"] == -0.3
    assert result.stats["etf_costs"]["slippage"] == 0.3


@pytest.mark.parametrize("mode", ["full", "position"])
def test_etf_t1_timed_exit_observes_unlock_and_next_print(tmp_path, mode):
    result = _etf_run(
        tmp_path, [("09:35", 10, 100), ("09:36", 10, 100), ("10:31", 9.9, 100)],
        symbol="510300.SH", mode=mode, max_positions=1, initial_capital=10000, commission_pct=0,
        overrides={"etf_orders": {"t1_exit_time": "10:30"}, "etf_exit_time": "10:00"},
        next_bars=[("09:30", 9.95, 100), ("10:30", 10, 100), ("10:31", 10, 0), ("10:32", 10.1, 100)],
    )
    assert not result.error, result.error
    (trade,) = result.trades
    assert trade["duration"] == 1
    assert trade["exit_signal_time"] == "10:30" and trade["exit_fill_time"] == "10:32"
    if mode == "position":
        costs = result.stats["etf_costs"]
        assert costs["gross_pnl"] == 100 and costs["overnight_pnl"] == -50
        assert costs["intraday_pnl"] == 150 and costs["net_pnl"] == 100
    else:
        assert "etf_costs" not in result.stats


@pytest.mark.parametrize("options", [
    {"slippage_model": "unknown"}, {"slippage_ticks": -1}, {"slippage_ticks": 1.5},
    {"t1_exit_time": "11:31"}, {"t1_exit_time": "12:10"}, {"t1_exit_time": "14:56"},
])
def test_etf_rejects_invalid_slippage_or_t1_clock(tmp_path, options):
    result = _etf_run(tmp_path, [("09:35", 10, 100)], overrides={"etf_orders": options})
    assert result.error


def test_etf_historical_unlock_changes_only_on_effective_day(tmp_path):
    # 首个信号日 2015-01-16 仍是 T+1，下一交易日 2015-01-19 起才可日内回转。
    bars=[("09:35", 10, 100), ("09:36", 10, 100), ("14:51", 10.15, 100)]
    result=_etf_run(tmp_path, bars, symbol="159920.SZ", first_day=date(2015,1,8),
                    next_bars=[("09:31", 10.02, 100),*bars])
    assert not result.error, result.error
    assert [(t["entry_date"], t["exit_date"], t["sell_lag_sessions"]) for t in result.trades]==[
        ("2015-01-16 09:36", "2015-01-19 09:31", 1),
        ("2015-01-19 09:36", "2015-01-19 14:51", 0),
    ]


def test_etf_full_daily_curve_marks_overnight_at_actual_close(tmp_path):
    result=_etf_run(tmp_path, [("09:35", 10, 100), ("09:36", 9.5, 100)], symbol="510300.SH",
                    next_bars=[("09:31", 9.6, 100)], commission_pct=0, mode="full")
    assert not result.error, result.error
    assert [row["value"] for row in result.equity_curve] == [round(10 / 9.5, 4), round(9.6 / 9.5, 4)]


def test_etf_missing_print_and_limit_down_do_not_fabricate_exits(tmp_path):
    result = _etf_run(
        tmp_path,
        [
            ("09:35", 10, 100),
            ("09:36", 10, 0),
            ("09:37", 10.001, 100),
            ("14:50", 10, 100),
            ("14:51", 9, 100),
            ("14:52", 9.1, 0),
        ],
        next_bars=[("09:30", 9.101, 100)],
    )
    assert not result.error
    (trade,) = result.trades
    assert trade["entry_fill_time"] == "09:37"
    assert trade["exit_fill_time"] == "09:30" and trade["duration"] == 1
    assert trade["exit_price"] == 9.101 and trade["blocked_exit_days"] == 1
    assert result.stats["execution"]["sell_limit_down"] == 1


def test_etf_intraday_risk_triggers_and_reentry_are_chronological(tmp_path):
    result = _etf_run(
        tmp_path,
        [
            ("09:35", 10, 100),
            ("09:36", 10.001, 100),
            ("09:37", 10.4, 100),
            ("09:38", 10.25, 100),
            ("09:45", 10, 100),
            ("09:46", 10.02, 100),
            ("09:47", 9.7, 100),
            ("09:48", 9.8, 100),
        ],
        overrides={"take_profit": 0.02, "stop_loss": -0.02},
        max_positions=1,
    )
    assert not result.error
    assert [
        (t["exit_reason"], t["exit_signal_time"], t["exit_fill_time"]) for t in result.trades
    ] == [("take_profit", "09:37", "09:38"), ("stop_loss", "09:47", "09:48")]
    assert [t["entry_price"] for t in result.trades] == [10.001, 10.02]
    assert result.stats["same_day_trades"] == 2


@pytest.mark.parametrize("mode", ["position", "full"])
def test_etf_t1_stop_loss_never_sells_new_lot_or_fakes_terminal_fill(tmp_path, mode):
    result = _etf_run(
        tmp_path,
        [
            ("09:35", 10, 100),
            ("09:36", 10, 100),
            ("09:37", 9.5, 100),
            ("09:38", 9.4, 100),
            ("14:51", 9.2, 100),
        ],
        symbol="510300.SH",
        mode=mode,
        overrides={"stop_loss": -0.02},
    )
    assert not result.error and not result.trades
    assert result.stats["pending_exit_positions"] == 1
    assert result.stats["terminal_settlement_count"] == 0


def test_etf_full_obeys_fallback_horizon_when_timed_exit_disabled(tmp_path):
    result = _etf_run(
        tmp_path,
        [("09:35", 10, 100), ("09:36", 10, 100), ("14:51", 10.5, 100)],
        next_bars=[("09:31", 10.012, 100), ("14:51", 10.22, 100)],
        overrides={"etf_exit_time": None, "max_hold_days": None},
        mode="full",
        holding_days=5,
    )
    assert not result.error and not result.trades
    assert result.strategy_info["max_hold_days"] == 5
    assert result.stats["pending_exit_positions"] == 1


def test_etf_clock_can_be_disabled_for_overnight_positions(tmp_path):
    result = _etf_run(
        tmp_path,
        [("09:35", 10, 100), ("09:36", 10, 100), ("14:51", 10.5, 100)],
        next_bars=[("09:31", 10.012, 100)],
        overrides={"etf_exit_time": None},
    )
    assert not result.error
    assert result.trades[0]["duration"] == 1 and result.trades[0]["exit_price"] == 10.012


@pytest.mark.parametrize(
    ("symbol", "price", "fills"),
    [
        ("518880.SH", 11.0, 0),
        ("518880.SH", 10.999, 1),
        ("588000.SH", 11.0, 1),
        ("588000.SH", 12.0, 0),
    ],
)
def test_etf_limit_check_uses_trade_day_and_thousandth_at_fill(tmp_path, symbol, price, fills):
    result = _etf_run(
        tmp_path,
        [("09:35", 10, 100), ("09:36", price, 100), ("14:51", 10.1, 100)],
        next_bars=[("09:31", 10.15, 100)],
        symbol=symbol,
    )
    assert not result.error
    assert len(result.trades) == fills
    if not fills:
        assert result.stats["execution"]["buy_limit_up"] == 1


def test_etf_rejects_invalid_clock_and_no_later_minute(tmp_path):
    bars = [("09:35", 10, 100)]
    assert "连续竞价" in _etf_run(tmp_path, bars, overrides={"etf_exit_time": "12:30"}).error
    result = _etf_run(tmp_path, bars)
    assert not result.error and not result.trades
    assert result.stats["execution"]["buy_no_later_minute"] == 1


def test_etf_coverage_uses_etf_only_and_respects_strategy_declaration(scenario):
    from app.backtest.strategy import validate_minute_backtest_coverage

    service, _, days, _ = scenario
    s = service.strategy_engine.get("test_minute_ping")
    repo = service.engine.repo
    with pytest.raises(ValueError, match="未声明"):
        validate_minute_backtest_coverage(s, repo, days["t1"], "etf")
    s.meta["asset_types"] = ["etf"]
    repo.list_minute_dates = lambda start, end, asset: (
        [days["t2"]] if asset == "etf" else [days["t1"]]
    )
    with pytest.raises(ValueError, match="ETF 分钟K"):
        validate_minute_backtest_coverage(s, repo, days["t1"], "etf")
    validate_minute_backtest_coverage(s, repo, days["t2"], "etf")


def test_etf_limit_waits_for_later_touch_and_respects_sell_price(tmp_path):
    opts = {"buy": {"ticks": -30}, "sell": {"price": 10.03}}
    result = _etf_run(
        tmp_path,
        [
            ("09:35", 10, 100),
            ("09:36", 10, 100),
            ("09:37", 9.99, 100),
            ("14:50", 10, 100),
            ("14:51", 10, 100),
            ("14:52", 10.02, 100),
        ],
        overrides={"etf_orders": opts},
        max_positions=1,
        initial_capital=11000,
    )
    assert not result.error, result.error
    (trade,) = result.trades
    assert trade["entry_fill_time"] == "09:37" and trade["entry_price"] == pytest.approx(9.97)
    assert trade["exit_fill_time"] == "14:52" and trade["exit_price"] == pytest.approx(10.03)


@pytest.mark.parametrize("mode", ["position", "full"])
def test_etf_queue_partial_fills_audit_and_no_double_charge(tmp_path, mode):
    from app.backtest.evidence import audit_trade_timing

    opts = {
        "buy": {"price": 9.98},
        "sell": {"price": 10.01},
        "queue": "estimate",
        "ahead_lots": 1,
        "participation_pct": 10,
    }
    result = _etf_run(
        tmp_path,
        [
            ("09:35", 10, 10),
            ("09:36", 10, 10),
            ("09:37", 10, 20),
            ("09:38", 10, 20),
            ("14:50", 10, 100),
            ("14:51", 10, 20),
            ("14:52", 10, 30),
        ],
        overrides={"etf_orders": opts},
        max_positions=1,
        initial_capital=3000,
        commission_pct=0.0002,
        mode=mode,
    )
    assert not result.error, result.error
    (trade,) = result.trades
    assert [x["shares"] for x in trade["entry_fills"]] == [200, 100]
    assert [x["shares"] for x in trade["exit_fills"]] == [100, 200]
    assert trade["entry_fill_time"] == "09:37" and trade["exit_fill_time"] == "14:52"
    assert trade["pnl_amount"] == pytest.approx(7.8)
    assert result.stats["execution"]["queue_wait_minutes"] == 1
    assert audit_trade_timing([trade], result.config, "minute_filter")["status"] == "passed"
    if mode == "position":
        assert result.equity_curve[-1]["cash"] == pytest.approx(3007.8)
    trade["exit_fills"][0]["price"] = 10
    assert audit_trade_timing([trade], result.config, "minute_filter")["status"] == "failed"


def test_etf_queue_strictly_uses_visible_snapshot(tmp_path):
    day = _trading_days(8)[-2]
    path = tmp_path / "ext_data/etf_depth5/timeseries" / f"date={day}" / "part.parquet"
    path.parent.mkdir(parents=True)
    df = pl.DataFrame(
        {
            "symbol": ["518880.SH"] * 2,
            "datetime": [f"{day} 09:34:54", f"{day} 09:35:01"],
            "bid1": [9.98] * 2,
            "bid_volume1": [3, 1],
            "ask1": [10.0] * 2,
            "ask_volume1": [50, 50],
        }
    )
    df.write_parquet(path)
    opts = {"buy": {"price": 9.98}, "queue": "depth", "participation_pct": 100}
    bars = [("09:35", 10, 10), ("09:36", 10, 3), ("09:37", 10, 2), ("14:51", 10.1, 100)]
    result = _etf_run(
        tmp_path, bars, overrides={"etf_orders": opts}, max_positions=1, initial_capital=1100
    )
    assert not result.error, result.error
    (t,) = result.trades
    assert t["entry_fill_time"] == "09:37" and t["entry_fills"][0]["queue_ahead"] == 300
    from app.backtest.evidence import audit_trade_timing

    assert audit_trade_timing([t], result.config, "minute_filter")["status"] == "passed"
    t["entry_fills"][0]["depth_at"] = f"{day}T09:35:01"
    assert audit_trade_timing([t], result.config, "minute_filter")["status"] == "failed"
    df.tail(1).write_parquet(path)
    assert "五档" in _etf_run(tmp_path, bars, overrides={"etf_orders": opts}).error


def test_etf_position_policy_uses_prior_daily_returns_and_budget(tmp_path, monkeypatch):
    from app.backtest import position_policies
    from app.backtest.position_sizing import PositionSizingResult

    seen = []

    def compute(ctx):
        seen.append(ctx)
        return PositionSizingResult(weights=[1], budget_scale=ctx.params["fraction"])

    monkeypatch.setattr(
        position_policies, "get_policy", lambda *_: SimpleNamespace(compute=compute, params=[])
    )
    result = _etf_run(
        tmp_path,
        [("09:35", 10, 100), ("09:36", 10, 100), ("14:51", 10.01, 100)],
        max_positions=1,
        initial_capital=10000,
        commission_pct=0,
        position_sizing="policy",
        position_policy="up_half",
        position_policy_params={"fraction": 0.5},
    )
    assert not result.error, result.error
    assert result.trades[0]["shares"] == 500
    (ctx,) = seen
    assert ctx.portfolio.cash == 10000 and ctx.recent_returns["518880.SH"] == [0] * 5
    assert not result.stats["execution"].get("position_policy_fallback")


def test_etf_limit_unfilled_expires_and_rejects_off_tick_price(tmp_path):
    bars = [("09:35", 10, 100), ("09:36", 10, 100), ("14:51", 10, 100)]
    r = _etf_run(tmp_path, bars, overrides={"etf_orders": {"buy": {"price": 9.4}}})
    assert not r.error and not r.trades and r.stats["execution"]["buy_limit_expired"] == 1
    assert (
        "0.001"
        in _etf_run(tmp_path, bars, overrides={"etf_orders": {"buy": {"price": 9.9999}}}).error
    )


def test_etf_cash_and_split_adjust_ex_date_sale_without_spending_receivable(tmp_path):
    day, tomorrow = _trading_days(8)[-2:]
    path = tmp_path / "ext_data/etf_actions/part.parquet"
    path.parent.mkdir(parents=True)
    pl.DataFrame(
        [
            dict(
                symbol="510300.SH",
                record_date=day,
                ex_date=tomorrow,
                payment_date=tomorrow + timedelta(days=3),
                dividend=0.2,
                quantity_ratio=2,
            )
        ]
    ).write_parquet(path)
    result = _etf_run(
        tmp_path,
        [("09:35", 10, 100), ("09:36", 10, 100)],
        symbol="510300.SH",
        next_bars=[("09:31", 4.90, 100)],
        max_positions=1,
        initial_capital=10000,
        commission_pct=0,
    )
    assert not result.error, result.error
    (trade,) = result.trades
    assert (trade["shares"], trade["exit_shares"]) == (1000, 2000)
    assert trade["dividend_amount"] == 200 and trade["pnl_amount"] == 0
    assert result.stats["dividend_receivable"] == 200
    assert result.stats["etf_costs"]["overnight_pnl"] == 0
    assert result.stats["etf_costs"]["gross_pnl"] == 0
    assert result.equity_curve[-1]["value"] == 10000
    assert result.equity_curve[-1]["cash"] == 9800


def test_etf_both_limits_can_be_supplied_by_the_signal(tmp_path):
    opts = {"buy": {"signal": True}, "sell": {"signal": True}}
    fields = (pl.lit(9.98).alias("limit_price"), pl.lit(10.1).alias("sell_limit_price"))
    bars = [("09:35", 10, 20), ("09:36", 10, 20), ("14:51", 10.05, 10), ("14:52", 10.1, 10)]
    result = _etf_run(tmp_path, bars, overrides={"etf_orders": opts}, signal_fields=fields)
    assert not result.error, result.error
    (trade,) = result.trades
    assert trade["entry_limit_price"] == 9.98 and trade["exit_limit_price"] == 10.1
    assert trade["exit_fill_time"] == "14:52"
    assert (
        "sell_limit_price"
        in _etf_run(tmp_path, bars, overrides={"etf_orders": opts}, signal_fields=fields[:1]).error
    )


def test_etf_public_cash_payment_does_not_require_still_holding(tmp_path, monkeypatch):
    from app.services import etf_distributions, etf_sync

    monkeypatch.setenv("TSP_ETF_AUTHORIZED_SOURCES", "eastmoney")
    etf_sync.configure(tmp_path, etf_sync.Config(allow_network=True, actions_source="eastmoney"))
    day, tomorrow = _trading_days(8)[-2:]
    html = f"""每10份分红 拆分折算日
<tr><td>2026</td><td>{day}</td><td>{tomorrow}</td><td>每10份派现金0.330元</td><td>{tomorrow}</td></tr>"""
    monkeypatch.setattr(
        etf_distributions,
        "fund_history",
        lambda symbol: list(etf_distributions.parse_fund_history(html)),
    )
    result = _etf_run(
        tmp_path,
        [("09:35", 10, 100), ("09:36", 10, 100)],
        symbol="510300.SH",
        next_bars=[("09:31", 9.967, 100)],
        max_positions=1,
        initial_capital=10000,
        commission_pct=0,
        overrides={"etf_orders": {"public_actions": True}},
        symbols=["510300.SH"],
    )
    assert not result.error, result.error
    assert result.stats["dividend_receivable"] == 0 and result.stats["dividend_paid"] == 33
    assert result.equity_curve[-1]["cash"] == 10000
    assert result.trades[0]["pnl_amount"] == 0
    assert not (tmp_path / "ext_data").exists()


def test_etf_depth_only_required_when_placing_a_limit_order(tmp_path):
    day = _trading_days(8)[-2]
    file = tmp_path / "ext_data/etf_depth5/timeseries" / f"date={day}" / "part.parquet"
    file.parent.mkdir(parents=True)
    pl.DataFrame(
        [
            dict(
                symbol="510300.SH",
                datetime=f"{day} 09:34:51",
                bid1=9.999,
                bid_volume1=5,
                ask1=10.0,
                ask_volume1=15,
            )
        ]
    ).write_parquet(file)
    result = _etf_run(
        tmp_path,
        [("09:35", 10, 100), ("09:36", 10, 100)],
        symbol="510300.SH",
        next_bars=[("09:31", 10, 100)],
        max_positions=1,
        initial_capital=10000,
        commission_pct=0,
        overrides={"etf_orders": {"queue": "depth", "buy": {"ticks": 0}}},
    )
    assert not result.error, result.error
    assert result.trades[0]["exit_fill_time"] == "09:31"


def test_etf_fractional_split_requires_actual_residual_policy(tmp_path):
    day, tomorrow = _trading_days(8)[-2:]
    path = tmp_path / "ext_data/etf_actions/part.parquet"
    path.parent.mkdir(parents=True)
    pl.DataFrame(
        [dict(symbol="510300.SH", record_date=day, ex_date=tomorrow, quantity_ratio=1.0005)]
    ).write_parquet(path)
    result = _etf_run(
        tmp_path,
        [("09:35", 10, 100), ("09:36", 10, 100)],
        symbol="510300.SH",
        next_bars=[("09:31", 10, 100)],
        max_positions=1,
        initial_capital=10000,
        commission_pct=0,
    )
    assert "非整数份额" in result.error


def test_etf_reports_partial_exit_without_claiming_a_completed_trade(tmp_path):
    result = _etf_run(
        tmp_path,
        [("09:35", 10, 100), ("09:36", 10, 100), ("14:50", 10, 10), ("14:51", 10, 20)],
        initial_capital=10000,
        max_positions=1,
        commission_pct=0,
        overrides={
            "etf_orders": {"sell": {"ticks": 0}, "queue": "estimate", "participation_pct": 10}
        },
    )
    assert not result.error, result.error
    assert not result.trades and result.stats["pending_shares"] == 800
    (lot,) = result.stats["etf_open_positions"]
    assert lot["entry_fills"][0]["shares"] == 1000
    assert lot["exit_fills"][0]["shares"] == 200
    assert lot["remaining_shares"] == 800 and lot["last_sell_limit"] == 10
    assert result.equity_curve[-1]["cash"] == 2000 and result.equity_curve[-1]["value"] == 10000


def test_etf_public_split_without_a_confirmed_ex_date_cannot_be_ignored(tmp_path, monkeypatch):
    from app.services import etf_distributions, etf_sync

    monkeypatch.setenv("TSP_ETF_AUTHORIZED_SOURCES", "eastmoney")
    etf_sync.configure(tmp_path, etf_sync.Config(allow_network=True, actions_source="eastmoney"))
    day, _ = _trading_days(8)[-2:]
    s = "510300.SH"
    monkeypatch.setattr(
        etf_distributions,
        "fund_history",
        lambda symbol: [dict(record_date=day, quantity_ratio="2.0000")],
    )
    result = _etf_run(
        tmp_path,
        [("09:35", 10, 100), ("09:36", 10, 100)],
        symbol=s,
        symbols=[s],
        next_bars=[("09:31", 5, 100)],
        overrides={"etf_orders": {"public_actions": True}},
    )
    assert "缺少可核实" in result.error


def test_etf_split_while_suspended_changes_units_once_and_delays_sale(tmp_path):
    sym = "510210.SH"
    days = _trading_days(10)
    first, halt, resume = days[-3:]
    path = tmp_path / "ext_data/etf_actions/part.parquet"
    path.parent.mkdir(parents=True)
    pl.DataFrame(
        [dict(symbol=sym, record_date=first, ex_date=halt, quantity_ratio=5)]
    ).write_parquet(path)
    panel = (
        _daily_panel(days, [sym])
        .filter(pl.col("date") != halt)
        .with_columns(
            pl.lit(2.0).alias("close"),
            pl.when(pl.col("date") == resume).then(2.0).otherwise(10.0).alias("raw_close"),
        )
    )
    frames = {
        first: _minute_frame(first, [(sym, "09:35", 10.0), (sym, "09:36", 10.0)]),
        halt: _minute_frame(halt, [(sym, "09:35", 10.0)]).with_columns(pl.lit(0.0).alias("volume")),
        resume: _minute_frame(resume, [(sym, "09:30", 2.0)]),
    }
    for d in frames:
        frames[d] = frames[d].with_columns(pl.col("close").alias("open"))
    service = _make_service(tmp_path, panel, frames)
    repo = service.engine.repo
    repo.store = SimpleNamespace(data_dir=tmp_path)
    repo.get_minute_for_backtest = repo.get_minute_by_dates
    s = service.strategy_engine.get("test_minute_ping")
    s.meta["asset_types"] = ["etf"]
    s.filter_minute_history_fn = lambda df, params, daily: df.filter(
        (pl.col("datetime").dt.minute() == 35) & (pl.col("volume") > 0)
    ).select("symbol", "close", pl.col("datetime").alias("last_datetime"))
    result = service.run(
        _config(
            first,
            resume,
            asset_type="etf",
            max_positions=1,
            initial_capital=10000,
            slippage_bps=0,
            commission_pct=0,
        )
    )
    assert not result.error, result.error
    (t,) = result.trades
    assert (t["shares"], t["exit_shares"], t["exit_date"]) == (1000, 5000, f"{resume} 09:30")
    assert [p["value"] for p in result.equity_curve] == [10000] * 3
    assert result.stats["etf_costs"]["overnight_missing"] == 1
    assert result.stats["etf_costs"]["overnight_pnl"] is None
    assert result.stats["etf_costs"]["intraday_pnl"] is None
    assert result.stats["etf_actions"][0]["ex_date"] == str(halt)


@pytest.mark.parametrize(
    ("policy", "ratio", "expected"),
    [
        ("ceil", "0.49719902", 150),
        ("floor", "0.49719902", 149),
        ("half_up", "0.49719902", 149),
        ("half_up", "1.005", 302),
        ("floor", "1.005", 301),
        ("ceil", "0.999", 300),
    ],
)
def test_etf_rounding_is_per_holder_and_odd_lot_can_exit(tmp_path, policy, ratio, expected):
    day, tomorrow = _trading_days(8)[-2:]
    path = tmp_path / "ext_data/etf_actions/part.parquet"
    path.parent.mkdir(parents=True)
    pl.DataFrame(
        [
            dict(
                symbol="510300.SH",
                record_date=day,
                ex_date=tomorrow,
                quantity_ratio=ratio,
                fraction_policy=policy,
            )
        ]
    ).write_parquet(path)
    new_price = round(10 / float(ratio), 3)
    result = _etf_run(
        tmp_path,
        [("09:35", 10, 100), ("09:36", 10, 1), ("09:37", 10, 2)],
        symbol="510300.SH",
        next_bars=[("09:31", new_price, 100)],
        max_positions=1,
        initial_capital=3000,
        commission_pct=0,
        overrides={
            "etf_orders": {"buy": {"ticks": 0}, "queue": "estimate", "participation_pct": 100}
        },
    )
    assert not result.error, result.error
    (trade,) = result.trades
    assert [r["shares"] for r in trade["entry_fills"]] == [100, 200]
    assert trade["shares"] == 300 and trade["exit_shares"] == expected
    assert trade["pnl_amount"] == pytest.approx(expected * new_price - 3000, abs=0.001)
    assert result.stats["etf_actions"][0]["fraction_policy"] == policy
    assert result.equity_curve[-1]["cash"] == pytest.approx(new_price * expected)


@pytest.mark.parametrize("later,limit", [(10, 0), (99, 1)])
def test_etf_later_score_or_rank_cannot_change_closed_trade(tmp_path, later, limit):
    bars = [("09:35", 10, 100), ("09:36", 10, 100), ("09:40", 10, 100), ("09:41", 10.1, 100)]
    score = pl.when(pl.col("datetime").dt.minute() == 35).then(90).otherwise(later).alias("score")
    opts = dict(signal_fields=[score], max_positions=1, overrides={
        "etf_exit_time": "09:40", "score_min": 50, "display_limit": limit,
    })
    early = _etf_run(tmp_path, bars, **opts)
    extended = _etf_run(tmp_path, [*bars, ("09:45", 10, 100), ("09:46", 10, 100)], **opts)
    assert not early.error and not extended.error
    assert len(early.trades) == 1 and early.trades[0]["entry_score"] == 90
    assert early.trades == extended.trades


def test_etf_weighted_ranking_normalizes_within_each_minute(tmp_path):
    from app.strategy.engine import StrategyDataContext

    day = date(2026, 7, 10)
    a, b = "518880.SH", "159934.SZ"
    history = _minute_frame(day, [(a, "09:35", 10), (b, "09:35", 9), (b, "10:00", 20)])
    service = _make_service(tmp_path, _daily_panel([day], [a, b]), {day: history})
    s = service.strategy_engine.get("test_minute_ping")
    s.meta.update(asset_types=["etf"], scoring={"close": 1}, limit=1)
    s.filter_minute_history_fn = lambda df, params, daily: df.select(
        "symbol", "close", pl.col("datetime").alias("last_datetime"),
    )
    result = service.strategy_engine.run(
        s.meta["id"], StrategyDataContext(
            asset_type="etf", timeframe="1m", as_of=day, history=history,
            current=_daily_panel([day - timedelta(days=1)], [a, b]),
        ),
        overrides={"basic_filter": {"enabled": False}},
    )
    assert [(r["symbol"], r["score"]) for r in result.rows] == [(a, 100), (b, 50)]


@pytest.mark.parametrize("stamp,decision,filled", [
    ("09:25:00", "09:25", "09:30"),
    ("09:25:25", "09:26", "09:30"),
    ("09:29:25", "09:30", "09:31"),
])
def test_etf_overnight_sell_waits_for_real_book(tmp_path, stamp, decision, filled):
    from app.backtest.evidence import audit_trade_timing
    from app.data_providers.etf_books import _flat
    from app.services import etf_depth

    tomorrow = _trading_days(8)[-1]
    s = "510300.SH"
    row = _flat(s, f"{tomorrow}T{stamp}", [[10.001, 500]], [[10.0, 500]])
    groups, skipped = etf_depth.normalize([row])
    assert not skipped and etf_depth.publish(tmp_path, groups, "import") == 1
    result = _etf_run(
        tmp_path, [("09:35", 10, 500), ("09:36", 10, 500)], symbol=s,
        next_bars=[("09:30", 10, 500), ("09:31", 10, 500)], initial_capital=10000,
        overrides={"etf_orders": {"sell": {"ticks": 0}, "queue": "depth", "participation_pct": 100}},
        max_positions=1,
    )
    assert not result.error, result.error
    (trade,) = result.trades
    (leg,) = trade["exit_fills"]
    assert (leg["depth_order_time"], leg["time"]) == (decision, filled)
    assert audit_trade_timing([trade], result.config, "minute_filter")["status"] == "passed"
    leg["depth_at"] = f"{tomorrow}T{decision}:01"
    assert audit_trade_timing([trade], result.config, "minute_filter")["status"] == "failed"


def test_etf_audit_truncates_at_signal_even_between_normal_samples(tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    days = _trading_days(8)
    day, s = days[-1], "518880.SH"
    bars = _minute_frame(day, [(s, f"09:{m}", 10.2) for m in range(31, 50)])
    service = _make_service(tmp_path, _daily_panel(days, [s]), {day: bars})
    service.engine.repo.store = SimpleNamespace(data_dir=tmp_path)
    strategy = service.strategy_engine.get("test_minute_ping")
    strategy.meta["asset_types"] = ["etf"]
    # 故意违规，09:35 的得分依赖是否已经看见 09:36。
    strategy.filter_minute_history_fn = lambda df, params, daily: df.filter(
        pl.col("datetime").dt.minute() == 35
    ).select(
        "symbol", "close", pl.col("datetime").alias("last_datetime"),
        pl.lit(90 if df["datetime"].max().minute >= 36 else 10).alias("score"),
    )
    result = service.run_with_evidence(_config(day, day, asset_type="etf"))
    assert not result.error
    assert result.evidence["lookahead"]["status"] == "failed"
