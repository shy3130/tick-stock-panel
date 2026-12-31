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
STOCK, OTHER, THIRD, WRONG = "600000.SH", "600036.SH", "600519.SH", "601318.SH"
ETF, ETF_2, INDEX, INDEX_2 = "510300.SH", "510500.SH", "000001.SH", "399001.SZ"
TABLE = {"stock": "kline_daily", "etf": "kline_etf_daily", "index": "kline_index_daily"}


def row(symbol, lag=0, **fields):
    return {"symbol": symbol, "timestamp": STAMP - lag, "last_price": 10.0,
            "prev_close": 9.0, "open": 10.0, "high": 12.0, "low": 7.0,
            "volume": 100.0, "amount": 1000.0, **fields}


@pytest.fixture
def market(monkeypatch, tmp_path):
    monkeypatch.setattr(mod, "cn_now", lambda: NOW)
    monkeypatch.setattr(mod, "cn_today", NOW.date)
    monkeypatch.setattr(preferences, "load", lambda: {"last_fetch_ms": STAMP - 500_000})
    monkeypatch.setattr(preferences, "data_source_stamp", lambda: ())
    monkeypatch.setattr(preferences, "get_realtime_data_provider", lambda: "synthetic")
    monkeypatch.setattr("app.config.settings.data_dir", tmp_path)
    monkeypatch.setattr(mod, "_persist_last_fetch", Mock())
    service = mod.QuoteService()
    repo = KlineRepository(DataStore(tmp_path))
    service.set_repo(repo)
    service._wanted_quotes = lambda: {"stock": set(), "etf": set(), "index": set()}
    service._flush_live_enriched = Mock()
    service._evaluate_monitors = Mock()
    provider = SimpleNamespace(get_realtime=Mock(return_value=[]), get_realtime_indices=Mock(return_value=None),
                               get_realtime_symbols=Mock(return_value=[]))
    monkeypatch.setattr(custom, "provider_has_dataset", lambda *_: True)
    monkeypatch.setattr(custom, "get_provider", lambda *_: provider)
    return service, provider, repo


def process(service, rows, *, final=False):
    return service._process_full_market_records(rows, t0=100, now_ts=100,
                                                final_boundary_ms=STAMP if final else None)


def save(repo, asset, quotes):
    frames = [dict(symbol=q["symbol"], date=NOW.date(), quote_ts=q.get("timestamp"),
                   close=q["last_price"], open=q["open"], high=q["high"], low=q["low"],
                   volume=q["volume"], amount=q["amount"]) for q in quotes]
    repo.append_daily_asset(asset, pl.DataFrame(frames))


def stored(repo, asset):
    path = repo.store.data_dir / TABLE[asset] / f"date={NOW.date()}" / "part.parquet"
    raw = pl.read_parquet(path).select("symbol", "close", "quote_ts")
    return {symbol: (price, stamp) for symbol, price, stamp in raw.iter_rows()}


@pytest.mark.parametrize("outcome", ["empty", "failed", "partial", "wrong", "full", "unsupported"])
def test_requested_but_omitted_stock_preserves_old_archive_and_final_gate(market, outcome):
    service, provider, repo = market
    save(repo, "stock", [row(STOCK, 300_000, last_price=9.0), row(THIRD, 300_000, last_price=8.0)])
    service._wanted_quotes = lambda: {"stock": {STOCK, THIRD}, "etf": set(), "index": set()}
    provider.get_realtime.return_value = [row(OTHER, last_price=12.0)]
    if outcome == "failed":
        provider.get_realtime_symbols.side_effect = TimeoutError("synthetic")
    elif outcome == "partial":
        item = row(STOCK)
        provider.get_realtime_symbols.return_value = [item, item.copy()]
    elif outcome == "wrong":
        provider.get_realtime_symbols.return_value = [row(WRONG), row(ETF)]
    elif outcome == "full":
        # All requested quotes arrive, but only the targeted route returns stocks.
        save(repo, "stock", [row(OTHER, last_price=12.0)])
        provider.get_realtime.return_value = []
        provider.get_realtime_symbols.return_value = [row(STOCK), row(THIRD)]
    elif outcome == "unsupported":
        del provider.get_realtime_symbols

    assert service._fetch_quotes(final=True, final_boundary_ms=STAMP)
    assert service._last_final_confirmed is False
    assert not service._pending_live_writes
    if outcome != "unsupported":
        provider.get_realtime_symbols.assert_called_once_with(sorted((STOCK, THIRD)), asset_type="stock")
    assert stored(repo, "stock") == {
        STOCK: (10.0, STAMP) if outcome in {"partial", "full"} else (9.0, STAMP - 300_000),
        OTHER: (12.0, STAMP),
        THIRD: (10.0, STAMP) if outcome == "full" else (8.0, STAMP - 300_000),
    }


