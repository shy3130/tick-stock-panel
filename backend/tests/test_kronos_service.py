"""Kronos 量价预测服务测试: 周期聚合、时间轴、指标与 API 错误映射。"""
from __future__ import annotations

import json
import sys
import time
import types
from datetime import UTC, date, datetime, timedelta

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import kronos as kronos_api
from app.kronos import service


@pytest.fixture(autouse=True)
def _reset_kronos_engine_state():
    service.reset_engine()
    yield
    service.reset_engine()


def _minute_frame(start: datetime, count: int, base: float = 10.0) -> pl.DataFrame:
    rows = []
    for index in range(count):
        moment = start + timedelta(minutes=index)
        rows.append({
            "datetime": moment,
            "open": base + index * 0.01,
            "high": base + 0.02 + index * 0.01,
            "low": base - 0.02 + index * 0.01,
            "close": base + 0.01 + index * 0.01,
            "volume": 100 + index,
            "amount": 1000 + index,
        })
    return pl.DataFrame(rows)


def test_resample_intraday_keeps_lunch_separate():
    morning = _minute_frame(datetime(2026, 12, 14, 11, 26), 5, base=10.0)
    afternoon = _minute_frame(datetime(2026, 12, 14, 13, 1), 5, base=11.0)
    out = service.resample_intraday(pl.concat([morning, afternoon]), 5)

    assert out.height == 2
    assert out["datetime"].to_list() == [
        datetime(2026, 12, 14, 11, 30),
        datetime(2026, 12, 14, 13, 5),
    ]
    # 上午桶不与下午混: 收盘价应来自各自 5 根分钟线
    assert out["close"][0] == pytest.approx(10.05)
    assert out["close"][1] == pytest.approx(11.05)
    assert out["volume"][0] == 100 + 101 + 102 + 103 + 104
    assert out["volume"][1] == 100 + 101 + 102 + 103 + 104


def test_resample_intraday_60m_buckets_end_at_session_break():
    frame = pl.concat([
        _minute_frame(datetime(2026, 12, 14, 9, 31), 120),
        _minute_frame(datetime(2026, 12, 14, 13, 1), 120),
    ])
    out = service.resample_intraday(frame, 60)
    assert out["datetime"].to_list() == [
        datetime(2026, 12, 14, 10, 30),
        datetime(2026, 12, 14, 11, 30),
        datetime(2026, 12, 14, 14, 0),
        datetime(2026, 12, 14, 15, 0),
    ]


def test_resample_daily_to_monthly_uses_last_trading_day():
    daily = pl.DataFrame({
        "date": [date(2026, 1, 5), date(2026, 1, 30), date(2026, 2, 2)],
        "open": [1.0, 2.0, 3.0],
        "high": [2.0, 3.0, 4.0],
        "low": [0.5, 1.5, 2.5],
        "close": [1.5, 2.5, 3.5],
        "volume": [10, 20, 30],
        "amount": [100, 200, 300],
    })
    out = service.resample_daily_to_monthly(daily)
    assert out.height == 2
    assert out["date"].to_list() == [date(2026, 1, 30), date(2026, 2, 2)]
    assert out["open"].to_list() == [1.0, 3.0]
    assert out["close"].to_list() == [2.5, 3.5]
    assert out["volume"].to_list() == [30, 30]
    assert out["amount"].to_list() == [300, 300]


def test_clean_rows_repairs_missing_or_non_finite_prices():
    frame = pl.DataFrame({
        "date": [date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7)],
        "open": [None, float("nan"), 10.0],
        "high": [11.0, float("nan"), 9.0],
        "low": [9.0, 9.0, 12.0],
        "close": [10.0, 10.5, 10.2],
        "volume": [100.0, float("nan"), None],
        "amount": [1000.0, 1050.0, None],
    })
    rows = service._clean_rows(frame)
    assert len(rows) == 3
    assert rows[0]["open"] == pytest.approx(10.0)
    assert rows[1]["high"] >= rows[1]["open"]
    assert rows[2]["high"] == pytest.approx(12.0)
    assert rows[2]["volume"] == 0.0
    assert all(row["low"] <= row["open"] <= row["high"] for row in rows)


def test_future_timestamps_daily_skips_weekend():
    # 2026-12-18 周五 → 下一交易日按工作日近似为周一
    assert service.future_timestamps("1d", "2026-12-18", 2) == ["2026-12-21", "2026-12-22"]


def test_future_timestamps_intraday_starts_next_session():
    out = service.future_timestamps("60m", "2026-12-14T15:00:00", 5)
    assert out == [
        "2026-12-15T10:30:00",
        "2026-12-15T11:30:00",
        "2026-12-15T14:00:00",
        "2026-12-15T15:00:00",
        "2026-12-16T10:30:00",
    ]


def test_future_timestamps_monthly_uses_month_end():
    assert service.future_timestamps("1M", "2026-11-30", 2) == ["2026-12-31", "2027-01-31"]


def test_clip_daily_forecast_applies_board_limit():
    forecast = [
        {"t": "2026-12-15", "open": 130.0, "high": 140.0, "low": 70.0, "close": 80.0,
         "volume": 1.0, "amount": 1.0},
        {"t": "2026-12-16", "open": 80.0, "high": 95.0, "low": 60.0, "close": 90.0,
         "volume": 1.0, "amount": 1.0},
    ]
    out, limits, clipped = service._clip_daily_forecast(forecast, 100.0, "600000.SH", "stock")
    assert limits == [pytest.approx(0.10), pytest.approx(0.10)]
    assert clipped is True
    assert out[0]["high"] == pytest.approx(110.0)
    assert out[0]["low"] == pytest.approx(90.0)
    assert out[0]["close"] == pytest.approx(90.0)
    # 第二根以前一根修正后的收盘 90 为基准: [81, 99], 原 high=95 未超限
    assert out[1]["high"] == pytest.approx(95.0)
    assert out[1]["low"] == pytest.approx(81.0)
    assert out[1]["open"] == pytest.approx(81.0)


def test_clip_daily_forecast_skips_index():
    forecast = [{"t": "2026-12-15", "open": 130.0, "high": 140.0, "low": 70.0,
                 "close": 80.0, "volume": 1.0, "amount": 1.0}]
    out, limits, clipped = service._clip_daily_forecast(forecast, 100.0, "000001.SH", "index")
    assert limits == [None] and clipped is False
    assert out == forecast


def test_clip_daily_forecast_st_main_board_uses_5pct_before_reform_date():
    forecast = [{"t": "2026-06-30", "open": 108.0, "high": 110.0, "low": 99.0,
                 "close": 109.0, "volume": 1.0, "amount": 1.0}]
    out, limits, clipped = service._clip_daily_forecast(
        forecast, 100.0, "600000.SH", "stock", name="*ST测试",
        listing_date=date(2000, 1, 1),
    )
    assert limits == [pytest.approx(0.05)]
    assert clipped is True
    assert out[0]["close"] == pytest.approx(105.0)
    assert out[0]["high"] == pytest.approx(105.0)
    assert out[0]["open"] == pytest.approx(105.0)
    assert out[0]["low"] == pytest.approx(99.0)


def test_clip_daily_forecast_st_main_board_follows_date_boundary():
    forecast = [{"t": "2026-07-06", "open": 106.0, "high": 108.0, "low": 99.0,
                 "close": 107.0, "volume": 1.0, "amount": 1.0}]
    out, limits, clipped = service._clip_daily_forecast(
        forecast, 100.0, "600000.SH", "stock", name="*ST测试",
        listing_date=date(2000, 1, 1),
    )
    assert limits == [pytest.approx(0.10)]
    assert clipped is False
    assert out[0]["close"] == pytest.approx(107.0)


def test_clip_daily_forecast_uses_per_bar_limit_and_chain_rebase():
    forecast = [
        {"t": "2026-07-03", "open": 100.0, "high": 112.0, "low": 99.0, "close": 110.0,
         "volume": 1.0, "amount": 1.0},
        {"t": "2026-07-06", "open": 110.0, "high": 125.0, "low": 100.0, "close": 120.0,
         "volume": 1.0, "amount": 1.0},
    ]
    out, limits, clipped = service._clip_daily_forecast(
        forecast, 100.0, "600000.SH", "stock", name="*ST测试",
        listing_date=date(2000, 1, 1),
    )
    assert limits == [pytest.approx(0.05), pytest.approx(0.10)]
    assert clipped is True
    # 第一根按旧规则 ±5% 收到 105, 第二根以 105 为基准按新规则 ±10% 收到 115.5
    assert out[0]["close"] == pytest.approx(105.0)
    assert out[1]["close"] == pytest.approx(115.5)
    assert out[1]["high"] == pytest.approx(115.5)


def test_clip_daily_forecast_skips_no_limit_days_for_new_listing():
    forecast = [{"t": "2026-06-02", "open": 140.0, "high": 160.0, "low": 90.0,
                 "close": 150.0, "volume": 1.0, "amount": 1.0}]
    out, limits, clipped = service._clip_daily_forecast(
        forecast, 100.0, "600000.SH", "stock", name="新股测试",
        listing_date=date(2026, 6, 1),
    )
    assert limits == [None]
    assert clipped is False
    assert out == forecast


def test_compute_metrics_percent_units_and_volume_ratio():
    history = [
        {"t": str(i), "open": 10.0, "high": 11.0, "low": 9.0,
         "close": 10.0 + i * 0.1, "volume": 100.0, "amount": 1000.0}
        for i in range(5)
    ]
    forecast = [
        {"t": str(i), "open": 11.0, "high": 12.0, "low": 10.0,
         "close": 11.0 + i * 0.1, "volume": 150.0, "amount": 1500.0}
        for i in range(3)
    ]
    metrics = service.compute_metrics(history, forecast)
    assert metrics["change_pct"] == pytest.approx(7.69)
    assert metrics["volume_ratio"] == pytest.approx(1.5)
    assert metrics["volume_state"] == "放量"
    assert metrics["direction"] == "上涨"
    assert metrics["up_bars"] == 3
    assert metrics["down_bars"] == 0


