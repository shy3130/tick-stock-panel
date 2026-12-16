"""ETF 维表刷新必须独立于 pipeline_pull_etf: 实时落盘按维表把快照分成股票/ETF 两族,
维表滞后时新上市 ETF 会被当成股票写进 kline_daily, 而个股日K取数永不覆盖这些行。"""
from __future__ import annotations

import contextlib
from datetime import date
from types import SimpleNamespace

import pytest

from app.services import index_sync, instrument_sync, preferences

TODAY = date(2026, 10, 30)


@pytest.mark.parametrize("pull_etf", [False, True])
def test_pipeline_refreshes_etf_dimension_regardless_of_pull_pref(tmp_path, monkeypatch, pull_etf):
    from app.jobs import daily_pipeline
    from app.tickflow.repository import DataStore, KlineRepository

    monkeypatch.setattr("app.config.settings.data_dir", tmp_path)
    monkeypatch.setattr(instrument_sync, "sync_instruments", lambda data_dir: 0)
    monkeypatch.setattr(daily_pipeline, "cn_today", lambda: TODAY)
    monkeypatch.setattr(daily_pipeline, "_resolve_universe", lambda *args: ["600001.SH"])
    monkeypatch.setattr(daily_pipeline, "run_pipeline", lambda **kwargs: 0)
    monkeypatch.setattr(preferences, "load", lambda: {
        "pipeline_pull_a_share": False,
        "pipeline_pull_index": False,
        "pipeline_pull_etf": pull_etf,
        "minute_sync_enabled": False,
        "pipeline_regime_enabled": False,
    })
    synced: list[str] = []
    monkeypatch.setattr(index_sync, "sync_etf_instruments", lambda repo: synced.append("etf") or 0)

    repo = KlineRepository(DataStore(tmp_path))
    # 其余阶段在无能力/关闭拉取时可能软失败, 与本用例无关。
    with contextlib.suppress(daily_pipeline.PipelineStageError):
        daily_pipeline.run_now(repo, SimpleNamespace(has=lambda key: False))

    assert synced == ["etf"]


def test_etf_dimension_failure_does_not_break_the_pipeline(tmp_path, monkeypatch):
    from app.jobs import daily_pipeline
    from app.tickflow.repository import DataStore, KlineRepository

    monkeypatch.setattr("app.config.settings.data_dir", tmp_path)
    monkeypatch.setattr(instrument_sync, "sync_instruments", lambda data_dir: 0)
    monkeypatch.setattr(daily_pipeline, "cn_today", lambda: TODAY)
    monkeypatch.setattr(daily_pipeline, "_resolve_universe", lambda *args: ["600001.SH"])
    monkeypatch.setattr(daily_pipeline, "run_pipeline", lambda **kwargs: 0)
    monkeypatch.setattr(preferences, "load", lambda: {
        "pipeline_pull_a_share": False,
        "pipeline_pull_index": False,
        "pipeline_pull_etf": False,
        "minute_sync_enabled": False,
        "pipeline_regime_enabled": False,
    })

    def boom(repo):
        raise RuntimeError("源不提供 ETF 维表")

    monkeypatch.setattr(index_sync, "sync_etf_instruments", boom)
    repo = KlineRepository(DataStore(tmp_path))
    try:
        result = daily_pipeline.run_now(repo, SimpleNamespace(has=lambda key: False))
    except daily_pipeline.PipelineStageError:
        pass  # 末尾的软失败汇总可以接受, 关键是维表异常没有中断管道
    except RuntimeError as exc:
        pytest.fail(f"ETF 维表同步失败不应中断盘后管道: {exc}")
    else:
        assert "sync_instruments" in result or result["skipped_stages"] is not None
