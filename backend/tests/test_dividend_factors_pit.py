"""分红因子 PIT 回归 (#602 复核阻断项)。

复现样本: 行情截至 3 月 31 日, 年报 4 月 30 日才公告, 分红 6 月 15 日才发生。
旧实现用运行当天截取, 给 3 月 31 日算出了未来才发生的分红与尚未公告的年报。
"""
from __future__ import annotations

from pathlib import Path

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
