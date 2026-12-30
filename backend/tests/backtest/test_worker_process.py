from __future__ import annotations

import queue
import threading
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest

from app.backtest import worker as worker_module
from app.backtest.mining import benchmark_candidate
from app.backtest.optimizer import OptimizeConfig
from app.backtest.strategy import StrategyBacktestConfig
from app.backtest.walkforward import WalkForwardConfig
from app.backtest.worker import BacktestWorkerError, make_worker_task, run_worker_task
from app.enriched_generation import bump_enriched_generation, get_enriched_generation
from app.services.mining_jobs import MiningRunStore


def _write_worker_strategy(data_dir) -> None:
    strategy_dir = data_dir / "strategies" / "custom"
    strategy_dir.mkdir(parents=True)
    (strategy_dir / "worker_always_entry.py").write_text(
        """import numpy as np
from app.backtest.matrix import make_signal_matrix

META = {
    "id": "worker_always_entry",
    "name": "worker",
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [
        {"id": "gate", "type": "int", "default": 1, "min": 1, "max": 2, "step": 1},
    ],
    "scoring": {},
    "required_features": ["open", "high", "low", "close", "volume"],
}
EXECUTION_BACKEND = "matrix_native"
ENTRY_SIGNALS = []
EXIT_SIGNALS = []
STOP_LOSS = None
MAX_HOLD_DAYS = 1

class AlwaysEntry:
    def required_fields(self):
        return frozenset({"open", "high", "low", "close", "volume"})

    def required_warmup_bars(self, params):
        return 1

    def compute_signals(self, market, params):
        return make_signal_matrix(
            market.shape,
            entry=np.ones(market.shape, dtype=np.uint8),
        )

MATRIX_STRATEGY = AlwaysEntry()
""",
        encoding="utf-8",
    )


def _write_market_data(data_dir, start: date, days: int = 3) -> None:
    rows = []
    for offset in range(days):
        close = 10.0 + offset
        current = start + timedelta(days=offset)
        rows.append({
            "symbol": "600000.SH",
            "date": current,
            "open": close,
            "high": close,
            "low": close,
            "close": close,
            "volume": 1000.0,
            "amount": close * 100000.0,
            "raw_close": close,
            "raw_high": close,
            "raw_low": close,
            "turnover_rate": 1.0,
            "consecutive_limit_ups": 0,
            "consecutive_limit_downs": 0,
        })
        partition = data_dir / "kline_daily_enriched" / f"date={current.isoformat()}"
        partition.mkdir(parents=True)
        pl.DataFrame([rows[-1]]).write_parquet(partition / "part.parquet")

    instruments_dir = data_dir / "instruments"
    instruments_dir.mkdir(parents=True)
    pl.DataFrame({
        "symbol": ["600000.SH"],
        "name": ["浦发银行"],
        "total_shares": [1_000_000_000.0],
        "float_shares": [1_000_000_000.0],
    }).write_parquet(instruments_dir / "part.parquet")


def _write_mining_market_data(
    data_dir,
    start: date,
    *,
    days: int = 219,
    assets: int = 4,
    liquidity_scale: float = 1.0,
) -> None:
    symbols = [f"60000{asset}.SH" for asset in range(assets)]
    for offset in range(days):
        current = start + timedelta(days=offset)
        rows = []
        for asset_id, symbol in enumerate(symbols):
            close = 10.0 + asset_id + offset * (0.01 + asset_id * 0.002)
            rows.append({
                "symbol": symbol,
                "date": current,
                "open": close,
                "high": close * 1.01,
                "low": close * 0.99,
                "close": close,
                "volume": (1000.0 + asset_id * 100.0) * liquidity_scale,
                "amount": close * (100000.0 + asset_id * 1000.0) * liquidity_scale,
                "raw_close": close,
                "raw_high": close * 1.01,
                "raw_low": close * 0.99,
                "turnover_rate": 1.0 + asset_id * 0.5 + offset * 0.001,
                "consecutive_limit_ups": 0,
                "consecutive_limit_downs": 0,
            })
        partition = data_dir / "kline_daily_enriched" / f"date={current.isoformat()}"
        partition.mkdir(parents=True)
        pl.DataFrame(rows).write_parquet(partition / "part.parquet")

    instruments_dir = data_dir / "instruments"
    instruments_dir.mkdir(parents=True)
    pl.DataFrame({
        "symbol": symbols,
        "name": [f"测试{asset}" for asset in range(assets)],
        "total_shares": [1_000_000_000.0] * assets,
        "float_shares": [1_000_000_000.0] * assets,
    }).write_parquet(instruments_dir / "part.parquet")


