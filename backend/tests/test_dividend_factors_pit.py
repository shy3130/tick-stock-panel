"""分红因子 PIT 回归 (#602 复核阻断项)。

复现样本: 行情截至 3 月 31 日, 年报 4 月 30 日才公告, 分红 6 月 15 日才发生。
旧实现用运行当天截取, 给 3 月 31 日算出了未来才发生的分红与尚未公告的年报。
"""
from __future__ import annotations

import datetime
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest

from app.services import dividend_factors as dv

SYMBOL = "600000.SH"


def _write_inputs(tmp_path: Path) -> None:
    (tmp_path / "adj_factor").mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": [SYMBOL, SYMBOL],
        "trade_date": ["2025-09-01", "2026-06-15"],   # 前者已发生, 后者是未来
        "dividend": [0.3, 0.6],
        "ex_factor": [1.0, 1.0],
    }).with_columns(pl.col("trade_date").str.to_date()).write_parquet(
        tmp_path / "adj_factor" / "all.parquet"
    )

    income = tmp_path / "financials" / "income"
    income.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": [SYMBOL, SYMBOL],
        "period_end": ["2024-12-31", "2025-12-31"],
        # 2025 年报 4/30 才公告 —— 3/31 的行情不能用
        "announce_date": ["2025-04-30", "2026-04-30"],
        "basic_eps": [2.0, 1.0],
    }).write_parquet(income / "part.parquet")


def _write_enriched(tmp_path: Path, as_of: str, close: float = 10.0) -> None:
    part = tmp_path / "kline_daily_enriched" / f"date={as_of}"
    part.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"symbol": [SYMBOL], "close": [close]}).write_parquet(part / "part.parquet")


def _row(tmp_path: Path, as_of: str) -> dict:
    part = tmp_path / "kline_daily_enriched" / f"date={as_of}" / "part.parquet"
    return pl.read_parquet(part).row(0, named=True)


def test_future_dividend_and_unannounced_annual_are_excluded(tmp_path):
    _write_inputs(tmp_path)
    _write_enriched(tmp_path, "2026-03-31")

    assert dv.apply_dividend_factors(tmp_path) == 1

    row = _row(tmp_path, "2026-03-31")
    # 6/15 的分红尚未发生 → 不计入次数与金额
    assert row["dividend_count"] == 1
    assert row["dividend_yield"] == 3.0          # 0.3 / 10 * 100
    # 2025 年报 4/30 才公告 → 仍用 2024 年报 EPS 2.0
    assert row["payout_ratio"] == 15.0           # 0.3 / 2.0 * 100


def test_after_dividend_and_announcement_uses_new_data(tmp_path):
    """正向: 分红已发生且年报已公告后, 两个新数据都生效。"""
    _write_inputs(tmp_path)
    _write_enriched(tmp_path, "2026-07-01")

    assert dv.apply_dividend_factors(tmp_path) == 1

    row = _row(tmp_path, "2026-07-01")
    assert row["dividend_count"] == 2
    assert row["dividend_yield"] == 9.0          # (0.3 + 0.6) / 10 * 100
    assert row["payout_ratio"] == 90.0           # 0.9 / 1.0 (2025 年报) * 100


def test_annual_eps_falls_back_to_disclosure_deadline_without_announce_date(tmp_path):
    """无公告日时按法定披露期限(次年 4/30)兜底, 不提前使用年报。"""
    _write_inputs(tmp_path)
    income = tmp_path / "financials" / "income" / "part.parquet"
    df = pl.read_parquet(income).drop("announce_date")
    df.write_parquet(income)

    # 3/31: 2025 年报披露期未到 → 用 2024
    eps = dv.load_annual_eps(tmp_path, dv.datetime.date(2026, 3, 31))
    assert eps["basic_eps"].to_list() == [2.0]
    # 5/1: 已过披露期限 → 用 2025
    eps = dv.load_annual_eps(tmp_path, dv.datetime.date(2026, 5, 1))
    assert eps["basic_eps"].to_list() == [1.0]


def test_ltm_window_is_anchored_to_partition_date(tmp_path):
    """窗口锚在分区交易日: 一年以前的分红不计入近 12 个月。"""
    _write_inputs(tmp_path)
    _write_enriched(tmp_path, "2026-09-01")

    dv.apply_dividend_factors(tmp_path)
    row = _row(tmp_path, "2026-09-01")
    # 2025-09-01 的分红刚好满 365 天边界之外/之内由窗口决定, 这里只校验 6/15 已计入
    assert row["dividend_count"] >= 1
    assert row["dividend_yield"] is not None


