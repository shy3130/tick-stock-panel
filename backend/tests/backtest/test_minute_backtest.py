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


def test_daily_window_strictly_before_trigger_day(scenario):
    """因果性: 测试策略拒绝含触发日的日线窗口 — 有信号即证明窗口止于 T-1。"""
    service, _, days, _ = scenario
    result = service.run(_config(days["t1"], days["t3"]))
    assert not result.error, result.error
    assert result.trades, "日线窗口若含触发日, 测试策略会拒绝命中 — 信号归零"


def test_limit_up_entry_rejected(scenario):
    service, panel, days, _ = scenario
    result = service.run(_config(days["t1"], days["t3"]))
    assert not result.error, result.error
    # T2 的 600000.SH 触发分钟收盘 = 涨停价 → 拒买; T3 才有它的成交
    entries_600000 = [t for t in result.trades if t["symbol"] == "600000.SH"]
    assert all(t["entry_date"][:10] == str(days["t3"]) for t in entries_600000)
    execution = result.stats.get("execution", {})
    assert execution.get("buy_limit_up", 0) >= 1
    replay_stats = result.stats.get("minute_replay", {})
    assert replay_stats.get("replayed_days") == 3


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
