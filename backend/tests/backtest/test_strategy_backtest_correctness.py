from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace

import numpy as np
import polars as pl
import pytest

from app.backtest.engine import BacktestEngine, SimResult
from app.backtest.matrix import build_market_data_matrix, make_signal_matrix, rolling_mean
from app.backtest.strategy import StrategyBacktestConfig, StrategyBacktestService
from app.services import regime_builder
from app.strategy.engine import StrategyDef, StrategyEngine


def _strategy(**kwargs) -> StrategyDef:
    defaults = dict(
        meta={"id": "test", "name": "test", "scoring": {}, "params": [], "limit": 100},
        basic_filter={"enabled": True, "amount_min": 100.0},
        entry_signals=[],
        exit_signals=[],
        stop_loss=None,
        trailing_stop=None,
        trailing_take_profit_activate=None,
        trailing_take_profit_drawdown=None,
        max_hold_days=None,
        filter_fn=lambda df, params: pl.lit(True),
        filter_history_fn=None,
        lookback_days=1,
        source="custom",
        file_path=None,
    )
    defaults.update(kwargs)
    return StrategyDef(**defaults)


class _StrategyEngineStub:
    def __init__(self, strategy: StrategyDef) -> None:
        self.strategy = strategy

    def get(self, strategy_id: str) -> StrategyDef:
        return self.strategy


class _RepoStub:
    def __init__(self, data_dir=None) -> None:
        self.store = SimpleNamespace(data_dir=data_dir)

    def get_index_daily(self, *args, **kwargs) -> pl.DataFrame:
        return pl.DataFrame()


class _EngineStub:
    def __init__(self, panel: pl.DataFrame, data_dir=None) -> None:
        self.panel = panel
        self.repo = _RepoStub(data_dir)
        self.load_args = None
        self.load_count = 0
        self.sim_panel: pl.DataFrame | None = None
        self.sim_matrix = None
        self.sim_entries: pl.Series | None = None

    def load_panel(self, symbols, start: date, end: date, columns=None, asset_type: str = "stock") -> pl.DataFrame:
        self.load_count += 1
        self.load_args = (symbols, start, end)
        self.load_asset_type = asset_type
        return self.panel

    def load_panel_for_backtest(self, symbols, start, end, feature_plan, asset_type="stock") -> pl.DataFrame:
        return self.load_panel(symbols, start, end, columns=sorted(feature_plan.base_columns), asset_type=asset_type)

    def load_market_data_matrix_for_backtest(
        self,
        symbols,
        start,
        end,
        feature_plan,
        asset_type="stock",
        **kwargs,
    ):
        panel = self.load_panel_for_backtest(
            symbols,
            start,
            end,
            feature_plan,
            asset_type=asset_type,
        )
        field_columns = (
            set(feature_plan.base_columns)
            | set(feature_plan.instrument_columns)
            | set(feature_plan.matrix_columns)
        )
        return build_market_data_matrix(panel, field_columns=field_columns)

    def simulate_portfolio(self, panel, entries, exits, config, progress_cb=None, cancel_event=None, entry_signal_ids=None, exit_signal_ids=None) -> SimResult:
        self.sim_panel = panel
        self.sim_entries = entries
        return SimResult(
            equity_curve=[{"date": "2024-01-01", "value": config.initial_capital}],
            drawdown_curve=[{"date": "2024-01-01", "value": 0.0}],
            trades=[],
            per_symbol_stats=[],
            stats={"total_return": 0.0, "n_trades": 0},
        )

    def simulate_market_matrix(
        self,
        matrix,
        config,
        progress_cb=None,
        cancel_event=None,
        options=None,
    ) -> SimResult:
        self.sim_matrix = matrix
        return SimResult(
            equity_curve=[{"date": "2024-01-01", "value": config.initial_capital}],
            drawdown_curve=[{"date": "2024-01-01", "value": 0.0}],
            trades=[],
            per_symbol_stats=[],
            stats={"total_return": 0.0, "n_trades": 0},
        )


@pytest.fixture(autouse=True)
def _migrated_signal_definitions(monkeypatch):
    """注入迁移自内置的信号定义 (信号列定义驱动, 不依赖运行目录)。"""
    from tests.signal_seeds import install_pipeline_caches
    install_pipeline_caches(monkeypatch)


def test_basic_filter_only_limits_entries_not_panel_rows():
    start = date(2024, 1, 1)
    rows = []
    for i, amount in enumerate([1000.0, 0.0, 1000.0]):
        rows.append({
            "symbol": "A",
            "name": "A",
            "date": start + timedelta(days=i),
            "open": 10.0 + i,
            "high": 10.0 + i,
            "low": 10.0 + i,
            "close": 10.0 + i,
            "volume": 100_000,
            "amount": amount,
            "signal_limit_up": False,
            "signal_limit_down": False,
        })
    panel = pl.DataFrame(rows).sort(["symbol", "date"])
    engine = _EngineStub(panel)
    service = StrategyBacktestService(engine=engine, strategy_engine=_StrategyEngineStub(_strategy()))

    result = service.run(StrategyBacktestConfig(
        strategy_id="test",
        symbols=None,
        start=start,
        end=start + timedelta(days=2),
        matching="close_t",
        mode="position",
    ))

    assert result.error is None
    assert engine.sim_matrix is not None
    assert engine.sim_matrix.shape == (3, 1)
    assert engine.sim_matrix.entry[:, 0].tolist() == [1, 0, 1]
    assert engine.load_args is not None
    assert engine.load_args[1] < start  # warmup 只用于计算, 不参与正式交易
    assert result.stats["selection"] == {
        "strategy_matches": 2,
        "entry_candidates": 2,
        "entry_trigger_filtered": 0,
        "entry_trigger_enabled": False,
    }


