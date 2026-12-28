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


@pytest.mark.parametrize("raw_available", [True, False])
def test_auto_repairs_stale_etf_even_with_same_factors_and_pull_off(etf_pipeline, monkeypatch, raw_available):
    repo, bars, calls = etf_pipeline
    monkeypatch.setattr(preferences, "get_pipeline_pull_etf", lambda: False)
    monkeypatch.setattr(daily_pipeline, "_get_app_state", lambda: None)
    monkeypatch.setattr(kline_sync, "sync_daily_batch", lambda *a, **kw: pytest.fail("不应重新下载日K"))
    if raw_available:
        repo.append_etf_daily(bars)
    stale = bars.with_columns(pl.col("close").alias("raw_close"))
    repo.append_etf_enriched(stale)
    repo.remember_prepared_daily("etf", stale)
    index_sync.sync_etf_adj_factor([BANK], repo, _capset())
    root = repo.store.data_dir
    raw_before = {p: p.read_bytes() for p in (root / "kline_etf_daily").rglob("*.parquet")}
    assert daily_pipeline._repair_etf_adjustments(repo, _capset()) == {"etf_repaired": 1}
    assert calls[-1].date() == BEFORE_SPLIT
    assert repo.get_prepared_daily("etf", [BANK]).is_empty()
    frame = repo.get_etf_daily(BANK, BEFORE_SPLIT, LATEST)
    for field in ["open", "close", "high", "low"]:
        assert frame[field].to_list() == pytest.approx([0.8885, 0.892])
    assert frame["raw_close"].to_list() == pytest.approx([1.777, 0.892])
    assert {p: p.read_bytes() for p in (root / "kline_etf_daily").rglob("*.parquet")} == raw_before
    monkeypatch.setattr(repo, "append_etf_enriched", lambda *_: pytest.fail("已修复的价格不应再次改写"))
    assert daily_pipeline._repair_etf_adjustments(repo, _capset()) == {"etf_repaired": 0}


def test_manual_sync_uses_local_etfs_with_pull_off_even_after_interrupted_rebuild(etf_pipeline, monkeypatch):
    repo, bars, calls = etf_pipeline
    monkeypatch.setattr(preferences, "get_pipeline_pull_etf", lambda: False)
    repo.append_etf_daily(bars)
    repo.append_etf_enriched(bars)
    with monkeypatch.context() as patch:
        def interrupted(*args):
            raise OSError("disk full")

        patch.setattr(repo, "append_etf_enriched", interrupted)
        with pytest.raises(OSError, match="disk full"):
            daily_pipeline.run_adj_factor_sync(repo, _capset())
    result = daily_pipeline.run_adj_factor_sync(repo, _capset())
    assert result["adj_written"] == 0 and result["adj_factor_symbols"] == 1
    assert [stamp.date() for stamp in calls] == [BEFORE_SPLIT] * 2
    assert repo.get_etf_daily(BANK, BEFORE_SPLIT, LATEST)["close"][0] == pytest.approx(0.8885)


def test_scheduled_check_retries_busy_slot_and_refreshes_after_restoring_access(etf_pipeline, monkeypatch):
    repo, bars, calls = etf_pipeline
    repo.append_etf_daily(bars)
    repo.append_etf_enriched(bars)
    monkeypatch.setattr(daily_pipeline, "_get_app_state", lambda: None)
    attempts = []

    def track(fn, label):
        attempts.append(label)
        if len(attempts) == 1:
            return False
        fn(on_progress=None)
        return True

    monkeypatch.setattr(daily_pipeline, "_run_tracked", track)
    monkeypatch.setattr(preferences, "get_pipeline_pull_etf", lambda: False)
    for _ in range(3):
        daily_pipeline._scheduled_etf_adjustment_repair(repo, CapabilitySet())
    assert len(attempts) == 2 and not calls
    assert repo.get_etf_daily(BANK, BEFORE_SPLIT, LATEST)["close"][0] == pytest.approx(0.8885)
    daily_pipeline._scheduled_etf_adjustment_repair(repo, _capset())
    assert len(attempts) == 3 and len(calls) == 1


