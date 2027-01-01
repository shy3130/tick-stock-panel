from datetime import datetime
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
STOCK, HEALTHY, ETF = "600000.SH", "600036.SH", "510300.SH"
INDEX, BENCHMARK, REQUESTED_INDEX, WRONG = "000001.SH", "399107.SZ", "000985.SH", "600011.SH"
TABLE = {"stock": "kline_daily", "etf": "kline_etf_daily", "index": "kline_index_daily"}


def row(symbol, lag=0, **fields):
    return {"symbol": symbol, "timestamp": STAMP - lag, "last_price": 10.0,
            "prev_close": 9.0, "open": 10.0, "high": 12.0, "low": 7.0,
            "volume": 100.0, "amount": 1000.0, **fields}


@pytest.fixture
def market(monkeypatch, tmp_path):
    tick = [0.0]
    monkeypatch.setattr(mod, "cn_now", lambda: NOW)
    monkeypatch.setattr(mod, "cn_today", NOW.date)
    monkeypatch.setattr(preferences, "load", lambda: {})
    monkeypatch.setattr(preferences, "data_source_stamp", lambda: ())
    monkeypatch.setattr(preferences, "get_realtime_data_provider", lambda: "synthetic")
    monkeypatch.setattr("app.config.settings.data_dir", tmp_path)
    monkeypatch.setattr("app.services.watchlist.list_symbols", lambda: [])
    monkeypatch.setattr(mod, "_persist_last_fetch", Mock())
    monkeypatch.setattr(mod, "time", SimpleNamespace(time_ns=lambda: STAMP * 1_000_000,
                                                     perf_counter=lambda: 400.0 + tick[0],
                                                     monotonic=lambda: 400.0 + tick[0],
                                                     time=lambda: NOW.timestamp() + tick[0]))
    service = mod.QuoteService()
    repo = KlineRepository(DataStore(tmp_path))
    service.set_repo(repo)
    service._flush_live_enriched = Mock()
    service._evaluate_monitors = Mock()
    provider = SimpleNamespace(get_realtime=Mock(return_value=[]), get_realtime_indices=Mock(return_value=None),
                               get_realtime_symbols=Mock(return_value=[]))
    monkeypatch.setattr(custom, "provider_has_dataset", lambda *_: True)
    monkeypatch.setattr(custom, "get_provider", lambda *_: provider)
    return service, provider, repo, tick


def push(service, rows, *, final=False):
    return service._process_full_market_records(rows, t0=390, now_ts=390,
                                                final_boundary_ms=STAMP if final else None)


def stored(repo, asset):
    file = repo.store.data_dir / TABLE[asset] / f"date={NOW.date()}" / "part.parquet"
    if not file.exists():
        return {}
    values = pl.read_parquet(file).select("symbol", "close", "quote_ts")
    assert values["symbol"].n_unique() == len(values)
    return {symbol: (price, stamp) for symbol, price, stamp in values.iter_rows()}


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("bad,good", [
    ({"last_price": True}, {"last_price": 1.0}),
    ({"volume": True}, {"volume": 1.0}),
    ({"volume": False, "amount": False}, {"volume": 0.0, "amount": 0.0}),
])
def test_duplicate_clean_start_invalid_group_is_quarantined_in_either_order(market, bad, good, reverse):
    service, provider, repo, _ = market
    pair = [row(STOCK, **bad), row(STOCK, **good)]
    provider.get_realtime.return_value = (pair[::-1] if reverse else pair) + [row(HEALTHY)]

    assert service._fetch_quotes(final=True, final_boundary_ms=STAMP)
    assert not service._last_final_confirmed
    assert not service._pending_live_writes
    assert stored(repo, "stock") == {HEALTHY: (10.0, STAMP)}
    assert set(service._prev_stock_volume) == {HEALTHY}


@pytest.mark.parametrize("reverse", [False, True])
def test_valid_numeric_forms_dedupe_and_true_zero_stays_distinct_from_unknown(market, reverse):
    service, provider, repo, _ = market
    traded = [row(HEALTHY), row(HEALTHY, last_price="10.0", volume="100", timestamp=str(STAMP))]
    no_trade = [row(STOCK, volume=0.0, amount=0.0), row(STOCK, volume="0", amount="0.0")]
    rows = traded + no_trade
    provider.get_realtime.return_value = rows[::-1] if reverse else rows

    assert service._fetch_quotes(final=True, final_boundary_ms=STAMP)
    assert service._last_final_confirmed
    assert stored(repo, "stock") == {HEALTHY: (10.0, STAMP)}
    assert STOCK not in service._prev_stock_volume


@pytest.mark.parametrize("volume,amount", [(None, 200.0), (0.0, None), (0.0, 10.0), (None, None), (0.0, 0.0)])
def test_rejected_final_stock_never_refreshes_clocks_even_on_replay(market, volume, amount):
    service, provider, repo, tick = market
    provider.get_realtime.return_value = [row(STOCK, volume=volume, amount=amount)]
    subscriber = service.subscribe()
    before = service._fetch_time, service._fetched_at
    for offset in (0.0, 5.0):
        tick[0] = offset
        assert not service._fetch_quotes(final=True, final_boundary_ms=STAMP)
        assert not service._last_final_confirmed and service._symbol_count == 0
        assert (service._fetch_time, service._fetched_at) == before
        assert not stored(repo, "stock")
        assert subscriber.pop()["quote_updated"]  # Retain the existing failed-final notification.
    mod._persist_last_fetch.assert_not_called()
    service._evaluate_monitors.assert_not_called()
    assert provider.get_realtime.call_count == 2


