"""三市名单要一起更新。空响应、请求异常都不能让旧名单缺市。"""
from __future__ import annotations

from collections import Counter
from datetime import date
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import pipeline
from app.api.kline import search_instruments
from app.data_providers import custom
from app.data_providers.capability_set import CapabilitySet
from app.jobs import daily_pipeline
from app.services import instrument_sync, pipeline_jobs, preferences
from app.tickflow.repository import DataStore, KlineRepository

SYMBOLS = {"SH": ["600312.SH"], "SZ": ["000001.SZ", "300996.SZ"], "BJ": ["920001.BJ"]}
ALL_SYMBOLS = [symbol for symbols in SYMBOLS.values() for symbol in symbols]


def _seed(path, markets=SYMBOLS):
    target = path / "instruments" / "instruments.parquet"
    target.parent.mkdir(exist_ok=True)
    pl.DataFrame([
        {"symbol": symbol, "name": "旧名称", "as_of": date(2026, 12, 23)}
        for ex in markets for symbol in SYMBOLS[ex]
    ]).write_parquet(target)
    return target


@pytest.fixture
def requests_by_market(monkeypatch):
    calls = Counter()
    replies = {ex: [] for ex in SYMBOLS}

    def fetch(ex, *, instrument_type):
        assert instrument_type == "stock"
        calls[ex] += 1
        if replies[ex]:
            reply = replies[ex].pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        return [{"symbol": symbol, "name": "新名称"} for symbol in SYMBOLS[ex]]

    client = SimpleNamespace(exchanges=SimpleNamespace(get_instruments=fetch))
    monkeypatch.setattr(preferences, "get_instruments_data_provider", lambda: "tickflow")
    monkeypatch.setattr(instrument_sync, "get_client", lambda: client)
    monkeypatch.setattr(instrument_sync.tf_client, "current_mode", lambda: "none")
    monkeypatch.setattr(instrument_sync, "sleep", Mock())
    # 迷你市场样本(三市共 4 只): 只下调「全市场唯一代码下限」, 主线结构校验照常生效。
    monkeypatch.setattr(instrument_sync, "_MIN_VALID_ROWS", 0)
    return replies, calls


@pytest.mark.parametrize("market", SYMBOLS)
def test_only_retry_unavailable_market(tmp_path, requests_by_market, market):
    replies, calls = requests_by_market
    replies[market] = [TimeoutError(), []]
    target = _seed(tmp_path)

    assert instrument_sync.sync_instruments(tmp_path) == len(ALL_SYMBOLS)
    assert calls == {ex: 3 if ex == market else 1 for ex in SYMBOLS}
    assert [c.args[0] for c in instrument_sync.sleep.call_args_list] == [1, 2]
    updated = pl.read_parquet(target)
    assert updated["symbol"].to_list() == ALL_SYMBOLS
    assert updated["name"].to_list() == ["新名称"] * len(ALL_SYMBOLS)


@pytest.mark.parametrize("market", SYMBOLS)
@pytest.mark.parametrize("reply", [[], None, TimeoutError("private-url"), [{"symbol": None}]])
def test_failure_never_replaces_previous_file(tmp_path, requests_by_market, market, reply, caplog):
    replies, calls = requests_by_market
    replies[market] = [reply] * 3
    target = _seed(tmp_path)
    before = (target.read_bytes(), target.stat().st_mtime_ns)

    with pytest.raises(instrument_sync.InstrumentSyncError, match=rf"{market}.*重试.*保留") as failure:
        instrument_sync.sync_instruments(tmp_path)

    assert "private-url" not in str(failure.value) + caplog.text
    assert calls == {ex: 3 if ex == market else 1 for ex in SYMBOLS}
    assert (target.read_bytes(), target.stat().st_mtime_ns) == before