def test_strategy_stream_reuses_published_daily_snapshot_after_source_updates(tmp_path, monkeypatch):
    import json

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import backtest, engine_jobs
    from app.config import settings
    from app.services import heavy_job_limiter
    from app.services.engine_jobs.manager import EngineJobManager
    from app.tickflow.repository import DataStore, KlineRepository

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(heavy_job_limiter, "_memory_admission_ok", lambda: True)
    monkeypatch.setattr(backtest, "_daily_data_revisions", lambda: {"stock": "before"})
    _write_worker_strategy(tmp_path)
    days = [date(2025, 7, day) for day in range(1, 5)]
    closes = [10.0, 5.2, 5.4, 5.6]
    raw = pl.DataFrame({
        "symbol": ["600000.SH"] * len(days),
        "date": days,
        **dict.fromkeys(("open", "high", "low", "close"), closes),
        "volume": [1000.0] * len(days),
        "amount": [500000.0] * len(days),
    })
    repo = KlineRepository(DataStore(tmp_path))
    try:
        repo.append_daily(raw)
        factor_file = tmp_path / "adj_factor" / "all.parquet"
        factor_file.parent.mkdir(exist_ok=True)
        factors = pl.DataFrame({
            "symbol": ["600000.SH"], "trade_date": [days[1]], "ex_factor": [2.0],
        })
        factors.write_parquet(factor_file)

        scope = {
            "market_id": "cn.equity", "asset_class": "equity",
            "instrument_ids": ["cn-stock-600000.sh"],
            "start": "2025-07-01T00:00:00+08:00", "end": "2025-07-05T00:00:00+08:00",
        }
        source = {
            "expected_provider": "local_archive",
            "symbols": [{
                "symbol": "600000.SH", "instrument_id": "cn-stock-600000.sh", "venue_id": "XSHG",
            }],
        }
        plan = {
            "idempotency_key": "daily-snapshot-backtest",
            "nodes": [{"node_id": "prices", "capture": {"datasets": [
                {
                    **source, "kind": "tsp_repository_daily", "layout": "daily_raw_v1",
                    "request": {
                        **scope, "dataset_id": "daily-raw", "record_type": "bar",
                        "price_basis": "raw", "timeframe": "1d",
                    },
                },
                {
                    **source, "kind": "tsp_repository_factors", "layout": "event_factors_v1",
                    "representation": "cumulative_forward", "baseline_date": days[0].isoformat(),
                    "request": {**scope, "dataset_id": "factors", "record_type": "adjustment_factor"},
                },
            ]}}],
        }
        manager = EngineJobManager(tmp_path, autostart=False)
        app = FastAPI()
        app.state.engine_job_manager = manager
        app.include_router(engine_jobs.router)
        app.include_router(backtest.router)
        try:
            with TestClient(app) as api:
                endpoint = "/api/engine-jobs"
                preview = api.post(endpoint + "/preview", json=plan)
                assert preview.status_code == 200, preview.text
                job = api.post(endpoint, params={"expected_plan_id": preview.json()["plan_id"]}, json=plan)
                assert job.status_code == 200, job.text
                job_id = job.json()["job_id"]
                for _ in range(6):
                    manager.run_once()
                state = api.get(f"{endpoint}/{job_id}").json()
                assert state["status"] == "succeeded", state
                snapshot = api.get(f"{endpoint}/{job_id}/snapshots/prices").json()
                assert snapshot["backtest"] == {
                    "symbols": ["600000.SH"], "start": "2025-07-01", "end": "2025-07-04",
                }
                ref = {"job_id": job_id, "node_id": "prices", "snapshot_id": snapshot["snapshot_id"]}
                stream_params = {
                    "strategy_id": "worker_always_entry",
                    "start": "2025-07-01", "end": "2025-07-04",
                    "snapshot": json.dumps(ref), "force": "1",
                    "matching": "close_t", "overrides": '{"basic_filter":{"enabled":false}}',
                    "commission_pct": 0, "stamp_tax_pct": 0, "slippage_bps": 0,
                }

                def run(**overrides):
                    response = api.get("/api/backtest/strategy/stream", params={**stream_params, **overrides})
                    assert response.status_code == 200, response.text
                    last_event = response.text.strip().split("\n\n")[-1].splitlines()
                    return last_event[0], json.loads(last_event[1].removeprefix("data: "))

                event, first = run()
                assert event == "event: done", first
                assert first["trades"] and first["trades"][0]["entry_price"] == 5.0
                assert first["config"]["snapshot"] == ref
                assert first["daily_data_revisions"] == {}

                repo.append_daily(raw.with_columns(pl.col("close", "open", "high", "low") * 2))
                factors.with_columns(ex_factor=pl.lit(4.0)).write_parquet(factor_file)
                monkeypatch.setattr(backtest, "_daily_data_revisions", lambda: {"stock": "after"})
                event, second = run()
                assert event == "event: done", second
                assert second["run_id"] != first["run_id"]
                assert second["trades"] == first["trades"]
                assert second["equity_curve"] == first["equity_curve"]

                event, error = run(end="2025-07-05")
                assert event == "event: error" and "日期必须在快照范围内" in error["message"]
                event, error = run(snapshot=json.dumps({**ref, "snapshot_id": "0" * 64}))
                assert event == "event: error" and "快照标识已改变" in error["message"]
        finally:
            assert manager.shutdown()
    finally:
        repo.db.close()