class _FakeRepo:
    def __init__(self, rows: int = 64) -> None:
        self.rows = rows
        self.calls: list[tuple] = []

    def resolve_asset_type(self, symbol: str) -> str:
        return "stock"

    def latest_daily_date(self):
        return service.cn_today()

    def get_instruments_asset(self, asset_type: str):
        return pl.DataFrame()

    def get_name_map(self, symbols: list[str]) -> dict[str, str]:
        return {symbols[0]: "测试股份"}

    def get_daily_asset(self, asset_type, symbol, start, end, columns=None):
        self.calls.append((asset_type, symbol, start, end, columns))
        return pl.DataFrame({
            "date": [date(2026, 1, 1) + timedelta(days=i) for i in range(self.rows)],
            "open": [10.0 + i * 0.01 for i in range(self.rows)],
            "high": [10.2 + i * 0.01 for i in range(self.rows)],
            "low": [9.8 + i * 0.01 for i in range(self.rows)],
            "close": [10.1 + i * 0.01 for i in range(self.rows)],
            "volume": [1000.0] * self.rows,
            "amount": [10000.0] * self.rows,
        })

    def get_minute_by_dates(self, symbols, dates, asset_type):
        return pl.DataFrame()

    def get_minute_range(self, symbols, start, end, asset_type):
        return pl.DataFrame()


def _backtest_repo(rows: int = 80) -> _BacktestRepo:
    return _BacktestRepo(rows)


class _BacktestRepo(_FakeRepo):
    def get_backtest_raw_daily(self, symbols, start, end):
        self.calls.append(("raw", symbols, start, end))
        return pl.DataFrame({
            "symbol": [symbols[0]] * self.rows,
            "date": [date(2026, 1, 1) + timedelta(days=i) for i in range(self.rows)],
            "raw_open": [10.0 + i * 0.1 - 0.05 for i in range(self.rows)],
            "raw_high": [10.0 + i * 0.1 + 0.15 for i in range(self.rows)],
            "raw_low": [10.0 + i * 0.1 - 0.15 for i in range(self.rows)],
            "raw_close": [10.0 + i * 0.1 for i in range(self.rows)],
        })


def test_predict_builds_payload_without_model(monkeypatch):
    repo = _FakeRepo()
    captured = {}

    def fake_inference(bars, timestamps, pred_len, temperature, top_p, sample_count):
        captured["bars"] = len(bars)
        captured["timestamps"] = timestamps
        return [
            {"t": t, "open": 11.0, "high": 11.5, "low": 10.5, "close": 11.2,
             "volume": 1200.0, "amount": 13000.0}
            for t in timestamps
        ]

    monkeypatch.setattr(service, "_run_inference", fake_inference)
    payload = service.predict(repo, "600000.SH", timeframe="1d", lookback=64, pred_len=3)

    assert captured["bars"] == 64
    assert len(captured["timestamps"]) == 3
    assert payload["symbol"] == "600000.SH"
    assert payload["name"] == "测试股份"
    assert payload["asset_type"] == "stock"
    assert payload["timeframe"] == "1d"
    assert payload["timeframe_label"] == "日线"
    assert len(payload["history"]) == 64
    assert len(payload["forecast"]) == 3
    assert payload["metrics"]["last_close"] == pytest.approx(10.73)
    assert payload["analysis"]
    assert "不构成投资建议" in payload["disclaimer"]


class _MinuteRepo(_FakeRepo):
    def get_minute_by_dates(self, symbols, dates, asset_type):
        frames = []
        for day in dates[-2:]:
            start = datetime.combine(day, datetime.min.time()).replace(hour=9, minute=31)
            frames.append(_minute_frame(start, 120))
            afternoon = datetime.combine(day, datetime.min.time()).replace(hour=13, minute=1)
            frames.append(_minute_frame(afternoon, 120, base=11.0))
        return pl.concat(frames)


def test_predict_intraday_resamples_and_limits_lookback(monkeypatch):
    repo = _MinuteRepo()
    captured = {}

    def fake_inference(bars, timestamps, pred_len, temperature, top_p, sample_count):
        captured["times"] = [bar["t"] for bar in bars[:2]]
        captured["count"] = len(bars)
        return [
            {"t": t, "open": 12.0, "high": 12.5, "low": 11.5, "close": 12.2,
             "volume": 1200.0, "amount": 13000.0}
            for t in timestamps
        ]

    monkeypatch.setattr(service, "_run_inference", fake_inference)
    payload = service.predict(repo, "600000.SH", timeframe="5m", lookback=64, pred_len=2)

    assert captured["count"] == 64
    assert payload["history"][-1]["t"].endswith("15:00:00")
    assert all(datetime.fromisoformat(row["t"]).minute % 5 == 0 for row in payload["history"])
    assert len(payload["forecast"]) == 2
    assert payload["metrics"]["volume_ratio"] is not None


def test_predict_rejects_short_history():
    repo = _FakeRepo(rows=service.MIN_CONTEXT - 1)
    with pytest.raises(service.KronosDataError, match="至少需要"):
        service.predict(repo, "600000.SH", timeframe="1d", lookback=64, pred_len=3)


def test_api_status_and_predict(monkeypatch):
    app = FastAPI()
    app.include_router(kronos_api.router)
    app.state.repo = _FakeRepo()

    monkeypatch.setattr(service, "engine_status", lambda: {
        "available": True, "reason": None, "model": "m", "tokenizer": "t",
        "cache_dir": "/tmp", "loaded": False, "device": None,
    })
    captured: dict = {}

    def fake_predict(repo, symbol, **kwargs):
        captured.update(repo=repo, symbol=symbol, kwargs=kwargs)
        return {"symbol": symbol, "ok": True}

    monkeypatch.setattr(service, "predict", fake_predict)

    client = TestClient(app)
    status = client.get("/api/kronos/status")
    assert status.status_code == 200
    assert status.json()["min_context"] == service.MIN_CONTEXT
    assert {item["value"] for item in status.json()["timeframes"]} == set(service.TIMEFRAMES)

    request_body = {
        "symbol": " 600000.sh ", "timeframe": "5m", "lookback": 64, "pred_len": 3,
        "temperature": 0.7, "top_p": 0.8, "sample_count": 4,
    }
    response = client.post("/api/kronos/predict", json=request_body)
    assert response.status_code == 200
    assert response.json() == {"symbol": "600000.SH", "ok": True}
    assert captured["symbol"] == "600000.SH"
    assert captured["kwargs"] == {
        "timeframe": "5m", "lookback": 64, "pred_len": 3,
        "temperature": 0.7, "top_p": 0.8, "sample_count": 4,
    }


def test_api_backtest(monkeypatch):
    app = FastAPI()
    app.include_router(kronos_api.router)
    app.state.repo = _FakeRepo()
    captured: dict = {}

    def fake_backtest(repo, symbol, start_date, end_date, **kwargs):
        captured.update(
            repo=repo, symbol=symbol, start_date=start_date, end_date=end_date, kwargs=kwargs,
        )
        return {"symbol": symbol, "aggregate": {"windows": 2}}

    monkeypatch.setattr(service, "backtest", fake_backtest)
    client = TestClient(app)
    request_body = {
        "symbol": " 600000.sh ",
        "start_date": "2026-01-01",
        "end_date": "2026-03-01",
        "timeframe": "1d",
        "lookback": 120,
        "pred_len": 4,
        "step": 6,
        "temperature": 0.8,
        "top_p": 0.85,
        "sample_count": 2,
        "max_windows": 9,
        "seed": 123,
    }
    response = client.post("/api/kronos/backtest", json=request_body)
    assert response.status_code == 200
    assert response.json()["aggregate"]["windows"] == 2
    assert captured["symbol"] == "600000.SH"
    assert captured["start_date"] == date(2026, 1, 1)
    assert captured["end_date"] == date(2026, 3, 1)
    assert captured["kwargs"] == {
        "timeframe": "1d",
        "lookback": 120,
        "pred_len": 4,
        "step": 6,
        "temperature": 0.8,
        "top_p": 0.85,
        "sample_count": 2,
        "max_windows": 9,
        "seed": 123,
    }


@pytest.mark.parametrize("path,body", [
    ("/api/kronos/predict", {
        "symbol": "   ", "timeframe": "1d", "lookback": 64, "pred_len": 3,
    }),
    ("/api/kronos/backtest", {
        "symbol": "   ", "start_date": "2026-01-01", "end_date": "2026-03-01",
        "lookback": 120, "pred_len": 5, "step": 5,
    }),
])
def test_api_whitespace_symbol_returns_400(path, body):
    app = FastAPI()
    app.include_router(kronos_api.router)
    app.state.repo = _FakeRepo()
    response = TestClient(app).post(path, json=body)
    assert response.status_code == 400
    assert "symbol 不能为空" in response.json()["detail"]


@pytest.mark.parametrize("path,body", [
    ("/api/kronos/predict", {
        "symbol": "600000.SH", "timeframe": "1d", "lookback": 64, "pred_len": 3,
    }),
    ("/api/kronos/backtest", {
        "symbol": "600000.SH", "start_date": "2026-01-01", "end_date": "2026-03-01",
        "lookback": 120, "pred_len": 5, "step": 5,
    }),
])
def test_api_repo_missing_returns_503(path, body):
    app = FastAPI()
    app.include_router(kronos_api.router)
    app.state.repo = None
    response = TestClient(app).post(path, json=body)
    assert response.status_code == 503
    assert "数据仓库尚未就绪" in response.json()["detail"]


@pytest.mark.parametrize("path,body,method_name,prefix", [
    ("/api/kronos/predict", {
        "symbol": "600000.SH", "timeframe": "1d", "lookback": 64, "pred_len": 3,
    }, "predict", "Kronos 预测失败"),
    ("/api/kronos/backtest", {
        "symbol": "600000.SH", "start_date": "2026-01-01", "end_date": "2026-03-01",
        "lookback": 120, "pred_len": 5, "step": 5,
    }, "backtest", "Kronos 回测失败"),
])
def test_api_generic_exception_returns_500(monkeypatch, path, body, method_name, prefix):
    app = FastAPI()
    app.include_router(kronos_api.router)
    app.state.repo = _FakeRepo()

    def boom(*args, **kwargs):
        raise RuntimeError("模拟未预期异常")

    monkeypatch.setattr(service, method_name, boom)
    response = TestClient(app).post(path, json=body)
    assert response.status_code == 500
    detail = response.json()["detail"]
    assert detail == f"{prefix}: 模拟未预期异常"


