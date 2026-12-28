from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import polars as pl
import pytest

from app.data_providers import custom
from app.market_time import CN_TZ
from app.repository import DataStore, KlineRepository
from app.services import preferences
from app.services import quote_service as mod

NOW = datetime(2026, 1, 5, 11, 30, tzinfo=CN_TZ)
STAMP = int(NOW.timestamp() * 1000)
STOCK, OTHER, ETF = "600000.SH", "600036.SH", "510300.SH"
INDEX, INDEX_2 = "000001.SH", "399001.SZ"


def row(symbol, lag=0, **fields):
    return {"symbol": symbol, "timestamp": STAMP - lag, "last_price": 10.0,
            "prev_close": 9.0, "open": 10.0, "high": 12.0, "low": 7.0,
            "volume": 100.0, "amount": 1000.0, **fields}


@pytest.fixture
def market(monkeypatch):
    monkeypatch.setattr(mod, "cn_now", lambda: NOW)
    monkeypatch.setattr(mod, "cn_today", NOW.date)
    monkeypatch.setattr(preferences, "load", lambda: {})
    monkeypatch.setattr(preferences, "data_source_stamp", lambda: ())
    monkeypatch.setattr(preferences, "get_realtime_data_provider", lambda: "synthetic")
    monkeypatch.setattr(mod, "_persist_last_fetch", Mock())
    monkeypatch.setattr(mod, "time", SimpleNamespace(time_ns=lambda: STAMP * 1_000_000,
                                                     perf_counter=lambda: 110.0,
                                                     monotonic=lambda: 110.0, time=NOW.timestamp))
    service = mod.QuoteService()
    service._repo = Mock(store=None)
    service._repo.get_index_symbol_set.return_value = {INDEX, INDEX_2}
    service._repo.get_etf_instruments.return_value = pl.DataFrame({"symbol": [ETF]})
    service._flush_live_enriched = Mock()
    service._evaluate_monitors = Mock()
    provider = SimpleNamespace(get_realtime=Mock(return_value=[]), get_realtime_indices=Mock(return_value=None))
    monkeypatch.setattr(custom, "provider_has_dataset", lambda *_: True)
    monkeypatch.setattr(custom, "get_provider", lambda *_: provider)
    return service, provider


def push(service, rows, *, final=False):
    return service._process_full_market_records(rows, t0=100, now_ts=100,
                                                final_boundary_ms=STAMP if final else None)


def staged(service, asset):
    return next(call.args for call in service._flush_live_enriched.call_args_list
                if call.kwargs["asset_type"] == asset)


@pytest.mark.parametrize("bad", ["missing", "zero", "nan", "yesterday", "struct", "short_lag", "no_stamp", "future"])
def test_partial_final_keeps_bad_stock_in_denominator_and_merges_good_stock(market, monkeypatch, tmp_path, bad):
    service, provider = market
    monkeypatch.setattr("app.config.settings.data_dir", tmp_path)
    service.set_repo(KlineRepository(DataStore(tmp_path)))
    push(service, [row(STOCK, 300_000, last_price=9.0), row(OTHER, 300_000, last_price=9.0)])
    invalid = row(STOCK, last_price=11.0)
    if bad == "missing":
        del invalid["last_price"]
    elif bad == "no_stamp":
        del invalid["timestamp"]
    elif bad in {"zero", "nan", "struct"}:
        invalid["last_price"] = {"zero": 0.0, "nan": float("nan"), "struct": {"wrong": True}}[bad]
    else:
        invalid["timestamp"] += {"yesterday": -86_400_000, "short_lag": -5_001, "future": 60_001}[bad]
    provider.get_realtime.return_value = [invalid, row(OTHER, last_price=12.0)]

    assert service._fetch_quotes(final=True, final_boundary_ms=STAMP)
    assert not service._last_final_confirmed
    assert not service._pending_live_writes
    assert not service._evaluate_monitors.called
    parquet = tmp_path / "kline_daily" / f"date={NOW.date()}" / "part.parquet"
    prices = {r["symbol"]: (r["close"], r["quote_ts"]) for r in pl.read_parquet(parquet).to_dicts()}
    assert prices == {STOCK: (9.0, STAMP - 300_000), OTHER: (12.0, STAMP)}


@pytest.mark.parametrize("reverse", [False, True])
def test_same_code_selects_one_row_for_daily_extra_and_volume_at_final(market, reverse):
    service, _ = market
    newest = [row(STOCK, volume=100.0), row(ETF)]
    older = [row(STOCK, 600_000, volume=20.0, prev_close=4.0), row(ETF, 600_000, prev_close=4.0)]
    rows = older + newest if reverse else newest + older

    daily, extra, etf = push(service, rows, final=True)

    assert service._last_final_confirmed
    assert daily.join(extra, on="symbol", how="left").select("quote_ts", "prev_close").rows() == [(STAMP, 9.0)]
    assert etf.select("quote_ts", "prev_close").rows() == [(STAMP, 9.0)]
    assert service._prev_stock_volume[STOCK][0] == 100.0


