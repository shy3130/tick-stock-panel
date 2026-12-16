"""日内多盘增量拉取: since 游标 + 收盘后全量兜底 (full_pull_after)。

背景: 集合竞价这类日内多盘表按 15 秒高频拉取时, 每次都下载整日归档 (实测 62 盘
约 95MB / 0.9s, 生产约 128MB / 130~230s) 既浪费带宽也拖慢定型后的首次可用时间。
`since_param` 让源只返回本地最大盘次之后的数据; `full_pull_after` 在收盘后做一次
整日全量兜底, 补齐盘中增量可能漏掉的盘次。
"""
from __future__ import annotations

import datetime as dt
import shutil
import tempfile
from datetime import date
from pathlib import Path
from unittest.mock import patch

import polars as pl

from app.market_time import CN_TZ
from app.services import ext_pull
from app.services.ext_data import ExtConfig, ExtField, PullConfig


def _bj(day: int, hhmm: str) -> dt.datetime:
    return dt.datetime(2026, 12, day, int(hhmm[:2]), int(hhmm[3:]), tzinfo=CN_TZ)


def _cfg(pull: PullConfig) -> ExtConfig:
    return ExtConfig(
        id="jhjj",
        label="集合竞价",
        mode="timeseries",
        fields=[ExtField("symbol", "string"), ExtField("ts", "string")],
        pull=pull,
    )


def _write_partition(root: Path, day: str, stamps: list[str]) -> None:
    part = root / "ext_data" / "jhjj" / "timeseries" / f"date={day}" / "part.parquet"
    part.parent.mkdir(parents=True)
    pl.DataFrame({
        "symbol": ["600519.SH"] * len(stamps),
        "ts": stamps,
    }).write_parquet(part)


# ===== since_param / full_pull_after 归一 =====

def test_full_pull_after_requires_since_param():
    """未配 since_param 时 full_pull_after 归一 None (没有增量就无从谈兜底)。"""
    cfg = PullConfig(url="x", time_field="ts", full_pull_after="09:41")
    assert cfg.full_pull_after is None


def test_full_pull_after_rejects_invalid_clock():
    for bad in ("9:41", "25:00", "09:60", "abc", "", "09:41:00"):
        cfg = PullConfig(url="x", time_field="ts", since_param="since", full_pull_after=bad)
        assert cfg.full_pull_after is None, bad


def test_full_pull_after_roundtrip():
    cfg = PullConfig(url="x", time_field="ts", since_param="since", full_pull_after="09:41")
    assert cfg.full_pull_after == "09:41"
    assert PullConfig.from_dict(cfg.to_dict()).full_pull_after == "09:41"


def test_full_pull_after_disabled_for_injected_plate_ts():
    """PLATE_TS_FIELD 是本地注入的拉取时刻, 源无法按其过滤 → since 失效, 兜底同样失效。"""
    from app.services.ext_data import PLATE_TS_FIELD

    cfg = PullConfig(
        url="x", time_field=PLATE_TS_FIELD, since_param="since", full_pull_after="09:41",
    )
    assert cfg.since_param is None
    assert cfg.full_pull_after is None


# ===== 游标: 窗口内增量, 兜底时刻后全量 =====