@pytest.mark.parametrize("error,status_code", [
    (service.KronosDataError("数据不足"), 400),
    (service.KronosUnavailableError("模型未安装"), 503),
])
def test_api_maps_domain_errors(monkeypatch, error, status_code):
    app = FastAPI()
    app.include_router(kronos_api.router)
    app.state.repo = _FakeRepo()

    def boom(*args, **kwargs):
        raise error

    monkeypatch.setattr(service, "predict", boom)
    client = TestClient(app)
    response = client.post("/api/kronos/predict", json={
        "symbol": "600000.SH", "timeframe": "1d", "lookback": 64, "pred_len": 3,
    })
    assert response.status_code == status_code
    assert str(error) in response.json()["detail"]


def test_candidate_origins_respects_interval_and_context():
    bars = [
        {"t": (date(2026, 1, 1) + timedelta(days=i)).isoformat(), "close": 10.0}
        for i in range(20)
    ]
    origins, candidates, sampled = service._candidate_origins(
        bars, date(2026, 1, 5), date(2026, 1, 18), lookback=5, pred_len=2, step=2,
        max_windows=20,
    )
    assert candidates == 12  # index 4..15, 日期在 1/5..1/16 之间
    assert origins == [4, 6, 8, 10, 12, 14]
    assert sampled is False


def test_candidate_origins_samples_over_limit():
    bars = [
        {"t": (date(2026, 1, 1) + timedelta(days=i)).isoformat(), "close": 10.0}
        for i in range(30)
    ]
    origins, candidates, sampled = service._candidate_origins(
        bars, date(2026, 1, 1), date(2026, 2, 1), lookback=5, pred_len=2, step=1,
        max_windows=3,
    )
    assert candidates == 24
    assert sampled is True
    assert len(origins) == 3
    assert origins[0] == 4 and origins[-1] == 27


def test_window_metrics_compares_to_random_walk_baseline():
    forecast = [
        {"t": "2026-01-02", "open": 100, "high": 111, "low": 99, "close": 110, "volume": 150, "amount": 1},
        {"t": "2026-01-03", "open": 110, "high": 121, "low": 109, "close": 120, "volume": 150, "amount": 1},
    ]
    actual = [
        {"t": "2026-01-02", "open": 100, "high": 106, "low": 99, "close": 105, "volume": 100, "amount": 1},
        {"t": "2026-01-03", "open": 105, "high": 116, "low": 104, "close": 115, "volume": 100, "amount": 1},
    ]
    metrics = service._window_metrics(forecast, actual, 100.0)
    assert metrics["mae"] == pytest.approx(5.0)
    assert metrics["mape_pct"] == pytest.approx((5 / 105 + 5 / 115) / 2 * 100, rel=1e-3)
    assert metrics["baseline_mae"] == pytest.approx(10.0)
    assert metrics["predicted_return_pct"] == pytest.approx(20.0)
    assert metrics["actual_return_pct"] == pytest.approx(15.0)
    assert metrics["direction_hit"] is True
    assert metrics["bar_direction_hits"] == 2
    assert metrics["volume_mape_pct"] == pytest.approx(50.0)


def test_backtest_walk_forward_uses_only_past_context(monkeypatch):
    repo = _backtest_repo()
    calls = []

    def fake_inference(bars, timestamps, pred_len, temperature, top_p, sample_count, seed=None):
        calls.append({
            "context_end": bars[-1]["t"],
            "timestamps": timestamps,
            "seed": seed,
            "context_len": len(bars),
        })
        base = float(bars[-1]["close"])
        return [
            {"t": t, "open": base, "high": base * 1.01, "low": base * 0.99,
             "close": base + 0.01 * (i + 1), "volume": 1000.0, "amount": 10000.0}
            for i, t in enumerate(timestamps)
        ]

    monkeypatch.setattr(service, "_run_inference", fake_inference)
    payload = service.backtest(
        repo, "600000.SH", date(2026, 2, 1), date(2026, 3, 15),
        lookback=32, pred_len=3, step=3, max_windows=20, sample_count=1, seed=7,
    )

    assert len(calls) == len(payload["windows"]) >= 5
    assert all(call["context_len"] == 32 for call in calls)
    assert all(call["context_end"] < call["timestamps"][0] for call in calls)
    assert [call["seed"] for call in calls] == list(range(7, 7 + len(calls)))
    assert payload["aggregate"]["windows"] == len(payload["windows"])
    assert len(payload["aggregate"]["step_mape"]) == 3
    assert payload["warnings"]
    assert payload["asset_type"] == "stock"


def test_backtest_applies_st_rule_and_exposes_per_bar_limits(monkeypatch):
    class _StBacktestRepo(_BacktestRepo):
        def get_name_map(self, symbols):
            return {symbols[0]: "*ST测试"}

        def get_instruments_asset(self, asset_type):
            return pl.DataFrame({
                "symbol": ["600000.SH"], "name": ["*ST测试"],
                "listing_date": [date(2000, 1, 1)],
            })

    repo = _StBacktestRepo()

    def fake_inference(bars, timestamps, pred_len, temperature, top_p, sample_count, seed=None):
        base = float(bars[-1]["close"])
        return [
            {"t": t, "open": base, "high": base * 1.09, "low": base,
             "close": base * 1.09, "volume": 1000.0, "amount": 10000.0}
            for t in timestamps
        ]

    monkeypatch.setattr(service, "_run_inference", fake_inference)
    payload = service.backtest(
        repo, "600000.SH", date(2026, 2, 1), date(2026, 2, 20),
        lookback=32, pred_len=2, step=5, max_windows=5,
    )
    assert payload["windows"]
    for window in payload["windows"]:
        assert window["limit_clipped"] is True
        assert window["price_limit_pct"] == 5.0
        assert window["price_limit_pct_by_bar"] == [5.0, 5.0]
    assert any("±5.00%" in warning for warning in payload["warnings"])


def test_backtest_sampling_warning(monkeypatch):
    repo = _backtest_repo()

    def fake_inference(bars, timestamps, pred_len, temperature, top_p, sample_count, seed=None):
        base = float(bars[-1]["close"])
        return [
            {"t": t, "open": base, "high": base, "low": base, "close": base,
             "volume": 1000.0, "amount": 10000.0}
            for t in timestamps
        ]

    monkeypatch.setattr(service, "_run_inference", fake_inference)
    payload = service.backtest(
        repo, "600000.SH", date(2026, 1, 1), date(2026, 3, 21),
        lookback=32, pred_len=2, step=1, max_windows=2,
    )
    assert payload["sampled"] is True
    assert len(payload["windows"]) == 2
    assert payload["candidate_windows"] > 2
    assert any("均匀抽样" in warning for warning in payload["warnings"])


class _MetaRepo(_FakeRepo):
    """可配置日期/元数据的 fake repo, 供新鲜度/涨跌停/日历用例复用。"""

    def __init__(
        self, *, rows: int = 64, end_date: date | None = None,
        latest_daily: date | None = None, name: str = "测试股份",
        listing_date: date | None = None,
    ) -> None:
        super().__init__(rows=rows)
        self.end_date = end_date or service.cn_today()
        self.latest_daily = latest_daily
        self.name = name
        self.listing_date = listing_date

    def latest_daily_date(self):
        return self.latest_daily if self.latest_daily is not None else service.cn_today()

    def get_name_map(self, symbols: list[str]) -> dict[str, str]:
        return {symbols[0]: self.name}

    def get_instruments_asset(self, asset_type: str):
        if self.listing_date is None and self.name == "测试股份":
            return pl.DataFrame()
        return pl.DataFrame({
            "symbol": ["600000.SH"],
            "name": [self.name],
            "listing_date": [self.listing_date],
        })

    def get_daily_asset(self, asset_type, symbol, start, end, columns=None):
        self.calls.append((asset_type, symbol, start, end, columns))
        dates = [self.end_date - timedelta(days=self.rows - 1 - i) for i in range(self.rows)]
        return pl.DataFrame({
            "date": dates,
            "open": [10.0 + i * 0.01 for i in range(self.rows)],
            "high": [10.2 + i * 0.01 for i in range(self.rows)],
            "low": [9.8 + i * 0.01 for i in range(self.rows)],
            "close": [10.1 + i * 0.01 for i in range(self.rows)],
            "volume": [1000.0] * self.rows,
            "amount": [10000.0] * self.rows,
        })


def _forecast_rows_for(timestamps, base: float, *, close_mult: float = 1.0):
    return [
        {
            "t": timestamp, "open": base, "high": base * close_mult + 0.5,
            "low": base - 0.5, "close": base * close_mult,
            "volume": 1000.0, "amount": 10000.0,
        }
        for timestamp in timestamps
    ]


def test_predict_clips_st_main_board_forecast_and_reports_real_limit(monkeypatch):
    monkeypatch.setattr(service, "cn_today", lambda: date(2026, 3, 6))
    monkeypatch.setattr(service, "_local_trading_days", lambda: set())
    repo = _MetaRepo(
        end_date=date(2026, 3, 5), latest_daily=date(2026, 3, 6),
        name="*ST测试", listing_date=date(2000, 1, 1),
    )

    def fake_inference(bars, timestamps, pred_len, temperature, top_p, sample_count):
        base = float(bars[-1]["close"])
        return _forecast_rows_for(timestamps, base, close_mult=1.09)

    monkeypatch.setattr(service, "_run_inference", fake_inference)
    payload = service.predict(repo, "600000.SH", timeframe="1d", lookback=64, pred_len=2)

    base = 10.1 + 63 * 0.01
    assert payload["forecast"][0]["close"] == pytest.approx(round(base * 1.05, 4))
    assert payload["metrics"]["price_limit_pct"] == 5.0
    assert payload["metrics"]["price_limit_pct_by_bar"] == [5.0, 5.0]
    assert payload["metrics"]["limit_clipped"] is True
    assert any("±5.00%" in line for line in payload["analysis"])
    assert not any("±10.00%" in line for line in payload["analysis"])


