"""资金起量监控 API 契约测试 — 扫描/历史/监控池与参数校验。"""
from __future__ import annotations

import math
from datetime import date, timedelta
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import capital_entry as capital_entry_api
from app.services import preferences


def _series(symbol: str, closes: list[float], volumes: list[float]) -> list[dict]:
    return [
        {
            "symbol": symbol,
            "date": date(2026, 1, 1) + timedelta(days=i),
            "open": c, "high": c * 1.01, "low": c * 0.99, "close": c,
            "volume": v, "amount": v * 10,
        }
        for i, (c, v) in enumerate(zip(closes, volumes, strict=True))
    ]


def _market_frame() -> pl.DataFrame:
    n = 80
    wave = [10 + 0.3 * math.sin(i / 3) for i in range(n - 1)]
    rows = (
        _series("CONF", [*wave, 10.45], [100.0] * (n - 1) + [200.0])
        + _series("SPIKE", [*wave, 10.45], [100.0] * (n - 1) + [600.0])
    )
    return pl.DataFrame(rows).with_columns(pl.col("date").cast(pl.Date))


class _FakeRepo:
    store = SimpleNamespace(data_dir=None)

    def __init__(self, df: pl.DataFrame):
        self._df = df

    def get_enriched_range(self, start, end, columns=None):
        subset = self._df.filter((pl.col("date") >= start) & (pl.col("date") <= end))
        return subset.select(columns or subset.columns)

    def get_enriched_latest(self):
        return self._df.group_by("symbol").last(), self._df["date"].max()

    def get_instruments(self):
        return pl.DataFrame({"symbol": ["CONF"], "name": ["确认股"]})

    def get_daily(self, symbol, start, end, columns=None):
        subset = self._df.filter(
            (pl.col("symbol") == symbol) & (pl.col("date") >= start) & (pl.col("date") <= end)
        )
        return subset.select(columns or subset.columns)


@pytest.fixture(autouse=True)
def _isolated_preferences(tmp_path, monkeypatch):
    monkeypatch.setattr(preferences, "_path", lambda: tmp_path / "preferences.json")
    preferences._invalidate_cache()
    yield
    preferences._invalidate_cache()


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(capital_entry_api.router)
    app.state.repo = _FakeRepo(_market_frame())
    return TestClient(app)


def test_scan_contract(client: TestClient):
    response = client.get("/api/capital-entry/scan")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["as_of"] == "2026-03-21"
    assert body["price_basis"] == "daily_close"
    assert body["counts"] == {"confirmed": 1, "watch": 0, "vetoed": 1}
    assert {row["symbol"] for row in body["rows"]} == {"CONF", "SPIKE"}
    assert "按最新日线收盘数据计算" in body["data_note"]


def test_scan_status_filter_and_invalid_status(client: TestClient):
    ok = client.get("/api/capital-entry/scan", params={"status": "confirmed"})
    assert ok.status_code == 200, ok.text
    assert [row["symbol"] for row in ok.json()["rows"]] == ["CONF"]
    bad = client.get("/api/capital-entry/scan", params={"status": "unknown"})
    assert bad.status_code == 422


def test_history_contract(client: TestClient):
    response = client.get("/api/capital-entry/history/CONF")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["symbol"] == "CONF" and body["name"] == "确认股"
    assert body["rows"] and body["rows"][-1]["status"] == "confirmed"


def test_watch_pool_contract(client: TestClient):
    assert client.get("/api/capital-entry/watch-pool").json() == {"symbols": []}
    saved = client.put(
        "/api/capital-entry/watch-pool",
        json={"symbols": ["600000.sh", "600000.SH", "000001.SZ"]},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json() == {"symbols": ["600000.SH", "000001.SZ"]}
    assert client.get("/api/capital-entry/watch-pool").json() == {"symbols": ["600000.SH", "000001.SZ"]}
    assert client.get("/api/capital-entry/scan", params={"pool_only": True}).json()["rows"] == []
