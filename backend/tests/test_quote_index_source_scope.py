import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import polars as pl
import pytest

from app.api.intraday import index_quotes
from app.data_providers import custom
from app.data_providers.custom.managed import ManagedProvider
from app.market_time import CN_TZ
from app.repository import DataStore, KlineRepository
from app.services import preferences
from app.services import quote_service as mod
from app.services.preferences import data_source_stamp

NOW = datetime(2026, 1, 5, 11, 30, tzinfo=CN_TZ)
STAMP = int(NOW.timestamp() * 1000)
DAY = NOW.date()
INDEX, INDEX_2, STOCK, OTHER, ETF = "000001.SH", "399001.SZ", "600000.SH", "600036.SH", "510300.SH"


def row(symbol, price=10.0, stamp=STAMP):
    return {"symbol": symbol, "timestamp": stamp, "last_price": price,
            "prev_close": 9.0, "open": 10.0, "high": 12.0, "low": 7.0,
            "volume": 100.0, "amount": 1000.0}


def plugin(stocks, indices=None):
    item = SimpleNamespace(get_realtime=Mock(return_value=stocks), close=Mock())
    if indices != "absent":
        item.get_realtime_indices = Mock(return_value=indices)
    return item


@pytest.fixture
def market(monkeypatch, tmp_path):
    active, prefs_version, now, tick = ["a"], [0], [NOW], [0]
    a = plugin([row(STOCK)], [row(INDEX, 9.0), row(INDEX_2, 9.0)])
    b = plugin([row(OTHER, stamp=STAMP + 5000)], [row(INDEX, 12.0, STAMP + 5000)])
    providers = {"a": a, "b": b}
    monkeypatch.setattr(preferences, "load", lambda: {})
    monkeypatch.setattr(preferences, "get_realtime_data_provider", lambda: active[0])
    monkeypatch.setattr(preferences, "data_source_stamp", lambda: (prefs_version[0],))
    monkeypatch.setattr(mod, "cn_now", lambda: now[0])
    monkeypatch.setattr(mod, "cn_today", lambda: now[0].date())
    monkeypatch.setattr(mod.QuoteService, "realtime_mode", lambda self: "full_market")
    monkeypatch.setattr("app.services.watchlist.list_symbols", lambda: [])
    monkeypatch.setattr("app.config.settings.data_dir", tmp_path)
    monkeypatch.setattr(mod, "_persist_last_fetch", Mock())
    monkeypatch.setattr(mod, "time", SimpleNamespace(
        time_ns=lambda: STAMP * 1_000_000, perf_counter=lambda: 400.0 + tick[0],
        monotonic=lambda: 400.0 + tick[0], time=lambda: (now[0] + timedelta(seconds=tick[0])).timestamp(),
    ))
    monkeypatch.setattr(custom, "provider_has_dataset", lambda *_: True)
    monkeypatch.setattr(custom, "get_provider", providers.__getitem__)
    service = mod.QuoteService()
    repo = KlineRepository(DataStore(tmp_path))
    service.set_repo(repo)
    service._flush_live_enriched = Mock()
    service._evaluate_monitors = Mock()
    return SimpleNamespace(service=service, repo=repo, active=active, prefs_version=prefs_version,
                           now=now, tick=tick, providers=providers, a=a, b=b)


def api(market, symbols=None, *, with_daily=False):
    state = SimpleNamespace(quote_service=market.service)
    if with_daily:
        state.repo = market.repo
    return index_quotes(SimpleNamespace(app=SimpleNamespace(state=state)), symbols)


def shown(market):
    return [(item["symbol"], item["last_price"]) for item in api(market)["rows"]]


def disk(market, asset="index", day=DAY):
    folder = {"index": "kline_index_daily", "stock": "kline_daily"}[asset]
    path = market.repo.store.data_dir / folder / f"date={day}" / "part.parquet"
    data = pl.read_parquet(path).select("symbol", "close", "quote_ts").rows()
    return {symbol: (price, stamp) for symbol, price, stamp in data}