def test_predict_new_listing_no_limit_window_skips_clip_and_explains(monkeypatch):
    monkeypatch.setattr(service, "cn_today", lambda: date(2026, 3, 6))
    monkeypatch.setattr(service, "_local_trading_days", lambda: set())
    repo = _MetaRepo(
        end_date=date(2026, 3, 5), latest_daily=date(2026, 3, 6),
        name="新股测试", listing_date=date(2026, 3, 5),
    )

    def fake_inference(bars, timestamps, pred_len, temperature, top_p, sample_count):
        base = float(bars[-1]["close"])
        return _forecast_rows_for(timestamps, base, close_mult=1.5)

    monkeypatch.setattr(service, "_run_inference", fake_inference)
    payload = service.predict(repo, "600000.SH", timeframe="1d", lookback=64, pred_len=2)

    base = 10.1 + 63 * 0.01
    assert payload["forecast"][0]["close"] == pytest.approx(round(base * 1.5, 4))
    assert payload["metrics"]["price_limit_pct"] is None
    assert payload["metrics"]["price_limit_pct_by_bar"] == [None, None]
    assert payload["metrics"]["limit_clipped"] is False
    assert any("未施加单日涨跌停限制" in line for line in payload["analysis"])
    assert any("无涨跌幅限制窗口" in line for line in payload["analysis"])


class _MinuteIndexRepo(_MetaRepo):
    def __init__(self, *, daily_rows: int = 5, minute_days: set[date]) -> None:
        super().__init__(rows=daily_rows, end_date=date(2026, 12, 12),
                         latest_daily=date(2026, 12, 15))
        self.minute_days = minute_days
        self.requested_dates: list[date] = []

    def get_minute_by_dates(self, symbols, dates, asset_type):
        self.requested_dates = list(dates)
        frames = []
        for day in dates:
            if day not in self.minute_days:
                continue
            start = datetime.combine(day, datetime.min.time()).replace(hour=9, minute=31)
            frames.append(_minute_frame(start, 240))
        return pl.concat(frames) if frames else pl.DataFrame()


def test_intraday_dates_include_newest_minute_partitions_when_daily_lags(monkeypatch):
    monkeypatch.setattr(service, "cn_today", lambda: date(2026, 12, 15))
    minute_days = {date(2026, 12, 12), date(2026, 12, 13),
                   date(2026, 12, 14), date(2026, 12, 15)}
    repo = _MinuteIndexRepo(minute_days=minute_days)
    bars, _asset = service.load_history(repo, "600000.SH", "1m", 32)

    for day in (date(2026, 12, 12), date(2026, 12, 13),
                date(2026, 12, 14), date(2026, 12, 15)):
        assert day in repo.requested_dates
    assert bars[-1]["t"].startswith("2026-12-15")


def test_intraday_dates_fallback_to_natural_days_when_daily_empty(monkeypatch):
    monkeypatch.setattr(service, "cn_today", lambda: date(2026, 12, 15))

    class _EmptyDailyRepo(_MetaRepo):
        def get_daily_asset(self, asset_type, symbol, start, end, columns=None):
            self.calls.append((asset_type, symbol, start, end, columns))
            return pl.DataFrame()

    repo = _EmptyDailyRepo(rows=0, end_date=date(2026, 12, 15))
    dates = service._intraday_dates(repo, "stock", "600000.SH", 64, service.TIMEFRAMES["5m"])

    assert dates[-1] == date(2026, 12, 15)
    assert dates == [date(2026, 11, 11) + timedelta(days=i) for i in range(35)]


def test_predict_market_freshness_guard_rejects_stale_daily(monkeypatch):
    monkeypatch.setattr(service, "cn_today", lambda: date(2026, 12, 15))
    repo = _MetaRepo(end_date=date(2026, 12, 1), latest_daily=date(2026, 12, 1))
    with pytest.raises(service.KronosDataError, match="日K数据落后 10 个交易日"):
        service.predict(repo, "600000.SH", timeframe="1d", lookback=64, pred_len=2)


def test_predict_market_freshness_guard_accepts_today_and_marks_symbol_stale(monkeypatch):
    monkeypatch.setattr(service, "cn_today", lambda: date(2026, 12, 15))
    monkeypatch.setattr(service, "_local_trading_days", lambda: set())
    repo = _MetaRepo(end_date=date(2026, 12, 10), latest_daily=date(2026, 12, 15))

    def fake_inference(bars, timestamps, pred_len, temperature, top_p, sample_count):
        return _forecast_rows_for(timestamps, float(bars[-1]["close"]))

    monkeypatch.setattr(service, "_run_inference", fake_inference)
    payload = service.predict(repo, "600000.SH", timeframe="1d", lookback=64, pred_len=2)

    assert payload["stale_sessions"] == 3
    assert payload["is_stale"] is True
    assert any(
        "最后一根 K 线日期为 2026-12-10，其后 3 个交易日无新数据" in line
        for line in payload["analysis"]
    )


def test_predict_fresh_market_and_symbol_has_no_stale_flag(monkeypatch):
    monkeypatch.setattr(service, "cn_today", lambda: date(2026, 12, 15))
    monkeypatch.setattr(service, "_local_trading_days", lambda: set())
    repo = _MetaRepo(end_date=date(2026, 12, 15), latest_daily=date(2026, 12, 15))

    def fake_inference(bars, timestamps, pred_len, temperature, top_p, sample_count):
        return _forecast_rows_for(timestamps, float(bars[-1]["close"]))

    monkeypatch.setattr(service, "_run_inference", fake_inference)
    payload = service.predict(repo, "600000.SH", timeframe="1d", lookback=64, pred_len=2)

    assert payload["stale_sessions"] == 0
    assert payload["is_stale"] is False
    assert not any("无新数据" in line for line in payload["analysis"])


def test_predict_monthly_market_stale_guard_also_applies(monkeypatch):
    monkeypatch.setattr(service, "cn_today", lambda: date(2026, 12, 15))
    bars = [
        {"t": "2026-11-30", "open": 10.0, "high": 11.0, "low": 9.0,
         "close": 10.5, "volume": 1000.0, "amount": 10000.0}
        for _ in range(service.MIN_CONTEXT)
    ]
    monkeypatch.setattr(service, "load_history", lambda *args, **kwargs: (bars, "stock"))
    repo = _MetaRepo(latest_daily=date(2026, 12, 1))
    with pytest.raises(service.KronosDataError, match="日K数据落后 10 个交易日"):
        service.predict(repo, "600000.SH", timeframe="1M", lookback=64, pred_len=2)


def test_local_trading_days_scans_dirs_and_fallbacks(tmp_path):
    root = tmp_path / "kline_daily"
    for name in ("date=2026-09-29", "date=2026-09-30", "date=2026-10-08",
                 "date=bad", "notes"):
        (root / name).mkdir(parents=True)
    (root / "date=2026-09-29" / "part.parquet").write_bytes(b"")

    assert service._local_trading_days(tmp_path) == {
        date(2026, 9, 29), date(2026, 9, 30), date(2026, 10, 8),
    }
    assert service._local_trading_days(tmp_path / "missing") == set()


def test_future_timestamps_use_known_local_trading_days_and_skip_holiday():
    known = {
        date(2026, 9, 29), date(2026, 9, 30),
        date(2026, 10, 8), date(2026, 10, 9), date(2026, 10, 12),
    }
    out, source, approx_after = service.future_timestamps_with_info(
        "1d", "2026-09-30", 3, known_days=known,
    )
    assert out == ["2026-10-08", "2026-10-09", "2026-10-12"]
    assert source == "local_known"
    assert approx_after is None

    minute_out, minute_source, minute_approx = service.future_timestamps_with_info(
        "60m", "2026-09-30T15:00:00", 4, known_days=known,
    )
    assert minute_out == [
        "2026-10-08T10:30:00", "2026-10-08T11:30:00",
        "2026-10-08T14:00:00", "2026-10-08T15:00:00",
    ]
    assert minute_source == "local_known"
    assert minute_approx is None


def test_future_timestamps_beyond_known_calendar_marks_approx():
    known = {date(2026, 9, 29), date(2026, 9, 30)}
    out, source, approx_after = service.future_timestamps_with_info(
        "1d", "2026-09-30", 3, known_days=known,
    )
    assert out == ["2026-10-01", "2026-10-02", "2026-10-05"]
    assert source == "weekday_approx"
    assert approx_after == "2026-09-30"


def test_predict_calendar_approximation_visible_in_response_and_analysis(monkeypatch):
    monkeypatch.setattr(service, "cn_today", lambda: date(2026, 9, 30))
    monkeypatch.setattr(
        service, "_local_trading_days",
        lambda: {date(2026, 9, 29), date(2026, 9, 30)},
    )
    repo = _MetaRepo(end_date=date(2026, 9, 30), latest_daily=date(2026, 9, 30))

    def fake_inference(bars, timestamps, pred_len, temperature, top_p, sample_count):
        return _forecast_rows_for(timestamps, float(bars[-1]["close"]))

    monkeypatch.setattr(service, "_run_inference", fake_inference)
    payload = service.predict(repo, "600000.SH", timeframe="1d", lookback=64, pred_len=3)

    assert [bar["t"] for bar in payload["forecast"]] == [
        "2026-10-01", "2026-10-02", "2026-10-05",
    ]
    assert payload["calendar_source"] == "weekday_approx"
    assert payload["calendar_approx_after"] == "2026-09-30"
    assert any(
        "未接入节假日日历，2026-09-30 之后的日期为工作日近似，可能包含休市日" in line
        for line in payload["analysis"]
    )


def test_predict_uses_known_calendar_when_covered(monkeypatch):
    monkeypatch.setattr(service, "cn_today", lambda: date(2026, 9, 30))
    known = {
        date(2026, 9, 29), date(2026, 9, 30),
        date(2026, 10, 8), date(2026, 10, 9), date(2026, 10, 12),
    }
    monkeypatch.setattr(service, "_local_trading_days", lambda: known)
    repo = _MetaRepo(end_date=date(2026, 9, 30), latest_daily=date(2026, 9, 30))

    def fake_inference(bars, timestamps, pred_len, temperature, top_p, sample_count):
        return _forecast_rows_for(timestamps, float(bars[-1]["close"]))

    monkeypatch.setattr(service, "_run_inference", fake_inference)
    payload = service.predict(repo, "600000.SH", timeframe="1d", lookback=64, pred_len=3)

    assert [bar["t"] for bar in payload["forecast"]] == [
        "2026-10-08", "2026-10-09", "2026-10-12",
    ]
    assert payload["calendar_source"] == "local_known"
    assert payload["calendar_approx_after"] is None
    assert not any("未接入节假日日历" in line for line in payload["analysis"])


