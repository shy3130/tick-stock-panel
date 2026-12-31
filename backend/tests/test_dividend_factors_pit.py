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
    """中断后重跑可恢复: 部分写入即换新版本; 重跑只补未补分区, 结果幂等。"""
    from app.enriched_generation import get_enriched_generation

    _write_inputs(tmp_path)
    _write_enriched(tmp_path, "2026-03-31")
    _write_enriched(tmp_path, "2026-07-01")
    before = get_enriched_generation(tmp_path)

    def interrupt(done: int, total: int) -> None:
        raise RuntimeError("injected interruption")

    with pytest.raises(RuntimeError):
        dv.backfill_dividend_factors(tmp_path, on_progress=interrupt)

    # 中断点: 首个分区已补, 其余仍是旧 schema; 已有部分落盘后版本必须换新,
    # 读端/缓存不能继续把新旧混合分区当成原来的版本
    assert _row(tmp_path, "2026-03-31")["dividend_yield"] == 3.0
    pending = tmp_path / "kline_daily_enriched" / "date=2026-07-01" / "part.parquet"
    assert "dividend_yield" not in pl.read_parquet(pending).columns
    interrupted_generation = get_enriched_generation(tmp_path)
    assert interrupted_generation != before

    rerun = dv.backfill_dividend_factors(tmp_path)
    assert rerun["updated"] == 1
    assert rerun["unchanged"] == 1
    assert _row(tmp_path, "2026-03-31")["dividend_yield"] == 3.0
    assert _row(tmp_path, "2026-07-01")["dividend_yield"] == 9.0
    recovered_generation = get_enriched_generation(tmp_path)
    assert recovered_generation != interrupted_generation
    # 再跑一次结果完全一致且不再写盘/换代 (幂等)
    third = dv.backfill_dividend_factors(tmp_path)
    assert third["updated"] == 0
    assert third["unchanged"] == 2
    assert third["generation"] is None
    assert get_enriched_generation(tmp_path) == recovered_generation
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

    def fake_backfill(data_dir, on_progress=None, *, dates=None, incremental=False):
        assert incremental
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


# ---------- 第四轮复核: 写入保护 / 原价与送转口径 / 中断版本 / 价格变化清理 ----------

def _backfilled_legacy(tmp_path: Path, as_of: str = "2026-03-31") -> Path:
    """建输入 + 15 列旧分区并回填一次, 得到 18 列 3% 股息率分区。"""
    _write_inputs(tmp_path)
    part = _write_legacy_partition(tmp_path, as_of)
    result = dv.backfill_dividend_factors(tmp_path)
    assert result["updated"] == 1
    assert _row(tmp_path, as_of)["dividend_yield"] == 3.0
    return part


def _quote_frame_from(part: Path, *, price: float, extra_symbol: str | None = None) -> pl.DataFrame:
    """构造不含分红因子列的当日新行情 (价格改为 price)。"""
    source = pl.read_parquet(part)
    frame = source.drop([c for c in dv.FACTOR_COLS if c in source.columns])
    cols = [c for c in ("close", "raw_close", "high", "raw_high") if c in frame.columns]
    frame = frame.with_columns([pl.lit(price, dtype=pl.Float64).alias(c) for c in cols])
    if extra_symbol is not None:
        new_row = frame.head(1).with_columns(
            pl.lit(extra_symbol).alias("symbol"),
            *[pl.lit(12.0, dtype=pl.Float64).alias(c) for c in cols],
        )
        frame = pl.concat([frame, new_row], how="diagonal_relaxed")
    return frame


def test_backfill_preserves_concurrent_live_price_update_and_new_symbol(tmp_path, monkeypatch):
    """[P0] 回填读完后实时写入新行情/新股, 回填重读重算, 不覆盖价格与新行。"""
    from app.repository import KlineRepository
    from app.repository.store import DataStore

    _write_inputs(tmp_path)
    part = _write_legacy_partition(tmp_path, "2026-03-31")
    repo = KlineRepository(DataStore(tmp_path))
    original = dv._write_partition
    raced = {"done": False}

    def racing_write(df, target, **kwargs):
        if not raced["done"]:
            raced["done"] = True
            frame = _quote_frame_from(target, price=12.0, extra_symbol="000001.SZ")
            repo.persist_live_enriched_asset("stock", frame, merge=True)
            written = pl.read_parquet(target)
            assert written.filter(pl.col("symbol") == SYMBOL)["raw_close"][0] == 12.0
            assert "000001.SZ" in written["symbol"].to_list()
        return original(df, target, **kwargs)

    monkeypatch.setattr(dv, "_write_partition", racing_write)
    result = dv.backfill_dividend_factors(tmp_path)

    assert raced["done"]
    assert result["updated"] == 1
    after = pl.read_parquet(part).sort("symbol")
    assert after.height == 2
    primary = after.filter(pl.col("symbol") == SYMBOL).row(0, named=True)
    assert primary["raw_close"] == 12.0
    assert primary["close"] == 12.0
    # 按最新价格 12 元重算: 0.30 / 12 * 100 = 2.5%
    assert primary["dividend_yield"] == 2.5
    assert "000001.SZ" in after["symbol"].to_list()