@pytest.mark.parametrize("outcome", ["absent", "none", "empty", "partial"])
def test_new_route_never_reuses_old_index_rows_or_counts(market, outcome):
    s = market.service
    s._fetch_quotes()
    market.repo.refresh_index_views()
    assert s.status()["index_symbol_count"] == 2 and shown(market) == [(INDEX, 9.0), (INDEX_2, 9.0)]

    market.active[0] = "b"  # Keep the generic prefs stamp constant to exercise the source itself.
    assert s.get_index_quotes().is_empty()
    assert s.status()["index_symbol_count"] == 0
    fallback = api(market, INDEX_2, with_daily=True)
    assert fallback["source"] == "index_daily"
    assert [(item["symbol"], item["last_price"]) for item in fallback["rows"]] == [(INDEX_2, 9.0)]
    if outcome == "absent":
        del market.b.get_realtime_indices
    elif outcome in {"none", "empty"}:
        market.b.get_realtime_indices.return_value = None if outcome == "none" else []
    market.tick[0] = 1  # Within the old route's short fetch dedupe window.
    s._fetch_quotes()
    market.b.get_realtime.assert_called_once()
    assert shown(market) == ([(INDEX, 12.0)] if outcome == "partial" else [])
    assert s.status()["index_symbol_count"] == (1 if outcome == "partial" else 0)
    assert disk(market)[INDEX_2] == (9.0, STAMP)


def test_same_route_soft_failure_retains_rows_without_inheriting_generic_config_stamp(market):
    s = market.service
    s._fetch_quotes()
    market.prefs_version[0] += 1
    market.tick[0] = 5
    market.a.get_realtime_indices.return_value = None
    s._fetch_quotes()
    assert shown(market) == [(INDEX, 9.0), (INDEX_2, 9.0)]
    assert s.status()["index_symbol_count"] == 2


def test_live_watermark_is_per_source_and_archive_still_does_not_regress(market):
    s = market.service
    s._fetch_quotes()
    market.active[0] = "b"
    market.tick[0] = 5
    market.b.get_realtime_indices.return_value = [row(INDEX, 12.0, STAMP - 1000)]
    s._fetch_quotes()
    assert shown(market) == [(INDEX, 12.0)]
    assert disk(market)[INDEX] == (9.0, STAMP)
    assert disk(market)[INDEX_2] == (9.0, STAMP)

    market.tick[0] = 10
    market.b.get_realtime_indices.return_value = [row(INDEX, 7.0, STAMP - 1001)]
    s._fetch_quotes()
    assert shown(market) == [(INDEX, 12.0)]
    market.active[0] = "a"
    market.tick[0] = 15
    market.a.get_realtime_indices.return_value = [row(INDEX, 8.0, STAMP - 1)]
    s._fetch_quotes()
    assert shown(market) == []
    assert disk(market)[INDEX] == (9.0, STAMP)


def test_cross_source_and_day_scope_are_both_required(market):
    s = market.service
    s._fetch_quotes()
    market.active[0] = "b"
    market.tick[0] = 5
    s._fetch_quotes()
    assert shown(market) == [(INDEX, 12.0)]
    market.now[0] += timedelta(days=1)
    market.tick[0] = 6
    assert shown(market) == []
    assert s.status()["index_symbol_count"] == 0
    new_stamp = STAMP + 86_400_000
    market.b.get_realtime_indices.return_value = [row(INDEX_2, 14.0, new_stamp)]
    s._fetch_quotes()
    assert shown(market) == [(INDEX_2, 14.0)]
    assert disk(market, day=market.now[0].date()) == {INDEX_2: (14.0, new_stamp)}


def test_inflight_switch_without_prefs_stamp_change_discards_old_round(market):
    s = market.service
    s._fetch_quotes()
    market.tick[0] = 5

    def switch(_symbols):
        market.active[0] = "b"
        return [row(INDEX, 13.0, STAMP + 5000)]

    market.a.get_realtime.return_value = [row(OTHER, stamp=STAMP + 5000)]
    market.a.get_realtime_indices.side_effect = switch
    assert not s._fetch_quotes()
    assert shown(market) == []
    assert disk(market) == {INDEX: (9.0, STAMP), INDEX_2: (9.0, STAMP)}
    assert disk(market, "stock") == {STOCK: (10.0, STAMP)}


