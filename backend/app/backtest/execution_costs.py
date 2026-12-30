"""A 股与日线策略的成交成本。按金额沿用引擎的合并费率，按档在分配资金时计价。"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field
from tivelo_backtest.legacy.simulator import LegacySimulator


class CostOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    slippage_model: Literal["bps", "ticks", "rounded"] = "bps"
    slippage_ticks: int = Field(default=1, ge=0, le=10000)

    @classmethod
    def read(cls, config):
        raw = (config.overrides or {}).get("execution_costs", {})
        try:
            opts = cls.model_validate(raw)
        except ValueError as exc:
            raise ValueError(
                "滑点模型应为 bps、ticks 或 rounded，档数需为 0 至 10000 的整数"
            ) from exc
        rate = config.commission_pct if config.commission_pct is not None else config.fees_pct
        tax = config.stamp_tax_pct or 0
        slip = 0 if opts.slippage_model == "ticks" else config.slippage_bps / 10000
        if not (min(rate, tax, slip) >= 0 and rate + tax + slip < 1):
            raise ValueError("佣金、印花税和滑点须非负，卖出合计费率须小于 100%")
        return opts

    def variable(self, cfg):
        return (self.slippage_model == "ticks" and self.slippage_ticks > 0) or (
            self.slippage_model == "rounded" and cfg.slippage_bps > 0
        )

    def price(self, cfg, reference, buy):
        """用当前报价计算单边执行价。按金额的滑点另计，不在价格中重复扣除。"""
        tick = 0.001 if cfg.asset_type == "etf" else 0.01
        direction = 1 if buy else -1
        if self.slippage_model == "ticks":
            price = reference + direction * tick * self.slippage_ticks
        elif self.slippage_model == "rounded" and cfg.slippage_bps:
            target = reference * (1 + direction * cfg.slippage_bps / 10000) / tick
            # 浮点矩阵恰好在一档边界附近时不能多收一档。
            price = direction * math.ceil(round(direction * target, 8)) * tick
        else:
            return reference
        if price <= 0:
            raise ValueError("滑点超过卖出价，请减小滑点档数或基点")
        return round(price, 10)


@dataclass
class Attribution:
    notional: float = 0
    commission: float = 0
    tax: float = 0
    slip: float = 0
    overnight: float = 0
    missing: int = 0
    unattributed: float = 0
    net: float = 0
    invested: float = 0

    def leg(self, cfg, amount, buy, slip=None):
        # 引擎按每笔净现金四舍五入到分。按比例从已入账金额还原计费基数，
        # 避免拿展示用的四位小数成交价乘股数，放大复权、风控成交价误差。
        rate = cfg.commission_pct if cfg.commission_pct is not None else cfg.fees_pct
        tax = 0 if buy else cfg.stamp_tax_pct or 0
        factor = 1 + cfg.buy_cost_pct() if buy else 1 - cfg.sell_cost_pct()
        value = amount / factor
        if slip is None:
            slip = value * cfg.slippage_bps / 10000
            ref = value
        else:
            ref = value - slip if buy else value + slip
        self.notional += ref
        self.commission += rate * value
        self.tax += tax * value
        self.slip += slip
        if buy:
            self.invested += ref
        return ref

    def gap(self, market, asset, first, last, shares, gross):
        if last <= first:
            return
        opens = market.open[first + 1 : last + 1, asset].astype(float)
        closes = market.close[first:last, asset].astype(float)
        valid = np.isfinite(opens) & np.isfinite(closes) & (opens > 0) & (closes > 0)
        if not valid.all():
            self.missing += int(valid.size - valid.sum())
            self.unattributed += gross
            return
        self.overnight += float((opens - closes).sum()) * shares

    def summary(self, opts, cfg, full, unclosed=0):
        net = round(self.net, 2)
        fees, tax, slip = round(self.commission, 2), round(self.tax, 2), round(self.slip, 2)
        gross = round(net + fees + tax + slip, 2)
        overnight = round(self.overnight, 2)
        unattributed = round(self.unattributed, 2)
        base = self.invested if full else cfg.initial_capital
        return dict(
            slippage_model=opts.slippage_model,
            slippage_ticks=opts.slippage_ticks,
            slippage_bps=cfg.slippage_bps,
            scope="candidates" if full else "portfolio",
            gross_pnl=gross,
            gross_return=gross / base if base else 0,
            net_pnl=net,
            commission=fees,
            stamp_tax=tax,
            slippage=slip,
            reference_notional=round(self.notional, 2),
            effective_slippage_bps=self.slip / self.notional * 10000 if self.notional else 0,
            overnight_pnl=overnight,
            intraday_pnl=round(gross - overnight - unattributed, 2),
            overnight_missing=self.missing,
            unattributed_positions=unclosed,
            unattributed_pnl=unattributed,
        )


def _can_attribute(result, options, full):
    if not options.include_trades or result.stats.get("error"):
        return False
    # 轻量引擎/历史适配器可能只返回 date、value，此时无法对账期末持仓。
    return full or bool(
        result.equity_curve and {"cash", "value", "positions"} <= result.equity_curve[-1].keys()
    )


def _attribution(market, cfg, opts, result, full):
    assets = {s: i for i, s in enumerate(market.symbols)}
    days = {s[:10]: i for i, s in enumerate(market.timestamp_labels)}
    costs = Attribution()
    for trade in result.trades:
        asset = assets[trade.symbol]
        first, last = days[str(trade.entry_date)], days[str(trade.exit_date)]
        buy = costs.leg(cfg, trade.entry_value, True, getattr(trade, "entry_slippage", None))
        sell = costs.leg(cfg, trade.exit_value, False, getattr(trade, "exit_slippage", None))
        costs.gap(
            market, asset, first, last, trade.shares / market.scale_at(first, asset), sell - buy
        )
        costs.net += trade.pnl_amount
    unclosed = 0
    if not full:
        end = result.equity_curve[-1]
        # 原引擎没有返回仍在场内的股票代码。现金恒等式可恢复它们的总买入成本，
        # 其毛损益单列为未拆分，不假设期末已成交，也不预扣卖出税费。
        unclosed = end["positions"]
        if unclosed:
            cost = round(cfg.initial_capital + costs.net - end["cash"], 2)
            costs.unattributed += end["value"] - end["cash"] - costs.leg(cfg, cost, True)
        costs.net = end["value"] - cfg.initial_capital
    return costs.summary(opts, cfg, full, unclosed)


def _independent(market, cfg, opts, raw, candidates, options, cancel, limit_buy):
    """全量模式每个独立样本一手。保留原触发/阻塞，按新的买卖金额重建逐日等权收益。"""
    settled = replace(cfg, slippage_bps=0)
    days = {s[:10]: i for i, s in enumerate(market.timestamp_labels)}
    assets = {s: i for i, s in enumerate(market.symbols)}
    returns = np.zeros(len(days))
    entry, exit_, held = (np.zeros(len(days), dtype=int) for _ in range(3))
    start, end = len(days), -1
    for i, t in enumerate(raw.trades):
        if i % 500 == 0 and cancel is not None and cancel.is_set():
            break
        a = assets[t.symbol]
        first, last = days[str(t.entry_date)], days[str(t.exit_date)]
        start, end = min(first, start), max(last, end)
        units = t.shares / market.scale_at(first, a)
        qty = units * market.scale_at(last, a)
        buy = t.entry_price if limit_buy else opts.price(cfg, t.entry_price, True)
        sell = opts.price(cfg, t.exit_price, False)
        t.entry_slippage = (buy - t.entry_price) * t.shares
        t.exit_slippage = (t.exit_price - sell) * qty
        t.entry_price, t.exit_price = round(buy, 4), round(sell, 4)
        basis = buy * t.shares * (1 + settled.buy_cost_pct())
        proceeds = sell * qty * (1 - settled.sell_cost_pct())
        t.entry_value, t.exit_value = round(basis, 2), round(proceeds, 2)
        t.pnl_amount = round(t.exit_value - t.entry_value, 2)
        t.pnl_pct = round(t.pnl_amount / t.entry_value, 6)
        early = cfg.entry_fill != "close_t" or (
            market.entry_price is not None and np.isfinite(market.entry_price[first, a])
        )
        if early:
            entry[first] += 1
        mark = basis
        for day in range(first if early else first + 1, last):
            close = float(market.close[day, a])
            if close > 0 and math.isfinite(close):
                returns[day] += close * units / mark - 1
                mark = close * units
            if day != first:
                held[day] += 1
        returns[last] += proceeds / mark - 1
        if pre_close(t, cfg):
            exit_[last] += 1
        else:
            held[last] += 1
    slots = held + np.maximum(entry, exit_)
    series = [
        (d, max(-0.9999, returns[i] / int(slots[i])) if slots[i] else 0, int(slots[i]))
        for d, i in days.items()
        if start <= i <= end
    ]
    return LegacySimulator._calc_independent_candidate_result(
        raw.trades,
        candidates,
        raw.stats["execution"],
        options=options,
        daily_portfolio=series,
    )


def pre_close(t, cfg):
    if (
        t.exit_reason == "take_profit"
        and cfg.take_profit_mode == "close"
        and not t.blocked_exit_days
    ):
        return False
    if cfg.exit_fill == "open_t+1":
        return True
    if t.exit_reason == "signal" and cfg.exit_fill == "signal_next_minute":
        return True
    return t.exit_reason not in ("signal", "max_hold", "end") and not t.blocked_exit_days


def simulate(
    engine, market, cfg, opts, *, candidates, progress_cb, cancel_event, options, limit_buy=False
):
    if opts.slippage_model == "ticks":
        cfg = replace(cfg, slippage_bps=0)
    variable = opts.variable(cfg)
    if variable and candidates is None:
        from app.backtest.tick_portfolio import tick_portfolio

        return tick_portfolio(
            engine, market, cfg, opts, progress_cb, cancel_event, options, limit_buy
        )
    if candidates is None:
        result = engine.simulate_market_matrix(market, cfg, progress_cb, cancel_event, options)
    else:
        result = engine.simulate_independent_market_matrix(
            market,
            candidates,
            cfg,
            progress_cb,
            cancel_event,
            replace(
                options,
                include_trades=True,
                include_curves=False,
                include_per_symbol_stats=False,
                include_monte_carlo=False,
                include_return_distribution=False,
            )
            if variable
            else options,
        )
        if variable and result.trades:
            result = _independent(
                market, cfg, opts, result, candidates, options, cancel_event, limit_buy
            )
            result.stats.update(
                market_matrix_shape=list(market.shape), market_matrix_bytes=market.nbytes
            )
    if _can_attribute(result, options, candidates is not None):
        result.stats["execution_costs"] = _attribution(
            market,
            replace(cfg, slippage_bps=0) if variable else cfg,
            opts,
            result,
            candidates is not None,
        )
        result.stats["execution_costs"]["slippage_bps"] = cfg.slippage_bps
    return result


def run_stock_minute(
    panel,
    matcher,
    *,
    engine,
    cost_options,
    limit_buy,
    start,
    end,
    simulation_end,
    mode,
    progress_cb,
    cancel_event,
    options,
    exit_on_entry_seal,
    observe_panel,
    **inputs,
):
    """复用 Tivelo 的分钟回放和撮合矩阵，在释放矩阵之前完成隔夜归因。"""
    import time

    import polars as pl
    from tivelo_backtest.legacy.minute_prices import prepare_minute_panel
    from tivelo_backtest.legacy.minute_replay import prepare_minute_match, replay_minute_signals
    from tivelo_backtest.legacy.minute_strategy import LegacyMinuteResult
    from tivelo_contracts.errors import ErrorCode, TiveloError

    view = inputs.get("price_view")
    if not cost_options.variable(matcher):
        from tivelo_backtest.legacy import minute_strategy
        from tivelo_backtest.legacy.minute_prices import exact_execution_prices
        from tivelo_backtest.research.matrix import build_market_matrix

        def observe(frame):
            nonlocal panel
            panel = frame
            if observe_panel:
                observe_panel(frame)

        run = minute_strategy.run_minute_backtest(
            panel,
            matcher,
            start=start,
            end=end,
            simulation_end=simulation_end,
            mode=mode,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
            options=options,
            exit_on_entry_seal=exit_on_entry_seal,
            observe_panel=observe,
            **inputs,
        )
        result = run.simulation
        if _can_attribute(result, options, mode == "full"):
            # 引擎只返回成交、净值和触发时点。仅还原成交标的的日线价格轴，不重复回放信号。
            symbols = {t.symbol for t in result.trades}
            quotes = panel.filter(pl.col("date").is_between(start, simulation_end))
            if symbols:
                quotes = quotes.filter(pl.col("symbol").is_in(symbols))
            matrix = build_market_matrix(quotes, None, None)
            if view is not None:
                matrix = exact_execution_prices(matrix, quotes)
            result.stats["execution_costs"] = _attribution(
                matrix, matcher, cost_options, result, mode == "full"
            )
        return run
    if view is not None:
        panel = prepare_minute_panel(panel, view)
    if observe_panel:
        observe_panel(panel)
    replay = replay_minute_signals(
        panel, start=start, end=end, progress_cb=progress_cb, cancel_event=cancel_event, **inputs
    )
    if view is not None:
        view.check()
    if cancel_event is not None and cancel_event.is_set():
        raise TiveloError(ErrorCode.CANCELLED, "分钟回放已取消")
    started = time.perf_counter()
    daily = panel.filter(pl.col("date").is_between(start, simulation_end))
    if daily.is_empty():
        raise ValueError("分钟模拟区间无日线数据")
    matched = prepare_minute_match(
        daily,
        replay.hits,
        next_open_exit=matcher.exit_fill == "open_t+1",
        raw_fills=view is not None,
        checked_intraday=inputs.get("resolve_entry") is not None,
        exit_on_entry_seal=exit_on_entry_seal,
        limit_for=inputs["limit_for"],
    )
    del daily
    matrix_ms = (time.perf_counter() - started) * 1000
    started = time.perf_counter()
    result = simulate(
        engine,
        matched.market,
        matcher,
        cost_options,
        candidates=matched.candidate_count if mode == "full" else None,
        limit_buy=limit_buy,
        progress_cb=progress_cb,
        cancel_event=cancel_event,
        options=options,
    )
    simulate_ms = (time.perf_counter() - started) * 1000
    if cancel_event is not None and cancel_event.is_set():
        raise TiveloError(ErrorCode.CANCELLED, "分钟回测已取消")
    if view is not None:
        view.check()
        result.stats.update(
            execution_price_basis="raw_minute_entry_daily_exit",
            signal_price_basis="effective_date_reconstruction",
        )
    counts = result.stats.setdefault("execution", {})
    counts["buy_limit_up"] = counts.get("buy_limit_up", 0) + replay.buy_limit_up
    return LegacyMinuteResult(
        result,
        replay,
        matched.trigger_times,
        matched.dropped_axis_hits,
        matched.candidate_count,
        int(matched.market.entry.size),
        matrix_ms,
        simulate_ms,
    )
