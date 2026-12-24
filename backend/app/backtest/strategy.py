"""策略回测服务 — 复用 StrategyDef 体系做全周期回测。

核心优化: 向量化 filter_fn，不逐日调用 StrategyEngine.run()。
"""
from __future__ import annotations

import gc
import hashlib
import json
import logging
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from pathlib import Path
from typing import Literal

import numpy as np
import polars as pl
from tivelo_backtest.legacy import minute_strategy
from tivelo_backtest.research.matrix import LEGACY_PRICE_SCALE
from tivelo_backtest.research.panel_selection import apply_panel_score, panel_signal_mask
from tivelo_contracts.errors import ErrorCode, TiveloError

from app.backtest.benchmark import BENCHMARK_SYMBOL, benchmark_stats
from app.backtest.dynamic_daily import REPLAY_SCALE, current_replay
from app.backtest.engine import (
    BacktestEngine,
    MatcherConfig,
    SimResult,
    SimulationOptions,
    history_load_start,
)
from app.backtest.entry_inputs import EntryFilters, EntryInputData
from app.backtest.fundamentals import FUNDAMENTAL_FACTOR_NAMES
from app.backtest.matrix import (
    MarketDataMatrix,
    MatrixCacheProfile,
    MatrixComputeCache,
    MatrixPipelineConfig,
    MatrixPrewarmCancelledError,
    MatrixStrategyPipeline,
    PanelMatrixEncoding,
    apply_time_masks,
    build_market_matrix,
    build_market_matrix_from_encoding,
    build_market_matrix_from_signals,
    encode_panel_matrix,
    slice_market_data_matrix,
    slice_signal_matrix,
)
from app.backtest.minute_replay import (
    MinuteSignalReplayer,
    minute_panel_start,
    minute_replay_feature_plan,
)
from app.backtest.minute_trigger import (
    build_minute_entry_reference,
    unsupported_minute_exit_signals,
)
from app.backtest.price_basis import BacktestPriceBasis, BackwardAdjustment
from app.backtest.shared_research import HAS_SHARED_RESEARCH
from app.config import settings
from app.enriched_generation import EnrichedGenerationUnavailableError
from app.factors.registry import RAW_CLOSE_FACTORS, factor_dependencies
from app.indicators.pipeline import (
    ENRICHED_STORAGE_COLS,
    INDICATOR_COLUMNS,
    LIMIT_SIGNAL_OUTPUTS,
    get_signal_dependencies,
)
from app.services.engine_jobs.daily_snapshot import DailySnapshotRef
from app.strategy.engine import StrategyDataContext, StrategyDef, StrategyEngine
from app.strategy.scoring import (
    MA_BIAS_FACTORS,
    effective_scoring,
    effective_scoring_directions,
    materialize_scoring_columns,
    scoring_dependencies,
    scoring_value_expr,
    scoring_warmup_bars,
)

logger = logging.getLogger(__name__)

_EXECUTION_COLUMNS = frozenset({
    "symbol", "date", "open", "high", "low", "close", "volume",
    "name", "score", "signal_limit_up", "signal_limit_down",
})
_LIMIT_BASE_COLUMNS = frozenset({"raw_close", "raw_high", "raw_low"})
_INSTRUMENT_COLUMNS = frozenset({"name", "total_shares", "float_shares"})


def validate_minute_backtest_coverage(
    strategy: StrategyDef, repo, start: date, asset_type: str,
) -> None:
    """页面与 AI 工具共用分钟回测前置检查，不改变逐日回放的缺分区语义。"""
    if strategy.execution_backend != "minute_filter":
        return
    if asset_type not in {"stock", "etf"}:
        raise ValueError("分钟策略回测仅支持 A 股和 ETF")
    if asset_type == "etf" and "etf" not in getattr(strategy, "meta", {}).get("asset_types", ()):
        raise ValueError("该分钟策略未声明支持 ETF，请选择 ETF 分钟策略")
    if repo is None:
        raise ValueError("行情仓库未注入，无法检查分钟K覆盖范围")
    if asset_type == "etf":
        dates = repo.list_minute_dates(date.min, date.max, "etf")
        if not dates or start < dates[0]:
            hint = f"最早到 {dates[0]}" if dates else "暂无数据"
            raise ValueError(f"本地 ETF 分钟K{hint}，无法覆盖回测起始日 {start}，请先同步 ETF 分钟K")
        return
    earliest = repo.earliest_minute_date()
    if earliest is None or start < earliest:
        have = f"最早到 {earliest}, " if earliest else ""
        raise ValueError(
            f"本地分钟K{have}无法覆盖回测起始日 {start}。"
            "请先用「扩展分钟K历史」拉取更多数据, 或缩小回测区间"
        )


@dataclass(frozen=True)
class FeaturePlan:
    required_features: frozenset[str]
    required_signals: frozenset[str]
    warmup_bars: int


@dataclass(frozen=True)
class ResolvedFeaturePlan:
    base_columns: frozenset[str]
    intermediate_columns: frozenset[str]
    indicator_columns: frozenset[str]
    signal_columns: frozenset[str]
    matrix_columns: frozenset[str]
    instrument_columns: frozenset[str]
    warmup_bars: int
    full_feature_fallback: bool = False
    execution_backend: str = "polars_expr"
    # 财务因子列不落 enriched 存储, 由 engine 在加载口按公告日门控附加。
    fundamental_columns: frozenset[str] = frozenset()


def _merge_resolved_feature_plans(
    plans: list[ResolvedFeaturePlan],
) -> ResolvedFeaturePlan:
    if not plans:
        raise ValueError("cannot merge an empty feature plan list")
    backends = {plan.execution_backend for plan in plans}
    if len(backends) != 1:
        raise ValueError("shared preparation requires a single execution backend")

    def _union(field: str) -> frozenset[str]:
        merged: set[str] = set()
        for plan in plans:
            merged.update(getattr(plan, field))
        return frozenset(merged)

    return ResolvedFeaturePlan(
        base_columns=_union("base_columns"),
        intermediate_columns=_union("intermediate_columns"),
        indicator_columns=_union("indicator_columns"),
        signal_columns=_union("signal_columns"),
        matrix_columns=_union("matrix_columns"),
        instrument_columns=_union("instrument_columns"),
        warmup_bars=max(plan.warmup_bars for plan in plans),
        full_feature_fallback=any(plan.full_feature_fallback for plan in plans),
        execution_backend=backends.pop(),
        fundamental_columns=_union("fundamental_columns"),
    )


# 叠加条件 → numpy 元素级运算符 (与 custom_signals._OP_BUILDERS 同集;
# matrix 路径在 float 数组上评估, NaN 一律视为不命中)
_OVERLAY_NP_OPS = {
    ">": np.greater, ">=": np.greater_equal,
    "<": np.less, "<=": np.less_equal,
    "==": np.equal, "!=": np.not_equal,
}


def _overlay_numeric_fields(overrides: dict) -> set[str]:
    """叠加条件 (overlay_filter) 引用的数值字段集合, 含 field: 右值引用。

    matrix 路径专用: 矩阵 fields 是 float 数组, 字符串扩展列进不了矩阵 —
    引用字符串字段时抛 ValueError (保存期校验已拦, 这里是运行期双保险)。
    """
    conditions = (overrides or {}).get("overlay_filter")
    if not isinstance(conditions, list) or not conditions:
        return set()
    from app.factors.ext_factors import ext_string_fields

    string_fields = ext_string_fields()
    fields: set[str] = set()
    for i, c in enumerate(conditions):
        if not isinstance(c, dict):
            raise ValueError(f"第 {i+1} 个叠加条件格式错误")
        left = str(c.get("left", ""))
        if left in string_fields:
            raise ValueError(
                f"第 {i+1} 个叠加条件: matrix_native 策略不支持字符串字段 {left!r}"
            )
        fields.add(left)
        right = c.get("right")
        if isinstance(right, str) and right.startswith("field:"):
            col = right[len("field:"):]
            if col in string_fields:
                raise ValueError(
                    f"第 {i+1} 个叠加条件: matrix_native 策略不支持字符串字段引用 {col!r}"
                )
            fields.add(col)
    return fields


class StrategyDependencyResolver:
    """Resolve all backtest field dependencies once before loading market data."""

    def resolve(
        self,
        strategy: StrategyDef,
        *,
        params: dict,
        basic_filter: dict,
        entry_signals: list[str],
        exit_signals: list[str],
        overrides: dict | None = None,
        minute_fill: bool = False,
        asset_type: str = "stock",
    ) -> ResolvedFeaturePlan:
        overrides = overrides or {}
        basic_filter = _basic_filter_for_asset(basic_filter, asset_type)
        if strategy.execution_backend == "matrix_native":
            return self._resolve_matrix_native(
                strategy,
                params=params,
                basic_filter=basic_filter,
                overrides=overrides,
            )

        required_features = set(strategy.required_features)
        required_signals = {
            _normalize_signal_name(signal)
            for signal in [*entry_signals, *exit_signals]
            if signal
        }
        required_signals.update({"signal_limit_up", "signal_limit_down"})

        scoring = effective_scoring(strategy.meta.get("scoring"), overrides)
        required_features.update(scoring_dependencies(scoring))
        order_by = strategy.meta.get("order_by")
        if order_by and order_by != "score":
            required_features.add(str(order_by))

        required_features.update(_basic_filter_dependencies(basic_filter))
        filter_features, filter_resolved = _filter_dependencies(strategy, params)
        required_features.update(filter_features)
        bias_fields = MA_BIAS_FACTORS.intersection(required_features)
        if bias_fields:
            required_features.update(factor_dependencies(bias_fields))
        embedded_signals = {
            feature
            for feature in required_features
            if feature.startswith(("signal_", "csg_"))
        }
        required_signals.update(embedded_signals)
        required_features.difference_update(embedded_signals)

        full_fallback = bool(strategy.filter_history_fn and not strategy.required_features)
        full_fallback = full_fallback or not filter_resolved
        signal_dependencies = get_signal_dependencies()
        if full_fallback:
            logger.warning(
                "strategy %s has dynamic Python dependencies without REQUIRED_FEATURES; "
                "backtest falls back to full feature computation",
                strategy.meta.get("id", "<unknown>"),
            )
            required_features.update(INDICATOR_COLUMNS)
            # 动态依赖策略同样可能引用 instruments 股本列 (如 float_shares)
            # — 全量兜底语义下一并加载, 代价是多两列 join。
            required_features.update(_INSTRUMENT_COLUMNS - {"name"})
            required_signals.update(signal_dependencies)
            required_signals.update(LIMIT_SIGNAL_OUTPUTS)

        unknown_signals = required_signals - set(signal_dependencies) - set(LIMIT_SIGNAL_OUTPUTS)
        if unknown_signals:
            raise ValueError(f"策略引用了不存在的信号: {sorted(unknown_signals)}")
        for signal in required_signals:
            required_features.update(signal_dependencies.get(signal, ()))

        indicator_columns = frozenset(required_features & set(INDICATOR_COLUMNS))
        base_columns = _resolve_base_columns(required_features | set(_EXECUTION_COLUMNS))
        # 涨跌停族: 显式请求连板/判定价列, 或引用了判定价的自定义信号
        # (signal_limit_* 等迁移定义) → 统一加载不复权三价。
        if (required_signals & set(LIMIT_SIGNAL_OUTPUTS)) or any(
            signal_dependencies.get(sig, frozenset())
            & {"limit_up_price", "limit_down_price"}
            for sig in required_signals
        ):
            base_columns = frozenset(set(base_columns) | set(_LIMIT_BASE_COLUMNS))

        instrument_columns = frozenset(required_features & set(_INSTRUMENT_COLUMNS))
        instrument_columns = frozenset(set(instrument_columns) | {"name"})
        matrix_columns = set(_EXECUTION_COLUMNS) | required_signals
        if minute_fill:
            indicator_columns = frozenset(set(indicator_columns) | {"ma5", "ma10", "ma20"})
            matrix_columns.update({"ma5", "ma10", "ma20"})
            base_columns = frozenset(set(base_columns) | {"close"})

        plan = FeaturePlan(
            required_features=frozenset(required_features),
            required_signals=frozenset(required_signals),
            warmup_bars=max(60, int(strategy.lookback_days or 1), scoring_warmup_bars(scoring)),
        )
        return ResolvedFeaturePlan(
            base_columns=base_columns,
            intermediate_columns=bias_fields,
            indicator_columns=indicator_columns,
            signal_columns=plan.required_signals,
            matrix_columns=frozenset(matrix_columns),
            instrument_columns=instrument_columns,
            warmup_bars=plan.warmup_bars,
            full_feature_fallback=full_fallback,
            execution_backend=strategy.execution_backend,
            fundamental_columns=frozenset(
                required_features & FUNDAMENTAL_FACTOR_NAMES
            ),
        )

    @staticmethod
    def _resolve_matrix_native(
        strategy: StrategyDef,
        *,
        params: dict,
        basic_filter: dict,
        overrides: dict,
    ) -> ResolvedFeaturePlan:
        if strategy.matrix_strategy is None:
            raise ValueError(
                f"matrix_native strategy {strategy.meta.get('id', '<unknown>')} "
                "must declare MATRIX_STRATEGY"
            )

        required_features = set(strategy.required_features)
        required_features.update(strategy.matrix_strategy.required_fields())
        parameter_fields = getattr(
            strategy.matrix_strategy,
            "required_fields_for_params",
            None,
        )
        parameter_scoring: dict[str, float] = {}
        if callable(parameter_fields):
            parameter_scoring = {
                str(name): 1.0
                for name in parameter_fields(params)
            }
            required_features.update(scoring_dependencies(parameter_scoring))
        required_features.update(_basic_filter_dependencies(basic_filter))
        scoring = effective_scoring(strategy.meta.get("scoring"), overrides)
        required_features.update(scoring_dependencies(scoring))
        order_by = strategy.meta.get("order_by")
        if order_by and order_by != "score":
            required_features.add(str(order_by))
        # 叠加条件字段并入矩阵列: 基础指标列来自 enriched 分区; ext_* 时序数值列
        # 由引擎在矩阵加载后按 (日期, 标的) 对齐注入, 供入场掩码按 (时间, 标的) 评估。
        overlay_fields = _overlay_numeric_fields(overrides)

        base_columns = _resolve_base_columns(required_features | set(_EXECUTION_COLUMNS))
        base_columns = frozenset(set(base_columns) | set(_LIMIT_BASE_COLUMNS))
        instrument_columns = frozenset(required_features & set(_INSTRUMENT_COLUMNS))
        instrument_columns = frozenset(set(instrument_columns) | {"name"})
        warmup_bars = max(
            60,
            int(strategy.matrix_strategy.required_warmup_bars(params)),
            scoring_warmup_bars(scoring),
            scoring_warmup_bars(parameter_scoring),
        )
        ext_columns = {field for field in required_features if field.startswith("ext_")}
        matrix_columns = set(base_columns) | set(instrument_columns) | overlay_fields | ext_columns | {
            "signal_limit_up",
            "signal_limit_down",
        }
        return ResolvedFeaturePlan(
            base_columns=base_columns,
            intermediate_columns=frozenset(),
            indicator_columns=frozenset(),
            signal_columns=frozenset({"signal_limit_up", "signal_limit_down"}),
            matrix_columns=frozenset(matrix_columns),
            instrument_columns=instrument_columns,
            warmup_bars=warmup_bars,
            full_feature_fallback=False,
            execution_backend="matrix_native",
            fundamental_columns=frozenset(
                required_features & FUNDAMENTAL_FACTOR_NAMES
            ),
        )


