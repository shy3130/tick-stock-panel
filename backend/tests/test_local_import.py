""":3021 本地接口数据同步 — 增量/幂等/子集/旧基准拒绝/财务映射。"""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import duckdb
import polars as pl
import pytest

from app.services.local_import import (
    local_import_status,
    sync_local_datasets,
)
from app.tickflow.repository import DataStore, KlineRepository

_SOURCE_DDL = """
CREATE TABLE IF NOT EXISTS kline_daily(
  symbol VARCHAR, trade_date DATE, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
  volume DOUBLE, amount DOUBLE, source VARCHAR, synced_at TIMESTAMP, PRIMARY KEY(symbol, trade_date));
CREATE TABLE IF NOT EXISTS kline_minute(
  symbol VARCHAR, period VARCHAR, bar_time TIMESTAMP, open DOUBLE, high DOUBLE, low DOUBLE,
  close DOUBLE, volume DOUBLE, amount DOUBLE, source VARCHAR, synced_at TIMESTAMP,
  PRIMARY KEY(symbol, period, bar_time));
CREATE TABLE IF NOT EXISTS adj_factor(
  symbol VARCHAR, trade_date DATE, ex_factor DOUBLE, source VARCHAR, synced_at TIMESTAMP,
  PRIMARY KEY(symbol, trade_date));
CREATE TABLE IF NOT EXISTS financial_report(
  symbol VARCHAR, report_date DATE, eps DOUBLE, eps_deducted DOUBLE, retained_per_share DOUBLE,
  bvps DOUBLE, cap_reserve_per_share DOUBLE, roe DOUBLE, ocf_per_share DOUBLE,
  revenue DOUBLE, operating_cost DOUBLE, net_profit DOUBLE, net_profit_attrib DOUBLE,
  total_assets DOUBLE, total_liab DOUBLE, equity DOUBLE, cash DOUBLE,
  ocf_net DOUBLE, icf_net DOUBLE, fcf_net DOUBLE, source VARCHAR, synced_at TIMESTAMP,
  PRIMARY KEY(symbol, report_date));
CREATE TABLE IF NOT EXISTS share_capital(
  symbol VARCHAR, report_date DATE, total_share DOUBLE, float_share DOUBLE,
  source VARCHAR, synced_at TIMESTAMP, PRIMARY KEY(symbol, report_date));
"""


def _make_source(tmp_path: Path) -> Path:
    db = tmp_path / "source.duckdb"
    con = duckdb.connect(str(db))
    con.execute(_SOURCE_DDL)
    con.executemany(
        "INSERT INTO kline_daily VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'vipdoc', NULL)",
        [
            ("600519.SH", date(2026, 1, 5), 10.0, 11.0, 9.9, 10.5, 1000.0, 1e7),
            ("600519.SH", date(2026, 1, 6), 10.5, 11.2, 10.4, 11.0, 1100.0, 1.1e7),
            ("600519.SH", date(2026, 1, 7), 11.0, 11.5, 10.9, 11.2, 1200.0, 1.2e7),
            ("000711.SZ", date(2026, 1, 5), 3.0, 3.1, 2.9, 3.05, 500.0, 1.5e6),
            ("000711.SZ", date(2026, 1, 6), 3.05, 3.15, 3.0, 3.1, 510.0, 1.6e6),
            ("000711.SZ", date(2026, 1, 7), 3.1, 3.2, 3.05, 3.15, 520.0, 1.7e6),
        ],
    )
    bars = []
    for day in (date(2026, 1, 5), date(2026, 1, 6)):
        for h, m in ((9, 35), (9, 40), (15, 0)):
            bars.append(("600519.SH", "5m", datetime(day.year, day.month, day.day, h, m),
                         10.0, 10.1, 9.9, 10.0, 100.0, 1e5))
    for h, m in ((9, 35), (15, 0)):
        bars.append(("000001.SZ", "5m", datetime(2026, 1, 5, h, m),
                     3.0, 3.1, 2.9, 3.0, 50.0, 1.5e5))
    con.executemany(
        "INSERT INTO kline_minute VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'vipdoc', NULL)", bars)
    con.executemany(
        "INSERT INTO adj_factor VALUES (?, ?, ?, 'vipdoc', NULL)",
        [("600519.SH", date(2026, 1, 6), 1.5), ("000711.SZ", date(2026, 1, 6), 2.0)])
    con.executemany(
        "INSERT INTO financial_report VALUES (?, ?, 5.0, 4.9, 3.0, 120.0, 8.0, 15.0, 4.0, "
        "1000.0, 600.0, 200.0, 190.0, 3000.0, 1200.0, 1800.0, 500.0, 150.0, -50.0, 100.0, "
        "'vipdoc', NULL)",
        [("600519.SH", date(2026, 9, 30)), ("000711.SZ", date(2026, 9, 30))])
    con.executemany(
        "INSERT INTO share_capital VALUES (?, ?, ?, ?, 'vipdoc', NULL)",
        [("600519.SH", date(2026, 9, 30), 1256197800.0, 1256197800.0)])
    con.close()
    return db


