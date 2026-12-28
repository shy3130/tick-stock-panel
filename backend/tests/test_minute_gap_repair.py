"""分钟缺口一键补拉: 定向批量、任务互斥、失败与取消后的可见性。"""
from __future__ import annotations

import threading
import time
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import kline
from app.services import heavy_job_limiter, pipeline_jobs, preferences
from app.services.heavy_job_limiter import HeavyJobLimiter
from app.services.kline_sync import sync_and_persist_minute
from app.services.pipeline_jobs import JobStore
from app.tickflow.capabilities import CapabilitySet
from app.tickflow.repository import DataStore, KlineRepository


def wait_for(predicate):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError("分钟补拉任务未在测试期限内完成")


@pytest.fixture
def repair_env(monkeypatch, tmp_path):
    monkeypatch.setattr(preferences, "load", lambda: {})
    monkeypatch.setattr(pipeline_jobs, "_CANCEL_FLAGS", {})
    monkeypatch.setattr(pipeline_jobs, "_run_slot_owner", None)
    store = JobStore(store_dir=tmp_path / "jobs")
    limiter = HeavyJobLimiter(capacity=2, cancel_poll_interval=0.005)
    monkeypatch.setattr(pipeline_jobs, "job_store", store)
    monkeypatch.setattr(heavy_job_limiter, "shared_heavy_job_limiter", limiter)
    monkeypatch.setattr(kline, "_minute_allowed", lambda _: True)
    sync = MagicMock(return_value=480)
    refresh = MagicMock()
    invalidate = MagicMock()
    pool = MagicMock(return_value=["600519.SH"])
    monkeypatch.setattr(kline.kline_sync, "sync_and_persist_minute", sync)
    monkeypatch.setattr("app.jobs.daily_pipeline._refresh_single_view", refresh)
    monkeypatch.setattr("app.api.data.invalidate_storage_cache", invalidate)
    monkeypatch.setattr("app.tickflow.pools.get_pool", pool)
    app = FastAPI()
    app.include_router(kline.router)
    app.state.repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        resolve_asset_type=lambda symbol: {"000001.SH": "index", "510300.SH": "etf"}.get(symbol, "stock"),
        get_index_symbol_set=lambda: {"000001.SH"},
    )
    app.state.capabilities = object()
    with TestClient(app) as client:
        yield SimpleNamespace(
            client=client, store=store, limiter=limiter, repo=app.state.repo,
            sync=sync, refresh=refresh, invalidate=invalidate, pool=pool,
        )


def test_repair_deduplicates_symbols_and_forces_historical_window(repair_env):
    env = repair_env
    response = env.client.post("/api/kline/repair_minute_gaps", json={
        "symbols": ["600000.SH", " 000001.SZ ", "600000.SH"],
    })
    assert response.status_code == 200, response.text
    result = response.json()
    wait_for(lambda: env.store.get(result["job_id"])["status"] == "succeeded")
    args, kwargs = env.sync.call_args
    assert args[0] == ["600000.SH", "000001.SZ"]
    assert kwargs["days"] == 10
    assert kwargs["force_full_days"] is True
    assert kwargs["extend_backward"] is False
    assert env.store.get(result["job_id"])["result"] == {"minute_rows": 480, "universe_size": 2}
    env.pool.assert_not_called()
    env.refresh.assert_called_once_with(env.repo, "kline_minute")
    env.invalidate.assert_called()


def test_manual_minute_range_runs_the_market_pool_for_the_requested_dates(repair_env, monkeypatch):
    env = repair_env
    monkeypatch.setattr(kline, "cn_today", lambda: date(2026, 10, 21))
    env.pool.return_value = ["000001.SH", "600519.SH", "510300.SH"]
    instruments = env.repo.store.data_dir / "instruments" / "instruments.parquet"
    instruments.parent.mkdir()
    pl.DataFrame({"symbol": ["600000.SH", "600519.SH"]}).write_parquet(instruments)

    response = env.client.post("/api/kline/sync_minute", json={
        "start_date": "2026-10-19", "end_date": "2026-10-20",
    })
    assert response.status_code == 200, response.text
    job_id = response.json()["job_id"]
    wait_for(lambda: env.store.get(job_id)["status"] == "succeeded")
    args, kwargs = env.sync.call_args
    assert args[0] == ["510300.SH", "600000.SH", "600519.SH"]
    assert kwargs["date_range"] == (date(2026, 10, 19), date(2026, 10, 20))
    env.pool.assert_called_once_with("watchlist")
    job = env.store.get(job_id)
    assert job["result"] == {"minute_rows": 480, "universe_size": 3}
    assert "2026-10-19 至 2026-10-20 分钟 K 拉取完成" in job["log"][-1]["msg"]