def build_matrix_cache_profile(
    strategy_engine: StrategyEngine,
    asset_type: str,
    *,
    requested_plan: ResolvedFeaturePlan | None = None,
    requested_forward_bars: int = 0,
    max_disk_bytes: int = 512 * 1024 * 1024,
) -> MatrixCacheProfile:
    """Merge registered matrix dependencies into one strategy-agnostic cache profile."""
    resolver = StrategyDependencyResolver()
    plans: list[ResolvedFeaturePlan] = []
    if requested_plan is not None:
        plans.append(requested_plan)
    forward_bars = max(0, int(requested_forward_bars))
    common_filter = {
        "enabled": True,
        "amount_min": 0.0,
        "turnover_min": 0.0,
        "market_cap_min": 0.0,
        "float_cap_min": 0.0,
        "exclude_st": True,
    }
    definitions = (
        strategy_engine.strategy_definitions()
        if hasattr(strategy_engine, "strategy_definitions")
        else ()
    )
    for strategy in definitions:
        if strategy.execution_backend != "matrix_native":
            continue
        if asset_type not in strategy.meta.get("asset_types", ["stock"]):
            continue
        if "1d" not in strategy.meta.get("timeframes", ["1d"]):
            continue
        params = StrategyEngine.resolve_params(strategy)
        for item in strategy.meta.get("params", []):
            if not isinstance(item, dict) or not item.get("id"):
                continue
            if item.get("type") in {"int", "float"} and item.get("max") is not None:
                params[str(item["id"])] = item["max"]
        plans.append(resolver.resolve(
            strategy,
            params=params,
            basic_filter={**dict(strategy.basic_filter or {}), **common_filter},
            entry_signals=strategy.entry_signals,
            exit_signals=strategy.exit_signals,
            overrides={},
            minute_fill=False,
            asset_type=asset_type,
        ))
        forward_bars = max(forward_bars, int(strategy.max_hold_days or 0))

    if not plans:
        raise ValueError(f"no matrix-native cache profile available for asset_type={asset_type!r}")
    merged = _merge_resolved_feature_plans(plans)
    # 扩展字段按当前策略及其请求日期现场注入, 不属于共享 parquet/mmap 缓存。
    fields = frozenset(
        name
        for name in (
            set(merged.base_columns) | set(merged.instrument_columns) | set(merged.matrix_columns)
        )
        if not name.startswith("ext_")
    )
    generation_payload = json.dumps(
        {
            "asset_type": asset_type,
            "fields": sorted(fields),
            "warmup_bars": merged.warmup_bars,
            "forward_bars": forward_bars,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    generation = hashlib.blake2b(
        generation_payload.encode("utf-8"),
        digest_size=12,
    ).hexdigest()
    return MatrixCacheProfile(
        field_columns=fields,
        warmup_bars=merged.warmup_bars,
        forward_bars=forward_bars,
        max_disk_bytes=int(max_disk_bytes),
        generation=generation,
    )


def prewarm_matrix_cache(
    engine: BacktestEngine,
    strategy_engine: StrategyEngine,
    *,
    asset_type: str,
    latest_date: date,
    years: int = 5,
    cancel_event: threading.Event | None = None,
) -> dict[str, object]:
    """Build the shared full-universe mmap outside a user backtest request."""
    if years <= 0:
        raise ValueError("matrix cache prewarm years must be positive")
    if cancel_event is not None and cancel_event.is_set():
        raise MatrixPrewarmCancelledError("matrix cache prewarm cancelled")
    profile = build_matrix_cache_profile(
        strategy_engine,
        asset_type,
        max_disk_bytes=settings.backtest_matrix_cache_max_mb * 1024 * 1024,
    )
    formal_start = date(max(1, latest_date.year - years + 1), 1, 1)
    coverage_start = history_load_start(engine, formal_start, asset_type, profile.warmup_bars)
    prewarm_columns = frozenset({
        "symbol",
        "date",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "raw_close",
        "raw_high",
    })
    plan = ResolvedFeaturePlan(
        base_columns=prewarm_columns,
        intermediate_columns=frozenset(),
        indicator_columns=frozenset(),
        signal_columns=frozenset(),
        matrix_columns=prewarm_columns,
        instrument_columns=frozenset({"name"}),
        warmup_bars=profile.warmup_bars,
        full_feature_fallback=False,
        execution_backend="matrix_native",
    )
    started = time.perf_counter()
    market = engine.load_market_data_matrix_for_backtest(
        None,
        coverage_start,
        latest_date,
        plan,
        asset_type=asset_type,
        cache_profile=profile,
        coverage_start=coverage_start,
        coverage_end=latest_date,
        cancel_event=cancel_event,
    )
    result = {
        "asset_type": asset_type,
        "start": coverage_start.isoformat(),
        "end": latest_date.isoformat(),
        "cache_status": market.cache_status,
        "cache_path": market.cache_path,
        "bytes": market.nbytes,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
    }
    del market
    return result


def _normalize_signal_name(signal: str) -> str:
    if signal.startswith(("signal_", "csg_")):
        return signal
    return f"signal_{signal}"


def _filter_dependencies(strategy: StrategyDef, params: dict) -> tuple[set[str], bool]:
    if strategy.filter_history_fn:
        return set(strategy.required_features), bool(strategy.required_features)
    if not strategy.filter_fn:
        return set(), True
    try:
        expr = strategy.filter_fn(pl.DataFrame(), params)
        if expr is None:
            return set(), True
        return set(expr.meta.root_names()), True
    except Exception as exc:
        logger.warning("strategy filter dependency resolution failed: %s", exc)
        return set(strategy.required_features), bool(strategy.required_features)


def _basic_filter_dependencies(config: dict) -> set[str]:
    if not config or not config.get("enabled", True):
        return set()
    dependencies = {"symbol", "close"}
    if any(config.get(key) is not None for key in ("amount_min", "amount_max")):
        dependencies.add("amount")
    if any(config.get(key) is not None for key in ("turnover_min", "turnover_max")):
        dependencies.add("turnover_rate")
    if any(config.get(key) is not None for key in ("market_cap_min", "market_cap_max")):
        dependencies.add("total_shares")
    if any(config.get(key) is not None for key in ("float_cap_min", "float_cap_max")):
        dependencies.add("float_shares")
    if config.get("exclude_st"):
        dependencies.add("name")
    return dependencies


_SHARE_CAP_FILTER_KEYS = (
    "market_cap_min",
    "market_cap_max",
    "float_cap_min",
    "float_cap_max",
)

# 换手率界同样依赖股本派生字段 (turnover_rate ← float_shares):
# 非股票资产 (etf/index) 没有股本数据, 若保留非 None 的换手率界,
# _basic_filter_dependencies 会解析出 turnover_rate 字段需求,
# 矩阵缓存档构建时因无 float_shares 而失败 (matrix turnover_rate requires
# float_shares)。与市值界同一族问题, 必须一并中和。
_TURNOVER_FILTER_KEYS = (
    "turnover_min",
    "turnover_max",
)

# 股票专属的价格界与板块过滤对非股票资产同样不可满足 (#215):
# ETF 单价普遍 0.5~7 元, 会被 price_min=3 整列误杀; boards 按股票代码
# 前缀匹配, ETF 代码不属于任何板块 → 掩码全 False, 静默零信号。
_STOCK_ONLY_FILTER_KEYS = (
    *_SHARE_CAP_FILTER_KEYS,
    *_TURNOVER_FILTER_KEYS,
    "price_min",
    "price_max",
    "boards",
)


def _basic_filter_for_asset(basic_filter: dict, asset_type: str) -> dict:
    """非股票资产没有股本数据 (etf/index 维表只有 symbol/name), 市值、流通
    市值与换手率界对它们既无意义也不可满足: 依赖解析与运行期过滤前先置
    None。价格界 (price_min/max) 与板块过滤 (boards) 是股票专属口径, 对
    ETF 同样不可满足, 一并中和, 否则入场候选在运行期被静默清零 (#215)。

    置 None 后: 依赖解析不再产出 total_shares/float_shares/turnover_rate
    需求; polars 侧有列守卫 (engine._basic_filter_expr), 矩阵侧
    _optional_field 对缺失字段返回全 NaN 且 _apply_bound 跳过全 NaN 界。
    """
    if asset_type == "stock" or not basic_filter:
        return basic_filter
    sanitized = dict(basic_filter)
    for key in _STOCK_ONLY_FILTER_KEYS:
        sanitized[key] = None
    return sanitized


def _resolve_base_columns(features: set[str]) -> frozenset[str]:
    storage = set(ENRICHED_STORAGE_COLS)
    base = {"symbol", "date"} | (features & storage)
    if quote_factors := features & RAW_CLOSE_FACTORS:
        base.update(factor_dependencies(quote_factors))
    close_indicators = set(INDICATOR_COLUMNS) - {
        "atr_14", "amplitude", "kdj_k", "kdj_d", "kdj_j",
        "vol_ma5", "vol_ma10", "vol_ratio_5d",
    }
    if features & close_indicators:
        base.add("close")
    if features & {"atr_14", "amplitude", "kdj_k", "kdj_d", "kdj_j"}:
        base.update({"high", "low", "close"})
    if features & {"vol_ma5", "vol_ma10", "vol_ratio_5d"}:
        base.add("volume")
    base.update({"open", "high", "low", "close", "volume"})
    return frozenset(base & storage)


@dataclass
class StrategyBacktestConfig:
    strategy_id: str
    symbols: list[str] | None
    start: date
    end: date
    params: dict | None = None
    overrides: dict | None = None
    # matching 为向后兼容入口; 显式传 entry_fill/exit_fill 时以二者为准。
    matching: Literal["close_t", "open_t", "open_t+1"] = "open_t+1"
    entry_fill: Literal["close_t", "open_t", "open_t+1"] | None = None
    exit_fill: Literal["close_t", "open_t+1", "signal_next_minute"] | None = None
    fees_pct: float = 0.0002
    commission_pct: float | None = None
    stamp_tax_pct: float | None = None
    slippage_bps: float = 5.0
    max_positions: int = 10
    max_exposure_pct: float = 1.0
    initial_capital: float = 1_000_000.0
    position_sizing: Literal["equal", "score_weight", "policy"] = "equal"
    # 自定义仓位策略: 注册表 id + 请求级参数覆盖 (合并 META 默认值后注入引擎)
    position_policy: str | None = None
    position_policy_params: dict | None = None
    mode: Literal["position", "full"] = "position"
    asset_type: str = "stock"
    holding_days: int = 5
    # 分钟K精确成交: 开启后用当日分钟K确定穿越价/VWAP (需 Pro+ 分钟K能力)
    minute_fill: bool = False
    # 市场环境过滤: {"states": ["strong",...], "min_score": 60}。
    # 强制 T-1: regime[T-1] 决定 entry[T](防未来函数)。None=不过滤。
    regime_filter: dict | None = None
    entry_filters: EntryFilters | None = None
    filter_data_version: str | None = None
    price_basis: BacktestPriceBasis = "qfq"
    snapshot: DailySnapshotRef | None = None
    audit_future_leak: bool = True
    entry_execution: Literal["post_auction"] | None = None

    def __post_init__(self) -> None:
        if self.asset_type == "etf":
            self.stamp_tax_pct = 0.0
        if self.price_basis not in ("qfq", "hfq", "dynamic"):
            raise ValueError("无效的策略回测复权方式")
        if self.entry_fill is None:
            self.entry_fill = self.matching
        if self.exit_fill is None:
            self.exit_fill = self.matching


def _resolve_position_policy(
    config: StrategyBacktestConfig,
) -> tuple[Callable[..., object] | None, dict | None]:
    """position_sizing="policy" 时解析用户仓位策略 → (compute, 合并参数)。

    每次回测解析一次 (注册表有目录签名缓存); 策略不存在/不可用直接抛
    ValueError — fail-closed 拒绝运行, 不静默回退等权 (见引擎侧兜底注释)。
    """
    if config.position_sizing != "policy" or not config.position_policy:
        return None, None
    from app.backtest import position_policies  # 按需导入: 默认路径零加载成本

    policy = position_policies.get_policy(settings.data_dir, config.position_policy)
    if policy is None:
        raise ValueError(f"仓位策略不存在或不可用: {config.position_policy}")
    defaults = {
        str(p.get("id")): p.get("default")
        for p in policy.params
        if isinstance(p, dict) and p.get("id")
    }
    merged = {**defaults, **(config.position_policy_params or {})}
    return policy.compute, merged


@dataclass
class StrategyBacktestResult:
    run_id: str
    config: dict
    stats: dict = field(default_factory=dict)
    equity_curve: list[dict] = field(default_factory=list)
    drawdown_curve: list[dict] = field(default_factory=list)
    benchmark_curve: list[dict] = field(default_factory=list)
    trades: list[dict] = field(default_factory=list)
    per_symbol_stats: list[dict] = field(default_factory=list)
    strategy_info: dict = field(default_factory=dict)
    factor_attribution: dict | None = None
    elapsed_ms: float = 0.0
    error: str | None = None
    evidence: dict | None = None


@dataclass(frozen=True)
class BacktestResultPolicy:
    """Explicit result contract for full backtests and lightweight optimizer trials."""

    required_stats: frozenset[str] | None = None
    include_monte_carlo: bool = True
    include_curves: bool = True
    include_trades: bool = True
    include_per_symbol_stats: bool = True
    include_return_distribution: bool = True
    include_benchmark: bool = True
    include_strategy_info: bool = True

    @classmethod
    def optimizer_trial(cls, objective: str) -> BacktestResultPolicy:
        return cls(
            # n_trades 恒保留: 引擎侧本就产出的计数 (include_trades 只裁交易列表),
            # 优化器交易数门槛 (guards.trades_ok) 依赖它, 缺席会被 fail-closed 误杀。
            required_stats=frozenset({str(objective), "n_trades"}),
            include_monte_carlo=str(objective).startswith("mc_maxdd_"),
            include_curves=False,
            include_trades=False,
            include_per_symbol_stats=False,
            include_return_distribution=False,
            include_benchmark=False,
            include_strategy_info=False,
        )

    def simulation_options(self) -> SimulationOptions:
        return SimulationOptions(
            include_monte_carlo=self.include_monte_carlo,
            include_curves=self.include_curves,
            include_trades=self.include_trades,
            include_per_symbol_stats=self.include_per_symbol_stats,
            include_return_distribution=self.include_return_distribution,
        )

    def select_stats(self, stats: dict) -> dict:
        if self.required_stats is None:
            return stats
        diagnostic = {
            "error",
            "timing_ms",
            "execution",
            "selection",
            "execution_backend",
            "shared_market_data",
            "shared_market_data_bytes",
            "shared_prepare_timing_ms",
            "matrix_data_cache_hit",
            "matrix_compute_cache",
            "market_matrix_shape",
            "market_matrix_bytes",
            "panel_rows",
            "panel_columns",
            "feature_columns",
            "full_feature_fallback",
        }
        keep = set(self.required_stats) | diagnostic
        return {key: value for key, value in stats.items() if key in keep}


def _factor_attribution_summary(
    snapshot: pl.DataFrame,
    trades: list,
) -> dict | None:
    """v1 因子归因: 入场信号日因子快照 x 成交盈亏, 对比盈利/亏损单因子均值。

    snapshot 来自 _apply_score 物化的候选行 (与评分同一条计算管线), 模拟结束后
    按 (symbol, 信号日) 关联成交。快照缺失、无可关联行或因子列全空时返回 None,
    归因失败不影响回测主结果。
    """
    factor_cols = [c for c in snapshot.columns if c not in ("symbol", "date")]
    if not factor_cols or not trades:
        return None
    normalized = snapshot.with_columns(
        pl.col("date").cast(pl.Utf8).str.slice(0, 10).alias("date")
    )
    symbols: list[str] = []
    days: list[str] = []
    pnls: list[float] = []
    for trade in trades:
        day = trade.entry_signal_date or trade.entry_date
        if day is None:
            continue
        symbols.append(trade.symbol)
        days.append(str(day)[:10])
        pnls.append(float(trade.pnl_pct))
    if not symbols:
        return None
    frame = pl.DataFrame({"symbol": symbols, "date": days, "pnl_pct": pnls})
    joined = frame.join(normalized, on=["symbol", "date"], how="left")
    win = joined.filter(pl.col("pnl_pct") > 0)
    lose = joined.filter(pl.col("pnl_pct") <= 0)
    factors: list[dict] = []
    for col in factor_cols:
        win_vals = win.get_column(col).drop_nulls().cast(pl.Float64)
        lose_vals = lose.get_column(col).drop_nulls().cast(pl.Float64)
        if win_vals.is_empty() and lose_vals.is_empty():
            continue
        factors.append({
            "factor": col,
            "win_mean": round(float(win_vals.mean()), 6) if not win_vals.is_empty() else None,
            "lose_mean": round(float(lose_vals.mean()), 6) if not lose_vals.is_empty() else None,
            "win_n": int(win_vals.len()),
            "lose_n": int(lose_vals.len()),
        })
    if not factors:
        return None
    return {"factors": factors, "n_win": win.height, "n_lose": lose.height}


@dataclass(frozen=True)
class PreparedMatrixBacktest:
    """Job-scoped immutable market data reused by every optimizer trial."""

    signature: tuple
    market_data: MarketDataMatrix
    feature_width: int
    load_start: date
    load_end: date
    sim_end: date
    entry_time_mask: np.ndarray
    exit_time_mask: np.ndarray
    start_id: int
    stop_id: int
    reference_price: np.ndarray | None
    prepare_timing_ms: dict[str, float]
    compute_cache: MatrixComputeCache


def _panel_backend(execution_backend: str) -> bool:
    """该执行后端走 polars 面板路径 (run 的 else 分支): polars_expr 与
    python_history_legacy (动态 filter_history) 等一切非矩阵/复合/分钟后端。"""
    return execution_backend not in ("matrix_native", "composite", "minute_filter")


@dataclass(frozen=True)
class PreparedPanelBacktest:
    """polars_expr 参数网格的共享特征面板 (P2a) — 一次加载, 全部试算复用。

    面板列是全部参数组依赖计划的并集; run 逐组做子集校验 (fail-closed),
    缺列直接报错而不是静默回退加载 — 静默回退会掩盖计划漂移, 且优化器
    正在拿"部分组快、部分组慢"的混合结果, 不如整批显式失败。"""

    signature: tuple
    panel: pl.DataFrame
    columns: frozenset[str]
    load_start: date
    load_end: date
    sim_end: date
    # sim 半边的参数无关矩阵编码 (P2a-2); None = 未启用 (回退逐组建矩阵)
    sim_encoding: PanelMatrixEncoding | None = None


class StrategyBacktestService:
    def __init__(
        self,
        engine: BacktestEngine,
        strategy_engine: StrategyEngine,
    ) -> None:
        self.engine = engine
        self.strategy_engine = strategy_engine

    @staticmethod
    def _matrix_prepare_signature(config: StrategyBacktestConfig) -> tuple:
        return (
            config.strategy_id,
            None if config.symbols is None else tuple(config.symbols),
            config.start,
            config.end,
            config.mode,
            config.asset_type,
            config.holding_days,
            config.minute_fill,
            config.price_basis,
            json.dumps(config.overrides or {}, sort_keys=True, ensure_ascii=False, default=str),
            json.dumps(config.regime_filter or {}, sort_keys=True, ensure_ascii=False, default=str),
        )

    def _resolve_composite_feature_plan(
        self,
        strategy: StrategyDef,
        *,
        params: dict,
        basic_filter: dict,
        overrides: dict,
        asset_type: str = "stock",
    ) -> tuple[ResolvedFeaturePlan, list[tuple[StrategyDef, dict, dict]]]:
        """解析 composite 回测的特征计划: 所有子策略 feature_plan 的并集。

        返回 (合并 feature_plan, [(子策略定义, 子params, 子pipeline_config_dict), ...])。
        子策略必须全为 matrix_native, 否则 fail-closed(首版硬约束)。
        """
        from app.strategy import composite as composite_mod
        from app.strategy.engine import _parse_composite_children

        assert strategy.composite is not None
        # 权重: override.children 优先, 否则 META 声明。
        override_children = overrides.get("children")
        if isinstance(override_children, list) and override_children:
            spec = _parse_composite_children(override_children)
            children = spec.children
        else:
            children = strategy.composite.children

        resolver = StrategyDependencyResolver()
        plans: list[ResolvedFeaturePlan] = []
        resolved_children: list[tuple[StrategyDef, dict, dict]] = []
        for child in children:
            child_def = self.strategy_engine.get(child.strategy_id)
            if child_def.execution_backend != "matrix_native":
                raise ValueError(
                    f"叠加回测暂仅支持矩阵子策略; {child.strategy_id!r} "
                    f"是 {child_def.execution_backend}"
                )
            if child_def.matrix_strategy is None:
                raise ValueError(f"子策略 {child.strategy_id!r} 未注册矩阵策略")
            # 加载子策略的用户 override(参数/评分等), 保证回测与单独跑子策略同口径。
            child_override: dict = {}
            loader = getattr(self.strategy_engine, "_override_loader", None)
            if loader is not None:
                try:
                    loaded = loader(child.strategy_id)
                    if isinstance(loaded, dict):
                        child_override = dict(loaded)
                except Exception:
                    pass
            child_params = self.strategy_engine.resolve_params(child_def, overrides=child_override)
            child_plan = resolver.resolve(
                child_def,
                params=child_params,
                basic_filter=basic_filter,  # 统一 basic_filter(计划 §3.3)
                entry_signals=[],
                exit_signals=[],
                overrides=child_override,
                asset_type=asset_type,
            )
            plans.append(child_plan)
            # pipeline 用 composite 统一的 basic_filter; scoring 用子策略自己的
            # (默认 + 用户 override), 因为子策略内部排序影响合并器的排名融合。
            child_scoring = effective_scoring(child_def.meta.get("scoring"), child_override)
            child_pipeline_cfg = MatrixPipelineConfig(
                basic_filter=basic_filter,
                scoring=child_scoring,
                scoring_directions=effective_scoring_directions(child_override),
                order_by=child_def.meta.get("order_by"),
                descending=bool(child_def.meta.get("descending", True)),
                protect_strategy_cache=False,
            )
            resolved_children.append((child_def, child_params, child_pipeline_cfg))

        merged_plan = _merge_resolved_feature_plans(plans)
        # composite 模块用于合并时读取权重列表(顺序对齐 resolved_children)。
        self._composite_children_weights = [(c.strategy_id, c.weight) for c in children]
        _ = composite_mod  # 确保模块可导入(回测时由调用方使用)
        return merged_plan, resolved_children

    def _generate_composite_signal_matrix(
        self,
        resolved_children: list[tuple[StrategyDef, dict, dict]],
        market_data: MarketDataMatrix,
        merge_mode: str,
        min_confirm: int,
        max_hold: int,
        timing_ms: dict[str, float],
    ):
        """逐子策略计算 SignalMatrix, 再合并为单个 SignalMatrix(回测合并)。

        合并语义见 app.strategy.composite.merge_signal_matrices:
        - entry: union/intersect
        - exit: 来源投影(每个子的 exit 仅在自己持仓窗口生效, 不串平)
        - score: 标准化排名加权
        """
        from app.strategy import composite as composite_mod

        t_signals = time.perf_counter()
        sigs = []
        for child_def, child_params, child_pipeline_cfg in resolved_children:
            try:
                child_sig = MatrixStrategyPipeline().run(
                    child_def.matrix_strategy,
                    market_data,
                    child_params,
                    child_pipeline_cfg,
                )
            except (TypeError, ValueError) as e:
                raise ValueError(f"子策略 {child_def.meta.get('id')} 信号计算失败: {e}") from e
            sigs.append(child_sig)
        timing_ms["strategy_signals"] = round((time.perf_counter() - t_signals) * 1000, 1)

        children_weights = getattr(self, "_composite_children_weights", None) or [
            (cd.meta.get("id", ""), 1.0) for cd, _, _ in resolved_children
        ]
        return composite_mod.merge_signal_matrices(
            market_data.shape,
            sigs,
            children_weights,
            merge_mode,
            min_confirm,
            max_hold,
        )

    def prepare_matrix_optimization(
        self,
        configs: list[StrategyBacktestConfig],
        *,
        matrix_cache_max_bytes: int = 512 * 1024 * 1024,
        market_data_override: MarketDataMatrix | None = None,
    ) -> PreparedMatrixBacktest:
        """Load and encode one immutable base matrix for all matrix-native trials.

        ``market_data_override`` is an optional shared WF matrix.  Fold-local
        prepared objects take a read-only time view of it, so the base mmap and
        its arrays are not copied while each fold still receives a bounded
        history window for strict out-of-sample evaluation.
        """
        if not configs:
            raise ValueError("optimizer preparation requires at least one backtest config")

        signature = self._matrix_prepare_signature(configs[0])
        if any(self._matrix_prepare_signature(config) != signature for config in configs[1:]):
            raise ValueError("optimizer trials must share strategy, universe, range and overrides")

        first = configs[0]
        strategy = self.strategy_engine.get(first.strategy_id)
        if strategy.execution_backend != "matrix_native":
            raise ValueError("shared MarketDataMatrix preparation requires matrix_native strategy")
        StrategyEngine.validate_context(
            strategy,
            StrategyDataContext(
                asset_type=first.asset_type,
                timeframe="1d",
                as_of=first.end,
            ),
        )

        overrides = first.overrides or {}
        # 运行期过滤用的也是同一份 basic_filter: 在入口处按资产类型中和,
        # 否则 boards/price_min 会在掩码阶段静默清零 ETF 候选 (#215)
        basic_filter = _basic_filter_for_asset(
            self._effective_basic_filter(strategy, overrides), first.asset_type
        )
        entry_signals = self._effective_signals(overrides, "entry_signals", strategy.entry_signals)
        exit_signals = self._effective_signals(overrides, "exit_signals", strategy.exit_signals)
        resolver = StrategyDependencyResolver()
        plans: list[ResolvedFeaturePlan] = []
        for config in configs:
            params = self._normalize_params(config.params or {}, strategy)
            plans.append(resolver.resolve(
                strategy,
                params=params,
                basic_filter=basic_filter,
                entry_signals=entry_signals,
                exit_signals=exit_signals,
                overrides=overrides,
                minute_fill=config.minute_fill,
                asset_type=config.asset_type,
            ))
        feature_plan = _merge_resolved_feature_plans(plans)

        max_hold_days = self._override_value(overrides, "max_hold_days", strategy.max_hold_days)
        full_horizon_days = max(int(max_hold_days or first.holding_days or 5), 1)
        cache_profile = build_matrix_cache_profile(
            self.strategy_engine,
            first.asset_type,
            requested_plan=feature_plan,
            requested_forward_bars=full_horizon_days,
            max_disk_bytes=settings.backtest_matrix_cache_max_mb * 1024 * 1024,
        )
        load_start = history_load_start(self.engine, first.start, first.asset_type, feature_plan.warmup_bars)
        coverage_start = history_load_start(self.engine, first.start, first.asset_type, cache_profile.warmup_bars)
        load_end = first.end
        coverage_end = first.end
        if first.mode == "full":
            load_end = first.end + timedelta(days=(full_horizon_days + 5) * 2)
            coverage_end = first.end + timedelta(days=(cache_profile.forward_bars + 5) * 2)
        sim_end = load_end if first.mode == "full" else first.end

        timing_ms: dict[str, float] = {}
        prepare_started = time.perf_counter()
        if market_data_override is None:
            started = time.perf_counter()
            market_data = self.engine.load_market_data_matrix_for_backtest(
                first.symbols,
                load_start,
                load_end,
                feature_plan,
                asset_type=first.asset_type,
                cache_profile=cache_profile,
                coverage_start=coverage_start,
                coverage_end=coverage_end,
                **({"price_basis": first.price_basis} if first.price_basis == "hfq" else {}),
            )
            direct_load_ms = round((time.perf_counter() - started) * 1000, 1)
        else:
            labels = market_data_override.timestamp_labels
            visible_ids = np.flatnonzero(
                np.fromiter(
                    (
                        str(load_start) <= label[:10] <= str(load_end)
                        for label in labels
                    ),
                    dtype=bool,
                    count=len(labels),
                )
            )
            if visible_ids.size == 0:
                raise ValueError("shared WF matrix does not cover the fold window")
            market_data = slice_market_data_matrix(
                market_data_override,
                int(visible_ids[0]),
                int(visible_ids[-1]) + 1,
            )
            if first.price_basis == "hfq" and LEGACY_PRICE_SCALE not in market_data.fields:
                market_data = BackwardAdjustment(
                    self.engine.repo.store.data_dir, first.asset_type,
                ).matrix(market_data)
            direct_load_ms = 0.0
        timing_ms["load_panel"] = direct_load_ms
        timing_ms["market_data_matrix_build"] = 0.0
        timing_ms["market_data_direct_load"] = direct_load_ms
        # 环境过滤下正式起点=矩阵首日时顺延 (首日让渡为预热), 见 _clamp_regime_formal_start
        first = self._clamp_regime_formal_start(first, market_data.timestamp_labels)
        formal_range = self._matrix_date_range_mask(
            market_data.timestamp_labels,
            first.start,
            first.end,
        )
        if not formal_range.any():
            raise ValueError("正式回测区间内无数据")

        feature_width = len(feature_plan.matrix_columns)

        entry_time_mask = self._matrix_date_range_mask(
            market_data.timestamp_labels,
            first.start,
            first.end,
        )
        # 市场环境过滤(优化器共享, 用首个 config 的 regime_filter)
        _rm = self._build_regime_mask(
            market_data.timestamp_labels, first.regime_filter,
            getattr(getattr(self.engine.repo, "store", None), "data_dir", None),
            required_start=first.start,
            required_end=first.end,
        )
        if _rm is not None:
            entry_time_mask = entry_time_mask & _rm
        exit_time_mask = self._matrix_date_range_mask(
            market_data.timestamp_labels,
            first.start,
            load_end if first.mode == "full" else first.end,
        )
        sim_time_mask = self._matrix_date_range_mask(
            market_data.timestamp_labels,
            first.start,
            sim_end,
        )
        time_ids = np.flatnonzero(sim_time_mask)
        if time_ids.size == 0:
            raise ValueError("正式回测区间内无数据")
        start_id = int(time_ids[0])
        stop_id = int(time_ids[-1]) + 1
        reference_price = (
            build_minute_entry_reference(market_data.close)[start_id:stop_id]
            if first.minute_fill
            else None
        )
        timing_ms["total"] = round((time.perf_counter() - prepare_started) * 1000, 1)
        compute_cache = MatrixComputeCache(max_bytes=matrix_cache_max_bytes)
        return PreparedMatrixBacktest(
            signature=signature,
            market_data=market_data,
            feature_width=feature_width,
            load_start=load_start,
            load_end=load_end,
            sim_end=sim_end,
            entry_time_mask=entry_time_mask,
            exit_time_mask=exit_time_mask,
            start_id=start_id,
            stop_id=stop_id,
            reference_price=reference_price,
            prepare_timing_ms=timing_ms,
            compute_cache=compute_cache,
        )

    def prepare_panel_optimization(
        self,
        configs: list[StrategyBacktestConfig],
    ) -> PreparedPanelBacktest:
        """polars_expr 参数网格的共享特征面板 (P2a): 逐组解析依赖计划取并集,
        一次加载全组复用 — 消灭每组重复的 载盘/指标计算/信号注入。

        与 prepare_matrix_optimization 同一套签名约束 (params 不入签名 — 参数
        驱动的列差异由并集计划覆盖); load 窗口推导与 run() 完全同口径。
        """
        if not configs:
            raise ValueError("optimizer preparation requires at least one backtest config")

        signature = self._matrix_prepare_signature(configs[0])
        if any(self._matrix_prepare_signature(config) != signature for config in configs[1:]):
            raise ValueError("optimizer trials must share strategy, universe, range and overrides")

        first = configs[0]
        strategy = self.strategy_engine.get(first.strategy_id)
        if not _panel_backend(strategy.execution_backend):
            raise ValueError("shared feature panel preparation requires a panel-path strategy")
        StrategyEngine.validate_context(
            strategy,
            StrategyDataContext(
                asset_type=first.asset_type,
                timeframe="1d",
                as_of=first.end,
            ),
        )

        overrides = first.overrides or {}
        basic_filter = _basic_filter_for_asset(
            self._effective_basic_filter(strategy, overrides), first.asset_type
        )
        entry_signals = self._effective_signals(overrides, "entry_signals", strategy.entry_signals)
        exit_signals = self._effective_signals(overrides, "exit_signals", strategy.exit_signals)
        resolver = StrategyDependencyResolver()
        plans: list[ResolvedFeaturePlan] = []
        for config in configs:
            params = self._normalize_params(config.params or {}, strategy)
            plans.append(resolver.resolve(
                strategy,
                params=params,
                basic_filter=basic_filter,
                entry_signals=entry_signals,
                exit_signals=exit_signals,
                overrides=overrides,
                minute_fill=config.minute_fill,
                asset_type=config.asset_type,
            ))
        feature_plan = _merge_resolved_feature_plans(plans)

        max_hold_days = self._override_value(overrides, "max_hold_days", strategy.max_hold_days)
        full_horizon_days = max(int(max_hold_days or first.holding_days or 5), 1)
        load_start = history_load_start(self.engine, first.start, first.asset_type, feature_plan.warmup_bars)
        load_end = first.end
        if first.mode == "full":
            load_end = first.end + timedelta(days=(full_horizon_days + 5) * 2)
        sim_end = load_end if first.mode == "full" else first.end

        panel = self.engine.load_panel_for_backtest(
            first.symbols, load_start, load_end, feature_plan, asset_type=first.asset_type,
            **({"price_basis": first.price_basis} if first.price_basis == "hfq" else {}),
        )
        if panel.is_empty():
            raise ValueError("共享特征面板无数据，请检查日期范围或先运行盘后管道")

        # sim 半边的参数无关编码 (P2a-2): 行情矩阵/轴/信号码一次构建,
        # 试算只散布 score/entry/exit。sim 窗口与列选择和 run() 完全同口径;
        # 构建失败不阻断 (回退逐组建矩阵, 只损失性能)。
        sim_encoding = None
        try:
            sim_range = self._date_range_mask(panel, first.start, sim_end)
            sim_columns = [
                column for column in feature_plan.matrix_columns | {LEGACY_PRICE_SCALE}
                if column in panel.columns
            ]
            sim_panel = panel.select(sorted(sim_columns)).filter(sim_range)
            sim_encoding = encode_panel_matrix(
                sim_panel,
                entry_signal_ids=list(entry_signals),
                exit_signal_ids=list(exit_signals),
            )
        except Exception as e:
            logger.warning("共享面板矩阵编码失败, 试算回退逐组建矩阵: %s", e)

        return PreparedPanelBacktest(
            signature=signature,
            panel=panel,
            columns=frozenset(panel.columns),
            load_start=load_start,
            load_end=load_end,
            sim_end=sim_end,
            sim_encoding=sim_encoding,
        )

    def run_with_evidence(self, config, progress_cb=None, cancel_event=None) -> StrategyBacktestResult:
        """正式交互回测启用检查和留档；优化器继续复用轻量 run。"""
        from app.backtest.evidence import EvidenceRecorder, save_evidence

        started = time.perf_counter()
        try:
            strategy = self.strategy_engine.get(config.strategy_id)
        except ValueError:
            return self.run(config, progress_cb, cancel_event)
        data_dir = self.engine.repo.store.data_dir
        recorder = EvidenceRecorder(
            data_dir,
            config,
            strategy,
            self.strategy_engine,
            cancel_event,
            audit_future_leak=config.audit_future_leak,
        )
        # 每个正式回测 worker 拥有独立引擎；仅在本次运行内观察成交用分钟数据。
        previous = getattr(self.engine, "_evidence", None)
        previous_inputs = getattr(self.engine, "_entry_data", None)
        try:
            inputs = EntryInputData(data_dir, config.filter_data_version)
        except ValueError as exc:
            return StrategyBacktestResult(
                run_id=uuid.uuid4().hex[:10], config=self._config_to_dict(config), error=str(exc),
            )
        self.engine._evidence = recorder
        self.engine._entry_data = inputs
        try:
            result = self.run(config, progress_cb, cancel_event, evidence=recorder)
            if result.error is None:
                try:
                    version = inputs.freeze()
                except (OSError, ValueError, pl.exceptions.PolarsError):
                    result.error = "未能保存本次回测的过滤数据版本，请检查数据目录"
                else:
                    if version:
                        result.config["filter_data_version"] = version
                        result.config["filter_data_sources"] = inputs.sources()
        finally:
            self.engine._evidence = previous
            self.engine._entry_data = previous_inputs
        if result.error == "cancelled":
            return result
        effective = {
            **result.config,
            "params": self._normalize_params(config.params or {}, strategy),
        }
        result.evidence = recorder.finish(result, effective)
        try:
            # 保存状态是结果的一部分；写入失败时不会宣称记录已经落盘。
            result.evidence["persistence"] = {"status": "saved"}
            save_evidence(data_dir, result.evidence)
        except (OSError, ValueError):
            result.evidence["persistence"] = {"status": "error", "error": "版本记录未能保存，请导出本次报告"}
        result.elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
        return result

    def run(
        self,
        config: StrategyBacktestConfig,
        progress_cb: Callable[[dict], None] | None = None,
        cancel_event: threading.Event | None = None,
        prepared: PreparedMatrixBacktest | None = None,
        result_policy: BacktestResultPolicy | None = None,
        prepared_panel: PreparedPanelBacktest | None = None,
        evidence=None,
    ) -> StrategyBacktestResult:
        with ExitStack() as replay_scope:
            return self._run(
                config, progress_cb, cancel_event, prepared, result_policy, prepared_panel, evidence,
                replay_scope=replay_scope,
            )

    def _run(
        self,
        config: StrategyBacktestConfig,
        progress_cb: Callable[[dict], None] | None = None,
        cancel_event: threading.Event | None = None,
        prepared: PreparedMatrixBacktest | None = None,
        result_policy: BacktestResultPolicy | None = None,
        prepared_panel: PreparedPanelBacktest | None = None,
        evidence=None,
        *,
        replay_scope: ExitStack,
    ) -> StrategyBacktestResult:
        t0 = time.perf_counter()
        run_id = uuid.uuid4().hex[:10]
        result_policy = result_policy or BacktestResultPolicy()
        # 因子归因快照容器: 日线路径在 _apply_score 里填充, 其余路径保持空
        factor_snapshot: dict = {}
        basis_options = {"price_basis": config.price_basis} if config.price_basis == "hfq" else {}

        def _err(msg: str) -> StrategyBacktestResult:
            return StrategyBacktestResult(
                run_id=run_id,
                config=self._config_to_dict(config),
                error=msg,
                elapsed_ms=(time.perf_counter() - t0) * 1000,
            )

        # 获取策略定义
        try:
            s = self.strategy_engine.get(config.strategy_id)
            StrategyEngine.validate_context(
                s,
                StrategyDataContext(
                    asset_type=config.asset_type,
                    timeframe="1m" if s.execution_backend == "minute_filter" else "1d",
                    as_of=config.end,
                ),
            )
        except ValueError as e:
            return _err(str(e))

        opening_order = s.meta.get("entry_execution") == "post_auction"
        if opening_order:
            from app.strategy_library import required_adapter

            try:
                execution = required_adapter(s)
            except ValueError as exc:
                return _err(str(exc))
            opening = execution.opening()

            if config.snapshot is not None or prepared is not None or prepared_panel is not None:
                return _err("09:26 竞价策略需要单次回测读取本地竞价与分钟数据")
            if config.minute_fill or config.position_policy or (config.entry_filters and config.entry_filters.enabled):
                return _err("09:26 竞价策略使用固定开盘限价成交，当前分钟成交、扩展过滤或仓位策略不可用")
            config = replace(config, entry_execution="post_auction", entry_fill="open_t", exit_fill="open_t+1")

        dynamic = config.price_basis == "dynamic"
        if dynamic:
            from app.backtest import dynamic_daily
            from app.strategy.market_data import _reuse_historical_strategy_inputs

            if config.asset_type != "stock":
                return _err("动态复权仅支持 A 股策略")
            if config.minute_fill:
                return _err("动态复权请关闭「分钟 K 成交」，分钟策略仍按自身规则盘中入场")
            if config.exit_fill == "signal_next_minute":
                return _err("动态复权暂不支持「信号触发卖出」，请使用日线成交口径清仓")
            if config.snapshot is not None or prepared is not None or prepared_panel is not None:
                return _err("动态复权需要从普通回测直接准备本地日线数据")
            try:
                replay = replay_scope.enter_context(
                    dynamic_daily.open_dynamic_replay(self.engine.repo.store.data_dir)
                )
                if evidence is not None:
                    evidence.runtime["price_view_extension"] = replay.extension_reference.model_dump(mode="json")
            except ValueError as exc:
                return _err(str(exc))
            replay_scope.enter_context(_reuse_historical_strategy_inputs())

        snapshot = None
        if config.snapshot is not None:
            snapshot = getattr(self.engine, "snapshot", None)
            if snapshot is None or snapshot.ref != config.snapshot:
                return _err("未加载指定的回测快照")
            if s.execution_backend == "minute_filter":
                return _err("该策略需要分钟K，请在日线快照回测中选择日线策略")
            try:
                snapshot.validate_config(config)
            except ValueError as e:
                return _err(str(e))
            if not config.symbols:
                config = replace(config, symbols=sorted(snapshot.scope.symbols.values()))

        inputs = getattr(self.engine, "_entry_data", None)
        extension_filters = config.entry_filters if config.entry_filters and config.entry_filters.enabled else None
        if extension_filters:
            if inputs is None or prepared is not None or prepared_panel is not None:
                return _err("扩展回测过滤需要独立运行一次策略回测")
            if config.asset_type != "stock" or s.execution_backend == "minute_filter":
                return _err("扩展回测过滤用于 A 股日线策略")
            if extension_filters.market and config.regime_filter:
                return _err("请选择一个市场级过滤来源")

        params = self._normalize_params(config.params or {}, s)
        overrides = config.overrides or {}
        # 同回测 run 路径: 挖掘运行期也要按资产类型中和股票专属过滤键 (#215)
        basic_filter = _basic_filter_for_asset(
            self._effective_basic_filter(s, overrides), config.asset_type
        )
        if opening_order:
            try:
                basic_filter = opening.order_basic_filter(s, overrides)
            except ValueError as exc:
                return _err(str(exc))
        entry_signals = self._effective_signals(overrides, "entry_signals", s.entry_signals)
        exit_signals = self._effective_signals(overrides, "exit_signals", s.exit_signals)
        # 叠加条件 (每策略 overlay 硬过滤): 只 AND 进入场掩码, 不影响已持仓卖出
        overlay_conditions = StrategyEngine._effective_overlay(overrides)
        if overlay_conditions and s.execution_backend in ("composite", "minute_filter"):
            return _err(f"叠加条件不支持 {s.execution_backend} 策略")
        if config.exit_fill == "signal_next_minute":
            if not config.minute_fill:
                return _err("触发后下一分钟成交需要先开启分钟成交")
            if not exit_signals:
                return _err("当前策略没有卖出信号，无法使用触发后下一分钟成交")
            unsupported = unsupported_minute_exit_signals(exit_signals)
            if unsupported:
                return _err(f"以下卖出信号暂不支持分钟触发回放: {', '.join(unsupported)}")
        stop_loss = self._override_value(overrides, "stop_loss", s.stop_loss)
        take_profit = self._normalize_pct(
            self._override_value(overrides, "take_profit", getattr(s, "take_profit", None)),
            0.01,
            5.0,
        )
        trailing_stop = self._normalize_pct(
            self._override_value(overrides, "trailing_stop", getattr(s, "trailing_stop", None)),
            0.005,
            0.5,
        )
        trailing_take_profit_activate = self._normalize_pct(
            self._override_value(overrides, "trailing_take_profit_activate", getattr(s, "trailing_take_profit_activate", None)),
            0.01,
            2.0,
        )
        trailing_take_profit_drawdown = self._normalize_pct(
            self._override_value(overrides, "trailing_take_profit_drawdown", getattr(s, "trailing_take_profit_drawdown", None)),
            0.005,
            0.5,
        )
        if (
            trailing_take_profit_activate is not None
            and trailing_take_profit_drawdown is not None
            and trailing_take_profit_drawdown > trailing_take_profit_activate
        ):
            # 不再静默钳制: 旧 min() 会把用户填的回撤改写成激活值, 配置"不生效"
            # 却无任何提示。组合无意义时显式报错, 让用户调整参数后重跑。
            return _err(
                f"移动止盈回撤({trailing_take_profit_drawdown:.0%})不能大于"
                f"激活涨幅({trailing_take_profit_activate:.0%}), 请调整后再试"
            )
        max_hold_days = self._override_value(overrides, "max_hold_days", s.max_hold_days)
        hold_limit_up = bool(
            self._override_value(overrides, "hold_limit_up", getattr(s, "hold_limit_up", False))
        )
        raw_tp_mode = (
            self._override_value(
                overrides, "take_profit_mode", getattr(s, "take_profit_mode", "intraday")
            )
            or "intraday"
        )
        take_profit_mode = str(raw_tp_mode)
        if take_profit_mode not in ("intraday", "close"):
            return _err(f"不支持的止盈触发模式 {take_profit_mode!r}, 仅支持 intraday / close")
        if opening_order and any(value is not None for value in (
            stop_loss, take_profit, trailing_stop, trailing_take_profit_activate, trailing_take_profit_drawdown,
        )):
            return _err("09:26 竞价策略使用到期当日开盘退出，当前日内止盈止损不可用")
        score_min, score_max = self._normalize_score_range(
            overrides.get("score_min"),
            overrides.get("score_max"),
        )

        if s.execution_backend == "minute_filter":
            # 分钟策略回测: 逐交易日回放 filter_minute_history (与实盘策略同源),
            # 股票沿用原有离场模型，ETF 的买入和卖出都按分钟撮合。
            return self._run_minute_backtest(
                config, s, params, overrides,
                stop_loss=stop_loss,
                take_profit=take_profit,
                hold_limit_up=hold_limit_up,
                take_profit_mode=take_profit_mode,
                trailing_stop=trailing_stop,
                trailing_take_profit_activate=trailing_take_profit_activate,
                trailing_take_profit_drawdown=trailing_take_profit_drawdown,
                max_hold_days=max_hold_days,
                score_min=score_min,
                score_max=score_max,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
                result_policy=result_policy,
                run_id=run_id,
                t0=t0,
                evidence=evidence,
            )

        try:
            if s.execution_backend == "composite":
                # composite 回测: 子策略必须全为 matrix_native(否则 fail-closed),
                # feature_plan 取所有子策略计划的并集(_merge_resolved_feature_plans)。
                feature_plan, composite_children_resolved = self._resolve_composite_feature_plan(
                    s,
                    params=params,
                    basic_filter=basic_filter,
                    overrides=overrides,
                    asset_type=config.asset_type,
                )
            else:
                composite_children_resolved = None
                feature_plan = StrategyDependencyResolver().resolve(
                    s,
                    params=params,
                    basic_filter={} if opening_order else basic_filter,
                    entry_signals=entry_signals,
                    exit_signals=exit_signals,
                    overrides=overrides,
                    minute_fill=config.minute_fill,
                    asset_type=config.asset_type,
                )
        except ValueError as e:
            return _err(str(e))

        timing_ms: dict[str, float] = {}
        matrix_data_cache_hit = False
        matrix_data_cache_status = "none"
        matrix_data_cache_timing_ms: Mapping[str, float] = {}

        # 加载 warmup + 正式区间。矩阵策略的 warmup 由协议解析，不再依赖策略名称。
        shared = prepared or prepared_panel
        if snapshot is not None:
            load_start = snapshot.scope.start
        else:
            load_start = shared.load_start if shared is not None else history_load_start(
                self.engine, config.start, config.asset_type, feature_plan.warmup_bars,
            )

        # 全量模式: entries 只在正式区间触发, exits 需要 end 之后的尾部数据继续执行策略卖点。
        # 若策略有 max_hold_days, 用它决定尾部窗口；否则 holding_days 只作为兜底观察上限。
        full_horizon_days = int(max_hold_days or config.holding_days or 5)
        full_horizon_days = max(full_horizon_days, 1)
        load_end = config.end
        if config.mode == "full":
            fwd_buffer = full_horizon_days + 5  # 多取几天, 容错停牌缺口/open_t+1
            load_end = config.end + timedelta(days=fwd_buffer * 2)  # 日历日放宽, 确保覆盖 N 个交易日
            if snapshot is not None:
                load_end = min(load_end, snapshot.scope.end)

        if inputs is not None:
            try:
                inputs.set_scope(load_start, load_end, config.symbols)
                if config.regime_filter and (config.regime_filter.get("states") or config.regime_filter.get("min_score") is not None):
                    inputs.builtin()
                if extension_filters:
                    for market, conditions in ((True, extension_filters.market), (False, extension_filters.stocks)):
                        for table_id in dict.fromkeys(rule.table_id for rule in conditions):
                            inputs.table(table_id, market=market)
            except ValueError as exc:
                return _err(str(exc))
        sim_end = load_end if config.mode == "full" else config.end
        base_config = config
        load_attempts = 3 if dynamic else 1
        dynamic_quotes = None
        panel: pl.DataFrame | None = None
        formal_range: pl.Series | None = None
        market_data: MarketDataMatrix | None = None
        generation: str | None = None
        for load_attempt in range(load_attempts):
            config = base_config
            dynamic_quotes = None
            panel = None
            formal_range = None
            market_data = None
            attempt_basis = basis_options
            try:
                if dynamic:
                    if progress_cb is not None:
                        progress_cb({"day": 0, "total": 0, "date": str(config.start), "equity": 0,
                                     "phase": "dynamic_prepare"})
                    try:
                        generation = self.engine.data_generation_await(
                            config.asset_type, cancel_event=cancel_event,
                        )
                        dynamic_quotes = self.engine.repo.get_backtest_raw_daily(
                            config.symbols, load_start, load_end,
                        )
                        replay.check()
                    except (ValueError, OSError) as exc:
                        return _err(str(exc))
                    attempt_basis = {"price_basis": "dynamic", "raw_execution_quotes": dynamic_quotes}
                    if evidence is not None:
                        evidence.record_frame("raw_execution_quotes", dynamic_quotes)
                if prepared is not None:
                    if s.execution_backend != "matrix_native":
                        return _err("共享基础矩阵只能用于 matrix_native 策略")
                    if prepared.signature != self._matrix_prepare_signature(config):
                        return _err("共享基础矩阵与当前回测配置不匹配")
                    load_start = prepared.load_start
                    load_end = prepared.load_end
                    sim_end = prepared.sim_end
                    feature_width = prepared.feature_width
                    timing_ms["load_panel"] = 0.0
                    timing_ms["market_data_matrix_build"] = 0.0
                    matrix_data_cache_status = prepared.market_data.cache_status
                    matrix_data_cache_hit = matrix_data_cache_status in {"exact", "covering"}
                    matrix_data_cache_timing_ms = prepared.market_data.cache_timing_ms
                    # 环境过滤下正式起点=矩阵首日时顺延 (首日让渡为预热)
                    if config.regime_filter:
                        config = self._clamp_regime_formal_start(
                            config, prepared.market_data.timestamp_labels
                        )
                elif s.execution_backend in ("matrix_native", "composite"):
                    t_load = time.perf_counter()
                    cache_options = {}
                    if snapshot is None:
                        max_hold_for_profile = self._override_value(
                            overrides,
                            "max_hold_days",
                            s.max_hold_days,
                        )
                        profile_forward = max(int(max_hold_for_profile or config.holding_days or 5), 1)
                        cache_profile = build_matrix_cache_profile(
                            self.strategy_engine,
                            config.asset_type,
                            requested_plan=feature_plan,
                            requested_forward_bars=profile_forward,
                            max_disk_bytes=settings.backtest_matrix_cache_max_mb * 1024 * 1024,
                        )
                        coverage_start = history_load_start(self.engine, config.start, config.asset_type, cache_profile.warmup_bars)
                        coverage_end = config.end
                        if config.mode == "full":
                            coverage_end = config.end + timedelta(
                                days=(cache_profile.forward_bars + 5) * 2
                            )
                        cache_options = {
                            "cache_profile": cache_profile,
                            "coverage_start": coverage_start,
                            "coverage_end": coverage_end,
                        }
                    try:
                        direct_basis = {"expected_generation": generation} if dynamic else attempt_basis
                        market_data = self.engine.load_market_data_matrix_for_backtest(
                            config.symbols, load_start, load_end, feature_plan,
                            asset_type=config.asset_type, **cache_options, **direct_basis,
                        )
                        if dynamic:
                            market_data = replay.continuous_market(
                                dynamic_daily.attach_exchange_matrix(market_data, dynamic_quotes),
                                self.engine.repo.store.data_dir, config.asset_type,
                            )
                            if dynamic_quotes is not None and not dynamic_quotes.is_empty():
                                # 预热区间原始日 K 已并入 market_data，后续成交重算仅需正式模拟窗口。
                                dynamic_quotes = dynamic_quotes.filter(
                                    (pl.col("date") >= config.start) & (pl.col("date") <= sim_end)
                                )
                    except (ValueError, OSError) as e:
                        return _err(f"回测矩阵准备失败: {e}")
                    direct_load_ms = round((time.perf_counter() - t_load) * 1000, 1)
                    timing_ms["load_panel"] = direct_load_ms
                    timing_ms["market_data_matrix_build"] = 0.0
                    timing_ms["market_data_direct_load"] = direct_load_ms
                    matrix_data_cache_status = market_data.cache_status
                    matrix_data_cache_hit = matrix_data_cache_status in {"exact", "covering"}
                    matrix_data_cache_timing_ms = market_data.cache_timing_ms
                    # 环境过滤下正式起点=矩阵首日时顺延 (首日让渡为预热)
                    if config.regime_filter:
                        config = self._clamp_regime_formal_start(
                            config, market_data.timestamp_labels
                        )
                    formal_time_mask = self._matrix_date_range_mask(
                        market_data.timestamp_labels,
                        config.start,
                        config.end,
                    )
                    if not formal_time_mask.any():
                        return _err("正式回测区间内无数据")
                    feature_width = len(feature_plan.matrix_columns)
                else:
                    if prepared_panel is not None:
                        # P2a 共享面板: 优化器准备的超集面板直接复用, 跳过载盘/指标/信号注入。
                        if not _panel_backend(s.execution_backend):
                            return _err("共享特征面板只能用于面板路径策略")
                        if prepared_panel.signature != self._matrix_prepare_signature(config):
                            return _err("共享特征面板与当前回测配置不匹配")
                        required_columns = (
                            set(feature_plan.base_columns) | set(feature_plan.instrument_columns)
                            | set(feature_plan.signal_columns) | set(feature_plan.indicator_columns)
                            | set(feature_plan.fundamental_columns)
                        )
                        missing_columns = required_columns - prepared_panel.columns
                        if missing_columns:
                            return _err(f"共享特征面板缺少本参数组所需列: {sorted(missing_columns)}")
                        panel = prepared_panel.panel
                        load_start = prepared_panel.load_start
                        load_end = prepared_panel.load_end
                        sim_end = prepared_panel.sim_end
                        timing_ms["load_panel"] = 0.0
                    else:
                        t_load = time.perf_counter()
                        try:
                            panel = self.engine.load_panel_for_backtest(
                                config.symbols,
                                load_start,
                                load_end,
                                feature_plan,
                                asset_type=config.asset_type,
                                **attempt_basis,
                                **({"evidence": evidence} if evidence is not None else {}),
                            )
                        except (ValueError, pl.exceptions.PolarsError) as e:
                            return _err(f"回测特征准备失败: {e}")
                        if getattr(self.engine, "_evidence", None) is not None:
                            # 交互单次 worker 任务不跨折复用原始面板，加载完特征后立即释放 PanelCache 中的原始副本。
                            self.engine.clear_panel_cache()
                        timing_ms["load_panel"] = round((time.perf_counter() - t_load) * 1000, 1)
                    if panel.is_empty():
                        return _err("无数据，请检查日期范围或先运行盘后管道")
                    # 环境过滤下正式起点=面板首日时顺延 (首日让渡为预热)
                    if config.regime_filter:
                        date_labels = tuple(
                            str(value)[:10]
                            for value in panel.get_column("date").unique().sort().to_list()
                        )
                        config = self._clamp_regime_formal_start(config, date_labels)
                    formal_range = self._date_range_mask(panel, config.start, config.end)
                    if not formal_range.any():
                        return _err("正式回测区间内无数据")
                    feature_width = int(panel.width)

                if dynamic:
                    self.engine.assert_data_generation(config.asset_type, generation)
                break
            except EnrichedGenerationUnavailableError:
                attempt_basis = {}
                dynamic_quotes = None
                panel = None
                market_data = None
                if evidence is not None:
                    evidence.raw_panel, evidence.prepare_panel = None, None
                if getattr(self.engine, "_evidence", None) is not None:
                    self.engine.clear_panel_cache()
                if load_attempt + 1 >= load_attempts or (cancel_event is not None and cancel_event.is_set()):
                    raise
                gc.collect()

        if dynamic and progress_cb is not None:
            progress_cb({"day": 0, "total": 0, "date": str(config.start), "equity": 0,
                         "phase": "dynamic_signals"})

        position_policy_compute, position_policy_params = _resolve_position_policy(config)
        # Fused and weighted scores retain their numerical value for thresholds and attribution.
        # Matrix strategies and unweighted panel order_by already encode their sort direction.
        use_strategy_order = s.execution_backend == "composite" or (
            _panel_backend(s.execution_backend) and any(effective_scoring(s.meta.get("scoring"), overrides).values())
        )
        matcher_config = MatcherConfig(
            matching=config.matching,
            entry_fill=config.entry_fill,
            exit_fill=config.exit_fill,
            fees_pct=config.fees_pct,
            commission_pct=config.commission_pct,
            stamp_tax_pct=config.stamp_tax_pct,
            slippage_bps=config.slippage_bps,
            stop_loss_pct=stop_loss,
            take_profit_pct=take_profit,
            trailing_stop_pct=trailing_stop,
            trailing_take_profit_activate_pct=trailing_take_profit_activate,
            trailing_take_profit_drawdown_pct=trailing_take_profit_drawdown,
            max_hold_days=max_hold_days,
            max_positions=config.max_positions,
            max_exposure_pct=config.max_exposure_pct,
            score_min=score_min,
            score_max=score_max,
            initial_capital=config.initial_capital,
            position_sizing=config.position_sizing,
            position_policy_compute=position_policy_compute,
            position_policy_params=position_policy_params,
            minute_fill=config.minute_fill,
            asset_type=config.asset_type,
            score_descending=bool(s.meta.get("descending", True)) if use_strategy_order else True,
            hold_limit_up=hold_limit_up,
            take_profit_mode=take_profit_mode,
        )
        t_signal = time.perf_counter()
        selection_stats: dict[str, int | bool]

        if s.execution_backend == "composite":
            # composite 回测信号生成: 复用 matrix 数据加载, 逐子策略算信号后合并。
            # 退出采用来源投影(composite.merge_signal_matrices), 不串平其他子策略仓位。
            if composite_children_resolved is None:
                return _err("叠加策略子策略解析失败")
            if market_data is None:
                return _err("矩阵回测缺少基础行情矩阵")
            entry_time_mask = self._matrix_date_range_mask(
                market_data.timestamp_labels,
                config.start,
                config.end,
            )
            # 市场环境过滤(强制 T-1): 只叠加 entry, 不影响 exit
            try:
                _rm = self._build_regime_mask(
                    market_data.timestamp_labels, config.regime_filter,
                    getattr(getattr(self.engine.repo, "store", None), "data_dir", None),
                    required_start=config.start,
                    required_end=config.end,
                    evidence=evidence,
                    inputs=inputs,
                )
            except ValueError as e:
                return _err(str(e))
            if _rm is not None:
                entry_time_mask = entry_time_mask & _rm
            exit_time_mask = self._matrix_date_range_mask(
                market_data.timestamp_labels,
                config.start,
                load_end if config.mode == "full" else config.end,
            )
            sim_time_mask = self._matrix_date_range_mask(
                market_data.timestamp_labels,
                config.start,
                sim_end,
            )
            time_ids = np.flatnonzero(sim_time_mask)
            if time_ids.size == 0:
                return _err("正式回测区间内无数据")
            start_id = int(time_ids[0])
            stop_id = int(time_ids[-1]) + 1
            panel_rows = int(np.isfinite(market_data.close[start_id:stop_id]).sum())
            panel_columns = len(feature_plan.matrix_columns)
            reference_price = (
                build_minute_entry_reference(market_data.close)[start_id:stop_id]
                if matcher_config.minute_fill
                else None
            )

            merge_mode = str(params.get("merge_mode") or "union")
            min_confirm = int(params.get("min_confirm") or 0)
            # max_hold 用于退出投影窗口封顶; 无值时给一个足够大的兜底(仅靠信号退出)。
            composite_max_hold = max(int(max_hold_days or 0), 1) if max_hold_days else 250
            try:
                signal_matrix = self._generate_composite_signal_matrix(
                    composite_children_resolved,
                    market_data,
                    merge_mode,
                    min_confirm,
                    composite_max_hold,
                    timing_ms,
                )
            except ValueError as e:
                return _err(str(e))

            if evidence is not None:
                evidence.check_matrix(
                    market_data, signal_matrix,
                    lambda data: self._generate_composite_signal_matrix(
                        composite_children_resolved, data, merge_mode, min_confirm,
                        composite_max_hold, {},
                    ),
                )

            sim_market_data = slice_market_data_matrix(market_data, start_id, stop_id)
            sim_signal_matrix = slice_signal_matrix(signal_matrix, start_id, stop_id)
            sim_signal_matrix = apply_time_masks(
                sim_signal_matrix,
                entry_time_mask[start_id:stop_id],
                exit_time_mask[start_id:stop_id],
            )
            timing_ms["signals_score"] = round((time.perf_counter() - t_signal) * 1000, 1)
            if extension_filters:
                from app.backtest.entry_filtering import apply_matrix_entry_filter

                try:
                    sim_signal_matrix = apply_matrix_entry_filter(
                        inputs, sim_market_data, sim_signal_matrix, extension_filters, config.start, config.end,
                    )
                except ValueError as exc:
                    return _err(str(exc))
            if not sim_signal_matrix.entry.any():
                return _err("在指定区间内未产生买入信号")

            raw_candidates = int(sim_signal_matrix.entry.sum())
            selection_stats = {
                "strategy_matches": raw_candidates,
                "entry_candidates": raw_candidates,
                "entry_trigger_filtered": 0,
                "entry_trigger_enabled": False,
            }
            del market_data, signal_matrix

            t_matrix = time.perf_counter()
            market_matrix = build_market_matrix_from_signals(
                sim_market_data,
                sim_signal_matrix,
                entry_delay_bars=1 if matcher_config.entry_fill == "open_t+1" else 0,
                exit_delay_bars=1 if matcher_config.exit_fill == "open_t+1" else 0,
                reference_price=reference_price,
                minute_exit_trigger=matcher_config.exit_fill == "signal_next_minute",
            )
            timing_ms["matrix_build"] = round((time.perf_counter() - t_matrix) * 1000, 1)
            del sim_market_data, sim_signal_matrix
        elif s.execution_backend == "matrix_native":
            if s.matrix_strategy is None:
                return _err("矩阵策略未注册")
            if self._has_matrix_signal_override(s, overrides):
                return _err("matrix_native 策略的进出场信号由策略协议生成，不支持列信号覆盖")

            if prepared is not None:
                market_data = prepared.market_data
                entry_time_mask = prepared.entry_time_mask
                exit_time_mask = prepared.exit_time_mask
                start_id = prepared.start_id
                stop_id = prepared.stop_id
                reference_price = prepared.reference_price
                panel_rows = int(np.isfinite(market_data.close[start_id:stop_id]).sum())
                panel_columns = len(feature_plan.matrix_columns)
            else:
                if market_data is None:
                    return _err("矩阵回测缺少基础行情矩阵")
                entry_time_mask = self._matrix_date_range_mask(
                    market_data.timestamp_labels,
                    config.start,
                    config.end,
                )
                try:
                    _rm = self._build_regime_mask(
                        market_data.timestamp_labels, config.regime_filter,
                        getattr(getattr(self.engine.repo, "store", None), "data_dir", None),
                        required_start=config.start,
                        required_end=config.end,
                        evidence=evidence,
                        inputs=inputs,
                    )
                except ValueError as e:
                    return _err(str(e))
                if _rm is not None:
                    entry_time_mask = entry_time_mask & _rm
                exit_time_mask = self._matrix_date_range_mask(
                    market_data.timestamp_labels,
                    config.start,
                    load_end if config.mode == "full" else config.end,
                )
                sim_time_mask = self._matrix_date_range_mask(
                    market_data.timestamp_labels,
                    config.start,
                    sim_end,
                )
                time_ids = np.flatnonzero(sim_time_mask)
                if time_ids.size == 0:
                    return _err("正式回测区间内无数据")
                start_id = int(time_ids[0])
                stop_id = int(time_ids[-1]) + 1
                panel_rows = int(np.isfinite(market_data.close[start_id:stop_id]).sum())
                panel_columns = len(feature_plan.matrix_columns)
                reference_price = (
                    build_minute_entry_reference(market_data.close)[start_id:stop_id]
                    if matcher_config.minute_fill
                    else None
                )

            scoring = effective_scoring(s.meta.get("scoring"), overrides)
            try:
                pipeline_config = MatrixPipelineConfig(
                    basic_filter=basic_filter,
                    scoring=scoring,
                    scoring_directions=effective_scoring_directions(overrides),
                    order_by=s.meta.get("order_by"),
                    descending=bool(s.meta.get("descending", True)),
                    protect_strategy_cache=prepared is not None,
                )
                if prepared is None:
                    signal_matrix = MatrixStrategyPipeline().run(
                        s.matrix_strategy,
                        market_data,
                        params,
                        pipeline_config,
                        timing_ms,
                    )
                else:
                    with prepared.compute_cache.activate(market_data):
                        signal_matrix = MatrixStrategyPipeline().run(
                            s.matrix_strategy,
                            market_data,
                            params,
                            pipeline_config,
                            timing_ms,
                        )
            except (TypeError, ValueError) as e:
                return _err(f"矩阵策略信号计算失败: {e}")

            if evidence is not None:
                evidence.check_matrix(
                    market_data, signal_matrix,
                    lambda data: MatrixStrategyPipeline().run(
                        s.matrix_strategy, data, params, pipeline_config,
                    ),
                )

            sim_market_data = slice_market_data_matrix(market_data, start_id, stop_id)
            sim_signal_matrix = slice_signal_matrix(signal_matrix, start_id, stop_id)
            sim_signal_matrix = apply_time_masks(
                sim_signal_matrix,
                entry_time_mask[start_id:stop_id],
                exit_time_mask[start_id:stop_id],
            )
            # 叠加条件: 在矩阵 fields (依赖已并入 feature_plan) 上按 (时间, 标的)
            # 评估, AND 进 entry; exit 不动 — 已持仓卖出不受影响。
            if overlay_conditions:
                overlay_mask, overlay_err = self._overlay_matrix_mask(
                    market_data, overlay_conditions
                )
                if overlay_err is not None:
                    return _err(overlay_err)
                # np.where 产物可写, 须恢复只读不变量 (SignalMatrix 校验会拒)。
                # 该路径此前被"扩展字段不可用"挡在更早阶段, 普通列叠加同样会触发。
                overlay_entry = np.where(
                    overlay_mask[start_id:stop_id],
                    sim_signal_matrix.entry,
                    0,
                ).astype(sim_signal_matrix.entry.dtype)
                overlay_entry.flags.writeable = False
                sim_signal_matrix = replace(
                    sim_signal_matrix,
                    entry=overlay_entry,
                )
            timing_ms["signals_score"] = round((time.perf_counter() - t_signal) * 1000, 1)
            if extension_filters:
                from app.backtest.entry_filtering import apply_matrix_entry_filter

                try:
                    sim_signal_matrix = apply_matrix_entry_filter(
                        inputs, sim_market_data, sim_signal_matrix, extension_filters, config.start, config.end,
                    )
                except ValueError as exc:
                    return _err(str(exc))
            if not sim_signal_matrix.entry.any():
                return _err("在指定区间内未产生买入信号")

            raw_candidates = int(sim_signal_matrix.entry.sum())
            selection_stats = {
                "strategy_matches": raw_candidates,
                "entry_candidates": raw_candidates,
                "entry_trigger_filtered": 0,
                "entry_trigger_enabled": False,
            }
            del market_data, signal_matrix

            t_matrix = time.perf_counter()
            market_matrix = build_market_matrix_from_signals(
                sim_market_data,
                sim_signal_matrix,
                entry_delay_bars=1 if matcher_config.entry_fill == "open_t+1" else 0,
                exit_delay_bars=1 if matcher_config.exit_fill == "open_t+1" else 0,
                reference_price=reference_price,
                minute_exit_trigger=matcher_config.exit_fill == "signal_next_minute",
            )
            timing_ms["matrix_build"] = round((time.perf_counter() - t_matrix) * 1000, 1)
            del sim_market_data, sim_signal_matrix
        else:
            if panel is None or formal_range is None:
                return _err("非矩阵策略不能使用共享基础矩阵")
            if opening_order:
                opening_auction = execution.opening_match()

                days = panel["date"].filter(formal_range).unique().sort().to_list()
                opening_security_status = opening_auction.OpeningSecurityStatus(self.engine.repo.store.data_dir)
                opening_orders, opening_coverage = opening_auction.plan_orders(
                    self.engine.repo.store.data_dir, days, s, params, basic_filter, cancel_event,
                    security_status=opening_security_status,
                )
                panel, candidate_mask, entry_mask, raw_exit_mask = opening_auction.panel_decisions(panel, opening_orders)

                def audit_decisions(data):
                    return self._decision_frame(*opening_auction.panel_decisions(data, opening_orders))

                if evidence is not None:
                    evidence.record_frame("post_auction_order_inputs", opening_orders)
            else:
                # 传递本次参数解析出的虚拟列，逐日和批量过滤共享同一计划，不修改缓存的策略。
                if feature_plan.intermediate_columns:
                    s = replace(s, required_features=s.required_features | feature_plan.intermediate_columns)
                try:
                    panel, candidate_mask, entry_mask, raw_exit_mask = self._evaluate_panel_decisions(
                        panel, s, params, overrides, basic_filter, entry_signals, exit_signals,
                        factor_snapshot=factor_snapshot,
                    )
                except ValueError as exc:
                    return _err(str(exc))

                def audit_decisions(data):
                    return self._decision_frame(*self._evaluate_panel_decisions(
                        data, s, params, overrides, basic_filter, entry_signals, exit_signals,
                    ))

            if evidence is not None:
                evidence.check_panel(
                    self._decision_frame(panel, candidate_mask, entry_mask, raw_exit_mask),
                    audit_decisions,
                )
            formal_candidate_mask = candidate_mask & formal_range
            entry_mask = entry_mask & formal_range
            # 叠加条件: 在裁剪前的完整 panel (ext_*/因子列已在, polars 路径经
            # compute_signals 附带 ext 列) 上评估, 只 AND 进 entry — exit 掩码
            # 独立构建, 已持仓卖出不受影响 (与 basic_filter 同口径)。
            if config.regime_filter:
                date_values = panel.get_column("date").unique().sort().to_list()
                date_labels = tuple(str(value)[:10] for value in date_values)
                try:
                    regime_time_mask = self._build_regime_mask(
                        date_labels,
                        config.regime_filter,
                        getattr(getattr(self.engine.repo, "store", None), "data_dir", None),
                        required_start=config.start,
                        required_end=config.end,
                        evidence=evidence,
                        inputs=inputs,
                    )
                except ValueError as e:
                    return _err(str(e))
                if regime_time_mask is not None:
                    allowed_dates = [
                        value for value, allowed in zip(date_values, regime_time_mask, strict=True)
                        if allowed
                    ]
                    regime_row_mask = panel.get_column("date").is_in(allowed_dates).fill_null(False)
                    formal_candidate_mask = formal_candidate_mask & regime_row_mask
                    entry_mask = entry_mask & regime_row_mask
            exit_range = self._date_range_mask(panel, config.start, load_end) if config.mode == "full" else formal_range
            exit_mask = raw_exit_mask & exit_range
            timing_ms["signals_score"] = round((time.perf_counter() - t_signal) * 1000, 1)
            if extension_filters:
                from app.backtest.entry_filtering import panel_entry_filter

                try:
                    entry_mask = panel_entry_filter(inputs, panel, formal_range, entry_mask, extension_filters)
                except ValueError as exc:
                    return _err(str(exc))
            if not entry_mask.any():
                if opening_order and days and all(
                    str(day) in opening_coverage["missing_status_dates"] or str(day) in opening_coverage["missing_auction_dates"]
                    for day in days
                ):
                    return _err("所选日期缺少历史 ST／退市状态或正式竞价归档")
                return _err("在指定区间内未产生买入信号")

            sim_range = self._date_range_mask(panel, config.start, sim_end)
            if dynamic:
                panel = replay.execution_panel(panel, LEGACY_PRICE_SCALE)
            sim_columns = [
                column for column in feature_plan.matrix_columns | {LEGACY_PRICE_SCALE}
                if column in panel.columns
            ]
            sim_panel = panel.select(sorted(sim_columns)).filter(sim_range)
            sim_entry_mask = entry_mask.filter(sim_range)
            sim_exit_mask = exit_mask.filter(sim_range)
            if sim_panel.is_empty():
                return _err("正式回测区间内无数据")
            panel_rows = int(sim_panel.height)
            panel_columns = int(sim_panel.width)
            raw_candidates = int(sim_entry_mask.sum())
            strategy_matches = int(formal_candidate_mask.sum())
            selection_stats = {
                "strategy_matches": strategy_matches,
                "entry_candidates": raw_candidates,
                "entry_trigger_filtered": max(strategy_matches - raw_candidates, 0),
                "entry_trigger_enabled": bool(entry_signals),
            }

            t_matrix = time.perf_counter()
            shared_encoding = (
                prepared_panel.sim_encoding if prepared_panel is not None else None
            )
            # score 列只在 run 侧存在 (_apply_score 产物), 编码面板没有 —
            # 重构后两路径的市场矩阵都不含 score 场, 比对忽略它。
            _enc_cols = (
                tuple(c for c in shared_encoding.sim_columns if c != "score")
                if shared_encoding is not None else None
            )
            if (
                shared_encoding is not None
                and _enc_cols == tuple(c for c in sorted(sim_columns) if c != "score")
                and len(sim_entry_mask) == shared_encoding.panel_rows
            ):
                # P2a-2: 共享矩阵编码 — 只散布随参数变化的 score/entry/exit。
                # 列序或行数不一致 (计划漂移) 时回退整建, 回退是优化放弃而非
                # 正确性闸门, 整建结果总是正确。
                score_series = (
                    sim_panel.get_column("score")
                    if "score" in sim_panel.columns and sim_panel["score"].dtype.is_numeric()
                    else None
                )
                market_matrix = build_market_matrix_from_encoding(
                    shared_encoding,
                    score=score_series,
                    entries=sim_entry_mask,
                    exits=sim_exit_mask,
                    entry_delay_bars=1 if matcher_config.entry_fill == "open_t+1" else 0,
                    exit_delay_bars=1 if matcher_config.exit_fill == "open_t+1" else 0,
                    minute_exit_trigger=matcher_config.exit_fill == "signal_next_minute",
                )
            else:
                market_matrix = build_market_matrix(
                    sim_panel,
                    sim_entry_mask,
                    sim_exit_mask,
                    entry_delay_bars=1 if matcher_config.entry_fill == "open_t+1" else 0,
                    exit_delay_bars=1 if matcher_config.exit_fill == "open_t+1" else 0,
                    entry_signal_ids=entry_signals,
                    exit_signal_ids=exit_signals,
                    minute_exit_trigger=matcher_config.exit_fill == "signal_next_minute",
                )
            timing_ms["matrix_build"] = round((time.perf_counter() - t_matrix) * 1000, 1)
            del panel, sim_panel, sim_entry_mask, sim_exit_mask

        if dynamic:
            try:
                replay.check()
                market_matrix = dynamic_daily.exact_execution_prices(market_matrix, dynamic_quotes)
            except ValueError as exc:
                return _err(str(exc))
            finally:
                del dynamic_quotes
        if opening_order:
            t_opening = time.perf_counter()
            try:
                market_matrix, opening_fills, eligible_orders = opening_auction.match_opening_orders(
                    market_matrix, opening_orders, self.engine.repo,
                    max_orders=config.max_positions if config.mode == "position" else None,
                    slippage_bps=config.slippage_bps,
                    security_status=opening_security_status,
                )
            except ValueError as exc:
                return _err(str(exc))
            if evidence is not None:
                evidence.record_frame("continuous_open_order_outcomes", opening_fills)
                evidence.record_frame("opening_security_status", opening_security_status.snapshot())
            opening_coverage.update(
                eligible=eligible_orders,
                submitted=opening_fills.height,
                fillable=opening_fills.filter(pl.col("status") == "fillable").height,
                above_limit=opening_fills.filter(pl.col("status") == "above_limit").height,
                missing_opening_minute=opening_fills.filter(pl.col("status") == "missing_opening_minute").height,
            )
            timing_ms["opening_orders"] = round((time.perf_counter() - t_opening) * 1000, 1)
        if prepared is None and prepared_panel is None and getattr(self.engine, "_evidence", None) is not None:
            gc.collect()
        t_sim = time.perf_counter()

        # 撮合 — 两条生产路径共享同一只读 MarketMatrix。
        if config.mode == "full":
            result = self.engine.simulate_independent_market_matrix(
                market_matrix,
                opening_coverage["fillable"] if opening_order else raw_candidates,
                matcher_config,
                progress_cb,
                cancel_event,
                result_policy.simulation_options(),
            )
        else:
            result = self.engine.simulate_market_matrix(
                market_matrix,
                matcher_config,
                progress_cb,
                cancel_event,
                result_policy.simulation_options(),
            )
        timing_ms["simulate"] = round((time.perf_counter() - t_sim) * 1000, 1)
        timing_ms["statistics"] = float(result.stats.pop("statistics_ms", 0.0))

        # 检查是否被取消
        if cancel_event is not None and cancel_event.is_set():
            return StrategyBacktestResult(
                run_id=run_id,
                config=self._config_to_dict(config),
                error="cancelled",
                elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
            )

        if result.stats.get("error"):
            return _err(result.stats["error"])

        if dynamic:
            try:
                replay.check()
            except ValueError as exc:
                return _err(str(exc))
            result.stats["execution_price_basis"] = "raw_daily"
            result.stats["signal_price_basis"] = "effective_date_reconstruction"
        if opening_order:
            result.stats["execution_price_basis"] = "first_continuous_minute_open"
            result.stats["signal_price_basis"] = "official_auction_and_prior_daily"
            result.stats["opening_orders"] = opening_coverage

        timing_ms["total"] = round((time.perf_counter() - t0) * 1000, 1)
        result.stats["timing_ms"] = timing_ms
        result.stats["panel_rows"] = panel_rows
        result.stats["panel_columns"] = panel_columns
        result.stats["feature_columns"] = feature_width
        result.stats["full_feature_fallback"] = feature_plan.full_feature_fallback
        result.stats["execution_backend"] = s.execution_backend
        result.stats["selection"] = selection_stats
        result.stats["shared_market_data"] = prepared is not None
        result.stats["matrix_data_cache_hit"] = matrix_data_cache_hit
        result.stats["matrix_data_cache_status"] = matrix_data_cache_status
        result.stats["matrix_data_cache_timing_ms"] = dict(matrix_data_cache_timing_ms)
        if prepared is not None:
            result.stats["shared_market_data_bytes"] = prepared.market_data.nbytes
            result.stats["shared_prepare_timing_ms"] = prepared.prepare_timing_ms
            result.stats["matrix_compute_cache"] = prepared.compute_cache.snapshot()

        benchmark_curve = self._attach_benchmark(result) if result_policy.include_benchmark else []

        # 构建策略信息
        strategy_info = {
            "id": s.meta.get("id", config.strategy_id),
            "name": s.meta.get("name", config.strategy_id),
            "description": s.meta.get("description", ""),
            "entry_signals": entry_signals,
            "exit_signals": exit_signals,
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "hold_limit_up": hold_limit_up,
            "take_profit_mode": take_profit_mode,
            "trailing_stop": trailing_stop,
            "trailing_take_profit_activate": trailing_take_profit_activate,
            "trailing_take_profit_drawdown": trailing_take_profit_drawdown,
            "max_hold_days": max_hold_days,
            "full_horizon_days": full_horizon_days,
            "score_min": score_min,
            "score_max": score_max,
            "source": s.source,
            "execution_backend": s.execution_backend,
            **(
                {
                    "composite_children": [
                        {
                            "id": cid,
                            "weight": cw,
                        }
                        for cid, cw in getattr(self, "_composite_children_weights", [])
                    ]
                }
                if s.execution_backend == "composite"
                else {}
            ),
        } if result_policy.include_strategy_info else {}

        selected_stats = result_policy.select_stats(result.stats)

        # 因子归因 (fail-open): 快照与成交按信号日关联, 失败只记日志不影响结果
        factor_attribution = None
        if factor_snapshot and result.trades and result_policy.include_trades:
            try:
                factor_attribution = _factor_attribution_summary(
                    factor_snapshot["frame"], result.trades
                )
            except Exception as exc:  # noqa: BLE001 — 记录可选分析或用户表达式失败
                logger.warning("factor attribution failed: %s", exc)

        elapsed = (time.perf_counter() - t0) * 1000

        return StrategyBacktestResult(
            run_id=run_id,
            config=self._config_to_dict(config),
            stats=selected_stats,
            equity_curve=result.equity_curve if result_policy.include_curves else [],
            drawdown_curve=result.drawdown_curve if result_policy.include_curves else [],
            benchmark_curve=benchmark_curve,
            trades=(
                [self._trade_to_dict(t, opening=opening if opening_order else None) for t in result.trades]
                if result_policy.include_trades
                else []
            ),
            per_symbol_stats=(
                result.per_symbol_stats
                if result_policy.include_per_symbol_stats
                else []
            ),
            strategy_info=strategy_info,
            factor_attribution=factor_attribution,
            elapsed_ms=round(elapsed, 1),
        )

    # ── 分钟策略回测: 逐日回放入场 + 日K矩阵离场 ──

    def _run_minute_backtest(
        self,
        config: StrategyBacktestConfig,
        s: StrategyDef,
        params: dict,
        overrides: dict,
        *,
        stop_loss,
        take_profit,
        hold_limit_up: bool = False,
        take_profit_mode: Literal["intraday", "close"] = "intraday",
        trailing_stop,
        trailing_take_profit_activate,
        trailing_take_profit_drawdown,
        max_hold_days,
        score_min,
        score_max,
        progress_cb,
        cancel_event,
        result_policy: BacktestResultPolicy,
        run_id: str,
        t0: float,
        evidence=None,
    ) -> StrategyBacktestResult:
        def _err(msg: str) -> StrategyBacktestResult:
            return StrategyBacktestResult(
                run_id=run_id,
                config=self._config_to_dict(config),
                error=msg,
                elapsed_ms=(time.perf_counter() - t0) * 1000,
            )

        if not hasattr(minute_strategy, "run_minute_backtest"):
            return _err("分钟回测需要 Tivelo Backtest 0.1.0a5 或更高版本，请升级回测引擎")
        etf = config.asset_type == "etf"
        if config.asset_type not in {"stock", "etf"}:
            return _err("分钟策略回测仅支持 A 股和 ETF")
        if etf and "etf" not in s.meta.get("asset_types", ()):
            return _err("该分钟策略未声明支持 ETF")
        if etf:
            # 全量模拟尊重页面的兜底上限，仓位模拟未指定期限时允许隔夜至 T+1。
            if max_hold_days is None:
                max_hold_days = config.holding_days if config.mode == "full" else 1
            if type(max_hold_days) is not int or max_hold_days < 1:
                return _err("最长持仓天数须为正整数，T+0 由基金规则决定")
        if etf and s.meta.get("minute_exit"):
            return _err("股票专用的扩展卖点不适用于 ETF 分钟策略")
        if etf and config.regime_filter:
            return _err("ETF 分钟策略不支持市场环境过滤")
        if etf and config.position_sizing == "policy":
            if config.mode == "full":
                return _err("全量模拟按候选独立统计，自定义仓位策略请使用仓位模拟")
            if not config.position_policy:
                return _err("请选择自定义仓位策略")
        if config.exit_fill == "signal_next_minute":
            return _err("分钟策略回测暂不支持「信号触发卖出」离场口径")

        next_limit = not etf and s.meta.get("minute_entry") == "next_minute_limit"
        minute_exit = s.meta.get("minute_exit")
        from app.strategy_library import adapter as strategy_adapter

        execution = strategy_adapter(s)
        if execution:
            try:
                execution.validate_exit(s.meta, max_hold_days)
            except ValueError as exc:
                return _err(str(exc))
        if minute_exit:
            if not execution or not next_limit:
                return _err("当前策略未安装对应的分钟退出扩展")
            if hold_limit_up or any(x is not None for x in (
                stop_loss, take_profit, trailing_stop, trailing_take_profit_activate, trailing_take_profit_drawdown,
            )):
                return _err("动态分钟卖点不叠加日线止盈止损或涨停锁仓，请关闭后重试")
            if config.position_sizing == "policy" or config.position_policy or config.regime_filter:
                return _err("动态分钟卖点不支持自定义仓位策略或市场环境过滤")
        if next_limit:
            if config.exit_fill != "open_t+1" and not minute_exit:
                return _err("下一分钟限价策略请使用开盘退出口径")
            # 常规限价策略在开盘退出。动态策略用内置分钟卖点，期限决定是否允许续持。
            if max_hold_days is None:
                max_hold_days = s.max_hold_days
            if type(max_hold_days) is not int or max_hold_days < 1:
                return _err("下一分钟限价策略的最长持仓天数必须为正整数")
            if config.symbols:
                return _err("限价策略需要全市场分钟行情，请选择全部 A 股")
            cap = s.meta.get("minute_position_limit")
            # 上方已校验本机分钟卖点扩展，扩展自行管理组合。通用限价撮合仍最多两只。
            max_slots = 9 if minute_exit else 2
            if type(cap) is not int or not 1 <= cap <= max_slots or config.max_positions < 1:
                return _err("请检查限价策略的最大持仓数")
            capacity = min(config.max_positions, cap, int(params.get("max_picks", cap)))
            if capacity < 1:
                return _err("每日候选名额至少为 1")
            if "max_picks" in params:
                params = {**params, "max_picks": capacity}
            # Preserve the configured per-slot budget when the strategy uses
            # fewer slots. Otherwise one pick takes the entire account.
            config = replace(
                config, max_positions=capacity, params=params,
                max_exposure_pct=config.max_exposure_pct * capacity / config.max_positions,
            )

        minute_days = self.engine.repo.list_minute_dates(config.start, config.end, config.asset_type)
        if not minute_days and etf:
            return _err("回测区间内无 ETF 分钟K数据，请先同步 ETF 分钟K")
        if not minute_days:
            earliest = self.engine.repo.earliest_minute_date()
            hint = f"本地分钟K最早到 {earliest}, " if earliest else "本地无分钟K数据, "
            return _err(
                f"回测区间内无分钟K数据: {hint}请先用「扩展分钟K历史」拉取, 或开启盘中分钟增量"
            )

        # 日线面板一次加载: 覆盖首个回测日的日线窗口 + 模拟区间 (含 full 模式尾部)。
        daily_bars = int(s.minute_daily_bars or 0)
        feature_plan = minute_replay_feature_plan(daily_bars, config.asset_type)
        load_start = minute_panel_start(config.start, max(daily_bars, 61) if etf and config.position_sizing == "policy" else daily_bars)
        full_horizon_days = int(max_hold_days or config.holding_days or 5)
        load_end = config.end
        if config.mode == "full":
            try:
                load_end = config.end + timedelta(days=(full_horizon_days + 5) * 2)
            except OverflowError:
                return _err("最长持仓天数超出可回测的日期范围")
        sim_end = load_end if config.mode == "full" else config.end

        timing_ms: dict[str, float] = {}
        t_load = time.perf_counter()
        inputs = getattr(self.engine, "_entry_data", None)
        dynamic = config.price_basis == "dynamic"
        try:
            panel_symbols = config.symbols
            if next_limit and execution:
                # Determine the universe before replay, independent of later signals.
                panel_symbols = execution.minute_symbols(s.meta, self.engine.repo.store.data_dir)
            if inputs is not None:
                inputs.set_scope(load_start, load_end, panel_symbols)
            if dynamic:
                from app.backtest import dynamic_daily

                if progress_cb is not None:
                    progress_cb({"phase": "dynamic_prepare", "day": 0, "total": 0, "date": str(config.start)})
                panel = dynamic_daily.load_minute_panel(
                    self.engine, panel_symbols, load_start, load_end, feature_plan,
                    evidence=evidence, cancel_event=cancel_event,
                )
            else:
                panel = self.engine.load_panel_for_backtest(
                    panel_symbols, load_start, load_end, feature_plan, asset_type=config.asset_type,
                    **({"price_basis": config.price_basis} if config.price_basis == "hfq" else {}),
                    **({"evidence": evidence} if evidence is not None else {}),
                )
        except (ValueError, OSError, pl.exceptions.PolarsError) as e:
            return _err(f"回测特征准备失败: {e}")
        timing_ms["load_panel"] = round((time.perf_counter() - t_load) * 1000, 1)
        if panel.is_empty():
            return _err("无日线数据, 请检查日期范围或先运行盘后管道")
        try:
            position_policy_compute, position_policy_params = _resolve_position_policy(config)
        except ValueError as exc:
            return _err(str(exc))
        matcher_config = MatcherConfig(
            matching=config.matching,
            entry_fill="close_t",
            exit_fill=config.exit_fill,
            fees_pct=config.fees_pct,
            commission_pct=config.commission_pct,
            stamp_tax_pct=config.stamp_tax_pct,
            slippage_bps=config.slippage_bps,
            stop_loss_pct=stop_loss,
            take_profit_pct=take_profit,
            trailing_stop_pct=trailing_stop,
            trailing_take_profit_activate_pct=trailing_take_profit_activate,
            trailing_take_profit_drawdown_pct=trailing_take_profit_drawdown,
            max_hold_days=max_hold_days,
            max_positions=config.max_positions,
            max_exposure_pct=config.max_exposure_pct,
            score_min=score_min,
            score_max=score_max,
            initial_capital=config.initial_capital,
            position_sizing=config.position_sizing,
            position_policy_compute=position_policy_compute,
            position_policy_params=position_policy_params,
            # 分钟策略的成交价由 entry_price_override 提供 (分钟收盘或核验后的限价),
            # 不再叠加日线口径的分钟成交细化。
            minute_fill=False,
            hold_limit_up=hold_limit_up,
            take_profit_mode=take_profit_mode,
        )

        adapter = MinuteSignalReplayer(self.engine, self.strategy_engine)
        runner = minute_strategy.run_minute_backtest
        details = {}
        if etf:
            from functools import partial

            from app.backtest.etf_minute import run_etf_minute
            from app.etf_rules import etf_rules

            policy = etf_rules(getattr(getattr(self.engine.repo, "store", None), "data_dir", None))
            matcher_config = replace(matcher_config, asset_type="etf", score_descending=s.meta.get("descending", True))
            overrides = {
                **overrides, "basic_filter": _basic_filter_for_asset(
                    self._effective_basic_filter(s, overrides), "etf",
                ),
            }
            order_settings = overrides.get("etf_orders", s.meta.get("etf_orders", {}))
            if not isinstance(order_settings, dict):
                return _err("ETF 委托配置需要提供对象")
            # 策略文件的 META 只能声明交易参数，不能代用户授权向外部发送回测标的。
            if "etf_orders" not in overrides and "public_actions" in order_settings:
                order_settings = {**order_settings, "public_actions": False}
            one_minute = s.meta.get("minute_entry") == "next_minute_limit"
            if one_minute and not order_settings.get("buy"):
                order_settings = {**order_settings, "buy": {"ticks": 0}}
            runner = partial(
                run_etf_minute, order_settings=order_settings, one_minute=one_minute,
                explicit_symbols=bool(config.symbols), repo=self.engine.repo, policy=policy, details=details,
                exit_time=overrides.get("etf_exit_time", "14:50"), evidence=evidence,
            )
        if minute_exit:
            runner = execution.minute_runner(self.engine.repo, params, details, evidence)
        try:
            run = runner(
                panel, matcher_config,
                start=config.start, end=config.end, simulation_end=sim_end, mode=config.mode,
                progress_cb=progress_cb, cancel_event=cancel_event, options=result_policy.simulation_options(),
                exit_on_entry_seal=next_limit and bool(s.meta.get("exit_on_entry_seal")),
                observe_panel=(
                    (lambda frame: evidence.record_frame("minute_daily_features", frame))
                    if evidence is not None else None
                ),
                **adapter.inputs(
                    s, panel=panel, minute_days=minute_days, params=params, overrides=overrides,
                    symbols=config.symbols, evidence=evidence, price_basis=config.price_basis,
                    asset_type=config.asset_type,
                ),
            )
        except TiveloError as exc:
            return _err("cancelled" if exc.code == ErrorCode.CANCELLED else str(exc))
        except (ValueError, OSError, pl.exceptions.PolarsError) as exc:
            return _err(f"分钟回放失败: {exc}")
        replay, result = run.replay, run.simulation
        if not replay.hits:
            skipped_hint = (
                f" (区间内 {len(replay.skipped_days)} 个交易日缺分钟K分区被跳过)"
                if replay.skipped_days else ""
            )
            return _err("在指定区间内未产生买入信号" + skipped_hint)
        if result.stats.get("error"):
            return _err(result.stats["error"])
        raw_candidates = run.candidate_count
        trigger_times = run.trigger_times
        timing_ms["minute_replay"] = replay.elapsed_ms
        timing_ms["matrix_build"] = round(run.matrix_build_ms, 1)
        timing_ms["simulate"] = round(run.simulate_ms, 1)
        timing_ms["statistics"] = float(result.stats.pop("statistics_ms", 0.0))
        timing_ms["total"] = round((time.perf_counter() - t0) * 1000, 1)
        result.stats["timing_ms"] = timing_ms
        result.stats["panel_rows"] = run.panel_rows
        result.stats["panel_columns"] = 0
        result.stats["feature_columns"] = 0
        result.stats["execution_backend"] = s.execution_backend
        result.stats["selection"] = {
            "strategy_matches": replay.strategy_matches,
            "entry_candidates": raw_candidates,
            "entry_trigger_filtered": max(replay.strategy_matches - raw_candidates, 0),
            "entry_trigger_enabled": False,
        }
        result.stats["minute_replay"] = {
            "replayed_days": replay.replayed_days,
            "skipped_days": [str(day) for day in replay.skipped_days[:50]],
            "skipped_day_count": len(replay.skipped_days),
            "dropped_axis_hits": run.dropped_axis_hits,
        }

        benchmark_curve = self._attach_benchmark(result) if result_policy.include_benchmark else []
        strategy_info = {
            "id": s.meta.get("id", config.strategy_id),
            "name": s.meta.get("name", config.strategy_id),
            "description": s.meta.get("description", ""),
            "entry_signals": [],
            "exit_signals": [],
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "hold_limit_up": hold_limit_up,
            "take_profit_mode": take_profit_mode,
            "trailing_stop": trailing_stop,
            "trailing_take_profit_activate": trailing_take_profit_activate,
            "trailing_take_profit_drawdown": trailing_take_profit_drawdown,
            "max_hold_days": max_hold_days,
            "full_horizon_days": full_horizon_days,
            "score_min": score_min,
            "score_max": score_max,
            "source": s.source,
            "execution_backend": s.execution_backend,
        } if result_policy.include_strategy_info else {}

        trades = (
            [self._trade_to_dict(t) for t in result.trades]
            if result_policy.include_trades
            else []
        )
        # 入场时间戳补分钟: 交易记录携带触发分钟 (HH:MM), 与日线回测的纯日期区分。
        for i, trade in enumerate(trades):
            if etf:
                trade.update(details[i])
                continue
            entry_text = str(trade.get("entry_date") or "")
            try:
                key = (str(trade.get("symbol")), date.fromisoformat(entry_text[:10]))
            except ValueError:
                continue
            trigger = trigger_times.get(key)
            if trigger:
                trade["entry_date"] = f"{entry_text[:10]} {trigger}"
            if minute_exit:
                trade.update(details[key])

        effective_config = self._config_to_dict(config)
        if etf:
            effective_config.update(
                minute_exit="etf_intraday", timing_mode="etf_intraday", etf_orders=order_settings,
                etf_exit_time=overrides.get("etf_exit_time", "14:50"), etf_rule_version=policy.fingerprint,
            )
        if minute_exit:
            effective_config.update(minute_exit=minute_exit, timing_mode="custom")
            if strategy_info:
                strategy_info["minute_exit"] = minute_exit
        selected_stats = result_policy.select_stats(result.stats)
        elapsed = (time.perf_counter() - t0) * 1000
        return StrategyBacktestResult(
            run_id=run_id,
            config=effective_config,
            stats=selected_stats,
            equity_curve=result.equity_curve if result_policy.include_curves else [],
            drawdown_curve=result.drawdown_curve if result_policy.include_curves else [],
            benchmark_curve=benchmark_curve,
            trades=trades,
            per_symbol_stats=(
                result.per_symbol_stats
                if result_policy.include_per_symbol_stats
                else []
            ),
            strategy_info=strategy_info,
            elapsed_ms=round(elapsed, 1),
        )

    # ── 全量模拟 (策略能力统计, 不建组合不算净值) ──

    def _run_full_simulation(
        self,
        panel: pl.DataFrame,
        entry_mask: pl.Series,
        holding_days: int,
    ) -> SimResult:
        """对 entry_mask 命中的全部候选, 算持有 N 天后的前瞻收益统计。

        不受 max_positions/资金约束, 反映策略能力本身。
        equity_curve 复用为"累计日均超额收益曲线"(基准归零)。
        """
        n = holding_days if holding_days and holding_days > 0 else 5

        df = panel.with_columns([
            entry_mask.cast(pl.Boolean).alias("_is_candidate"),
            (pl.col("close").shift(-n).over("symbol") / pl.col("close") - 1).alias("_fwd_return"),
        ]).filter(
            pl.col("_is_candidate")
            & pl.col("_fwd_return").is_not_null()
            & pl.col("_fwd_return").is_not_nan()
        )

        if df.is_empty():
            return self.engine._empty_result()

        fwd = df["_fwd_return"].to_numpy()
        wins = fwd[fwd > 0]
        losses = fwd[fwd <= 0]
        avg_win = float(wins.mean()) if wins.size else 0.0
        avg_loss = abs(float(losses.mean())) if losses.size else 0.0

        # 按持有期每日真实涨跌幅展开到日均活跃组合 (避免把 N 天前瞻收益按天重复复利)
        ret_frame = panel.with_columns([
            entry_mask.cast(pl.Boolean).alias("_is_candidate"),
            (pl.col("close") / pl.col("close").shift(1).over("symbol") - 1).alias("_daily_ret"),
        ])
        valid_entries = df.select(["symbol", "date"]).with_row_index("_cid")
        # 每日每只标的的活跃持有数 (信号后第 1..n 交易日处于持仓中)
        panel_indexed = (
            ret_frame.join(valid_entries, on=["symbol", "date"], how="left")
            .with_columns(pl.col("_cid").is_not_null().cast(pl.Int32).alias("_is_entry"))
            .with_columns(
                (
                    pl.col("_is_entry").shift(1).fill_null(0).rolling_sum(n, min_samples=1).over("symbol")
                ).alias("_active_slots")
            )
            .filter(
                (pl.col("_active_slots") > 0)
                & pl.col("_daily_ret").is_not_null()
                & pl.col("_daily_ret").is_not_nan()
            )
        )
        daily = (
            panel_indexed.group_by("date").agg(
                ((pl.col("_daily_ret") * pl.col("_active_slots")).sum() / pl.col("_active_slots").sum()).alias("avg_ret"),
                pl.col("_active_slots").sum().alias("n_cand"),
            ).sort("date")
        )

        equity_curve: list[dict] = []
        equity = 1.0
        peak = 1.0
        drawdown_curve: list[dict] = []
        for row in daily.iter_rows(named=True):
            ret = max(float(row["avg_ret"] or 0.0), -0.9999)
            equity *= (1 + ret)
            peak = max(peak, equity)
            dd = (equity - peak) / peak if peak > 0 else 0.0
            d_str = str(row["date"])[:10]
            equity_curve.append({
                "date": d_str,
                "value": round(equity, 4),
                "positions": int(row["n_cand"]),
            })
            drawdown_curve.append({"date": d_str, "value": round(dd, 4)})

        total_return = equity - 1.0
        max_dd = min((d["value"] for d in drawdown_curve), default=0.0)

        # 日收益序列算 Sharpe (年化)
        daily_rets = daily["avg_ret"].to_numpy()
        sharpe = (
            float(daily_rets.mean() / daily_rets.std() * np.sqrt(252))
            if daily_rets.size > 1 and daily_rets.std() > 0 else 0.0
        )

        # 收益分布直方图: 按 [-20%, +20%] 分 21 档 (每档 2%), 超出归入首尾档
        lo, hi, nbins = -0.20, 0.20, 20
        clipped = np.clip(fwd, lo, hi)
        counts, edges = np.histogram(clipped, bins=nbins, range=(lo, hi))
        dist = [
            {
                "range": f"{(edges[i]*100):+.0f}~{(edges[i+1]*100):+.0f}%",
                "count": int(counts[i]),
                "ratio": round(float(counts[i] / fwd.size), 4) if fwd.size else 0.0,
            }
            for i in range(nbins)
        ]

        stats = {
            "mode": "full",
            "n_candidates": int(fwd.size),
            "n_days": int(daily.height),
            "avg_daily_candidates": round(float(daily["n_cand"].mean()), 1),
            "avg_return": round(float(fwd.mean()), 4),
            "median_return": round(float(np.median(fwd)), 4),
            "win_rate": round(float(wins.size / fwd.size), 4) if fwd.size else 0.0,
            "profit_factor": round(avg_win / avg_loss, 2) if avg_loss > 0 else None,
            "best": round(float(fwd.max()), 4),
            "worst": round(float(fwd.min()), 4),
            "total_return": round(float(total_return), 4),
            "max_drawdown": round(float(max_dd), 4),
            "sharpe": round(sharpe, 2),
            "return_distribution": dist,
        }

        result = SimResult(
            equity_curve=equity_curve,
            drawdown_curve=drawdown_curve,
            trades=[],
            per_symbol_stats=[],
            stats=stats,
        )
        self._attach_benchmark(result)
        return result

    # ── 向量化信号生成 ──

    @staticmethod
    def _date_range_mask(panel: pl.DataFrame, start: date, end: date) -> pl.Series:
        return panel.select(
            ((pl.col("date") >= start) & (pl.col("date") <= end)).alias("_range")
        )["_range"].fill_null(False).cast(pl.Boolean)

    @staticmethod
    def _matrix_date_range_mask(
        timestamp_labels: tuple[str, ...],
        start: date,
        end: date,
    ) -> np.ndarray:
        start_text = str(start)
        end_text = str(end)
        return np.fromiter(
            (start_text <= label[:10] <= end_text for label in timestamp_labels),
            dtype=bool,
            count=len(timestamp_labels),
        )

    @staticmethod
    def _clamp_regime_formal_start(
        config: StrategyBacktestConfig, labels: tuple[str, ...] | list[str]
    ) -> StrategyBacktestConfig:
        """环境过滤下正式起点=面板首日 (无前驱交易日) 时, 顺延到第二个交易日。

        数据边界即正式起点 (如「全部」范围) 时, T-1 环境校验会 fail-closed 拒绝;
        首日降级为预热后, 其环境即成为次日的 T-1, 仅损失 1 个正式交易日。
        """
        from app.backtest.regime_alignment import clamp_formal_start_for_regime

        shifted = clamp_formal_start_for_regime(labels, config.start, config.regime_filter)
        if shifted is not None and shifted != config.start:
            return replace(config, start=shifted)
        return config

    @staticmethod
    def _build_regime_mask(
        timestamp_labels: tuple[str, ...],
        regime_filter: dict | None,
        data_dir: Path | None,
        *,
        required_start: date | None = None,
        required_end: date | None = None,
        evidence=None,
        inputs=None,
    ) -> np.ndarray | None:
        """构造逐日 T-1 regime mask, 保留历史静态入口兼容调用方。"""
        if not regime_filter:
            return None
        allowed_states = set(regime_filter.get("states") or [])
        min_score = regime_filter.get("min_score")
        if not allowed_states and min_score is None:
            return None
        if data_dir is None:
            raise ValueError("市场环境过滤不可用: 未找到环境数据目录")

        from app.backtest.regime_alignment import build_regime_filter_mask
        from app.services import regime_builder

        regime_df = inputs.builtin() if inputs is not None else regime_builder.load_regime_history(data_dir)
        if evidence is not None:
            evidence.record_frame("regime_history", regime_df)
        regime_by_date = {
            row["date"]: {
                "state": row.get("state", ""),
                "score": row.get("score", 0),
            }
            for row in regime_df.iter_rows(named=True)
            if row.get("date") is not None
        }
        return build_regime_filter_mask(
            timestamp_labels,
            regime_filter,
            regime_by_date,
            required_start=required_start,
            required_end=required_end,
        )

    def _evaluate_panel_decisions(
        self, panel, strategy, params, overrides, basic_filter, entry_signals, exit_signals,
        *, factor_snapshot=None,
    ):
        """生产回测与时间切片检查共用信号管线，日期/成交延迟在其后应用。"""
        if REPLAY_SCALE in panel.columns:
            return current_replay().evaluate_panel_decisions(
                panel, strategy, params, overrides, basic_filter, entry_signals, exit_signals,
                evaluate=self._evaluate_panel_decisions,
                candidate_filter=self._build_candidate_filter_mask,
                factor_snapshot=factor_snapshot,
            )
        # 与选股一致，允许策略在过滤阶段直接读取评分或排序用的均线乖离率。
        # 仅提前算逐行因子，归一化评分仍只在筛选通过的候选集上进行。
        scoring = effective_scoring(strategy.meta.get("scoring"), overrides)
        fields = {name for name, weight in scoring.items() if weight}
        fields.add(strategy.meta.get("order_by"))
        temporary = MA_BIAS_FACTORS.intersection(fields).difference(panel.columns)
        if temporary:
            panel = materialize_scoring_columns(panel, temporary)
        basic_mask = None
        if basic_filter and basic_filter.get("enabled", True):
            expr = StrategyEngine._basic_filter_expr(panel, basic_filter)
            if expr is not None:
                basic_mask = panel.select(expr.alias("_basic"))["_basic"].fill_null(False).cast(pl.Boolean)
        candidate = self._build_candidate_filter_mask(panel, strategy, params, basic_mask)
        overlay = StrategyEngine._effective_overlay(overrides)
        if overlay:
            mask, error = self._overlay_panel_mask(panel, overlay)
            if error is not None:
                raise ValueError(error)
            if mask is not None:
                candidate = candidate & mask
        panel = self._apply_score(
            panel, strategy, overrides, universe_mask=candidate, factor_snapshot=factor_snapshot,
        )
        if temporary:
            panel = panel.drop(temporary, strict=False)
        entry = self._build_entry_mask_from_candidate(panel, candidate, strategy, entry_signals)
        exits = self._build_signal_mask(panel, exit_signals, "_exit")
        return panel, candidate, entry, exits

    @staticmethod
    def _decision_frame(panel, candidate, entry, exits):
        names = [
            name for name, dtype in panel.schema.items()
            if name in {"symbol", "date"} or dtype.is_numeric() or dtype == pl.Boolean
        ]
        return panel.select(names).with_columns(
            candidate.rename("_audit_candidate"), entry.rename("_audit_entry"), exits.rename("_audit_exit"),
        )

    def _build_candidate_filter_mask(
        self,
        panel: pl.DataFrame,
        s: StrategyDef,
        params: dict,
        basic_mask: pl.Series | None = None,
    ) -> pl.Series:
        """Apply the scanner's history, basic and daily snapshot filters in order."""
        if not s.filter_history_fn and not s.filter_fn:
            if basic_mask is not None:
                return basic_mask
            return pl.Series("_candidate_filter", [True] * len(panel), dtype=pl.Boolean)

        keys = ["symbol", "date"]
        try:
            if bias_fields := s.required_features & MA_BIAS_FACTORS:
                panel = materialize_scoring_columns(panel, bias_fields)
            candidates = s.filter_history_fn(panel, params) if s.filter_history_fn else panel
            if basic_mask is not None:
                if candidates is panel:
                    candidates = panel.filter(basic_mask)
                else:
                    eligible = panel.select(keys).filter(basic_mask)
                    candidates = candidates.join(eligible, on=keys, how="semi", maintain_order="left")
            if not candidates.is_empty():
                if s.filter_backtest_fn is not None:
                    candidates = s.filter_backtest_fn(candidates, params)
                elif s.filter_fn:
                    # Plugins may read the DataFrame eagerly. Pass the same daily snapshot as scan.
                    daily_keys = [
                        StrategyEngine._apply_daily_filter(day, s.filter_fn, params).select(keys)
                        for _, day in candidates.group_by("date", maintain_order=True)
                    ]
                    candidates = pl.concat(daily_keys)
            matched = candidates.select(keys).unique().with_columns(pl.lit(True).alias("_hit"))
            marked = panel.select(keys).join(matched, on=keys, how="left", maintain_order="left")
            return marked["_hit"].fill_null(False)
        except Exception as exc:
            raise ValueError(f"策略候选过滤失败: {exc}") from exc

    @staticmethod
    def _overlay_panel_mask(
        panel: pl.DataFrame, conditions: list[dict]
    ) -> tuple[pl.Series | None, str | None]:
        """叠加条件 → panel 行布尔掩码 (polars 路径)。出错返回 (None, errmsg)。

        复用引擎侧同一套编译/物化/fail-closed 语义: 注册表因子列缺失时先物化,
        物化后仍缺列 (扩展表被删等) 报可读错误而不是静默放宽。
        """
        from app.strategy import custom_signals

        if HAS_SHARED_RESEARCH:
            from tivelo_backtest.research.overlays import overlay_panel_mask
            return overlay_panel_mask(panel,conditions,custom_signals=custom_signals)
        try:
            expr = custom_signals.build_overlay_expr(conditions)
        except ValueError as e:
            return None, f"叠加条件编译失败: {e}"
        if expr is None:
            return None, None
        try:
            enriched = custom_signals.materialize_factor_columns(
                panel, {"__overlay__": expr}
            )
            mask = enriched.select(expr.fill_null(False).alias("__overlay__"))[
                "__overlay__"
            ]
            return mask.cast(pl.Boolean), None
        except Exception as e:  # noqa: BLE001 — 记录可选分析或用户表达式失败
            missing = custom_signals.overlay_missing_columns(conditions, panel.columns)
            detail = f"，缺失列: {', '.join(missing)}" if missing else f": {e}"
            return None, f"叠加条件评估失败{detail}"

    if HAS_SHARED_RESEARCH:
        from tivelo_backtest.research.overlays import shift_time as _shift_time
        _shift_time = staticmethod(_shift_time)
    else:
        @staticmethod
        def _shift_time(arr: np.ndarray, days: int) -> np.ndarray:
            """沿时间轴取 N 个交易日前的值 (前 days 行置 NaN, 与 polars shift 同语义)。

            NaN 在比较结果里一律不命中 (调用方统一 AND ~isnan), 即越界/缺数据
            fail-closed, 与 polars 路径 fill_null(False) 对齐。
            """
            if days <= 0:
                return arr
            out = np.full(arr.shape, np.nan, dtype=float)
            if days < arr.shape[0]:
                out[days:] = arr[:-days]
            return out

    @classmethod
    def _overlay_matrix_mask(
        cls, market_data: MarketDataMatrix, conditions: list[dict]
    ) -> tuple[np.ndarray | None, str | None]:
        """叠加条件 → (T,A) 布尔掩码 (matrix 路径)。出错返回 (None, errmsg)。

        在 market_data.fields (float 数组) 上元素级评估; NaN (缺数据日) 一律
        不命中, 与 polars 路径 fill_null(False) 同语义。leftDays/rightDays
        沿时间轴回看 N 个交易日 (越界前置 NaN → 不命中)。字符串字段在保存期
        已对 matrix_native 策略拒绝, 这里对 contains 再兜底拦截。
        """
        if REPLAY_SCALE in market_data.fields:
            return current_replay().overlay_matrix_mask(market_data, conditions, cls._overlay_matrix_mask)
        if HAS_SHARED_RESEARCH:
            from tivelo_backtest.research.overlays import overlay_matrix_mask
            return overlay_matrix_mask(market_data, conditions)
        n_times = len(market_data.timestamp_labels)
        n_assets = len(market_data.symbols)
        mask = np.ones((n_times, n_assets), dtype=bool)
        for i, c in enumerate(conditions):
            op = c.get("op")
            fn = _OVERLAY_NP_OPS.get(op)
            if fn is None:
                return None, f"第 {i+1} 个叠加条件: matrix 路径不支持运算符 {op!r}"
            left = str(c.get("left", ""))
            if left not in market_data.fields:
                return None, (
                    f"叠加条件引用的列不在回测矩阵中: {left} "
                    "(请检查扩展数据拉取/因子计算是否可用)"
                )
            left_days = int(c.get("leftDays", 0) or 0)
            right_days = int(c.get("rightDays", 0) or 0)
            left_arr = cls._shift_time(
                np.asarray(market_data.fields[left], dtype=float), left_days
            )
            right = c.get("right")
            if isinstance(right, str) and right.startswith("field:"):
                col = right[len("field:"):]
                if col not in market_data.fields:
                    return None, f"叠加条件引用的列不在回测矩阵中: {col}"
                right_arr = cls._shift_time(
                    np.asarray(market_data.fields[col], dtype=float), right_days
                )
                cond = fn(left_arr, right_arr) & ~np.isnan(left_arr) & ~np.isnan(right_arr)
            else:
                try:
                    value = float(right)  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    return None, f"第 {i+1} 个叠加条件: 右值必须是数字 (matrix 路径)"
                cond = fn(left_arr, value) & ~np.isnan(left_arr)
            mask &= cond
        return mask, None

    def _build_entry_mask_from_candidate(
        self,
        panel: pl.DataFrame,
        candidate_mask: pl.Series,
        s: StrategyDef,
        entry_signals: list[str],
    ) -> pl.Series:
        """向量化生成买入掩码：候选层 AND 买点层；无买点时只用策略候选层。"""
        if HAS_SHARED_RESEARCH:
            from tivelo_backtest.research.overlays import entry_mask
            return entry_mask(panel,candidate_mask,entry_signals,
                has_filter=bool(s.filter_history_fn or s.filter_fn),signal_mask=self._build_signal_mask)
        signal_mask = self._build_signal_mask(panel, entry_signals, "_entry_signal")
        if entry_signals:
            return candidate_mask & signal_mask
        if s.filter_history_fn or s.filter_fn:
            return candidate_mask
        return pl.Series("_entry", [False] * len(panel), dtype=pl.Boolean)

    def _build_entry_mask(
        self,
        panel: pl.DataFrame,
        s: StrategyDef,
        params: dict,
        entry_signals: list[str],
    ) -> pl.Series:
        """兼容旧调用: 候选层 AND 买点层。"""
        candidate_mask = self._build_candidate_filter_mask(panel, s, params)
        return self._build_entry_mask_from_candidate(panel, candidate_mask, s, entry_signals)

    _build_signal_mask = staticmethod(panel_signal_mask)

    def _attach_benchmark(self, result: SimResult) -> list[dict]:
        # 全量模式可能在信号窗口结束后才平仓，基准要覆盖实际净值区间。
        equity = result.equity_curve
        curve = self._build_benchmark_curve(
            date.fromisoformat(str(equity[0]["date"])[:10]),
            date.fromisoformat(str(equity[-1]["date"])[:10]),
        ) if equity else []
        result.stats.update(benchmark_stats(equity, curve, result.stats.get("total_return")))
        return curve

    def _build_benchmark_curve(self, start: date, end: date) -> list[dict]:
        try:
            df = self.engine.repo.get_index_daily(
                BENCHMARK_SYMBOL, start, end, columns=["date", "close"], include_live=False,
            )
            if df.is_empty() or not {"date", "close"}.issubset(df.columns):
                return []
            evidence = getattr(self.engine, "_evidence", None)
            if evidence is not None:
                evidence.record_frame("benchmark", df)

            # 基准是可选数据。相同报价去重，同日收盘价冲突时按缺日处理。
            df = (
                df.select(
                    pl.col("date").cast(pl.String).str.slice(0, 10).cast(pl.Date, strict=False),
                    pl.col("close").cast(pl.Float64, strict=False),
                )
                .filter(pl.col("date").is_between(start, end), pl.col("close").is_finite(), pl.col("close") > 0)
                .unique()
                .filter(pl.col("date").is_unique())
                .sort("date")
            )
        except Exception as e:  # noqa: BLE001 — 记录可选分析或用户表达式失败
            logger.warning("load benchmark %s failed: %s", BENCHMARK_SYMBOL, e)
            return []

        return [
            {
                "date": str(row["date"])[:10],
                "value": round(float(row["close"]), 4),
                "close": round(float(row["close"]), 4),
                "name": "上证指数",
                "symbol": BENCHMARK_SYMBOL,
            }
            for row in df.iter_rows(named=True)
        ]

    # ── 工具 ──

    @staticmethod
    def _effective_basic_filter(s: StrategyDef, overrides: dict) -> dict:
        basic_filter = dict(s.basic_filter or {})
        override_filter = overrides.get("basic_filter")
        if isinstance(override_filter, dict):
            basic_filter.update(override_filter)
        return basic_filter

    @staticmethod
    def _effective_signals(overrides: dict, key: str, default: list[str]) -> list[str]:
        value = overrides.get(key)
        if isinstance(value, list):
            return [str(v) for v in value if v]
        return list(default or [])

    @classmethod
    def _has_matrix_signal_override(cls, strategy: StrategyDef, overrides: dict) -> bool:
        """Allow legacy persisted defaults, but reject a real Matrix signal replacement."""
        for key, default in (
            ("entry_signals", strategy.entry_signals),
            ("exit_signals", strategy.exit_signals),
        ):
            if key not in overrides:
                continue
            actual = cls._effective_signals(overrides, key, default)
            expected = [_normalize_signal_name(str(signal)) for signal in (default or [])]
            normalized_actual = [_normalize_signal_name(signal) for signal in actual]
            if normalized_actual != expected:
                return True
        return False

    @staticmethod
    def _override_value(overrides: dict, key: str, default):
        if key in overrides:
            return overrides.get(key)
        return default

    @staticmethod
    def _normalize_pct(value, min_value: float, max_value: float) -> float | None:
        if value is None or value == "":
            return None
        try:
            pct = abs(float(value))
        except (TypeError, ValueError):
            return None
        return min(max(pct, min_value), max_value)

    @staticmethod
    def _normalize_score_range(min_value, max_value) -> tuple[float | None, float | None]:
        def _bound(value) -> float | None:
            if value is None or value == "":
                return None
            try:
                score = float(value)
            except (TypeError, ValueError):
                return None
            if not np.isfinite(score):
                return None
            return min(max(score, 0.0), 100.0)

        score_min = _bound(min_value)
        score_max = _bound(max_value)
        if score_min is not None and score_max is not None and score_min > score_max:
            score_min, score_max = score_max, score_min
        return score_min, score_max

    @staticmethod
    def _normalize_params(params: dict, s: StrategyDef) -> dict:
        normalized = dict(params)
        for param in s.meta.get("params", []):
            pid = param.get("id")
            if not pid:
                continue
            value = normalized.get(pid, param.get("default"))
            p_type = param.get("type")
            if p_type in {"float", "int"}:
                try:
                    num = float(value)
                except (TypeError, ValueError):
                    num = float(param.get("default", 0) or 0)
                if param.get("min") is not None:
                    num = max(num, float(param["min"]))
                if param.get("max") is not None:
                    num = min(num, float(param["max"]))
                normalized[pid] = int(num) if p_type == "int" else num
            elif p_type == "select" and param.get("options"):
                normalized[pid] = value if value in param["options"] else param.get("default")
            elif p_type == "bool":
                if isinstance(value, bool):
                    normalized[pid] = value
                elif isinstance(value, str):
                    normalized[pid] = value.lower() == "true"
                else:
                    normalized[pid] = bool(param.get("default", False))
            else:
                normalized[pid] = value
        return normalized

    @staticmethod
    def _trade_to_dict(t, *, opening=None) -> dict:
        if opening:
            opening_times = {
                "entry_signal_time": opening.REPORT_AT.isoformat(timespec="minutes"),
                "entry_fill_time": opening.ENTRY_AT.isoformat(timespec="minutes"),
            }
        else:
            opening_times = {}
        return {
            "symbol": t.symbol,
            "name": t.name,
            "entry_date": str(t.entry_date) if isinstance(t.entry_date, date) else str(t.entry_date),
            "exit_date": str(t.exit_date) if isinstance(t.exit_date, date) else str(t.exit_date),
            "entry_price": t.entry_price,
            "exit_price": t.exit_price,
            "pnl_pct": t.pnl_pct,
            "duration": t.duration,
            "exit_reason": t.exit_reason,
            "shares": t.shares,
            "lots": t.lots,
            "position_pct": t.position_pct,
            "entry_value": t.entry_value,
            "exit_value": t.exit_value,
            "pnl_amount": t.pnl_amount,
            "entry_score": getattr(t, "entry_score", None),
            "entry_signal_date": str(t.entry_signal_date) if getattr(t, "entry_signal_date", None) is not None else None,
            "exit_signal_date": str(t.exit_signal_date) if getattr(t, "exit_signal_date", None) is not None else None,
            "blocked_exit_days": getattr(t, "blocked_exit_days", 0),
            "entry_signal_id": getattr(t, "entry_signal_id", None),
            "exit_signal_id": getattr(t, "exit_signal_id", None),
            **opening_times,
        }

    @staticmethod
    def _config_to_dict(c: StrategyBacktestConfig) -> dict:
        score_min, score_max = StrategyBacktestService._normalize_score_range(
            (c.overrides or {}).get("score_min"),
            (c.overrides or {}).get("score_max"),
        )
        return {
            "strategy_id": c.strategy_id,
            "symbols": c.symbols,
            "start": str(c.start),
            "end": str(c.end),
            "params": c.params,
            "overrides": c.overrides,
            "score_min": score_min,
            "score_max": score_max,
            "matching": c.matching,
            "entry_fill": c.entry_fill,
            "exit_fill": c.exit_fill,
            **({"entry_execution": c.entry_execution} if c.entry_execution else {}),
            "timing_mode": (
                "strict"
                if c.entry_fill == "open_t+1" and c.exit_fill == "open_t+1"
                else "custom"
            ),
            "fees_pct": c.fees_pct,
            "commission_pct": c.commission_pct,
            "stamp_tax_pct": c.stamp_tax_pct,
            "slippage_bps": c.slippage_bps,
            "max_positions": c.max_positions,
            "max_exposure_pct": c.max_exposure_pct,
            "initial_capital": c.initial_capital,
            "position_sizing": c.position_sizing,
            "position_policy": c.position_policy,
            "position_policy_params": c.position_policy_params,
            "asset_type": c.asset_type,
            "price_basis": c.price_basis,
            **({"snapshot": c.snapshot.model_dump()} if c.snapshot is not None else {}),
            "mode": c.mode,
            "holding_days": c.holding_days,
            "minute_fill": c.minute_fill,
            "regime_filter": c.regime_filter,
            **({"entry_filters": c.entry_filters.model_dump()} if c.entry_filters and c.entry_filters.enabled else {}),
            **({"filter_data_version": c.filter_data_version} if c.filter_data_version else {}),
            **({"audit_future_leak": False} if not c.audit_future_leak else {}),
        }

    @staticmethod
    def _apply_score(
        panel: pl.DataFrame,
        s: StrategyDef,
        overrides: dict | None,
        universe_mask: pl.Series | None = None,
        factor_snapshot: dict | None = None,
    ) -> pl.DataFrame:
        scoring = effective_scoring(s.meta.get("scoring"), overrides)
        order_by = s.meta.get("order_by")
        descending = bool(s.meta.get("descending", True))
        weighted = any(scoring.values())
        text_order = (
            order_by and order_by != "score" and order_by in panel.columns
            and panel.schema[order_by].base_type() in (pl.String, pl.Categorical, pl.Enum, pl.Null)
        )
        if text_order and weighted:
            # 有可执行的因子时优先使用加权评分。缺列时仍要安全回退到文本排序。
            work = materialize_scoring_columns(panel, scoring.keys())
            if any(w and scoring_value_expr(work.columns, name) is not None for name, w in scoring.items()):
                return apply_panel_score(
                    panel, scoring, effective_scoring_directions(overrides),
                    universe_mask=universe_mask, factor_snapshot=factor_snapshot,
                    materialize=lambda *_: work, value_expr=scoring_value_expr,
                )
        if text_order:
            # 0.1.0a8 会把文本乘以排序方向。撮合优先高分，按当日候选反向排名，空值排末尾。
            value = pl.col(order_by)
            if universe_mask is not None:
                value = pl.when(universe_mask).then(value)
            rank = pl.col("score").rank("dense", descending=not descending).over("date").fill_null(0)
            if weighted and not descending:
                # 有配置权重时撮合器会按策略方向再排序，抵消这一次反向。
                rank = -rank.cast(pl.Float64)
            return panel.with_columns(value.alias("score")).with_columns(rank.alias("score"))
        return apply_panel_score(
            panel, scoring, effective_scoring_directions(overrides),
            order_by=order_by, descending=weighted or descending,
            universe_mask=universe_mask, factor_snapshot=factor_snapshot,
            materialize=materialize_scoring_columns, value_expr=scoring_value_expr,
        )
