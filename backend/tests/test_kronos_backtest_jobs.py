"""Kronos 回测后台任务、SSE 进度与并发/预算治理测试。

所有推理都由 fake `_run_inference` 或 fake `service.backtest` 驱动，不加载真模型、
不下载权重。
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import date, timedelta
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import kronos as kronos_api
from app.kronos import service


class _BacktestRepo:
    def __init__(self, rows: int = 80) -> None:
        self.rows = rows

    def resolve_asset_type(self, symbol: str) -> str:
        return "stock"

    def get_instruments_asset(self, asset_type: str):
        return pl.DataFrame()

    def get_name_map(self, symbols: list[str]) -> dict[str, str]:
        return {symbols[0]: "测试股份"}

    def get_daily_asset(self, asset_type, symbol, start, end, columns=None):
        return pl.DataFrame({
            "date": [date(2026, 1, 1) + timedelta(days=i) for i in range(self.rows)],
            "volume": [1000.0] * self.rows,
            "amount": [10000.0] * self.rows,
        })

    def get_backtest_raw_daily(self, symbols, start, end):
        return pl.DataFrame({
            "symbol": [symbols[0]] * self.rows,
            "date": [date(2026, 1, 1) + timedelta(days=i) for i in range(self.rows)],
            "raw_open": [10.0 + i * 0.1 - 0.05 for i in range(self.rows)],
            "raw_high": [10.0 + i * 0.1 + 0.15 for i in range(self.rows)],
            "raw_low": [10.0 + i * 0.1 - 0.15 for i in range(self.rows)],
            "raw_close": [10.0 + i * 0.1 for i in range(self.rows)],
        })


def _fake_inference(bars, timestamps, pred_len, temperature, top_p, sample_count, seed=None):
    base = float(bars[-1]["close"])
    return [
        {
            "t": timestamp,
            "open": base,
            "high": base * 1.02,
            "low": base * 0.98,
            "close": base + 0.01 * (index + 1),
            "volume": 1000.0,
            "amount": 10000.0,
        }
        for index, timestamp in enumerate(timestamps)
    ]


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(kronos_api.router)
    app.state.repo = _BacktestRepo()
    return TestClient(app)


def _submit_payload(**overrides) -> dict:
    payload = {
        "symbol": "600000.SH",
        "start_date": "2026-02-01",
        "end_date": "2026-03-15",
        "lookback": 32,
        "pred_len": 2,
        "step": 5,
        "max_windows": 3,
        "sample_count": 1,
        "seed": 7,
    }
    payload.update(overrides)
    return payload


def _parse_sse(text: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for frame in text.strip().split("\n\n"):
        event = "message"
        data_lines: list[str] = []
        for line in frame.splitlines():
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if data_lines:
            events.append((event, json.loads("\n".join(data_lines))))
    return events


@pytest.fixture(autouse=True)
def _reset_backtest_jobs():
    def _clear() -> None:
        with kronos_api._backtest_jobs_lock:
            jobs = list(kronos_api._backtest_jobs.values())
            for job in jobs:
                job.cancel_event.set()
                if job.timeout_timer is not None:
                    job.timeout_timer.cancel()
                if job.expiry_timer is not None:
                    job.expiry_timer.cancel()
            kronos_api._backtest_jobs.clear()

    _clear()
    yield
    _clear()


def test_backtest_progress_callback_reports_window_and_cumulative_aggregate(monkeypatch):
    monkeypatch.setattr(service, "_run_inference", _fake_inference)
    events: list[dict] = []

    payload = service.backtest(
        _BacktestRepo(),
        "600000.SH",
        date(2026, 2, 1),
        date(2026, 3, 15),
        lookback=32,
        pred_len=2,
        step=5,
        max_windows=3,
        seed=7,
        progress_callback=events.append,
    )

    assert events
    assert len(events) == len(payload["windows"])
    total = events[0]["total_windows"]
    assert total == len(payload["windows"])
    assert [event["completed_windows"] for event in events] == list(range(1, total + 1))
    assert events[0]["window"]["origin_date"] == payload["windows"][0]["origin_date"]
    assert events[0]["window"]["mape_pct"] == payload["windows"][0]["mape_pct"]
    assert "forecast" not in events[0]["window"]
    assert "actual" not in events[0]["window"]
    assert events[0]["aggregate"]["windows"] == 1
    assert events[-1]["aggregate"]["windows"] == total
    assert events[-1]["aggregate"]["mape_pct"] == payload["aggregate"]["mape_pct"]


def test_backtest_cancel_event_stops_before_next_window(monkeypatch):
    monkeypatch.setattr(service, "_run_inference", _fake_inference)
    cancel_event = threading.Event()
    infer_calls = 0

    def cancel_on_first_complete(
        bars, timestamps, pred_len, temperature, top_p, sample_count, seed=None,
    ):
        nonlocal infer_calls
        infer_calls += 1
        cancel_event.set()
        return _fake_inference(bars, timestamps, pred_len, temperature, top_p, sample_count, seed)

    monkeypatch.setattr(service, "_run_inference", cancel_on_first_complete)
    with pytest.raises(service.KronosCancelledError, match="已取消"):
        service.backtest(
            _BacktestRepo(),
            "600000.SH",
            date(2026, 2, 1),
            date(2026, 3, 15),
            lookback=32,
            pred_len=2,
            step=5,
            max_windows=3,
            seed=7,
            cancel_event=cancel_event,
        )
    assert infer_calls == 1


def test_backtest_job_streams_accepted_progress_done(monkeypatch):
    monkeypatch.setattr(service, "_run_inference", _fake_inference)
    client = _client()
    submitted = client.post("/api/kronos/backtest/jobs", json=_submit_payload())
    assert submitted.status_code == 202
    body = submitted.json()
    assert body["status"] == "accepted"
    job_id = body["job_id"]
    assert job_id

    streamed = client.get(f"/api/kronos/backtest/jobs/{job_id}/stream")
    assert streamed.status_code == 200
    assert streamed.headers["content-type"].startswith("text/event-stream")
    events = _parse_sse(streamed.text)
    names = [name for name, _ in events]
    assert names[0] == "accepted"
    assert names[-1] == "done"
    assert names.count("progress") >= 1
    accepted = events[0][1]
    assert accepted["job_id"] == job_id
    progress = [payload for name, payload in events if name == "progress"]
    total = progress[0]["total_windows"]
    assert total >= 2
    assert [item["completed_windows"] for item in progress] == list(range(1, total + 1))
    assert all(item["window"]["origin_date"] for item in progress)
    done = events[-1][1]
    assert done["symbol"] == "600000.SH"
    assert done["aggregate"]["windows"] == total
    assert len(done["windows"]) == total


def test_backtest_job_failure_emits_error_event(monkeypatch):
    def failing_inference(*args, **kwargs):
        raise RuntimeError("模拟推理失败")

    monkeypatch.setattr(service, "_run_inference", failing_inference)
    client = _client()
    submitted = client.post("/api/kronos/backtest/jobs", json=_submit_payload())
    assert submitted.status_code == 202
    job_id = submitted.json()["job_id"]

    streamed = client.get(f"/api/kronos/backtest/jobs/{job_id}/stream")
    assert streamed.status_code == 200
    events = _parse_sse(streamed.text)
    assert events[0][0] == "accepted"
    errors = [payload for name, payload in events if name == "error"]
    assert errors
    assert "模拟推理失败" in errors[-1]["message"]
    assert all(name != "done" for name, _ in events)


def test_backtest_job_rejects_when_concurrency_limit_reached(monkeypatch):
    entered = threading.Event()
    release = threading.Event()

    def slow_backtest(*args, progress_callback=None, cancel_event=None, **kwargs):
        entered.set()
        assert release.wait(3)
        return {"symbol": "600000.SH", "windows": [], "aggregate": {"windows": 0}}

    monkeypatch.setattr(service, "backtest", slow_backtest)
    client = _client()
    first = client.post("/api/kronos/backtest/jobs", json=_submit_payload())
    assert first.status_code == 202
    try:
        assert entered.wait(2)
        second = client.post("/api/kronos/backtest/jobs", json=_submit_payload())
        assert second.status_code == 429
        assert "正在运行" in second.json()["detail"]
        assert second.headers.get("retry-after") == "5"
    finally:
        release.set()
    first_stream = client.get(f"/api/kronos/backtest/jobs/{first.json()['job_id']}/stream")
    assert first_stream.status_code == 200
    assert _parse_sse(first_stream.text)[-1][0] == "done"


def test_sync_and_job_backtest_reject_work_over_budget(monkeypatch):
    called: list[int] = []
    monkeypatch.setattr(service, "backtest", lambda *args, **kwargs: called.append(1) or {})
    client = _client()
    payload = _submit_payload(max_windows=120, pred_len=20, step=5, sample_count=10)

    sync_response = client.post("/api/kronos/backtest", json=payload)
    assert sync_response.status_code == 400
    detail = sync_response.json()["detail"]
    assert str(kronos_api.BACKTEST_WORK_BUDGET) in detail
    assert "建议" in detail

    job_response = client.post("/api/kronos/backtest/jobs", json=payload)
    assert job_response.status_code == 400
    assert "预算上限" in job_response.json()["detail"]
    assert called == []
    assert kronos_api._backtest_jobs == {}


def test_backtest_job_timeout_cancels_and_reports_error(monkeypatch):
    monkeypatch.setattr(kronos_api, "_BACKTEST_JOB_TIMEOUT_SECONDS", 0.05)

    def wait_for_cancel(*args, progress_callback=None, cancel_event=None, **kwargs):
        assert cancel_event.wait(2)
        raise service.KronosCancelledError("Kronos 回测已取消")

    monkeypatch.setattr(service, "backtest", wait_for_cancel)
    client = _client()
    submitted = client.post("/api/kronos/backtest/jobs", json=_submit_payload())
    assert submitted.status_code == 202
    job_id = submitted.json()["job_id"]
    streamed = client.get(f"/api/kronos/backtest/jobs/{job_id}/stream")
    events = _parse_sse(streamed.text)
    errors = [payload for name, payload in events if name == "error"]
    assert errors
    assert "最长运行时间" in errors[-1]["message"]


async def test_stream_disconnect_cancels_job_and_stops_remaining_windows(monkeypatch):
    started = threading.Event()
    release_first = threading.Event()
    calls: list[int] = []

    def blocking_first_inference(
        bars, timestamps, pred_len, temperature, top_p, sample_count, seed=None,
    ):
        calls.append(seed if seed is not None else -1)
        if len(calls) == 1:
            started.set()
            assert release_first.wait(2)
        return _fake_inference(bars, timestamps, pred_len, temperature, top_p, sample_count, seed)

    monkeypatch.setattr(service, "_run_inference", blocking_first_inference)
    client = _client()
    submitted = client.post("/api/kronos/backtest/jobs", json=_submit_payload())
    assert submitted.status_code == 202
    job_id = submitted.json()["job_id"]
    with kronos_api._backtest_jobs_lock:
        job = kronos_api._backtest_jobs[job_id]

    fake_request = SimpleNamespace(disconnected=False)
    async def is_disconnected() -> bool:
        return fake_request.disconnected
    fake_request.is_disconnected = is_disconnected

    iterator = kronos_api._backtest_job_events(fake_request, job)
    accepted = await anext(iterator)
    assert "event: accepted" in accepted
    assert await asyncio.to_thread(started.wait, 2)

    fake_request.disconnected = True
    with pytest.raises(StopAsyncIteration):
        await anext(iterator)
    assert job.cancel_event.is_set()

    release_first.set()
    deadline = time.monotonic() + 2
    while not job.done and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    assert job.done
    assert len(calls) == 1
    assert job.error is not None and "取消" in job.error
    with kronos_api._backtest_jobs_lock:
        assert all(item.done for item in kronos_api._backtest_jobs.values())


def test_finished_backtest_jobs_are_pruned_after_retention(monkeypatch):
    now = 1000.0
    monkeypatch.setattr(kronos_api.time, "monotonic", lambda: now)
    with kronos_api._backtest_jobs_lock:
        kronos_api._backtest_jobs["old"] = kronos_api._BacktestJob(
            id="old",
            symbol="600000.SH",
            done=True,
            finished_at=now - kronos_api._BACKTEST_JOB_RETENTION_SECONDS - 1,
        )
        kronos_api._backtest_jobs["fresh"] = kronos_api._BacktestJob(
            id="fresh",
            symbol="000001.SZ",
            done=True,
            finished_at=now - 1,
        )
        kronos_api._prune_backtest_jobs_locked()
        assert "old" not in kronos_api._backtest_jobs
        assert "fresh" in kronos_api._backtest_jobs