@pytest.mark.parametrize("body", [
    {"start_date": "2026-10-19"},
    {"start_date": "20261019", "end_date": "2026-10-20"},
    {"start_date": "2026-10-21", "end_date": "2026-10-20"},
    {"start_date": "2026-10-20", "end_date": "2026-10-22"},
    {"start_date": "2026-10-20", "end_date": "2026-10-21", "days": 5},
])
def test_manual_minute_range_rejects_invalid_dates_before_creating_a_job(repair_env, monkeypatch, body):
    monkeypatch.setattr(kline, "cn_today", lambda: date(2026, 10, 21))
    response = repair_env.client.post("/api/kline/sync_minute", json=body)
    assert response.status_code == 400
    assert repair_env.store.active_id() is None
    repair_env.sync.assert_not_called()


def test_day_reload_routes_selected_assets_and_reports_progress(repair_env, monkeypatch):
    env = repair_env

    def reload(repo, capset, day, groups, *, on_chunk_done, before_write, on_updated):
        assert repo is env.repo
        assert day == date(2026, 10, 20)
        assert groups == {"stock": ["600000.SH"], "etf": ["510300.SH"]}
        on_chunk_done(1, 2, day.isoformat())
        before_write()
        return {"minute_rows": 3, "minute_added": 1, "minute_updated": 2,
                "minute_received": 10, "minute_missing": 7}

    monkeypatch.setattr(kline, "cn_today", lambda: date(2026, 10, 21))
    monkeypatch.setattr(kline.kline_sync, "reload_minute_day", reload)
    response = env.client.post("/api/kline/reload_minute_day", json={
        "date": "2026-10-20", "symbols": [" 600000.sh ", "510300.SH", "600000.SH"],
    })
    assert response.status_code == 200, response.text
    job_id = response.json()["job_id"]
    wait_for(lambda: env.store.get(job_id)["status"] == "succeeded")
    job = env.store.get(job_id)
    assert job["result"] == {"minute_rows": 3, "minute_added": 1, "minute_updated": 2,
                             "minute_received": 10, "minute_missing": 7, "universe_size": 2}
    assert any(entry["msg"] == "正在重拉 2026-10-20 的分钟K…" for entry in job["log"])
    assert "预计仍缺 7 根" in job["log"][-1]["msg"]
    env.sync.assert_not_called()
    env.pool.assert_not_called()


@pytest.mark.parametrize("body", [
    {"date": "20261020", "symbols": ["600000.SH"]},
    {"date": "2026-10-22", "symbols": ["600000.SH"]},
    {"date": "2026-10-20", "symbols": []},
    {"date": "2026-10-20", "symbols": ["000001.SH"]},
])
def test_day_reload_rejects_invalid_targets(repair_env, monkeypatch, body):
    monkeypatch.setattr(kline, "cn_today", lambda: date(2026, 10, 21))
    response = repair_env.client.post("/api/kline/reload_minute_day", json=body)
    assert response.status_code == 400
    assert repair_env.store.active_id() is None


@pytest.mark.parametrize("symbols", [None, [], "600000.SH", [None], [""], [" "], [123],
                                         ["600000.SH"] * 2001, ["000001.SH"], ["510300.SH"]])
def test_repair_rejects_invalid_scope_before_creating_job(repair_env, symbols):
    env = repair_env
    response = env.client.post("/api/kline/repair_minute_gaps", json={"symbols": symbols})
    assert response.status_code == 400
    env.sync.assert_not_called()
    assert env.store.active_id() is None


def test_repair_requires_usable_minute_provider(repair_env, monkeypatch):
    monkeypatch.setattr(kline, "_minute_allowed", lambda _: False)
    response = repair_env.client.post("/api/kline/repair_minute_gaps", json={"symbols": ["600000.SH"]})
    assert response.status_code == 403
    assert "数据源" in response.json()["detail"]
    repair_env.sync.assert_not_called()


@pytest.mark.parametrize(("route", "body"), [
    ("repair_minute_gaps", {"symbols": ["600000.SH"]}),
    ("sync_minute", {"start_date": "2024-09-06", "end_date": "2024-09-06"}),
])
def test_explicit_minute_requests_do_not_reuse_unrelated_pending_jobs(repair_env, route, body):
    env = repair_env
    existing_id, _ = env.store.create()
    response = env.client.post(f"/api/kline/{route}", json=body)
    assert response.status_code == 409
    assert env.store.active_id() == existing_id
    env.sync.assert_not_called()


