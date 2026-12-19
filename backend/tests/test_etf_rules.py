"""ETF 回转交易资格、涨跌幅及最小报价单位的跨路径回归。"""

import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import numpy as np
import polars as pl
import pytest

from app.api import kline
from app.backtest.matrix import load_market_data_matrix_from_daily_panel
from app.etf_rules import ETFRule, etf_rules
from app.market_time import CN_TZ
from app.price_limits import numpy_price_limit_matrix, polars_price_limit_pct, polars_tick_scale
from app.services import quote_service
from app.strategy import paper, paper_auto

TODAY = date(2026, 12, 18)
GOLD = "518880.SH"
STAR = "588000.SH"


@pytest.fixture
def session(tmp_path, monkeypatch):
    now = datetime(2026, 12, 18, 10, tzinfo=CN_TZ)
    for mod in (paper, quote_service, paper_auto):
        monkeypatch.setattr(mod, "cn_now", lambda: now)
        monkeypatch.setattr(mod, "cn_today", lambda: TODAY, raising=False)
    paper.create_account(tmp_path, 100_000, slippage_bps=0)
    return now


@pytest.mark.parametrize(
    ("symbol", "lag", "prev", "limits"),
    [
        ("510300.SH", 1, 4.069, (4.476, 3.662)),
        ("517520.SH", 1, 1.652, (1.817, 1.487)),  # 黄金股 ETF 与黄金 ETF 不同
        (GOLD, 0, 7.557, (8.313, 6.801)),
        (STAR, 1, 1.416, (1.699, 1.133)),
        ("159915.SZ", 1, 2.383, (2.860, 1.906)),
        ("159920.SZ", 0, 1.293, (1.422, 1.164)),
        ("511010.SH", 0, 1.005, (1.106, 0.905)),  # 两边都遇到半个最小价位
        ("159001.SZ", 0, 1.00, (1.100, 0.900)),
        ("513100.SH", 0, 1.00, (1.100, 0.900)),
        ("588490.SH", 1, 1.00, (1.200, 0.800)),
    ],
)
def test_exchange_rules_and_intraday_prices(tmp_path, session, symbol, lag, prev, limits):
    rule = etf_rules(tmp_path).resolve(symbol, TODAY)
    assert rule.sell_lag_sessions == lag
    assert paper.limit_prices(prev, symbol, "etf", day=TODAY, data_dir=tmp_path) == limits
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    assert kline._get_price_limit_info(repo, symbol, TODAY, "etf", None)["rate"] == rule.limit_pct
    assert paper.create_order(tmp_path, symbol, "buy", qty=200)[0]["order_type"] == "market"
    assert paper.evaluate_intraday(tmp_path, {symbol: prev})
    holding = paper.overview(tmp_path)["holdings"][0]
    assert holding["sell_lag_sessions"] == lag
    assert holding["available_qty"] == (0 if lag else 200)
    sell, error = paper.create_order(tmp_path, symbol, "sell", qty=100)
    if lag:
        assert not sell and "可卖数量不足" in error
        return
    assert not error and paper.sell_capacity(tmp_path, symbol) == (200, 100)
    assert paper.overview(tmp_path)["holdings"][0]["available_qty"] == 100
    assert not paper.create_order(tmp_path, symbol, "sell", qty=200)[0]
    assert paper.evaluate_intraday(tmp_path, {symbol: prev})
    assert paper.sell_capacity(tmp_path, symbol) == (100, 0)
    assert paper.load_fills(tmp_path)[-1]["fee"] == 5.0


def test_catalog_coverage_and_historical_boundaries(tmp_path):
    rules = etf_rules(tmp_path)
    assert len(rules.lag[0].symbols) == 350
    assert len(rules.bands[0].symbols) == 266
    assert rules.resolve("159915.SZ", date(2020, 8, 21)) == ETFRule()
    assert rules.resolve("159915.SZ", date(2020, 8, 24)).limit_pct == 0.20
    assert rules.resolve("159920.SZ", date(2015, 1, 16)).sell_lag_sessions == 1
    assert rules.resolve("159920.SZ", date(2015, 1, 19)).sell_lag_sessions == 0
    assert rules.resolve("518880.SH", date(2013, 7, 26)) == ETFRule()
    assert rules.resolve("518880.SH", date(2013, 7, 29)).sell_lag_sessions == 0
    assert rules.resolve("511990.SH", date(2013, 12, 6)) == ETFRule()
    assert rules.resolve("511990.SH", date(2013, 12, 9)).sell_lag_sessions == 0
    assert rules.resolve("588200.SH", date(2026, 11, 2)).limit_pct == 0.20
    assert rules.resolve("159955.SZ", date(2022, 11, 29)).limit_pct == 0.20
    assert rules.resolve("159955.SZ", date(2022, 11, 30)) == ETFRule()
    assert rules.resolve("588490.SH", TODAY - timedelta(days=1)) == ETFRule()
    assert rules.resolve("588999.SH", TODAY) == ETFRule()
    assert rules.resolve("160125.SZ", TODAY) == ETFRule()  # LOF
    old = numpy_price_limit_matrix(
        [date(2025, 1, 6)], ["510300.SH", "600001.SH"], ["ST ETF", "ST股票"]
    )
    np.testing.assert_allclose(old[0], [0.10, 0.05])