def test_non_matrix_strategy_applies_regime_filter_and_reports_config(tmp_path):
    start = date(2024, 1, 1)
    panel = pl.DataFrame([
        {
            "symbol": "A",
            "name": "A",
            "date": start + timedelta(days=offset),
            "open": 10.0,
            "high": 10.0,
            "low": 10.0,
            "close": 10.0,
            "volume": 1000.0,
            "amount": 1000.0,
            "signal_limit_up": False,
            "signal_limit_down": False,
        }
        for offset in range(-1, 3)
    ]).sort(["symbol", "date"])
    regime_builder.upsert_regime_history(tmp_path, pl.DataFrame({
        "date": [
            start - timedelta(days=1),
            start,
            start + timedelta(days=1),
            start + timedelta(days=2),
        ],
        "state": ["weak", "weak", "strong", "strong"],
        "score": [10, 10, 85, 85],
    }))
    engine = _EngineStub(panel, data_dir=tmp_path)
    service = StrategyBacktestService(engine=engine, strategy_engine=_StrategyEngineStub(_strategy()))
    regime_filter = {"states": ["strong"]}

    result = service.run(StrategyBacktestConfig(
        strategy_id="test",
        symbols=None,
        start=start,
        end=start + timedelta(days=2),
        matching="close_t",
        mode="position",
        regime_filter=regime_filter,
    ))

    assert result.error is None
    assert engine.sim_matrix is not None
    assert engine.sim_matrix.entry[:, 0].tolist() == [0, 0, 1]
    assert result.config["regime_filter"] == regime_filter
    assert result.stats["selection"] == {
        "strategy_matches": 1,
        "entry_candidates": 1,
        "entry_trigger_filtered": 0,
        "entry_trigger_enabled": False,
    }


def test_regime_filter_matches_raw_five_level_states(tmp_path):
    start = date(2024, 1, 1)
    panel = pl.DataFrame([
        {
            "symbol": "A",
            "name": "A",
            "date": start + timedelta(days=offset),
            "open": 10.0,
            "high": 10.0,
            "low": 10.0,
            "close": 10.0,
            "volume": 1000.0,
            "amount": 1000.0,
            "signal_limit_up": False,
            "signal_limit_down": False,
        }
        for offset in range(-1, 3)
    ]).sort(["symbol", "date"])
    regime_builder.upsert_regime_history(tmp_path, pl.DataFrame({
        "date": [
            start - timedelta(days=1),
            start,
            start + timedelta(days=1),
            start + timedelta(days=2),
        ],
        "state": ["weak", "lean_strong", "strong", "strong"],
        "score": [10, 60, 85, 85],
    }))

    def run_with(states: list[str]):
        engine = _EngineStub(panel, data_dir=tmp_path)
        service = StrategyBacktestService(
            engine=engine,
            strategy_engine=_StrategyEngineStub(_strategy()),
        )
        result = service.run(StrategyBacktestConfig(
            strategy_id="test",
            symbols=None,
            start=start,
            end=start + timedelta(days=2),
            matching="close_t",
            mode="position",
            regime_filter={"states": states},
        ))
        assert result.error is None
        assert engine.sim_matrix is not None
        return engine.sim_matrix.entry[:, 0].tolist()

    # 强势与偏强是两个独立档位; 只选强势时偏强日不入场
    assert run_with(["strong"]) == [0, 0, 1]
    assert run_with(["strong", "lean_strong"]) == [0, 1, 1]
    assert run_with(["lean_strong"]) == [0, 1, 0]


def test_selection_stats_explain_entry_trigger_filtering():
    start = date(2024, 1, 1)
    panel = pl.DataFrame([
        {
            "symbol": symbol,
            "name": symbol,
            "date": start,
            "open": 10.0,
            "high": 10.0,
            "low": 10.0,
            "close": 10.0,
            "volume": 1000.0,
            "amount": 1000.0,
            "signal_limit_up": symbol == "A",
            "signal_limit_down": False,
        }
        for symbol in ("A", "B")
    ]).sort(["symbol", "date"])
    engine = _EngineStub(panel)
    service = StrategyBacktestService(
        engine=engine,
        strategy_engine=_StrategyEngineStub(
            _strategy(entry_signals=["signal_limit_up"]),
        ),
    )

    result = service.run(StrategyBacktestConfig(
        strategy_id="test",
        symbols=None,
        start=start,
        end=start,
        matching="close_t",
        mode="position",
    ))

    assert result.error is None
    assert result.stats["selection"] == {
        "strategy_matches": 2,
        "entry_candidates": 1,
        "entry_trigger_filtered": 1,
        "entry_trigger_enabled": True,
    }


