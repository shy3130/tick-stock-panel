"""非线性滑点的资金账户。触发、风控、停牌顺延、期末清算仍交给原生撮合器。

原生组合只接受全市场统一费率。逐笔档差与价格相关，必须在整手取整前进入预算。
对已选中的单笔持仓使用原生撮合器确定退出事件，到账前不向资金账户或仓位策略
暴露退出价格、持有时长或盈亏。信号和风控始终使用未扣交易成本的行情。
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, fields, replace

import numpy as np
from tivelo_backtest.legacy.simulator import (
    LegacySimulator,
    SimResult,
    SimulationOptions,
    TradeRecord,
    _apply_position_policy,
)

from app.backtest.execution_costs import Attribution

_PATH_OPTIONS = SimulationOptions(
    include_monte_carlo=False,
    include_curves=False,
    include_per_symbol_stats=False,
    include_return_distribution=False,
)


@dataclass
class Holding:
    day: int
    reference_value: float
    shares: int
    units: float
    cost: float
    weight: float
    price: float
    mark: float
    exit: TradeRecord | None
    terminal: bool


def _money(value):
    # 与原生仓位账户相同的分位取整，避免浮点恰好在半分附近时多扣一分。
    return float(np.rint(value * 100) / 100)


def _select(m, cfg, day, held, sold, counts):
    """与原生组合相同的先排除不可买、再按分数稳定排序；避免逐个扫描全市场。"""
    idx = np.flatnonzero(m.entry[day])
    slots = cfg.max_positions - len(held)
    if not idx.size:
        return []
    eligible = np.ones(idx.size, dtype=bool)

    def exclude(mask, reason):
        if reason:
            counts[reason] += int(np.count_nonzero(eligible & mask))
        eligible[mask] = False

    if held:
        exclude(np.isin(idx, list(held)), None)
    if sold:
        exclude(np.isin(idx, list(sold)), "buy_same_day_reentry")
    price = (m.close if cfg.entry_fill == "close_t" else m.open)[day, idx]
    if m.entry_price is not None:
        override = m.entry_price[day, idx]
        price = np.where(np.isfinite(override), override, price)
    if m.opening_exit_blocked is None:
        exclude(m.tradable[day, idx] == 0, "buy_suspended")
    exclude(~np.isfinite(price) | (price <= 0), "buy_invalid_price")
    if m.opening_exit_blocked is None:
        locked = m.limit_up_locked[day, idx].astype(bool)
        if cfg.entry_fill != "close_t" and locked.any():
            prices = np.array([x[day, idx] for x in (m.open, m.close, m.high, m.low)], dtype=float)
            scale = 1 if m.price_scale is None else m.price_scale[day, idx]
            locked &= (prices.min(axis=0) > 0) & (
                np.ptp(prices, axis=0) <= np.maximum(0.01 * scale, abs(prices[1]) * 0.0001)
            )
        exclude(locked, "buy_limit_up")
    source = m.entry_signal_time[day, idx]
    scores = np.where(source >= 0, m.score[np.maximum(0, source), idx], 0).astype(float)
    if cfg.score_min is not None:
        exclude(scores < cfg.score_min, "buy_score_filter")
    if cfg.score_max is not None:
        exclude(scores > cfg.score_max, "buy_score_filter")
    if slots <= 0:
        counts["buy_no_slot"] += int(eligible.sum())
        return []
    indices = np.flatnonzero(eligible)
    order = np.argsort((-scores if cfg.score_descending else scores)[indices], kind="stable")
    return [(int(idx[i]), float(scores[i]), float(price[i])) for i in indices[order[:slots]]]


def _weights(m, cfg, day, selected, trades, cash, equity, peak, count, counts):
    if cfg.position_sizing == "policy":
        recent, candidates = {}, []
        for a, score, _ in selected:
            symbol = m.symbols[a]
            candidates.append((symbol, score))
            last = int(m.entry_signal_time[day, a])
            if last < 0:
                last = day
            if cfg.entry_fill != "close_t" or (
                m.entry_price is not None and np.isfinite(m.entry_price[day, a])
            ):
                last = min(last, day - 1)
            close = m.close[max(0, last - 59) : last + 1, a].astype(float)
            close = close[np.isfinite(close)]
            if close.size > 1:
                recent[symbol] = np.diff(close) / close[:-1]
        return _apply_position_policy(
            cfg, candidates, recent, trades, cash, equity, peak, count, counts
        )
    if cfg.position_sizing == "score_weight":
        weights = np.array([max(score, 0.0) for _, score, _ in selected])
        if weights.sum() > 0:
            return weights / weights.sum(), 1.0
    return np.full(len(selected), 1 / len(selected)), 1.0


def _path(simulator, m, cfg, day, asset, counts, cancel):
    # 只投影该列，保留原交易日轴、触发日索引与复权比例，禁止第二次入场。
    series = {
        f.name: x[:, asset : asset + 1]
        for f in fields(m)
        if isinstance(x := getattr(m, f.name), np.ndarray) and x.ndim == 2
    }
    series["entry"] = np.zeros((m.shape[0], 1), dtype=np.uint8)
    series["entry"][day, 0] = 1
    one = replace(m, symbols=(m.symbols[asset],), names=(m.names[asset],), **series)
    result = simulator.simulate_market_matrix(one, cfg, cancel_event=cancel, options=_PATH_OPTIONS)
    counts.update(result.stats.get("execution", {}))
    terminal = bool(result.stats.get("terminal_settlement_count"))
    return (result.trades[0] if result.trades else None), terminal


def _at_open(m, cfg, day, a, trade, reference):
    if trade.exit_reason in ("end", "max_hold", "signal") or trade.blocked_exit_days:
        return cfg.exit_fill == "open_t+1" or bool(
            cfg.exit_fill == "signal_next_minute"
            and trade.exit_reason == "signal"
            and trade.blocked_exit_days
        )
    if trade.exit_reason == "take_profit" and cfg.take_profit_mode == "close":
        return False
    return math.isclose(reference, float(m.open[day, a]) / m.scale_at(day, a), rel_tol=1e-10)


def tick_portfolio(engine, m, cfg, opts, progress, cancel, options, limit_buy):
    dates = [v[:10] for v in m.timestamp_labels]
    days = {d: i for i, d in enumerate(dates)}
    if m.opening_exit_blocked is None and not m.entry.any():
        return LegacySimulator._empty_result()
    minutes = defaultdict(dict)
    if cfg.minute_fill:
        times, assets = np.nonzero(m.entry | m.exit)
        data = engine._execution()._minute_data(
            list({m.symbols[i] for i in assets}),
            {dates[t] for t in times},
            cfg.asset_type,
        )
        for key, rows in data.items():
            minutes[key[0]][key] = rows
        del data
    # 按原组合的所有触发日加载，单列委托查询时只返回该标的，避免漏掉到期日的分钟成交。
    simulator = LegacySimulator(
        minute_loader=lambda symbols, times, asset_type: minutes[symbols[0]]
    )
    # 仅用于按零费率还原单笔的成交价，放大股数以降低分位取整误差。模拟资金不流入组合。
    path_config = replace(
        cfg,
        initial_capital=1e9,
        max_exposure_pct=1,
        max_positions=1,
        position_sizing="equal",
        position_policy_compute=None,
        commission_pct=0,
        stamp_tax_pct=0,
        slippage_bps=0,
    )
    settled = replace(cfg, slippage_bps=0)
    cap = min(1.0, max(0.0, cfg.max_exposure_pct))
    cash = peak = cfg.initial_capital
    held, trades, curve, drawdown = {}, [], [], []
    counts = Counter()
    costs = Attribution()
    terminal_count = 0

    def market_value():
        return sum(h.mark * h.units for h in held.values())

    def sell(day, early):
        nonlocal cash, terminal_count
        for a, h in list(held.items()):
            trade = h.exit
            if trade is None:
                continue
            end = days[trade.exit_date]
            if day != (len(dates) - 1 if h.terminal else end):
                continue
            # 原生记录的展示价只有四位，按零费率的成交金额还原未截断的风控/复权退出价。
            scale = m.scale_at(end, a)
            reference = trade.exit_value / trade.shares * m.scale_at(h.day, a) / scale
            if early != (not h.terminal and _at_open(m, cfg, day, a, trade, reference)):
                continue
            terminal_count += int(h.terminal)
            price = opts.price(cfg, reference, False)
            qty = h.units * scale
            proceeds = _money(price * qty * (1 - settled.sell_cost_pct()))
            cash = _money(cash + proceeds)
            notional = costs.leg(settled, proceeds, False, (reference - price) * qty)
            costs.gap(m, a, h.day, end, h.units, notional - h.reference_value)
            pnl = round(proceeds - h.cost, 2)
            trades.append(
                replace(
                    trade,
                    entry_price=round(h.price, 4),
                    exit_price=round(price, 4),
                    entry_value=h.cost,
                    exit_value=proceeds,
                    pnl_amount=pnl,
                    pnl_pct=round(pnl / h.cost, 6),
                    shares=h.shares,
                    lots=h.shares // 100,
                    position_pct=round(h.weight, 6),
                )
            )
            sold.add(a)
            del held[a]

    def buy(day):
        nonlocal cash
        selected = _select(m, cfg, day, held, sold, counts)
        value = market_value()
        equity = cash + value
        capacity = equity * cap - value
        if not selected or capacity <= 0 or equity <= 0:
            counts["buy_exposure"] += len(selected)
            return
        weights, multiplier = _weights(
            m, cfg, day, selected, trades, cash, equity, peak, len(held), counts
        )
        target = equity * cap / cfg.max_positions
        budget = min(cash, capacity, target * len(selected)) * multiplier
        for (a, _, reference), weight in zip(selected, weights, strict=True):
            value = market_value()
            capacity = (cash + value) * cap - value
            allocation = min(budget * float(weight), target, cash, capacity)
            if allocation <= 0:
                counts["buy_exposure"] += 1
                continue
            scale = m.scale_at(day, a)
            raw = reference / scale
            if cfg.refines_daily_fill("buy"):
                ref = float(m.reference_price[day, a]) / scale
                ref = ref if math.isfinite(ref) and ref > 0 else None
                rows = minutes[m.symbols[a]].get((m.symbols[a], dates[day]))
                raw = simulator._resolve_minute_fill(rows, ref, "buy") or raw
            elif m.price_scale is not None and m.entry_price is None and not cfg.minute_fill:
                raw = round(raw, 3)
            # 已核验的下一分钟限价买入就发生在委托上限，不能加档穿越限价。
            price = raw if limit_buy else opts.price(cfg, raw, True)
            unit = price * (1 + settled.buy_cost_pct())
            shares = math.floor(allocation / (unit * 100)) * 100
            if not shares:
                counts["buy_lot_size"] += 1
                continue
            paid = _money(shares * unit)
            if paid > min(cash, capacity) + 1e-6:
                counts["buy_cash" if paid > cash else "buy_exposure"] += 1
                continue
            cash = _money(cash - paid)
            notional = costs.leg(settled, paid, True, (price - raw) * shares)
            exit_, terminal = _path(simulator, m, path_config, day, a, counts, cancel)
            mark = float(m.close[day - 1, a]) if day else 0
            if not math.isfinite(mark) or mark <= 0:
                mark = raw * scale
            held[a] = Holding(
                day,
                notional,
                shares,
                shares / scale,
                paid,
                paid / equity,
                price,
                mark,
                exit_,
                terminal,
            )

    for day, date in enumerate(dates):
        if cancel is not None and cancel.is_set():
            break
        if progress is not None and day % 20 == 0:
            progress(
                dict(
                    day=day + 1, total=len(dates), date=date, equity=round(cash + market_value(), 2)
                )
            )
        sold = set()
        sell(day, True)
        intraday = cfg.entry_fill != "close_t" or (
            m.entry_price is not None
            and np.any(m.entry[day].astype(bool) & np.isfinite(m.entry_price[day]))
        )
        if not intraday:
            sell(day, False)
        if day + 1 < len(dates) and cfg.max_positions > 0:
            buy(day)
        if intraday:
            sell(day, False)
        for a, h in held.items():
            close = float(m.close[day, a])
            if math.isfinite(close) and close > 0:
                h.mark = close
        value = market_value()
        equity = cash + value
        peak = max(equity, peak)
        curve.append(
            dict(
                date=date,
                value=round(equity, 2),
                cash=cash,
                positions=len(held),
                exposure=round(value / equity, 4) if equity else 0,
            )
        )
        drawdown.append(dict(date=date, value=round((equity - peak) / peak, 4) if peak else 0))

    for a, h in held.items():
        costs.gap(m, a, h.day, len(curve) - 1, h.units, h.mark * h.units - h.reference_value)
    stats = LegacySimulator._calc_portfolio_stats(
        curve,
        trades,
        cfg.initial_capital,
        include_monte_carlo=options.include_monte_carlo,
    )
    costs.net = curve[-1]["value"] - cfg.initial_capital if curve else 0
    stats.update(
        execution=dict(counts),
        pending_exit_positions=len(held) + terminal_count,
        terminal_settlement_count=terminal_count,
        market_matrix_shape=list(m.shape),
        market_matrix_bytes=m.nbytes,
        execution_costs=costs.summary(opts, cfg, False),
    )
    return SimResult(
        curve if options.include_curves else [],
        drawdown if options.include_curves else [],
        trades if options.include_trades else [],
        LegacySimulator._calc_per_symbol(trades) if options.include_per_symbol_stats else [],
        stats,
    )
