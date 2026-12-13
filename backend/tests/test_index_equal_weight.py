"""指数日内分时等权黄线聚合与设置开关契约测试。"""
from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import indices
from app.api import settings as settings_api
from app.repository import DataStore, KlineRepository
from app.services import index_equal_weight, preferences


@pytest.fixture
def isolated_data(monkeypatch, tmp_path):
    """隔离 data_dir 到 tmp_path，清理缓存避免用例互相污染。"""
    index_equal_weight.clear_cache()
    indices._index_minute_cache.clear()
    preferences._invalidate_cache()
    monkeypatch.setattr("app.config.settings.data_dir", tmp_path)
    yield tmp_path
    index_equal_weight.clear_cache()
    indices._index_minute_cache.clear()
    preferences._invalidate_cache()


def _seed_market_data(data_dir):
    daily_dir = data_dir / "kline_daily" / "date=2026-12-07"
    daily_dir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": ["600519.SH", "688001.SH", "000001.SZ", "300750.SZ"],
        "close": [100.0, 50.0, 10.0, 200.0],
    }).write_parquet(daily_dir / "part.parquet")

    minute_dir = data_dir / "kline_minute" / "date=2026-12-08"
    minute_dir.mkdir(parents=True, exist_ok=True)
    t1 = datetime(2026, 12, 8, 9, 30)
    t2 = datetime(2026, 12, 8, 9, 31)
    pl.DataFrame({
        "symbol": [
            "600519.SH", "600519.SH",
            "688001.SH", "688001.SH",
            "000001.SZ", "000001.SZ",
            "300750.SZ", "300750.SZ",
        ],
        "datetime": [t1, t2, t1, t2, t1, t2, t1, t2],
        # pct:
        #   600519.SH -> +1%, +2%
        #   688001.SH -> +3%, +4%
        #   000001.SZ -> -1%, -2%
        #   300750.SZ -> +5%, +6%
        "close": [101.0, 102.0, 51.5, 52.0, 9.9, 9.8, 210.0, 212.0],
        "amount": [1e6] * 8,
    }).write_parquet(minute_dir / "part.parquet")


def test_equal_weight_scope_filtering_and_prev_close(isolated_data):
    _seed_market_data(isolated_data)
    # 000001.SH -> 600519(+1%/+2%) & 688001(+3%/+4%) => 均值 +2.0% / +3.0%
    sh_rows = index_equal_weight.get_index_equal_weight_intraday(isolated_data, "000001.SH", "2026-12-08")
    assert [r["pct"] for r in sh_rows] == pytest.approx([0.02, 0.03], abs=1e-6)
    # 399001.SZ -> 000001(-1%/-2%) & 300750(+5%/+6%) => 均值 +2.0% / +2.0%
    sz_rows = index_equal_weight.get_index_equal_weight_intraday(isolated_data, "399001.SZ", "2026-12-08")
    assert [r["pct"] for r in sz_rows] == pytest.approx([0.02, 0.02], abs=1e-6)
    # 399006.SZ -> 仅 300750 => +5% / +6%
    cy_rows = index_equal_weight.get_index_equal_weight_intraday(isolated_data, "399006.SZ", "2026-12-08")
    assert [r["pct"] for r in cy_rows] == pytest.approx([0.05, 0.06], abs=1e-6)
    # 000680.SH -> 仅 688001 => +3% / +4%
    kc_rows = index_equal_weight.get_index_equal_weight_intraday(isolated_data, "000680.SH", "2026-12-08")
    assert [r["pct"] for r in kc_rows] == pytest.approx([0.03, 0.04], abs=1e-6)
    # 不存在分区的日期静默返回空列表
    assert index_equal_weight.get_index_equal_weight_intraday(isolated_data, "000001.SH", "2026-12-01") == []