def test_since_cursor_returns_max_local_ts_within_window():
    tmp = Path(tempfile.mkdtemp())
    try:
        _write_partition(tmp, "2026-12-02", [
            "2026-12-02T09:15:00+08:00", "2026-12-02T09:25:00+08:00",
        ])
        cfg = _cfg(PullConfig(
            url="x", time_field="ts", since_param="since", full_pull_after="09:41",
        ))
        with patch.object(ext_pull, "cn_now", lambda: _bj(2, "09:30")):
            cursor = ext_pull.since_cursor(tmp, cfg, date(2026, 12, 2))
        assert cursor == "2026-12-02T09:25:00+08:00"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_since_cursor_drops_after_full_pull_time():
    """过了 full_pull_after 游标返回 None = 整日全量, 用于收盘兜底。"""
    tmp = Path(tempfile.mkdtemp())
    try:
        _write_partition(tmp, "2026-12-02", ["2026-12-02T09:25:00+08:00"])
        cfg = _cfg(PullConfig(
            url="x", time_field="ts", since_param="since", full_pull_after="09:41",
        ))
        for hhmm in ("09:41", "09:45", "15:00"):
            with patch.object(ext_pull, "cn_now", lambda h=hhmm: _bj(2, h)):
                assert ext_pull.since_cursor(tmp, cfg, date(2026, 12, 2)) is None, hhmm
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_since_cursor_unchanged_without_full_pull_after():
    """未配 full_pull_after 时收盘后仍返回游标 (纯增量模式, 保持旧行为)。"""
    tmp = Path(tempfile.mkdtemp())
    try:
        _write_partition(tmp, "2026-12-02", ["2026-12-02T09:25:00+08:00"])
        cfg = _cfg(PullConfig(url="x", time_field="ts", since_param="since"))
        with patch.object(ext_pull, "cn_now", lambda: _bj(2, "15:00")):
            assert ext_pull.since_cursor(tmp, cfg, date(2026, 12, 2)) == "2026-12-02T09:25:00+08:00"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_since_cursor_none_when_partition_missing():
    """新交易日首次拉取没有本地分区 → 全量 (fail-safe 方向)。"""
    tmp = Path(tempfile.mkdtemp())
    try:
        cfg = _cfg(PullConfig(
            url="x", time_field="ts", since_param="since", full_pull_after="09:41",
        ))
        with patch.object(ext_pull, "cn_now", lambda: _bj(2, "09:30")):
            assert ext_pull.since_cursor(tmp, cfg, date(2026, 12, 2)) is None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ===== 调度: 窗口外仍允许兜底一次 =====

def test_full_pull_due_before_and_after_threshold():
    cfg = PullConfig(url="x", time_field="ts", since_param="since", full_pull_after="09:41")
    with patch.object(ext_pull, "cn_now", lambda: _bj(2, "09:30")):
        assert ext_pull._full_pull_due(cfg) is False
    with patch.object(ext_pull, "cn_now", lambda: _bj(2, "09:41")):
        assert ext_pull._full_pull_due(cfg) is True


def test_full_pull_due_once_per_day():
    """同一天兜底成功过 (last_run 晚于兜底时刻) 就不再重复全量。"""
    cfg = PullConfig(
        url="x", time_field="ts", since_param="since", full_pull_after="09:41",
        last_run=_bj(2, "09:45").astimezone(dt.UTC).isoformat(),
    )
    with patch.object(ext_pull, "cn_now", lambda: _bj(2, "10:00")):
        assert ext_pull._full_pull_due(cfg) is False


def test_full_pull_due_again_next_day():
    cfg = PullConfig(
        url="x", time_field="ts", since_param="since", full_pull_after="09:41",
        last_run=_bj(1, "09:45").astimezone(dt.UTC).isoformat(),
    )
    with patch.object(ext_pull, "cn_now", lambda: _bj(2, "10:00")):
        assert ext_pull._full_pull_due(cfg) is True


def test_full_pull_due_ignores_config_without_since():
    cfg = PullConfig(url="x", time_field="ts", full_pull_after="09:41")
    with patch.object(ext_pull, "cn_now", lambda: _bj(2, "10:00")):
        assert ext_pull._full_pull_due(cfg) is False


def test_full_pull_due_tolerates_broken_last_run():
    """last_run 非法时按未兜底处理 (宁可多拉一次全量, 也不能永远不兜底)。"""
    cfg = PullConfig(
        url="x", time_field="ts", since_param="since", full_pull_after="09:41",
        last_run="not-a-timestamp",
    )
    with patch.object(ext_pull, "cn_now", lambda: _bj(2, "10:00")):
        assert ext_pull._full_pull_due(cfg) is True


# ===== 端到端: 请求确实带上/不带 since =====

