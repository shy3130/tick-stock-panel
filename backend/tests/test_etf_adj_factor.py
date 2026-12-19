"""ETF 除权因子: 增量日K 必须用完整本地历史重算前复权 (issue #362)。

股票路径在新除权事件到达后会重算受影响标的的全部日期。ETF 路径只把本次
拉取窗口送进 compute_enriched, 历史分区停在未复权价, 日K 在拆分日留下跳空。
"""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import kline
from app.data_providers import custom
from app.data_providers.base import ProviderRequestError
from app.data_providers.custom.config import CustomSourceConfig, DatasetConfig
from app.data_providers.custom.provider import GenericHTTPProvider
from app.jobs import daily_pipeline
from app.market_time import CN_TZ
from app.services import data_integrity, index_sync, kline_sync, minute_adjust, preferences
from app.tickflow.capabilities import Cap, CapabilityLimits, CapabilitySet
from app.tickflow.repository import DataStore, KlineRepository

ETF = "588200.SH"
PRE = date(2026, 3, 2)
EX = date(2026, 3, 3)
NEW = date(2026, 3, 4)
EX_FACTOR = 1.25
PRE_RAW = 10.0
EX_RAW = 8.0
NEW_RAW = 8.1
PRE_QFQ = PRE_RAW / EX_FACTOR  # 8.0


def _capset() -> CapabilitySet:
    return CapabilitySet(
        {
            Cap.KLINE_DAILY_BATCH: CapabilityLimits(batch=50, rpm=30),
            Cap.ADJ_FACTOR: CapabilityLimits(batch=50, rpm=30),
        }
    )


def _bar(day: date, close: float) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "symbol": [ETF],
            "date": [day],
            "open": [close],
            "high": [close],
            "low": [close],
            "close": [close],
            "volume": [1000.0],
            "amount": [close * 1000.0],
        }
    )


def _write_factor(data_dir, day: date, factor: float) -> None:
    out = data_dir / "adj_factor_etf" / "all.parquet"
    out.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {"symbol": [ETF], "trade_date": [day], "ex_factor": [factor]},
        schema={"symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64},
    ).write_parquet(out)


def _enriched_close(data_dir, day: date) -> float:
    part = data_dir / "kline_etf_enriched" / f"date={day.isoformat()}" / "part.parquet"
    df = pl.read_parquet(part).filter(pl.col("symbol") == ETF)
    assert df.height == 1
    return float(df["close"][0])


def test_etf_incremental_daily_reapplies_adj_to_history(tmp_path, monkeypatch):
    """本地已有拆分前未复权 enriched, 增量只拉新一日时, 历史收盘必须改写成前复权价。"""
    repo = KlineRepository(DataStore(tmp_path))
    repo.append_etf_daily(pl.concat([_bar(PRE, PRE_RAW), _bar(EX, EX_RAW)]))
    repo.append_etf_enriched(pl.concat([_bar(PRE, PRE_RAW), _bar(EX, EX_RAW)]))
    _write_factor(tmp_path, EX, EX_FACTOR)

    monkeypatch.setattr(
        index_sync.kline_sync,
        "sync_daily_batch",
        lambda *a, **k: _bar(NEW, NEW_RAW),
    )
    # 钉死日K路由为 tickflow: 本测试专测 TickFlow 分支, 不得被本机 preferences.json
    # 里配置的自定义日K源影响 (#502 后指数/ETF 同步路由跟随该偏好)。
    monkeypatch.setattr(index_sync.preferences, "get_daily_data_provider", lambda: "tickflow")
    monkeypatch.setattr(index_sync.preferences, "get_index_daily_batch_size", lambda: 50)

    written = index_sync.sync_and_persist_etf_daily(
        repo,
        _capset(),
        start_date=datetime(NEW.year, NEW.month, NEW.day),
        end_date=datetime(NEW.year, NEW.month, NEW.day, 15, 0),
        symbols_override=[ETF],
    )
    assert written == 1

    assert abs(_enriched_close(tmp_path, PRE) - PRE_QFQ) < 1e-9
    assert abs(_enriched_close(tmp_path, EX) - EX_RAW) < 1e-9
    assert abs(_enriched_close(tmp_path, NEW) - NEW_RAW) < 1e-9
    pre = pl.read_parquet(
        tmp_path / "kline_etf_enriched" / f"date={PRE.isoformat()}" / "part.parquet"
    ).filter(pl.col("symbol") == ETF)
    assert abs(float(pre["raw_close"][0]) - PRE_RAW) < 1e-9