def test_equal_timestamp_conflict_quarantines_code_and_keeps_healthy_stock(market):
    service, _ = market
    a = row(STOCK)
    duplicate = row(OTHER)
    push(service, [a, dict(a, prev_close=5.0), duplicate, duplicate.copy()], final=True)

    assert service._last_final_confirmed is False
    daily, extra = staged(service, "stock")
    assert daily["symbol"].to_list() == [OTHER]
    assert extra["symbol"].to_list() == [OTHER]
    assert set(service._prev_stock_volume) == {OTHER}


def test_bad_latest_record_is_not_replaced_with_a_conflicting_earlier_price(market):
    service, _ = market
    bad = row(STOCK, last_price=None)
    push(service, [row(STOCK, 1000), bad, row(OTHER)], final=True)
    assert service._last_final_confirmed is False
    assert staged(service, "stock")[0]["symbol"].to_list() == [OTHER]


def test_strictly_newer_row_recovers_from_undated_conflict(market):
    service, _ = market
    undated = row(STOCK, timestamp=None)
    rows = [undated, row(OTHER), dict(undated, last_price=9.0), undated,
            row(STOCK, last_price=12.0)]

    daily, extra, _ = push(service, rows)

    assert daily.select("symbol", "close", "quote_ts").rows() == [
        (STOCK, 12.0, STAMP), (OTHER, 10.0, STAMP),
    ]
    assert extra["symbol"].to_list() == [STOCK, OTHER]


def test_filtered_out_quote_does_not_determine_extra_field_schema(market):
    service, _ = market
    halted = row(OTHER, open=0.0, high=0.0, volume=0, amount=0,
                 prev_close=9.5, turnover_rate=0.05)

    daily, extra, _ = push(service, [row(STOCK, prev_close=9), halted])

    assert daily["symbol"].to_list() == [STOCK]
    assert extra.schema == {"symbol": pl.String, "prev_close": pl.Int64}
    assert extra.rows() == [(STOCK, 9)]


@pytest.mark.parametrize("lag, missing_price, confirmed", [(0, False, True), (0, True, False), (600_000, False, False)])
def test_only_verified_current_no_trade_placeholder_leaves_denominator(market, lag, missing_price, confirmed):
    service, _ = market
    inactive = row(STOCK, lag, open=0.0, high=0.0, volume=0.0, amount=0.0)
    if missing_price:
        del inactive["last_price"]
    push(service, [inactive, row(OTHER)], final=True)
    assert service._last_final_confirmed is confirmed
    assert staged(service, "stock")[0]["symbol"].to_list() == [OTHER]


@pytest.mark.parametrize("stamp", [STAMP - 86_400_000, STAMP - 300_000, None])
@pytest.mark.parametrize("final", [False, True])
def test_older_index_is_not_published_or_broadcast_for_same_code(market, stamp, final):
    service, _ = market
    push(service, [row(INDEX)])
    subscriber = service.subscribe()
    service._flush_live_enriched.reset_mock()

    push(service, [row(INDEX, last_price=7.0, timestamp=stamp)], final=final)

    assert service.get_index_quotes().select("last_price", "timestamp").rows() == [(10.0, STAMP)]
    assert not subscriber.pop()["quote_updated"]
    service._flush_live_enriched.assert_not_called()


def test_index_monotonicity_is_per_code_and_later_trading_day_advances(market, monkeypatch):
    service, _ = market
    push(service, [row(INDEX), row(INDEX_2)])
    service._flush_live_enriched.reset_mock()
    push(service, [row(INDEX, 20_000, last_price=9.0), row(INDEX_2, last_price=12.0)])
    display = dict(service.get_index_quotes().select("symbol", "last_price").iter_rows())
    assert display == {INDEX: 10.0, INDEX_2: 12.0}
    assert staged(service, "index")[0]["symbol"].to_list() == [INDEX_2]

    next_day = NOW + timedelta(days=1)
    monkeypatch.setattr(mod, "cn_today", next_day.date)
    monkeypatch.setattr(mod, "cn_now", lambda: next_day)
    next_stamp = int(next_day.timestamp() * 1000)
    push(service, [row(INDEX, last_price=13.0, timestamp=next_stamp)])
    assert service.get_index_quotes().select("last_price", "timestamp").rows() == [(13.0, next_stamp)]


def test_explicit_empty_clears_display_but_remembers_clock_and_failure_preserves_cache(market):
    service, provider = market
    push(service, [row(INDEX)])
    subscriber = service.subscribe()
    service._fetch_full_market_quotes()
    assert not subscriber.pop()["quote_updated"]
    assert service.get_index_quotes().height == 1

    provider.get_realtime_indices.return_value = []
    service._fetch_full_market_quotes()
    assert subscriber.pop()["quote_updated"]
    assert service.get_index_quotes().is_empty()

    push(service, [row(INDEX, 20_000, last_price=9.0)])
    assert service.get_index_quotes().is_empty()
    assert not subscriber.pop()["quote_updated"]
    push(service, [row(INDEX, -1000, last_price=11.0)])
    assert service.get_index_quotes()["last_price"].to_list() == [11.0]
    assert subscriber.pop()["quote_updated"]