def test_etf_omission_neither_overwrites_old_etf_nor_blocks_stock_final(market):
    service, provider, repo = market
    save(repo, "etf", [row(ETF, 300_000, last_price=9.0)])
    service._wanted_quotes = lambda: {"stock": set(), "etf": {ETF}, "index": set()}
    provider.get_realtime.return_value = [row(OTHER), row(ETF_2)]
    provider.get_realtime_symbols.return_value = [row(STOCK)]  # Wrong asset for this request.
    assert service._fetch_quotes(final=True, final_boundary_ms=STAMP)
    assert service._last_final_confirmed is True
    assert stored(repo, "etf") == {ETF: (9.0, STAMP - 300_000), ETF_2: (10.0, STAMP)}
    assert set(stored(repo, "stock")) == {OTHER}


def test_etf_reply_keeps_the_asset_from_its_request_when_demand_changes(market):
    service, provider, repo = market
    # A catalog-classified ETF can look like a stock after the order or catalog changes.
    demand = Mock(side_effect=[
        {"stock": set(), "etf": {WRONG}, "index": set()},
        {"stock": set(), "etf": set(), "index": set()},
    ])
    service._wanted_quotes = demand
    provider.get_realtime_symbols.return_value = [row(WRONG)]

    assert service._fetch_quotes()
    demand.assert_called_once_with()
    provider.get_realtime_symbols.assert_called_once_with([WRONG], asset_type="etf")
    assert stored(repo, "etf") == {WRONG: (10.0, STAMP)}
    assert service._symbol_count == 0 and service._fetch_time == 0
    assert "stock" not in service._quote_stamps

    assert not service._fetch_quotes()
    assert demand.call_count == 2
    provider.get_realtime_symbols.assert_called_once()


def test_tickflow_batch_ignores_unrequested_rows_and_preserves_partial_stock(market, monkeypatch):
    service, _, repo = market
    save(repo, "stock", [row(STOCK, 300_000, last_price=9.0)])
    service._wanted_quotes = lambda: {"stock": {STOCK}, "etf": set(), "index": set()}
    monkeypatch.setattr(preferences, "get_realtime_data_provider", lambda: "tickflow")
    monkeypatch.setattr(preferences, "get_realtime_pull_stock", lambda: True)
    monkeypatch.setattr(preferences, "get_realtime_pull_etf", lambda: False)
    quotes = SimpleNamespace(get_by_universes=Mock(return_value=[row(OTHER)]),
                             get=Mock(return_value=[row(INDEX), row(WRONG)]))
    monkeypatch.setattr("app.tickflow.client.get_paid_realtime_client", lambda: SimpleNamespace(quotes=quotes))
    assert service._fetch_quotes(final=True, final_boundary_ms=STAMP)
    assert service._last_final_confirmed is False
    assert service.get_index_quotes()["symbol"].to_list() == [INDEX]
    assert stored(repo, "stock") == {STOCK: (9.0, STAMP - 300_000), OTHER: (10.0, STAMP)}