def test_score_normalizes_inside_strategy_candidate_universe():
    panel = pl.DataFrame({
        "symbol": ["A", "B", "C"],
        "date": [date(2024, 1, 1)] * 3,
        "factor": [10.0, 20.0, 1000.0],
    })
    universe = pl.Series([True, True, False], dtype=pl.Boolean)
    strategy = SimpleNamespace(meta={"scoring": {"factor": 1.0}, "order_by": "score", "descending": True})

    scored = StrategyBacktestService._apply_score(panel, strategy, None, universe_mask=universe)
    scores = dict(zip(scored["symbol"].to_list(), scored["score"].to_list()))

    assert scores["A"] == 0.0
    assert scores["B"] == 100.0
    assert scores["C"] == 0.0


def test_full_mode_executes_every_candidate_with_strategy_rules():
    start = date(2024, 1, 1)
    panel = pl.DataFrame([
        {"symbol": "A", "name": "A", "date": start, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "volume": 1, "amount": 1000.0, "signal_limit_up": False, "signal_limit_down": False},
        {"symbol": "A", "name": "A", "date": start + timedelta(days=1), "open": 11.0, "high": 11.0, "low": 11.0, "close": 11.0, "volume": 1, "amount": 0.0, "signal_limit_up": False, "signal_limit_down": False},
        {"symbol": "A", "name": "A", "date": start + timedelta(days=2), "open": 20.0, "high": 20.0, "low": 20.0, "close": 20.0, "volume": 1, "amount": 1000.0, "signal_limit_up": False, "signal_limit_down": False},
    ]).sort(["symbol", "date"])

    engine = BacktestEngine(repo=None)  # type: ignore[arg-type]
    engine.load_panel_for_backtest = lambda symbols, s, e, plan, asset_type="stock": panel  # type: ignore[method-assign]
    strategy = _strategy(
        filter_fn=lambda df, params: pl.col("date") == start,
        max_hold_days=1,
    )
    service = StrategyBacktestService(engine=engine, strategy_engine=_StrategyEngineStub(strategy))

    result = service.run(StrategyBacktestConfig(
        strategy_id="test",
        symbols=None,
        start=start,
        end=start,
        mode="full",
        matching="open_t+1",
        fees_pct=0,
        slippage_bps=0,
        holding_days=1,
    ))

    assert result.error is None
    assert result.stats["full_kind"] == "candidate_execution"
    assert result.stats["n_candidates"] == 1
    assert result.stats["n_trades"] == 1
    assert result.trades[0]["entry_date"] == str(start + timedelta(days=1))
    assert result.trades[0]["exit_reason"] == "max_hold"
    assert result.stats["avg_return"] == round(20 / 11 - 1, 4)


def test_matrix_native_strategy_uses_shared_orchestrator_path():
    start = date(2024, 1, 1)
    panel = pl.DataFrame([
        {"symbol": "A", "name": "A", "date": start, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "volume": 1.0, "amount": 1000.0, "raw_close": 10.0, "raw_high": 10.0, "signal_limit_up": False, "signal_limit_down": False},
        {"symbol": "A", "name": "A", "date": start + timedelta(days=1), "open": 11.0, "high": 11.0, "low": 11.0, "close": 11.0, "volume": 1.0, "amount": 1000.0, "raw_close": 11.0, "raw_high": 11.0, "signal_limit_up": False, "signal_limit_down": False},
    ])

    class NativeStrategy:
        def required_fields(self):
            return frozenset({"open", "high", "low", "close", "volume"})

        def required_warmup_bars(self, params):
            return 1

        def compute_signals(self, market, params):
            return make_signal_matrix(
                market.shape,
                entry=np.ones(market.shape, dtype=np.uint8),
            )

    engine = _EngineStub(panel)
    strategy = _strategy(
        meta={"id": "native", "name": "native", "scoring": {}, "params": [], "limit": 100},
        basic_filter={"enabled": True, "amount_min": 100.0},
        filter_fn=None,
        execution_backend="matrix_native",
        matrix_strategy=NativeStrategy(),
        required_features=frozenset({"amount"}),
    )
    service = StrategyBacktestService(engine=engine, strategy_engine=_StrategyEngineStub(strategy))

    result = service.run(StrategyBacktestConfig(
        strategy_id="native",
        symbols=None,
        start=start,
        end=start + timedelta(days=1),
        matching="close_t",
        mode="position",
    ))

    assert result.error is None
    assert engine.sim_matrix is not None
    assert engine.sim_matrix.entry[:, 0].tolist() == [1, 1]
    assert result.stats["execution_backend"] == "matrix_native"
    assert result.stats["selection"] == {
        "strategy_matches": 2,
        "entry_candidates": 2,
        "entry_trigger_filtered": 0,
        "entry_trigger_enabled": False,
    }


