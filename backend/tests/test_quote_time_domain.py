from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import polars as pl
import pytest

from app.api.intraday import index_quotes
from app.data_providers import custom
from app.market_time import CN_TZ
from app.repository import DataStore, KlineRepository
from app.services import preferences
from app.services import quote_service as mod

NOW = datetime(2026, 1, 5, 11, 30, tzinfo=CN_TZ)
STAMP = int(NOW.timestamp() * 1000)
DAY = NOW.date()
DAY_MS = 86_400_000
STOCK, HEALTHY, ETF = "600000.SH", "600036.SH", "510300.SH"
INDEX, INDEX_2 = "000001.SH", "399001.SZ"
TABLE = {"stock": "kline_daily", "etf": "kline_etf_daily", "index": "kline_index_daily"}


def row(symbol, lag=0, **fields):
    return {"symbol": symbol, "timestamp": STAMP - lag, "last_price": 10.0,
            "prev_close": 9.0, "open": 10.0, "high": 12.0, "low": 7.0,
            "volume": 100.0, "amount": 1000.0, **fields}


@pytest.fixture
def market(monkeypatch, tmp_path):
    tick = [0.0]
    now = [NOW]
    monkeypatch.setattr(mod, "cn_now", lambda: now[0])
    monkeypatch.setattr(mod, "cn_today", lambda: now[0].date())
    monkeypatch.setattr(mod.QuoteService, "realtime_mode", lambda self: "full_market")
    monkeypatch.setattr(preferences, "load", lambda: {})
    monkeypatch.setattr(preferences, "data_source_stamp", lambda: ())
    monkeypatch.setattr(preferences, "get_realtime_data_provider", lambda: "synthetic")
    monkeypatch.setattr("app.config.settings.data_dir", tmp_path)
    monkeypatch.setattr("app.services.watchlist.list_symbols", lambda: [])
    monkeypatch.setattr(mod, "_persist_last_fetch", Mock())
    monkeypatch.setattr(mod, "time", SimpleNamespace(time_ns=lambda: STAMP * 1_000_000,
                                                     perf_counter=lambda: 400.0 + tick[0],
                                                     monotonic=lambda: 400.0 + tick[0],
                                                     time=lambda: now[0].timestamp() + tick[0]))
    service = mod.QuoteService()
    repo = KlineRepository(DataStore(tmp_path))
    service.set_repo(repo)
    service._flush_live_enriched = Mock()
    service._evaluate_monitors = Mock()
    provider = SimpleNamespace(get_realtime=Mock(return_value=[]), get_realtime_indices=Mock(return_value=None),
                               get_realtime_symbols=Mock(return_value=[]))
    monkeypatch.setattr(custom, "provider_has_dataset", lambda *_: True)
    monkeypatch.setattr(custom, "get_provider", lambda *_: provider)
    return service, provider, repo, now, tick


def push(service, rows, *, final=False):
    return service._process_full_market_records(rows, t0=390, now_ts=390,
                                                final_boundary_ms=STAMP if final else None)


def stored(repo, asset, day=DAY):
    file = repo.store.data_dir / TABLE[asset] / f"date={day}" / "part.parquet"
    if not file.exists():
        return {}
    frame = pl.read_parquet(file)
    if "quote_ts" not in frame.columns:
        frame = frame.with_columns(pl.lit(None, dtype=pl.Int64).alias("quote_ts"))
    values = frame.select("symbol", "close", "quote_ts")
    assert values["symbol"].n_unique() == len(values)
    return {symbol: (price, stamp) for symbol, price, stamp in values.iter_rows()}


def tickflow(monkeypatch, bulk, batch):
    monkeypatch.setattr(preferences, "get_realtime_data_provider", lambda: "tickflow")
    monkeypatch.setattr(preferences, "get_realtime_pull_stock", lambda: True)
    monkeypatch.setattr(preferences, "get_realtime_pull_etf", lambda: False)
    quotes = SimpleNamespace(get_by_universes=bulk, get=batch)
    monkeypatch.setattr("app.tickflow.client.get_paid_realtime_client", lambda: SimpleNamespace(quotes=quotes))