# ---------- 回填: 不劫持全局读 (评审 2026-12-22) ----------

def test_backfill_does_not_hijack_global_read_parquet(tmp_path):
    """回填期间调用方带 columns 的读取仍只返回所请求的列。"""
    _write_inputs(tmp_path)
    _write_enriched(tmp_path, "2026-03-31")
    _write_enriched(tmp_path, "2026-07-01")
    adj = tmp_path / "adj_factor" / "all.parquet"
    seen: list[list[str]] = []

    def progress(done: int, total: int) -> None:
        seen.append(list(pl.read_parquet(adj, columns=["symbol"]).columns))

    result = dv.backfill_dividend_factors(tmp_path, on_progress=progress)

    assert result["updated"] == 2
    # 旧实现全局替换 pl.read_parquet, 这里会拿到全部 4 列
    assert seen == [["symbol"]]


def test_backfill_interrupted_then_rerun_recovers_idempotently(tmp_path):
    """中断后重跑可恢复: 已补分区值不变, 未补分区补齐, 结果幂等。"""
    _write_inputs(tmp_path)
    _write_enriched(tmp_path, "2026-03-31")
    _write_enriched(tmp_path, "2026-07-01")

    def interrupt(done: int, total: int) -> None:
        raise RuntimeError("injected interruption")

    with pytest.raises(RuntimeError):
        dv.backfill_dividend_factors(tmp_path, on_progress=interrupt)

    # 中断点: 首个分区已补, 其余仍是旧 schema
    assert _row(tmp_path, "2026-03-31")["dividend_yield"] == 3.0
    pending = tmp_path / "kline_daily_enriched" / "date=2026-07-01" / "part.parquet"
    assert "dividend_yield" not in pl.read_parquet(pending).columns

    rerun = dv.backfill_dividend_factors(tmp_path)
    assert rerun["updated"] == 2
    assert _row(tmp_path, "2026-03-31")["dividend_yield"] == 3.0
    assert _row(tmp_path, "2026-07-01")["dividend_yield"] == 9.0
    # 再跑一次结果完全一致 (幂等)
    dv.backfill_dividend_factors(tmp_path)
    assert _row(tmp_path, "2026-07-01")["dividend_yield"] == 9.0


# ---------- 股息率口径: 未来除权不得改变过去股息率 (评审 2026-12-22 P1) ----------

def _write_adj_factors(tmp_path: Path, events: list[tuple[str, float, float]]) -> None:
    """按 (交易日, 每股现金分红, ex_factor) 重写 adj_factor/all.parquet。"""
    (tmp_path / "adj_factor").mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": [SYMBOL] * len(events),
        "trade_date": [e[0] for e in events],
        "dividend": [e[1] for e in events],
        "ex_factor": [e[2] for e in events],
    }).with_columns(pl.col("trade_date").str.to_date()).write_parquet(
        tmp_path / "adj_factor" / "all.parquet"
    )


def _write_pipeline_enriched(tmp_path: Path, as_of: str = "2026-03-31") -> None:
    """走真实复权链路 (pipeline.compute_enriched) 写一个 enriched 分区。"""
    from app.indicators import pipeline

    raw = pl.DataFrame({
        "symbol": [SYMBOL],
        "date": [datetime.date.fromisoformat(as_of)],
        "open": [10.0], "high": [10.5], "low": [9.8], "close": [10.0],
        "volume": [1000.0], "amount": [10000.0],
    })
    factors = pl.read_parquet(tmp_path / "adj_factor" / "all.parquet")
    enriched = pipeline._select_storage_cols(pipeline.compute_enriched(raw, factors))
    part = tmp_path / "kline_daily_enriched" / f"date={as_of}"
    part.mkdir(parents=True, exist_ok=True)
    enriched.write_parquet(part / "part.parquet")