def test_etf_bootstrap_saves_factors_and_empty_sync_cannot_undo_prices(etf_pipeline, monkeypatch):
    from app.services import daily_bootstrap

    repo, bars, _ = etf_pipeline
    code = "510300.SH"
    repo.save_etf_instruments(pl.DataFrame({"symbol": [code], "name": ["沪深300ETF"]}))
    bars = bars.with_columns(pl.lit(code).alias("symbol"))
    monkeypatch.setattr(kline_sync, "sync_daily_batch", lambda *a, **kw: bars)
    klines = kline_sync.get_client().klines
    monkeypatch.setattr(klines, "ex_factors", lambda *a, **kw: {code: [{"trade_date": SPLIT, "ex_factor": 1.1}]})
    first = daily_bootstrap.ensure_history(repo, _capset(), code, "etf", BEFORE_SPLIT, LATEST)
    minute = pl.DataFrame({"symbol": [code], "datetime": [datetime(2025, 7, 4, 15)], "close": [1.777]})
    assert first["close"][0] == pytest.approx(1.777 / 1.1)
    assert minute_adjust.apply_minute_adjustment(minute, repo.store.data_dir, "etf")["close"][0] == pytest.approx(1.777 / 1.1)
    monkeypatch.setattr(klines, "ex_factors", lambda *a, **kw: {})
    daily_pipeline.run_now(repo, _capset())
    assert repo.get_etf_daily(code, BEFORE_SPLIT, LATEST)["close"][0] == pytest.approx(1.777 / 1.1)


def test_custom_partial_retries_only_missing_etfs_with_native_permission(etf_pipeline, monkeypatch):
    repo, bars, calls = etf_pipeline
    repo.append_etf_daily(bars)
    other = pl.DataFrame({"symbol": [ETF], "trade_date": [SPLIT], "ex_factor": [1.1]})
    monkeypatch.setattr(preferences, "get_adj_factor_provider", lambda: "custom")
    monkeypatch.setattr(custom, "provider_has_dataset", lambda *_: True)
    monkeypatch.setattr(custom, "get_provider", lambda *_: SimpleNamespace(get_adj_factors=lambda *a, **kw: other))
    caps = CapabilitySet()
    caps.grant(Cap.ADJ_FACTOR)
    assert kline_sync.sync_adj_factor([ETF, BANK], repo, caps, asset_type="etf") == (1, [ETF])
    assert not calls
    assert kline_sync.sync_adj_factor(
        [ETF, BANK], repo, _capset(), asset_type="etf",
        start_time=datetime(2025, 7, 4, tzinfo=CN_TZ), end_time=daily_pipeline.cn_now(),
    ) == (1, [BANK])
    assert len(calls) == 1


def test_expired_coverage_retries_an_older_missing_event(etf_pipeline, monkeypatch):
    repo, bars, _ = etf_pipeline
    repo.append_etf_daily(bars)
    starts = []
    first_day = datetime(2026, 12, 1, tzinfo=CN_TZ)

    def partial(symbols, start_time, **kwargs):
        starts.append(datetime.fromtimestamp(start_time / 1000, CN_TZ).date())
        events = [{"trade_date": date(2026, 11, 29), "ex_factor": 1.03}]
        if len(starts) > 1 and starts[-1] <= date(2026, 1, 5):
            events.append({"trade_date": date(2026, 1, 5), "ex_factor": 1.02})
        return {BANK: events}

    monkeypatch.setattr(kline_sync.get_client().klines, "ex_factors", partial)
    index_sync.sync_etf_adj_factor([BANK], repo, _capset(), first_day, first_day)
    now = daily_pipeline.cn_now()
    _, changed = index_sync.sync_etf_adj_factor([BANK], repo, _capset(), now, now)
    assert starts == [BEFORE_SPLIT] * 2
    assert changed == [BANK]