@pytest.mark.parametrize("huge", [2**64 - 1, 10**20])
@pytest.mark.parametrize("symbol,asset", [(STOCK, "stock"), (ETF, "etf")])
def test_huge_timestamp_cannot_overwrite_archived_quote_or_block_recovery(market, symbol, asset, huge):
    service, _, repo, _, _ = market
    push(service, [row(symbol, 10_000, last_price=9.0)])
    service._flush_pending_to_disk(force=True)
    push(service, [row(symbol, timestamp=huge, last_price=7.0), row(HEALTHY)])
    service._flush_pending_to_disk(force=True)

    assert stored(repo, asset)[symbol] == (9.0, STAMP - 10_000)
    assert service._quote_stamps[asset][symbol] == STAMP - 10_000
    push(service, [row(symbol, last_price=12.0), row(HEALTHY)], final=True)
    assert service._last_final_confirmed
    assert stored(repo, asset)[symbol] == (12.0, STAMP)


@pytest.mark.parametrize("protocol", ["plugin", "tickflow"])
@pytest.mark.parametrize("field", [20260105113000000000, 2**64 - 1, 2**63 - 1])
def test_wire_error_cannot_poison_persisted_stamp_or_later_healthy_cycle(market, monkeypatch, protocol, field):
    service, provider, repo, _, tick = market
    seq = [[row(STOCK, 10_000, last_price=9.0)],
           [row(STOCK, timestamp=field, last_price=7.0), row(HEALTHY)],
           [row(STOCK, last_price=12.0), row(HEALTHY)]]
    if protocol == "tickflow":
        tickflow(monkeypatch, Mock(side_effect=seq), Mock(return_value=None))
    else:
        provider.get_realtime.side_effect = seq

    for offset in (0, 5):
        tick[0] = offset
        assert service._fetch_quotes()
        assert stored(repo, "stock")[STOCK] == (9.0, STAMP - 10_000)
        assert service._quote_stamps["stock"][STOCK] == STAMP - 10_000
    tick[0] = 10
    assert service._fetch_quotes(final=True, final_boundary_ms=STAMP)
    assert service._last_final_confirmed
    assert stored(repo, "stock")[STOCK] == (12.0, STAMP)


@pytest.mark.parametrize("bad", [STAMP + 60_001, float("inf"), float("nan"), "invalid", STAMP + 0.5, True])
def test_invalid_stamp_does_not_beat_valid_same_code_in_cold_batch(market, bad):
    service, _, repo, _, _ = market
    push(service, [row(STOCK, last_price=12.0), row(STOCK, timestamp=bad, last_price=7.0)], final=True)
    assert service._last_final_confirmed
    assert stored(repo, "stock") == {STOCK: (12.0, STAMP)}
    assert service._quote_stamps["stock"] == {STOCK: STAMP}


@pytest.mark.parametrize("asset,symbol", [("stock", STOCK), ("etf", ETF), ("index", INDEX)])
def test_cold_restart_keeps_archived_clock_when_bad_input_arrives_first(market, asset, symbol):
    prior, _, repo, _, tick = market
    push(prior, [row(symbol, 10_000, last_price=9.0)])
    prior._flush_pending_to_disk(force=True)
    service = mod.QuoteService()
    service.set_repo(repo)
    service._flush_live_enriched = Mock()
    service._evaluate_monitors = Mock()
    sub = service.subscribe()
    tick[0] = 5
    push(service, [row(symbol, timestamp=str(2**64 - 1), last_price=7.0)])
    service._flush_pending_to_disk(force=True)
    assert stored(repo, asset)[symbol] == (9.0, STAMP - 10_000)
    assert service._quote_stamps[asset][symbol] == STAMP - 10_000
    assert service._fetch_time == 0 and service._fetched_at == 0
    assert not sub.pop()["quote_updated"]
    push(service, [row(symbol, last_price=12.0)])
    service._flush_pending_to_disk(force=True)
    assert stored(repo, asset)[symbol] == (12.0, STAMP)
    assert service._quote_stamps[asset][symbol] == STAMP
    assert sub.pop()["quote_updated"]


