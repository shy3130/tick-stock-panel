"""Kronos 量价预测服务测试: 周期聚合、时间轴、指标与 API 错误映射。"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import kronos as kronos_api
from app.kronos import service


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
    out, limit, clipped = service._clip_daily_forecast(forecast, 100.0, "600000.SH", "stock")
    assert limit == pytest.approx(0.10)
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
    out, limit, clipped = service._clip_daily_forecast(forecast, 100.0, "000001.SH", "index")
    assert limit is None and clipped is False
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
    monkeypatch.setattr(service, "predict", lambda *args, **kwargs: {"symbol": "600000.SH", "ok": True})

    client = TestClient(app)
    status = client.get("/api/kronos/status")
    assert status.status_code == 200
    assert status.json()["min_context"] == service.MIN_CONTEXT
    assert {item["value"] for item in status.json()["timeframes"]} == set(service.TIMEFRAMES)

    response = client.post("/api/kronos/predict", json={
        "symbol": "600000.SH", "timeframe": "1d", "lookback": 64, "pred_len": 3,
    })
    assert response.status_code == 200
    assert response.json()["ok"] is True


def test_api_backtest(monkeypatch):
    app = FastAPI()
    app.include_router(kronos_api.router)
    app.state.repo = _FakeRepo()
    monkeypatch.setattr(service, "backtest", lambda *args, **kwargs: {
        "symbol": "600000.SH", "aggregate": {"windows": 2},
    })
    client = TestClient(app)
    response = client.post("/api/kronos/backtest", json={
        "symbol": "600000.SH", "start_date": "2026-01-01", "end_date": "2026-03-01",
        "lookback": 120, "pred_len": 5, "step": 5,
    })
    assert response.status_code == 200
    assert response.json()["aggregate"]["windows"] == 2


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