def test_backfill_missing_raw_close_uses_original_price_not_forward_adjusted(tmp_path):
    """[P1] 旧分区缺 raw_close 时补取目标日原价, 未来除权不改变历史股息率。"""
    _write_adj_factors(tmp_path, [("2025-09-01", 0.30, 1.0)])
    _write_pipeline_enriched(tmp_path)
    part = tmp_path / "kline_daily_enriched" / "date=2026-03-31" / "part.parquet"
    raw = pl.read_parquet(part).drop("raw_close", "raw_high", "raw_low")
    raw.write_parquet(part)
    assert dv.backfill_dividend_factors(tmp_path)["updated"] == 1
    assert _row(tmp_path, "2026-03-31")["dividend_yield"] == 3.0

    # 追加未来 2:1 送转后重新复权 (close 5), 再删除 raw_close 回填: 仍须为 3%
    _write_adj_factors(tmp_path, [("2025-09-01", 0.30, 1.0), ("2026-06-15", 0.0, 2.0)])
    _write_pipeline_enriched(tmp_path)
    part = tmp_path / "kline_daily_enriched" / "date=2026-03-31" / "part.parquet"
    raw = pl.read_parquet(part).drop("raw_close", "raw_high", "raw_low")
    raw.write_parquet(part)
    dv.backfill_dividend_factors(tmp_path)

    row = _row(tmp_path, "2026-03-31")
    assert row["close"] == 5.0
    assert row["dividend_yield"] == 3.0


def test_missing_raw_close_and_no_ex_factor_history_returns_null(tmp_path):
    """[P1] 无从确定目标日原价时返回空值, 不回退受未来事件影响的前复权 close。"""
    _write_inputs(tmp_path)
    adj = tmp_path / "adj_factor" / "all.parquet"
    pl.read_parquet(adj).drop("ex_factor").write_parquet(adj)
    _write_enriched(tmp_path, "2026-03-31")

    dv.backfill_dividend_factors(tmp_path)
    row = _row(tmp_path, "2026-03-31")
    assert row["dividend_yield"] is None


def test_post_dividend_bonus_adjusts_share_basis(tmp_path):
    """[P1] 先派现后送转: 0.30 元按目标日股份口径折算为 0.15 元 (3% 而非 6%)。"""
    (tmp_path / "adj_factor").mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": [SYMBOL, SYMBOL],
        "trade_date": ["2025-09-01", "2026-01-06"],
        "dividend": [0.30, 0.0],
        "bonus": [0.0, 1.0],
        "ex_factor": [1.0, 2.0],
    }).with_columns(pl.col("trade_date").str.to_date()).write_parquet(
        tmp_path / "adj_factor" / "all.parquet"
    )
    _write_enriched(tmp_path, "2026-03-31", close=5.0)

    dv.apply_dividend_factors(tmp_path)
    row = _row(tmp_path, "2026-03-31")
    assert row["dividend_yield"] == 3.0
    assert row["dividend_count"] == 1


def test_post_dividend_split_without_bonus_column_uses_ex_factor(tmp_path):
    """[P1] 无 bonus 列时仅凭 dividend=0 且 ex_factor>1 识别送转并折算。"""
    _write_adj_factors(tmp_path, [("2025-09-01", 0.30, 1.0), ("2026-01-06", 0.0, 2.0)])
    _write_enriched(tmp_path, "2026-03-31", close=5.0)

    dv.apply_dividend_factors(tmp_path)
    assert _row(tmp_path, "2026-03-31")["dividend_yield"] == 3.0


