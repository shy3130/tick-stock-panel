from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import polars as pl
import pytest

from app.market_time import CN_TZ
from app.services import preferences
from app.services import quote_service as mod
from app.services.quote_freshness import QuoteFreshness

NOW = datetime(2026, 1, 5, 10, tzinfo=CN_TZ)
STOCK = "600000.SH"
STOCK_2 = "600036.SH"
INDEX = "000001.SH"
INDEX_2 = "399001.SZ"
ETF = "510300.SH"


def stamp(when=NOW):
    return int(when.timestamp() * 1000)


def row(symbol, *, lag=0, price=10.0):
    return {"symbol": symbol, "last_price": price, "open": 10.0, "high": 10.0,
            "low": 9.0, "volume": 100.0, "amount": 1000.0,
            "timestamp": stamp(NOW - timedelta(seconds=lag))}


@pytest.fixture
def service(monkeypatch):
    monkeypatch.setattr(preferences, "load", lambda: {"last_fetch_ms": stamp() - 60_000})
    monkeypatch.setattr(mod, "cn_today", NOW.date)
    monkeypatch.setattr(mod, "cn_now", lambda: NOW)
    monkeypatch.setattr(mod.QuoteService, "realtime_mode", lambda _: "full_market")
    monkeypatch.setattr(mod.time, "perf_counter", lambda: 110.0)
    monkeypatch.setattr(mod.time, "time", NOW.timestamp)
    qs = mod.QuoteService()
    qs._repo = Mock(store=None)
    qs._repo.get_index_symbol_set.return_value = {INDEX, INDEX_2}
    qs._repo.get_etf_instruments.return_value = pl.DataFrame({"symbol": [ETF]})
    qs._stage_live_write = Mock()
    qs._flush_live_enriched = Mock()
    qs._flush_pending_to_disk = Mock()
    monkeypatch.setattr(mod, "_persist_last_fetch", Mock())
    return qs


def feed(qs, rows, **kwargs):
    return qs._process_full_market_records(rows, t0=100.0, now_ts=100.0, **kwargs)


def writes(qs):
    return {call.args[0]: (call.args[1], call.kwargs["merge"])
            for call in qs._stage_live_write.call_args_list}


def test_custom_missing_stock_price_does_not_block_valid_index_sse(service, monkeypatch):
    missing = row(STOCK)
    del missing["last_price"]
    provider = SimpleNamespace(get_realtime=Mock(return_value=[missing]),
                               get_realtime_indices=Mock(return_value=[row(INDEX)]))
    monkeypatch.setattr(preferences, "get_realtime_data_provider", lambda: "example")
    monkeypatch.setattr("app.data_providers.custom.provider_has_dataset", lambda *_: True)
    monkeypatch.setattr("app.data_providers.custom.get_provider", lambda *_: provider)
    subscriber = service.subscribe()

    assert service._fetch_quotes() is False

    assert service.get_index_quotes()["symbol"].to_list() == [INDEX]
    assert service.status()["symbol_count"] == 0
    assert service.status()["quote_age_ms"] is None
    assert service.status()["last_fetch_ms"] == stamp() - 60_000
    assert set(writes(service)) == {"index"}
    assert subscriber.pop()["quote_updated"] is True
    mod._persist_last_fetch.assert_not_called()
    provider.get_realtime.assert_called_once_with()
    provider.get_realtime_indices.assert_called_once()


@pytest.mark.parametrize("price", [None, 0.0, -1.0, float("inf"), float("nan"), "invalid"])
def test_bad_price_does_not_replace_prior_index_or_stock_clock(service, price):
    feed(service, [row(INDEX), row(INDEX_2)])
    service._stage_live_write.reset_mock()
    subscriber = service.subscribe()

    feed(service, [row(INDEX, price=price), row(INDEX_2, price=11.0), row(STOCK, price=price)])

    cache = dict(service.get_index_quotes().select("symbol", "last_price").iter_rows())
    assert cache == {INDEX: 10.0, INDEX_2: 11.0}
    assert writes(service)["index"][0]["symbol"].to_list() == [INDEX_2]
    assert "stock" not in writes(service)
    assert service.status()["quote_age_ms"] is None
    assert subscriber.pop()["quote_updated"] is True
    mod._persist_last_fetch.assert_not_called()