def test_first_sync_cannot_publish_partial_list(tmp_path, requests_by_market):
    replies, calls = requests_by_market
    replies["SZ"] = [[{"symbol": "600312.SH"}]] * 3
    replies["BJ"] = [[]] * 3
    with pytest.raises(instrument_sync.InstrumentSyncError, match=r"SZ.*BJ.*未写入"):
        instrument_sync.sync_instruments(tmp_path)
    assert calls == {"SH": 1, "SZ": 3, "BJ": 3}
    assert not (tmp_path / "instruments" / "instruments.parquet").exists()


@pytest.mark.parametrize("remaining", ["000001.SZ", "300996.SZ"])
def test_partial_shenzhen_response_cannot_drop_whole_code_range(tmp_path, requests_by_market, remaining):
    replies, calls = requests_by_market
    target = _seed(tmp_path)
    before = target.read_bytes()
    replies["SZ"] = [[{"symbol": remaining}]] * 3

    with pytest.raises(instrument_sync.InstrumentSyncError, match=r"深市.*保留"):
        instrument_sync.sync_instruments(tmp_path)
    assert calls == {"SH": 1, "SZ": 3, "BJ": 1}
    assert target.read_bytes() == before


@pytest.mark.parametrize("symbols", [
    ["000001.SZ"], ["300996.SZ"], ["00oops.SZ", "300996.SZ"],
    [*SYMBOLS["SZ"], "300996.SZ"], [*SYMBOLS["SZ"], "600312.SH"],
])
def test_incomplete_or_invalid_shenzhen_cannot_be_published_on_first_sync(
    tmp_path, requests_by_market, symbols,
):
    replies, _ = requests_by_market
    replies["SZ"] = [[{"symbol": s} for s in symbols]] * 3
    with pytest.raises(instrument_sync.InstrumentSyncError, match=r"深市.*未写入"):
        instrument_sync.sync_instruments(tmp_path)
    assert not (tmp_path / "instruments" / "instruments.parquet").exists()


def test_successful_sync_restores_both_shenzhen_ranges(tmp_path, requests_by_market):
    replies, _ = requests_by_market
    target = _seed(tmp_path, ["SH", "BJ"])
    repo = KlineRepository(DataStore(tmp_path))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=repo)))

    def search(code):
        return search_instruments(request, q=code, limit=10, asset_types="stock")["results"]

    assert not search("000001") and not search("300750")
    replies["SZ"] = [[], [{"symbol": "000001.SZ"}, {"symbol": "300750.SZ"}]]
    assert daily_pipeline.run_instruments_sync(repo)["instruments_rows"] == 4
    assert search("000001")[0]["symbol"] == "000001.SZ"
    assert search("300750")[0]["symbol"] == "300750.SZ"
    assert set(pl.read_parquet(target)["symbol"]) == {"600312.SH", "000001.SZ", "300750.SZ", "920001.BJ"}


def test_retry_discards_all_rows_of_malformed_response(tmp_path, requests_by_market):
    replies, calls = requests_by_market
    replies["SZ"] = [[{"symbol": "002969.SZ"}, {"symbol": None}]]
    assert instrument_sync.sync_instruments(tmp_path) == len(ALL_SYMBOLS)
    assert calls == {"SH": 1, "SZ": 2, "BJ": 1}
    updated = pl.read_parquet(tmp_path / "instruments" / "instruments.parquet")
    assert updated["symbol"].to_list() == ALL_SYMBOLS


def test_free_sdk_does_not_multiply_retries(tmp_path, monkeypatch):
    client = instrument_sync.tf_client
    monkeypatch.setattr(client, "_single_attempt_client", None)
    monkeypatch.setattr(client.secrets_store, "get_tickflow_key", lambda: None)
    monkeypatch.setattr(preferences, "get_instruments_data_provider", lambda: "tickflow")
    monkeypatch.setattr(instrument_sync, "sleep", Mock())
    send = Mock(return_value=httpx.Response(503, json={}))
    monkeypatch.setattr(httpx.Client, "request", send)

    with pytest.raises(instrument_sync.InstrumentSyncError, match=r"SH.*SZ.*BJ"):
        instrument_sync.sync_instruments(tmp_path)
    assert send.call_count == 9  # 三市各三次，含首次


