"""Provider -> per-asset merge -> cache -> list/detail/latest, with no reader fetches."""
import time
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import intraday, kline
from app.api import paper as paper_api
from app.api import watchlist as watchlist_api
from app.enriched_generation import get_enriched_generation
from app.market_time import CN_TZ
from app.services import preferences, quote_service, watchlist
from app.services.heavy_job_limiter import HeavyJobLimitTimeoutError
from app.strategy import paper
from app.strategy.custom_signals import seed_if_empty
from app.tickflow.capabilities import CapabilitySet
from app.tickflow.repository import DataStore, KlineRepository


@pytest.mark.parametrize(("in_catalog", "cancel_during_fetch"), [(True, False), (False, False), (False, True)])
def test_paper_etf_market_order_requests_fresh_quote_without_watchlist(
    tmp_path, monkeypatch, in_catalog, cancel_during_fetch,
):
    symbol = "512010.SH"
    now = datetime(2026, 12, 18, 10, tzinfo=CN_TZ)
    monkeypatch.setattr("app.config.settings.data_dir", tmp_path)
    monkeypatch.setattr(preferences, "load", lambda: {})
    monkeypatch.setattr(quote_service, "_persist_last_fetch", lambda *_: None)
    for module in (quote_service, paper):
        monkeypatch.setattr(module, "cn_now", lambda: now)
        monkeypatch.setattr(module, "cn_today", now.date)

    repo = KlineRepository(DataStore(tmp_path))
    if in_catalog:
        repo.save_etf_instruments(pl.DataFrame({"symbol": [symbol], "name": ["医药ETF"]}))
    app = FastAPI()
    app.include_router(paper_api.router)
    service = quote_service.QuoteService()
    app.state.repo, app.state.quote_service = repo, service
    service.set_repo(repo)
    service.set_app_state(app.state)
    monkeypatch.setattr(service, "_maybe_send_paper_webhook", lambda *_: None)
    monkeypatch.setattr(service, "_maybe_send_system_notifications", lambda *_: None)

    def fetch(*, symbols):
        if symbol not in symbols:
            return []
        assert symbols.count(symbol) == 1
        if cancel_during_fetch and stamp == now:
            client.delete(f"/api/paper/orders/{order['id']}").raise_for_status()
        return [dict(symbol=symbol, last_price=1.02, prev_close=1., open=1., high=1.02,
                     low=1., volume=1000., amount=1020., timestamp=int(stamp.timestamp() * 1000))]

    quotes = SimpleNamespace(get_by_universes=Mock(return_value=[]), get=Mock(side_effect=fetch))
    monkeypatch.setattr("app.tickflow.client.get_paid_realtime_client", lambda: SimpleNamespace(quotes=quotes))
    with TestClient(app) as client:
        client.post("/api/paper/account", json={"initial_cash": 100000, "slippage_bps": 0}).raise_for_status()
        response = client.post("/api/paper/orders", json={
            "symbol": symbol, "side": "buy", "qty": 100, "order_type": "market",
        })
        order = response.json()["order"]
        assert order["asset_type"] == "etf" and order["status"] == "pending"
        quotes.get.assert_not_called()
        stamp = now - timedelta(seconds=1)
        snapshot = service._fetch_full_market_quotes()
        assert symbol in quotes.get.call_args.kwargs["symbols"]
        assert snapshot[0].is_empty() and snapshot[2]["symbol"].to_list() == [symbol]
        service._evaluate_monitors(*snapshot)
        assert client.get("/api/paper/trades").json()["fills"] == []

        now = stamp = now + timedelta(seconds=5)
        assert service._fetch_quotes()
        saved = client.get("/api/paper/orders").json()["orders"][0]
        assert saved["order_type"] == "market"
        if cancel_during_fetch:
            assert saved["status"] == "cancelled" and saved["fill_price"] is None
            assert client.get("/api/paper/trades").json()["fills"] == []
        else:
            assert (saved["status"], saved["fill_price"]) == ("filled", 1.02)
        assert service._etf_symbol_count == 1 and service._symbol_count == 0
        service._fetch_quotes()
        assert symbol not in quotes.get.call_args.kwargs["symbols"]
        assert all("CN_ETF" not in call.kwargs["universes"] for call in quotes.get_by_universes.call_args_list)
        assert not watchlist.list_symbols()
        assert not preferences.get_realtime_pull_etf()