def test_matrix_native_accepts_legacy_default_signal_overrides_but_rejects_replacements():
    start = date(2024, 1, 1)
    panel = pl.DataFrame([
        {"symbol": "A", "name": "A", "date": start, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "volume": 1.0, "amount": 1000.0, "raw_close": 10.0, "raw_high": 10.0, "signal_limit_up": False, "signal_limit_down": False},
        {"symbol": "A", "name": "A", "date": start + timedelta(days=1), "open": 11.0, "high": 11.0, "low": 11.0, "close": 11.0, "volume": 1.0, "amount": 1000.0, "raw_close": 11.0, "raw_high": 11.0, "signal_limit_up": False, "signal_limit_down": False},
    ])

    class NativeStrategy:
        def required_fields(self):
            return frozenset({"open", "high", "low", "close", "volume"})

        def required_warmup_bars(self, params):
            return 1

        def compute_signals(self, market, params):
            return make_signal_matrix(market.shape, entry=np.ones(market.shape, dtype=np.uint8))

    engine = _EngineStub(panel)
    strategy = _strategy(
        meta={"id": "native_defaults", "name": "native", "scoring": {}, "params": [], "limit": 100},
        filter_fn=None,
        execution_backend="matrix_native",
        matrix_strategy=NativeStrategy(),
        entry_signals=["signal_custom_entry"],
        exit_signals=["signal_custom_exit"],
        required_features=frozenset(),
    )
    service = StrategyBacktestService(engine=engine, strategy_engine=_StrategyEngineStub(strategy))

    accepted = service.run(StrategyBacktestConfig(
        strategy_id="native_defaults",
        symbols=None,
        start=start,
        end=start + timedelta(days=1),
        matching="close_t",
        overrides={
            "entry_signals": ["signal_custom_entry"],
            "exit_signals": ["signal_custom_exit"],
        },
    ))
    assert accepted.error is None

    rejected = service.run(StrategyBacktestConfig(
        strategy_id="native_defaults",
        symbols=None,
        start=start,
        end=start + timedelta(days=1),
        matching="close_t",
        overrides={"entry_signals": ["signal_other"]},
    ))
    assert rejected.error == "matrix_native 策略的进出场信号由策略协议生成，不支持列信号覆盖"


def test_matrix_optimizer_preparation_loads_and_builds_base_data_once():
    start = date(2024, 1, 1)
    panel = pl.DataFrame([
        {"symbol": "A", "name": "A", "date": start, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "volume": 1.0, "amount": 1000.0, "raw_close": 10.0, "raw_high": 10.0, "signal_limit_up": False, "signal_limit_down": False},
        {"symbol": "A", "name": "A", "date": start + timedelta(days=1), "open": 11.0, "high": 11.0, "low": 11.0, "close": 11.0, "volume": 1.0, "amount": 1000.0, "raw_close": 11.0, "raw_high": 11.0, "signal_limit_up": False, "signal_limit_down": False},
    ])

    class NativeStrategy:
        def required_fields(self):
            return frozenset({"open", "high", "low", "close", "volume"})

        def required_warmup_bars(self, params):
            return int(params.get("warmup", 1))

        def compute_signals(self, market, params):
            return make_signal_matrix(
                market.shape,
                entry=np.ones(market.shape, dtype=np.uint8),
            )

    engine = _EngineStub(panel)
    strategy = _strategy(
        meta={
            "id": "native",
            "name": "native",
            "scoring": {},
            "params": [{"id": "warmup", "type": "int", "default": 1, "min": 1, "max": 10}],
            "limit": 100,
        },
        basic_filter={"enabled": False},
        filter_fn=None,
        execution_backend="matrix_native",
        matrix_strategy=NativeStrategy(),
        required_features=frozenset({"amount"}),
    )
    service = StrategyBacktestService(engine=engine, strategy_engine=_StrategyEngineStub(strategy))
    configs = [
        StrategyBacktestConfig(
            strategy_id="native",
            symbols=None,
            start=start,
            end=start + timedelta(days=1),
            params={"warmup": warmup},
            matching="close_t",
        )
        for warmup in (1, 10)
    ]

    prepared = service.prepare_matrix_optimization(configs)
    results = [service.run(config, prepared=prepared) for config in configs]

    assert engine.load_count == 1
    assert prepared.market_data.nbytes > 0
    assert all(result.error is None for result in results)
    assert all(result.stats["shared_market_data"] is True for result in results)
    assert all(result.stats["shared_market_data_bytes"] == prepared.market_data.nbytes for result in results)


def test_matrix_prepare_signature_includes_regime_filter():
    base = dict(
        strategy_id="native",
        symbols=None,
        start=date(2024, 1, 1),
        end=date(2024, 1, 2),
    )
    without_filter = StrategyBacktestConfig(**base)
    with_filter = StrategyBacktestConfig(**base, regime_filter={"states": ["strong"]})

    assert StrategyBacktestService._matrix_prepare_signature(without_filter) != (
        StrategyBacktestService._matrix_prepare_signature(with_filter)
    )