def test_invalid_frame_isolated_from_healthy_asset(service, caplog):
    broken = row(ETF)
    broken["last_price"] = {"bad": True}
    subscriber = service.subscribe()
    feed(service, [broken, row(STOCK), row(INDEX)])

    assert set(writes(service)) == {"stock", "index"}
    assert service.status()["etf_symbol_count"] == 0
    assert service.status()["quote_age_ms"] == 10_000
    assert subscriber.pop()["quote_updated"] is True
    assert "etf 行情解析失败" in caplog.text


def test_etf_with_empty_dimension_updates_only_its_clock_and_never_stock_final(service):
    service._repo.get_etf_instruments.return_value = pl.DataFrame()
    feed(service, [row(STOCK, lag=300), row(ETF), row(INDEX, price=None)],
         final_boundary_ms=stamp())

    assert service._last_final_confirmed is False
    assert service.status()["quote_age_ms"] is None
    assert service.status()["last_fetch_ms"] == stamp()
    assert set(writes(service)) == {"etf"}
    assert writes(service)["etf"][0]["symbol"].to_list() == [ETF]
    assert service.get_index_quotes().is_empty()


@pytest.mark.parametrize("lag", [300, None, -61])
def test_mixed_stock_final_merges_only_individually_confirmed_rows(service, lag):
    other = row(STOCK_2, lag=lag or 0)
    if lag is None:
        del other["timestamp"]
    subscriber = service.subscribe()
    result = feed(service, [row(STOCK, lag=5), other], final_boundary_ms=stamp())

    assert result is None and service._last_final_confirmed is False
    merged, merge = writes(service)["stock"]
    assert merge
    assert merged["symbol"].to_list() == [STOCK]
    assert merged["quote_ts"].to_list() == [stamp() - 5_000]
    assert subscriber.pop()["quote_updated"] is True


@pytest.mark.parametrize("partial", [set(), {"stock"}])
def test_stock_final_respects_known_partial_and_five_second_slack(service, partial):
    feed(service, [row(STOCK, lag=5), row(STOCK_2)], final_boundary_ms=stamp(), partial_assets=partial)

    assert service._last_final_confirmed is (not partial)
    assert writes(service)["stock"][0].height == 2
    assert writes(service)["stock"][1] is bool(partial)


def test_normal_publish_keeps_individual_timestamps_and_cold_start_clock(service):
    subscriber = service.subscribe()
    feed(service, [])
    assert subscriber.pop()["quote_updated"] is False
    assert service.status()["quote_age_ms"] is None
    assert service.status()["last_fetch_ms"] == stamp() - 60_000

    result = feed(service, [row(STOCK), row(STOCK_2, lag=300)])
    assert service.status()["quote_age_ms"] == 10_000
    freshness = QuoteFreshness(now=NOW, trading=True)
    states = {item["symbol"]: freshness.describe(item)["state"] for item in result[0].to_dicts()}
    assert states == {STOCK: "live", STOCK_2: "delayed"}


def test_no_stock_freshness_without_usable_stock_stamp(service):
    missing_stamp = row(STOCK)
    del missing_stamp["timestamp"]
    result = feed(service, [missing_stamp, row(STOCK_2, lag=300), row(ETF)])

    assert service.status()["quote_age_ms"] is None
    assert service.status()["last_fetch_ms"] == stamp()
    assert result[0].height == 2  # Preserve display of date-only prices.
    assert result[2]["symbol"].to_list() == [ETF]


def test_successful_empty_index_snapshot_and_failed_index_snapshot_are_distinct(service):
    feed(service, [row(INDEX)])
    sub = service.subscribe()
    feed(service, [row(STOCK)], replace_index_cache=False)
    assert service.get_index_quotes()["symbol"].to_list() == [INDEX]
    assert sub.pop()["quote_updated"] is True
    feed(service, [row(STOCK)], index_empty_confirmed=True)
    assert service.get_index_quotes().is_empty()
    assert sub.pop()["quote_updated"] is True
