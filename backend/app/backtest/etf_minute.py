"""ETF 分钟回测。先回放策略信号，再按时间顺序把原价行情交给 Tivelo 现金账户。"""

from __future__ import annotations

import hashlib
import math
import time
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from itertools import pairwise

import polars as pl
from tivelo_backtest.account import CashEquityAccount
from tivelo_backtest.legacy.minute_strategy import LegacyMinuteResult
from tivelo_backtest.legacy.simulator import (
    LegacySimulator,
    SimResult,
    TradeRecord,
    _apply_position_policy,
)
from tivelo_contracts.errors import ErrorCode, TiveloError
from tivelo_contracts.execution import OrderEvent, PriceValue, Signal
from tivelo_contracts.market import ReferencePrice
from tivelo_market_cn.calendar import (
    CalendarContents,
    CalendarDay,
    CalendarVersion,
    CNCalendar,
    SessionInterval,
)
from tivelo_market_cn.etf import compile_etf_profile, etf_instrument
from tivelo_market_cn.etf_rules import tick_price
from tivelo_market_cn.rules import CNTradingRules

from app.backtest.etf_actions import Entitlements, load_actions
from app.backtest.etf_orders import Bar, Limit, LimitOrder, OrderOptions, RawLimit, read_depth
from app.backtest.minute_replay import replay_etf_signals
from app.market_time import CN_TZ


def _at(day, hm):
    return datetime.fromisoformat(f"{day}T{hm}").replace(tzinfo=CN_TZ).astimezone(UTC)


def _session(hm):
    return "09:30" <= hm <= "11:30" or "13:00" <= hm < "14:57"


def _markets(days, symbols, policy, rate):
    """使用本次 ETF 日线的交易日轴，区间末日的 T+1 份额保持锁定。"""
    trading = set(days)
    sessions = []
    for offset in range((days[-1] - days[0]).days + 1):
        day = days[0] + timedelta(days=offset)
        if day not in trading:
            sessions.append(
                CalendarDay(trading_date=day, is_open=False, closed_reason="no_daily_bars")
            )
            continue
        sessions.append(
            CalendarDay(
                trading_date=day,
                is_open=True,
                sessions=tuple(
                    SessionInterval(
                        session_id=key, kind="continuous", start=_at(day, start), end=_at(day, end)
                    )
                    for key, start, end in (("am", "09:30", "11:31"), ("pm", "13:00", "14:57"))
                ),
            )
        )
    markets = {}
    for suffix, venue in ((".SH", "XSHG"), (".SZ", "XSHE")):
        selected = sorted(s for s in symbols if s.endswith(suffix))
        if not selected:
            continue
        calendar = CalendarVersion.create(
            CalendarContents(
                calendar_id=f"etf.{venue}.observed",
                venue_id=venue,
                bar_convention_id="cn.minute",
                source_id="workbench.daily",
                source_sha256=hashlib.sha256(str(days).encode()).hexdigest(),
                available_at=_at(days[0], "00:00"),
                days=tuple(sessions),
            )
        )
        profile = compile_etf_profile(
            calendar, selected, rules=policy, commission_rate=str(rate), minimum_commission="0"
        )
        rules = CNTradingRules(profile.configuration, CNCalendar(calendar, from_bars=True))
        for symbol in selected:
            markets[symbol] = (rules, etf_instrument(profile, symbol))
    return markets


