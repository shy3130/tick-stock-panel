"""全量模拟 (full mode) 尾部执行回归测试。"""
from __future__ import annotations

from datetime import date, timedelta

import polars as pl

from app.backtest.engine import BacktestEngine, MatcherConfig


def _panel_with_tail(symbols: list[str], n_data_days: int) -> pl.DataFrame:
    start = date(2024, 1, 1)
    rows = []
    for sym in symbols:
        for i in range(n_data_days):
            px = 10.0 + i
            rows.append({
                "symbol": sym,
                "date": start + timedelta(days=i),
                "open": px,
                "high": px,
                "low": px,
                "close": px,
                "volume": 100_000,
                "signal_limit_up": False,
                "signal_limit_down": False,
            })
    return pl.DataFrame(rows).sort(["symbol", "date"])


def test_full_simulation_executes_signal_at_tail():
    """信号集中在正式区间最后一天时, tail 数据应允许次日开盘买入并按策略退出。"""
    n_days = 6
    panel = _panel_with_tail(["A"], n_days + 3)

    start = date(2024, 1, 1)
    end = start + timedelta(days=n_days - 1)
    entry_vals = []
    for row in panel.select(["symbol", "date"]).iter_rows(named=True):
        entry_vals.append(row["date"] == end)
    entry_mask = pl.Series(entry_vals, dtype=pl.Boolean)
    exit_mask = pl.Series([False] * len(panel), dtype=pl.Boolean)

    result = BacktestEngine(repo=None).simulate_independent_candidates(  # type: ignore[arg-type]
        panel,
        entry_mask,
        exit_mask,
        MatcherConfig(matching="open_t+1", fees_pct=0, slippage_bps=0, max_hold_days=2),
    )

    assert not result.stats.get("error"), f"unexpected error: {result.stats.get('error')}"
    assert result.stats.get("full_kind") == "candidate_execution"
    assert result.stats.get("n_candidates") == 1
    assert result.stats.get("n_trades") == 1
    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.entry_signal_date == str(end)
    assert trade.entry_date == str(end + timedelta(days=1))
    assert trade.exit_reason == "max_hold"


def test_lightweight_independent_market_matrix_preserves_stats(monkeypatch):
    """Optimizer trial policy (include_curves=False) keeps full-mode return/risk metrics intact."""
    import numpy as np
    from app.backtest.engine import SimulationOptions
    from app.backtest.matrix import build_market_matrix

    n_days = 12
    panel = _panel_with_tail(["A", "B"], n_days)
    dates = panel["date"].unique().sort().to_list()
    entries = panel["date"].is_in(dates[:6])
    exits = pl.Series([False] * len(panel), dtype=pl.Boolean)
    cfg = MatcherConfig(matching="close_t", fees_pct=0, slippage_bps=0, max_hold_days=5)

    engine = BacktestEngine(repo=None)  # type: ignore[arg-type]
    matrix = build_market_matrix(panel, entries, exits)
    full = engine.simulate_independent_market_matrix(matrix, int(entries.sum()), cfg)

    def unexpected(_pnls):
        raise AssertionError("Monte Carlo should not run")

    monkeypatch.setattr(BacktestEngine, "_mc_drawdown_percentiles", unexpected)
    light = engine.simulate_independent_market_matrix(
        matrix,
        int(entries.sum()),
        cfg,
        options=SimulationOptions(
            include_monte_carlo=False,
            include_curves=False,
            include_trades=False,
            include_per_symbol_stats=False,
            include_return_distribution=False,
        ),
    )

    assert light.equity_curve == []
    assert light.drawdown_curve == []
    for name in ("total_return", "annual_return", "max_drawdown", "sharpe", "sortino"):
        assert name in full.stats
        assert light.stats[name] == full.stats[name]
    assert np.isfinite(full.stats["total_return"])


def test_run_full_simulation_distributes_forward_returns_across_active_days():
    """Fallback _run_full_simulation compounds true daily active cohort returns, not N-day horizon daily."""
    from types import SimpleNamespace

    from app.backtest.strategy import StrategyBacktestService

    n_days = 20
    start = date(2024, 1, 1)
    panel = pl.DataFrame([
        {
            "symbol": "A",
            "date": start + timedelta(days=i),
            "open": 10.0 * (1.01**i),
            "high": 10.0 * (1.01**i),
            "low": 10.0 * (1.01**i),
            "close": 10.0 * (1.01**i),
        }
        for i in range(n_days)
    ])
    entries = pl.Series([i < 15 for i in range(n_days)], dtype=pl.Boolean)
    svc = StrategyBacktestService(engine=BacktestEngine(repo=None), strategy_engine=SimpleNamespace())  # type: ignore[arg-type]
    svc.engine.repo = SimpleNamespace(get_index_daily=lambda *args, **kwargs: pl.DataFrame())

    res = svc._run_full_simulation(panel, entries, holding_days=5)
    assert (1.01**18) - 1.0 - 1e-4 <= res.stats["total_return"] <= (1.01**19) - 1.0 + 1e-4