def test_matrix_cache_preserves_trades_daily_equity_and_core_stats():
    start = date(2024, 1, 1)
    panel = pl.DataFrame([
        {
            "symbol": "A",
            "name": "A",
            "date": start + timedelta(days=offset),
            "open": close,
            "high": close,
            "low": close,
            "close": close,
            "volume": 1000.0,
            "amount": close * 1000.0,
            "raw_close": close,
            "raw_high": close,
            "signal_limit_up": False,
            "signal_limit_down": False,
        }
        for offset, close in enumerate((10.0, 11.0, 12.0, 11.0, 13.0, 12.0))
    ])

    class RollingEntry:
        def required_fields(self):
            return frozenset({"close"})

        def required_warmup_bars(self, params):
            return 2

        def compute_signals(self, market, params):
            entry = market.close >= rolling_mean(market.close, 2)
            return make_signal_matrix(market.shape, entry=entry.astype(np.uint8))

    engine = BacktestEngine(repo=None)  # type: ignore[arg-type]
    engine.load_market_data_matrix_for_backtest = (  # type: ignore[method-assign]
        lambda symbols, s, e, plan, asset_type="stock", **kwargs: build_market_data_matrix(
            panel,
            field_columns=(
                set(plan.base_columns)
                | set(plan.instrument_columns)
                | set(plan.matrix_columns)
            ),
        )
    )
    strategy = _strategy(
        meta={"id": "rolling", "name": "rolling", "scoring": {}, "params": [], "limit": 100},
        basic_filter={"enabled": False},
        filter_fn=None,
        execution_backend="matrix_native",
        matrix_strategy=RollingEntry(),
        required_features=frozenset({"amount"}),
        max_hold_days=1,
    )
    service = StrategyBacktestService(engine=engine, strategy_engine=_StrategyEngineStub(strategy))
    config = StrategyBacktestConfig(
        strategy_id="rolling",
        symbols=None,
        start=start,
        end=start + timedelta(days=5),
        matching="close_t",
        fees_pct=0,
        slippage_bps=0,
        max_positions=1,
    )

    uncached = service.run(config)
    prepared = service.prepare_matrix_optimization([config])
    cached = service.run(config, prepared=prepared)
    cached_again = service.run(config, prepared=prepared)
    prepared.compute_cache.close()

    assert uncached.error is None
    assert cached.error is None
    assert cached_again.error is None
    assert cached.trades == uncached.trades
    assert cached.equity_curve == uncached.equity_curve
    assert cached.drawdown_curve == uncached.drawdown_curve
    for name in (
        "total_return",
        "annual_return",
        "max_drawdown",
        "sharpe",
        "sortino",
        "n_trades",
    ):
        assert cached.stats[name] == uncached.stats[name]
        assert cached_again.stats[name] == uncached.stats[name]
    assert cached_again.stats["matrix_compute_cache"]["hits"] > 0


def test_apply_score_captures_factor_snapshot_for_candidates():
    panel = pl.DataFrame({
        "symbol": ["A", "B", "C"],
        "date": [date(2024, 1, 1)] * 3,
        "factor": [10.0, 20.0, 1000.0],
    })
    universe = pl.Series([True, True, False], dtype=pl.Boolean)
    strategy = SimpleNamespace(meta={"scoring": {"factor": 1.0}, "order_by": "score", "descending": True})

    snapshot: dict = {}
    StrategyBacktestService._apply_score(panel, strategy, None, universe_mask=universe, factor_snapshot=snapshot)
    frame = snapshot["frame"]
    assert frame.columns == ["symbol", "date", "factor"]
    assert frame["symbol"].to_list() == ["A", "B"]  # 非候选行不入快照


def test_full_mode_reports_factor_attribution():
    start = date(2024, 1, 1)
    panel = pl.DataFrame([
        {"symbol": "A", "name": "A", "date": start, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "volume": 1, "amount": 1000.0, "signal_limit_up": False, "signal_limit_down": False, "factor": 5.0},
        {"symbol": "A", "name": "A", "date": start + timedelta(days=1), "open": 11.0, "high": 11.0, "low": 11.0, "close": 11.0, "volume": 1, "amount": 0.0, "signal_limit_up": False, "signal_limit_down": False, "factor": 5.0},
        {"symbol": "A", "name": "A", "date": start + timedelta(days=2), "open": 20.0, "high": 20.0, "low": 20.0, "close": 20.0, "volume": 1, "amount": 1000.0, "signal_limit_up": False, "signal_limit_down": False, "factor": 5.0},
    ]).sort(["symbol", "date"])

    engine = BacktestEngine(repo=None)  # type: ignore[arg-type]
    engine.load_panel_for_backtest = lambda symbols, s, e, plan, asset_type="stock": panel  # type: ignore[method-assign]
    strategy = _strategy(
        filter_fn=lambda df, params: pl.col("date") == start,
        max_hold_days=1,
    )
    strategy.meta["scoring"] = {"factor": 1.0}
    service = StrategyBacktestService(engine=engine, strategy_engine=_StrategyEngineStub(strategy))

    result = service.run(StrategyBacktestConfig(
        strategy_id="test",
        symbols=None,
        start=start,
        end=start,
        mode="full",
        matching="open_t+1",
        fees_pct=0,
        slippage_bps=0,
        holding_days=1,
    ))

    assert result.error is None
    assert result.stats["n_trades"] == 1
    attribution = result.factor_attribution
    assert attribution is not None
    assert attribution["n_win"] == 1 and attribution["n_lose"] == 0
    assert attribution["factors"][0]["factor"] == "factor"
    assert attribution["factors"][0]["win_mean"] == 5.0


