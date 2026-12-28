from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from app.api.watchlist import _with_names
from app.backtest.factor import FactorBatchConfig, FactorConfig
from app.backtest.strategy import StrategyBacktestConfig
from app.strategy import paper


@pytest.mark.parametrize("config,first", [
    (StrategyBacktestConfig, "demo"), (FactorConfig, "close"), (FactorBatchConfig, ["close"]),
])
@pytest.mark.parametrize("asset,expected", [("etf", 0.0), ("stock", 0.001)])
def test_sell_stamp_tax_by_asset(config, first, asset, expected):
    cfg = config(first, None, date(2026, 1, 1), date(2026, 2, 1), commission_pct=0.00025,
                 stamp_tax_pct=0.001, asset_type=asset)
    assert cfg.stamp_tax_pct == expected
    assert cfg.commission_pct == 0.00025


def test_paper_etf_sale_charges_commission_only(tmp_path, monkeypatch):
    day = date(2026, 1, 5)
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    paper.create_account(tmp_path, 100_000, commission_pct=0.00025, stamp_tax_pct=0.001, slippage_bps=0)
    for side in ("buy", "sell"):
        order, err = paper.create_order(tmp_path, "510300.SH", side, asset_type="etf", qty=1000, ref_price=4.002)
        assert err is None
        fill = paper._fill_order(tmp_path, order, 4.002, day.isoformat())
        assert fill["fee"] == 5.0
        day += timedelta(days=1)
    assert paper.get_account(tmp_path)["cash"] == pytest.approx(99_990)


def test_watchlist_returns_assets_even_without_names():
    repo = SimpleNamespace(get_name_map=lambda _: {}, resolve_asset_type=lambda s: "etf" if s == "E" else "stock")
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=repo)))
    rows = _with_names([{"symbol": "E"}, {"symbol": "S"}], request)
    assert [r["asset_type"] for r in rows] == ["etf", "stock"]


def test_clear_minute_preserves_other_asset_and_shared_basis(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import kline
    from app.repository import DataStore, KlineRepository
    from app.services import minute_adjust

    app = FastAPI()
    app.include_router(kline.router)
    app.state.repo = KlineRepository(DataStore(tmp_path))
    minute_adjust.mark_minute_basis_raw(tmp_path)
    stock = tmp_path / "kline_minute/date=2026-01-05"
    etf = tmp_path / "kline_etf_minute/date=2026-01-05"
    stock.mkdir(parents=True)
    etf.mkdir(parents=True)
    with TestClient(app) as client:
        path = "/api/kline/clear_minute"
        assert client.post(path, json={"confirm": True, "asset_type": "index"}).status_code == 400
        assert client.post(path, json={"confirm": True}).status_code == 200
        assert not stock.exists() and etf.exists() and minute_adjust.minute_basis_is_raw(tmp_path)
        stock.mkdir(parents=True, exist_ok=True)
        assert client.post(path, json={"confirm": True, "asset_type": "etf"}).status_code == 200
        assert stock.exists() and not etf.exists() and minute_adjust.minute_basis_is_raw(tmp_path)