def test_override_dates_fields_and_directories_are_independent(tmp_path, monkeypatch, session):
    monkeypatch.setattr("app.config.settings.data_dir", tmp_path)
    rows = [
        {
            "symbol": GOLD,
            "effective_from": "2026-12-18",
            "effective_to": "2026-12-19",
            "limit_pct": 0.20,
        },
        {"symbol": GOLD, "effective_from": "2026-12-19", "sell_lag_sessions": 1},
        {"symbol": STAR, "effective_from": "2026-12-18", "sell_lag_sessions": 0},
    ]
    (tmp_path / "etf_trading_rules.json").write_text(json.dumps(rows))
    rule = etf_rules(tmp_path)
    assert rule.resolve(GOLD, TODAY) == ETFRule(0, 0.2)
    assert rule.resolve(GOLD, TODAY + timedelta(days=1)) == ETFRule(1, 0.2)
    assert rule.resolve(GOLD, TODAY + timedelta(days=2)) == ETFRule()
    assert rule.resolve(STAR, TODAY) == ETFRule(0, 0.2)
    assert etf_rules(tmp_path / "other").resolve(STAR, TODAY) == ETFRule(1, 0.2)
    assert paper.create_order(tmp_path, STAR, "buy", qty=100)[0]
    assert paper.evaluate_intraday(tmp_path, {STAR: 1.1}, reference_prices={STAR: 1.0})
    assert paper.sell_capacity(tmp_path, STAR) == (100, 0)
    dates = [TODAY - timedelta(days=1), TODAY, TODAY + timedelta(days=2)]
    frame = pl.DataFrame({"symbol": [GOLD] * 3, "date": dates})
    rates = frame.select(polars_price_limit_pct(pl.col("symbol"), pl.col("date"), pl.lit(False)))
    assert rates.to_series().to_list() == [0.1, 0.2, 0.1]
    np.testing.assert_allclose(
        numpy_price_limit_matrix(dates, [GOLD], ["黄金ETF"])[:, 0], [0.1, 0.2, 0.1]
    )


@pytest.mark.parametrize(
    "bad", [{"sell_lag_sessions": False}, {"limit_pct": 20}, {"sell_lag_sessions": 1}]
)
def test_bad_or_overlapping_file_cannot_partially_enable_same_day(tmp_path, bad, caplog):
    base = {"symbol": STAR, "effective_from": "2026-12-18"}
    (tmp_path / "etf_trading_rules.json").write_text(
        json.dumps([{**base, "sell_lag_sessions": 0}, {**base, **bad}])
    )
    assert etf_rules(tmp_path).resolve(STAR, TODAY) == ETFRule(1, 0.2)
    assert "使用内置名单" in caplog.text


def test_price_lock_uses_fund_tick_and_actual_limit(tmp_path, session):
    from app.indicators.pipeline import compute_limit_signals

    def prices(symbol, close):
        return [
            {
                "symbol": symbol,
                "date": TODAY - timedelta(days=1 - i),
                "close": px,
                "raw_close": px,
                "open": px,
                "high": px,
                "low": px,
                "volume": 100.0,
            }
            for i, px in enumerate([1.005, close])
        ]

    bars = pl.DataFrame(prices(STAR, 1.205) + prices("159915.SZ", 1.206) + prices(GOLD, 0.905))
    inst = bars.select("symbol").unique().with_columns(pl.lit("ETF").alias("name"))
    market = load_market_data_matrix_from_daily_panel(
        bars,
        TODAY - timedelta(days=1),
        TODAY,
        field_columns={"raw_close", "price_limit_pct"},
        instruments=inst,
    )
    assert market.limit_up_locked[-1].sum() == 1
    assert market.limit_down_locked[-1].sum() == 1
    assert sorted(bars.select(polars_tick_scale()).to_series().to_list()) == [1000] * 6
    signals = compute_limit_signals(bars, inst, needed={"limit_up_price", "limit_down_price"})
    row = signals.filter((pl.col("symbol") == STAR) & (pl.col("date") == TODAY)).row(0, named=True)
    assert row["limit_up_price"] == pytest.approx(1.2055)
    assert row["limit_down_price"] == pytest.approx(0.8045)
    order, _ = paper.create_order(tmp_path, STAR, "buy", qty=100)
    assert not paper.evaluate_intraday(tmp_path, {STAR: 1.206}, reference_prices={STAR: 1.005})
    assert "涨停" in paper.get_order(tmp_path, order["id"])["reason"]
    assert paper.create_order(tmp_path, STAR, "buy", qty=100)[0]
    assert paper.evaluate_intraday(tmp_path, {STAR: 1.205}, reference_prices={STAR: 1.005})


