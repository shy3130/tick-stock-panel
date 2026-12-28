"""当日限价卖单的成交时间、报价、释放额度和收盘兜底。"""

from datetime import datetime, timedelta
from types import SimpleNamespace

import polars as pl
import pytest

from app.market_time import CN_TZ
from app.strategy import paper

SYMBOL = "600001.SH"
SELL = datetime(2026, 11, 30, 9, 10, tzinfo=CN_TZ)


@pytest.fixture
def held(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=SELL - timedelta(days=3) + timedelta(hours=1))
    monkeypatch.setattr(paper, "cn_now", lambda: clock.now)
    monkeypatch.setattr(paper, "cn_today", lambda: clock.now.date())
    paper.create_account(tmp_path, 100_000, slippage_bps=5, queue_limit_orders=True)
    ms = int(clock.now.timestamp() * 1000)
    assert paper.create_order(
        tmp_path, SYMBOL, "buy", qty=100, ref_price=9.99, valid_before_ms=ms + 10_000
    )[0]
    assert paper.evaluate_intraday(tmp_path, {SYMBOL: 10}, quote_times={SYMBOL: ms})
    assert paper.load_fills(tmp_path)[0]["raw_price"] == 10
    assert not sell(tmp_path)[0]  # 买入日不可卖
    clock.now = SELL
    return clock


def sell(root, price=10.5, fallback=False):
    return paper.create_order(
        root,
        SYMBOL,
        "sell",
        qty=100,
        order_type="limit",
        limit_price=price,
        close_if_unfilled=fallback,
    )


def quote(root, now, op, high, last, age=0):
    ms = int(now.timestamp() * 1000) - age
    bars = pl.DataFrame({"symbol": [SYMBOL], "open": [op], "high": [high], "quote_ts": [ms]})
    return paper.evaluate_intraday(
        root,
        {SYMBOL: last},
        quote_times={SYMBOL: ms},
        stock_bars=bars,
        reference_prices={SYMBOL: 10},
    )


def test_limit_is_a_day_stock_sell_only(tmp_path, held):
    for price in (None, True, 0, float("nan"), 10.504):
        assert sell(tmp_path, price)[1]
    assert paper.create_order(tmp_path, SYMBOL, "buy", qty=100, order_type="limit", limit_price=10)[
        1
    ]
    assert paper.create_order(tmp_path, SYMBOL, "sell", qty=100, limit_price=10)[1]
    assert paper.create_order(
        tmp_path, "510300.SH", "sell", qty=100, asset_type="etf", order_type="limit", limit_price=10
    )[1]
    held.now = SELL.replace(hour=15)
    assert sell(tmp_path)[1]


@pytest.mark.parametrize(("opening", "expected"), [(10.8, 10.8), (10.2, 10.5)])
def test_premarket_order_can_use_open_and_high(tmp_path, held, opening, expected):
    assert sell(tmp_path)[0]
    held.now = SELL.replace(hour=10)
    assert not quote(tmp_path, held.now, opening, 10.9, 10.4, age=100_000)
    assert not quote(tmp_path, held.now, opening, 10.9, 10.4, age=-1000)
    assert quote(tmp_path, held.now, opening, 10.9, 10.4)
    assert not quote(tmp_path, held.now, opening, 10.9, 10.4)
    last = paper.load_fills(tmp_path)[-1]
    assert last["raw_price"] == expected
    assert last["price"] == paper.apply_slippage(expected, "sell", 5)
    assert paper.settle_day(tmp_path, str(SELL.date()))["filled"] == 0


def test_late_submission_never_uses_earlier_peak(tmp_path, held):
    held.now = SELL.replace(hour=10)
    assert sell(tmp_path)[0]
    assert not quote(tmp_path, held.now, 10.8, 10.9, 10.6, age=1000)
    held.now += timedelta(seconds=2)
    assert not quote(tmp_path, held.now, 10.8, 10.9, 10.5)
    assert quote(tmp_path, held.now, 10.8, 10.9, 10.51)
    assert paper.load_fills(tmp_path)[-1]["raw_price"] == 10.5


@pytest.mark.parametrize(
    ("late", "op", "high", "fallback", "expected"),
    [
        (False, 10.7, 10.8, False, 10.7),
        (False, 10.5, 10.51, False, 10.5),
        (False, 10.5, 10.5, False, None),
        (False, 10.5, 10.5, True, 9.9),
        (True, 10.7, 10.8, False, None),
        (True, 10.7, 10.8, True, 9.9),
    ],
)
def test_settle_limit(tmp_path, held, late, op, high, fallback, expected):
    if late:
        held.now = SELL.replace(hour=10)
    assert sell(tmp_path, fallback=fallback)[0]
    day = SELL.date()
    part = tmp_path / "kline_daily" / f"date={day}"
    part.mkdir(parents=True)
    pl.DataFrame(
        {
            "symbol": [SYMBOL],
            "date": [day],
            "open": [op],
            "high": [high],
            "low": [9.8],
            "close": [9.9],
            "volume": [1000],
            "amount": [1e6],
        }
    ).write_parquet(part / "part.parquet")
    held.now = SELL.replace(hour=16)
    result = paper.settle_day(tmp_path, str(day))
    if expected is None:
        assert result["expired"] == 1
        assert paper.sell_capacity(tmp_path, SYMBOL) == (100, 0)
    else:
        assert result["filled"] == 1
        assert paper.load_fills(tmp_path)[-1]["raw_price"] == expected


def test_limit_expiry_releases_shares_even_without_settlement(tmp_path, held):
    assert sell(tmp_path, fallback=True)[0]
    assert paper.sell_capacity(tmp_path, SYMBOL) == (100, 100)
    held.now += timedelta(days=1)
    paper.expire_day_limits(tmp_path)
    assert paper.sell_capacity(tmp_path, SYMBOL) == (100, 0)
    assert not quote(tmp_path, held.now.replace(hour=11), 11, 11, 11)
    assert sell(tmp_path)[0]
