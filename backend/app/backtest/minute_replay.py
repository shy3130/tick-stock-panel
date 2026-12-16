"""分钟策略回测回放器 — 逐交易日回放 filter_minute_history 产生入场信号。

与实盘策略 (ScreenerService 1m context) 走同一条 StrategyEngine.run 执行路径,
消除回测/实盘偏差。语义铁律:

- 分钟侧: 传入当日全量分钟分区, 策略函数自身因果 (第 m 根只用 <=m 的K线);
- 日线侧: T 日的日线条件窗口只含 T-1 及更早的完成态日K — 与实盘盘中行为一致
  (当日成形K不进窗口), 杜绝未来函数;
- 按交易日精确对日: 缺分钟分区的日子显式跳过, 不做"回退最近分区" (那是实盘语义)。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import date, timedelta

import polars as pl
from tivelo_backtest.legacy.minute_replay import MinuteReplayResult, replay_minute_signals
from tivelo_backtest.research.matrix import LEGACY_PRICE_SCALE

from app.backtest.dynamic_daily import current_replay
from app.backtest.minute_limit import next_minute_limit
from app.backtest.price_basis import BacktestPriceBasis
from app.price_limits import is_risk_warning_name, price_limit_pct
from app.services.minute_adjust import ADJUSTED_COLS
from app.strategy.engine import StrategyDataContext, StrategyDef, StrategyEngine

# 日线面板列: 基础行情 + 涨停/炸板信号 (策略日线窗口契约) + 基础过滤/展示列。
# raw_close 用于涨停价计算 (分钟价是未复权真实价, 涨停规则定义在原始价上)。
MINUTE_DAILY_PANEL_COLUMNS = frozenset({
    "open", "high", "low", "close", "volume", "amount",
    "raw_close", "raw_high", "raw_low",
    "turnover_rate",
    "signal_limit_up", "signal_limit_down", "signal_broken_limit_up",
})
MINUTE_INSTRUMENT_COLUMNS = frozenset({"name", "total_shares", "float_shares"})


def minute_replay_feature_plan(daily_bars: int):
    """分钟回测的日线面板加载计划。

    execution_backend 用 polars_expr 走"按需计算信号"路径: enriched 分区只落
    基础列, 涨停/炸板信号由 load_panel_for_backtest 的 compute_limit_signals
    按 signal_columns 需求现算 (matrix_native 路径会跳过通用信号计算)。
    """
    # 函数级导入规避与 strategy.py 的循环依赖 (strategy 顶层导入本模块)。
    from app.backtest.strategy import ResolvedFeaturePlan

    return ResolvedFeaturePlan(
        base_columns=MINUTE_DAILY_PANEL_COLUMNS,
        intermediate_columns=frozenset(),
        indicator_columns=frozenset(),
        signal_columns=frozenset({
            "signal_limit_up", "signal_limit_down", "signal_broken_limit_up",
        }),
        matrix_columns=frozenset(),
        instrument_columns=MINUTE_INSTRUMENT_COLUMNS,
        warmup_bars=max(daily_bars, 1),
        full_feature_fallback=False,
        execution_backend="polars_expr",
    )


def minute_panel_start(start: date, daily_bars: int) -> date:
    """日线面板加载起点: 覆盖首个回测日的 daily_bars 交易日窗口。

    N 个交易日约需 N*2 自然日 (周末/节假日), 再留 warmup 余量。
    """
    calendar_days = max(daily_bars, 1) * 2 + 30
    return start - timedelta(days=calendar_days)


def _trigger_hhmm(value) -> str:
    """从 last_datetime 提取北京时间 "HH:MM" 触发分钟。

    按 CONTRIBUTING §3.3 契约, 分钟分区 datetime 为北京墙钟 naive (09:15–15:05);
    tz-aware 按北京时区折算; 若遇到旧版 naive-UTC (00:00–07:59, A 股北京交易时段
    不可能出现的窗口) 则兼容折算 +8h, 避免把正常北京墙钟误加 8 小时。
    """
    from app.market_time import CN_TZ

    if hasattr(value, "astimezone"):
        if value.tzinfo is not None:
            return value.astimezone(CN_TZ).strftime("%H:%M")
        if 0 <= value.hour <= 7:
            from datetime import UTC

            return value.replace(tzinfo=UTC).astimezone(CN_TZ).strftime("%H:%M")
        return value.strftime("%H:%M")
    text = str(value or "")
    if len(text) >= 16 and text[13] == ":":
        return text[11:16]
    return text[-5:] if text else ""


class MinuteSignalReplayer:
    """逐交易日回放分钟策略, 产出与实盘策略同源的入场命中。"""

    def __init__(self, engine, strategy_engine: StrategyEngine) -> None:
        # engine: BacktestEngine — 只用其 repo (分钟分区读取)。
        self.engine = engine
        self.strategy_engine = strategy_engine

    def inputs(
        self,
        strategy: StrategyDef,
        *,
        panel: pl.DataFrame,
        minute_days: list[date],
        params: dict,
        overrides: dict,
        pool: list[str] | None = None,
        symbols: list[str] | None = None,
        evidence=None,
        price_basis: BacktestPriceBasis = "qfq",
    ) -> dict:
        """注入本机数据、策略和交易规则。回放顺序、价格换算和撮合由引擎统一处理。"""
        repo = self.engine.repo
        universe = symbols or panel.get_column("symbol").unique().to_list()
        audit_days = evidence.minute_sample_days(minute_days) if evidence is not None else set()
        dynamic = price_basis == "dynamic"
        next_limit = strategy.meta.get("minute_entry") == "next_minute_limit"
        scanner = None
        resolver = next_minute_limit if next_limit else None
        active = None
        if next_limit:
            from app.strategy_library import adapter

            api = adapter(strategy)
            bindings = api.minute_inputs(strategy.meta, repo.store.data_dir, params) if api else None
            if bindings is not None:
                scanner, active, resolver = bindings
        sampled_signal = False
        reader = (
            repo.get_minute_for_backtest if dynamic or price_basis == "hfq"
            else getattr(repo, "get_persisted_minute_by_dates", None) or repo.get_minute_by_dates
        )

        def load_day(day):
            if scanner is not None:
                history = scanner.read(repo, universe, day)
                if evidence is not None and not history.is_empty():
                    evidence.record_frame(f"minute_replay/{day}", history)
                return history
            history = reader(universe, [day], "stock")
            if history.is_empty():
                return history
            if price_basis == "hfq" and LEGACY_PRICE_SCALE in panel.columns:
                day_rows = panel.filter(pl.col("date") == day)
                history = (
                    history.join(
                        day_rows.select("symbol", LEGACY_PRICE_SCALE),
                        on="symbol", how="left", maintain_order="left",
                    )
                    .with_columns(
                        (pl.col(column) * pl.col(LEGACY_PRICE_SCALE).fill_null(1.0)).alias(column)
                        for column in ADJUSTED_COLS if column in history.columns
                    )
                    .drop(LEGACY_PRICE_SCALE)
                )
            if evidence is not None:
                evidence.record_frame(f"minute_replay/{day}", history)
            return history

        def evaluate_day(day, history, current, daily_history):
            nonlocal sampled_signal
            context = StrategyDataContext(
                asset_type="stock", timeframe="1m", as_of=day,
                current=current, history=history, daily_history=daily_history,
            )

            def evaluate(inputs):
                token = active.set(scanner) if active is not None else None
                try:
                    return self.strategy_engine.run(strategy.meta["id"], inputs, pool, params, overrides)
                finally:
                    if token is not None:
                        active.reset(token)

            try:
                result = evaluate(context)
            except ValueError:
                if dynamic or next_limit:
                    raise
                return None
            # 额外检查动态回测的首个信号日，保留原有日历抽样。
            first_signal = (dynamic or scanner is not None) and not sampled_signal and bool(result.rows)
            if evidence is not None and (day in audit_days or first_signal):
                evidence.check_minute(
                    history, result, lambda variant: evaluate(replace(context, history=variant)),
                )
                sampled_signal |= first_signal
            return result.rows, result.scores

        return {
            "daily_bars": int(strategy.minute_daily_bars or 0),
            "minute_days": minute_days,
            "load_day": load_day,
            "evaluate_day": evaluate_day,
            "limit_for": lambda symbol, day, name: price_limit_pct(
                symbol, day, is_risk_warning=is_risk_warning_name(name),
            ),
            "minute_prices_are_raw": dynamic or scanner is not None,
            "price_view": current_replay() if dynamic else None,
            "resolve_entry": resolver,
            "format_time": _trigger_hhmm,
        }

    def replay(
        self, strategy: StrategyDef, *, panel: pl.DataFrame, start: date, end: date,
        progress_cb: Callable[[dict], None] | None = None, cancel_event=None, **kwargs,
    ) -> MinuteReplayResult:
        """只检查分钟命中的调用方也沿用同一个引擎入口。"""
        if panel.is_empty():
            return MinuteReplayResult()
        inputs = self.inputs(
            strategy, panel=panel,
            minute_days=self.engine.repo.list_minute_dates(start, end, "stock"), **kwargs,
        )
        if inputs["price_view"] is not None:
            from tivelo_backtest.legacy.minute_prices import prepare_minute_panel

            panel = prepare_minute_panel(panel, inputs["price_view"])
        return replay_minute_signals(
            panel, start=start, end=end, progress_cb=progress_cb, cancel_event=cancel_event, **inputs,
        )