def test_etf_only_snapshot_rejects_stale_and_pre_order_prices(tmp_path, monkeypatch, session):
    service = quote_service.QuoteService()
    service.set_app_state(
        SimpleNamespace(repo=SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path)))
    )
    monkeypatch.setattr(service, "get_enriched_today", lambda: (pl.DataFrame(), None))
    monkeypatch.setattr(service, "_maybe_send_system_notifications", lambda *_: None)
    monkeypatch.setattr(service, "_maybe_send_paper_webhook", lambda *_: None)
    paper.create_order(tmp_path, GOLD, "buy", qty=100)
    stamp = int(session.timestamp() * 1000)
    for ts in (None, stamp - 86400000, stamp - 1, stamp + 60000, stamp):
        frame = pl.DataFrame(
            {
                "symbol": [GOLD],
                "date": [TODAY],
                "close": [7.597],
                "prev_close": [7.557],
                "quote_ts": [ts],
            }
        )
        service._evaluate_monitors(pl.DataFrame(), None, frame)
        assert len(paper.load_fills(tmp_path)) == int(ts == stamp)


def test_etf_auto_exit_uses_available_lots_despite_entry_cooldown(tmp_path, session):
    paper_auto.create_auto_rule(
        tmp_path,
        {
            "name": "跟单",
            "match_kind": "strategy",
            "match_id": "demo",
            "side": "auto",
            "size_mode": "fixed_amount",
            "size_value": 1000,
            "order_type": "market",
            "cooldown_days": 5,
        },
    )
    event = {
        "asset_type": "etf",
        "symbol": GOLD,
        "price": 7.50,
        "source": "strategy",
        "strategy_id": "demo",
    }
    for signal in ("buy_signal", "sell_signal"):
        events = [dict(event, type=signal)]
        assert len(paper_auto.on_rule_events(tmp_path, events)) == 1
        assert not paper_auto.on_rule_events(tmp_path, events)
        assert paper.evaluate_intraday(tmp_path, {GOLD: 7.50})
    assert paper.sell_capacity(tmp_path, GOLD) is None


def test_new_etf_order_before_instrument_refresh(tmp_path, session):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.paper import router

    api = FastAPI()
    api.include_router(router)
    api.state.repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path), resolve_asset_type=lambda _: "stock"
    )
    with TestClient(api) as client:
        payload = {"symbol": " 588490.sh ", "side": "buy", "qty": 100, "ref_price": 1.12}
        response = client.post("/api/paper/orders", json=payload)
        assert response.status_code == 200
        order = response.json()["order"]
        assert order["asset_type"] == "etf" and order["symbol"] == "588490.SH"
        assert paper.evaluate_intraday(
            tmp_path, {"588490.SH": 1.12}, reference_prices={"588490.SH": 1.0}
        )
        assert client.post("/api/paper/orders", json={**payload, "side": "sell"}).status_code == 400


def test_zero_volume_and_late_quote_then_resume(tmp_path, session, monkeypatch):
    from app.repository import DataStore, KlineRepository

    symbol = "513100.SH"
    repo = KlineRepository(DataStore(tmp_path))
    repo.save_etf_instruments(pl.DataFrame({"symbol": [symbol], "name": ["纳指ETF"]}))
    service = quote_service.QuoteService()
    service.set_repo(repo)
    service.set_app_state(SimpleNamespace(repo=repo))
    monkeypatch.setattr(quote_service, "_persist_last_fetch", lambda *a: None)
    for name in (
        "_maybe_send_system_notifications",
        "_maybe_send_paper_webhook",
        "_flush_pending_to_disk",
    ):
        monkeypatch.setattr(service, name, lambda *a, **kw: None)
    assert paper.create_order(tmp_path, symbol, "buy", qty=100)[0]
    for offset, volume in ((0, 0), (180, 1000), (181, 1000)):
        now = session + timedelta(seconds=offset)
        monkeypatch.setattr(quote_service, "cn_now", lambda now=now: now)
        stamp = session if offset == 180 else now
        record = {
            "symbol": symbol,
            "timestamp": int(stamp.timestamp() * 1000),
            "last_price": 2.162,
            "prev_close": 2.108,
            "open": 2.155,
            "high": 2.163,
            "low": 2.155,
            "volume": volume,
            "amount": volume * 216.2,
        }
        snapshot = service._process_full_market_records([record], t0=0.0, now_ts=0.0)
        service._evaluate_monitors(*snapshot)
        assert len(paper.load_fills(tmp_path)) == int(offset == 181)
    assert paper.sell_capacity(tmp_path, symbol) == (100, 0)


def test_etf_slippage_rounds_only_once(tmp_path, session):
    paper.update_settings(tmp_path, slippage_bps=5)
    assert paper.create_order(tmp_path, GOLD, "buy", qty=100)[0]
    assert paper.evaluate_intraday(tmp_path, {GOLD: 0.999})
    assert paper.load_fills(tmp_path)[0]["price"] == 0.999