def test_failed_repair_refreshes_partial_data_and_reports_error(repair_env):
    env = repair_env
    env.sync.side_effect = ValueError("分钟数据源连接中断")
    response = env.client.post("/api/kline/repair_minute_gaps", json={"symbols": ["600000.SH"]})
    assert response.status_code == 200
    job_id = response.json()["job_id"]
    wait_for(lambda: env.store.get(job_id)["status"] == "failed")
    assert "分钟数据源连接中断" in env.store.get(job_id)["error"]
    env.refresh.assert_called_once_with(env.repo, "kline_minute")
    env.invalidate.assert_called()
    wait_for(lambda: env.limiter.in_use == 0)


def test_zero_rows_are_reported_without_claiming_gaps_fixed(repair_env):
    env = repair_env
    env.sync.return_value = 0
    response = env.client.post("/api/kline/repair_minute_gaps", json={"symbols": ["600000.SH"]})
    assert response.status_code == 200
    job_id = response.json()["job_id"]
    wait_for(lambda: env.store.get(job_id)["status"] == "succeeded")
    job = env.store.get(job_id)
    assert job["result"]["minute_rows"] == 0
    assert "补齐成功" not in str(job["log"])


def test_cancelled_repair_refreshes_partial_data_and_releases_capacity(repair_env):
    env = repair_env
    entered, finish = threading.Event(), threading.Event()

    def sync(*args, **kwargs):
        entered.set()
        assert finish.wait(3)
        kwargs["on_chunk_done"](1, 2, "最近窗口")
        raise AssertionError("取消后不得继续拉取")

    env.sync.side_effect = sync
    response = env.client.post("/api/kline/repair_minute_gaps", json={"symbols": ["600000.SH"]})
    assert response.status_code == 200
    job_id = response.json()["job_id"]
    try:
        assert entered.wait(1)
        env.store.terminate(job_id, "用户停止分钟补拉")
    finally:
        finish.set()
    wait_for(lambda: env.limiter.in_use == 0)
    assert env.store.get(job_id)["status"] == "failed"
    assert "用户停止" in env.store.get(job_id)["error"]
    assert env.store.get(job_id)["stage"] == "sync_minute"
    env.refresh.assert_called_once_with(env.repo, "kline_minute")

@pytest.mark.parametrize("body", [
    {"targets": []}, {"targets": [None]}, {"targets": [{"symbol": " "}]},
    {"targets": [{"symbol": "600000.SH", "date": "20250103"}]},
    {"targets": [{"symbol": "600000.SH", "date": "2999-01-03"}]},
    {"targets": [{"symbol": "510300.SH", "date": "2025-01-03"}]},
    {"symbols": ["600000.SH"], "targets": [{"symbol": "600000.SH", "date": "2025-01-03"}]},
])
def test_repair_rejects_invalid_date_targets(repair_env, body):
    assert repair_env.client.post("/api/kline/repair_minute_gaps", json=body).status_code == 400
    repair_env.sync.assert_not_called()


def test_dated_job_rechecks_real_partitions_and_exposes_partial_source(repair_env, monkeypatch):
    env = repair_env
    root = env.repo.store.data_dir
    repo = KlineRepository(DataStore(root))
    env.client.app.state.repo = repo
    env.client.app.state.capabilities = CapabilitySet()
    symbol = "600000.SH"
    days = [date(2025, 1, 2), date(2025, 1, 3)]
    monkeypatch.setattr(kline, "cn_today", lambda: days[-1] + timedelta(days=1))
    windows = []

    def bars(day):
        dt = datetime.combine(day, datetime.min.time())
        timestamps = [dt + timedelta(hours=h, minutes=i) for h, m in [(9, 31), (13, 1)] for i in range(m, m + 120)]
        return pl.DataFrame({"datetime": timestamps, "symbol": symbol, "open": 5., "high": 5., "low": 5.,
                             "close": 5., "volume": 100., "amount": 500.})

    class Source:
        def get_minute(self, symbols, *, start_time, end_time, **_):
            day = start_time.date()
            assert end_time.date() == day
            windows.append((day, symbols))
            return bars(day) if day == days[0] else bars(day).tail(120)

    monkeypatch.setattr(kline.kline_sync, "sync_and_persist_minute", sync_and_persist_minute)
    monkeypatch.setattr(kline.kline_sync, "_selected_minute_provider_name", lambda: "test")
    monkeypatch.setattr(kline.kline_sync, "_resolve_minute_provider", lambda _: (Source(), False, None))
    for day in days:
        kline.kline_sync._write_minute_partition(bars(day).tail(120), root / "kline_minute")
    targets = [{"symbol": symbol, "date": d.isoformat()} for d in days]
    for expected_added in [120, 0]:
        response = env.client.post("/api/kline/repair_minute_gaps", json={"targets": [*targets, targets[0]]})
        assert response.status_code == 200, response.text
        job_id = response.json()["job_id"]
        wait_for(lambda key=job_id: env.store.get(key)["status"] in ("succeeded", "failed"))
        job = env.store.get(job_id)
        assert job["status"] == "succeeded", job.get("error")
        assert job["result"] == {"minute_rows": expected_added, "universe_size": 1,
                                 "requested_gaps": 2, "remaining_gaps": 1}
        wait_for(lambda: env.limiter.in_use == 0)
    assert windows == [(d, [symbol]) for d in days] * 2
    sessions = env.client.get("/api/kline/minute-range", params={"symbol": symbol, "days": 2}).json()["sessions"]
    assert [(s["date"], s["partial"], len(s["rows"])) for s in sessions] == [
        ("2025-01-02", False, 240), ("2025-01-03", True, 120),
    ]
    report = env.client.get("/api/kline/minute-gaps").json()
    assert [(g["date"], g["first_time"]) for g in report["gaps"]] == [("2025-01-03", "13:01")]