def test_extension_entry_filters_use_market_predecessor_and_replay_locked_inputs(tmp_path, monkeypatch):
    import json

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import backtest
    from app.config import settings
    from app.services import heavy_job_limiter
    from app.services.ext_data import ExtConfig, ExtConfigStore, ExtField, write_ext_parquet

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(heavy_job_limiter, "_memory_admission_ok", lambda: True)
    start = date(2025, 7, 7)  # Monday.
    _write_worker_strategy(tmp_path)
    _write_market_data(tmp_path, start, days=5)
    markets = ExtConfig(
        "sentiment", "外部环境", "timeseries",
        [ExtField("session", "string"), ExtField("score", "float"), ExtField("available_at", "string")],
        market_level=True,
    )
    stocks = ExtConfig(
        "labels", "历史分类", "timeseries",
        [ExtField("industry", "string"), ExtField("concept", "string")],
    )
    store = ExtConfigStore(tmp_path)
    for table in (markets, stocks):
        store.create(table)

    def market(day, score, available_at=None):
        write_ext_parquet(pl.DataFrame({
            "session": [day.isoformat()], "score": [score],
            "available_at": [available_at or f"{day.isoformat()}T16:00:00+08:00"],
        }), markets, tmp_path, day)

    def stock(day, industry, concept):
        write_ext_parquet(pl.DataFrame({
            "symbol": ["600000.SH"], "industry": [industry], "concept": [concept],
        }), stocks, tmp_path, day)

    friday = date(2025, 7, 4)
    market(friday, 80.0)
    for offset, score in enumerate([30.0, 30.0, 80.0, 30.0]):
        market(start + timedelta(days=offset), score)
    for offset in range(5):
        stock(start + timedelta(days=offset), "通信", "卫星导航;北斗" if offset != 3 else "芯片")

    app = FastAPI()
    app.include_router(backtest.router)
    stream = {
        "strategy_id": "worker_always_entry", "symbols": "600000.SH",
        "start": start.isoformat(), "end": (start + timedelta(days=4)).isoformat(),
        "entry_fill": "close_t", "exit_fill": "close_t",
        "overrides": '{"basic_filter":{"enabled":false}}',
        "entry_filters": json.dumps({
            "market": [{"table_id": "sentiment", "field": "score", "op": ">=", "value": "65"}],
            "stocks": [
                {"table_id": "labels", "field": "industry", "op": "==", "value": "通信"},
                {"table_id": "labels", "field": "concept", "op": "contains", "value": "卫星导航"},
            ],
        }),
    }
    with TestClient(app) as client:
        def run(request_id, **params):
            response = client.get("/api/backtest/strategy/stream", params={
                **stream, "request_id": request_id, **params,
            })
            assert response.status_code == 200, response.text
            event, payload = response.text.strip().split("\n\n")[-1].splitlines()
            return event, json.loads(payload.removeprefix("data: "))

        event, first = run("first")
        assert event == "event: done", first
        assert [trade["entry_date"][:10] for trade in first["trades"]] == [start.isoformat()]
        version = first["config"]["filter_data_version"]
        assert len(version) == 64
        assert first["evidence"]["config"]["filter_data_version"] == version
        assert {source["id"] for source in first["config"]["filter_data_sources"]} == {
            "ext:sentiment", "ext:labels",
        }

        market(friday, 20.0)
        stock(date(2025, 7, 10), "通信", "卫星导航;北斗")
        event, replay = run("replay", filter_data_version=version, force=1)
        assert event == "event: done", replay
        assert replay["config"]["filter_data_version"] == version
        assert replay["trades"] == first["trades"]
        assert replay["equity_curve"] == first["equity_curve"]

        event, latest = run("latest")
        assert event == "event: done", latest
        assert [trade["entry_date"][:10] for trade in latest["trades"]] == ["2025-07-10"]
        assert latest["config"]["filter_data_version"] != version

        market(friday, 80.0, "2025-07-07T16:00:00+08:00")
        event, failure = run("late-data")
        assert event == "event: error"
        assert "2025-07-04 在 2025-07-07 入场前可用" in failure["message"]


@pytest.mark.parametrize(("mode", "strategy_id"), [
    ("position", "worker_always_entry"), ("full", "worker_always_entry"), ("position", "text_order"),
])
def test_backtest_api_includes_matched_benchmark_and_alpha(tmp_path, monkeypatch, mode, strategy_id):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import backtest

    start = date(2025, 7, 7)
    if strategy_id == "text_order":
        # 通过实际子进程加载插件，覆盖旧版回测包对 symbol 做数值运算的报错路径。
        from tests.signal_seeds import materialize_data_root

        materialize_data_root(tmp_path)
        directory = tmp_path / "strategies" / "custom"
        directory.mkdir(parents=True)
        (directory / "text_order.py").write_text(
            """import polars as pl

META = {"id": "text_order", "name": "Text order", "order_by": "symbol",
        "descending": False, "params": [], "scoring": {}, "basic_filter": {"enabled": False}}
MAX_HOLD_DAYS = 1
ENTRY_SIGNALS = []
EXIT_SIGNALS = []

def filter(df, params):
    return pl.col("close") > 0
""",
            encoding="utf-8",
        )
    else:
        _write_worker_strategy(tmp_path)
    _write_market_data(tmp_path, start, days=5)
    for offset, close in enumerate([100., 103., 101., 102., 104.]):
        day = start + timedelta(days=offset)
        partition = tmp_path / "kline_index_enriched" / f"date={day}"
        partition.mkdir(parents=True)
        pl.DataFrame({"symbol": ["000001.SH"], "date": [day], "close": [close]}).write_parquet(
            partition / "part.parquet"
        )
    monkeypatch.setattr(backtest.settings, "data_dir", tmp_path)
    app = FastAPI()
    app.include_router(backtest.router)
    with TestClient(app) as client:
        response = client.post("/api/backtest/strategy/run", json={
            "strategy_id": strategy_id, "mode": mode,
            "symbols": ["600000.SH"], "start": str(start), "end": str(day),
            "matching": "close_t", "overrides": {"basic_filter": {"enabled": False}},
        })
    assert response.status_code == 200
    body = response.json()
    assert body["error"] is None
    if strategy_id == "text_order":
        assert body["trades"][0]["symbol"] == "600000.SH"
    stats = body["stats"]
    assert len(body["benchmark_curve"]) == 5
    assert stats["benchmark_return"] == pytest.approx(0.04)
    assert stats["excess_return"] == stats["excess"] == pytest.approx(stats["total_return"] - 0.04)
    assert isinstance(stats["alpha"], float)
    assert body["evidence"]["result_summary"]["alpha"] == stats["alpha"]