@pytest.mark.parametrize("asset,symbol", [("stock", STOCK), ("etf", ETF), ("index", INDEX)])
@pytest.mark.parametrize("cold", [False, True])
def test_interbatch_reversal_does_not_touch_archive_or_publish_sse(market, asset, symbol, cold):
    service, _, repo = market
    if cold:
        save(repo, asset, [row(symbol)])
    else:
        process(service, [row(symbol)], final=(asset == "stock"))
        service._flush_pending_to_disk(force=True)
    subscriber = service.subscribe()
    before = service._fetch_time, service._fetched_at, service._quote_revision
    process(service, [row(symbol, 300_000, last_price=8.0)])
    service._flush_pending_to_disk(force=True)

    assert stored(repo, asset) == {symbol: (10.0, STAMP)}
    assert (service._fetch_time, service._fetched_at, service._quote_revision) == before
    assert not subscriber.pop()["quote_updated"]


@pytest.mark.parametrize("field,value", [
    ("last_price", True), ("last_price", float("inf")), ("last_price", 0), ("last_price", -1),
    ("open", True), ("high", float("nan")), ("volume", False), ("volume", -1), ("volume", float("inf")),
    ("amount", False), ("amount", -1), ("amount", float("nan")),
])
def test_bad_price_or_totals_are_rejected_without_blocking_healthy_stock(market, field, value):
    service, _, repo = market
    save(repo, "stock", [row(STOCK, 300_000, last_price=9.0)])
    bad = row(STOCK, **{field: value})
    if value is False and field not in {"last_price", "open", "high"}:
        bad["amount" if field == "volume" else "volume"] = 0
    process(service, [bad, row(OTHER), row(INDEX)], final=True)
    service._flush_pending_to_disk(force=True)

    assert not service._last_final_confirmed
    assert stored(repo, "stock") == {STOCK: (9.0, STAMP - 300_000), OTHER: (10.0, STAMP)}
    assert service.get_index_quotes().height == 1


@pytest.mark.parametrize("volume,amount,confirmed", [(0, 0, True), (0, None, False), (None, 0, False),
                                                    (None, None, False), (100, None, True)])
def test_true_zero_and_unknown_totals_have_distinct_final_semantics(market, volume, amount, confirmed):
    service, _, _ = market
    process(service, [row(STOCK, volume=volume, amount=amount), row(OTHER)], final=True)
    assert service._last_final_confirmed is confirmed


def test_etf_and_index_never_prolong_stock_clock_and_equal_stamp_is_not_new(market):
    service, _, _ = market
    process(service, [row(STOCK)])
    stock_clock = service._fetch_time
    persist = mod._persist_last_fetch
    persist.reset_mock()
    process(service, [row(INDEX)])
    persist.assert_not_called()
    process(service, [row(ETF)])
    persist.assert_called_once()
    persist.reset_mock()
    process(service, [row(STOCK, last_price=10.2), row(ETF)])
    persist.assert_not_called()
    assert service._fetch_time == stock_clock


def test_wrong_index_reply_preserves_index_and_healthy_stock_publishes(market):
    service, provider, _ = market
    process(service, [row(INDEX)])
    provider.get_realtime.return_value = [row(STOCK)]
    provider.get_realtime_indices.return_value = [row(WRONG)]
    assert service._fetch_quotes()
    assert service.get_index_quotes()["symbol"].to_list() == [INDEX]
    assert service._symbol_count == 1


def test_unknown_archive_clock_keeps_absent_symbol_on_cold_start(market):
    service, _, repo = market
    save(repo, "stock", [row(STOCK, timestamp=None, last_price=9.0)])
    assert service._fetch_time == 0
    process(service, [row(OTHER)])
    service._flush_pending_to_disk(force=True)
    assert stored(repo, "stock") == {STOCK: (9.0, None), OTHER: (10.0, STAMP)}