def test_same_name_managed_adapter_replacement_is_new_source(market):
    s = market.service
    wrapper = ManagedProvider(market.a)
    market.providers["a"] = wrapper
    s._fetch_quotes()
    assert shown(market) == [(INDEX, 9.0), (INDEX_2, 9.0)]
    wrapper.replace(market.b)
    market.tick[0] = 1
    assert shown(market) == []
    assert s.status()["index_symbol_count"] == 0
    market.b.get_realtime_indices.return_value = [row(INDEX, 12.0, STAMP - 1)]
    s._fetch_quotes()
    assert shown(market) == [(INDEX, 12.0)]
    assert disk(market)[INDEX] == (9.0, STAMP)


def test_same_name_adapter_replaced_mid_round_never_tags_mixed_rows_as_new(market):
    s = market.service
    wrapper = ManagedProvider(market.a)
    market.providers["a"] = wrapper
    s._fetch_quotes()
    market.tick[0] = 5

    def swap():
        wrapper.replace(market.b)
        return [row(OTHER, stamp=STAMP + 5000)]

    market.a.get_realtime.side_effect = swap
    assert not s._fetch_quotes()
    assert shown(market) == []
    assert disk(market) == {INDEX: (9.0, STAMP), INDEX_2: (9.0, STAMP)}
    assert disk(market, "stock") == {STOCK: (10.0, STAMP)}


def test_paid_client_reset_hides_index_without_constructing_client_on_read(market, monkeypatch):
    from app.tickflow import client

    s = market.service
    market.active[0] = "tickflow"
    monkeypatch.setattr(client, "_paid_realtime_identity", object())
    monkeypatch.setattr(preferences, "get_realtime_pull_stock", lambda: True)
    monkeypatch.setattr(preferences, "get_realtime_pull_etf", lambda: False)
    quotes = SimpleNamespace(get_by_universes=Mock(return_value=[row(STOCK)]),
                             get=Mock(return_value=[row(INDEX)]))
    get_paid = Mock(return_value=SimpleNamespace(quotes=quotes))
    monkeypatch.setattr(client, "get_paid_realtime_client", get_paid)
    s._fetch_quotes()
    client.reset_clients()
    assert shown(market) == []
    assert s.status()["index_symbol_count"] == 0
    get_paid.assert_called_once()
    market.tick[0] = 1
    quotes.get.return_value = [row(INDEX_2)]
    s._fetch_quotes()
    assert shown(market) == [(INDEX_2, 10.0)]
    assert get_paid.call_count == 2


def test_zero_price_is_quarantined_at_publication_without_losing_healthy_index(market):
    s = market.service
    s._fetch_quotes()
    market.tick[0] = 5
    market.a.get_realtime.return_value = [row(OTHER, stamp=STAMP + 5000), row(ETF, stamp=STAMP + 5000)]
    market.a.get_realtime_indices.return_value = [
        row(INDEX, 0.0, STAMP + 5000), row(INDEX_2, 12.0, STAMP + 5000),
    ]
    assert s._fetch_quotes()
    assert dict(shown(market)) == {INDEX: 9.0, INDEX_2: 12.0}
    assert disk(market) == {INDEX: (9.0, STAMP), INDEX_2: (12.0, STAMP + 5000)}
    assert s.status()["index_symbol_count"] == 2