def test_spawn_worker_returns_compact_result_and_memory_metrics(tmp_path):
    start = date(2024, 1, 1)
    data_dir = tmp_path / "data"
    _write_worker_strategy(data_dir)
    _write_market_data(data_dir, start)
    config = StrategyBacktestConfig(
        strategy_id="worker_always_entry",
        symbols=["600000.SH"],
        start=start,
        end=start + timedelta(days=2),
        overrides={"basic_filter": {"enabled": False}},
        matching="close_t",
        fees_pct=0,
        slippage_bps=0,
        max_positions=1,
    )

    result = run_worker_task(make_worker_task("backtest", data_dir, config))

    assert result["error"] is None
    assert result["stats"]["execution_backend"] == "matrix_native"
    assert result["stats"]["benchmark_return"] is None
    assert result["stats"]["excess_return"] is None
    assert result["stats"]["alpha"] is None
    from app.backtest.evidence import load_evidence

    assert result["evidence"]["lookahead"]["status"] == "passed"
    assert load_evidence(data_dir, result["run_id"]) == result["evidence"]
    worker = result["stats"]["worker"]
    assert worker["peak_rss_bytes"] > 0
    assert worker["serialized_result_bytes"] > 0
    assert worker["worker_exitcode"] == 0
    assert worker["parent_rss_after_worker_exit_bytes"] > 0


def test_spawn_walkforward_reuses_shared_matrix_across_folds(tmp_path):
    start = date(2024, 1, 1)
    data_dir = tmp_path / "data"
    _write_worker_strategy(data_dir)
    _write_market_data(data_dir, start, days=8)
    config = WalkForwardConfig(
        strategy_id="worker_always_entry",
        symbols=["600000.SH"],
        start=start,
        end=start + timedelta(days=7),
        param_grid={"gate": [1, 2]},
        objective="total_return",
        train_days=2,
        test_days=1,
        step_days=2,
        # 1 天 OOS 段只产生 ~1 笔交易: 本测试验证矩阵复用, 显式关闭交易数门槛
        min_trades_oos=0,
        overrides={"basic_filter": {"enabled": False}},
        backtest_kwargs={
            "matching": "close_t",
            "fees_pct": 0,
            "slippage_bps": 0,
            "max_positions": 1,
        },
    )

    result = run_worker_task(make_worker_task("walkforward", data_dir, config))

    assert result["n_folds"] == 2
    assert result["shared_market_data"] is True
    assert result["shared_market_data_bytes"] > 0
    assert all(fold["oos_stats"]["shared_market_data"] for fold in result["folds"])
    assert result["worker"]["worker_exitcode"] == 0


def test_spawn_mining_writes_four_artifacts_and_returns_compact_summary(tmp_path):
    start = date(2023, 1, 2)
    data_dir = tmp_path / "data"
    _write_mining_market_data(data_dir, start)
    store = MiningRunStore(data_dir)
    manifest = store.create(
        {
            "factor_names": ["turnover_rate"],
            "strategy_ids": [],
            "symbols": None,
            "asset_type": "stock",
            "start": (start - timedelta(days=7)).isoformat(),
            "end": (start + timedelta(days=225)).isoformat(),
            "budget_profile": "exploratory",
            "forward_horizon": 1,
            "commission_pct": 0.0,
            "stamp_tax_pct": 0.0,
            "slippage_bps": 0.0,
            "correlation_threshold": 0.75,
            "max_combination_factors": 1,
            "beam_width": 2,
            "max_finalists": 2,
            "require_regime": False,
        },
        {"generation": get_enriched_generation(data_dir, "stock")},
        run_id="spawn_mining",
    )
    payload = {
        "run_id": manifest["run_id"],
        "request": manifest["request"],
        "data_fingerprint": manifest["data_fingerprint"],
        "source": "manual",
    }

    result = run_worker_task(make_worker_task("mining", data_dir, payload))

    assert result["status"] in {"succeeded", "succeeded_with_budget_exhausted"}
    assert result["factor_count"] == 1
    assert result["data_as_of"] == (start + timedelta(days=218)).isoformat()
    assert result["panel_scans"] == 1
    assert result["matrix_bytes"] > 0
    assert result["worker"]["worker_exitcode"] == 0
    assert result["worker"]["serialized_result_bytes"] < 100_000
    registered = store.get("spawn_mining")["artifacts"]  # type: ignore[index]
    assert set(registered) == {"factors", "correlation", "candidates", "folds"}
    for name in registered:
        artifact = store.artifact_path("spawn_mining", name)
        assert artifact.is_file()
        frame = pl.read_parquet(artifact)
        assert frame.columns
        if name == "folds":
            assert "n_dates" in frame.columns
            assert frame.filter(pl.col("regime_state") == "overall")["n_dates"].min() > 0