def test_etf_check_and_repair_fill_only_missing_minutes(repair_env, monkeypatch):
    env = repair_env
    root = env.repo.store.data_dir
    repo = KlineRepository(DataStore(root))
    env.client.app.state.repo = repo
    env.client.app.state.capabilities = CapabilitySet()
    sym = "518880.SH"
    day = date(2026, 1, 6)
    repo.save_etf_instruments(pl.DataFrame({"symbol": [sym], "name": ["ETF"]}))
    monkeypatch.setattr(kline, "cn_today", lambda: day + timedelta(days=1))
    ticks = [datetime(2026, 1, 6, h, m) + timedelta(minutes=i) for h, m in [(9, 31), (13, 1)] for i in range(120)]
    frames = pl.DataFrame({"symbol": sym, "datetime": ticks, "close": 2., "open": 2., "low": 2., "high": 2.,
                           "volume": 10., "amount": 20.})
    folder = root / "kline_etf_minute"
    part = folder / f"date={day}" / "part.parquet"
    daily = root / "kline_etf_daily" / part.parent.name / part.name
    daily.parent.mkdir(parents=True)
    frames.head(1).select("symbol", "volume", "amount").write_parquet(daily)
    kline.kline_sync._write_minute_partition(frames.tail(239), folder)
    stock = root / "kline_minute"
    kline.kline_sync._write_minute_partition(frames.head(1).with_columns(pl.lit("600000.SH").alias("symbol")), stock)
    original = (stock / part.parent.name / part.name).read_bytes()
    calls = []

    class Source:
        def get_minute(self, symbols, *, asset_type, **_):
            calls.append((symbols, asset_type))
            return frames.with_columns(pl.lit(3.).alias("high"))

    monkeypatch.setattr(kline.kline_sync, "sync_and_persist_minute", sync_and_persist_minute)
    monkeypatch.setattr(kline.kline_sync, "_selected_minute_provider_name", lambda: "test")
    monkeypatch.setattr(kline.kline_sync, "_resolve_minute_provider", lambda _: (Source(), False, None))
    report = env.client.get("/api/kline/minute-gaps?asset_type=etf").json()
    assert [(r["symbol"], r["missing_bars"]) for r in report["gaps"]] == [(sym, 1)]
    query = {"symbol": sym, "date": str(day)}
    single = env.client.get("/api/kline/minute", params=query).json()
    assert (single["source"], single["covered_bars"]) == ("local_partial", 239)
    res = env.client.post("/api/kline/repair_minute_gaps", json={
        "asset_type": "etf", "targets": [{"symbol": sym, "date": str(day)}],
    })
    assert res.status_code == 200
    job_id = res.json()["job_id"]
    wait_for(lambda: env.store.get(job_id)["status"] in ("succeeded", "failed"))
    job = env.store.get(job_id)
    assert job["status"] == "succeeded", job.get("error")
    assert job["result"]["remaining_gaps"] == 0 and job["result"]["minute_rows"] == 1
    assert calls == [([sym], "etf")]
    assert pl.read_parquet(part)["high"].to_list() == [3.] + [2.] * 239
    assert (stock / part.parent.name / part.name).read_bytes() == original
    assert env.client.get("/api/kline/minute-gaps?asset_type=etf").json()["gaps"] == []
    assert env.client.get("/api/kline/minute", params=query).json()["source"] == "local"
    repo.store.close()