def _patch_custom_instrument_source(monkeypatch, name: str, provider) -> None:
    """把维表候选源固定成单个自定义源: 声明了 instruments 且可用。"""
    monkeypatch.setattr(preferences, "get_instruments_data_provider", lambda: name)
    monkeypatch.setattr(preferences, "explicit_instruments_data_provider", lambda: name)
    monkeypatch.setattr(custom, "is_custom_provider", lambda requested: requested == name)
    monkeypatch.setattr(custom, "list_plugins", lambda: [
        {"name": name, "datasets": ["instruments"], "available": True},
    ])
    monkeypatch.setattr(custom, "list_sources", lambda: [])
    monkeypatch.setattr(custom, "get_provider", lambda requested: provider)


def test_custom_source_without_instrument_api_uses_tickflow(tmp_path, monkeypatch, requests_by_market):
    _, calls = requests_by_market
    monkeypatch.setattr(preferences, "get_instruments_data_provider", lambda: "customsrc")
    monkeypatch.setattr(preferences, "explicit_instruments_data_provider", lambda: "customsrc")
    monkeypatch.setattr(custom, "is_custom_provider", lambda name: True)
    monkeypatch.setattr(custom, "get_provider", lambda name: object())
    # 候选源列表只收「声明了 instruments 数据集」的源; 该源未声明 → 直接回退 TickFlow
    monkeypatch.setattr(custom, "list_plugins", lambda: [])
    monkeypatch.setattr(custom, "list_sources", lambda: [])

    assert instrument_sync.sync_instruments(tmp_path) == len(ALL_SYMBOLS)
    assert calls == {"SH": 1, "SZ": 1, "BJ": 1}


@pytest.mark.parametrize("recovers", [True, False])
def test_custom_source_retries_whole_snapshot_without_mixing_rounds(
    tmp_path, monkeypatch, requests_by_market, recovers,
):
    """自定义源: 快照不完整就整份重试(不拼凑不同轮次的行), 恢复则写完, 否则抛错。"""
    _, calls = requests_by_market
    target = _seed(tmp_path)
    before = target.read_bytes()
    rows = [{"symbol": symbol} for symbol in ALL_SYMBOLS]
    incomplete = rows[:2]  # 只有沪市 + 深市 00 段: 缺 30 段与北交所 → 整份作废
    provider = Mock()
    provider.get_instruments.side_effect = (
        [incomplete, rows] if recovers else [incomplete, incomplete, incomplete]
    )
    _patch_custom_instrument_source(monkeypatch, "customsrc", provider)

    if recovers:
        assert instrument_sync.sync_instruments(tmp_path) == len(ALL_SYMBOLS)
        assert pl.read_parquet(target)["symbol"].to_list() == ALL_SYMBOLS
    else:
        with pytest.raises(instrument_sync.InstrumentSyncError, match="重试") as failure:
            instrument_sync.sync_instruments(tmp_path)
        assert failure.value.can_reuse is True
        assert target.read_bytes() == before
    assert provider.get_instruments.call_count == (2 if recovers else 3)
    assert not calls  # 自定义源可用时绝不请求 TickFlow


def test_premarket_job_reports_failure_without_refreshing_caches(
    tmp_path, monkeypatch, requests_by_market,
):
    replies, _ = requests_by_market
    replies["SZ"] = [[]] * 3
    _seed(tmp_path)
    repo = Mock()
    repo.store.data_dir = tmp_path
    jobs = pipeline_jobs.JobStore(store_dir=tmp_path / "jobs")
    monkeypatch.setattr(pipeline_jobs, "job_store", jobs)
    refresh = Mock()
    monkeypatch.setattr(daily_pipeline, "_refresh_instruments_view", refresh)

    def run(on_progress):
        on_progress("sync_instruments", 0, "同步个股维表…")
        return daily_pipeline.run_instruments_sync(repo)

    assert not daily_pipeline._run_tracked(run, "instruments_sync")
    job = jobs.list_recent()[0]
    assert job["status"] == "failed"
    assert "深市" in job["error"] and "保留" in job["error"] and "立即同步" in job["error"]
    refresh.assert_not_called()
    repo.clear_cache.assert_not_called()
    repo.refresh_cache.assert_not_called()


