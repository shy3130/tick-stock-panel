"""_write_lock 锁区间瘦身的回归测试。

背景: polars 并发执行存在死锁风险 (app.polars_guard), 若 polars 读/合并/排序
悬死在 _write_lock 内, 全局写锁被永久持有 → 所有写路径排队冻结 (2026-09-07
线上全站冻结事故的放大器)。乐观并发模式把重活移到锁外, 此处验证:
- 并发 upsert 不丢行 (乐观重试的正确性);
- 合并计算期间 _write_lock 可被其他线程获取 (重活确实不在锁内)。
"""
from __future__ import annotations

import os
import threading
from datetime import date
from pathlib import Path

import polars as pl
import pytest

from app.tickflow.repository import DataStore, KlineRepository


def _frame(symbols: list[str], dt: date = date(2026, 9, 7)) -> pl.DataFrame:
    n = len(symbols)
    return pl.DataFrame({
        "symbol": symbols,
        "date": [dt] * n,
        "close": [10.0 + i for i in range(n)],
    })


@pytest.mark.parametrize("replace_before_decode", [True, False], ids=["before-decode", "after-decode"])
def test_merge_retries_if_partition_replaced_during_read(tmp_path: Path, monkeypatch, replace_before_decode: bool) -> None:
    repo = KlineRepository(DataStore(tmp_path))
    repo.merge_live_daily_asset("stock", _frame(["000001.SZ"]))
    out = tmp_path / "kline_daily" / "date=2026-09-07" / "part.parquet"
    read = pl.read_parquet

    def overlapping_read(*args, **kwargs):
        # 第一次读取时插入另一笔已完成的写入，精确控制替换时点。
        monkeypatch.setattr(pl, "read_parquet", read)
        assert not repo._write_lock.locked()
        if replace_before_decode:
            repo.merge_live_daily_asset("stock", _frame(["000002.SZ"]))
        snapshot = read(*args, **kwargs)
        if not replace_before_decode:
            repo.merge_live_daily_asset("stock", _frame(["000002.SZ"]))
        assert snapshot["symbol"].to_list() == ["000001.SZ"]
        return snapshot

    monkeypatch.setattr(pl, "read_parquet", overlapping_read)
    repo.merge_live_daily_asset("stock", _frame(["000003.SZ"]))
    assert read(out)["symbol"].to_list() == ["000001.SZ", "000002.SZ", "000003.SZ"]


def test_merge_detects_replacement_with_same_size_and_mtime(tmp_path: Path, monkeypatch) -> None:
    repo = KlineRepository(DataStore(tmp_path))
    out = tmp_path / "kline_daily" / "date=2026-09-07" / "part.parquet"
    out.parent.mkdir(parents=True, exist_ok=True)
    replacement = out.with_suffix(".tmp")
    _frame(["000001.SZ"]).write_parquet(out, compression="uncompressed")
    _frame(["000002.SZ"]).write_parquet(replacement, compression="uncompressed")
    original = out.stat()
    os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert replacement.stat().st_size == original.st_size
    concat = pl.concat

    def replace_during_merge(*args, **kwargs):
        monkeypatch.setattr(pl, "concat", concat)
        replacement.replace(out)
        return concat(*args, **kwargs)

    monkeypatch.setattr(pl, "concat", replace_during_merge)
    repo.merge_live_daily_asset("stock", _frame(["000003.SZ"]))
    assert pl.read_parquet(out)["symbol"].to_list() == ["000002.SZ", "000003.SZ"]


def test_merge_preserves_corrupt_partition(tmp_path: Path) -> None:
    repo = KlineRepository(DataStore(tmp_path))
    out = tmp_path / "kline_daily" / "date=2026-09-07" / "part.parquet"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(b"incomplete parquet")

    with pytest.raises(pl.exceptions.PolarsError):
        repo.merge_live_daily_asset("stock", _frame(["000001.SZ"]))
    assert out.read_bytes() == b"incomplete parquet"


def test_concurrent_upserts_do_not_lose_rows(tmp_path: Path) -> None:
    repo = KlineRepository(DataStore(tmp_path))

    groups = [[f"{i:03d}{j:04d}.SZ" for j in range(8)] for i in range(6)]
    errors: list[BaseException] = []

    def worker(symbols: list[str]) -> None:
        try:
            for _ in range(3):  # 每线程多轮写, 提高乐观重试路径命中
                repo.merge_live_daily_asset("stock", _frame(symbols))
        except BaseException as exc:  # noqa: BLE001 — 将子线程异常交给主线程断言
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(g,), daemon=True) for g in groups]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors, errors
    assert all(not t.is_alive() for t in threads)

    out = tmp_path / "kline_daily" / "date=2026-09-07" / "part.parquet"
    final = pl.read_parquet(out)
    assert final["symbol"].n_unique() == sum(len(g) for g in groups)  # 无一丢失
    assert final["symbol"].to_list() == sorted(final["symbol"].to_list())


def test_heavy_merge_runs_outside_write_lock(tmp_path: Path, monkeypatch) -> None:
    repo = KlineRepository(DataStore(tmp_path))
    # 预置旧分区内容, 让 upsert 走「读旧 + concat 合并」路径。
    repo.merge_live_daily_asset("stock", _frame(["000001.SZ"]))

    merge_entered = threading.Event()
    original_concat = pl.concat

    def slow_concat(*args, **kwargs):
        merge_entered.set()
        import time

        time.sleep(0.4)  # 模拟重合并耗时; 期间 _write_lock 必须是空闲的
        return original_concat(*args, **kwargs)

    monkeypatch.setattr(pl, "concat", slow_concat)

    done = threading.Event()

    def upsert() -> None:
        repo.merge_live_daily_asset("stock", _frame(["000002.SZ"]))
        done.set()

    t = threading.Thread(target=upsert, daemon=True)
    t.start()
    assert merge_entered.wait(timeout=5), "合并路径未被触发"

    acquired = repo._write_lock.acquire(timeout=1.0)
    assert acquired, "合并计算期间 _write_lock 被占用 — 重活仍在锁内"
    repo._write_lock.release()

    assert done.wait(timeout=5)
    t.join(timeout=5)
    out = tmp_path / "kline_daily" / "date=2026-09-07" / "part.parquet"
    assert pl.read_parquet(out)["symbol"].to_list() == ["000001.SZ", "000002.SZ"]