@pytest.mark.parametrize("pause", ["request", "processing"])
@pytest.mark.parametrize("change", ["switch", "reload", "none"])
def test_final_publication_race(market, monkeypatch, pause, change):
    service = market.service
    wrapper = market.providers["a"] = ManagedProvider(market.a)
    monkeypatch.setattr(service, "_wanted_quotes", lambda: dict(stock=set(), etf=set(), index=set()))
    entered, resume = threading.Event(), threading.Event()
    original = market.repo.get_index_symbol_set

    def block():
        entered.set()
        assert resume.wait(5)
        return original() if pause == "processing" else market.a.get_realtime.return_value

    if pause == "request":
        market.a.get_realtime.side_effect = block
    else:
        monkeypatch.setattr(market.repo, "get_index_symbol_set", block)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(service._fetch_quotes, final=True, final_boundary_ms=STAMP)
        try:
            assert entered.wait(5)
            market.a.get_realtime.assert_called_once()
            if change == "switch":
                market.active[0] = "b"
                market.prefs_version[0] += 1
            elif change == "reload":
                wrapper.replace(market.b)
        finally:
            resume.set()
        updated = future.result(timeout=5)

    path = market.repo.store.data_dir / "kline_daily" / f"date={DAY}" / "part.parquet"
    outcome = (updated, service._last_final_confirmed, disk(market, "stock") if path.exists() else {},
               service._evaluate_monitors.call_count, service._fetched_at, service._fetch_time)
    if change == "none":
        assert outcome == (True, True, {STOCK: (10.0, STAMP)}, 1, STAMP, 400.0)
        return

    assert outcome == (False, None, {}, 0, 0, 0)
    assert not service._pending_live_writes and not service._quote_stamps
    assert service._index_quote_scope is None and service._quote_revision == 0
    service._flush_live_enriched.assert_not_called()
    mod._persist_last_fetch.assert_not_called()
    assert service._fetch_quotes(final=True, final_boundary_ms=STAMP)
    assert service._last_final_confirmed is True
    assert disk(market, "stock") == {OTHER: (10.0, STAMP + 5000)}
    service._evaluate_monitors.assert_called_once()


@pytest.mark.parametrize("change", ["preferences", "reload"])
def test_switch_waits_for_quote_commit(market, monkeypatch, change):
    service = market.service
    wrapper = market.providers["a"] = ManagedProvider(market.a)
    stage = service._stage_live_write
    committing, attempted, switched = threading.Event(), threading.Event(), threading.Event()

    def switch():
        assert committing.wait(5)
        attempted.set()
        if change == "preferences":
            preferences.save({"realtime_data_provider": "b"})
        else:
            wrapper.replace(market.b)
        switched.set()

    def stage_during_switch(*args, **kwargs):
        committing.set()
        assert attempted.wait(5)
        assert not switched.wait(0.1)
        stage(*args, **kwargs)

    monkeypatch.setattr(service, "_stage_live_write", stage_during_switch)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(switch)
        assert service._fetch_quotes(final=True, final_boundary_ms=STAMP)
        future.result(timeout=5)
    assert switched.is_set()
    assert disk(market, "stock") == {STOCK: (10.0, STAMP)}
    service._evaluate_monitors.assert_called_once()


@pytest.mark.parametrize("empty", [False, True])
def test_config_change_during_processing_preserves_published_state(market, monkeypatch, empty):
    service = market.service
    assert service._fetch_quotes()
    previous = service.stream_versions()
    service._evaluate_monitors.reset_mock()
    market.tick[0] += 5
    if empty:
        market.a.get_realtime.return_value = []
        market.a.get_realtime_indices.return_value = []
    else:
        market.a.get_realtime.return_value = [row(STOCK, 11.0, STAMP + 5000)]
    monkeypatch.setattr(service, "_wanted_quotes", lambda: dict(stock={STOCK}, etf=set(), index=set()))
    original = market.repo.get_index_symbol_set

    def change_version():
        market.prefs_version[0] += 1
        return original()

    monkeypatch.setattr(market.repo, "get_index_symbol_set", change_version)
    assert not service._fetch_quotes(final=True, final_boundary_ms=STAMP)
    assert service._last_final_confirmed is None
    assert service._fetched_at == STAMP and service._fetch_time == 400
    assert service.stream_versions() == previous
    assert shown(market) == [(INDEX, 9.0), (INDEX_2, 9.0)]
    assert disk(market, "stock") == {STOCK: (10.0, STAMP)}
    service._evaluate_monitors.assert_not_called()