def _buy_quantity(budget, opening, slippage, commission, *, cash_per_unit=Decimal(0)):
    """委托预算含单笔佣金和滑点。按金额计费时两项分别取整到分。"""
    price = (Decimal(str(opening)) * (1 + Decimal(str(slippage)) / 10000)).quantize(
        Decimal("0.001"), rounding=ROUND_CEILING
    )
    if budget <= 0 or price <= 0:
        return 0
    rate = Decimal(str(commission))
    lots = min(10000, int(budget // (100 * (price * (1 + rate) + cash_per_unit))))
    # 分以下的佣金舍入可能刚好改变一手的可买量。
    for n in (min(10000, lots + 1), lots, lots - 1):
        value = price * (n * 100)
        fee = (value * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        slip = (cash_per_unit * n * 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if n > 0 and value + fee + slip <= budget:
            return n * 100
    return 0


def _match(account, market, ref, side, decision, at, price, qty, slippage, limit=None):
    rules, instrument = market
    key = instrument.instrument_id
    view = RawLimit.at(key, decision) if limit else None
    raw = Decimal(str(price))
    if limit:
        # 用不利方向的千分位滑点，最差不越过委托价。
        cap = Decimal(str(limit.price))
        change = Decimal(str(slippage)) / 10000
        if side == "buy":
            raw = min(cap, (raw * (1 + change)).quantize(Decimal(".001"), rounding=ROUND_CEILING))
        else:
            raw = max(cap, (raw * (1 - change)).quantize(Decimal(".001"), rounding=ROUND_FLOOR))
        slippage = 0
    signal = Signal(
        instrument_id=key,
        side=side,
        decision_at=decision,
        score="1",
        source_id="workbench.minute",
        limit_price=PriceValue(value=cap, scale=view.scale) if view else None,
    )
    account.submit(signal, Decimal(qty), eligible_at=at, price_view=view)
    account.match_open(
        at=at,
        instruments={key: instrument},
        raw_prices={key: raw},
        references={key: ref},
        rules=rules,
        slippage_bps=str(slippage),
    )
    return account.orders[-1]


@dataclass
class _Costs:
    notional: Decimal = Decimal(0)
    commission: Decimal = Decimal(0)
    slippage: Decimal = Decimal(0)
    overnight: Decimal = Decimal(0)
    missing: int = 0

    def record(self, order, reference, cash_per_unit, amount, limit):
        qty = order.filled_quantity
        charge = (cash_per_unit * qty).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
        slip = abs(order.raw_fill_price - reference) * qty + charge
        self.commission += order.fee
        self.slippage += slip
        self.notional += reference * qty
        # 成交价内的滑点已在现金账户入账。仅按金额的模型另外扣款。
        net = charge - amount if order.side == "buy" else amount - charge
        return net, _leg(order, net, limit, reference, slip)

    def summary(self, initial, final):
        net = Decimal(str(final)) - Decimal(str(initial))
        gross = net + self.commission + self.slippage
        return dict(
            gross_pnl=float(gross),
            commission=float(self.commission),
            slippage=float(self.slippage),
            net_pnl=float(net),
            gross_return=float(gross / Decimal(str(initial))),
            reference_notional=float(self.notional),
            effective_slippage_bps=float(10000 * self.slippage / self.notional)
            if self.notional
            else 0,
            overnight_pnl=None if self.missing else float(self.overnight),
            intraday_pnl=None if self.missing else float(gross - self.overnight),
            overnight_missing=self.missing,
        )


def _leg(order, amount, limit, reference, slip):
    at = order.filled_at.astimezone(CN_TZ)
    return dict(
        date=str(at.date()),
        time=at.strftime("%H:%M"),
        price=float(order.raw_fill_price),
        reference_price=float(reference),
        slippage=float(slip),
        shares=int(order.filled_quantity),
        value=float(amount),
        fee=float(order.fee),
        limit_price=limit.price if limit else None,
        queue_ahead=limit.initial_ahead if limit and limit.participation is not None else None,
        depth_at=limit.snapshot if limit else None,
        **(
            {"depth_order_time": limit.placed_at}
            if limit and limit.snapshot and not limit.buy and limit.placed_at <= "09:30"
            else {}
        ),
    )


@dataclass
class _Lot:
    account: CashEquityAccount
    entry: OrderEvent
    day_index: int
    score: float
    lag: int
    units: int = 0
    basis: float = 0
    peak: float = 0
    cost: Decimal = Decimal(0)
    proceeds: Decimal = Decimal(0)
    dividends: Decimal = Decimal(0)
    split: Decimal = Decimal(1)
    allocation: float = 0
    sell: tuple[datetime, str] | None = None
    sell_spec: Limit | None = None
    limit: LimitOrder | None = None
    last_event: datetime | None = None
    blocked: int = 0
    entries: list = field(default_factory=list)
    exits: list = field(default_factory=list)
    prior_value: float = 0
    daily_cost: Decimal = Decimal(0)
    daily_proceeds: Decimal = Decimal(0)

    def purchase(self, order, cost, leg, equity):
        qty = int(order.filled_quantity)
        self.entries.append(leg)
        self.basis = (self.basis * self.units + float(order.raw_fill_price) * qty) / (
            self.units + qty
        )
        self.units += qty
        self.peak = max(self.peak, float(order.raw_fill_price))
        self.cost += cost
        self.daily_cost += cost
        self.allocation += float(cost) / equity
        self.last_event = order.filled_at

    def sale(self, order, proceeds, leg):
        self.exits.append(leg)
        self.units -= int(order.filled_quantity)
        self.proceeds += proceeds
        self.daily_proceeds += proceeds
        self.last_event = order.filled_at

    def mark_return(self, value):
        change = (value + float(self.daily_proceeds)) / (
            self.prior_value + float(self.daily_cost)
        ) - 1
        self.prior_value = value
        self.daily_cost = self.daily_proceeds = Decimal(0)
        return change

    def risk(self, close, cfg, *, closing):
        self.peak = max(self.peak, close)
        basis = self.basis
        change = close / basis - 1
        pullback = 1 - close / self.peak
        if cfg.stop_loss_pct and change <= -abs(cfg.stop_loss_pct):
            return "stop_loss"
        if cfg.trailing_stop_pct and pullback >= abs(cfg.trailing_stop_pct):
            return "trailing_stop"
        if (
            cfg.trailing_take_profit_activate_pct
            and cfg.trailing_take_profit_drawdown_pct
            and self.peak / basis - 1 >= cfg.trailing_take_profit_activate_pct
            and pullback >= cfg.trailing_take_profit_drawdown_pct
        ):
            return "trailing_take_profit"
        if (
            cfg.take_profit_pct
            and (cfg.take_profit_mode == "intraday" or closing)
            and change >= cfg.take_profit_pct
        ):
            return "take_profit"
        return None


def _record(lot, exit_order, name, index, trades, details):
    entry = lot.entry
    stamp, reason = lot.sell
    proceeds = lot.proceeds
    pnl = proceeds + lot.dividends - lot.cost
    ent, ext = entry.filled_at.astimezone(CN_TZ), exit_order.filled_at.astimezone(CN_TZ)
    buy_signal = entry.decision_at.astimezone(CN_TZ)
    sell_signal = stamp.astimezone(CN_TZ)
    qty = sum(f["shares"] for f in lot.entries)
    details[len(trades)] = {
        "entry_date": ent.strftime("%Y-%m-%d %H:%M"),
        "exit_date": ext.strftime("%Y-%m-%d %H:%M"),
        "entry_signal_time": buy_signal.strftime("%H:%M"),
        "entry_order_time": buy_signal.strftime("%H:%M"),
        "entry_fill_time": ent.strftime("%H:%M"),
        "exit_signal_time": sell_signal.strftime("%H:%M"),
        "exit_fill_time": ext.strftime("%H:%M"),
        "sell_lag_sessions": lot.lag,
        "entry_fills": lot.entries,
        "exit_fills": lot.exits,
        "exit_shares": sum(f["shares"] for f in lot.exits),
        "dividend_amount": float(lot.dividends),
        "quantity_ratio": float(lot.split),
        "entry_limit_price": lot.entries[0]["limit_price"],
        "exit_limit_price": lot.exits[-1]["limit_price"],
    }
    trades.append(
        TradeRecord(
            symbol=entry.instrument_id,
            name=name or "",
            entry_date=ent.date(),
            exit_date=ext.date(),
            entry_price=sum(f["shares"] * f["price"] for f in lot.entries) / qty,
            exit_price=sum(f["shares"] * f["price"] for f in lot.exits)
            / sum(f["shares"] for f in lot.exits),
            pnl_pct=float(pnl / lot.cost),
            duration=index - lot.day_index,
            exit_reason=reason,
            shares=qty,
            lots=qty / 100,
            position_pct=lot.allocation,
            entry_value=float(lot.cost),
            exit_value=float(proceeds),
            pnl_amount=float(pnl),
            entry_score=lot.score,
            entry_signal_date=buy_signal.date(),
            exit_signal_date=sell_signal.date(),
            blocked_exit_days=lot.blocked,
        )
    )


def _daily_quotes(panel):
    """换算除权日参考价。信号只读复权序列，真实成交和价位限制使用未复权价格。"""
    records = {}
    prior = {}
    cols = ["date", "symbol", "close", "raw_close", "name"]
    for day, symbol, close, raw, name in panel.select(cols).sort("date").iter_rows():
        if not close or not raw or min(close, raw) <= 0 or not math.isfinite(close + raw):
            continue
        scale = close / raw
        reference = tick_price(prior[symbol] / scale) if symbol in prior else None
        records[day, symbol] = (reference, scale, raw, name)
        prior[symbol] = close
    return records


def _day_bars(repo, day, symbols, quotes, format_time, evidence):
    reader = getattr(repo, "get_minute_for_backtest", None)
    frame = (reader or repo.get_minute_by_dates)(sorted(symbols), [day], "etf")
    events = defaultdict(dict)
    if frame.is_empty():
        return events
    if evidence is not None:
        evidence.record_frame(f"etf_execution/{day}", frame)
    for symbol, ts, opening, high, low, close, volume in frame.select(
        "symbol", "datetime", "open", "high", "low", "close", "volume"
    ).iter_rows():
        if symbol not in symbols or ts is None:
            continue
        local = ts.astimezone(CN_TZ) if ts.tzinfo else ts
        hm = format_time(ts)
        if local.date() != day or not _session(hm):
            continue
        if symbol in events[hm]:
            raise ValueError(f"{day} {symbol} {hm} 分钟行情重复")
        if not all(v and v > 0 and math.isfinite(v) for v in (opening, close, volume)):
            continue
        scale = 1 if reader else quotes[day, symbol][1]
        if (
            not all(v and v > 0 and math.isfinite(v) for v in (low, high))
            or low > min(opening, close)
            or high < max(opening, close)
        ):
            raise ValueError(f"{day} {symbol} {hm} 分钟最高或最低价异常")
        events[hm][symbol] = Bar(
            *(tick_price(v / scale) for v in (opening, high, low, close)), volume
        )
    return events


def _result(mode, cfg, trades, curve, counts, candidates, options, pending):
    if mode == "full":
        result = LegacySimulator._calc_independent_candidate_result(
            trades, candidates, dict(counts), options=options, daily_portfolio=curve
        )
        if not trades:
            result.stats.pop("error", None)
            result.stats["n_trades"] = 0
    else:
        stats = LegacySimulator._calc_portfolio_stats(
            curve, trades, cfg.initial_capital, include_monte_carlo=options.include_monte_carlo
        )
        stats["execution"] = dict(counts)
        peak = cfg.initial_capital
        drawdown = []
        for point in curve:
            peak = max(peak, point["value"])
            drawdown.append({"date": point["date"], "value": point["value"] / peak - 1})
        result = SimResult(
            curve if options.include_curves else [],
            drawdown if options.include_curves else [],
            trades if options.include_trades else [],
            LegacySimulator._calc_per_symbol(trades) if options.include_per_symbol_stats else [],
            stats,
        )
    result.stats.update(
        pending_exit_positions=pending,
        terminal_settlement_count=0,
        execution_price_basis="raw_etf_minute",
        same_day_trades=sum(t.duration == 0 for t in trades),
    )
    return result


def _day_references(day, wanted, quotes, markets, policy):
    """日线仅用于取前收、检查复权因子和盘后估值，不推断日内买卖顺序。"""
    refs = {}
    bounds = {}
    for symbol in wanted:
        if (day, symbol) not in quotes or symbol not in markets:
            continue
        ref, _, _, _ = quotes[day, symbol]
        if not ref:
            continue
        if day < policy.listing_dates.get(symbol, day) or day >= policy.delisting_dates.get(
            symbol, datetime.max.date()
        ):
            continue
        refs[symbol] = ReferencePrice(
            instrument_id=symbol,
            trading_date=day,
            value=str(ref),
            kind="previous_close",
            available_at=_at(day, "09:00"),
            source_id="workbench.daily",
            revision_id=str(day),
        )
        bounds[symbol] = policy.resolve(symbol, day).limits(ref)
    return refs, bounds


@dataclass
class _Buy:
    hit: object
    decision: datetime
    budget: Decimal
    limit: LimitOrder | None
    remaining: int
    sell_spec: Limit | None
    lot: _Lot | None = None

    @property
    def reserved(self):
        return self.budget - (self.lot.cost if self.lot else 0)


class _Portfolio:
    def __init__(self, cfg, full, orders, rate, policy, markets, counts, details, quotes):
        self.cfg = cfg
        self.full = full
        self.orders = orders
        self.signal_limits = {}
        self.rate = rate
        self.policy = policy
        self.markets = markets
        self.counts = counts
        self.details = details
        self.quotes = quotes
        self.held = defaultdict(list)
        self.cash = Decimal(str(cfg.initial_capital))
        self.curve = []
        self.trades = []
        self.marks = {}
        self.peak = cfg.initial_capital
        self.actions = Entitlements()
        self.costs = _Costs()
        self.history = defaultdict(lambda: deque(maxlen=61))
        self.buys = []
        self.daily_returns = []

    def equity(self):
        return float(self.cash + self.actions.receivable) + sum(
            self.marks[s] * lot.units for s, lots in self.held.items() for lot in lots
        )

    def weights(self, group, equity, available):
        cfg = self.cfg
        if cfg.position_sizing == "policy":
            recent = {}
            for hit in group:
                series = list(self.history[hit.symbol])
                recent[hit.symbol] = [b / a - 1 for a, b in pairwise(series)]
            weights, scale = _apply_position_policy(
                cfg,
                [(h.symbol, h.score) for h in group],
                recent,
                self.trades,
                float(available),
                equity,
                max(equity, self.peak),
                len(self.held),
                self.counts,
            )
            self.counts["position_policy_calls"] += 1
            return [float(w) * scale for w in weights]
        if cfg.position_sizing == "score_weight":
            scores = [max(0, h.score) for h in group]
            if sum(scores) > 0:
                return [score / sum(scores) for score in scores]
        return [1 / len(group)] * len(group)

    def submit(self, hits, at, hm, bounds, books, deadline):
        cfg = self.cfg
        group = []
        busy = set(self.held) | {b.hit.symbol for b in self.buys}
        for h in sorted(
            hits, key=lambda h: (-h.score if cfg.score_descending else h.score, h.symbol)
        ):
            s = h.symbol
            if s not in bounds:
                self.counts["missing_reference"] += 1
                continue
            if (
                deadline
                and hm >= deadline
                and self.policy.resolve(s, self.day).sell_lag_sessions == 0
            ):
                self.counts["buy_after_cutoff"] += 1
                continue
            if not self.full:
                if s in busy or len(busy) >= cfg.max_positions:
                    self.counts["buy_position_limit"] += 1
                    continue
                busy.add(s)
            group.append(h)
        if not group:
            return
        equity = cfg.initial_capital if self.full else self.equity()
        slot = equity * cfg.max_exposure_pct / cfg.max_positions
        if self.full:
            budgets = [Decimal(str(slot))] * len(group)
        else:
            reserved = sum((b.reserved for b in self.buys), Decimal(0))
            available = max(Decimal(0), self.cash - reserved)
            invested = sum(
                self.marks[s] * lot.units for s, lots in self.held.items() for lot in lots
            )
            room = Decimal(str(equity * cfg.max_exposure_pct - invested)) - reserved
            total = max(Decimal(0), min(available, room, Decimal(str(slot * len(group)))))
            weights = self.weights(group, equity, available)
            budgets = [total * Decimal(str(w)) for w in weights]
        for hit, budget in zip(group, budgets, strict=True):
            budget = budget.quantize(Decimal("0.01"), rounding=ROUND_FLOOR)
            s = hit.symbol
            limit = None
            qty = 0
            buy_spec, sell_spec = self.signal_limits.get(
                (self.day, s, hm), (self.orders.buy, self.orders.sell)
            )
            if buy_spec:
                anchor = self.marks.get(s)
                if not anchor or s not in self.current:
                    self.counts["buy_missing_signal_bar"] += 1
                    continue
                price = buy_spec.resolve(anchor, bounds[s])
                if price is None:
                    self.counts["buy_invalid_limit"] += 1
                    continue
                qty = _buy_quantity(budget, price, 0, self.rate)
                if not qty:
                    self.counts["buy_insufficient_cash"] += 1
                    continue
                limit = LimitOrder.place(price, True, self.orders, books, s, hm, self.counts)
            self.buys.append(_Buy(hit, at, budget, limit, qty, sell_spec))

    def execution_terms(self, price, buy, limit):
        """返回撮合价、交给引擎的基点和另按份额扣除的金额。只使用当前可见价。"""
        reference = Decimal(str(price))
        if self.orders.slippage_model == "rounded":
            return reference, self.cfg.slippage_bps, Decimal(0)
        if self.orders.slippage_model == "ticks":
            distance = self.orders.slippage_ticks * Decimal("0.001")
        else:
            distance = reference * Decimal(str(self.cfg.slippage_bps)) / 10000
        if limit:
            distance = min(distance, abs(Decimal(str(limit.price)) - reference))
        if self.orders.slippage_model == "ticks":
            return reference + (distance if buy else -distance), 0, Decimal(0)
        return reference, 0, distance

    def fill_buy(self, ticket, bar, at, ref, bounds):
        s = ticket.hit.symbol
        limit = ticket.limit
        if limit:
            match = limit.match(bar, ticket.remaining, self.counts)
            if not match:
                return False
            price, qty = match
            qty = min(qty, _buy_quantity(ticket.reserved, limit.price, 0, self.rate))
        else:
            price = bar.opening
        raw, bps, charge = self.execution_terms(price, True, limit)
        if not limit:
            qty = _buy_quantity(ticket.budget, raw, bps, self.rate, cash_per_unit=charge)
        up, down = bounds
        if price >= up or price < down or raw > Decimal(str(up)):
            self.counts["buy_limit_up"] += 1
            return not limit
        if qty < 100:
            self.counts["buy_insufficient_cash"] += 1
            return True
        lot = ticket.lot
        account = (
            lot.account
            if lot
            else CashEquityAccount(
                "CNY", ticket.budget, dividend_treatment="gross_before_personal_tax"
            )
        )
        order = _match(
            account,
            self.markets[s],
            ref,
            "buy",
            lot.last_event if lot else ticket.decision,
            at,
            raw,
            qty,
            bps,
            limit,
        )
        if order.status != "filled":
            self.counts[order.reason or "buy_blocked"] += 1
            return True
        if not lot:
            lag = self.policy.resolve(s, self.day).sell_lag_sessions
            lot = ticket.lot = _Lot(account, order, self.index, ticket.hit.score, lag)
            lot.sell_spec = ticket.sell_spec
            self.held[s].append(lot)
        cost, leg = self.costs.record(
            order, Decimal(str(price)), charge, account.ledger[-1].cash_delta, limit
        )
        lot.purchase(order, cost, leg, self.start_equity)
        if not self.full:
            self.cash -= cost
        ticket.remaining -= qty
        if ticket.remaining > 0:
            self.counts["buy_partial_fills"] += 1
            return False
        return True

    def fill_sell(self, lot, s, bar, at, ref, bounds):
        up, down = bounds
        if lot.sell_spec and not lot.limit:
            return
        decision = max(lot.last_event, lot.sell[0])
        if decision.astimezone(CN_TZ).date() < self.day:
            decision = _at(self.day, "09:25")
        if lot.limit and lot.limit.snapshot:
            decision = max(decision, _at(self.day, lot.limit.placed_at))
        if at <= decision:
            return
        if lot.limit:
            match = lot.limit.match(bar, lot.units, self.counts)
            if not match:
                return
            price, qty = match
        else:
            price, qty = bar.opening, min(lot.units, 1000000)
        raw, bps, charge = self.execution_terms(price, False, lot.limit)
        if (
            price <= down
            or price > up
            or raw < Decimal(str(down))
            or (self.cfg.hold_limit_up and price >= up)
        ):
            self.counts["sell_limit_down" if price <= down else "sell_blocked"] += 1
            return
        order = _match(
            lot.account,
            self.markets[s],
            ref,
            "sell",
            decision,
            at,
            raw,
            qty,
            bps,
            lot.limit,
        )
        lot.last_event = at
        if order.status != "filled":
            self.counts[order.reason or "sell_blocked"] += 1
            return
        proceeds, leg = self.costs.record(
            order, Decimal(str(price)), charge, lot.account.ledger[-1].cash_delta, lot.limit
        )
        lot.sale(order, proceeds, leg)
        if not self.full:
            self.cash += proceeds
        if lot.units:
            self.counts["sell_partial_fills"] += 1
            return
        if self.full:
            self.daily_returns.append(lot.mark_return(0))
        _record(lot, order, self.quotes[self.day, s][3], self.index, self.trades, self.details)
        self.held[s].remove(lot)
        if not self.held[s]:
            del self.held[s]

    def post_sell(self, s, lot, anchor, bounds, books, hm):
        if not lot.sell_spec:
            return
        price = lot.sell_spec.resolve(anchor, bounds)
        if price is None:
            self.counts["sell_invalid_limit"] += 1
            return
        lot.limit = LimitOrder.place(price, False, self.orders, books, s, hm, self.counts)

    def start_day(self, index, day, signals, repo, evidence, format_time, actions, changes, root):
        self.day, self.index = day, index
        self.daily_returns = []
        self.start_equity = self.cfg.initial_capital if self.full else self.equity()
        # 在除息、份额折算之前记录昨收市值。只用于归因，不参与下单或估值。
        self.carried = {
            s: sum(Decimal(str(self.marks[s])) * lot.units + lot.dividends for lot in lots)
            for s, lots in self.held.items()
        }
        wanted = set(self.held) | {h.symbol for h in signals}
        for s in sorted(wanted):
            if s in actions and (s in self.held or (day, s) not in changes):
                reference = self.actions.apply(
                    day, s, actions[s], self.quotes, self.held.get(s, []), self.marks
                )
                if (day, s) in self.quotes:
                    self.quotes[day, s] = (reference, *self.quotes[day, s][1:])
            elif s in self.held and (day, s) in changes:
                raise ValueError(
                    f"{s} {day} 缺少可核实的分红或份额变动记录，请补充 etf_actions 或启用公开分红查询"
                )
        self.refs, self.bounds = _day_references(
            day, wanted, self.quotes, self.markets, self.policy
        )
        self.events = (
            _day_bars(repo, day, set(self.refs), self.quotes, format_time, evidence)
            if self.refs
            else {}
        )
        observed = self.observed = {s for bars in self.events.values() for s in bars}
        if missing := self.held.keys() - observed:
            self.counts["missing_holding_minutes"] += len(missing)
        self.books = (
            read_depth(root, day, observed, evidence)
            if observed and self.orders.queue == "depth"
            else {}
        )
        for s, lots in self.held.items():
            for lot in lots:
                lot.limit = None
                if lot.sell and s in observed:
                    hm = "09:25"
                    if lot.sell_spec and self.orders.queue == "depth":
                        # 延后委托到首个有真实盘口的开盘时点。09:30 才能挂单则不能吃到 09:30 开盘价。
                        hm = next(
                            (f"09:{m}" for m in range(25, 31) if (s, f"09:{m}") in self.books),
                            None,
                        )
                        if hm is None:
                            raise ValueError(f"{s} 09:25–09:30 缺少隔夜委托可用的五档快照")
                        if hm != "09:25":
                            self.counts["sell_open_order_delayed"] += 1
                    self.post_sell(
                        s, lot, float(self.refs[s].value), self.bounds[s], self.books, hm
                    )

    def step(self, hm, hits, cutoff, flatten):
        at = _at(self.day, hm)
        deadline = cutoff if flatten else None
        bars = self.current = self.events.get(hm, {})
        for s in list(self.held):
            if s not in bars:
                continue
            if s in self.carried:
                opening = Decimal(str(bars[s].opening))
                self.costs.overnight += sum(
                    opening * lot.units + lot.dividends for lot in self.held[s]
                ) - self.carried.pop(s)
            for lot in self.held[s][:]:
                if lot.sell and lot.sell[0] < at:
                    self.fill_sell(lot, s, bars[s], at, self.refs[s], self.bounds[s])
        remaining = []
        for ticket in self.buys:
            s = ticket.hit.symbol
            if ticket.lot and ticket.lot.sell:
                self.counts["buy_cancel_on_exit"] += 1
                continue
            if (
                deadline
                and hm >= deadline
                and self.policy.resolve(s, self.day).sell_lag_sessions == 0
            ):
                self.counts["buy_limit_expired" if ticket.limit else "buy_no_later_minute"] += 1
                continue
            if self.one_minute and at - ticket.decision > timedelta(minutes=1):
                self.counts["buy_limit_expired"] += 1
                continue
            if s in bars and self.fill_buy(ticket, bars[s], at, self.refs[s], self.bounds[s]):
                continue
            if self.one_minute:
                self.counts["buy_limit_expired"] += 1
                continue
            remaining.append(ticket)
        self.buys = remaining
        # 当前分钟的收盘价先用于估值与风控，下一分钟才可能成交。
        self.marks.update({s: bar.close for s, bar in bars.items()})
        for s, lots in self.held.items():
            for lot in lots:
                age = self.index - lot.day_index
                if lot.sell or age < lot.lag:
                    continue
                reason = (
                    lot.risk(bars[s].close, self.cfg, closing=hm == cutoff) if s in bars else None
                )
                due = self.orders.t1_exit_time if lot.lag and self.orders.t1_exit_time else cutoff
                if not reason and hm == due:
                    if flatten and not lot.lag:
                        reason = "etf_timed"
                    elif age >= self.cfg.max_hold_days:
                        reason = "max_hold"
                if reason:
                    lot.sell = at, reason
                    if s in self.observed:
                        self.post_sell(s, lot, self.marks[s], self.bounds[s], self.books, hm)
        if hits:
            self.submit(hits, at, hm, self.bounds, self.books, deadline)
        if not self.full:
            self.peak = max(self.peak, self.equity())

    def end_day(self):
        self.costs.missing += len(self.carried)
        for b in self.buys:
            self.counts["buy_limit_expired" if b.limit else "buy_no_later_minute"] += 1
        self.buys.clear()
        for s, lots in self.held.items():
            if (self.day, s) in self.quotes:
                self.marks[s] = self.quotes[self.day, s][2]
            for lot in lots:
                if self.full:
                    self.daily_returns.append(lot.mark_return(self.marks[s] * lot.units))
                if lot.sell:
                    lot.blocked += 1
                    if lot.limit:
                        self.counts["sell_limit_expired"] += 1
                elif (
                    self.cfg.exit_fill == "open_t+1"
                    and not (lot.lag and self.orders.t1_exit_time)
                    and self.index - lot.day_index + 1 >= self.cfg.max_hold_days
                ):
                    lot.sell = (_at(self.day, "15:00"), "max_hold")
        # 仅有发放日期时按当日收盘到账，禁止盘中提前动用。
        self.cash += self.actions.pay(self.day)
        if self.full:
            returns = self.daily_returns
            if returns:
                self.curve.append((str(self.day), math.fsum(returns) / len(returns), len(returns)))
        else:
            equity = self.equity()
            self.peak = max(self.peak, equity)
            invested = equity - float(self.cash + self.actions.receivable)
            self.curve.append(
                dict(
                    date=str(self.day),
                    value=round(equity, 2),
                    cash=float(self.cash),
                    receivable=float(self.actions.receivable),
                    positions=len(self.held),
                    exposure=invested / equity if equity else 0,
                )
            )


def run_etf_minute(
    panel,
    cfg,
    *,
    repo,
    policy,
    details,
    exit_time,
    order_settings,
    one_minute,
    explicit_symbols,
    evidence,
    start,
    end,
    simulation_end,
    mode,
    options,
    observe_panel,
    exit_on_entry_seal,
    progress_cb,
    cancel_event,
    **inputs,
):
    """仓位模式共享现金和名额，全量模式的每个候选单独核算。未平仓只估值。"""
    order_options = OrderOptions.model_validate(order_settings)
    flatten = exit_time is not None
    if not flatten:
        exit_time = "14:50"
    try:
        cutoff = datetime.strptime(exit_time, "%H:%M").strftime("%H:%M")
    except (TypeError, ValueError):
        raise ValueError("ETF 日内离场时间请填写 HH:MM") from None
    if cutoff != exit_time or not _session(cutoff) or cutoff > "14:55":
        raise ValueError("ETF 日内离场时间须在连续竞价时段内，最晚 14:55")
    if cfg.initial_capital <= 0 or cfg.max_positions < 1 or not 0 < cfg.max_exposure_pct <= 1:
        raise ValueError("ETF 分钟回测的本金、仓位数或仓位比例无效")
    if "raw_close" not in panel.columns:
        raise ValueError("ETF 分钟回测缺少未复权日线收盘价")
    if "name" not in panel.columns:
        panel = panel.with_columns(pl.lit("").alias("name"))
    if observe_panel:
        observe_panel(panel)
    if evidence is not None:
        evidence.etf_policy = policy
        evidence.runtime["etf_rule_version"] = policy.fingerprint
    # 旧回放器将涨停价取整到分。这里只取信号，千分位涨跌停在实际撮合时检查。
    inputs["limit_for"] = lambda *_: None
    signal_limits = {}
    buy, sell = order_options.buy, order_options.sell

    def capture_limits(key, row):
        signal_limits[key] = (
            buy.from_row(row, "limit_price") if buy else None,
            sell.from_row(row, "sell_limit_price") if sell else None,
        )

    replay = replay_etf_signals(
        panel,
        start=start,
        end=end,
        progress_cb=progress_cb,
        cancel_event=cancel_event,
        on_signal=capture_limits if (buy and buy.signal) or (sell and sell.signal) else None,
        **inputs,
    )
    started = time.perf_counter()
    # 单只基金停牌时可能没有日线，分钟分区仍能确认该日属于交易日轴。
    days = sorted(
        d
        for d in set(panel["date"].unique()) | set(inputs["minute_days"])
        if start <= d <= simulation_end
    )
    signals = defaultdict(list)
    counts = Counter()
    for hit in replay.hits:
        if (cfg.score_min is not None and hit.score < cfg.score_min) or (
            cfg.score_max is not None and hit.score > cfg.score_max
        ):
            counts["buy_score_filtered"] += 1
            continue
        if not hit.trigger_time or not _session(hit.trigger_time):
            counts["invalid_minute_signal"] += 1
            continue
        signals[hit.trade_date].append(hit)
    candidates = sum(map(len, signals.values()))
    selected = {h.symbol for hits in signals.values() for h in hits}
    if cancel_event is not None and cancel_event.is_set():
        raise TiveloError(ErrorCode.CANCELLED, "cancelled")
    if not days:
        raise ValueError("区间内无 ETF 日线")
    panel = panel.filter(pl.col("symbol").is_in(sorted(selected)))
    quotes = _daily_quotes(panel)
    rate = cfg.commission_pct if cfg.commission_pct is not None else cfg.fees_pct
    if not 0 <= cfg.slippage_bps < 10000 or not 0 <= rate < 1:
        raise ValueError("ETF 分钟回测的佣金或滑点无效")
    markets = _markets(days, selected, policy, rate)
    root = getattr(getattr(repo, "store", None), "data_dir", None)
    portfolio = _Portfolio(
        cfg, mode == "full", order_options, rate, policy, markets, counts, details, quotes
    )
    portfolio.one_minute = one_minute
    portfolio.signal_limits = signal_limits
    actions, changes = load_actions(
        root,
        days,
        selected,
        quotes,
        public=order_options.public_actions,
        explicit=explicit_symbols,
        evidence=evidence,
        cancel_event=cancel_event,
    )
    history = defaultdict(list)
    if cfg.position_sizing == "policy":
        for d, s, close in panel.select("date", "symbol", "close").sort("date").iter_rows():
            if close and math.isfinite(close) and close > 0:
                history[d].append((s, close))
        for d in sorted(history):
            if d >= start:
                break
            for s, close in history[d]:
                portfolio.history[s].append(close)
    for index, day in enumerate(days):
        if cancel_event is not None and cancel_event.is_set():
            raise TiveloError(ErrorCode.CANCELLED, "cancelled")
        if progress_cb:
            progress_cb(
                {"phase": "simulate", "day": index + 1, "total": len(days), "date": str(day)}
            )
        portfolio.start_day(
            index,
            day,
            signals[day],
            repo,
            evidence,
            inputs["format_time"],
            actions[day],
            changes,
            root,
        )
        groups = defaultdict(list)
        for hit in signals[day]:
            groups[hit.trigger_time].append(hit)
        clocks = {cutoff, order_options.t1_exit_time or cutoff}
        for hm in sorted(set(portfolio.events) | set(groups) | clocks):
            if cancel_event is not None and cancel_event.is_set():
                raise TiveloError(ErrorCode.CANCELLED, "cancelled")
            portfolio.step(hm, groups.get(hm), cutoff, flatten)
        portfolio.end_day()
        for s, close in history.get(day, []):
            portfolio.history[s].append(close)
    result = _result(
        mode,
        cfg,
        portfolio.trades,
        portfolio.curve,
        counts,
        candidates,
        options,
        sum(map(len, portfolio.held.values())),
    )
    result.stats.update(
        etf_orders=order_options.model_dump(exclude_none=True),
        etf_actions=portfolio.actions.history,
        dividend_paid=float(portfolio.actions.paid),
        dividend_receivable=float(portfolio.actions.receivable),
        pending_shares=sum(lot.units for lots in portfolio.held.values() for lot in lots),
    )
    if not portfolio.full:
        result.stats["etf_costs"] = portfolio.costs.summary(
            cfg.initial_capital, portfolio.curve[-1]["value"]
        )
    if options.include_trades:
        result.stats["etf_open_positions"] = [
            dict(
                symbol=s,
                entry_fills=lot.entries,
                exit_fills=lot.exits,
                remaining_shares=lot.units,
                dividend_amount=float(lot.dividends),
                quantity_ratio=float(lot.split),
                mark=portfolio.marks[s],
                last_sell_limit=lot.limit.price if lot.limit else None,
                queue_remaining=lot.limit.ahead if lot.limit and lot.limit.participation else None,
            )
            for s, lots in portfolio.held.items()
            for lot in lots
        ]
    return LegacyMinuteResult(
        result,
        replay,
        {},
        counts["missing_reference"],
        candidates,
        panel.height,
        0.0,
        (time.perf_counter() - started) * 1000,
    )
