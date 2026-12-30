"""回归测试: 指数日线兜底查询快路径 (/api/intraday/indices 超时根因)。

背景: 兜底 SQL 每次对 3231 个分区做窗口函数, 单请求 2.6~3.8s, 8 并发 12s、
16 并发 22s → 前端 30s 超时被撞穿。现改为「最近 N 分区 + TTL 缓存 + 单飞」。
"""
from __future__ import annotations

from datetime import date

import polars as pl

from app.services import index_quote_cache as iqc
from app.tickflow.repository import DataStore, KlineRepository


def _write_part(root, day: date, rows: list[dict]) -> None:
    out = root / "kline_index_daily" / f"date={day.isoformat()}" / "part.parquet"
    out.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(rows).write_parquet(out)


def _repo_with_days(tmp_path, days: list[date]):
    repo = KlineRepository(DataStore(tmp_path))
    for i, d in enumerate(days):
        _write_part(tmp_path, d, [
            {"symbol": "000001.SH", "date": d, "open": 1.0, "high": 1.0, "low": 1.0,
             "close": 3000.0 + i, "volume": 1.0, "amount": 1.0},
            {"symbol": "399001.SZ", "date": d, "open": 1.0, "high": 1.0, "low": 1.0,
             "close": 10000.0 + i, "volume": 1.0, "amount": 1.0},
        ])
    return repo


def test_latest_two_closes_semantics(tmp_path):
    """末两根 close 的语义: last_price=最新, prev_close=前一根。"""
    days = [date(2026, 12, 24), date(2026, 12, 25), date(2026, 12, 28)]
    repo = _repo_with_days(tmp_path, days)
    iqc.invalidate()

    out = iqc.latest_two_closes(repo, ["000001.SH"])
    assert out["000001.SH"] == (date(2026, 12, 28), 3002.0, 3001.0)


def test_subset_matches_full_scan(tmp_path):
    """按 symbol 取子集与全量结果逐值一致 (缓存切子集路径不改变值)。"""
    days = [date(2026, 12, 24), date(2026, 12, 25), date(2026, 12, 28)]
    repo = _repo_with_days(tmp_path, days)
    iqc.invalidate()

    full = iqc.latest_two_closes(repo)
    sub = iqc.latest_two_closes(repo, ["399001.SZ"])
    assert sub["399001.SZ"] == full["399001.SZ"]
    assert set(full) == {"000001.SH", "399001.SZ"}


def test_as_of_excludes_later_partitions(tmp_path):
    """as_of 只看到该日及以前的分区 (总览历史回看语义)。"""
    days = [date(2026, 12, 24), date(2026, 12, 25), date(2026, 12, 28)]
    repo = _repo_with_days(tmp_path, days)
    iqc.invalidate()

    out = iqc.latest_two_closes(repo, ["000001.SH"], as_of=date(2026, 12, 25))
    assert out["000001.SH"] == (date(2026, 12, 25), 3001.0, 3000.0)


def test_cache_hit_skips_second_scan(tmp_path, monkeypatch):
    """TTL 内二次调用不再扫盘 (第二次直接命中缓存)。"""
    days = [date(2026, 12, 24), date(2026, 12, 25), date(2026, 12, 28)]
    repo = _repo_with_days(tmp_path, days)
    iqc.invalidate()
    iqc.latest_two_closes(repo)

    calls = {"n": 0}
    real_query = iqc._query

    def counting(*args, **kwargs):
        calls["n"] += 1
        return real_query(*args, **kwargs)

    monkeypatch.setattr(iqc, "_query", counting)
    iqc.latest_two_closes(repo)
    assert calls["n"] == 0, "TTL 内应命中缓存, 不得再次扫盘"