def test_offline_cash_uses_confirmed_record_day_only(etf_pipeline, monkeypatch):
    from app.services import etf_adjustment, etf_distributions

    repo, bars, _ = etf_pipeline
    code = "510300.SH"
    repo.append_etf_daily(bars.with_columns(pl.lit(code).alias("symbol")))
    event = {"record_date": BEFORE_SPLIT, "ex_date": SPLIT, "payment_date": LATEST, "dividend": "0.02"}
    monkeypatch.setattr(etf_distributions, "cached_history", lambda *_: [event])
    assert etf_adjustment.supplement_local(repo, [code], LATEST) == (1, [code])
    factors = etf_adjustment.load_factors(repo.store.data_dir)
    assert factors["ex_factor"].item() == pytest.approx(1.777 / 1.757)
    assert etf_adjustment.supplement_local(repo, [code], LATEST) == (0, [])
    event.update(ex_date=LATEST, record_date=LATEST)
    assert etf_adjustment.supplement_local(repo, [code], LATEST) == (0, [])


def test_minute_etf_consolidation_increases_historical_prices(tmp_path):
    _write_factor(tmp_path, EX, 0.5)
    minute = pl.DataFrame({
        "symbol": [ETF] * 2, "datetime": [datetime(2026, 3, 2, 15), datetime(2026, 3, 3, 15)],
        "close": [1.0, 2.01], "amount": [10.0, 20.1], "volume": [10, 10],
    })
    adjusted = minute_adjust.apply_minute_adjustment(minute, tmp_path, "etf")
    assert adjusted["close"].to_list() == pytest.approx([2.0, 2.01])
    assert adjusted["amount"].to_list() == pytest.approx([20.0, 20.1])
    assert adjusted["volume"].to_list() == [10, 10]


def test_upgrade_without_saved_factors_retains_old_adjustment_only_on_same_bars(etf_pipeline, monkeypatch):
    from app.indicators.pipeline import recompute_daily_symbols

    repo, bars, _ = etf_pipeline
    code = "510300.SH"
    bars = bars.with_columns(pl.lit(code).alias("symbol"))
    repo.save_etf_instruments(pl.DataFrame({"symbol": [code], "name": ["沪深300ETF"]}))
    repo.append_etf_daily(bars.head(1))
    old = bars.head(1).with_columns(
        pl.col("close").alias("raw_close"),
        *[pl.col(c) / 1.1 for c in ("open", "high", "low", "close")],
    )
    repo.append_etf_enriched(old)
    monkeypatch.setattr(kline_sync.get_client().klines, "ex_factors", lambda *a, **kw: {})
    monkeypatch.setattr(kline_sync, "sync_daily_batch", lambda *a, **kw: bars)
    daily_pipeline.run_now(repo, _capset())
    assert repo.get_etf_daily(code, BEFORE_SPLIT, LATEST)["close"].to_list() == pytest.approx([1.777 / 1.1, 0.892])
    recompute_daily_symbols(repo, "etf", start=BEFORE_SPLIT, symbols=[code])
    frame = repo.get_etf_daily(code, BEFORE_SPLIT, LATEST)
    assert frame["open"].to_list() == pytest.approx([1.777 / 1.1, 0.892])
    assert frame["raw_close"].to_list() == pytest.approx([1.777, 0.892])


def test_legacy_index_directory_original_prices_migrate_without_touching_index(etf_pipeline, monkeypatch):
    repo, bars, calls = etf_pipeline
    monkeypatch.setattr(daily_pipeline, "_get_app_state", lambda: None)
    repo.append_index_daily(pl.concat([bars, bars.with_columns(pl.lit("000001.SH").alias("symbol"))]))
    repo.append_index_enriched(bars)
    root = repo.store.data_dir
    initial = {p: p.read_bytes() for p in root.glob("kline_index_*/*/*.parquet")}
    assert daily_pipeline._repair_etf_adjustments(repo, _capset()) == {"etf_repaired": 1}
    assert calls[0].date() == BEFORE_SPLIT
    assert repo.get_etf_daily(BANK, BEFORE_SPLIT, LATEST)["close"].to_list() == pytest.approx([0.8885, 0.892])
    assert {p: p.read_bytes() for p in root.glob("kline_index_*/*/*.parquet")} == initial
    assert pl.read_parquet(root / "kline_etf_enriched" / f"date={BEFORE_SPLIT}" / "part.parquet")["symbol"].to_list() == [BANK]