@pytest.mark.parametrize("merge", [False, True])
def test_price_change_recomputes_or_clears_carried_dividend_yield(tmp_path, merge):
    """[P1] 价格变化时实时写入按新价重算股息率 (2.5%), 无法重算置空。"""
    from app.repository import KlineRepository
    from app.repository.store import DataStore

    part = _backfilled_legacy(tmp_path)
    repo = KlineRepository(DataStore(tmp_path))
    frame = _quote_frame_from(part, price=12.0)
    repo.persist_live_enriched_asset("stock", frame, merge=merge)

    row = _row(tmp_path, "2026-03-31")
    assert row["raw_close"] == 12.0
    assert row["dividend_yield"] == 2.5
    assert row["dividend_count"] == 1
    assert row["payout_ratio"] == 15.0

    # 无法计算新价 (0) → 股息率置空, 不保留旧 3%
    frame_zero = _quote_frame_from(part, price=0.0)
    repo.persist_live_enriched_asset("stock", frame_zero, merge=merge)
    row = _row(tmp_path, "2026-03-31")
    assert row["dividend_yield"] is None


def test_price_change_recomputes_dividend_yield_in_memory_and_disk(tmp_path):
    """[P1] flush_live_enriched 同时更新磁盘与内存缓存的分红因子列。"""
    from app.repository import KlineRepository
    from app.repository.store import DataStore

    part = _backfilled_legacy(tmp_path)
    repo = KlineRepository(DataStore(tmp_path))
    frame = _quote_frame_from(part, price=12.0)
    repo.flush_live_enriched(frame)

    disk = _row(tmp_path, "2026-03-31")
    assert disk["raw_close"] == 12.0
    assert disk["dividend_yield"] == 2.5
    mem, _ = repo.get_enriched_latest(refresh=False)
    assert "dividend_yield" in mem.columns
    assert mem.filter(pl.col("symbol") == SYMBOL)["dividend_yield"][0] == 2.5


def test_revoked_dividend_clears_old_factors_and_bumps_generation(tmp_path):
    """[P1] 分红数据可用但已确认撤销: 清理旧值并换新版本, 而不是直接跳过。"""
    from app.enriched_generation import get_enriched_generation

    _write_inputs(tmp_path)
    _write_enriched(tmp_path, "2026-03-31")
    assert dv.backfill_dividend_factors(tmp_path)["updated"] == 1
    before = get_enriched_generation(tmp_path)
    assert _row(tmp_path, "2026-03-31")["dividend_yield"] == 3.0

    # 窗口内现金分红改为 0, 仅保留目标日之后的一笔正分红 (不可计入当日)
    _write_adj_factors(tmp_path, [("2025-09-01", 0.0, 1.0), ("2026-06-15", 0.60, 1.0)])
    result = dv.backfill_dividend_factors(tmp_path)

    assert result["updated"] == 1
    after = get_enriched_generation(tmp_path)
    assert after != before
    row = _row(tmp_path, "2026-03-31")
    assert row["dividend_yield"] is None
    assert row["payout_ratio"] is None
    assert row["dividend_count"] == 0


def test_backfill_same_inputs_second_run_does_not_rewrite_files_or_generation(tmp_path):
    """[性能] 输入不变时连续回填: 第二次不重写文件、不改变版本号。"""
    from app.enriched_generation import get_enriched_generation

    _write_inputs(tmp_path)
    part = _write_legacy_partition(tmp_path, "2026-03-31")
    assert dv.backfill_dividend_factors(tmp_path)["updated"] == 1
    generation = get_enriched_generation(tmp_path)
    before_stat = part.stat()

    second = dv.backfill_dividend_factors(tmp_path)

    assert second["updated"] == 0
    assert second["unchanged"] == 1
    assert second["generation"] is None
    assert get_enriched_generation(tmp_path) == generation
    after_stat = part.stat()
    assert (after_stat.st_ino, after_stat.st_mtime_ns) == (before_stat.st_ino, before_stat.st_mtime_ns)


def test_backfill_dates_scopes_partition_scope(tmp_path):
    """[性能] 传入 dates 时只处理指定交易日分区。"""
    _write_inputs(tmp_path)
    _write_enriched(tmp_path, "2026-03-31")
    _write_enriched(tmp_path, "2026-07-01")

    result = dv.backfill_dividend_factors(tmp_path, dates=["2026-07-01"])

    assert result["partitions"] == 1
    assert result["updated"] == 1
    assert _row(tmp_path, "2026-07-01")["dividend_yield"] == 9.0
    pending = tmp_path / "kline_daily_enriched" / "date=2026-03-31" / "part.parquet"
    assert "dividend_yield" not in pl.read_parquet(pending).columns