def test_request_carries_since_param_inside_window(monkeypatch):
    tmp = Path(tempfile.mkdtemp())
    try:
        _write_partition(tmp, "2026-12-02", ["2026-12-02T09:20:00+08:00"])
        cfg = _cfg(PullConfig(
            url="https://example.test/day", time_field="ts", since_param="since",
            full_pull_after="09:41", response_path="items",
        ))
        seen: list[dict] = []

        async def fake_request(pull, config_id, day=None, extra_params=None):
            seen.append(dict(extra_params or {}))
            return {"items": [{"symbol": "600519.SH", "ts": "2026-12-02T09:30:00+08:00"}]}

        monkeypatch.setattr(ext_pull, "_request_json", fake_request)
        with patch.object(ext_pull, "cn_now", lambda: _bj(2, "09:30")):
            import asyncio
            asyncio.run(ext_pull.fetch_rows_for_date(cfg, date(2026, 12, 2), tmp))
        assert seen and seen[0].get("since") == "2026-12-02T09:20:00+08:00"

        seen.clear()
        with patch.object(ext_pull, "cn_now", lambda: _bj(2, "09:50")):
            import asyncio
            asyncio.run(ext_pull.fetch_rows_for_date(cfg, date(2026, 12, 2), tmp))
        assert seen and "since" not in seen[0], "兜底时刻后应整日全量, 不带 since"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ===== 调度形态变化 → 任务重排 =====

def test_schedule_signature_tracks_timing_fields():
    """签名只看"何时拉"; url/字段等变化不该触发重建。"""
    a = PullConfig(url="x", schedule_minutes=0, schedule_seconds=15,
                   time_window_start="09:15", time_window_end="09:41")
    b = PullConfig(url="y", schedule_minutes=0, schedule_seconds=15,
                   time_window_start="09:15", time_window_end="09:41")
    assert ext_pull._schedule_signature(a) == ext_pull._schedule_signature(b), "url 变化不重建"

    c = PullConfig(url="x", schedule_minutes=1440)
    assert ext_pull._schedule_signature(a) != ext_pull._schedule_signature(c), "间隔变化要重建"

    d = PullConfig(url="x", schedule_minutes=0, schedule_seconds=15,
                   time_window_start="09:15", time_window_end="09:40")
    assert ext_pull._schedule_signature(a) != ext_pull._schedule_signature(d), "窗口变化要重建"

    full = PullConfig.from_dict({**a.to_dict(), "time_field": "ts", "since_param": "since", "full_pull_after": "09:41"})
    assert ext_pull._schedule_signature(a) != ext_pull._schedule_signature(full), "兜底时刻变化要重建"


def test_refresh_reschedules_existing_task_on_interval_change(monkeypatch):
    """已有任务在旧节奏里长睡时, refresh 发现调度签名变化应重建任务。

    回归: 竞价表从"每天一次"改成"每 15 秒"后, 旧任务仍睡在 86400s 分片里,
    新配置要等一个完整周期才生效。
    """
    import asyncio

    scheduled: list[str] = []

    class _FakeLoop:
        def create_task(self, coro):
            coro.close()          # 不真正执行, 只记录被创建
            class _T:
                def cancel(self_inner):
                    scheduled.append("cancelled")
            return _T()

    async def _noop():
        return None

    sched = ext_pull.PullScheduler()
    sched._loop = _FakeLoop()      # type: ignore[assignment]
    sched._running = True

    old = _cfg(PullConfig(url="x", schedule_minutes=1440, enabled=True,
                          schedule_trading_only=True))
    new = _cfg(PullConfig(url="x", schedule_minutes=0, schedule_seconds=15, enabled=True,
                          schedule_trading_only=True,
                          time_window_start="09:15", time_window_end="09:41"))

    # 首次: 建任务并记录签名
    with patch.object(ext_pull.ExtConfigStore, "load_all", lambda self: [old]):
        sched._submit = lambda fn: fn()          # 同步执行闭包
        sched.refresh(Path("/tmp"))
    assert old.id in sched._tasks
    assert sched._task_signatures[old.id] == ext_pull._schedule_signature(old.pull)

    # 改成 15 秒: 应取消旧任务并重建
    with patch.object(ext_pull.ExtConfigStore, "load_all", lambda self: [new]):
        sched.refresh(Path("/tmp"))
    assert "cancelled" in scheduled, "旧任务必须被取消"
    assert sched._task_signatures[new.id] == ext_pull._schedule_signature(new.pull)

    # 再次 refresh 同一配置: 签名一致, 不应再重建
    before = scheduled.count("cancelled")
    with patch.object(ext_pull.ExtConfigStore, "load_all", lambda self: [new]):
        sched.refresh(Path("/tmp"))
    assert scheduled.count("cancelled") == before, "签名未变不该重复重建"