def test_missing_data_provider_does_not_turn_unverified_gap_into_split(etf_pipeline, monkeypatch):
    repo, bars, _ = etf_pipeline
    monkeypatch.setattr(daily_pipeline, "_get_app_state", lambda: None)
    code = "510300.SH"
    bars = bars.with_columns(pl.lit(code).alias("symbol"))
    repo.append_etf_daily(bars)
    repo.append_etf_enriched(bars)
    result = daily_pipeline._repair_etf_adjustments(repo, CapabilitySet())
    assert result["etf_repaired"] == 0
    assert repo.get_etf_daily(code, BEFORE_SPLIT, LATEST)["close"].to_list() == pytest.approx([1.777, 0.892])


@pytest.mark.parametrize("factor", [0.0, -2.0, float("nan"), float("inf")])
def test_invalid_etf_factors_never_replace_originals(etf_pipeline, monkeypatch, factor):
    repo, bars, _ = etf_pipeline
    repo.append_etf_daily(bars)
    index_sync.sync_etf_adj_factor([BANK], repo, _capset())
    path = repo.store.data_dir / "adj_factor_etf" / "all.parquet"
    before = path.read_bytes()
    monkeypatch.setattr(kline_sync.get_client().klines, "ex_factors",
                        lambda *a, **kw: {BANK: [{"trade_date": SPLIT, "ex_factor": factor}]})
    with pytest.raises(ProviderRequestError, match="无效"):
        index_sync.sync_etf_adj_factor([BANK], repo, _capset())
    assert path.read_bytes() == before


def test_background_job_updates_open_daily_chart_and_notifies_only_once(etf_pipeline, tmp_path, monkeypatch):
    from contextlib import nullcontext

    from app.services import pipeline_jobs

    repo, _, calls = etf_pipeline
    bars = pl.concat([_bar(BEFORE_SPLIT, 1.777), _bar(SPLIT, 0.894)]).with_columns(pl.lit(BANK).alias("symbol"))
    repo.append_etf_daily(bars)
    repo.append_etf_enriched(bars.with_columns(pl.col("close").alias("raw_close")))
    jobs = pipeline_jobs.JobStore(store_dir=tmp_path / "jobs")
    monkeypatch.setattr(pipeline_jobs, "job_store", jobs)
    monkeypatch.setattr(preferences, "get_pipeline_pull_etf", lambda: False)
    app = FastAPI()
    app.state.repo = repo
    app.state.capabilities = _capset()
    events = []
    app.state.quote_service = SimpleNamespace(
        paused=nullcontext, notify_data_updated=events.append,
        notify_daily_integrity_updated=lambda assets, data_changed: events.append((assets, data_changed)),
    )
    monkeypatch.setattr(daily_pipeline, "_get_app_state", lambda: app.state)
    app.include_router(kline.router)
    params = {"symbol": BANK, "start_date": str(BEFORE_SPLIT), "end_date": str(SPLIT)}
    with TestClient(app) as client:
        def daily(compact):
            response = client.get("/api/kline/daily", params={**params, "compact": compact})
            assert response.status_code == 200
            return response.json()["rows"]

        assert daily(True)[0]["close"] == 1.777
        for _ in range(2):
            daily_pipeline._scheduled_etf_adjustment_repair(repo, CapabilitySet())
        assert len(calls) == len(jobs.list_recent()) == 1
        assert jobs.list_recent()[0]["status"] == "succeeded"
        assert events == ["minute", (["etf"], True), "daily"]
        for compact in (True, False):
            rows = daily(compact)
            assert [row["raw_close"] for row in rows] == pytest.approx([1.777, 0.894])
            assert [row["close"] for row in rows] == pytest.approx([0.8885, 0.894])