def test_etf_adj_window_without_file_uses_history_start(tmp_path):
    start = datetime(2025, 3, 4)
    got = index_sync.etf_adj_factor_window_start(tmp_path / "missing.parquet", start)
    assert got == start


def test_legacy_file_does_not_prove_earlier_events_were_fetched(tmp_path):
    path = tmp_path / "all.parquet"
    pl.DataFrame(
        {
            "symbol": [ETF, ETF],
            "trade_date": [date(2025, 6, 1), date(2026, 1, 15)],
            "ex_factor": [1.05, 1.10],
        }
    ).write_parquet(path)
    got = index_sync.etf_adj_factor_window_start(path, datetime(2025, 3, 4))
    assert got == datetime(2025, 3, 4)


BANK = "512800.SH"
BEFORE_SPLIT = date(2025, 7, 4)
SPLIT = date(2025, 7, 7)
LATEST = date(2026, 12, 15)


@pytest.fixture
def etf_pipeline(tmp_path, monkeypatch):
    """盘后管道使用真实 ETF 仓库与复权计算，仅隔离网络和无关阶段。"""
    from app import market_time

    monkeypatch.setattr(market_time, "cn_now", lambda: datetime(2026, 12, 15, 16, tzinfo=CN_TZ))
    monkeypatch.setattr(daily_pipeline.settings, "data_dir", tmp_path)
    monkeypatch.setattr(daily_pipeline, "cn_today", lambda: LATEST)
    monkeypatch.setattr(daily_pipeline, "cn_now", lambda: datetime(2026, 12, 15, 16, tzinfo=CN_TZ))
    monkeypatch.setattr(daily_pipeline.instrument_sync, "sync_instruments", lambda *_: 0)
    monkeypatch.setattr(daily_pipeline, "_resolve_universe", lambda *_: [])
    monkeypatch.setattr(daily_pipeline, "run_pipeline", lambda **_: 0)
    monkeypatch.setattr(daily_pipeline, "_invalidate", lambda *_: None)
    monkeypatch.setattr(data_integrity, "scan_recent_integrity", lambda *_, **__: [])
    monkeypatch.setattr(kline_sync, "sync_and_persist_daily_batch", lambda *_, **__: 0)
    monkeypatch.setattr(index_sync, "sync_etf_instruments", lambda *_: 1)
    monkeypatch.setattr(preferences, "load", lambda: {
        "pipeline_pull_a_share": False, "pipeline_pull_index": False, "pipeline_pull_etf": True,
        "daily_data_provider": "tickflow", "adj_factor_provider": "tickflow",
        "minute_sync_enabled": False, "pipeline_regime_enabled": False,
    })
    repo = KlineRepository(DataStore(tmp_path))
    repo.save_etf_instruments(pl.DataFrame({"symbol": [BANK], "name": ["银行ETF华宝"]}))
    bars = pl.concat([_bar(BEFORE_SPLIT, 1.777), _bar(LATEST, 0.892)]).with_columns(
        pl.lit(BANK).alias("symbol"),
    )
    calls = []

    def ex_factors(symbols, *, start_time, end_time, **kwargs):
        assert symbols == [BANK]
        calls.append(datetime.fromtimestamp(start_time / 1000, CN_TZ))
        stamp = int(datetime(2025, 7, 7, tzinfo=CN_TZ).timestamp() * 1000)
        return {BANK: [{"timestamp": stamp, "ex_factor": 2.0}]} if start_time <= stamp <= end_time else {}

    client = SimpleNamespace(klines=SimpleNamespace(ex_factors=ex_factors))
    monkeypatch.setattr(kline_sync, "get_client", lambda: client)
    monkeypatch.setattr(kline_sync, "sync_daily_batch", lambda *_, **__: bars.tail(1))
    try:
        yield repo, bars, calls
    finally:
        repo.store.close()


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("new_bar", [False, True])
def test_pipeline_repairs_old_split_then_resumes_incremental(
    etf_pipeline, tmp_path, monkeypatch, legacy, new_bar,
):
    repo, bars, calls = etf_pipeline
    repo.append_etf_daily(bars)
    repo.append_etf_enriched(bars.with_columns(pl.col("close").alias("raw_close")))
    if legacy:
        # 另一只 ETF 的更新事件不代表银行 ETF 的旧拆分已同步。
        _write_factor(tmp_path, NEW, EX_FACTOR)
    if not new_bar:
        monkeypatch.setattr(kline_sync, "sync_daily_batch", lambda *_, **__: pl.DataFrame())
    result = daily_pipeline.run_now(repo, _capset())
    assert calls == [datetime(2025, 7, 4, tzinfo=CN_TZ)]
    assert result["etf_adj_factor_symbols"] == 1
    assert result["etf_daily_rows"] == int(new_bar)
    rows = repo.get_etf_daily(BANK, BEFORE_SPLIT, LATEST)
    assert rows["raw_close"].to_list() == pytest.approx([1.777, 0.892])
    assert rows["close"].to_list() == pytest.approx([0.8885, 0.892])
    assert rows["open"][0] == pytest.approx(0.8885)
    again = daily_pipeline.run_now(repo, _capset())
    assert SPLIT < calls[-1].date() <= LATEST
    assert again["etf_adj_factor_symbols"] == 0
    assert repo.get_etf_daily(BANK, BEFORE_SPLIT, LATEST)["close"][0] == pytest.approx(0.8885)