def test_empty_cycle_preserves_known_stock_scope_without_a_clock_or_sse(market):
    service, _, repo = market
    save(repo, "stock", [row(STOCK, 300_000, last_price=9.0)])
    service._wanted_quotes = lambda: {"stock": {STOCK}, "etf": set(), "index": set()}
    subscriber = service.subscribe()
    assert not service._fetch_quotes(final=True, final_boundary_ms=STAMP)
    assert service._last_final_confirmed is False
    assert stored(repo, "stock") == {STOCK: (9.0, STAMP - 300_000)}
    assert service._fetch_time == 0
    assert not subscriber.pop()["quote_updated"]


def test_final_confirmation_can_retry_same_valid_timestamp_without_renewing_age(market):
    service, provider, _ = market
    process(service, [row(STOCK)])
    persist = mod._persist_last_fetch
    persist.reset_mock()
    provider.get_realtime.return_value = [row(STOCK, last_price=10.1)]
    assert service._fetch_quotes(final=True, final_boundary_ms=STAMP)
    assert service._last_final_confirmed
    persist.assert_not_called()


@pytest.mark.parametrize("main_kind", ["valid", "no_trade", "empty", "etf_only", "index_only", "bad_stamp"])
def test_custom_final_requires_valid_bulk_stock_evidence(market, main_kind):
    service, provider, repo = market
    save(repo, "stock", [row(WRONG, 300_000, last_price=8.0)])
    service._wanted_quotes = lambda: {"stock": {STOCK, THIRD}, "etf": set(), "index": set()}
    provider.get_realtime.return_value = {
        "valid": [row(OTHER)],
        "no_trade": [row(OTHER, volume=0.0, amount=0.0)],
        "empty": [],
        "etf_only": [row(ETF)],
        "index_only": [row(INDEX)],
        "bad_stamp": [row(OTHER, timestamp=STAMP + 86_400_000)],
    }[main_kind]
    provider.get_realtime_symbols.return_value = [row(STOCK), row(THIRD)]

    assert service._fetch_quotes(final=True, final_boundary_ms=STAMP)
    assert service._last_final_confirmed is (main_kind in {"valid", "no_trade"})
    first_clock = (service._fetch_time, service._fetched_at)
    service._last_quote_completed = 0
    assert service._fetch_quotes(final=True, final_boundary_ms=STAMP) is (
        main_kind in {"valid", "no_trade"}
    )
    assert (service._fetch_time, service._fetched_at) == first_clock
    assert provider.get_realtime_symbols.call_args_list == [
        ((sorted((STOCK, THIRD)),), {"asset_type": "stock"}),
    ] * 2
    assert service._evaluate_monitors.call_count == (2 if main_kind in {"valid", "no_trade"} else 0)
    result = stored(repo, "stock")
    assert result[WRONG] == (8.0, STAMP - 300_000)
    assert result[STOCK] == result[THIRD] == (10.0, STAMP)
    assert (OTHER in result) is (main_kind == "valid")


@pytest.mark.parametrize("timestamp", [None, True, STAMP - 6_000, STAMP + 86_400_000])
def test_invalid_supplement_stamp_does_not_fill_final_gap(market, timestamp):
    service, provider, repo = market
    save(repo, "stock", [row(STOCK, 300_000, last_price=8.0)])
    service._wanted_quotes = lambda: {"stock": {STOCK, THIRD}, "etf": set(), "index": set()}
    provider.get_realtime.return_value = [row(OTHER), row(ETF)]
    provider.get_realtime_symbols.return_value = [row(STOCK, timestamp=timestamp), row(THIRD)]

    assert service._fetch_quotes(final=True, final_boundary_ms=STAMP)
    assert service._last_final_confirmed is False
    assert stored(repo, "stock") == {
        STOCK: (8.0, STAMP - 300_000), OTHER: (10.0, STAMP), THIRD: (10.0, STAMP),
    }
    assert stored(repo, "etf") == {ETF: (10.0, STAMP)}
    service._evaluate_monitors.assert_not_called()


