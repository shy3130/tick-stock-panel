"""Compile a venue-specific, offline ETF policy for the exact cash account."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from itertools import pairwise

from tivelo_contracts.data import Instrument
from tivelo_contracts.market import TradingTerms

from .adapter import CNMarketProfile
from .calendar import CN_TIMEZONE, CalendarVersion
from .etf_rules import ETFRules, is_etf_symbol
from .rules import FeeRule, RuleConfiguration


def _midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, CN_TIMEZONE).astimezone(UTC)


def compile_etf_profile(
    calendar: CalendarVersion,
    symbols: Sequence[str],
    *,
    rules: ETFRules,
    commission_rate: Decimal | str,
    minimum_commission: Decimal | str,
) -> CNMarketProfile:
    """Freeze the input dates, terms and broker assumptions, without a stock tax preset.

    Calendar coverage must include the next open when a T+1 lot needs to unlock.
    A listing-based reconstruction is a research policy, not a historical vendor feed.
    """
    venue = calendar.contents.venue_id
    suffix = {"XSHG": ".SH", "XSHE": ".SZ"}.get(venue)
    if not symbols or len(set(symbols)) != len(symbols) or not suffix:
        raise ValueError("ETF profile requires unique symbols on a Shanghai or Shenzhen calendar")
    start = calendar.contents.days[0].trading_date
    end = calendar.contents.days[-1].trading_date + timedelta(days=1)
    terms = []
    for symbol in sorted(symbols):
        if not is_etf_symbol(symbol) or not symbol.endswith(suffix):
            raise ValueError(f"Invalid ETF symbol for {venue}: {symbol}")
        first = max(start, rules.listing_dates.get(symbol, start))
        stop = min(end, rules.delisting_dates.get(symbol, end))
        if first >= stop:
            raise ValueError(f"ETF outside listing period: {symbol}")
        boundaries = {first}
        for window in (*rules.lag, *rules.bands):
            if symbol not in window.symbols:
                continue
            since = window.since.get(symbol, window.start)
            if first < since < stop:
                boundaries.add(since)
            if first <= window.end < stop - timedelta(days=1):
                boundaries.add(window.end + timedelta(days=1))
        periods = sorted(boundaries | {stop})
        for since, until in pairwise(periods):
            policy = rules.resolve(symbol, since)
            effective = _midnight(since)
            terms.append(
                TradingTerms(
                    spec_revision=f"cn.etf.{symbol}",
                    market_id="cn.equity",
                    venue_id=venue,
                    asset_class="fund",
                    instrument_type="etf",
                    currency="CNY",
                    quantity_unit="unit",
                    price_tick="0.001",
                    price_limit_mode="relative_reference",
                    limit_up_ratio=str(policy.limit_pct),
                    limit_down_ratio=str(policy.limit_pct),
                    buy_minimum="100",
                    buy_increment="100",
                    buy_maximum="1000000",
                    sell_minimum="100",
                    sell_increment="100",
                    sell_maximum="1000000",
                    odd_lot_policy="all_remaining",
                    sell_lag_sessions=policy.sell_lag_sessions,
                    source_id="cn.etf.research",
                    source_reference=rules.fingerprint,
                    valid_from=effective,
                    valid_to=_midnight(until),
                    available_at=effective,
                    revision_id=f"{symbol}:{since}",
                )
            )
    fee = FeeRule(
        fee_id="commission",
        side="both",
        rate=commission_rate,
        minimum=minimum_commission,
        quantum="0.01",
        rounding="half_up",
        source_reference="broker-policy",
        valid_from=_midnight(start),
        valid_to=_midnight(end),
        available_at=_midnight(start),
        revision_id="commission:1",
        source_id="broker-policy",
    )
    return CNMarketProfile(
        calendar=calendar,
        configuration=RuleConfiguration(
            schema_version="1.2",
            profile_id="cn.etf.research",
            profile_version="1",
            currency="CNY",
            terms=tuple(terms),
            required_fee_ids=("commission",),
            fee_rules=(fee,),
        ),
    )


def etf_instrument(profile: CNMarketProfile, symbol: str) -> Instrument:
    """Bind only this ETF's terms. Never reuse another fund's settlement policy."""
    terms = sorted(
        (t for t in profile.configuration.terms if t.spec_revision == f"cn.etf.{symbol}"),
        key=lambda t: t.valid_from,
    )
    if not terms or any(t.asset_class != "fund" or t.instrument_type != "etf" for t in terms):
        raise ValueError(f"ETF is not in the supplied profile: {symbol}")
    term = terms[0]
    return Instrument(
        instrument_id=symbol,
        display_symbol=symbol,
        name=symbol,
        market_id=term.market_id,
        venue_id=term.venue_id,
        asset_class="fund",
        instrument_type="etf",
        quote_currency="CNY",
        settlement_currency="CNY",
        calendar_id=profile.calendar.contents.calendar_id,
        timezone=CN_TIMEZONE.key,
        listing_date={"state": "unknown"},
        delisting_date={"state": "unknown"},
        tradable=True,
        spec_revision=term.spec_revision,
        valid_from=term.valid_from,
        valid_to=terms[-1].valid_to,
        available_at=term.available_at,
        revision_id=term.revision_id,
        source_id=term.source_id,
    )