def test_explicit_etf_history_extension_includes_earlier_factors(etf_pipeline, monkeypatch):
    repo, bars, calls = etf_pipeline
    monkeypatch.setattr(kline_sync, "sync_daily_batch", lambda *_, **__: bars)
    start = date(2023, 12, 15)
    daily_pipeline.run_now(repo, _capset(), override_start_date=start)
    assert calls[0].date() == start
    assert repo.get_etf_daily(BANK, BEFORE_SPLIT, LATEST)["close"][0] == pytest.approx(0.8885)
    daily_pipeline.run_now(repo, _capset(), override_start_date=BEFORE_SPLIT)
    assert calls[-1].date() <= BEFORE_SPLIT


def test_standalone_factor_sync_repairs_etf_without_fetching_daily(etf_pipeline, monkeypatch):
    repo, bars, calls = etf_pipeline
    repo.append_etf_daily(bars)
    repo.append_etf_enriched(bars.with_columns(pl.col("close").alias("raw_close")))
    monkeypatch.setattr(kline_sync, "sync_daily_batch", lambda *a, **k: pytest.fail("重拉了日K"))
    result = daily_pipeline.run_adj_factor_sync(repo, _capset())
    assert calls[0].date() == BEFORE_SPLIT
    assert result["adj_factor_symbols"] == result["adj_written"] == 1
    assert repo.get_etf_daily(BANK, BEFORE_SPLIT, LATEST)["close"].to_list() == pytest.approx([0.8885, 0.892])
    again = daily_pipeline.run_adj_factor_sync(repo, _capset())
    assert calls[-1].date() == BEFORE_SPLIT
    assert again["adj_factor_symbols"] == again["adj_written"] == 0


def test_bank_etf_api_and_warm_caches_follow_split(etf_pipeline, tmp_path):
    repo, bars, _ = etf_pipeline
    # 详情页“至今”由悬停日的前一日收盘价算起。
    previous = _bar(date(2025, 7, 3), 1.746).with_columns(pl.lit(BANK).alias("symbol"))
    bars = pl.concat([previous, bars])
    repo.append_etf_daily(bars)
    stored = bars.with_columns(pl.col("close").alias("raw_close"))
    repo.append_etf_enriched(stored)
    repo.remember_prepared_daily("etf", stored)
    _write_factor(tmp_path, NEW, EX_FACTOR)
    minute = pl.DataFrame({"symbol": [BANK], "datetime": [datetime(2025, 7, 4, 15)]})
    assert minute_adjust.compute_ratio_pairs(minute, tmp_path, "etf")["_ratio"].item() == 1
    app = FastAPI()
    app.state.repo = repo
    app.include_router(kline.router)
    params = {"symbol": BANK, "start_date": "2025-07-03", "end_date": str(LATEST), "compact": True}
    with TestClient(app) as client:
        def read_prices():
            response = client.get("/api/kline/daily", params=params)
            assert response.status_code == 200
            data = response.json()
            assert data["asset_type"] == "etf" and data["source"] == "enriched"
            assert data["rows"][1]["raw_close"] == pytest.approx(1.777)
            prices = [row["close"] for row in data["rows"]]
            return prices[1], round((prices[-1] / prices[0] - 1) * 100, 2)

        assert read_prices() == pytest.approx((1.777, -48.91))
        daily_pipeline.run_adj_factor_sync(repo, _capset())
        assert read_prices() == pytest.approx((0.8885, 2.18))
    assert repo.get_prepared_daily("etf", [BANK]).is_empty()
    assert minute_adjust.compute_ratio_pairs(minute, tmp_path, "etf")["_ratio"].item() == 0.5


