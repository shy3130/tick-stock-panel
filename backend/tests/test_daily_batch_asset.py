"""daily-batch 混合资产分组测试。"""
import datetime as _dt
import json
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import HTTPException

from app.tickflow.repository import DataStore, KlineRepository


@pytest.fixture()
def repo(tmp_path):
    return KlineRepository(DataStore(tmp_path))


def test_daily_batch_groups_index_symbols(repo, monkeypatch):
    from app.api import kline as kline_api

    calls = {"stock_batch": [], "index": []}

    def fake_stock_batch(symbols, start, end, columns=None):
        calls["stock_batch"].append(list(symbols))
        return pl.DataFrame()

    def fake_index_daily(symbol, start, end, columns=None):
        calls["index"].append(symbol)
        return pl.DataFrame({
            "symbol": [symbol], "date": [_dt.date(2026, 7, 24)],
            "open": [1.0], "high": [1.0], "low": [1.0], "close": [1.0], "volume": [1],
        })

    monkeypatch.setattr(repo, "get_daily_batch", fake_stock_batch)
    monkeypatch.setattr(repo, "get_index_daily", fake_index_daily)
    monkeypatch.setattr(repo, "get_index_symbol_set", lambda: {"000001.SH"})
    monkeypatch.setattr(repo, "get_etf_symbol_set", lambda: set())

    state = type("S", (), {"repo": repo})()
    req = type("R", (), {"app": type("A", (), {"state": state})()})()

    out = json.loads(kline_api.get_daily_batch(req, {"symbols": ["600000.SH", "000001.SH"], "days": 12}).body)
    # 本 fixture 每只只回 1 行 (< days), 停牌回补会对不足额标的追加更宽窗口的读取;
    # 分流断言只看首次调用 (股票走批量、指数走逐只)。
    assert calls["stock_batch"][0] == ["600000.SH"]
    assert calls["index"][0] == "000001.SH"
    assert "000001.SH" in out["data"]


# 钉死的北京日期, 不会碰巧等于跑测试那天的 date.today()
_BJ = _dt.date(2026, 3, 2)


def test_daily_batch_window_ends_on_beijing_today(repo, monkeypatch):
    """自选迷你K 的默认截止日必须是北京今天。

    QuoteService 盘中 flush 的当日分区日期是北京交易日。未修复代码用
    date.today() 做窗口右端: 美西主机整个 A 股交易时段、UTC 主机北京
    00:00-08:00, 本地日历日比北京早一天, 今日实时 K 被排除, 迷你蜡烛停在昨天。
    raising=False: 未修复代码没有调用 cn_today, 钉了也不会被用到。
    """
    from app.api import kline as kline_api

    captured: list[tuple[_dt.date, _dt.date]] = []

    def fake_stock_batch(symbols, start, end, columns=None):
        captured.append((start, end))
        return pl.DataFrame({
            "symbol": ["600000.SH"], "date": [_BJ],
            "open": [10.0], "high": [10.6], "low": [9.9], "close": [10.6], "volume": [1.0],
        })

    monkeypatch.setattr(kline_api, "cn_today", lambda: _BJ, raising=False)
    monkeypatch.setattr(repo, "get_daily_batch", fake_stock_batch)
    monkeypatch.setattr(repo, "resolve_asset_type", lambda s: "stock")

    state = type("S", (), {"repo": repo})()
    req = type("R", (), {"app": type("A", (), {"state": state})()})()

    kline_api.get_daily_batch(req, {"symbols": ["600000.SH"], "days": 12})
    assert captured, "应查询日K"
    _start, end = captured[0]
    assert end == _BJ, f"窗口右端必须是北京日期 {_BJ}, 实际 {end} (服务器本地 {_dt.date.today()})"


