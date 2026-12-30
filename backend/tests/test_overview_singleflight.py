import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pytest

from app.api import overview


def _hard_reset() -> None:
    """真正清空缓存。

    invalidate_overview_cache 现在只置过期 (保留旧值供 stale-while-revalidate),
    用例之间必须硬清, 否则上一个用例的结果会被当成 stale 直接返回。
    """
    with overview._cache_lock:
        overview._cache = None
        overview._cache_key = None
        overview._cache_ts = 0.0
        overview._inflight.clear()


@pytest.fixture(autouse=True)
def reset_cache():
    _hard_reset()
    yield
    _hard_reset()


def test_concurrent_cold_requests_share_one_build(monkeypatch):
    barrier = threading.Barrier(8)
    calls = []

    def build(*args):
        calls.append(1)
        time.sleep(0.08)
        return {"rows": [{"symbol": "600000.SH", "change_pct": 0.05}]}

    def request():
        barrier.wait(timeout=2)
        return overview.market_overview(None)

    monkeypatch.setattr(overview, "_build_overview", build)
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: request(), range(8)))
    assert len(calls) == 1
    assert all(result == results[0] for result in results)


def test_invalidation_during_build_never_repopulates_old_cache(monkeypatch):
    entered, release = threading.Event(), threading.Event()
    calls = []

    def build(*args):
        calls.append(1)
        if len(calls) == 1:
            entered.set()
            assert release.wait(2)
            return {"value": "old"}
        return {"value": "new"}

    monkeypatch.setattr(overview, "_build_overview", build)
    with ThreadPoolExecutor(2) as pool:
        pending = pool.submit(overview.market_overview, None)
        assert entered.wait(2)
        overview.invalidate_overview_cache()
        assert overview.market_overview(None) == {"value": "new"}
        release.set()
        pending.result(timeout=2)
    assert overview.market_overview(None) == {"value": "new"}


def test_failed_build_releases_followers_and_can_retry(monkeypatch):
    barrier = threading.Barrier(4)
    calls = []

    def fail(*args):
        calls.append(1)
        time.sleep(0.08)
        raise ValueError("unavailable")

    def request():
        barrier.wait(timeout=2)
        with pytest.raises(ValueError, match="unavailable"):
            overview.market_overview(None)

    monkeypatch.setattr(overview, "_build_overview", fail)
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda _: request(), range(4)))
    assert len(calls) == 1
    monkeypatch.setattr(overview, "_build_overview", lambda *args: {"ok": True})
    assert overview.market_overview(None) == {"ok": True}


def test_different_dates_build_independently(monkeypatch):
    barrier = threading.Barrier(2)

    def build(request, as_of):
        barrier.wait(timeout=2)
        return {"date": as_of}

    monkeypatch.setattr(overview, "_build_overview", build)
    days = [date(2026, 10, 28), date(2026, 10, 29)]
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(lambda day: overview.market_overview(None, day), days)) == [{"date": d} for d in days]


def test_expired_cache_serves_stale_and_rebuilds_in_background(monkeypatch):
    """TTL 过期后不再同步重算 3-7s: 立刻回旧值, 后台线程重建, 建好后换新值。"""
    calls = []

    def build(*args):
        calls.append(1)
        time.sleep(0.05)
        return {"build": len(calls)}

    monkeypatch.setattr(overview, "_build_overview", build)
    assert overview.market_overview(None) == {"build": 1}
    overview._cache_ts = time.monotonic() - 100.0          # 过期
    assert overview.market_overview(None) == {"build": 1}  # 旧值立返, 不等重算
    for _ in range(200):
        time.sleep(0.01)
        if overview.market_overview(None) == {"build": 2}:
            break
    assert overview.market_overview(None) == {"build": 2}
    assert len(calls) == 2                                 # 多次请求只重建一次


def test_invalidate_keeps_stale_value_for_stale_while_revalidate(monkeypatch):
    """行情刷新每轮都 invalidate; 若它把缓存直接清空, 命中率就永远是 0。"""
    calls = []
    monkeypatch.setattr(overview, "_build_overview",
                        lambda *a: (calls.append(1), {"build": len(calls)})[1])
    assert overview.market_overview(None) == {"build": 1}
    overview.invalidate_overview_cache()
    assert overview._cache == {"build": 1}                 # 旧值仍在 (可当下一次 stale)
    assert overview.market_overview(None) == {"build": 1}  # 本次请求不阻塞在前台重算
    for _ in range(200):
        time.sleep(0.01)
        if overview.market_overview(None) == {"build": 2}:
            break
    assert overview.market_overview(None) == {"build": 2}


def test_failed_background_rebuild_keeps_stale_and_can_retry(monkeypatch):
    calls = []

    def build(*args):
        calls.append(1)
        if len(calls) == 2:
            raise ValueError("unavailable")
        return {"build": len(calls)}

    monkeypatch.setattr(overview, "_build_overview", build)
    assert overview.market_overview(None) == {"build": 1}
    overview._cache_ts = time.monotonic() - 100.0
    assert overview.market_overview(None) == {"build": 1}   # 后台重建失败不影响本次
    for _ in range(200):
        time.sleep(0.01)
        if len(calls) >= 2 and not overview._inflight:
            break
    assert len(calls) == 2
    assert overview._cache == {"build": 1}                  # 旧值仍在
    assert overview._cache_ts < time.monotonic() - 50       # 仍标记为过期
    for _ in range(200):                                    # 下一次请求再试一次
        time.sleep(0.01)
        if overview.market_overview(None) == {"build": 3}:
            break
    assert overview.market_overview(None) == {"build": 3}