def test_failed_factor_batch_preserves_old_store_and_retries_history(etf_pipeline, monkeypatch, tmp_path):
    repo, bars, calls = etf_pipeline
    repo.append_etf_daily(bars)
    repo.append_etf_enriched(bars.with_columns(pl.col("close").alias("raw_close")))
    repo.save_etf_instruments(pl.DataFrame({"symbol": [ETF, BANK], "name": ["test", "银行ETF华宝"]}))
    _write_factor(tmp_path, NEW, EX_FACTOR)
    path = tmp_path / "adj_factor_etf" / "all.parquet"
    original = path.read_bytes()
    caps = CapabilitySet({Cap.KLINE_DAILY_BATCH: CapabilityLimits(), Cap.ADJ_FACTOR: CapabilityLimits(batch=1)})
    client = kline_sync.get_client()
    get_bank = client.klines.ex_factors

    def ex_factors(symbols, **kwargs):
        if symbols == [BANK]:
            return get_bank(symbols, **kwargs)
        if len(calls) == 1:
            raise RuntimeError("network error")
        return {}

    monkeypatch.setattr(client.klines, "ex_factors", ex_factors)
    with pytest.raises(daily_pipeline.PipelineStageError, match="ETF 复权因子"):
        daily_pipeline.run_now(repo, caps)
    assert path.read_bytes() == original
    daily_pipeline.run_now(repo, caps)
    assert [stamp.date() for stamp in calls] == [BEFORE_SPLIT, BEFORE_SPLIT]
    assert repo.get_etf_daily(BANK, BEFORE_SPLIT, LATEST)["close"][0] == pytest.approx(0.8885)


def test_custom_etf_source_partial_failure_and_recovery(etf_pipeline, tmp_path, monkeypatch):
    repo, bars, _ = etf_pipeline
    repo.append_etf_daily(bars)
    provider = GenericHTTPProvider(CustomSourceConfig(
        name="test_source", display_name="Test", datasets={"adj_factor": DatasetConfig(
            url="https://example.test/factors", batch=1,
            field_map={k: k for k in ("symbol", "trade_date", "ex_factor")},
        )},
    ))
    monkeypatch.setattr(preferences, "get_adj_factor_provider", lambda: "test_source")
    monkeypatch.setattr(custom, "get_provider", lambda name: provider)
    monkeypatch.setattr(custom, "provider_has_dataset", lambda name, ds: ds == "adj_factor")
    monkeypatch.setattr(kline_sync, "get_client", lambda: pytest.fail("无权限时不可回退"))
    calls = []

    def request(cfg, symbols, **kwargs):
        calls.append(kwargs["start_time"].date())
        if symbols == [ETF]:
            raise RuntimeError("network error")
        return [{"symbol": BANK, "trade_date": SPLIT.isoformat(), "ex_factor": 2.0}]

    monkeypatch.setattr(provider, "_request_rows_retry", request)
    now = daily_pipeline.cn_now()
    with pytest.raises(ProviderRequestError, match="ETF 复权因子"):
        index_sync.sync_etf_adj_factor([BANK, ETF], repo, CapabilitySet(), now, now)
    assert not (tmp_path / "adj_factor_etf" / "all.parquet").exists()
    caps = CapabilitySet({Cap.KLINE_DAILY_BATCH: CapabilityLimits()})
    result = daily_pipeline.run_now(repo, caps)
    assert calls == [BEFORE_SPLIT] * 3
    assert result["etf_adj_factor_symbols"] == 1
    assert repo.get_etf_daily(BANK, BEFORE_SPLIT, LATEST)["close"][0] == pytest.approx(0.8885)


def test_empty_response_does_not_advance_legacy_coverage(etf_pipeline, monkeypatch, tmp_path):
    repo, bars, calls = etf_pipeline
    repo.append_etf_daily(bars)
    _write_factor(tmp_path, NEW, EX_FACTOR)
    with monkeypatch.context() as patch:
        patch.setattr(kline_sync.get_client().klines, "ex_factors", lambda *a, **kw: {})
        daily_pipeline.run_now(repo, _capset())
    daily_pipeline.run_now(repo, _capset())
    assert calls[0].date() == BEFORE_SPLIT
    assert repo.get_etf_daily(BANK, BEFORE_SPLIT, LATEST)["close"][0] == pytest.approx(0.8885)