@pytest.mark.parametrize(("descending", "expected"), [
    (False, ["A", "B", "C", "D", "E"]),
    (True, ["C", "D", "A", "B", "E"]),
])
def test_scanner_breaks_text_ties_by_symbol_before_limit(descending, expected):
    from app.strategy.engine import StrategyDataContext

    rows = pl.DataFrame({
        "symbol": ["D", "C", "F", "B", "A", "E"],
        "name": ["Beta", "Beta", None, "Alpha", "Alpha", None],
    })
    scanner = StrategyEngine()
    scanner._strategies["test"] = _strategy(
        meta={"id": "test", "order_by": "name", "descending": descending, "limit": 5},
        basic_filter={"enabled": False},
    )
    for current in (rows, rows.reverse()):
        context = StrategyDataContext("stock", "1d", date(2024, 1, 2), current=current)
        result = scanner.run("test", context)
        assert [row["symbol"] for row in result.rows] == expected


@pytest.mark.parametrize(("column", "descending", "winner"), [
    ("symbol", False, "A"), ("symbol", True, "C"),
    ("name", False, "B"), ("name", True, "A"),
])
@pytest.mark.parametrize("weights", [{}, {"close": 0.}])
def test_text_order_matches_scanner_and_first_fill(column, descending, winner, weights):
    from app.backtest.matrix import build_matrix_score
    from app.strategy.engine import StrategyDataContext

    start = date(2024, 1, 2)
    panel = pl.DataFrame([
        {"symbol": sym, "name": name, "date": start + timedelta(days=i),
         "open": 10., "high": 10., "low": 10., "close": 10., "amount": 1000., "volume": 1000.}
        for sym, name in [("A", "Beta"), ("B", "Alpha"), ("C", None), ("D", "Gamma")]
        for i in range(3)
    ])
    strategy = _strategy(filter_fn=lambda frame, params: pl.col("symbol") != "D")
    strategy.meta.update(order_by=column, descending=descending, scoring=weights)
    scanner = StrategyEngine()
    scanner._strategies["test"] = strategy
    today = panel.filter(pl.col("date") == start)
    assert scanner.run("test", StrategyDataContext("stock", "1d", start, current=today)).rows[0]["symbol"] == winner

    engine = BacktestEngine(repo=_RepoStub())
    engine.load_panel_for_backtest = lambda *args, **kwargs: panel
    service = StrategyBacktestService(engine, _StrategyEngineStub(strategy))
    result = service.run(StrategyBacktestConfig(
        strategy_id="test", symbols=None, start=start, end=start + timedelta(days=2),
        matching="close_t", max_positions=1,
    ))
    assert result.error is None
    assert result.trades[0]["symbol"] == winner

    candidates = (panel["symbol"] != "D") & ((panel["date"] == start) | (panel["symbol"] != "A"))
    scored = service._apply_score(panel, strategy, {}, candidates)
    assert scored.drop("score").equals(panel)
    market = build_market_data_matrix(panel)
    scores = build_matrix_score(
        market, candidates.to_numpy().reshape(4, 3).T, weights, column, descending, fallback=np.zeros(market.shape),
    )
    np.testing.assert_array_equal(scores, scored["score"].to_numpy().reshape(4, 3).T)
    assert scores[0, 3] == 0 and scores[1, 0] == 0
    assert scores[1].max() == (1 if column == "name" else 2)


def test_weighted_score_has_priority_over_text_order_with_missing_field_fallback():
    frame = pl.DataFrame({"symbol": ["A", "B"], "date": [date(2024, 1, 2)] * 2, "close": [20., 10.]})
    strategy = _strategy(meta={"order_by": "symbol", "descending": False, "scoring": {"close": 1.}})
    scored = StrategyBacktestService._apply_score(frame, strategy, {})
    assert scored["score"].to_list() == [100., 0.]
    fallback = StrategyBacktestService._apply_score(frame.drop("close"), strategy, {})
    assert fallback.sort("score")["symbol"].to_list() == ["A", "B"]