def test_predict_rejects_short_model_output_with_unavailable_error(monkeypatch):
    monkeypatch.setattr(service, "cn_today", lambda: date(2026, 12, 15))
    monkeypatch.setattr(service, "_local_trading_days", lambda: set())
    repo = _MetaRepo(end_date=date(2026, 12, 15), latest_daily=date(2026, 12, 15))

    def short_inference(bars, timestamps, pred_len, temperature, top_p, sample_count):
        return _forecast_rows_for(timestamps[:-1], float(bars[-1]["close"]))

    monkeypatch.setattr(service, "_run_inference", short_inference)
    with pytest.raises(service.KronosUnavailableError, match="期望 3 根, 实际 2 根"):
        service.predict(repo, "600000.SH", timeframe="1d", lookback=64, pred_len=3)


def test_api_maps_short_model_output_to_503(monkeypatch):
    monkeypatch.setattr(service, "cn_today", lambda: date(2026, 12, 15))
    monkeypatch.setattr(service, "_local_trading_days", lambda: set())
    repo = _MetaRepo(end_date=date(2026, 12, 15), latest_daily=date(2026, 12, 15))

    def short_inference(bars, timestamps, pred_len, temperature, top_p, sample_count):
        return _forecast_rows_for(timestamps[:-1], float(bars[-1]["close"]))

    monkeypatch.setattr(service, "_run_inference", short_inference)
    app = FastAPI()
    app.include_router(kronos_api.router)
    app.state.repo = repo
    client = TestClient(app)
    response = client.post("/api/kronos/predict", json={
        "symbol": "600000.SH", "timeframe": "1d", "lookback": 64, "pred_len": 3,
    })
    assert response.status_code == 503
    assert "期望 3 根, 实际 2 根" in response.json()["detail"]


class _FakeStrictModel:
    def __init__(self, width: int, bias: bool = True) -> None:
        self.width = width
        self.bias = bias
        self._state = {"weight": 0.0, "bias": 0.0}
        self.loaded = None

    def state_dict(self):
        return self._state

    def load_state_dict(self, state_dict, strict=True):
        assert strict is True
        self.loaded = state_dict


def _write_local_model(tmp_path, config, weights=b"weights"):
    local = tmp_path / "local_model"
    local.mkdir()
    (local / "config.json").write_text(json.dumps(config), encoding="utf-8")
    (local / "model.safetensors").write_bytes(weights)
    return local


def test_load_pretrained_local_filters_unknown_config_and_strict_loads(tmp_path, monkeypatch):
    local = _write_local_model(
        tmp_path, {"width": 3, "bias": False, "unknown_extra": 123},
    )
    monkeypatch.setattr(
        service, "_safetensors_load_file",
        lambda path: {"weight": 1.0, "bias": 2.0},
    )

    model = service._load_pretrained(_FakeStrictModel, str(local), tmp_path / "cache")

    assert model.width == 3
    assert model.bias is False
    assert model.loaded == {"weight": 1.0, "bias": 2.0}


def test_load_pretrained_local_reports_missing_config_fields(tmp_path):
    local = _write_local_model(tmp_path, {"bias": False})
    with pytest.raises(service.KronosUnavailableError, match=r"缺少字段.*width"):
        service._load_pretrained(_FakeStrictModel, str(local), tmp_path / "cache")


def test_load_pretrained_local_rejects_missing_and_unexpected_keys(tmp_path, monkeypatch):
    local = _write_local_model(tmp_path, {"width": 3})
    monkeypatch.setattr(
        service, "_safetensors_load_file",
        lambda path: {"weight": 1.0, "extra_weight": 2.0},
    )

    with pytest.raises(service.KronosUnavailableError) as exc_info:
        service._load_pretrained(_FakeStrictModel, str(local), tmp_path / "cache")

    message = str(exc_info.value)
    assert "缺失 1 个键" in message
    assert "多余 1 个键" in message
    assert "bias" in message
    assert "extra_weight" in message