def test_spawn_custom_factor_mining_and_promote_candidate(tmp_path):
    from app.backtest.candidates import CandidateStore
    from app.factors.registry import isolated_registry
    from app.factors.store import load_into_registry, save_one
    from app.services.mining_candidates import MiningCandidateService
    from app.services.mining_schedule import mining_factor_snapshot
    from app.strategy.engine import StrategyEngine

    start = date(2023, 1, 2)
    data_dir = tmp_path / "data"
    _write_mining_market_data(data_dir, start, days=439, liquidity_scale=100.0)
    # 父定义排在子定义前, worker 必须从磁盘按依赖加载。
    save_one(data_dir, {"id": "uf_a_worker", "kind": "custom", "label": "嵌套因子",
                        "formula": "uf_z_history + ma20_bias"})
    save_one(data_dir, {"id": "uf_z_history", "kind": "custom", "label": "长窗口",
                        "formula": "ts_mean(turnover_rate, 200)"})
    with isolated_registry():
        load_into_registry(data_dir)
        snapshot = mining_factor_snapshot(["uf_a_worker"])
    store = MiningRunStore(data_dir)
    manifest = store.create({
        "factor_names": ["uf_a_worker"], "strategy_ids": [], "symbols": None,
        "asset_type": "stock", "start": (start + timedelta(days=220)).isoformat(),
        "end": (start + timedelta(days=438)).isoformat(), "budget_profile": "exploratory",
        "forward_horizon": 1, "commission_pct": 0.0, "stamp_tax_pct": 0.0,
        "slippage_bps": 0.0, "max_combination_factors": 1, "beam_width": 2,
        "max_finalists": 2, "require_regime": False,
    }, {"generation": get_enriched_generation(data_dir, "stock"), "factors": snapshot}, run_id="custom_mining")
    store.transition_status(manifest["run_id"], "running")
    result = run_worker_task(make_worker_task("mining", data_dir, {
        "run_id": manifest["run_id"], "request": manifest["request"],
        "data_fingerprint": manifest["data_fingerprint"], "source": "manual",
    }))
    assert result["status"] in {"succeeded", "succeeded_with_budget_exhausted"}
    assert result["worker"]["worker_exitcode"] == 0
    assert result["selected_factor_count"] == 1
    assert result["candidate_count"] > 0
    # 与 manager 的完成回调一致, 将 worker 返回的真实摘要落盘。
    store.write_summary(manifest["run_id"], result)
    store.transition_status(manifest["run_id"], result["status"])
    candidates = pl.read_parquet(store.artifact_path(manifest["run_id"], "candidates"))
    with isolated_registry():
        assert set(load_into_registry(data_dir)) == {"uf_a_worker", "uf_z_history"}
        service = MiningCandidateService(data_dir, store, CandidateStore(data_dir),
            StrategyEngine(strategy_dirs=[]), strategy_cache_invalidator=lambda _root: None)
        candidate = service.promote(manifest["run_id"], candidates["signature"][0])
        assert candidate["config"]["factor_names"] == ["uf_a_worker"]
        assert candidate["status"] == "pending"


def test_spawn_mining_benchmarks_strategy_on_every_outer_fold(tmp_path):
    start = date(2023, 1, 2)
    data_dir = tmp_path / "data"
    _write_mining_market_data(data_dir, start)
    # 策略是用户数据: worker 只加载 data 目录下的策略, 把夹具拷进临时 custom 目录
    import shutil
    fixtures = Path(__file__).resolve().parents[1] / "fixtures" / "strategies"
    custom = data_dir / "strategies" / "custom"
    custom.mkdir(parents=True, exist_ok=True)
    shutil.copy(fixtures / "low_volatility_leader.py", custom / "low_volatility_leader.py")
    store = MiningRunStore(data_dir)
    manifest = store.create(
        {
            "factor_names": ["turnover_rate"],
            "strategy_ids": ["low_volatility_leader"],
            "symbols": None,
            "asset_type": "stock",
            "start": (start - timedelta(days=7)).isoformat(),
            "end": (start + timedelta(days=225)).isoformat(),
            "budget_profile": "exploratory",
            "forward_horizon": 1,
            "commission_pct": 0.0,
            "stamp_tax_pct": 0.0,
            "slippage_bps": 0.0,
            "correlation_threshold": 0.75,
            "max_combination_factors": 1,
            "beam_width": 2,
            "max_finalists": 2,
            "require_regime": False,
        },
        {"generation": get_enriched_generation(data_dir, "stock")},
        run_id="spawn_mining_benchmark",
    )
    payload = {
        "run_id": manifest["run_id"],
        "request": manifest["request"],
        "data_fingerprint": manifest["data_fingerprint"],
        "source": "manual",
    }

    result = run_worker_task(make_worker_task("mining", data_dir, payload))

    assert result["status"] in {"succeeded", "succeeded_with_budget_exhausted"}
    folds = pl.read_parquet(store.artifact_path("spawn_mining_benchmark", "folds"))
    benchmark_signature = benchmark_candidate("low_volatility_leader").candidate_id
    benchmark_rows = folds.filter(
        (pl.col("evaluation_kind") == "benchmark")
        & (pl.col("candidate_signature") == benchmark_signature)
        & (pl.col("regime_state") == "overall")
    )
    outer_folds = result["valid_fold_count"] + result["skipped_fold_count"]
    assert outer_folds >= 1
    assert benchmark_rows.height == outer_folds
    selected_rows = folds.filter(
        (pl.col("evaluation_kind") == "selected")
        & (pl.col("regime_state") == "overall")
    )
    assert selected_rows.height == outer_folds
    candidates = pl.read_parquet(store.artifact_path("spawn_mining_benchmark", "candidates"))
    assert benchmark_signature in candidates["signature"].to_list()
    assert "existing_strategy" in candidates["kind"].to_list()