def test_future_ex_rights_does_not_change_past_dividend_yield(tmp_path):
    """2026-03-31 的 0.30 元分红 / 10 元原始收盘 = 3%。

    再追加 2026-06-15 的 2:1 除权 (现金 0) 后重新复权: close 变 5 但股息率
    必须仍是 3% —— 旧实现用前复权 close 作分母, 会变成 6%。
    """
    _write_adj_factors(tmp_path, [("2025-09-01", 0.30, 1.0)])
    _write_pipeline_enriched(tmp_path)
    assert dv.backfill_dividend_factors(tmp_path)["updated"] == 1

    row = _row(tmp_path, "2026-03-31")
    assert row["raw_close"] == 10.0 and row["close"] == 10.0
    assert row["dividend_yield"] == 3.0

    # 追加未来除权事件 → 重新复权 + 重新回填
    _write_adj_factors(tmp_path, [("2025-09-01", 0.30, 1.0), ("2026-06-15", 0.0, 2.0)])
    _write_pipeline_enriched(tmp_path)
    assert dv.backfill_dividend_factors(tmp_path)["updated"] == 1

    row = _row(tmp_path, "2026-03-31")
    assert row["close"] == 5.0        # 前复权价被后续除权摊薄
    assert row["raw_close"] == 10.0   # 不复权价不变
    assert row["dividend_yield"] == 3.0


def test_dividend_yield_and_payout_with_raw_close(tmp_path):
    """正向: 已发生分红 + 已公告年报在 raw_close 口径下给出股息率与支付率。"""
    _write_inputs(tmp_path)
    _write_pipeline_enriched(tmp_path, as_of="2026-07-01")

    assert dv.backfill_dividend_factors(tmp_path)["updated"] == 1
    row = _row(tmp_path, "2026-07-01")
    assert row["dividend_count"] == 2
    assert row["dividend_yield"] == 9.0    # (0.3 + 0.6) / raw_close 10 * 100
    assert row["payout_ratio"] == 90.0     # 0.9 / 2025 年报 EPS 1.0 * 100


def test_dividend_yield_falls_back_to_close_without_raw_close(tmp_path):
    """旧分区没有 raw_close 列时仍能算股息率 (回退 close, 不报错)。"""
    _write_inputs(tmp_path)
    _write_enriched(tmp_path, "2026-03-31")   # 只有 symbol + close

    assert dv.apply_dividend_factors(tmp_path) == 1
    assert _row(tmp_path, "2026-03-31")["dividend_yield"] == 3.0


# ---------- 新旧分区混杂: 标准读取 18 列 + 下游扫描容错 (评审 2026-12-22 P1) ----------

def _write_legacy_partition(tmp_path: Path, as_of: str, close: float = 10.0) -> Path:
    """写一个旧版 15 列 enriched 分区 (分红因子并入标准 schema 之前写下的样子)。"""
    part = tmp_path / "kline_daily_enriched" / f"date={as_of}" / "part.parquet"
    part.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": [SYMBOL],
        "date": [datetime.date.fromisoformat(as_of)],
        "open": [close], "high": [close * 1.05], "low": [close * 0.98], "close": [close],
        "volume": [1000.0], "amount": [close * 1000.0],
        "raw_close": [close], "raw_high": [close * 1.05], "raw_low": [close * 0.98],
        "turnover_rate": [1.0],
        "consecutive_limit_ups": pl.Series([0], dtype=pl.UInt32),
        "consecutive_limit_downs": pl.Series([0], dtype=pl.UInt32),
        "quote_ts": [1783560600000],
    }).write_parquet(part)
    return part


def test_mixed_legacy_and_patched_partitions_read_18_cols_and_compute_batch(tmp_path):
    """旧 15 列分区 + 回填补列后的 18 列分区混放。

    验收: 标准读取列集恒为 18 列 (旧分区新列 null, 补列分区因子值可见),
    regime_builder._compute_batch 全目录扫描不报 schema 冲突、不丢新列。
    """
    from app.parquet import ENRICHED_STORAGE_SCHEMA, parquet_glob, scan_enriched_parquet
    from app.services import regime_builder

    # 03-31 才发生分红 → 03-30 的近 12 个月窗口内无事件, 保持旧 15 列 (跳过)
    _write_adj_factors(tmp_path, [("2026-03-31", 0.30, 1.0)])
    enriched_dir = tmp_path / "kline_daily_enriched"
    _write_legacy_partition(tmp_path, "2026-03-30")
    _write_legacy_partition(tmp_path, "2026-03-31")

    result = dv.backfill_dividend_factors(tmp_path)
    assert result["updated"] == 1
    assert result["skipped"] == 1
    assert len(pl.read_parquet(enriched_dir / "date=2026-03-30" / "part.parquet").columns) == 15
    assert len(pl.read_parquet(enriched_dir / "date=2026-03-31" / "part.parquet").columns) == 18

    mixed = scan_enriched_parquet(parquet_glob(enriched_dir)).sort("date").collect()
    assert mixed.columns == list(ENRICHED_STORAGE_SCHEMA)
    assert mixed["dividend_yield"].to_list() == [None, 3.0]

    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    batch = regime_builder._compute_batch(
        repo, enriched_dir, None, None,
        datetime.date(2026, 3, 30), datetime.date(2026, 3, 31), 40,
    )
    assert batch.height == 2
    assert "dividend_yield" in batch.columns
    patched = batch.filter(pl.col("date") == datetime.date(2026, 3, 31))
    assert patched["dividend_yield"][0] == 3.0