def test_three_assets_share_publication_and_readers_preserve_other_symbols(tmp_path, monkeypatch):
    today, yesterday = date(2026, 11, 6), date(2026, 11, 5)
    now = datetime(2026, 11, 6, 10, 0, 10, tzinfo=CN_TZ)
    monkeypatch.setattr("app.config.settings.data_dir", tmp_path)
    monkeypatch.setattr(quote_service, "cn_today", lambda: today)
    monkeypatch.setattr(quote_service, "cn_now", lambda: now)
    monkeypatch.setattr(kline, "cn_today", lambda: today)
    monkeypatch.setattr("app.services.quote_freshness.cn_now", lambda: now)
    monkeypatch.setattr(preferences, "load", lambda: {"realtime_data_provider": "tickflow"})
    monkeypatch.setattr(preferences, "get_realtime_data_provider", lambda: "tickflow")
    monkeypatch.setattr(preferences, "get_realtime_pull_stock", lambda: False)
    monkeypatch.setattr(preferences, "get_realtime_pull_etf", lambda: False)
    monkeypatch.setattr(quote_service, "_persist_last_fetch", lambda *a: None)
    monkeypatch.setattr("app.services.trading_day.cached_verdict", lambda *a: True)
    targets = {"stock": "600519.SH", "etf": "159558.SZ", "index": "000985.SH"}
    others = {"stock": "600000.SH", "etf": "510300.SH", "index": "000001.SH"}
    monkeypatch.setattr(watchlist, "list_symbols", lambda: [{"symbol": s} for s in targets.values()])
    repo = KlineRepository(DataStore(tmp_path))
    repo.save_etf_instruments(pl.DataFrame({"symbol": [targets['etf'], others['etf']], "name": ["ETF", "other ETF"]}))
    repo.save_index_instruments(pl.DataFrame({"symbol": [targets['index'], others['index']], "name": ["index", "other index"], "asset_type": ["index", "index"]}))
    for asset, symbol in targets.items():
        rows = pl.DataFrame([
            {"symbol": symbol, "date": yesterday, "open": 9., "high": 9., "low": 9., "close": 9., "volume": 100., "amount": 900.},
            {"symbol": others[asset], "date": today, "open": 8., "high": 8., "low": 8., "close": 8., "volume": 100., "amount": 800.},
        ])
        repo.append_daily_asset(asset, rows)
        repo.append_enriched_asset(asset, rows)
    repo.refresh_index_views()
    old_partitions = {p: p.read_bytes() for p in tmp_path.glob("kline*/date=2026-11-05/*.parquet")}
    stamp = int(now.timestamp() * 1000) - 10_000
    records = [{"symbol": s, "last_price": 10., "prev_close": 9., "open": 9., "high": 10., "low": 9.,
                "volume": 200., "amount": 2000., "timestamp": stamp} for s in targets.values()]
    quotes = SimpleNamespace(get_by_universes=Mock(), get=Mock(return_value=records))
    monkeypatch.setattr("app.tickflow.client.get_paid_realtime_client", lambda: SimpleNamespace(quotes=quotes))
    service = quote_service.QuoteService()
    service.set_repo(repo)
    service._enabled = True
    assert service._fetch_quotes()
    app = FastAPI()
    app.include_router(intraday.router)
    app.include_router(kline.router)
    app.include_router(watchlist_api.router)
    app.state.repo, app.state.quote_service, app.state.capabilities = repo, service, CapabilitySet()
    client = TestClient(app)
    listed = client.get("/api/watchlist/enriched").json()["rows"]
    assert len(listed) == 3
    for asset, symbol in targets.items():
        row = next(r for r in listed if r['symbol'] == symbol)
        assert row['close'] == 10.
        assert row['asset_type'] == asset
        assert row['quote_freshness']['state'] == 'live'
        detail = client.get("/api/kline/daily", params={"symbol": symbol, "days": 10}).json()
        assert detail['rows'][-1]['date'] == str(today)
        assert detail['rows'][-1]['close'] == 10.
        assert detail['quote_freshness']['state'] == 'live'
        latest = client.get("/api/kline/daily/latest", params={"symbol": symbol}).json()
        assert latest['row']['quote_ts'] == stamp
        folder = {'stock': 'kline_daily_enriched', 'etf': 'kline_etf_enriched', 'index': 'kline_index_enriched'}[asset]
        current = pl.read_parquet(tmp_path / folder / f'date={today}' / 'part.parquet')
        assert current.filter(pl.col('symbol') == others[asset])['close'][0] == 8.
    quotes.get.assert_called_once()
    quotes.get_by_universes.assert_not_called()
    assert old_partitions and all(p.read_bytes() == content for p, content in old_partitions.items())

    next_records = [dict(row, last_price=10.5, high=10.5) for row in records]
    service._process_full_market_records(next_records, t0=0., now_ts=0., partial_assets={"stock", "etf"})
    for asset, symbol in targets.items():
        detail = repo.get_daily_asset(asset, symbol, yesterday, today, columns=["date", "close"])
        assert detail["close"].to_list() == [9., 10.5]
    saved_index = repo.get_index_daily(targets["index"], yesterday, today, columns=["close"], include_live=False)
    assert saved_index["close"].to_list() == [9., 10.]