def test_spawn_mining_rejects_generation_change_after_queue(tmp_path):
    start = date(2023, 1, 2)
    data_dir = tmp_path / "data"
    _write_mining_market_data(data_dir, start)
    store = MiningRunStore(data_dir)
    queued_generation = get_enriched_generation(data_dir, "stock")
    manifest = store.create(
        {
            "factor_names": ["turnover_rate"],
            "strategy_ids": [],
            "symbols": None,
            "asset_type": "stock",
            "start": (start - timedelta(days=7)).isoformat(),
            "end": (start + timedelta(days=225)).isoformat(),
            "budget_profile": "exploratory",
            "forward_horizon": 1,
            "commission_pct": 0.0,
            "stamp_tax_pct": 0.0,
            "slippage_bps": 0.0,
            "correlation_threshold": 0.75,
            "max_combination_factors": 1,
            "beam_width": 2,
            "max_finalists": 2,
            "require_regime": False,
        },
        {"generation": queued_generation},
        run_id="stale_generation_mining",
    )
    bump_enriched_generation(data_dir, "stock")
    payload = {
        "run_id": manifest["run_id"],
        "request": manifest["request"],
        "data_fingerprint": manifest["data_fingerprint"],
        "source": "manual",
    }

    with pytest.raises(
        BacktestWorkerError,
        match="changed after the run was queued",
    ):
        run_worker_task(make_worker_task("mining", data_dir, payload))

    assert store.get("stale_generation_mining")["artifacts"] == {}  # type: ignore[index]


def test_worker_terminates_child_after_cancel_grace(monkeypatch, tmp_path):
    class FakeQueue:
        def get(self, timeout):
            raise queue.Empty

        def close(self):
            pass

        def join_thread(self):
            pass

    class FakeEvent:
        def set(self):
            pass

    class FakeProcess:
        def __init__(self):
            self.alive = True
            self.exitcode = None

        def start(self):
            pass

        def is_alive(self):
            return self.alive

        def join(self, timeout=None):
            pass

        def terminate(self):
            self.alive = False
            self.exitcode = -15

    process = FakeProcess()
    context = SimpleNamespace(
        Queue=FakeQueue,
        Event=FakeEvent,
        Process=lambda **_kwargs: process,
    )
    clock = iter([0.0, 0.0, 0.0, 6.0])
    monkeypatch.setattr(worker_module.mp, "get_context", lambda _method: context)
    monkeypatch.setattr(worker_module.time, "monotonic", lambda: next(clock))
    cancel_event = threading.Event()
    cancel_event.set()

    with pytest.raises(BacktestWorkerError, match="after cancellation"):
        run_worker_task(
            {"kind": "mining", "data_dir": str(tmp_path), "config": {}},
            cancel_event=cancel_event,
        )

    assert process.exitcode == -15


def test_worker_accepts_delivered_result_when_child_exit_is_slow(monkeypatch, tmp_path):
    """终态消息已送达但子进程退出收尾超时: 应强杀后采纳结果, 而非丢弃报错。"""

    class FakeQueue:
        def __init__(self):
            self._messages = [{"type": "result", "payload": {"status": "ok"}}]

        def get(self, timeout):
            if self._messages:
                return self._messages.pop(0)
            raise queue.Empty

        def close(self):
            pass

        def join_thread(self):
            pass

    class FakeEvent:
        def set(self):
            pass

    class FakeProcess:
        def __init__(self):
            self.alive = True
            self.exitcode = None

        def start(self):
            pass

        def is_alive(self):
            return self.alive

        def join(self, timeout=None):
            pass

        def terminate(self):
            self.alive = False
            self.exitcode = -15

    process = FakeProcess()
    context = SimpleNamespace(
        Queue=FakeQueue,
        Event=FakeEvent,
        Process=lambda **_kwargs: process,
    )
    monkeypatch.setattr(worker_module.mp, "get_context", lambda _method: context)

    result = run_worker_task({"kind": "mining", "data_dir": str(tmp_path), "config": {}})

    assert result["status"] == "ok"
    assert result["worker"]["worker_exit_forcibly"] is True
    assert result["worker"]["worker_exitcode"] == -15
    assert process.exitcode == -15


def test_spawn_walkforward_skips_folds_before_available_matrix_data(tmp_path):
    configured_start = date(2024, 1, 1)
    market_start = configured_start + timedelta(days=4)
    data_dir = tmp_path / "data"
    _write_worker_strategy(data_dir)
    _write_market_data(data_dir, market_start, days=8)
    config = WalkForwardConfig(
        strategy_id="worker_always_entry",
        symbols=["600000.SH"],
        start=configured_start,
        end=configured_start + timedelta(days=11),
        param_grid={"gate": [1, 2]},
        objective="total_return",
        train_days=2,
        test_days=1,
        step_days=2,
        min_trades_oos=0,  # 同上: 1 天 OOS 段交易数天然不足, 本测试关注数据缺口跳折
        overrides={"basic_filter": {"enabled": False}},
        backtest_kwargs={
            "matching": "close_t",
            "fees_pct": 0,
            "slippage_bps": 0,
            "max_positions": 1,
        },
    )

    result = run_worker_task(make_worker_task("walkforward", data_dir, config))

    assert result["n_planned_folds"] == 4
    assert result["n_skipped"] == 1
    assert result["skipped"][0]["reason"] == "训练区间无可用行情数据"
    assert result["n_folds"] == 3
    assert result["worker"]["worker_exitcode"] == 0