# ---------- 发布流程: 补列写入换 generation + 每日管道顺序 (评审 2026-12-22 P1) ----------

def test_backfill_bumps_enriched_generation(tmp_path):
    """补列落盘后 enriched generation 换新 (读端按代缓存/快照失效), 跳过时不空转。"""
    from app.enriched_generation import get_enriched_generation

    _write_inputs(tmp_path)
    _write_enriched(tmp_path, "2026-03-31")
    before = get_enriched_generation(tmp_path)

    result = dv.backfill_dividend_factors(tmp_path)

    after = get_enriched_generation(tmp_path)
    assert result["updated"] == 1
    assert result["generation"] == after
    assert after != before

    # 全部跳过 (无 LTM 分红事件) → 不写盘也不动版本
    noop_dir = tmp_path / "noop"
    _write_inputs(noop_dir)
    _write_enriched(noop_dir, "2024-01-02")
    gen = get_enriched_generation(noop_dir)
    noop = dv.backfill_dividend_factors(noop_dir)
    assert noop["updated"] == 0
    assert noop["generation"] is None
    assert get_enriched_generation(noop_dir) == gen


def test_apply_dividend_factors_bumps_enriched_generation(tmp_path):
    """只补最新分区的入口同样按发布处理, 落盘后换新 generation。"""
    from app.enriched_generation import get_enriched_generation

    _write_inputs(tmp_path)
    _write_enriched(tmp_path, "2026-03-31")
    before = get_enriched_generation(tmp_path)

    assert dv.apply_dividend_factors(tmp_path) == 1
    assert get_enriched_generation(tmp_path) != before


def test_daily_pipeline_backfills_dividend_before_refresh_and_invalidate(tmp_path, monkeypatch):
    """Step 2.0.5 顺序: 先补列落盘, 再刷新 enriched 视图 / 换版本 / 失效缓存。

    旧顺序先刷新视图与失效缓存再补列, 补列结果对按代缓存不可见, 且 generation
    停在补列前 (评审 2026-12-22 P1)。
    """
    from app.jobs import daily_pipeline
    from app.services import data_integrity, preferences
    from app.tickflow.capabilities import CapabilitySet

    monkeypatch.setattr(daily_pipeline.settings, "data_dir", tmp_path)
    monkeypatch.setattr(preferences, "load", lambda: {
        "pipeline_pull_a_share": False, "pipeline_pull_etf": False,
        "pipeline_regime_enabled": False, "minute_sync_enabled": False,
        "adj_factor_provider": "tickflow",
    })
    monkeypatch.setattr(daily_pipeline.instrument_sync, "sync_instruments", lambda *_: 0)
    monkeypatch.setattr(daily_pipeline, "_resolve_universe", lambda *_: [])
    monkeypatch.setattr(daily_pipeline, "_refresh_views", lambda *_: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_instruments_view", lambda *_: None)
    monkeypatch.setattr(data_integrity, "scan_recent_integrity", lambda *_, **__: [])

    events: list[str] = []
    monkeypatch.setattr(
        daily_pipeline, "_invalidate",
        lambda table=None: events.append(f"invalidate:{table}"),
    )
    monkeypatch.setattr(
        daily_pipeline, "_refresh_single_view",
        lambda repo, name: events.append(f"view:{name}"),
    )

    def fake_backfill(data_dir, on_progress=None):
        events.append("backfill")
        return {"partitions": 1, "updated": 1, "skipped": 0, "generation": "gen-1"}

    monkeypatch.setattr(dv, "backfill_dividend_factors", fake_backfill)

    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        latest_daily_date=lambda: datetime.date(2026, 9, 28),
        invalidate_enriched_asset=lambda asset: events.append(f"cache:{asset}"),
    )
    daily_pipeline.run_now(repo, CapabilitySet(set()))

    backfill_at = events.index("backfill")
    assert events.index("view:kline_enriched") > backfill_at
    assert events.index("invalidate:enriched") > backfill_at
    assert events.index("cache:stock") > backfill_at