@pytest.mark.parametrize("flush_by", ["interval", "final", "refresh", "pause", "stop"])
def test_live_quotes_read_from_memory_until_publication(tmp_path, monkeypatch, flush_by):
    today = date(2026, 11, 6)
    monkeypatch.setattr(quote_service, "cn_today", lambda: today)
    monkeypatch.setattr(quote_service, "_persist_last_fetch", lambda *_: None)
    repo = KlineRepository(DataStore(tmp_path))
    service = quote_service.QuoteService()
    service.set_repo(repo)
    symbol = "600519.SH"

    def publish(price, *, final_boundary=None, timestamp=None):
        record = {"symbol": symbol, "last_price": price, "open": price, "high": price,
                  "low": price, "volume": 200., "amount": price * 200., "timestamp": timestamp}
        service._process_full_market_records([record], t0=0., now_ts=0., final_boundary_ms=final_boundary)

    path = tmp_path / "kline_daily" / f"date={today}" / "part.parquet"
    publish(10.)
    generation = get_enriched_generation(tmp_path, "stock")
    publish(11.)
    assert pl.read_parquet(path)["close"].to_list() == [10.]
    assert repo.get_daily(symbol, today, today, columns=["close"])["close"].to_list() == [11.]
    assert get_enriched_generation(tmp_path, "stock") == generation

    if flush_by == "interval":
        service._last_disk_flush_at = time.monotonic() - 61
        publish(11.)
    elif flush_by == "final":
        boundary = int(datetime(2026, 11, 6, 15, tzinfo=CN_TZ).timestamp() * 1000)
        publish(12., final_boundary=boundary, timestamp=boundary - 6000)
        assert pl.read_parquet(path)["close"].to_list() == [10.]
        publish(11., final_boundary=boundary, timestamp=boundary)
    elif flush_by == "refresh":
        monkeypatch.setattr(service, "_fetch_quotes", lambda **kwargs: False)
        monkeypatch.setattr(service, "status", lambda: {})
        service.refresh()
    elif flush_by == "pause":
        with service.paused():
            assert not service._pending_live_writes
    else:
        service.stop()

    assert pl.read_parquet(path)["close"].to_list() == [11.]
    assert get_enriched_generation(tmp_path, "stock") != generation