@pytest.mark.parametrize("reply", ["complete", "no_stock_universe", "only_etf", "empty", "failed", "omitted"])
def test_tickflow_final_needs_stock_universe_and_effective_coverage(market, monkeypatch, reply):
    service, _, repo = market
    save(repo, "stock", [row(STOCK, 300_000, last_price=8.0)])
    service._wanted_quotes = lambda: {"stock": {STOCK}, "etf": set(), "index": set()}
    monkeypatch.setattr(preferences, "get_realtime_data_provider", lambda: "tickflow")
    monkeypatch.setattr(preferences, "get_realtime_pull_stock", lambda: reply != "no_stock_universe")
    monkeypatch.setattr(preferences, "get_realtime_pull_etf", lambda: False)
    main = {"empty": [], "only_etf": [row(ETF)]}.get(reply, [row(OTHER)])
    explicit = [row(INDEX)] if reply == "omitted" else [row(INDEX), row(STOCK)]
    quotes = SimpleNamespace(get_by_universes=Mock(return_value=main), get=Mock(return_value=explicit))
    if reply == "failed":
        quotes.get_by_universes.side_effect = TimeoutError("synthetic universe failure")
    monkeypatch.setattr("app.tickflow.client.get_paid_realtime_client", lambda: SimpleNamespace(quotes=quotes))

    assert service._fetch_quotes(final=True, final_boundary_ms=STAMP)
    assert service._last_final_confirmed is (reply == "complete")
    if reply == "no_stock_universe":
        quotes.get_by_universes.assert_not_called()
    else:
        quotes.get_by_universes.assert_called_once_with(universes=["CN_Equity_A"])
    assert STOCK in quotes.get.call_args.kwargs["symbols"]
    assert stored(repo, "stock")[STOCK] == ((8.0, STAMP - 300_000) if reply == "omitted" else (10.0, STAMP))
    assert service._evaluate_monitors.call_count == int(reply == "complete")


def test_callers_marking_partial_without_bulk_proof_cannot_confirm(market):
    service, _, _ = market
    assert service._process_full_market_records(
        [row(OTHER), row(STOCK)], t0=100, now_ts=100, final_boundary_ms=STAMP,
        partial_assets={"stock"}, requested_assets={"stock": {STOCK}},
    ) is None
    assert service._last_final_confirmed is False


@pytest.mark.parametrize("with_main", [False, True])
def test_tickflow_index_batch_retry_preserves_original_bulk_evidence(market, monkeypatch, with_main):
    service, _, repo = market
    service._wanted_quotes = lambda: {"stock": {STOCK}, "etf": set(), "index": set()}
    monkeypatch.setattr(preferences, "get_realtime_data_provider", lambda: "tickflow")
    monkeypatch.setattr(preferences, "get_realtime_pull_stock", lambda: True)
    monkeypatch.setattr(preferences, "get_realtime_pull_etf", lambda: False)
    monkeypatch.setattr(
        "app.data_providers.rate_limits.resolve_limit",
        lambda *a, **kw: SimpleNamespace(batch=1, rpm=None),
    )
    failed_batches = []

    def get_one(*, symbols):
        if symbols == [STOCK]:
            return [row(STOCK)]
        if symbols == [INDEX]:
            failed_batches.append(symbols)
            raise TimeoutError("synthetic index batch failure")
        return []

    quotes = SimpleNamespace(get_by_universes=Mock(return_value=[row(OTHER)] if with_main else []),
                             get=Mock(side_effect=get_one))
    monkeypatch.setattr("app.tickflow.client.get_paid_realtime_client", lambda: SimpleNamespace(quotes=quotes))

    assert service._fetch_quotes(final=True, final_boundary_ms=STAMP)
    assert failed_batches == [[INDEX], [INDEX]]
    assert stored(repo, "stock")[STOCK] == (10.0, STAMP)
    assert service._last_final_confirmed is with_main