def _mining_runtime_services(data_dir):
    """按 worker._worker_entry 的方式在进程内构造挖掘运行时依赖 (便于 monkeypatch)。"""
    from app.backtest.engine import BacktestEngine
    from app.backtest.strategy import StrategyBacktestService
    from app.strategy import config as strategy_config
    from app.strategy.engine import StrategyEngine
    from app.tickflow.repository import DataStore, KlineRepository

    store = DataStore(data_dir)
    repo = KlineRepository(store)
    strategy_engine = StrategyEngine(
        strategy_dirs=worker_module._strategy_dirs(data_dir),
        override_loader=lambda sid: strategy_config.load_override(data_dir, sid),
    )
    service = StrategyBacktestService(BacktestEngine(repo), strategy_engine)
    return service, strategy_engine


def _queue_mining_run(data_dir, start: date, run_id: str) -> dict:
    store = MiningRunStore(data_dir)
    manifest = store.create(
        {
            "factor_names": ["turnover_rate"],
            "strategy_ids": [],
            "symbols": None,
            "asset_type": "stock",
            "start": (start - timedelta(days=7)).isoformat(),
            "end": (start + timedelta(days=225)).isoformat(),
            "budget_profile": "exploratory",
            "forward_horizon": 1,
            "commission_pct": 0.0,
            "stamp_tax_pct": 0.0,
            "slippage_bps": 0.0,
            "correlation_threshold": 0.75,
            "max_combination_factors": 1,
            "beam_width": 2,
            "max_finalists": 2,
            "require_regime": False,
        },
        {"generation": get_enriched_generation(data_dir, "stock")},
        run_id=run_id,
    )
    return {
        "run_id": manifest["run_id"],
        "request": manifest["request"],
        "data_fingerprint": manifest["data_fingerprint"],
        "source": "manual",
    }


def _patch_generation_drift(monkeypatch, data_dir, *, always: bool) -> dict:
    """让世代校验第一次(或每次)调用前先 bump 再抛错, 模拟读取期间并发发布完成。"""
    from app.backtest.engine import BacktestEngine
    from app.enriched_generation import EnrichedGenerationUnavailableError

    original = BacktestEngine.assert_data_generation
    state = {"drifts": 0}

    def drift(engine_self, asset_type, expected):
        if expected is not None and (always or state["drifts"] == 0):
            state["drifts"] += 1
            bump_enriched_generation(data_dir, asset_type)
            raise EnrichedGenerationUnavailableError(
                "simulated concurrent publication"
            )
        return original(engine_self, asset_type, expected)

    monkeypatch.setattr(BacktestEngine, "assert_data_generation", drift)
    return state


def test_mining_rereads_snapshot_when_generation_commits_mid_read(
    monkeypatch, tmp_path
):
    start = date(2023, 1, 2)
    data_dir = tmp_path / "data"
    _write_mining_market_data(data_dir, start)
    payload = _queue_mining_run(data_dir, start, "midread_drift_mining")
    service, strategy_engine = _mining_runtime_services(data_dir)
    state = _patch_generation_drift(monkeypatch, data_dir, always=False)

    from app.backtest.mining_runtime import run_mining_runtime

    events: list[dict] = []
    result = run_mining_runtime(
        payload,
        data_dir=data_dir,
        service=service,
        strategy_engine=strategy_engine,
        progress_cb=events.append,
        cancel_check=None,
    )

    assert result["status"] in {"succeeded", "succeeded_with_budget_exhausted"}
    assert state["drifts"] == 1
    assert any(
        event.get("label") == "数据已更新, 重新读取快照" for event in events
    )


def test_mining_fails_with_guidance_when_generation_keeps_drifting(
    monkeypatch, tmp_path
):
    start = date(2023, 1, 2)
    data_dir = tmp_path / "data"
    _write_mining_market_data(data_dir, start)
    payload = _queue_mining_run(data_dir, start, "endless_drift_mining")
    service, strategy_engine = _mining_runtime_services(data_dir)
    _patch_generation_drift(monkeypatch, data_dir, always=True)

    from app.backtest.mining_runtime import run_mining_runtime

    with pytest.raises(ValueError, match="稳定快照"):
        run_mining_runtime(
            payload,
            data_dir=data_dir,
            service=service,
            strategy_engine=strategy_engine,
            progress_cb=None,
            cancel_check=None,
        )


