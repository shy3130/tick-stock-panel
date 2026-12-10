"""盘后管道指数 / ETF 同步互相隔离。

指数与 ETF 存储、数据源开关都独立, 但曾共用一个 try 块: 指数链路任一异常
都会跳过当天整个 ETF 同步 (维表 + 日K), 且日志/stage_errors 分不清是谁失败。
"""
from __future__ import annotations

from datetime import date
from pathlib import Path
from types import SimpleNamespace

import polars as pl

from app.jobs import daily_pipeline
from app.services import data_integrity, preferences
from app.tickflow.capabilities import Cap, CapabilityLimits, CapabilitySet


def _run_pipeline(tmp_path: Path, monkeypatch, *, index_fails: bool, etf_fails: bool):
    monkeypatch.setattr(daily_pipeline.settings, "data_dir", tmp_path)
    monkeypatch.setattr(preferences, "load", lambda: {
        "pipeline_pull_a_share": False, "pipeline_pull_index": True,
        "pipeline_pull_etf": True, "pipeline_regime_enabled": False,
        "minute_sync_enabled": False, "daily_data_provider": "tickflow",
        "adj_factor_provider": "tickflow",
    })
    monkeypatch.setattr(daily_pipeline.instrument_sync, "sync_instruments", lambda *_: 0)
    monkeypatch.setattr(daily_pipeline, "_resolve_universe", lambda *_: [])
    monkeypatch.setattr(daily_pipeline, "_invalidate", lambda *_: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_views", lambda *_: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_single_view", lambda *_: None)
    monkeypatch.setattr(data_integrity, "scan_recent_integrity", lambda *_, **__: [])

    calls: list[str] = []
    index_sync = daily_pipeline.index_sync

    def fake_index_instruments(*_args, **_kwargs):
        calls.append("index_instruments")
        if index_fails:
            raise RuntimeError("index source boom")
        return 4

    def fake_index_daily(*_args, **_kwargs):
        calls.append("index_daily")
        return 4

    def fake_etf_instruments(*_args, **_kwargs):
        calls.append("etf_instruments")
        if etf_fails:
            raise RuntimeError("etf source boom")
        return 0

    def fake_etf_daily(*_args, **_kwargs):
        calls.append("etf_daily")
        return 0

    monkeypatch.setattr(index_sync, "sync_index_instruments", fake_index_instruments)
    monkeypatch.setattr(index_sync, "sync_and_persist_index_daily", fake_index_daily)
    monkeypatch.setattr(index_sync, "sync_etf_instruments", fake_etf_instruments)
    monkeypatch.setattr(index_sync, "sync_and_persist_etf_daily", fake_etf_daily)

    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        latest_daily_date=lambda: date(2026, 9, 28),
        get_etf_instruments=lambda: pl.DataFrame(),
        refresh_index_views=lambda: calls.append("refresh_index_views"),
    )
    capset = CapabilitySet({Cap.KLINE_DAILY_BATCH: CapabilityLimits()})
    try:
        daily_pipeline.run_now(repo, capset)
        errors: list[str] = []
    except daily_pipeline.PipelineStageError as e:
        errors = e.errors
    return calls, errors


def test_index_failure_does_not_skip_etf_sync(tmp_path, monkeypatch):
    calls, errors = _run_pipeline(tmp_path, monkeypatch, index_fails=True, etf_fails=False)

    assert "etf_instruments" in calls
    assert "etf_daily" in calls
    sync_errors = [e for e in errors if "boom" in e]
    assert len(sync_errors) == 1
    assert sync_errors[0].startswith("index sync:")


def test_etf_failure_keeps_index_sync_and_views(tmp_path, monkeypatch):
    calls, errors = _run_pipeline(tmp_path, monkeypatch, index_fails=False, etf_fails=True)

    assert "index_daily" in calls
    assert "refresh_index_views" in calls
    sync_errors = [e for e in errors if "boom" in e]
    assert len(sync_errors) == 1
    assert sync_errors[0].startswith("etf sync:")


def test_both_succeed_without_sync_errors(tmp_path, monkeypatch):
    calls, errors = _run_pipeline(tmp_path, monkeypatch, index_fails=False, etf_fails=False)

    assert calls.count("refresh_index_views") == 1
    assert {"index_daily", "etf_daily"} <= set(calls)
    assert not [e for e in errors if "sync:" in e]
