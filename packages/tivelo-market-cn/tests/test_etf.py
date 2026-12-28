"""ETF research profiles use the same dated policy as workbench price limits."""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from tivelo_contracts.errors import TiveloError
from tivelo_contracts.market import ReferencePrice

from tivelo_market_cn.adapter import create_rules
from tivelo_market_cn.etf import compile_etf_profile, etf_instrument
from tivelo_market_cn.etf_rules import load_etf_rules
from tivelo_market_cn.presets import compile_calendar, load_calendar_preset


def at(day, hour=2, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


def build(symbols, venue="XSHG", overrides=None):
    calendar = compile_calendar(
        load_calendar_preset(version="2026.2.0"),
        venue_id=venue,
        start=date(2026, 12, 18),
        end=date(2026, 12, 21),
    )
    profile = compile_etf_profile(
        calendar,
        symbols,
        rules=load_etf_rules(overrides=overrides),
        commission_rate="0.00025",
        minimum_commission="5",
    )
    return create_rules(configuration_json=profile.model_dump_json()), {
        s: etf_instrument(profile, s) for s in symbols
    }


def test_etf_lag_fee_units_and_symbol_identity():
    rules, instruments = build(["518880.SH", "510300.SH"])
    gold, index = instruments.values()
    assert rules.sellable_at(gold, at(18)) == at(18)
    assert rules.sellable_at(index, at(18)) == at(21, 1, 30)
    assert rules.buy_quantity(gold, Decimal(199), at=at(18)) == 100
    assert rules.buy_quantity(gold, Decimal(99), at=at(18)) == 0
    assert rules.buy_quantity(gold, Decimal(1000100), at=at(18)) == 1000000
    assert not rules.supports(index.model_copy(update={"spec_revision": gold.spec_revision}))
    for side in ("buy", "sell"):
        quote = rules.fee_breakdown(gold, side, Decimal(100), Decimal("7.594"), at=at(18))
        assert quote.total == 5 and [f.fee_id for f in quote.components] == ["commission"]
    assert not rules.is_open(gold, at=at(18, 1, 19))
    assert rules.is_open(gold, at=at(18, 1, 30))
    assert not rules.is_open(gold, at=at(18, 4))


def test_shenzhen_twenty_percent_requires_same_day_reference():
    rules, instruments = build(["159915.SZ"], "XSHE")
    fund = instruments["159915.SZ"]
    ref = ReferencePrice(
        instrument_id=fund.instrument_id,
        trading_date=at(18).date(),
        value="2.383",
        kind="previous_close",
        available_at=at(18),
        source_id="test",
        revision_id="one",
    )
    bounds = rules.price_bounds(fund, ref, at=at(18))
    assert (bounds.upper, bounds.lower) == (Decimal("2.860"), Decimal("1.906"))
    for invalid in (None, ref.model_copy(update={"available_at": at(21)})):
        with pytest.raises(TiveloError):
            rules.price_bounds(fund, invalid, at=at(18))


def test_delisted_fund_cannot_be_traded_under_default_terms():
    with pytest.raises(ValueError, match="outside listing period"):
        build(["159955.SZ"], "XSHE")


def test_profile_locks_rule_intervals_across_the_weekend():
    overrides = b'[{"symbol":"518880.SH","effective_from":"2026-12-21","sell_lag_sessions":1,"limit_pct":0.2}]'
    base, _ = build(["518880.SH"])
    rules, instruments = build(["518880.SH"], overrides=overrides)
    assert rules.reference != base.reference
    gold = instruments["518880.SH"]
    initial = rules.trading_terms(gold, at=at(18))
    changed = rules.trading_terms(gold, at=at(21))
    assert initial.valid_to == changed.valid_from
    assert (initial.sell_lag_sessions, initial.limit_up_ratio) == (0, Decimal("0.10"))
    assert (changed.sell_lag_sessions, changed.limit_up_ratio) == (1, Decimal("0.20"))


@pytest.mark.parametrize("symbols", [["159915.SZ"], ["600000.SH"], ["518880.SH", "518880.SH"], []])
def test_foreign_or_ambiguous_instrument_rejected(symbols):
    with pytest.raises(ValueError):
        build(symbols)