def test_etf_parallel_single_merges_keep_batch_coverage(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    path = tmp_path / "adj_factor_etf" / "all.parquet"
    metadata = {"etf_scope": "existing", "etf_from": "2025-01-01", "etf_through": "2026-12-15"}

    def merge(code, meta=None):
        row = pl.DataFrame({"symbol": [code], "trade_date": [SPLIT], "ex_factor": [2.0]})
        return kline_sync._merge_adj_factor_store(path, row, metadata=meta)

    merge(BANK, metadata)
    extra = ["510300.SH", ETF, "510050.SH", "510500.SH"]
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(merge, extra)) == [(1, [code]) for code in extra]
    stored = pl.read_parquet(path)
    assert sorted(stored["symbol"]) == sorted([BANK, *extra])
    assert pl.read_parquet_metadata(path).items() >= metadata.items()


def test_interrupted_etf_reprice_resumes_on_pipeline_day_without_bars(etf_pipeline, monkeypatch):
    repo, bars, _ = etf_pipeline
    repo.append_etf_daily(bars)
    repo.append_etf_enriched(bars)
    index_sync.sync_etf_adj_factor([BANK], repo, _capset())
    monkeypatch.setattr(kline_sync, "sync_daily_batch", lambda *a, **kw: pl.DataFrame())
    result = daily_pipeline.run_now(repo, _capset())
    assert result["etf_daily_rows"] == result["etf_adj_factor_symbols"] == 0
    assert repo.get_etf_daily(BANK, BEFORE_SPLIT, LATEST)["close"].to_list() == pytest.approx([0.8885, 0.892])


def test_partial_provider_failure_repairs_from_local_but_retries_online(etf_pipeline, monkeypatch):
    repo, bars, calls = etf_pipeline
    repo.append_etf_daily(bars)
    repo.append_etf_enriched(bars)
    monkeypatch.setattr(daily_pipeline, "_get_app_state", lambda: None)

    def offline(*args, **kwargs):
        raise OSError("offline")

    with monkeypatch.context() as patch:
        patch.setattr(kline_sync.get_client().klines, "ex_factors", offline)
        with pytest.raises(ProviderRequestError, match="获取失败"):
            daily_pipeline._repair_etf_adjustments(repo, _capset())
    assert repo.get_etf_daily(BANK, BEFORE_SPLIT, LATEST)["close"][0] == pytest.approx(0.8885)
    assert daily_pipeline._repair_etf_adjustments(repo, _capset()) == {"etf_repaired": 0}
    assert calls[-1].date() == BEFORE_SPLIT


def test_etf_same_date_conflict_is_rejected_before_publish(tmp_path):
    path = tmp_path / "adj_factor_etf" / "all.parquet"
    conflicting = pl.DataFrame({"symbol": [BANK, BANK], "trade_date": [SPLIT, SPLIT], "ex_factor": [2.0, 3.0]})
    with pytest.raises(ProviderRequestError, match="冲突"):
        kline_sync._merge_adj_factor_store(path, conflicting)
    assert not path.exists()
    identical = conflicting.with_columns(pl.lit(2.0).alias("ex_factor"))
    assert kline_sync._merge_adj_factor_store(path, identical) == (1, [BANK])


def test_etf_repair_rejects_linked_history_destination(etf_pipeline, tmp_path, monkeypatch):
    from app.services import etf_adjustment

    repo, bars, _ = etf_pipeline
    repo.append_etf_daily(bars)
    index_sync.sync_etf_adj_factor([BANK], repo, _capset())
    elsewhere = tmp_path / "other"
    elsewhere.mkdir()
    link = tmp_path / "kline_etf_enriched" / f"date={BEFORE_SPLIT}"
    link.parent.mkdir(exist_ok=True)
    try:
        link.symlink_to(elsewhere, target_is_directory=True)
    except OSError:
        pytest.skip("当前平台不允许创建目录链接")
    with pytest.raises(ValueError, match="链接"):
        etf_adjustment.reconcile(repo, [BANK])
    assert not list(elsewhere.iterdir())