@pytest.mark.parametrize("first", ["fail", "fresh", "empty"])
def test_next_day_index_cache_and_api_do_not_merge_yesterday(market, first):
    service, provider, repo, now, tick = market
    push(service, [row(INDEX), row(INDEX_2)])
    service._flush_pending_to_disk(force=True)
    repo.refresh_index_views()
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(quote_service=service, repo=repo)))
    assert index_quotes(request, None)["source"] == "realtime"

    now[0] = NOW + timedelta(days=1)
    assert service.get_index_quotes().is_empty()
    assert service.status()["index_symbol_count"] == 0
    before = index_quotes(request, None)
    assert before["source"] == "index_daily"
    assert {(item["symbol"], item["date"], item["source"]) for item in before["rows"]} == {
        (INDEX, str(DAY), "index_daily"), (INDEX_2, str(DAY), "index_daily"),
    }

    fresh = [row(INDEX, timestamp=STAMP + DAY_MS)]
    provider.get_realtime.return_value = [row(STOCK, timestamp=STAMP + DAY_MS)]
    provider.get_realtime_indices.return_value = {"fail": None, "fresh": fresh, "empty": []}[first]
    assert service._fetch_quotes()
    initial = index_quotes(request, None)
    assert initial["source"] == ("realtime" if first == "fresh" else "index_daily")
    tick[0] = 6
    provider.get_realtime_indices.return_value = fresh
    service._fetch_quotes()
    response = index_quotes(request, None)
    assert response["source"] == "realtime"
    assert [(r["symbol"], r["timestamp"]) for r in response["rows"]] == [(INDEX, STAMP + DAY_MS)]
    assert index_quotes(request, INDEX_2)["source"] == "index_daily"
    assert stored(repo, "index", NOW.date())[INDEX_2] == (10.0, STAMP)


@pytest.mark.parametrize("source", ["plugin", "tickflow"])
@pytest.mark.parametrize("response", [False, {}, "", None, [], ()])
def test_only_explicit_empty_list_clears_index_but_healthy_stock_advances(market, monkeypatch, source, response):
    service, provider, repo, _, _ = market
    if source == "plugin":
        provider.get_realtime.return_value = [row(HEALTHY)]
        provider.get_realtime_indices.return_value = response
    else:
        tickflow(monkeypatch, Mock(return_value=[row(HEALTHY)]), Mock(return_value=response))
    push(service, [row(INDEX)])

    assert service._fetch_quotes()
    assert service.get_index_quotes().is_empty() is (isinstance(response, list) and not response)
    assert stored(repo, "stock") == {HEALTHY: (10.0, STAMP)}
    assert stored(repo, "index") == {INDEX: (10.0, STAMP)}


def test_cross_round_processing_clock_only_advances_on_valid_new_quote(market):
    service, provider, _, _, tick = market
    sub = service.subscribe()
    for offset, age in ((0, 10_000), (1, 10_000), (5, 10_000), (10, 10_001), (15, 1000)):
        tick[0] = offset
        provider.get_realtime.return_value = [row(STOCK, age, last_price=10.0 + offset / 10)]
        service._fetch_quotes()
        assert service._fetch_time == (415.0 if offset == 15 else 400.0)
        assert service._fetched_at == STAMP + (15_000 if offset == 15 else 0)
        assert sub.pop()["quote_updated"] is (offset in (0, 5, 15))
    assert mod._persist_last_fetch.call_count == 2 and provider.get_realtime.call_count == 4


def test_missing_stamp_is_accepted_as_unknown_but_not_as_fresh(market):
    service, provider, repo, _, _ = market
    unclocked = row(STOCK)
    del unclocked["timestamp"]
    provider.get_realtime.return_value = [unclocked]
    assert not service._fetch_quotes()
    assert service._fetch_time == 0 and service._fetched_at == 0
    assert stored(repo, "stock") == {STOCK: (10.0, None)}
    assert service._quote_stamps["stock"] == {STOCK: None}


def test_late_night_tolerance_cannot_publish_next_calendar_day(market):
    service, _, repo, now, _ = market
    now[0] = NOW.replace(hour=23, minute=59, second=55)
    today = int(now[0].timestamp() * 1000)
    push(service, [row(STOCK, timestamp=today), row(STOCK, timestamp=today + 10_000, last_price=7.0)])
    service._flush_pending_to_disk(force=True)
    assert stored(repo, "stock") == {STOCK: (10.0, today)}
    assert service._quote_stamps["stock"] == {STOCK: today}


@pytest.mark.parametrize("saved_stamp", [None, STAMP + 61_000, 2**64 - 1])
def test_valid_snapshot_can_replace_legacy_archived_unknown_or_invalid_clock(market, saved_stamp):
    service, _, repo, _, _ = market
    repo.append_daily(pl.DataFrame({
        "symbol": [STOCK], "date": [DAY], "quote_ts": [saved_stamp],
        "close": [7.0], "open": [7.0], "high": [7.0], "low": [7.0],
        "volume": [100.0], "amount": [700.0],
    }))
    push(service, [row(STOCK, last_price=12.0)], final=True)
    assert service._last_final_confirmed
    assert stored(repo, "stock") == {STOCK: (12.0, STAMP)}
    assert service._quote_stamps["stock"] == {STOCK: STAMP}