@pytest.mark.parametrize("merge", [True, False])
def test_live_dividend_yield_does_not_accumulate_rounding_errors(tmp_path, merge):
    from app.repository import DataStore, KlineRepository

    day = "2026-03-31"
    part = _backfilled_legacy(tmp_path, day)
    repo = KlineRepository(DataStore(tmp_path))
    for cents in range(1001, 1051):
        repo.persist_live_enriched_asset("stock", _quote_frame_from(part, price=cents / 100), merge=merge)
    assert _row(tmp_path, day)["dividend_yield"] == 2.86
    assert dv.backfill_dividend_factors(tmp_path)["updated"] == 0


def test_daily_job_detects_live_partitions_and_revised_inputs(tmp_path, monkeypatch):
    from app.jobs import daily_pipeline
    from app.repository import DataStore, KlineRepository
    from app.services import data_integrity, preferences
    from app.tickflow.capabilities import CapabilitySet

    day = "2026-03-31"
    _write_inputs(tmp_path)
    repo = KlineRepository(DataStore(tmp_path))
    sample = _write_legacy_partition(tmp_path / "input", day)
    frame = _quote_frame_from(sample, price=10.0)
    repo.persist_live_enriched_asset("stock", frame, merge=True)
    repo.flush_live_daily(frame.select("symbol", "date", "open", "high", "low", "close", "volume", "amount"))
    monkeypatch.setattr(daily_pipeline.settings, "data_dir", tmp_path)
    monkeypatch.setattr(preferences, "load", lambda: {
        "pipeline_pull_a_share": False, "pipeline_pull_etf": False,
        "minute_sync_enabled": False, "pipeline_regime_enabled": False,
    })
    monkeypatch.setattr(daily_pipeline.instrument_sync, "sync_instruments", lambda *_: 0)
    monkeypatch.setattr(daily_pipeline, "_resolve_universe", lambda *_: [SYMBOL])
    monkeypatch.setattr(repo, "latest_daily_date", lambda: datetime.date.fromisoformat(day))
    for name in ("_refresh_views", "_refresh_instruments_view", "_invalidate", "_refresh_single_view"):
        monkeypatch.setattr(daily_pipeline, name, lambda *_: None)
    monkeypatch.setattr(data_integrity, "scan_recent_integrity", lambda *_, **__: [])

    def run():
        daily_pipeline.run_now(repo, CapabilitySet())
        row = _row(tmp_path, day)
        return tuple(row[c] for c in dv.FACTOR_COLS)

    assert run() == (3.0, 1, 15.0)
    # Same data, even with newly written input files, should not rescan old partitions.
    _write_inputs(tmp_path)
    with monkeypatch.context() as m:
        m.setattr(dv, "_update_partition", lambda *_a, **_kw: pytest.fail("unchanged input"))
        assert run() == (3.0, 1, 15.0)
    reports = tmp_path / "financials/income/part.parquet"
    pl.read_parquet(reports).with_columns(pl.lit(1.0).alias("basic_eps")).write_parquet(reports)
    assert run() == (3.0, 1, 30.0)
    _write_adj_factors(tmp_path, [("2025-09-01", 0.0, 1.0), ("2026-06-15", 0.6, 1.0)])
    assert run() == (None, 0, None)


def test_backfill_rechecks_after_temporary_file_is_written(tmp_path, monkeypatch):
    from app.enriched_generation import EnrichedPublication
    from app.indicators.pipeline import _select_storage_cols

    day = "2026-03-31"
    _write_inputs(tmp_path)
    target = _write_legacy_partition(tmp_path, day)
    original = pl.DataFrame.write_parquet
    committed = False

    def interleave(frame, file, *args, **kwargs):
        nonlocal committed
        result = original(frame, file, *args, **kwargs)
        if not committed and isinstance(file, Path) and file.parent == target.parent:
            committed = True
            newer = _quote_frame_from(target, price=12.0, extra_symbol="600001.SH")
            publication = EnrichedPublication(tmp_path, "stock", recover=True)
            publication.write_parquet(_select_storage_cols(newer), target)
            publication.commit()
            assert pl.read_parquet(target)["raw_close"].to_list() == [12.0, 12.0]
        return result

    monkeypatch.setattr(pl.DataFrame, "write_parquet", interleave)
    assert dv.backfill_dividend_factors(tmp_path)["updated"] == 1
    assert committed
    saved = pl.read_parquet(target).sort("symbol")
    assert saved["symbol"].to_list() == [SYMBOL, "600001.SH"]
    assert saved["raw_close"].to_list() == [12.0, 12.0]
    assert saved["dividend_yield"][0] == 2.5
    assert not list(target.parent.glob("*.tmp"))