def test_paid_client_construction_across_endpoint_switch_retries_new_source(market, monkeypatch):
    from app import secrets_store
    from app.api.settings import SwitchEndpointIn, switch_endpoint
    from app.tickflow import client

    service = market.service
    market.active[0] = "tickflow"
    monkeypatch.setattr(preferences, "data_source_stamp", data_source_stamp)
    monkeypatch.setattr(preferences, "get_realtime_pull_stock", lambda: True)
    monkeypatch.setattr(service, "_wanted_quotes", lambda: dict(stock=set(), etf=set(), index=set()))
    monkeypatch.setattr(client, "current_mode", lambda: "api_key")
    monkeypatch.setattr(client, "_should_use_free_server", lambda: False)
    monkeypatch.setattr(secrets_store, "get_tickflow_key", lambda: "synthetic")
    for name in ("_sync_client", "_single_attempt_client", "_async_client", "_paid_realtime_client"):
        monkeypatch.setattr(client, name, None)
    monkeypatch.setattr(client, "_paid_realtime_identity", object())
    a, b = "https://a.invalid", "https://b.invalid"
    secrets_store.save({"tickflow_base_url": a})
    started, resume = threading.Event(), threading.Event()
    clients = {}

    def sdk(*, api_key, base_url):
        if base_url == a:
            started.set()
            assert resume.wait(5)
        quotes = SimpleNamespace(get_by_universes=Mock(return_value=[row(STOCK if base_url == a else OTHER)]),
                                 get=Mock(return_value=[]))
        clients[base_url] = SimpleNamespace(quotes=quotes, close=Mock())
        return clients[base_url]

    monkeypatch.setattr(client, "TickFlow", sdk)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(service._fetch_quotes, final=True, final_boundary_ms=STAMP)
        try:
            assert started.wait(5)
            assert switch_endpoint(SwitchEndpointIn(url=b), None) == {"ok": True, "current_endpoint": b}
        finally:
            resume.set()
        assert not future.result(timeout=5)

    clients[a].close.assert_called_once_with()
    clients[a].quotes.get_by_universes.assert_not_called()
    assert service._last_final_confirmed is None
    assert not service._pending_live_writes and not service._quote_stamps
    assert not service._fetched_at and not service._fetch_time and not service._quote_revision
    assert not list(market.repo.store.data_dir.rglob("*.parquet"))
    service._evaluate_monitors.assert_not_called()
    service._flush_live_enriched.assert_not_called()
    mod._persist_last_fetch.assert_not_called()

    assert service._fetch_quotes(final=True, final_boundary_ms=STAMP)
    assert service._last_final_confirmed is True
    assert disk(market, "stock") == {OTHER: (10.0, STAMP)}
    clients[b].quotes.get_by_universes.assert_called_once()
    clients[b].close.assert_not_called()
    service._evaluate_monitors.assert_called_once()


def test_concurrent_paid_client_construction_keeps_first_install(monkeypatch):
    from app import secrets_store
    from app.tickflow import client

    monkeypatch.setattr(client, "_paid_realtime_client", None)
    monkeypatch.setattr(secrets_store, "get_tickflow_key", lambda: "synthetic")
    monkeypatch.setattr(client, "_base_url", lambda: "https://a.invalid")
    monkeypatch.setattr(client, "current_endpoint", lambda: "https://a.invalid")
    started, resume = threading.Event(), threading.Event()
    slow, winner = Mock(), Mock()

    def sdk(**kwargs):
        if started.is_set():
            return winner
        started.set()
        assert resume.wait(5)
        return slow

    monkeypatch.setattr(client, "TickFlow", sdk)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(client.get_paid_realtime_client)
        try:
            assert started.wait(5)
            assert client.get_paid_realtime_client() is winner
        finally:
            resume.set()
        assert future.result(timeout=5) is winner
    assert client.get_paid_realtime_client() is winner
    slow.close.assert_called_once_with()
    winner.close.assert_not_called()