@pytest.mark.parametrize("use_history", [False, True])
@pytest.mark.parametrize(("descending", "winner"), [(True, "A"), (False, "B")])
def test_overlay_and_score_order_select_same_stock_as_scanner(descending, winner, use_history):
    from app.strategy.engine import StrategyDataContext, StrategyEngine

    start = date(2024, 1, 2)
    panel = pl.DataFrame([
        {"symbol": sym, "name": sym, "date": start + timedelta(days=day),
         "open": 10., "high": 10., "low": 10., "close": 10., "amount": 1000.,
         "volume": 1000., "x": x, "y": y, "eligible": eligible}
        for sym, x, y, eligible in [("A", 2., 0., 1), ("B", 0., 1., 1), ("C", 100., 0., 0)]
        for day in range(3)
    ])
    weights = {"x": 0.6, "y": 0.4}
    strategy = _strategy(meta={"id": "test", "name": "test", "scoring": weights,
                               "order_by": "score", "descending": descending, "params": []})
    if use_history:
        strategy.execution_backend = "python_history_legacy"
        strategy.filter_history_fn = lambda frame, params: frame
        strategy.filter_fn = None
    overrides = {"overlay_filter": [{"left": "eligible", "op": "==", "right": "1"}],
                 "score_min": 30, "score_max": 70}
    scanner = StrategyEngine()
    scanner._strategies["test"] = strategy
    today = panel.filter(pl.col("date") == start)
    screen = scanner.run("test", StrategyDataContext("stock", "1d", start, current=today, history=today),
                         overrides=overrides)
    assert screen.rows[0]["symbol"] == winner
    assert screen.scores == pytest.approx({"A": 60., "B": 40.})

    class MatrixEngine(_EngineStub):
        def simulate_market_matrix(self, matrix, config, *args, **kwargs):
            self.sim_matrix = matrix
            return BacktestEngine(repo=self.repo).simulate_market_matrix(matrix, config, *args, **kwargs)

    service = StrategyBacktestService(MatrixEngine(panel), _StrategyEngineStub(strategy))
    result = service.run(StrategyBacktestConfig(
        strategy_id="test", symbols=None, start=start, end=start + timedelta(days=2),
        matching="close_t", mode="position", overrides=overrides, max_positions=1,
    ))
    assert result.error is None
    assert result.trades[0]["symbol"] == winner
    scores = service.engine.sim_matrix.score
    assert scores[0, :2].tolist() == pytest.approx([60., 40.])


@pytest.mark.parametrize("mode", ["filter", "filter_and_score", "eager", "batch", "history", "order_by"])
def test_ma20_bias_in_scan_and_backtest(mode):
    from app.strategy.engine import StrategyDataContext

    day = date(2026, 11, 23)
    panel = pl.DataFrame({
        "date": [day] * 5, "symbol": ["A", "B", "C", "D", "E"],
        "close": [11., 12., 8., 9., 10.], "ma20": [10., 10., 10., None, 0.],
    })
    use_score = mode in {"filter_and_score", "eager", "batch"}
    strategy = _strategy(
        meta={
            "id": "test", "name": "test", "params": [],
            "scoring": {"ma20_bias": 1.0} if use_score else {},
            "order_by": "ma20_bias" if mode == "order_by" else "score",
        },
        basic_filter={"enabled": False},
        filter_fn=lambda df, params: pl.col("ma20_bias") > 0,
    )
    if mode == "history":
        strategy.execution_backend = "python_history_legacy"
        strategy.required_features = frozenset({"ma20_bias"})
        strategy.filter_history_fn = lambda df, params: df.filter(pl.col("ma20_bias") > 0)
        strategy.filter_fn = None
    elif mode == "order_by":
        strategy.filter_fn = lambda df, params: pl.col("close") > 10
    elif mode == "eager":
        strategy.filter_fn = lambda df, params: df["ma20_bias"] > 0
    elif mode == "batch":
        strategy.filter_backtest_fn = lambda df, params: df.filter(pl.col("ma20_bias") > 0)

    scanner = StrategyEngine()
    scanner._strategies["test"] = strategy
    screen = scanner.run("test", StrategyDataContext("stock", "1d", day, current=panel, history=panel))
    service = StrategyBacktestService(_EngineStub(panel), _StrategyEngineStub(strategy))
    scored, mask, _, _ = service._evaluate_panel_decisions(panel, strategy, {}, {}, {}, [], [])
    selected = scored.filter(mask)
    assert set(selected["symbol"]) == {row["symbol"] for row in screen.rows} == {"A", "B"}
    if use_score or mode == "order_by":
        assert screen.rows[0]["symbol"] == "B"
        assert selected.sort("score", descending=True)["symbol"][0] == "B"
    if use_score:
        assert screen.scores == pytest.approx({"A": 0., "B": 100.})
        assert selected["score"].to_list() == pytest.approx([0., 100.])
    assert "ma20_bias" not in panel.columns
    assert "ma20_bias" not in scored.columns


