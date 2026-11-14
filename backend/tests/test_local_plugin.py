"""local 插件最小测试: mock httpx 验证契约适配 (无网络/无 :3021 依赖)。

覆盖点 (原 local/master test_local_provider.py 的 v0.3.36 插件版):
- daily/adj_factor/minute/financial 响应 → canonical 帧;
- realtime → list[dict] canonical record (含北京墙钟 → epoch ms timestamp);
- 失败语义: 合法空 ("no data:") → 空 df; 请求失败 → ProviderRequestError;
- realtime 软失败 [] ; availability 探活。
"""
from __future__ import annotations

import datetime as dt

import httpx
import polars as pl
import pytest

from app.data_providers.base import ProviderRequestError
from app.plugins.local import provider as lp
from app.plugins.local.provider import LocalDatasourceProvider, availability

_DAILY_ROWS = [
    {"symbol": "000711.SZ", "date": "2026-11-06", "open": 10.0, "high": 10.5,
     "low": 9.9, "close": 10.2, "volume": 12345.0, "amount": 1.2e6},
    {"symbol": "000711.SZ", "date": "2026-11-07", "open": 10.2, "high": 10.6,
     "low": 10.1, "close": 10.4, "volume": 15000.0, "amount": 1.5e6},
]
_ADJ_ROWS = [{"symbol": "000711.SZ", "trade_date": "2026-11-06", "ex_factor": 1.5}]
_MINUTE_ROWS = [
    {"symbol": "000711.SZ", "datetime": "2026-11-06 09:31:00", "open": 10.0,
     "high": 10.1, "low": 9.9, "close": 10.0, "volume": 100.0, "amount": 100000.0},
]
_FIN_ROWS = [
    {"symbol": "600519.SH", "report_date": "2026-09-30", "eps": 12.34},
]
_REALTIME_ROWS = [
    {"symbol": "000711.SZ", "name": "本地样例", "snap_time": "2026-11-07 10:00:00",
     "last_price": 10.2, "prev_close": 10.0, "open": 10.0, "high": 10.5, "low": 9.9,
     "volume": 12345.0, "amount": 1.2e6, "change_pct": 0.02, "change_amount": 0.2,
     "amplitude": 0.06, "turnover_rate": 0.05},
]


def _routes_handler(routes: dict[str, list]):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path not in routes:
            return httpx.Response(404, json={"data": [], "error": "not found"})
        return httpx.Response(200, json={"data": routes[path], "error": None})
    return handler


def _provider(routes: dict[str, list]) -> LocalDatasourceProvider:
    p = LocalDatasourceProvider()
    p._client = httpx.Client(  # noqa: SLF001 测试注入 MockTransport
        transport=httpx.MockTransport(_routes_handler(routes)), timeout=3.0)
    return p


def test_config_shim_declares_datasets():
    datasets = LocalDatasourceProvider().config.datasets
    assert set(datasets) == {"daily", "adj_factor", "minute", "realtime", "financial"}
    assert LocalDatasourceProvider().name == "local"


def test_get_daily_ok():
    df = _provider({"/daily": _DAILY_ROWS}).get_daily(
        ["000711.SZ"], None, None, asset_type="stock")
    assert len(df) == 2
    assert set(df.columns) >= {"symbol", "date", "open", "close", "volume", "amount"}
    assert df.schema["date"] == pl.Date
    assert (df["symbol"] == "000711.SZ").all()


def test_get_adj_factors_ok():
    df = _provider({"/adj_factor": _ADJ_ROWS}).get_adj_factors(
        ["000711.SZ"], None, None, asset_type="stock")
    assert df["ex_factor"].to_list() == [1.5]


def test_get_minute_ok():
    df = _provider({"/minute": _MINUTE_ROWS}).get_minute(
        ["000711.SZ"], None, None, asset_type="stock", freq="1m")
    assert len(df) == 1
    assert str(df.schema["datetime"]).startswith("Datetime")


def test_empty_result_returns_empty_df():
    df = _provider({"/daily": []}).get_daily(["000711.SZ"], None, None, asset_type="stock")
    assert isinstance(df, pl.DataFrame) and df.is_empty()


def test_db_error_raises_request_error():
    p = _provider({})
    p._client = httpx.Client(  # noqa: SLF001 库级失败: data 空且 error 非 "no data:"
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, json={"data": [], "error": "IO Error: db locked"})),
        timeout=3.0)
    with pytest.raises(ProviderRequestError):
        p.get_daily(["000711.SZ"], None, None, asset_type="stock")


def test_unreachable_raises_for_daily_soft_for_realtime():
    p = LocalDatasourceProvider()
    p._client = httpx.Client(  # noqa: SLF001 连接拒绝 → 明确失败
        transport=httpx.MockTransport(
            lambda request: (_ for _ in ()).throw(httpx.ConnectError("refused"))),
        timeout=3.0)
    with pytest.raises(ProviderRequestError):
        p.get_daily(["000711.SZ"], None, None, asset_type="stock")
    assert p.get_realtime() == []


def test_get_realtime_record_shape():
    rows = _provider({"/realtime": _REALTIME_ROWS}).get_realtime()
    assert len(rows) == 1
    rec = rows[0]
    assert rec["symbol"] == "000711.SZ"
    assert rec["change_pct"] == 0.02  # 小数制透传
    assert rec["session"] is None
    # 北京墙钟 2026-11-07 10:00:00 → epoch ms (UTC+8)
    expected = int(dt.datetime(2026, 11, 7, 10, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=8))).timestamp() * 1000)
    assert rec["timestamp"] == expected


def test_get_financials_maps_period_end():
    df = _provider({"/financial": _FIN_ROWS}).get_financials("metrics", ["600519.SH"])
    assert "period_end" in df.columns
    assert df["period_end"].to_list() == [dt.date(2026, 9, 30)]
    assert df["eps"].to_list() == [12.34]


def test_availability(monkeypatch):
    monkeypatch.setattr(lp, "_http_get_json", lambda url, timeout: {"ok": True})
    assert availability() == (True, "ok")
    monkeypatch.setattr(lp, "_http_get_json", lambda url, timeout: {"ok": False, "error": "db missing"})
    ok, reason = availability()
    assert not ok and "healthz" in reason
    def _boom(url, timeout):
        raise httpx.ConnectError("refused")
    monkeypatch.setattr(lp, "_http_get_json", _boom)
    ok, reason = availability()
    assert not ok and "不可达" in reason