def test_daily_batch_event_projection_is_opt_in_and_stock_only(repo, monkeypatch):
    from app.api import kline as kline_api

    prices = {"date": [_BJ], "open": [10.0], "high": [11.0], "low": [9.0], "close": [10.5], "volume": [100.0]}
    events = {"signal_limit_up": [False], "signal_limit_down": [False], "signal_broken_limit_up": [True],
              "signal_limit_down_recovery": [False], "raw_low": [9.0], "raw_close": [10.5], "limit_down_price": [9.005]}
    index_calls = []

    def stock_batch(symbols, start, end, columns=None):
        return pl.DataFrame({"symbol": [symbols[0]], **prices, **events}).select(columns)

    def index_daily(symbol, start, end, columns=None):
        index_calls.append(columns)
        return pl.DataFrame({"symbol": [symbol], **prices}).select(columns)

    monkeypatch.setattr(repo, "get_daily_batch", stock_batch)
    monkeypatch.setattr(repo, "get_index_daily", index_daily)
    monkeypatch.setattr(repo, "resolve_asset_type", lambda s: "index" if s == "000001.SH" else "stock")
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=repo)))
    body = {"symbols": ["600000.SH", "000001.SH"], "days": 5}
    plain = json.loads(kline_api.get_daily_batch(req, body).body)["data"]
    assert set(plain["600000.SH"][0]) == {"symbol", *prices}
    colored = json.loads(kline_api.get_daily_batch(req, {**body, "include_events": True}).body)["data"]
    assert {k: colored["600000.SH"][0][k] for k in events} == {k: v[0] for k, v in events.items()}
    assert colored["000001.SH"] == plain["000001.SH"]
    assert all(set(cols) == {"symbol", *prices} for cols in index_calls)


@pytest.mark.parametrize("days", [1, 2, 3, 4, 12, 60])
def test_daily_batch_days_and_historical_cutoff(repo, monkeypatch, days):
    from app.api import kline

    dates = [_BJ - _dt.timedelta(days=i) for i in range(-1, 65)]
    symbol = "600000.SH"
    history = pl.DataFrame({"symbol": [symbol] * len(dates), "date": dates, "close": list(range(len(dates)))})
    monkeypatch.setattr(repo, "resolve_asset_type", lambda _: "stock")
    monkeypatch.setattr(repo, "get_daily_batch", lambda symbols, start, end, columns: history)
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=repo)))
    body = {"symbols": [symbol], "days": days, "as_of": _BJ.isoformat()}
    rows = json.loads(kline.get_daily_batch(req, body).body)["data"][symbol]
    assert [row["date"] for row in rows] == [d.isoformat() for d in sorted(d for d in dates if d <= _BJ)[-days:]]
    with pytest.raises(HTTPException, match="as_of"):
        kline.get_daily_batch(req, {**body, "as_of": "2026-02-30"})


def test_daily_batch_latest_only_reads_same_day_ohlcv_and_events_without_history(repo, monkeypatch):
    from app.api import kline

    symbol = "600000.SH"
    frame = pl.DataFrame({"symbol": [symbol], "date": [_BJ], "open": [10.0], "high": [11.0], "low": [9.8],
                          "close": [10.4], "volume": [42000], "signal_broken_limit_up": [True]})
    monkeypatch.setattr(repo, "resolve_asset_type", lambda _: "stock")
    monkeypatch.setattr(repo, "get_enriched_latest", lambda **kw: (frame, _BJ))
    monkeypatch.setattr(repo, "get_daily_batch", lambda *a, **kw: pytest.fail("实时末根不可回扫历史"))
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=repo)))
    body = {"symbols": [symbol], "days": 1, "latest_only": True, "include_events": True, "as_of": _BJ.isoformat()}
    assert json.loads(kline.get_daily_batch(req, body).body)["data"][symbol] == [{**frame.row(0, named=True), "date": _BJ.isoformat()}]
    for offset in (-1, 1):
        other = {**body, "as_of": (_BJ + _dt.timedelta(days=offset)).isoformat()}
        assert json.loads(kline.get_daily_batch(req, other).body)["data"] == {}


def test_daily_batch_latest_only_skips_cold_caches_for_all_assets(repo, monkeypatch):
    from app.api import kline

    asset_types = {"600000.SH": "stock", "510300.SH": "etf", "000001.SH": "index"}
    monkeypatch.setattr(repo, "resolve_asset_type", asset_types.__getitem__)
    for method in ("_refresh_enriched", "_refresh_etf_enriched", "_refresh_index_enriched",
                   "get_daily_batch", "get_etf_daily", "get_index_daily"):
        monkeypatch.setattr(repo, method, lambda *a, **kw: pytest.fail("轮询空缓存不可触发历史查询或计算"))
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=repo)))
    body = {"symbols": list(asset_types), "as_of": _BJ.isoformat(), "latest_only": True}
    assert json.loads(kline.get_daily_batch(req, body).body)["data"] == {}