def test_sync_adj_factor_etf_custom_empty_falls_back_to_tickflow(tmp_path, monkeypatch):
    """扶摇等自定义源对 ETF 空返回时, 有 TickFlow 除权能力则回退, 不能当成无事件。"""
    repo = KlineRepository(DataStore(tmp_path))
    empty = pl.DataFrame(
        schema={
            "symbol": pl.String,
            "trade_date": pl.Date,
            "ex_factor": pl.Float64,
        }
    )

    class _EmptyETF:
        def get_adj_factors(
            self, symbols, start_time, end_time, asset_type="stock", on_chunk_done=None
        ):
            assert asset_type == "etf"
            return empty

    monkeypatch.setattr(kline_sync.preferences, "get_adj_factor_provider", lambda: "fuyao")
    from app.data_providers import custom as custom_sources

    monkeypatch.setattr(
        custom_sources,
        "provider_has_dataset",
        lambda name, dataset: name == "fuyao" and dataset == "adj_factor",
    )
    monkeypatch.setattr(custom_sources, "get_provider", lambda name: _EmptyETF())

    class _Klines:
        def ex_factors(self, symbols, **kwargs):
            return {ETF: [{"trade_date": EX, "ex_factor": EX_FACTOR}]}

    monkeypatch.setattr(
        kline_sync,
        "get_client",
        lambda: SimpleNamespace(klines=_Klines()),
    )

    written, affected = kline_sync.sync_adj_factor(
        [ETF],
        repo,
        _capset(),
        asset_type="etf",
    )
    assert written == 1
    assert affected == [ETF]
    stored = pl.read_parquet(tmp_path / "adj_factor_etf" / "all.parquet")
    assert stored["ex_factor"][0] == pytest.approx(EX_FACTOR)


def test_index_failure_does_not_skip_etf(etf_pipeline, monkeypatch):
    repo, _, _ = etf_pipeline
    monkeypatch.setattr(preferences, "get_pipeline_pull_index", lambda: True)

    def fail_index(*args, **kwargs):
        raise RuntimeError("index unavailable")
    monkeypatch.setattr(index_sync, "sync_index_instruments", fail_index)
    stages = []
    with pytest.raises(daily_pipeline.PipelineStageError, match="index unavailable"):
        daily_pipeline.run_now(repo, _capset(), on_progress=lambda stage, *a, **kw: stages.append(stage))
    assert "sync_etf" in stages
    assert repo.get_etf_daily(BANK, LATEST, LATEST)["close"].to_list() == [0.892]


def test_failed_etf_daily_batch_cannot_report_success(etf_pipeline, monkeypatch):
    repo, _, _ = etf_pipeline

    def fetch(symbols, **kwargs):
        kwargs.get("failed_out", []).extend(symbols)
        return pl.DataFrame()

    monkeypatch.setattr(kline_sync, "sync_daily_batch", fetch)
    with pytest.raises(daily_pipeline.PipelineStageError, match="ETF 日K"):
        daily_pipeline.run_now(repo, _capset())


@pytest.mark.parametrize("asset", ["etf", "index"])
def test_custom_daily_batch_error_is_not_an_unsupported_asset(monkeypatch, asset):
    provider = GenericHTTPProvider(CustomSourceConfig(
        name="test_source", display_name="Test", datasets={"daily": DatasetConfig(
            url="https://example.test/daily", batch=1,
            field_map={k: k for k in _bar(NEW, 1.0).columns},
        )},
    ))

    def fetch(cfg, symbols, **kwargs):
        if symbols == [BANK]:
            raise RuntimeError("failed")
        return _bar(NEW, 1.0).to_dicts()

    monkeypatch.setattr(provider, "_request_rows_retry", fetch)
    with pytest.raises(ProviderRequestError, match="日K"):
        provider.get_daily([ETF, BANK], None, None, asset_type=asset)