def test_load_pretrained_hf_downloads_files_and_reports_key_mismatch(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    config_path = tmp_path / "config.json"
    weights_path = tmp_path / "model.safetensors"
    config_path.write_text(json.dumps({"width": 4}), encoding="utf-8")
    weights_path.write_bytes(b"weights")
    calls = []

    def fake_download(repo_id, filename, cache_dir, *, revision=None):
        calls.append((repo_id, filename, cache_dir, revision))
        return config_path if filename == "config.json" else weights_path

    monkeypatch.setattr(service, "_download_hf_file", fake_download)
    monkeypatch.setattr(
        service, "_safetensors_load_file",
        lambda path: {"weight": 1.0, "extra_a": 2.0, "extra_b": 3.0},
    )

    with pytest.raises(service.KronosUnavailableError) as exc_info:
        service._load_pretrained(
            _FakeStrictModel, "NeoQuasar/Kronos-small", cache,
        )

    assert [call[1] for call in calls] == ["config.json", "model.safetensors"]
    assert calls[0][2] == cache
    message = str(exc_info.value)
    assert "缺失 1 个键" in message
    assert "多余 2 个键" in message
    assert "bias" in message
    assert "extra_a" in message


def test_load_pretrained_reports_truncated_weight_file(tmp_path, monkeypatch):
    local = _write_local_model(tmp_path, {"width": 3})

    def broken_load(path):
        raise ValueError("truncated safetensors file")

    monkeypatch.setattr(service, "_safetensors_load_file", broken_load)
    with pytest.raises(
        service.KronosUnavailableError, match=r"权重文件读取失败.*truncated",
    ):
        service._load_pretrained(_FakeStrictModel, str(local), tmp_path / "cache")


def test_load_pretrained_passes_revision_and_reports_snapshot_sha(tmp_path, monkeypatch):
    sha = "a" * 40
    snapshot = tmp_path / "models--NeoQuasar--Kronos-small" / "snapshots" / sha
    snapshot.mkdir(parents=True)
    config_path = snapshot / "config.json"
    weights_path = snapshot / "model.safetensors"
    config_path.write_text(json.dumps({"width": 4}), encoding="utf-8")
    weights_path.write_bytes(b"weights")
    calls = []

    def fake_download(repo_id, filename, cache_dir, *, revision=None):
        calls.append((repo_id, filename, revision, cache_dir))
        return config_path if filename == "config.json" else weights_path

    monkeypatch.setattr(service, "_download_hf_file", fake_download)
    monkeypatch.setattr(
        service, "_safetensors_load_file",
        lambda path: {"weight": 1.0, "bias": 2.0},
    )
    model, revision = service._load_pretrained_tracked(
        _FakeStrictModel, "NeoQuasar/Kronos-small", tmp_path,
        revision="v1.2.3",
    )

    assert model.width == 4
    assert revision == sha
    assert [call[1] for call in calls] == ["config.json", "model.safetensors"]
    assert all(call[2] == "v1.2.3" for call in calls)


def test_load_pretrained_revision_falls_back_to_local_cache_without_sha(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    config_path = tmp_path / "config.json"
    weights_path = tmp_path / "model.safetensors"
    config_path.write_text(json.dumps({"width": 4}), encoding="utf-8")
    weights_path.write_bytes(b"weights")

    def fake_download(repo_id, filename, cache_dir, *, revision=None):
        return config_path if filename == "config.json" else weights_path

    monkeypatch.setattr(service, "_download_hf_file", fake_download)
    monkeypatch.setattr(
        service, "_safetensors_load_file",
        lambda path: {"weight": 1.0, "bias": 2.0},
    )
    _model, revision = service._load_pretrained_tracked(
        _FakeStrictModel, "NeoQuasar/Kronos-small", cache,
    )
    assert revision == "local-cache"


def test_revision_env_helpers(monkeypatch):
    monkeypatch.delenv("TSP_KRONOS_REVISION", raising=False)
    monkeypatch.delenv("TSP_KRONOS_TOKENIZER_REVISION", raising=False)
    assert service._model_revision() is None
    assert service._tokenizer_revision() is None
    monkeypatch.setenv("TSP_KRONOS_REVISION", " abc123 ")
    monkeypatch.setenv("TSP_KRONOS_TOKENIZER_REVISION", " def456 ")
    assert service._model_revision() == "abc123"
    assert service._tokenizer_revision() == "def456"


def test_repo_whitelist_rejects_untrusted_without_download(tmp_path, monkeypatch):
    def fail_download(*args, **kwargs):
        raise AssertionError("不应尝试下载白名单外仓库")

    monkeypatch.setattr(service, "_download_hf_file", fail_download)
    monkeypatch.delenv("TSP_KRONOS_ALLOW_ANY_REPO", raising=False)
    with pytest.raises(service.KronosUnavailableError, match="白名单"):
        service._load_pretrained_tracked(
            _FakeStrictModel, "evil/model", tmp_path, role="model",
        )

    config_path = tmp_path / "config.json"
    weights_path = tmp_path / "model.safetensors"
    config_path.write_text(json.dumps({"width": 4}), encoding="utf-8")
    weights_path.write_bytes(b"weights")
    monkeypatch.setattr(
        service, "_download_hf_file",
        lambda repo_id, filename, cache_dir, *, revision=None: (
            config_path if filename == "config.json" else weights_path
        ),
    )
    monkeypatch.setattr(
        service, "_safetensors_load_file",
        lambda path: {"weight": 1.0, "bias": 2.0},
    )
    monkeypatch.setenv("TSP_KRONOS_ALLOW_ANY_REPO", "1")
    model, _revision = service._load_pretrained_tracked(
        _FakeStrictModel, "evil/model", tmp_path, role="model",
    )
    assert model.width == 4


def test_download_size_limit_rejects_oversized_file(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    config_path = tmp_path / "config.json"
    weights_path = tmp_path / "model.safetensors"
    config_path.write_text(json.dumps({"width": 4}), encoding="utf-8")
    weights_path.write_bytes(b"x" * 100)
    monkeypatch.setattr(
        service, "_download_hf_file",
        lambda repo_id, filename, cache_dir, *, revision=None: (
            config_path if filename == "config.json" else weights_path
        ),
    )
    monkeypatch.setattr(
        service, "_safetensors_load_file",
        lambda path: (_ for _ in ()).throw(AssertionError("不应读取超限文件")),
    )
    monkeypatch.setenv("TSP_KRONOS_MAX_DOWNLOAD_BYTES", "50")
    with pytest.raises(service.KronosUnavailableError, match=r"下载体积上限.*100 字节"):
        service._load_pretrained_tracked(
            _FakeStrictModel, "NeoQuasar/Kronos-small", cache,
        )


def test_revision_for_status_reads_local_cache_without_network(tmp_path, monkeypatch):
    sha = "b" * 40
    repo_dir = tmp_path / "models--NeoQuasar--Kronos-small"
    (repo_dir / "refs").mkdir(parents=True)
    (repo_dir / "refs" / "main").write_text(sha, encoding="utf-8")
    monkeypatch.setattr(
        service, "_download_hf_file",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("状态查询不得访问网络")
        ),
    )
    assert service._revision_for_status(
        "NeoQuasar/Kronos-small", None, tmp_path,
    ) == sha
    assert service._revision_for_status(
        "NeoQuasar/Kronos-small", None, tmp_path / "missing",
    ) == "unknown"
    cache_only = tmp_path / "cache-only"
    (cache_only / "models--NeoQuasar--Kronos-small").mkdir(parents=True)
    assert service._revision_for_status(
        "NeoQuasar/Kronos-small", None, cache_only,
    ) == "local-cache"


def _fake_engine_with_revisions():
    return service._Engine(
        predictor=object(),
        model_id="NeoQuasar/Kronos-small",
        tokenizer_id="NeoQuasar/Kronos-Tokenizer-base",
        device="cpu",
        model_revision="c" * 40,
        tokenizer_revision="d" * 40,
    )


def test_engine_status_and_responses_include_model_revisions(monkeypatch):
    engine = _fake_engine_with_revisions()
    monkeypatch.setattr(service, "_ENGINE", engine)
    monkeypatch.setattr(service, "_requirements", lambda: (True, []))
    monkeypatch.setitem(
        sys.modules, "torch",
        types.SimpleNamespace(
            __version__="2.15.0",
            cuda=types.SimpleNamespace(is_available=lambda: False),
        ),
    )
    status = service.engine_status()
    assert status["model_revision"] == "c" * 40
    assert status["tokenizer_revision"] == "d" * 40

    monkeypatch.setattr(service, "cn_today", lambda: date(2026, 12, 15))
    monkeypatch.setattr(service, "_local_trading_days", lambda: set())
    repo = _MetaRepo(end_date=date(2026, 12, 15), latest_daily=date(2026, 12, 15))

    def fake_inference(bars, timestamps, pred_len, temperature, top_p, sample_count):
        return _forecast_rows_for(timestamps, float(bars[-1]["close"]))

    monkeypatch.setattr(service, "_run_inference", fake_inference)
    payload = service.predict(repo, "600000.SH", timeframe="1d", lookback=64, pred_len=2)
    assert payload["model"]["model_revision"] == "c" * 40
    assert payload["model"]["tokenizer_revision"] == "d" * 40

    def fake_backtest_inference(
        bars, timestamps, pred_len, temperature, top_p, sample_count, seed=None,
    ):
        return _forecast_rows_for(timestamps, float(bars[-1]["close"]))

    monkeypatch.setattr(service, "_run_inference", fake_backtest_inference)
    backtest_payload = service.backtest(
        _backtest_repo(), "600000.SH", date(2026, 2, 1), date(2026, 2, 20),
        lookback=32, pred_len=2, step=5, max_windows=5,
    )
    assert backtest_payload["model"]["model_revision"] == "c" * 40
    assert backtest_payload["model"]["tokenizer_revision"] == "d" * 40


def test_get_engine_puts_tokenizer_and_model_in_eval_mode(tmp_path, monkeypatch):
    class _FakeTokenizer:
        def __init__(self):
            self.eval_called = False
            self.training = True

        def eval(self):
            self.eval_called = True
            self.training = False
            return self

    class _FakeKronos:
        def __init__(self):
            self.eval_called = False
            self.training = True

        def eval(self):
            self.eval_called = True
            self.training = False
            return self

    class _FakePredictor:
        def __init__(self, model, tokenizer, device=None, max_context=512):
            self.model = model
            self.tokenizer = tokenizer
            self.device = device
            self.max_context = max_context

    fake_model_module = types.ModuleType("app.kronos.model")
    fake_model_module.Kronos = _FakeKronos
    fake_model_module.KronosTokenizer = _FakeTokenizer
    fake_model_module.KronosPredictor = _FakePredictor
    monkeypatch.setitem(sys.modules, "app.kronos.model", fake_model_module)
    monkeypatch.setitem(sys.modules, "torch", types.SimpleNamespace())
    monkeypatch.setattr(service, "_requirements", lambda: (True, []))
    monkeypatch.setattr(service, "_ENGINE", None)
    monkeypatch.setattr(service, "_device", lambda: "cpu")
    monkeypatch.setattr(service, "model_cache_dir", lambda **_: tmp_path)
    monkeypatch.setenv("TSP_KRONOS_REVISION", "model-rev")
    monkeypatch.setenv("TSP_KRONOS_TOKENIZER_REVISION", "tok-rev")
    calls = []

    def fake_load(cls, model_id, cache_dir, *, revision=None, role="model"):
        calls.append((cls, model_id, revision, role))
        if cls is _FakeTokenizer:
            return _FakeTokenizer(), "e" * 40
        return _FakeKronos(), "f" * 40

    monkeypatch.setattr(service, "_load_pretrained_tracked", fake_load)

    engine = service._get_engine()

    assert engine.predictor.tokenizer.eval_called is True
    assert engine.predictor.tokenizer.training is False
    assert engine.predictor.model.eval_called is True
    assert engine.model_revision == "f" * 40
    assert engine.tokenizer_revision == "e" * 40
    assert calls[0][2] == "tok-rev"
    assert calls[1][2] == "model-rev"
    assert calls[0][3] == "tokenizer"
    assert calls[1][3] == "model"


def _fake_kronos_model_module():
    fake_module = types.ModuleType("app.kronos.model")
    fake_module.Kronos = object
    fake_module.KronosTokenizer = object
    fake_module.KronosPredictor = object
    return fake_module


def test_get_engine_caches_failure_during_cooldown_and_status_reports_it(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "_requirements", lambda: (True, []))
    monkeypatch.setitem(sys.modules, "torch", types.SimpleNamespace())
    monkeypatch.setitem(sys.modules, "app.kronos.model", _fake_kronos_model_module())
    monkeypatch.setattr(service, "model_cache_dir", lambda **_: tmp_path)
    calls = []

    def failing_load(*args, **kwargs):
        calls.append(1)
        raise service.KronosUnavailableError("模拟权重下载失败")

    monkeypatch.setattr(service, "_load_pretrained_tracked", failing_load)
    with pytest.raises(service.KronosUnavailableError, match="模拟权重下载失败"):
        service._get_engine()
    assert len(calls) == 1

    with pytest.raises(
        service.KronosUnavailableError, match=r"冷却中.*模拟权重下载失败",
    ):
        service._get_engine()
    assert len(calls) == 1

    status = service.engine_status()
    assert status["available"] is False
    assert status["load_error"] == "模拟权重下载失败"
    assert status["last_load_attempt"] is not None
    assert "最近加载失败" in status["reason"]

    monkeypatch.setattr(
        service, "_ENGINE_LAST_FAILURE_AT",
        time.monotonic() - service.ENGINE_LOAD_FAILURE_COOLDOWN_SECONDS - 1,
    )
    with pytest.raises(service.KronosUnavailableError, match="模拟权重下载失败"):
        service._get_engine()
    assert len(calls) == 2


def test_engine_status_available_false_when_dependencies_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "_requirements", lambda: (False, ["torch"]))
    monkeypatch.setattr(service, "model_cache_dir", lambda **_: tmp_path)
    status = service.engine_status()
    assert status["available"] is False
    assert "未安装" in status["reason"]
    assert status["load_error"] is None
    assert status["last_load_attempt"] is None


def test_api_status_exposes_load_error_and_last_attempt(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "_requirements", lambda: (True, []))
    monkeypatch.setitem(
        sys.modules, "torch",
        types.SimpleNamespace(
            __version__="2.15.0",
            cuda=types.SimpleNamespace(is_available=lambda: False),
        ),
    )
    monkeypatch.setattr(service, "model_cache_dir", lambda **_: tmp_path)
    monkeypatch.setattr(service, "_ENGINE_LOAD_ERROR", "权重键不匹配")
    monkeypatch.setattr(
        service, "_ENGINE_LAST_LOAD_ATTEMPT",
        datetime(2026, 12, 15, 1, 2, 3, tzinfo=UTC),
    )
    app = FastAPI()
    app.include_router(kronos_api.router)
    client = TestClient(app)
    response = client.get("/api/kronos/status")
    assert response.status_code == 200
    payload = response.json()
    assert payload["available"] is False
    assert payload["load_error"] == "权重键不匹配"
    assert payload["last_load_attempt"] == "2026-12-15T01:02:03+00:00"
    assert "最近加载失败" in payload["reason"]


def test_status_is_read_only_and_survives_unwritable_data_dir(tmp_path, monkeypatch):
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    monkeypatch.setattr(service.settings, "data_dir", blocked / "data")
    monkeypatch.setattr(service, "_requirements", lambda: (False, ["torch"]))

    status = service.engine_status()

    expected = blocked / "data" / "kronos" / "hub"
    assert status["cache_dir"] == str(expected)
    assert not expected.exists()

    app = FastAPI()
    app.include_router(kronos_api.router)
    client = TestClient(app)
    response = client.get("/api/kronos/status")
    assert response.status_code == 200
    assert response.json()["cache_dir"] == str(expected)
    assert not expected.exists()


def test_status_does_not_create_cache_dir_when_data_dir_is_writable(tmp_path, monkeypatch):
    monkeypatch.setattr(service.settings, "data_dir", tmp_path)
    monkeypatch.setattr(service, "_requirements", lambda: (False, ["torch"]))
    service.engine_status()
    assert not (tmp_path / "kronos" / "hub").exists()


# ================================================================
# 评审补强: 回测聚合、指标口径、入参校验、数据加载回退与边界
# ================================================================


class _AggBacktestRepo:
    """40 根确定日 K；仅第 32/33/38/39 根的收盘与成交量不同，用于闭式聚合断言。"""

    def __init__(self) -> None:
        self.dates = [date(2026, 1, 1) + timedelta(days=i) for i in range(40)]
        self.closes = [100.0] * 40
        for index, close in {32: 98.0, 33: 96.0, 38: 104.0, 39: 101.0}.items():
            self.closes[index] = close
        self.volumes = [1000.0] * 40
        for index, volume in {32: 800.0, 33: 1250.0, 38: 1000.0, 39: 500.0}.items():
            self.volumes[index] = volume

    def resolve_asset_type(self, symbol: str) -> str:
        return "stock"

    def get_instruments_asset(self, asset_type: str):
        return pl.DataFrame()

    def get_name_map(self, symbols: list[str]) -> dict[str, str]:
        return {symbols[0]: "测试股份"}

    def get_backtest_raw_daily(self, symbols, start, end):
        return pl.DataFrame({
            "symbol": [symbols[0]] * len(self.dates),
            "date": self.dates,
            "raw_open": [close - 0.1 for close in self.closes],
            "raw_high": [close + 0.2 for close in self.closes],
            "raw_low": [close - 0.2 for close in self.closes],
            "raw_close": self.closes,
        })

    def get_daily_asset(self, asset_type, symbol, start, end, columns=None):
        return pl.DataFrame({
            "date": self.dates,
            "volume": self.volumes,
            "amount": [v * c for v, c in zip(self.volumes, self.closes, strict=True)],
        })


def test_aggregate_windows_numeric_values_with_closed_form_fake_inference(monkeypatch):
    """用 fake 推理构造 2 个窗口，闭式断言聚合指标；模型比随机游走差时 skill 必须为负。"""
    repo = _AggBacktestRepo()
    pred_by_date = {
        (date(2026, 1, 1) + timedelta(days=32)).isoformat(): 102.0,
        (date(2026, 1, 1) + timedelta(days=33)).isoformat(): 105.0,
        (date(2026, 1, 1) + timedelta(days=38)).isoformat(): 102.0,
        (date(2026, 1, 1) + timedelta(days=39)).isoformat(): 106.0,
    }

    def fake_inference(bars, timestamps, pred_len, temperature, top_p, sample_count, seed=None):
        return [
            {
                "t": timestamp,
                "open": pred_by_date[timestamp],
                "high": pred_by_date[timestamp] + 0.5,
                "low": pred_by_date[timestamp] - 0.5,
                "close": pred_by_date[timestamp],
                "volume": 1000.0,
                "amount": pred_by_date[timestamp] * 1000.0,
            }
            for timestamp in timestamps
        ]

    monkeypatch.setattr(service, "_run_inference", fake_inference)
    payload = service.backtest(
        repo,
        "600000.SH",
        date(2026, 1, 1),
        date(2026, 3, 1),
        lookback=32,
        pred_len=2,
        step=6,
        max_windows=10,
        seed=7,
    )
    assert [window["origin_date"] for window in payload["windows"]] == [
        "2026-02-01", "2026-02-07",
    ]
    aggregate = payload["aggregate"]
    # 预测 102/105、102/106；实际 98/96、104/101；起点均为 100。
    assert aggregate["windows"] == 2
    assert aggregate["bars"] == 4
    assert aggregate["mape_pct"] == pytest.approx(5.083, abs=0.001)
    assert aggregate["baseline_mape_pct"] == pytest.approx(2.761, abs=0.001)
    assert aggregate["skill_pct"] == pytest.approx(-84.09, abs=0.01)
    assert aggregate["skill_pct"] < 0
    assert aggregate["rmse"] == pytest.approx(5.6125, abs=0.0001)
    assert aggregate["direction_accuracy_pct"] == pytest.approx(50.0)
    assert aggregate["bar_direction_accuracy_pct"] == pytest.approx(25.0)
    assert aggregate["volume_mape_pct"] == pytest.approx(36.25, abs=0.001)
    assert aggregate["return_pearson"] == pytest.approx(1.0)
    step_mape = aggregate["step_mape"]
    assert [item["step"] for item in step_mape] == [1, 2]
    assert [item["mape_pct"] for item in step_mape] == [
        pytest.approx(3.002, abs=0.001), pytest.approx(7.163, abs=0.001),
    ]
    assert [item["baseline_mape_pct"] for item in step_mape] == [
        pytest.approx(2.943, abs=0.001), pytest.approx(2.578, abs=0.001),
    ]


def test_compute_metrics_asserts_full_fields_and_uses_forecast_drawdown():
    """锁定全部指标口径；历史路径最大回撤 -60%，预测路径 -10%，两者不可混用。"""
    history = [
        {"t": str(i), "open": close, "high": close, "low": close,
         "close": close, "volume": 100.0, "amount": close * 100.0}
        for i, close in enumerate([200.0, 80.0, 90.0, 95.0, 100.0])
    ]
    forecast = [
        {"t": "f1", "open": 100.0, "high": 112.0, "low": 98.0, "close": 110.0,
         "volume": 100.0, "amount": 11000.0},
        {"t": "f2", "open": 110.0, "high": 110.0, "low": 96.0, "close": 99.0,
         "volume": 200.0, "amount": 19800.0},
        {"t": "f3", "open": 99.0, "high": 108.0, "low": 95.0, "close": 105.0,
         "volume": 300.0, "amount": 31500.0},
    ]
    metrics = service.compute_metrics(history, forecast)
    assert metrics["last_close"] == pytest.approx(100.0)
    assert metrics["forecast_close"] == pytest.approx(105.0)
    assert metrics["change_abs"] == pytest.approx(5.0)
    assert metrics["change_pct"] == pytest.approx(5.0)
    assert metrics["forecast_high"] == pytest.approx(112.0)
    assert metrics["forecast_low"] == pytest.approx(95.0)
    assert metrics["forecast_high_pct"] == pytest.approx(12.0)
    assert metrics["forecast_low_pct"] == pytest.approx(-5.0)
    assert metrics["max_drawdown_pct"] == pytest.approx(-10.0)
    # 若误把历史闭包传给 _max_drawdown_pct，这里会得到 80/200-1 = -60%。
    assert metrics["max_drawdown_pct"] != pytest.approx(-60.0)
    assert metrics["hist_vol_pct"] == pytest.approx(29.49, abs=0.01)
    assert metrics["forecast_vol_pct"] == pytest.approx(8.03, abs=0.01)
    assert metrics["slope_pct"] == pytest.approx(-2.5)
    assert metrics["volume_ratio"] == pytest.approx(2.0)
    assert metrics["volume_state"] == "放量"
    assert metrics["direction"] == "上涨"
    assert metrics["up_bars"] == 2
    assert metrics["down_bars"] == 1


def test_backtest_validation_rejects_non_daily_timeframe():
    with pytest.raises(service.KronosDataError, match="暂支持日线"):
        service.backtest(
            _backtest_repo(), "600000.SH", date(2026, 1, 1), date(2026, 3, 1), timeframe="5m",
        )


def test_backtest_validation_rejects_reversed_dates():
    with pytest.raises(service.KronosDataError, match="评估开始日期不能晚于结束日期"):
        service.backtest(
            _backtest_repo(), "600000.SH", date(2026, 3, 1), date(2026, 1, 1),
        )


def test_backtest_validation_rejects_range_over_three_years():
    with pytest.raises(service.KronosDataError, match="评估区间最长 3 年"):
        service.backtest(
            _backtest_repo(), "600000.SH", date(2020, 1, 1), date(2023, 2, 1),
        )


@pytest.mark.parametrize("asset_type", ["etf", "index"])
def test_backtest_validation_rejects_non_stock_assets(asset_type):
    repo = types.SimpleNamespace(resolve_asset_type=lambda _symbol: asset_type)
    with pytest.raises(service.KronosDataError, match="暂支持 A 股正股"):
        service.backtest(repo, "510300.SH", date(2026, 1, 1), date(2026, 3, 1))


def test_backtest_validation_rejects_interval_shorter_than_context_and_prediction():
    with pytest.raises(service.KronosDataError, match="没有可用的预测窗口"):
        service.backtest(
            _backtest_repo(),
            "600000.SH",
            date(2026, 1, 1),
            date(2026, 1, 10),
            lookback=32,
            pred_len=5,
            step=5,
        )


def test_api_backtest_maps_data_error_to_400(monkeypatch):
    app = FastAPI()
    app.include_router(kronos_api.router)
    app.state.repo = _FakeRepo()

    def boom(*args, **kwargs):
        raise service.KronosDataError("评估开始日期不能晚于结束日期")

    monkeypatch.setattr(service, "backtest", boom)
    response = TestClient(app).post("/api/kronos/backtest", json={
        "symbol": "600000.SH", "start_date": "2026-01-01", "end_date": "2026-03-01",
        "lookback": 120, "pred_len": 5, "step": 5,
    })
    assert response.status_code == 400
    assert "评估开始日期不能晚于结束日期" in response.json()["detail"]


def test_load_history_daily_empty_raises(monkeypatch):
    monkeypatch.setattr(service, "cn_today", lambda: date(2026, 12, 15))

    class _EmptyDailyRepo(_FakeRepo):
        def get_daily_asset(self, asset_type, symbol, start, end, columns=None):
            self.calls.append((asset_type, symbol, start, end, columns))
            return pl.DataFrame()

    with pytest.raises(service.KronosDataError, match="没有日 K 数据"):
        service.load_history(_EmptyDailyRepo(), "600000.SH", "1d", 32)


def test_load_history_minute_empty_raises(monkeypatch):
    monkeypatch.setattr(service, "cn_today", lambda: date(2026, 12, 15))
    with pytest.raises(service.KronosDataError, match="没有 1 分钟 K 线数据"):
        service.load_history(_FakeRepo(rows=0), "600000.SH", "1m", 32)


def test_load_history_minute_by_dates_failure_falls_back_to_range(monkeypatch):
    monkeypatch.setattr(service, "cn_today", lambda: date(2026, 12, 15))

    class _MinuteFallbackRepo(_FakeRepo):
        def __init__(self):
            super().__init__(rows=5)
            self.range_called = False

        def get_minute_by_dates(self, symbols, dates, asset_type):
            raise RuntimeError("分钟分区损坏")

        def get_minute_range(self, symbols, start, end, asset_type):
            self.range_called = True
            return _minute_frame(datetime(2026, 12, 15, 9, 31), 10)

    repo = _MinuteFallbackRepo()
    bars, asset = service.load_history(repo, "600000.SH", "1m", 32)
    assert repo.range_called is True
    assert asset == "stock"
    assert len(bars) == 10
    assert bars[-1]["t"] == "2026-12-15T09:40:00"


def test_load_history_minute_duck_types_repo_without_by_dates(monkeypatch):
    monkeypatch.setattr(service, "cn_today", lambda: date(2026, 12, 15))

    class _RangeOnlyRepo:
        def __init__(self):
            self.range_calls = 0

        def resolve_asset_type(self, symbol):
            return "stock"

        def get_daily_asset(self, asset_type, symbol, start, end, columns=None):
            return pl.DataFrame()

        def get_minute_range(self, symbols, start, end, asset_type):
            self.range_calls += 1
            return _minute_frame(datetime(2026, 12, 15, 13, 1), 10)

    repo = _RangeOnlyRepo()
    assert not hasattr(repo, "get_minute_by_dates")
    bars, _asset = service.load_history(repo, "600000.SH", "5m", 32)
    assert repo.range_calls == 1
    assert bars
    assert bars[-1]["t"] == "2026-12-15T13:10:00"


class _MonthlyPredictRepo:
    """2023-12 ~ 2026-11 每月两行日 K；月线路径必须先聚合再取最后 32 根。"""

    def __init__(self) -> None:
        self.dates: list[date] = []
        self.closes: list[float] = []
        year, month = 2023, 12
        for _ in range(36):
            if month == 12:
                next_year, next_month = year + 1, 1
            else:
                next_year, next_month = year, month + 1
            last = date(next_year, next_month, 1) - timedelta(days=1)
            for day in (1, last.day):
                self.dates.append(date(year, month, day))
            year, month = next_year, next_month
        for index in range(len(self.dates)):
            self.closes.append(10.0 + index * 0.01)

    def resolve_asset_type(self, symbol: str) -> str:
        return "stock"

    def latest_daily_date(self):
        return date(2026, 11, 30)

    def get_instruments_asset(self, asset_type: str):
        return pl.DataFrame({"symbol": ["600000.SH"], "name": ["测试股份"]})

    def get_daily_asset(self, asset_type, symbol, start, end, columns=None):
        return pl.DataFrame({
            "date": self.dates,
            "open": self.closes,
            "high": [value + 0.1 for value in self.closes],
            "low": [value - 0.1 for value in self.closes],
            "close": self.closes,
            "volume": [1000.0] * len(self.closes),
            "amount": [value * 1000.0 for value in self.closes],
        })


def test_predict_monthly_end_to_end_resamples_daily_and_forecasts_month_end(monkeypatch):
    monkeypatch.setattr(service, "cn_today", lambda: date(2026, 11, 30))
    captured: dict = {}

    def fake_inference(bars, timestamps, pred_len, temperature, top_p, sample_count):
        captured["bars"] = bars
        captured["timestamps"] = timestamps
        return _forecast_rows_for(timestamps, float(bars[-1]["close"]))

    monkeypatch.setattr(service, "_run_inference", fake_inference)
    payload = service.predict(
        _MonthlyPredictRepo(), "600000.SH", timeframe="1M", lookback=32, pred_len=2,
    )
    assert payload["timeframe"] == "1M"
    assert payload["timeframe_label"] == "月线"
    assert len(captured["bars"]) == 32
    assert len({bar["t"][:7] for bar in captured["bars"]}) == 32
    assert captured["bars"][-1]["t"] == "2026-11-30"
    assert captured["timestamps"] == ["2026-12-31", "2027-01-31"]
    assert [bar["t"] for bar in payload["history"]] == [
        bar["t"] for bar in captured["bars"]
    ]
    assert [bar["t"] for bar in payload["forecast"]] == ["2026-12-31", "2027-01-31"]


def test_repair_forecast_converts_non_finite_and_non_numeric_to_zero():
    assert service._repair_forecast([
        float("nan"), float("inf"), float("-inf"), None, "bad", -2.5, 3.25,
    ]) == [0.0, 0.0, 0.0, 0.0, 0.0, -2.5, 3.25]


def test_forecast_rows_repairs_non_finite_negative_and_inverted_ohlc():
    predicates = pl.DataFrame({
        "open": [float("nan"), -5.0, 10.0],
        "high": [float("nan"), -10.0, 9.0],
        "low": [10.0, -20.0, 12.0],
        "close": [11.0, 0.0, -4.0],
        "volume": [-100.0, 200.0, -1.0],
        "amount": [None, -5.0, 2.0],
    })
    rows = service._forecast_rows(predicates, ["t1", "t2", "t3"])
    assert [row["t"] for row in rows] == ["t1", "t2", "t3"]
    for row in rows:
        assert row["low"] > 0
        assert row["open"] > 0
        assert row["close"] > 0
        assert row["high"] > 0
        assert row["low"] <= row["open"] <= row["high"]
        assert row["low"] <= row["close"] <= row["high"]
        assert row["volume"] >= 0
        assert row["amount"] >= 0
    assert rows[0]["close"] == pytest.approx(11.0)
    assert rows[1]["volume"] == pytest.approx(200.0)
    assert rows[2]["open"] == pytest.approx(10.0)
    assert rows[2]["high"] == pytest.approx(10.0)
    assert rows[2]["close"] == pytest.approx(service.MIN_FORECAST_PRICE)
    assert rows[2]["low"] == pytest.approx(service.MIN_FORECAST_PRICE)


def test_forecast_rows_price_floor_handles_zero_negative_tiny_and_inverted_high_low():
    frame = pl.DataFrame({
        "open": [0.0, -1.0, 1e-9, 5.0],
        "high": [0.0, 2.0, 2.0, 1.0],
        "low": [0.0, 1.0, 1.0, 9.0],
        "close": [0.0, -5.0, 1e-9, 0.0],
        "volume": [0.0, -1.0, 0.0, 2.0],
        "amount": [0.0, -2.0, 0.0, -3.0],
    })
    rows = service._forecast_rows(frame, ["zero", "neg", "tiny", "inverted"])
    assert [row["t"] for row in rows] == ["zero", "neg", "tiny", "inverted"]
    for row in rows:
        assert row["open"] > 0
        assert row["close"] > 0
        assert row["high"] > 0
        assert row["low"] > 0
        assert row["low"] <= row["open"] <= row["high"]
        assert row["low"] <= row["close"] <= row["high"]
        assert row["volume"] >= 0
        assert row["amount"] >= 0
    assert rows[3]["open"] == pytest.approx(5.0)
    assert rows[3]["high"] == pytest.approx(5.0)
    assert rows[3]["low"] == pytest.approx(service.MIN_FORECAST_PRICE)
    assert rows[3]["close"] == pytest.approx(service.MIN_FORECAST_PRICE)


def test_window_metrics_rejects_forecast_actual_length_mismatch():
    forecast = [
        {"t": "2026-01-02", "close": 105.0, "volume": 100.0},
        {"t": "2026-01-03", "close": 110.0, "volume": 100.0},
    ]
    actual = [
        {"t": "2026-01-02", "close": 102.0, "volume": 100.0},
    ]
    with pytest.raises(service.KronosUnavailableError, match="期望 1 根, 实际 2 根"):
        service._window_metrics(forecast, actual, 100.0)


def test_window_metrics_rejects_empty_actual():
    forecast = [
        {"t": "2026-01-02", "close": 105.0, "volume": 100.0},
    ]
    with pytest.raises(service.KronosDataError, match="实际 K 线为空"):
        service._window_metrics(forecast, [], 100.0)


def test_resample_intraday_auction_bar_current_bucket_convention():
    """09:30 竞价根按既有约定并入首个 5m 桶；整数桶号不得出现 4/6 桶错位。

    含竞价根的 09:30~11:30 共 121 根应为 24 桶：首桶 6 根、其余 23 桶各 5 根；
    常规不含竞价根的 09:31~11:30 共 120 根也是 24 桶、每桶 5 根。
    """
    with_auction = _minute_frame(datetime(2026, 12, 14, 9, 30), 121).with_columns(
        pl.lit(1.0).alias("volume"),
    )
    out = service.resample_intraday(with_auction, 5)
    assert out.height == 24
    assert out["datetime"].to_list() == [
        datetime(2026, 12, 14, 9, 35) + timedelta(minutes=5 * index)
        for index in range(24)
    ]
    sizes = out["volume"].to_list()
    assert sizes[0] == pytest.approx(6.0)
    assert sizes[1:] == [pytest.approx(5.0)] * 23
    assert 4.0 not in sizes

    without_auction = _minute_frame(datetime(2026, 12, 14, 9, 31), 120).with_columns(
        pl.lit(1.0).alias("volume"),
    )
    regular = service.resample_intraday(without_auction, 5)
    assert regular.height == 24
    assert regular["volume"].to_list() == [pytest.approx(5.0)] * 24


def test_resample_intraday_bucket_index_boundaries_use_integer_ceiling():
    """2100/4200/4500 秒边界必须落在 bucket_index 7/14/15 而非浮点 ceil 的 8/15/16。"""
    frame = _minute_frame(datetime(2026, 12, 14, 9, 30), 121)
    seconds = (
        pl.col("datetime").dt.hour().cast(pl.Int64) * 3600
        + pl.col("datetime").dt.minute().cast(pl.Int64) * 60
        + pl.col("datetime").dt.second().cast(pl.Int64)
    )
    elapsed = (seconds - service._MORNING_OPEN).cast(pl.Int64)
    with_indices = frame.with_columns(
        service._intraday_bucket_index(elapsed, 5).alias("bucket_index"),
    )
    boundary_times = [
        datetime(2026, 12, 14, 10, 5),
        datetime(2026, 12, 14, 10, 40),
        datetime(2026, 12, 14, 10, 45),
    ]
    boundary = with_indices.filter(pl.col("datetime").is_in(boundary_times))
    assert boundary["datetime"].to_list() == boundary_times
    assert boundary["bucket_index"].to_list() == [7, 14, 15]
    assert boundary["bucket_index"].to_list() != [8, 15, 16]