@pytest.fixture()
def source_env(tmp_path, monkeypatch):
    db = _make_source(tmp_path)
    monkeypatch.setenv("LOCAL_SOURCE_DB", str(db))
    yield db


@pytest.fixture(autouse=True)
def _reset_status_cache():
    """状态接口带 30s 进程内缓存, 每个用例都换源库/平台目录 → 用例前后清缓存。"""
    from app.services import local_import as mod

    mod.invalidate_status_cache()
    yield
    mod.invalidate_status_cache()


def test_status_cached_within_ttl_and_invalidated(tmp_path, source_env, monkeypatch):
    """状态接口单次约 6s, 前端任务进行中每 5s 轮询 → TTL 内必须复用同一次计算。"""
    from app.services import local_import as mod

    repo = _repo(tmp_path)
    calls = {"n": 0}
    real = mod._build_local_import_status

    def counting(r):
        calls["n"] += 1
        return real(r)

    monkeypatch.setattr(mod, "_build_local_import_status", counting)
    mod.invalidate_status_cache()

    first = mod.local_import_status(repo)
    second = mod.local_import_status(repo)
    assert calls["n"] == 1          # TTL 内复用, 不重复扫源库
    assert first == second
    assert first["datasets"]["daily"]["source_rows"] == 6

    mod.invalidate_status_cache()   # 同步/下载链跑完会显式失效
    mod.local_import_status(repo)
    assert calls["n"] == 2


def _repo(tmp_path) -> KlineRepository:
    return KlineRepository(DataStore(tmp_path))


def _platform_minute_rows(data_dir: Path) -> pl.DataFrame:
    files = sorted((data_dir / "kline_minute").glob("date=*/part.parquet"))
    assert files
    return pl.read_parquet(files)


def test_daily_incremental_then_idempotent(tmp_path, source_env):
    repo = _repo(tmp_path)
    first = sync_local_datasets(repo, ["daily"])
    daily = first["datasets"]["daily"]
    assert daily["source_rows"] == 6
    assert daily["written_rows"] == 6
    files = sorted((tmp_path / "kline_daily").glob("date=*/part.parquet"))
    assert len(files) == 3
    assert sum(pl.read_parquet(f).height for f in files) == 6

    # 复跑: 平台已齐最新交易日 → 源侧无新行 → 写 0 行
    second = sync_local_datasets(repo, ["daily"])
    assert second["datasets"]["daily"]["written_rows"] == 0
    assert second["datasets"]["daily"]["source_rows"] == 0