@pytest.mark.parametrize("previous", ["absent", "missing_sz", "partial_sz", "unreadable"])
def test_pipeline_stops_without_complete_universe(tmp_path, monkeypatch, requests_by_market, previous):
    replies, _ = requests_by_market
    replies["SZ"] = [[]] * 3
    if previous != "absent":
        target = _seed(tmp_path, ["SH", "BJ"])
        if previous == "partial_sz":
            previous_rows = pl.read_parquet(_seed(tmp_path))
            previous_rows.filter(pl.col("symbol") != "000001.SZ").write_parquet(target)
        if previous == "unreadable":
            target.write_bytes(b"broken")
        before = target.read_bytes()
    resolve = Mock()
    monkeypatch.setattr(daily_pipeline, "_resolve_universe", resolve)
    repo = KlineRepository(DataStore(tmp_path))

    with pytest.raises(instrument_sync.InstrumentSyncError, match="暂无完整名单"):
        daily_pipeline.run_now(repo, CapabilitySet(set()))
    resolve.assert_not_called()
    if previous != "absent":
        assert target.read_bytes() == before


@pytest.mark.parametrize("manual", [False, True])
def test_postmarket_keeps_search_and_universe_and_reports_failure(
    tmp_path, monkeypatch, requests_by_market, manual,
):
    replies, _ = requests_by_market
    replies["SZ"] = [TimeoutError()] * 3
    target = _seed(tmp_path)
    before = target.read_bytes()
    jobs = pipeline_jobs.JobStore(store_dir=tmp_path / "jobs")
    monkeypatch.setattr(pipeline_jobs, "job_store", jobs)
    monkeypatch.setattr(daily_pipeline.settings, "data_dir", tmp_path)
    monkeypatch.setattr(daily_pipeline, "get_pool", lambda name: [])
    monkeypatch.setattr(preferences, "load", lambda: {
        "pipeline_pull_a_share": False, "pipeline_pull_etf": False, "pipeline_pull_index": False,
        "pipeline_regime_enabled": False, "minute_sync_enabled": False,
    })
    repo = KlineRepository(DataStore(tmp_path))

    if manual:
        monkeypatch.setattr(pipeline, "job_store", jobs)
        app = FastAPI()
        app.include_router(pipeline.router)
        app.state.repo = repo
        app.state.capabilities = CapabilitySet(set())
        with TestClient(app) as client:
            job_id = client.post("/api/pipeline/run").json()["job_id"]
            deadline = monotonic() + 5
            while jobs.active_id() and monotonic() < deadline:
                sleep(0.01)
            summary = client.get("/api/pipeline/jobs?limit=1").json()["jobs"][0]
            assert summary["stage"] == "sync_instruments" and "深市" in summary["error"]
            job = client.get(f"/api/pipeline/jobs/{job_id}").json()
    else:
        def run(on_progress):
            return daily_pipeline.run_now(repo, CapabilitySet(set()), on_progress=on_progress)

        assert not daily_pipeline._run_tracked(run, "daily_pipeline")
        job = jobs.get(jobs.list_recent()[0]["id"])
    assert job["status"] == "failed" and job["stage"] == "sync_instruments"
    assert job["log"][-1]["stage"] == "done"
    assert "深市" in job["error"] and "保留" in job["error"]
    assert any("标的池规模:4 只" in entry["msg"] for entry in job["log"])
    assert target.read_bytes() == before
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=repo)))
    results = search_instruments(request, q="300996", limit=10, asset_types="stock")["results"]
    assert results[0]["symbol"] == "300996.SZ" and results[0]["name"] == "旧名称"