def test_failed_raw_publish_keeps_enriched_pending_for_retry(tmp_path, monkeypatch):
    repo = KlineRepository(DataStore(tmp_path))
    service = quote_service.QuoteService()
    service.set_repo(repo)
    today = date(2026, 11, 6)
    frame = pl.DataFrame({"symbol": ["600519.SH"], "date": [today], "close": [11.]})
    service._stage_live_write("stock", frame, merge=False, enriched=False)
    service._stage_live_write("stock", frame, merge=False, enriched=True)
    with monkeypatch.context() as m:
        def fail(_frame):
            raise OSError("disk temporarily unavailable")

        m.setattr(repo, "flush_live_daily", fail)
        with pytest.raises(OSError, match="尚未落盘"):
            service.pause()
    assert not service.is_paused()
    assert len(service._pending_live_writes) == 2
    assert not list((tmp_path / "kline_daily_enriched").rglob("*.parquet"))
    with service.paused():
        assert not service._pending_live_writes
    assert (tmp_path / "kline_daily_enriched" / f"date={today}" / "part.parquet").is_file()


def test_busy_enriched_warmup_does_not_freeze_intraday_candle(tmp_path, monkeypatch):
    today, previous = date(2026, 12, 9), date(2026, 12, 8)
    symbol = "600255.SH"
    monkeypatch.setattr("app.config.settings.data_dir", tmp_path)
    monkeypatch.setattr(quote_service, "cn_today", lambda: today)
    monkeypatch.setattr(kline, "cn_today", lambda: today)
    monkeypatch.setattr("app.repository.cache_mixin.cn_today", lambda: today)
    monkeypatch.setattr(quote_service, "_persist_last_fetch", lambda *_: None)
    monkeypatch.setattr("app.indicators.pipeline._custom_signal_exprs", None)
    seed_if_empty(tmp_path)
    repo = KlineRepository(DataStore(tmp_path))
    repo._instruments_cache = pl.DataFrame({"symbol": [symbol], "name": ["鑫科材料"]})
    repo.append_daily(pl.DataFrame({
        "symbol": [symbol], "date": [previous], "open": [2.84], "high": [2.84],
        "low": [2.84], "close": [2.84], "volume": [2_000.], "amount": [5_680.],
    }))
    blocked = Mock(side_effect=HeavyJobLimitTimeoutError("exclusive slot occupied"))
    monkeypatch.setattr(repo, "_refresh_enriched", blocked)
    warmup = Mock()
    monkeypatch.setattr(repo, "start_enriched_warmup", warmup)
    service = quote_service.QuoteService()
    service.set_repo(repo)
    service._running = True
    app = FastAPI()
    app.include_router(kline.router)
    app.state.repo, app.state.quote_service = repo, service
    client = TestClient(app)

    for minute, price, sealed in [(14, 3.08, False), (16, 3.12, True)]:
        stamp = int(datetime(2026, 12, 9, 10, minute, tzinfo=CN_TZ).timestamp() * 1000)
        service._process_full_market_records([{
            "symbol": symbol, "last_price": price, "prev_close": 2.84, "open": 3.0,
            "high": 3.12, "low": 2.95, "volume": 6_000., "amount": 18_000., "timestamp": stamp,
        }], t0=0., now_ts=0.)
        response = client.get("/api/kline/daily/latest", params={"symbol": symbol})
        assert response.status_code == 200
        row = response.json()["row"]
        assert row is not None and row["date"] == str(today)
        assert (row["raw_close"], row["quote_ts"]) == (price, stamp)
        assert (row["signal_limit_up"], row["signal_broken_limit_up"]) == (sealed, not sealed)

    blocked.assert_not_called()
    warmup.assert_called_with(retry_after=quote_service._ENRICHED_WARMUP_RETRY_S)