def test_batch_filter_uses_resolved_ma_bias_without_scoring():
    day = date(2026, 11, 23)
    panel = pl.DataFrame([
        {"symbol": symbol, "name": symbol, "date": day + timedelta(days=i),
         "open": price, "high": price, "low": price, "close": price, "ma20": 10.,
         "volume": 10000., "amount": 100000.}
        for symbol, price in [("A", 9.), ("B", 11.)] for i in range(3)
    ])
    strategy = _strategy(
        basic_filter={"enabled": False},
        filter_fn=lambda df, params: pl.col("ma20_bias") > 0,
        filter_backtest_fn=lambda df, params: df.filter(pl.col("ma20_bias") > 0),
    )
    engine = BacktestEngine(repo=None)
    engine.load_panel_for_backtest = lambda *args, **kwargs: panel
    service = StrategyBacktestService(engine, _StrategyEngineStub(strategy))
    result = service.run(StrategyBacktestConfig(
        strategy_id="test", symbols=None, start=day, end=day + timedelta(days=2),
        matching="open_t+1", mode="position", max_positions=1,
    ))
    assert result.error is None
    assert [trade["symbol"] for trade in result.trades] == ["B"]
    assert not strategy.required_features


def test_history_and_row_filters_both_apply_and_errors_stop_selection():
    panel = pl.DataFrame({"symbol": ["A", "B", "C"], "date": [date(2026, 11, 26)] * 3})
    strategy = _strategy(filter_history_fn=lambda frame, params: frame.head(2),
                         filter_fn=lambda frame, params: pl.col("symbol") == "B")
    service = StrategyBacktestService(_EngineStub(panel), _StrategyEngineStub(strategy))
    mask = service._build_candidate_filter_mask(panel, strategy, {})
    assert panel.filter(mask)["symbol"].to_list() == ["B"]

    def failed_history(frame, params):
        raise RuntimeError("missing history")

    strategy.filter_history_fn = failed_history
    with pytest.raises(ValueError, match="missing history"):
        service._build_candidate_filter_mask(panel, strategy, {})


@pytest.mark.parametrize("eager", [True, False])
def test_row_filter_uses_each_days_candidates_after_basic_filter(eager):
    start = date(2024, 1, 2)
    panel = pl.DataFrame([
        {"symbol": symbol, "date": start + timedelta(days=day), "close": close, "strength": strength}
        for day, values in enumerate(([2., 4., 100.], [20., 40., 1000.]))
        for symbol, close, strength in zip(["A", "B", "C"], [10., 10., 100.], values, strict=True)
    ])
    def row_filter(frame, params):
        mean = frame["strength"].mean() if eager else pl.col("strength").mean()
        return pl.col("strength") >= mean

    strategy = _strategy(filter_fn=row_filter)
    service = StrategyBacktestService(_EngineStub(panel), _StrategyEngineStub(strategy))
    _, candidate, _, _ = service._evaluate_panel_decisions(
        panel, strategy, {}, {}, {"price_max": 20.0}, [], [],
    )
    assert panel.filter(candidate)["symbol"].to_list() == ["B", "B"]


def test_daily_strategy_batch_filter_preserves_candidates_and_sells_at_next_open(tmp_path):
    (tmp_path / "test.py").write_text(
        """import polars as pl

META = {"id": "test", "name": "Batch test", "basic_filter": {"enabled": False}}
MAX_HOLD_DAYS = 1

def filter(df, params):
    return pl.col("symbol") == "600000.SH"

def filter_backtest(df, params):
    return df.filter(pl.col("symbol") == "600000.SH")
""",
        encoding="utf-8",
    )
    friday, monday, tuesday = date(2026, 11, 20), date(2026, 11, 23), date(2026, 11, 24)
    panel = pl.DataFrame([
        {"symbol": symbol, "name": symbol, "date": day, "open": opening, "high": opening + .2,
         "low": opening - .1, "close": opening + .1, "volume": 1000., "amount": 100000.,
         "signal_limit_up": False, "signal_limit_down": False}
        for symbol in ("600000.SH", "600001.SH")
        for day, opening in ((friday, 10.), (monday, 11.), (tuesday, 12.))
    ])
    strategy_engine = StrategyEngine(strategy_dirs=[tmp_path])
    strategy = strategy_engine.get("test")
    assert callable(strategy.filter_backtest_fn)
    engine = BacktestEngine(repo=None)  # type: ignore[arg-type]
    engine.load_panel_for_backtest = lambda *args, **kwargs: panel  # type: ignore[method-assign]
    service = StrategyBacktestService(engine, strategy_engine)
    basic = pl.Series([True, False, True, True, True, True])
    batch = service._build_candidate_filter_mask(panel, strategy, {}, basic)
    one_day = _strategy(filter_fn=strategy.filter_fn)
    assert batch.equals(service._build_candidate_filter_mask(panel, one_day, {}, basic))

    result = service.run(StrategyBacktestConfig(
        strategy_id="test", symbols=None, start=friday, end=tuesday, mode="position",
        entry_fill="open_t", exit_fill="open_t+1", max_positions=1,
    ))
    assert result.error is None
    assert [(trade["entry_date"], trade["exit_date"], trade["exit_reason"]) for trade in result.trades] == [
        (str(friday), str(monday), "max_hold"),
    ]
    assert result.trades[0]["exit_price"] == pytest.approx(11.0)
