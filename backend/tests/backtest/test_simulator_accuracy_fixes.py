"""回归: 引擎准确性修复在后端 MinuteSignalReplayer 与 StrategyBacktestService 层的集成校验。"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest
from app.backtest.engine import BacktestEngine, MatcherConfig, SimResult
from app.backtest.minute_replay import MinuteSignalReplayer
from app.backtest.strategy import StrategyBacktestConfig, StrategyBacktestService
from app.strategy.engine import StrategyDef, StrategyEngine

MINUTE_STRAT = '''
import polars as pl

META = {
    "id": "test_min_post_high",
    "name": "test_min_post_high",
    "asset_types": ["stock"],
    "timeframes": ["1m"],
    "daily_history_bars": 2,
    "limit": 50,
}
EXECUTION_BACKEND = "minute_filter"
BASIC_FILTER = {"enabled": False}


def filter_minute_history(df, params, *, daily=None):
    hits = df.filter(pl.col("close") == 10.0)
    if hits.is_empty():
        return pl.DataFrame()
    return hits.sort("datetime").group_by("symbol").first().select(
        pl.col("symbol"),
        pl.col("datetime").alias("last_datetime"),
        pl.col("close"),
    )
'''


class _Repo:
    def __init__(self, frames: dict[date, pl.DataFrame]) -> None:
        self.frames = frames
        self.store = None

    def list_minute_dates(self, start, end, asset_type="stock"):
        return sorted(d for d in self.frames if start <= d <= end)

    def get_minute_by_dates(self, symbols, dates, asset_type="stock"):
        dfs = [self.frames[d] for d in dates if d in self.frames]
        return pl.concat(dfs) if dfs else pl.DataFrame()

    def earliest_minute_date(self):
        return min(self.frames) if self.frames else None

    def get_index_daily(self, *args, **kwargs) -> pl.DataFrame:
        return pl.DataFrame()


def test_minute_replay_computes_post_entry_high_after_trigger_minute(tmp_path: Path):
    """早盘 09:32 冲高 11.0 发生在 10:00 触发买入之前, 不得进入 post_entry_high。"""
    strat_dir = tmp_path / "strategies"
    strat_dir.mkdir()
    (strat_dir / "test_min_post_high.py").write_text(MINUTE_STRAT, encoding="utf-8")
    se = StrategyEngine(strategy_dirs=[strat_dir])
    strategy = se.get("test_min_post_high")

    d0 = date(2025, 1, 2)
    d1 = date(2025, 1, 3)
    d2 = date(2025, 1, 6)
    panel = pl.DataFrame([
        {"symbol": "000001.SZ", "name": "平安", "date": d0, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "raw_close": 10.0, "volume": 1000.0},
        {"symbol": "000001.SZ", "name": "平安", "date": d1, "open": 10.8, "high": 11.0, "low": 9.9, "close": 10.1, "raw_close": 10.1, "volume": 1000.0},
        {"symbol": "000001.SZ", "name": "平安", "date": d2, "open": 10.2, "high": 10.3, "low": 10.15, "close": 10.25, "raw_close": 10.25, "volume": 1000.0},
    ]).sort(["symbol", "date"])

    # naive-UTC datetime 存储同 test_minute_backtest.py (北京 - 8h)
    m_d1 = pl.DataFrame([
        {"symbol": "000001.SZ", "datetime": datetime(2025, 1, 3, 1, 32), "open": 10.8, "high": 11.0, "low": 10.5, "close": 10.9, "volume": 100.0, "amount": 109000.0},
        {"symbol": "000001.SZ", "datetime": datetime(2025, 1, 3, 2, 0), "open": 10.1, "high": 10.1, "low": 9.9, "close": 10.0, "volume": 100.0, "amount": 100000.0},
        {"symbol": "000001.SZ", "datetime": datetime(2025, 1, 3, 6, 30), "open": 10.0, "high": 10.2, "low": 10.0, "close": 10.1, "volume": 100.0, "amount": 101000.0},
    ]).with_columns(pl.col("datetime").cast(pl.Datetime("us")))

    replayer = MinuteSignalReplayer(BacktestEngine(_Repo({d1: m_d1})), se)
    replay = replayer.replay(strategy, panel=panel, start=d1, end=d1, params={}, overrides={})
    (hit,) = replay.hits
    assert hit.entry_price == pytest.approx(10.0)
    assert hit.post_entry_high == pytest.approx(10.2)


def test_strategy_service_passes_hold_limit_up_and_take_profit_mode(monkeypatch):
    """HOLD_LIMIT_UP / TAKE_PROFIT_MODE 常量与 overrides 正确透传至 MatcherConfig, 非法值显式报错。"""
    from tests.signal_seeds import install_pipeline_caches

    install_pipeline_caches(monkeypatch)
    day0 = date(2024, 1, 2)
    panel = pl.DataFrame([
        {
            "symbol": "A",
            "name": "A",
            "date": day0 + timedelta(days=i),
            "open": 10.0,
            "high": 10.0,
            "low": 10.0,
            "close": 10.0,
            "volume": 100_000.0,
            "amount": 1_000_000.0,
            "signal_limit_up": False,
            "signal_limit_down": False,
        }
        for i in range(3)
    ])

    captured: list[MatcherConfig] = []

    class _Engine:
        repo = SimpleNamespace(store=None, get_index_daily=lambda *a, **k: pl.DataFrame())

        def load_panel_for_backtest(self, *args, **kwargs):
            return panel

        def simulate_market_matrix(self, matrix, config: MatcherConfig, *args, **kwargs):
            captured.append(config)
            return SimResult(
                equity_curve=[{"date": str(day0), "value": config.initial_capital}],
                drawdown_curve=[{"date": str(day0), "value": 0.0}],
                trades=[],
                per_symbol_stats=[],
                stats={"total_return": 0.0, "n_trades": 0},
            )

    strategy = StrategyDef(
        meta={"id": "tp_cfg", "name": "tp_cfg", "scoring": {}, "params": [], "limit": 10},
        basic_filter={"enabled": False},
        entry_signals=[],
        exit_signals=[],
        stop_loss=None,
        take_profit=0.08,
        hold_limit_up=True,
        take_profit_mode="close",
        trailing_stop=None,
        trailing_take_profit_activate=None,
        trailing_take_profit_drawdown=None,
        max_hold_days=3,
        filter_fn=lambda df, p: pl.lit(True),
        filter_history_fn=None,
        lookback_days=1,
        source="custom",
    )

    service = StrategyBacktestService(
        engine=_Engine(),  # type: ignore[arg-type]
        strategy_engine=SimpleNamespace(get=lambda _id: strategy),  # type: ignore[arg-type]
    )
    ok_res = service.run(StrategyBacktestConfig(
        strategy_id="tp_cfg",
        symbols=None,
        start=day0,
        end=day0 + timedelta(days=2),
        matching="close_t",
        mode="position",
    ))
    assert ok_res.error is None
    assert captured[-1].hold_limit_up is True
    assert captured[-1].take_profit_mode == "close"
    assert ok_res.strategy_info["hold_limit_up"] is True
    assert ok_res.strategy_info["take_profit_mode"] == "close"

    bad_res = service.run(StrategyBacktestConfig(
        strategy_id="tp_cfg",
        symbols=None,
        start=day0,
        end=day0 + timedelta(days=2),
        overrides={"take_profit_mode": "invalid_mode"},
    ))
    assert bad_res.error and ("take_profit_mode" in bad_res.error or "intraday" in bad_res.error)


def test_minute_replay_computes_post_entry_high_after_trigger_minute_hfq(tmp_path: Path):
    """hfq 口径下, 原始分钟线按 _backtest_cum_factor 放缩后再计算 entry_price 与 post_entry_high。"""
    from tivelo_backtest.research.matrix import LEGACY_PRICE_SCALE

    strat_dir = tmp_path / "strategies"
    strat_dir.mkdir()
    # 分钟策略触发价按后复权口径 (raw 10.0 * cum 2.0 = 20.0)
    hfq_strat = MINUTE_STRAT.replace("pl.col(\"close\") == 10.0", "pl.col(\"close\") == 20.0")
    (strat_dir / "test_min_post_high.py").write_text(hfq_strat, encoding="utf-8")
    se = StrategyEngine(strategy_dirs=[strat_dir])
    strategy = se.get("test_min_post_high")

    d0 = date(2025, 1, 2)
    d1 = date(2025, 1, 3)
    d2 = date(2025, 1, 6)
    panel = pl.DataFrame([
        {"symbol": "000001.SZ", "name": "平安", "date": d0, "open": 20.0, "high": 20.0, "low": 20.0, "close": 20.0, "raw_close": 10.0, "volume": 1000.0, LEGACY_PRICE_SCALE: 2.0},
        {"symbol": "000001.SZ", "name": "平安", "date": d1, "open": 21.6, "high": 22.0, "low": 19.8, "close": 20.2, "raw_close": 10.1, "volume": 1000.0, LEGACY_PRICE_SCALE: 2.0},
        {"symbol": "000001.SZ", "name": "平安", "date": d2, "open": 20.4, "high": 20.6, "low": 20.3, "close": 20.5, "raw_close": 10.25, "volume": 1000.0, LEGACY_PRICE_SCALE: 2.0},
    ]).sort(["symbol", "date"])

    # 原始成交价分钟K (cum=2.0 -> 09:32 买前冲高 raw 11.0 放缩为 22.0 必须被忽略)
    m_d1 = pl.DataFrame([
        {"symbol": "000001.SZ", "datetime": datetime(2025, 1, 3, 1, 32), "open": 10.8, "high": 11.0, "low": 10.5, "close": 10.9, "volume": 100.0, "amount": 109000.0},
        {"symbol": "000001.SZ", "datetime": datetime(2025, 1, 3, 2, 0), "open": 10.1, "high": 10.1, "low": 9.9, "close": 10.0, "volume": 100.0, "amount": 100000.0},
        {"symbol": "000001.SZ", "datetime": datetime(2025, 1, 3, 6, 30), "open": 10.0, "high": 10.2, "low": 10.0, "close": 10.1, "volume": 100.0, "amount": 101000.0},
    ]).with_columns(pl.col("datetime").cast(pl.Datetime("us")))

    repo = _Repo({d1: m_d1})
    repo.get_minute_for_backtest = repo.get_minute_by_dates  # type: ignore[attr-defined]
    replayer = MinuteSignalReplayer(BacktestEngine(repo), se)
    replay = replayer.replay(
        strategy, panel=panel, start=d1, end=d1, params={}, overrides={}, price_basis="hfq",
    )
    (hit,) = replay.hits
    assert hit.entry_price == pytest.approx(20.0)
    assert hit.post_entry_high == pytest.approx(20.4)


@pytest.mark.parametrize("backend", ["polars_expr", "matrix_native"])
def test_hold_limit_up_and_close_tp_consistent_across_qfq_hfq_and_dynamic(
    tmp_path: Path, backend: str, monkeypatch,
):
    """qfq / hfq / dynamic 三种复权下, 除权日涨停锁仓+收盘止盈的行为与收益完全一致。"""
    from contextlib import contextmanager
    from dataclasses import replace
    from types import MappingProxyType

    import app.backtest.dynamic_daily as dynamic_daily
    import numpy as np
    from app.config import settings
    from app.tickflow.repository import DataStore, KlineRepository
    from tests.signal_seeds import install_pipeline_caches

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    install_pipeline_caches(monkeypatch)

    # 4 个交易日: d0 基准, d1 买入 (raw 20.0), d2 10送10除权+涨停封死 (raw 11.0, +10%),
    # d3 开板高走尾盘收盘 (raw 11.5, +15%)
    days = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4), date(2024, 1, 5), date(2024, 1, 8)]
    ex_day = days[2]
    # 前复权价 (已按 d2 2x 除权因子向下复权), 原始收盘价保留真实报价
    qfq_ohlc = [
        (10.0, 10.0, 10.0, 10.0, 20.0),
        (10.0, 10.0, 10.0, 10.0, 20.0),
        (11.0, 11.0, 11.0, 11.0, 11.0),
        (11.3, 11.6, 11.1, 11.5, 11.5),
        (11.5, 11.5, 11.5, 11.5, 11.5),
    ]
    rows = []
    for d, (o, h, lo, c, raw_c) in zip(days, qfq_ohlc, strict=True):
        factor = 1.0 if d >= ex_day else 2.0
        rows.append({
            "symbol": "600000.SH",
            "date": d,
            "open": o,
            "high": h,
            "low": lo,
            "close": c,
            "raw_close": raw_c,
            "raw_high": h * factor,
            "raw_low": lo * factor,
            "volume": 100_000.0,
            "amount": raw_c * 100_000.0,
            "turnover_rate": 1.0,
            "consecutive_limit_ups": 1 if d == ex_day else 0,
            "consecutive_limit_downs": 0,
        })
    frame = pl.DataFrame(rows)
    for part in frame.partition_by("date"):
        path = tmp_path / "kline_daily_enriched" / f"date={part['date'][0]}" / "part.parquet"
        path.parent.mkdir(parents=True)
        part.write_parquet(path)

    instruments = tmp_path / "instruments" / "part.parquet"
    instruments.parent.mkdir()
    pl.DataFrame({
        "symbol": ["600000.SH"],
        "name": ["浦发银行"],
        "float_shares": [1e8],
        "total_shares": [2e8],
    }).write_parquet(instruments)

    factor_path = tmp_path / "adj_factor" / "all.parquet"
    factor_path.parent.mkdir()
    pl.DataFrame({
        "symbol": ["600000.SH"],
        "trade_date": [ex_day],
        "ex_factor": [2.0],
    }).write_parquet(factor_path)

    raw_quotes = pl.DataFrame([
        {
            "symbol": "600000.SH",
            "date": d,
            "raw_open": o * (1.0 if d >= ex_day else 2.0),
            "raw_high": h * (1.0 if d >= ex_day else 2.0),
            "raw_low": lo * (1.0 if d >= ex_day else 2.0),
            "raw_close": raw_c,
        }
        for d, (o, h, lo, _c, raw_c) in zip(days, qfq_ohlc, strict=True)
    ])

    strategies = tmp_path / "strategies" / "custom"
    strategies.mkdir(parents=True)
    if backend == "matrix_native":
        src = '''
import numpy as np
from app.backtest.matrix import make_signal_matrix
META = {"id": "basis_fix_test", "name": "basis_fix", "params": [], "scoring": {}}
EXECUTION_BACKEND = "matrix_native"
TAKE_PROFIT = 0.05
HOLD_LIMIT_UP = True
TAKE_PROFIT_MODE = "close"
MAX_HOLD_DAYS = 1
class Strategy:
    def required_fields(self):
        return frozenset({"open", "high", "low", "close", "volume"})
    def required_warmup_bars(self, params):
        return 1
    def compute_signals(self, market, params):
        entry = np.zeros(market.shape, dtype=np.uint8)
        if market.shape[0] > 1:
            entry[1, :] = 1
        return make_signal_matrix(market.shape, entry=entry, score=market.close)
MATRIX_STRATEGY = Strategy()
'''
    else:
        src = '''
import polars as pl
META = {"id": "basis_fix_test", "name": "basis_fix", "params": [], "scoring": {}}
EXECUTION_BACKEND = "polars_expr"
TAKE_PROFIT = 0.05
HOLD_LIMIT_UP = True
TAKE_PROFIT_MODE = "close"
MAX_HOLD_DAYS = 1
def filter(df, params):
    from datetime import date as _date
    return pl.col("date") == _date(2024, 1, 3)
'''
    (strategies / "basis_fix_test.py").write_text(src, encoding="utf-8")

    store = DataStore(tmp_path)
    try:
        repo = KlineRepository(store)
        monkeypatch.setattr(
            repo,
            "get_backtest_raw_daily",
            lambda symbols, start, end: raw_quotes.filter(
                (pl.col("date") >= start) & (pl.col("date") <= end)
            ),
        )

        # 动态复权桩: 模拟 decision_factor 在除权日从 1.0 -> 2.0 连续缩放 (保留 raw * scale 的连续收益曲线)
        class _StubDynamicReplay:
            extension_reference = SimpleNamespace(model_dump=lambda mode="json": {"extension_id": "stub"})

            def check(self):
                return None

            def _scale_col(self, panel_dates):
                return np.asarray(
                    [[2.0 if str(d)[:10] >= str(ex_day) else 1.0] for d in panel_dates],
                    dtype=np.float32,
                )

            def continuous_market(self, market, _data_dir, _asset_type):
                scale = self._scale_col(market.timestamp_labels)
                scale.flags.writeable = False
                # 连续收盘还原为 raw * scale (与 BackwardAdjustment 同尺度，验证连续收益)
                raw_c = market.fields["raw_close"]
                cont_close = (raw_c * scale).astype(np.float32)
                cont_close.flags.writeable = False
                return replace(
                    market,
                    close=cont_close,
                    fields=MappingProxyType({**market.fields, dynamic_daily.REPLAY_SCALE: scale}),
                )

            def continuous_panel(self, panel, _data_dir, _asset_type):
                factor = pl.when(pl.col("date") >= ex_day).then(2.0).otherwise(1.0)
                return panel.with_columns(
                    (pl.col("raw_open") * factor).alias("open"),
                    (pl.col("raw_high") * factor).alias("high"),
                    (pl.col("raw_low") * factor).alias("low"),
                    (pl.col("raw_close") * factor).alias("close"),
                )

            def execution_panel(self, panel, scale_col):
                factor = pl.when(pl.col("date") >= ex_day).then(2.0).otherwise(1.0)
                return panel.with_columns(factor.alias(scale_col))

            def dynamic_signals(self, strategy, market, params):
                return strategy.compute_signals(market, params)

        @contextmanager
        def _fake_open_dynamic_replay(_dir):
            replay = _StubDynamicReplay()
            token = dynamic_daily._REPLAY.set(replay)
            try:
                yield replay
            finally:
                dynamic_daily._REPLAY.reset(token)

        monkeypatch.setattr(dynamic_daily, "open_dynamic_replay", _fake_open_dynamic_replay)

        service = StrategyBacktestService(
            BacktestEngine(repo),
            StrategyEngine(strategy_dirs=[strategies]),
        )
        results = {}
        for basis in ("qfq", "hfq", "dynamic"):
            res = service.run(StrategyBacktestConfig(
                strategy_id="basis_fix_test",
                symbols=["600000.SH"],
                start=days[0],
                end=days[-1],
                matching="close_t",
                fees_pct=0,
                slippage_bps=0,
                price_basis=basis,
                overrides={"basic_filter": {"enabled": False}},
                audit_future_leak=False,
            ))
            assert res.error is None, f"{basis} failed: {res.error}"
            results[basis] = res

        for basis, expected_entry, expected_exit in (
            ("qfq", 10.0, 11.5),
            ("hfq", 20.0, 11.5),
            ("dynamic", 20.0, 11.5),
        ):
            trades = results[basis].trades
            assert len(trades) == 1, basis
            t = trades[0]
            assert t["entry_date"][:10] == str(days[1]), basis
            assert t["exit_date"][:10] == str(days[3]), basis
            assert t["exit_reason"] == "take_profit", basis
            assert t["entry_price"] == pytest.approx(expected_entry, abs=1e-3), basis
            assert t["exit_price"] == pytest.approx(expected_exit, abs=1e-3), basis
            assert t["pnl_pct"] == pytest.approx(0.15, abs=1e-4), basis
    finally:
        store.db.close()