def test_spawn_robust_optimize_runs_k_segments_in_worker(tmp_path):
    """robust_optimize 任务类型端到端: 编解码 (date→ISO→date) + K 段回测 + 矩阵复用。"""
    from app.backtest.robust_optimizer import RobustOptimizeConfig

    start = date(2024, 1, 1)
    data_dir = tmp_path / "data"
    _write_worker_strategy(data_dir)
    _write_market_data(data_dir, start, days=32)  # 32 天切 2 段 (每段 ≥14 天)
    config = RobustOptimizeConfig(
        strategy_id="worker_always_entry",
        symbols=["600000.SH"],
        start=start,
        end=start + timedelta(days=31),
        param_grid={"gate": [1, 2]},
        objective="total_return",
        k_segments=2,
        min_trades_total=2,
        overrides={"basic_filter": {"enabled": False}},
        backtest_kwargs={
            "matching": "close_t",
            "fees_pct": 0,
            "slippage_bps": 0,
            "max_positions": 1,
        },
    )

    result = run_worker_task(make_worker_task("robust_optimize", data_dir, config))

    assert result["n_combinations"] == 2
    assert result["n_completed"] == 2
    assert result["k_segments"] == 2
    assert len(result["windows"]) == 2
    assert result["windows"][0]["start"] == "2024-01-01"
    assert result["windows"][-1]["end"] == "2024-02-01"
    assert result["best_params"] in ({"gate": 1}, {"gate": 2})
    # 每组带 2 段明细与稳健分组成
    top = result["results"][0]
    assert top["rank"] == 1
    assert len(top["segments"]) == 2
    assert top["score"] is not None and top["median"] is not None
    # 冠军收敛诊断随结果返回
    assert result["convergence"]["k"] == 2
    assert result["convergence"]["label"] in ("unanimous", "majority", "scattered")
    # 阶段二全窗 IS 细化: 合格组 (2) 各跑一次全窗, 带退化字段; 高原判据随结果返回
    assert result["stage2"]["top_n"] == 20
    assert result["stage2"]["evaluated"] == 2
    qualified = [r for r in result["results"] if not r.get("error") and not r.get("disqualified")]
    assert all("is_full" in r for r in qualified)
    assert result["plateau"] is not None
    assert result["plateau"]["label"] in ("plateau", "slope", "peak", "isolated")
    assert result["worker"]["worker_exitcode"] == 0


def test_backtest_repository_defers_duckdb_until_sql(tmp_path, monkeypatch):
    from app.tickflow.repository import DataStore, KlineRepository

    init_database = DataStore._open_database
    opens = []

    def record(store):
        opens.append(store.data_dir)
        return init_database(store)

    monkeypatch.setattr(DataStore, "_open_database", record)
    unused = DataStore(tmp_path / "unused", defer_database=True)
    KlineRepository(unused)
    unused.close()
    assert opens == []

    store = DataStore(tmp_path / "query", defer_database=True)
    try:
        repo = KlineRepository(store)
        pl.DataFrame({"symbol": ["600000.SH"]}).write_parquet(store.data_dir / "instruments/part.parquet")
        assert opens == []
        assert repo.execute_one("SELECT symbol FROM instruments") == ("600000.SH",)
        assert repo.execute_one("SELECT count(*) FROM instruments") == (1,)
        assert opens == [store.data_dir]
    finally:
        store.close()


def test_position_policy_stream_uses_budget_and_records_parameters(tmp_path, monkeypatch):
    import json

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import backtest
    from app.backtest import position_policies
    from app.services import heavy_job_limiter

    monkeypatch.setattr(backtest.settings, "data_dir", tmp_path)
    monkeypatch.setattr(heavy_job_limiter, "_memory_admission_ok", lambda: True)
    monkeypatch.setattr(backtest, "_running_jobs", {})
    _write_worker_strategy(tmp_path)
    _write_market_data(tmp_path, date(2025, 7, 7), days=4)
    template = position_policies.TEMPLATE_FIXED_BUDGET
    meta = {**template["meta"], "id": "up_budget"}
    assert position_policies.save_policy(tmp_path, meta, template["code"])["ok"]
    app = FastAPI()
    app.include_router(backtest.router)
    query = {
        "strategy_id": "worker_always_entry", "symbols": "600000.SH",
        "start": "2025-07-08", "end": "2025-07-10", "max_positions": 1,
        "initial_capital": 120000, "fees_pct": 0, "slippage_bps": 0,
        "overrides": '{"basic_filter":{"enabled":false}}',
        "position_sizing": "policy", "position_policy": "up_budget", "request_id": "budget-test",
    }
    with TestClient(app) as client:
        for extra, pct in [({}, 50), ({"position_policy_params": '{"budget_pct":40}'}, 40)]:
            response = client.get("/api/backtest/strategy/stream", params={**query, **extra})
            last = response.text.strip().split("\n\n")[-1]
            assert last.startswith("event: done"), last
            body = json.loads(last.split("data: ", 1)[1])
            trade = body["trades"][0]
            assert trade["entry_date"] == "2025-07-09" and trade["entry_price"] == 12
            assert trade["entry_value"] == 120000 * pct / 100
            assert body["strategy_info"]["position_policy_label"] == meta["label"]
            assert body["stats"]["execution"]["position_policy_calls"] > 0
            assert body["evidence"]["position_policy_execution"] == {
                "calls": body["stats"]["execution"]["position_policy_calls"], "fallback": 0,
            }
            for config in [body["config"], body["evidence"]["config"]]:
                assert config["position_policy"] == "up_budget"
                assert config["position_policy_params"] == {"budget_pct": pct}
        # 删除定义后，原连接可取回已完成的结果，新提交需要重新选择。
        assert position_policies.delete_policy(tmp_path, "up_budget")
        url = "/api/backtest/strategy/stream"
        reconnect = client.get(url, params={**query, **extra})
        assert reconnect.text.strip().endswith(last)
        rerun = client.get(url, params={**query, **extra, "request_id": "new-budget-test"})
        assert rerun.status_code == 400