def test_etf_only_extension_with_old_split(etf_pipeline, tmp_path, monkeypatch):
    from app.services.extend_history import run_etf_history

    repo, bars, calls = etf_pipeline
    repo.append_etf_daily(bars.tail(1))
    repo.append_etf_enriched(bars.tail(1))
    monkeypatch.setattr(preferences, "get_pipeline_pull_etf", lambda: False)
    monkeypatch.setattr(kline_sync, "sync_and_persist_daily_batch", lambda *a, **kw: pytest.fail("拉取了股票"))
    requested = []

    def fetch(symbols, **kwargs):
        requested.append((symbols, kwargs["start_time"].date(), kwargs["end_time"].date()))
        return bars.head(1)

    monkeypatch.setattr(kline_sync, "sync_daily_batch", fetch)
    result = run_etf_history(repo, _capset(), start=date(2015, 1, 5))
    assert requested[0][:2] == ([BANK], date(2015, 1, 5))
    assert calls[0].date() == date(2015, 1, 5)
    assert result["earliest_after"] == BEFORE_SPLIT.isoformat()
    assert result["requested_start"] == "2015-01-05"
    assert result["history_unchanged"] is False
    assert result["symbols_missing"] == 0
    assert result["daily_rows"] == 1
    assert _etf_dates(tmp_path) == [BEFORE_SPLIT.isoformat(), LATEST.isoformat()]
    assert repo.get_etf_daily(BANK, BEFORE_SPLIT, LATEST)["close"].to_list() == pytest.approx([0.8885, 0.892])
    assert not list((tmp_path / "kline_daily").glob("date=*"))


def _etf_dates(root):
    return sorted(p.name[5:] for p in (root / "kline_etf_daily").glob("date=*"))


def test_etf_history_source_failure_before_publish(etf_pipeline, tmp_path, monkeypatch):
    from app.services.extend_history import run_etf_history

    repo, bars, _ = etf_pipeline

    def fail(*args, **kwargs):
        yield bars
        raise ProviderRequestError("partial")

    monkeypatch.setattr(kline_sync, "iter_daily_frames", fail)
    with pytest.raises(ProviderRequestError, match="partial"):
        run_etf_history(repo, _capset(), start=date(2015, 1, 5))
    assert not _etf_dates(tmp_path)
    assert not (tmp_path / "adj_factor_etf" / "all.parquet").exists()


def test_etf_history_endpoint(etf_pipeline, monkeypatch, tmp_path):
    import time

    from app.services import pipeline_jobs

    repo, bars, calls = etf_pipeline
    store = pipeline_jobs.JobStore(store_dir=tmp_path / "jobs")
    monkeypatch.setattr(pipeline_jobs, "job_store", store)
    app = FastAPI()
    app.include_router(kline.router)
    app.state.repo = repo
    app.state.capabilities = CapabilitySet()
    url = "/api/kline/extend_history"
    body = {"asset_type": "etf", "full_history": True}
    with TestClient(app) as client:
        assert client.post(url, json=body).status_code == 403
        app.state.capabilities = _capset()
        for invalid in ({"start_date": "2999-01-01"}, {"start_date": "2026-02-30"},
                        {"unit": "month", "value": False}, {"full_history": False},
                        {"value": 1, "full_history": True}, {"asset_type": "index", "value": 1}):
            assert client.post(url, json={"asset_type": "etf", **invalid}).status_code == 400
        occupied, _ = store.create()
        assert client.post(url, json=body).status_code == 409
        store.fail(occupied, "test")
        monkeypatch.setattr(kline_sync, "sync_daily_batch", lambda *a, **kw: bars)
        response = client.post(url, json=body)
        assert response.status_code == 200
        for _ in range(500):
            job = store.get(response.json()["job_id"])
            if job["status"] in ("succeeded", "failed"):
                break
            time.sleep(0.01)
        assert job["status"] == "succeeded", job
        assert job["result"]["earliest_after"] == BEFORE_SPLIT.isoformat()
        assert calls[0].date() == date(1990, 1, 1)


def test_etf_history_duration_is_anchored_to_first_published_day(etf_pipeline, monkeypatch):
    from datetime import timedelta

    from app.services.extend_history import run_etf_history

    repo, bars, _ = etf_pipeline
    repo.append_etf_daily(bars.tail(1))
    repo.append_etf_enriched(bars.tail(1))

    def fetch(symbols, *, start_time, end_time, **kwargs):
        assert start_time.date() == LATEST - timedelta(days=730)
        assert end_time.date() == LATEST - timedelta(days=1)
        return bars

    monkeypatch.setattr(kline_sync, "sync_daily_batch", fetch)
    result = run_etf_history(repo, _capset(), offset=timedelta(days=730))
    assert result["daily_rows"] == 1 and result["daily_days"] == 2
    assert result["earliest_before"] == LATEST.isoformat()