def test_minute5_subset_idempotent_and_raw_basis(tmp_path, source_env):
    repo = _repo(tmp_path)
    first = sync_local_datasets(repo, ["minute5"], codes=["600519", "000001.SZ"])
    minute = first["datasets"]["minute5"]
    assert minute["written_rows"] == 8  # 600519 两日 6 根 + 000001 一日 2 根
    assert minute["symbols_no_data"] == []
    df = _platform_minute_rows(tmp_path)
    assert set(df["symbol"].unique().to_list()) == {"600519.SH", "000001.SZ"}
    assert (tmp_path / "kline_minute" / ".raw_basis").exists()
    # Beijing wallclock 落盘: 时段在上午 9 点档
    assert df["datetime"].min().hour == 9

    # 复跑实锤幂等: anti-join 后写 0 行
    second = sync_local_datasets(repo, ["minute5"], codes=["600519", "000001.SZ"])
    assert second["datasets"]["minute5"]["written_rows"] == 0


def test_minute5_reports_symbols_without_data(tmp_path, source_env):
    repo = _repo(tmp_path)
    result = sync_local_datasets(repo, ["minute5"], codes=["600519", "000711"])
    assert result["datasets"]["minute5"]["symbols_no_data"] == ["000711.SZ"]


def test_minute5_refuses_legacy_basis(tmp_path, source_env):
    repo = _repo(tmp_path)
    part = tmp_path / "kline_minute" / "date=2026-01-05"
    part.mkdir(parents=True)
    pl.DataFrame({
        "symbol": ["600519.SH"],
        "datetime": [datetime(2026, 1, 5, 15, 0)],
        "open": [10.0], "high": [10.0], "low": [10.0], "close": [10.0],
        "volume": [1.0], "amount": [1.0],
    }).write_parquet(part / "part.parquet")
    with pytest.raises(ValueError, match="旧前复权基准"):
        sync_local_datasets(repo, ["minute5"])


def test_adj_factor_idempotent(tmp_path, source_env):
    repo = _repo(tmp_path)
    first = sync_local_datasets(repo, ["adj_factor"])
    assert first["datasets"]["adj_factor"]["written_rows"] == 2
    second = sync_local_datasets(repo, ["adj_factor"])
    assert second["datasets"]["adj_factor"]["written_rows"] == 0
    rows = pl.read_parquet(tmp_path / "adj_factor" / "all.parquet")
    assert rows.height == 2
    assert {"dividend", "prev_close"}.issubset(rows.columns)  # 对齐平台明细列 schema


def test_financial_maps_period_end_and_shares(tmp_path, source_env):
    repo = _repo(tmp_path)
    result = sync_local_datasets(repo, ["financial"])
    assert result["datasets"]["financial"]["written_rows"] == 3
    metrics = pl.read_parquet(tmp_path / "financials" / "metrics" / "part.parquet")
    assert {"symbol", "period_end", "eps", "roe"} <= set(metrics.columns)
    assert metrics.height == 2
    shares = pl.read_parquet(tmp_path / "financials" / "shares" / "part.parquet")
    assert {"period_end", "float_shares"} <= set(shares.columns)
    # 复跑不新增
    again = sync_local_datasets(repo, ["financial"])
    assert again["datasets"]["financial"]["written_rows"] == 0
    assert pl.read_parquet(tmp_path / "financials" / "metrics" / "part.parquet").height == 2


def test_daily_codes_filter(tmp_path, source_env):
    repo = _repo(tmp_path)
    result = sync_local_datasets(repo, ["daily"], codes=["600519.SH"])
    assert result["datasets"]["daily"]["written_rows"] == 3
    files = sorted((tmp_path / "kline_daily").glob("date=*/part.parquet"))
    syms = set()
    for f in files:
        syms |= set(pl.read_parquet(f)["symbol"].unique().to_list())
    assert syms == {"600519.SH"}


def test_invalid_dataset_rejected(tmp_path, source_env):
    repo = _repo(tmp_path)
    with pytest.raises(ValueError, match="未知数据集"):
        sync_local_datasets(repo, ["not_a_dataset"])


def test_status_reports_datasets(tmp_path, source_env):
    repo = _repo(tmp_path)
    status = local_import_status(repo)
    assert status["source_exists"] is True
    assert set(status["datasets"]) == {"daily", "minute5", "adj_factor", "financial"}
    assert status["datasets"]["daily"]["source_rows"] == 6
    assert "source_db" in status and "chain" in status
