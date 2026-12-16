from datetime import date
from types import SimpleNamespace

import polars as pl
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import screener
from app.repository import enriched_dirname
from app.services.daily_health import DailyIntegrityError


def test_calendar_uses_asset_partitions_live_snapshot_and_announced_closures(tmp_path, monkeypatch):
    today = date(2026, 10, 12)
    monkeypatch.setattr(screener, "cn_today", lambda: today)
    rows = pl.DataFrame({"date": [today], "close": [10.]})

    def latest(asset_type, *, refresh):
        assert refresh is False
        return (rows, today) if asset_type == "stock" else (pl.DataFrame(), today)

    app = FastAPI()
    app.include_router(screener.router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path), get_enriched_latest_asset=latest)
    client = TestClient(app)
    for asset, days in {
        "stock": ["2023-12-29", "2026-09-30", "2026-10-01", "2026-10-10", "2026-10-13"],
        "etf": ["2026-10-09"],
    }.items():
        for day in days:
            part = tmp_path / enriched_dirname(asset) / f"date={day}"
            part.mkdir(parents=True)
            rows.with_columns(pl.lit(date.fromisoformat(day)).alias("date")).write_parquet(part / "part.parquet")
    # 目录已建但行情文件尚未发布。
    (tmp_path / enriched_dirname("stock") / "date=2026-10-08").mkdir()

    endpoint = "/api/screener/trading-dates"
    stock = client.get(endpoint).json()
    assert stock["available_dates"] == ["2023-12-29", "2026-09-30", "2026-10-12"]
    assert "2026-10-01" in stock["holiday_dates"]
    assert "2026-10-08" not in stock["holiday_dates"]
    assert client.get(endpoint, params={"asset_type": "etf"}).json()["available_dates"] == ["2026-10-09"]
    assert client.get(endpoint, params={"asset_type": "other"}).status_code == 422

    def unavailable(*args, **kwargs):
        raise DailyIntegrityError("最新行情待修补")

    app.state.repo.get_enriched_latest_asset = unavailable
    assert client.get(endpoint).json()["available_dates"] == ["2023-12-29", "2026-09-30"]