def test_etf_history_cancel_and_no_data_do_not_publish(etf_pipeline, monkeypatch, tmp_path):
    from app.services.extend_history import run_etf_history
    from app.services.pipeline_jobs import JobCancelledError

    repo, _, _ = etf_pipeline

    def cancel(stage, pct, *args, **kwargs):
        if pct >= 44:
            raise JobCancelledError("test")

    with pytest.raises(JobCancelledError):
        run_etf_history(repo, _capset(), start=BEFORE_SPLIT, on_progress=cancel)
    monkeypatch.setattr(kline_sync, "sync_daily_batch", lambda *a, **kw: pl.DataFrame())
    with pytest.raises(ValueError, match="没有返回 ETF 日K"):
        run_etf_history(repo, _capset(), start=BEFORE_SPLIT)
    assert not _etf_dates(tmp_path)


def test_etf_only_custom_route_without_sdk_capability(etf_pipeline, monkeypatch):
    from app.services import pipeline_jobs

    repo, _, _ = etf_pipeline
    monkeypatch.setattr(preferences, "get_daily_data_provider", lambda: "example")
    monkeypatch.setattr(custom, "provider_has_dataset", lambda provider, dataset: dataset == "daily")
    app = FastAPI()
    app.include_router(kline.router)
    app.state.repo = repo
    app.state.capabilities = CapabilitySet()
    monkeypatch.setattr(pipeline_jobs.job_store, "create", lambda **kw: ("existing", False))
    with TestClient(app) as client:
        result = client.post("/api/kline/extend_history", json={"asset_type": "etf", "full_history": True})
        assert result.status_code == 409


def test_failed_exchange_preserves_etf_universe(tmp_path, monkeypatch):
    repo = KlineRepository(DataStore(tmp_path))
    repo.save_etf_instruments(pl.DataFrame({"symbol": [BANK, ETF], "name": ["A", "B"]}))

    def fetch(exchange, **kwargs):
        if exchange == "SZ":
            raise RuntimeError("unavailable")
        return [{"symbol": ETF, "name": "B"}] if exchange == "SH" else []

    monkeypatch.setattr(index_sync, "get_client", lambda: SimpleNamespace(exchanges=SimpleNamespace(get_instruments=fetch)))
    assert index_sync.sync_etf_instruments(repo) == 0
    assert repo.get_etf_symbol_set() == {BANK, ETF}


def test_etf_sync_failed_second_batch_keeps_previous_close_and_reprices_history(etf_pipeline, monkeypatch):
    repo, bars, _ = etf_pipeline
    repo.append_etf_daily(bars.head(1))
    repo.append_etf_enriched(bars.head(1))
    monkeypatch.setattr(preferences, "get_index_daily_batch_size", lambda: 1)
    monkeypatch.setattr(index_sync, "sleep_between_batches", lambda *_: None)

    def fetch(symbols, **kwargs):
        if symbols == [ETF]:
            kwargs["failed_out"].extend(symbols)
            return pl.DataFrame()
        return bars.tail(1)

    monkeypatch.setattr(kline_sync, "sync_daily_batch", fetch)
    index_sync.sync_etf_adj_factor([BANK], repo, _capset())
    with pytest.raises(ProviderRequestError, match="ETF"):
        index_sync.sync_and_persist_etf_daily(
            repo, _capset(), symbols_override=[BANK, ETF], affected_symbols=[BANK],
        )
    assert _etf_dates(repo.store.data_dir) == [BEFORE_SPLIT.isoformat()]
    assert repo.get_etf_daily(BANK, BEFORE_SPLIT, LATEST)["close"].to_list() == pytest.approx([0.8885])


def test_etf_expansion_preserves_enriched_only_dates(etf_pipeline, monkeypatch):
    from app.services.extend_history import run_etf_history

    repo, bars, _ = etf_pipeline
    repo.append_etf_enriched(bars.tail(1))
    monkeypatch.setattr(kline_sync, "sync_daily_batch", lambda *_, **kw: bars.head(1))
    run_etf_history(repo, _capset(), start=BEFORE_SPLIT)
    assert repo.get_etf_daily(BANK, BEFORE_SPLIT, LATEST)["close"].to_list() == pytest.approx([0.8885, 0.892])
