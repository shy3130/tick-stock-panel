"""Exercise the host bindings without a data store or any personal extension."""

from datetime import date
from unittest.mock import patch

import numpy as np
import polars as pl
import pytest
from app.backtest import guards, matrix, optimizer, robust_optimizer
from app.backtest.shared_research import HAS_SHARED_RESEARCH
from app.factors import dsl, py_expr, registry
from app.strategy import custom_signals, scoring
from tivelo_backtest.legacy import optimizer as grid
from tivelo_backtest.legacy import robust_optimizer as robust
from tivelo_backtest.research import matrix_features, matrix_selection


def test_shared_algorithms_keep_host_interfaces():
    from tivelo_backtest.research import catalog, signals
    from tivelo_backtest.research import dsl as parser
    from tivelo_backtest.research import scoring as weights

    assert optimizer.expand_param_grid is grid.expand_param_grid
    assert guards.validate_primary_objective is grid.validate_primary_objective
    assert robust_optimizer.robust_score is robust.robust_score
    assert dsl.DslError is parser.DslError
    assert registry.FactorSpec is catalog.FactorSpec
    assert scoring.effective_scoring is weights.effective_scoring
    assert custom_signals.resolve_column is signals.resolve_column
    assert not py_expr.compile_python_expression("import math").ok
    assert not py_expr.compile_python_expression("ctx.col('close')._private").ok


def test_engine_and_host_share_cache_and_custom_feature_resolution():
    frame = pl.DataFrame(
        {
            "symbol": ["A", "B"],
            "date": [date(2025, 3, 3)] * 2,
            **{name: [8.0, 12.0] for name in ("open", "high", "low", "close", "volume")},
        }
    )
    data = matrix.build_market_data_matrix(frame)
    cache = matrix.MatrixComputeCache(max_bytes=65536)
    with cache.activate(data):
        assert matrix_features.active_matrix_compute_cache() is cache
        avg = matrix.rolling_mean(data.close, 1)
        assert matrix_features.rolling_mean(data.close, 1) is avg
        with patch.object(matrix, "matrix_feature", return_value=data.close) as resolve:
            scores = matrix.build_matrix_score(
                data,
                np.ones(data.shape, dtype=bool),
                {"local": 1.0},
                None,
                True,
                fallback=np.zeros(data.shape),
            )
        resolve.assert_called_once_with(data, "local")
        assert scores.tolist() == [[0.0, 100.0]]
    assert matrix_features.active_matrix_compute_cache() is None
    cache.close()


@pytest.mark.skipif(not HAS_SHARED_RESEARCH, reason="Requires the shared research kernels")
def test_research_delegation_keeps_io_in_the_host():
    from app.backtest import (
        dynamic_daily,
        evidence,
        factor,
        mining_runtime,
        price_basis,
        walkforward,
    )
    from app.backtest import entry_filtering as filters
    from app.backtest import fundamentals as financials
    from app.backtest import guardian as diagnostics
    from app.backtest import mining as search
    from app.backtest import regime_alignment as regimes
    from app.backtest import stats_v2 as statistics
    from tivelo_backtest.legacy import daily_prices
    from tivelo_backtest.research import (
        calendar_folds,
        causality,
        entry_filtering,
        factor_metrics,
        fundamentals,
        guardian,
        mining,
        regime_alignment,
        stats_v2,
    )

    assert matrix.apply_time_masks is matrix_selection.apply_time_masks
    assert dynamic_daily.exact_execution_prices is daily_prices.exact_execution_prices
    assert price_basis.BackwardAdjustment.matrix is daily_prices.BackwardAdjustment.matrix
    assert factor.FactorBacktestService._calc_ic is factor_metrics.FactorMetrics._calc_ic
    assert mining_runtime._factor_metric is factor_metrics._factor_metric
    assert financials.build_fundamental_matrices is fundamentals.build_fundamental_matrices
    assert search.compute_rank_correlation is mining.compute_rank_correlation
    assert search.MiningService.__module__ == "app.backtest.mining"
    assert diagnostics.evaluate_check is guardian.evaluate_check
    assert statistics.newey_west_t is stats_v2.newey_west_t
    assert walkforward.generate_folds is calendar_folds.generate_folds
    assert regimes.align_regime_t_minus_one is regime_alignment.align_regime_t_minus_one
    assert filters.stock_pass is entry_filtering.stock_pass
    assert evidence.audit_matrix is causality.audit_matrix
    assert evidence.audit_frame is causality.audit_frame


def test_research_template_reaches_the_shared_engine_via_the_safe_matrix_api():
    from pathlib import Path

    from app.strategy.engine import StrategyEngine
    from tivelo_backtest.legacy.factor_rank import FactorRankResearchMatrixStrategy

    path = Path(matrix.__file__).resolve().parents[1] / "strategy/research/factor_rank_research.py"
    loaded = StrategyEngine._load_file(path)
    assert loaded.meta["research_only"] is True
    assert isinstance(loaded.matrix_strategy, FactorRankResearchMatrixStrategy)
    assert loaded.matrix_strategy.required_fields_for_params({"scoring": {"ma20": 1.0}}) == {"ma20"}