def test_equal_weight_reads_pending_minutes(isolated_data):
    _seed_market_data(isolated_data)
    day = date(2026, 12, 8)
    repo = KlineRepository(DataStore(isolated_data))
    bars = pl.DataFrame({"symbol": ["600519.SH"], "datetime": [datetime(2026, 12, 8, 9, 32)], "close": [103.]})
    with repo._write_lock:
        repo.stage_stock_minutes(day, bars, raw_basis=False)
    rows = index_equal_weight.get_index_equal_weight_intraday(
        isolated_data, "000001.SH", day.isoformat(), pending=repo.get_pending_stock_minutes(day),
    )
    assert rows[-1] == {"datetime": "2026-12-08 09:32:00", "pct": .03}


def test_preference_and_index_minute_endpoint_respects_toggle(isolated_data, monkeypatch):
    _seed_market_data(isolated_data)

    app = FastAPI()
    app.include_router(settings_api.router)
    app.include_router(indices.router)

    repo = MagicMock()
    repo.store = SimpleNamespace(data_dir=isolated_data)
    repo.get_pending_stock_minutes.return_value = None
    repo.get_index_instruments.return_value = pl.DataFrame({"symbol": ["000001.SH"], "name": ["上证指数"]})
    repo.get_index_daily.return_value = pl.DataFrame({
        "date": [date(2026, 12, 7)],
        "close": [3300.0],
    })
    app.state.repo = repo
    app.state.capabilities = MagicMock()

    monkeypatch.setattr(indices, "cn_today", lambda: date(2026, 12, 8))
    monkeypatch.setattr(indices.trading_day, "is_trading_day", lambda: True)
    monkeypatch.setattr(indices.preferences, "get_minute_data_provider", lambda: "tickflow")
    monkeypatch.setattr(
        indices.kline_sync,
        "fetch_minute_single",
        lambda *_a, **_k: pl.DataFrame({
            "datetime": [datetime(2026, 12, 8, 9, 30), datetime(2026, 12, 8, 9, 31)],
            "close": [3305.0, 3310.0],
        }),
    )

    client = TestClient(app)

    # 默认开启
    assert client.get("/api/settings/preferences").json()["index_intraday_equal_weight_enabled"] is True

    # equal_weight 未传时保持原有精简结构
    plain = client.get("/api/index/minute?symbol=000001.SH").json()
    assert "equal_weight_rows" not in plain

    # equal_weight=true 且开关开启 -> 返回黄线序列和 prev_close
    ew_on = client.get("/api/index/minute?symbol=000001.SH&equal_weight=true").json()
    assert ew_on["equal_weight_enabled"] is True
    assert ew_on["prev_close"] == pytest.approx(3300.0)
    assert [r["pct"] for r in ew_on["equal_weight_rows"]] == pytest.approx([0.02, 0.03], abs=1e-6)

    # 个股分钟数据异常时，指数分时和昨收仍然可用。
    repo.get_pending_stock_minutes.side_effect = OSError("minute partition unavailable")
    degraded = client.get("/api/index/minute?symbol=000001.SH&equal_weight=true").json()
    assert degraded["rows"] == plain["rows"]
    assert degraded["prev_close"] == ew_on["prev_close"]
    assert degraded["equal_weight_rows"] == []
    repo.get_pending_stock_minutes.reset_mock()

    # 在设置中关闭开关
    put_res = client.put(
        "/api/settings/preferences/index-intraday-equal-weight",
        json={"index_intraday_equal_weight_enabled": False},
    )
    assert put_res.status_code == 200
    assert put_res.json()["index_intraday_equal_weight_enabled"] is False
    assert client.get("/api/settings/preferences").json()["index_intraday_equal_weight_enabled"] is False

    # 关闭后不再返回等权黄线序列
    ew_off = client.get("/api/index/minute?symbol=000001.SH&equal_weight=true").json()
    assert ew_off["equal_weight_enabled"] is False
    assert ew_off["equal_weight_rows"] == []
    repo.get_pending_stock_minutes.assert_not_called()