def test_healthy_etf_and_index_do_not_refresh_rejected_stock_clock(market):
    service, provider, repo, _ = market
    provider.get_realtime.return_value = [row(STOCK, amount=None, volume=None), row(ETF)]
    provider.get_realtime_indices.return_value = [row(INDEX)]
    assert service._fetch_quotes(final=True, final_boundary_ms=STAMP)
    assert service._symbol_count == 0 and service._fetch_time == 0
    assert not service._last_final_confirmed
    assert service._fetched_at == STAMP
    assert not stored(repo, "stock")
    assert stored(repo, "etf") == {ETF: (10.0, STAMP)}
    assert stored(repo, "index") == {INDEX: (10.0, STAMP)}
    mod._persist_last_fetch.assert_called_once_with(STAMP)


def test_unrequested_archived_stock_is_preserved_without_inventing_scope(market):
    service, provider, repo, _ = market
    push(service, [row(STOCK, 300_000, last_price=9.0)])
    service._flush_pending_to_disk(force=True)
    provider.get_realtime.return_value = [row(HEALTHY)]
    assert service._fetch_quotes(final=True, final_boundary_ms=STAMP)
    assert service._last_final_confirmed
    assert stored(repo, "stock") == {STOCK: (9.0, STAMP - 300_000), HEALTHY: (10.0, STAMP)}


@pytest.mark.parametrize("known", [False, True])
@pytest.mark.parametrize("symbol", [INDEX, BENCHMARK])
def test_lease_uses_same_index_classification_with_or_without_index_table(market, known, symbol):
    service, provider, repo, _ = market
    if known:
        repo.save_index_instruments(pl.DataFrame({"symbol": [symbol], "name": ["Index"]}))
    service.subscribe_quotes("synthetic-lease", [symbol])
    provider.get_realtime.return_value = [row(HEALTHY)]
    provider.get_realtime_indices.return_value = [row(symbol)]

    assert service._wanted_quotes() == {"stock": set(), "etf": set(), "index": {symbol}}
    assert service._fetch_quotes(final=True, final_boundary_ms=STAMP)
    assert service._last_final_confirmed
    assert stored(repo, "stock") == {HEALTHY: (10.0, STAMP)}
    assert stored(repo, "index") == {symbol: (10.0, STAMP)}
    provider.get_realtime_symbols.assert_not_called()
    assert symbol in provider.get_realtime_indices.call_args.args[0]


def test_explicit_index_demand_is_not_reclassified_on_publication(market):
    service, provider, repo, _ = market
    service._wanted_quotes = lambda: {"stock": set(), "etf": set(), "index": {REQUESTED_INDEX}}
    provider.get_realtime.return_value = [row(HEALTHY)]
    provider.get_realtime_indices.return_value = [row(REQUESTED_INDEX)]
    assert service._fetch_quotes(final=True, final_boundary_ms=STAMP)
    assert service._last_final_confirmed
    assert stored(repo, "stock") == {HEALTHY: (10.0, STAMP)}
    assert stored(repo, "index") == {REQUESTED_INDEX: (10.0, STAMP)}


def tickflow(monkeypatch, bulk, batch):
    monkeypatch.setattr(preferences, "get_realtime_data_provider", lambda: "tickflow")
    monkeypatch.setattr(preferences, "get_realtime_pull_stock", lambda: True)
    monkeypatch.setattr(preferences, "get_realtime_pull_etf", lambda: False)
    quotes = SimpleNamespace(get_by_universes=Mock(return_value=bulk), get=batch)
    monkeypatch.setattr("app.tickflow.client.get_paid_realtime_client", lambda: SimpleNamespace(quotes=quotes))


@pytest.mark.parametrize("outcome", ["wrong", "empty", "unknown", "failed"])
@pytest.mark.parametrize("healthy", [False, True])
def test_tickflow_distinguishes_wrong_index_only_from_explicit_empty(market, monkeypatch, outcome, healthy):
    service, _, repo, _ = market
    response = {"wrong": [row(WRONG)], "empty": [], "unknown": None, "failed": None}[outcome]
    batch = Mock(return_value=response)
    if outcome == "failed":
        batch.side_effect = TimeoutError("synthetic")
    tickflow(monkeypatch, [row(HEALTHY)] if healthy else [], batch)
    push(service, [row(INDEX)])
    service._flush_pending_to_disk(force=True)
    subscription = service.subscribe()

    assert service._fetch_quotes() is healthy
    assert service.get_index_quotes().is_empty() is (outcome == "empty")
    assert subscription.pop()["quote_updated"] is (healthy or outcome == "empty")
    assert stored(repo, "stock") == ({HEALTHY: (10.0, STAMP)} if healthy else {})
    assert stored(repo, "index") == {INDEX: (10.0, STAMP)}


@pytest.mark.parametrize("bad", [None, {"symbol": []}, "unexpected"])
@pytest.mark.parametrize("source", ["plugin", "tickflow"])
def test_malformed_main_row_does_not_block_healthy_assets(market, monkeypatch, bad, source):
    service, provider, repo, _ = market
    bulk = [row(HEALTHY), row(ETF), bad]
    if source == "plugin":
        provider.get_realtime.return_value = bulk
        provider.get_realtime_indices.return_value = [row(INDEX)]
    else:
        tickflow(monkeypatch, bulk, Mock(return_value=[row(INDEX)]))
    assert service._fetch_quotes(final=True, final_boundary_ms=STAMP)
    assert service._last_final_confirmed
    assert stored(repo, "stock") == {HEALTHY: (10.0, STAMP)}
    assert stored(repo, "etf") == {ETF: (10.0, STAMP)}
    assert stored(repo, "index") == {INDEX: (10.0, STAMP)}
