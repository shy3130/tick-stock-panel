import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import polars as pl
import pytest

from app.data_providers.capability_set import CapabilitySet
from app.services import minute_shared_pull as service


def test_overlapping_symbol_batches_share_pull_and_persistence(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    calls, writes = [], []
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path), _write_lock=threading.Lock())

    def fetch(symbols, **kwargs):
        calls.append(symbols)
        if "a" in symbols:
            entered.set()
            assert release.wait(3)
        else:
            release.set()
        return pl.DataFrame({
            "symbol": symbols, "datetime": datetime(2026, 11, 4, 9, 30),
            "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "volume": 0.0,
        })

    monkeypatch.setattr(service.kline_sync, "sync_minute_batch", fetch)
    monkeypatch.setattr(service.kline_sync, "_write_minute_partition", lambda frame, path: writes.append(frame))
    args = {"asset_type": "stock", "start": datetime(2026, 11, 4, 9, 30),
            "end": datetime(2026, 11, 4, 15, 5), "batch_size": 200, "rpm": 48, "raw_basis": False}
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(service.pull, repo, ["a", "b"], **args)
        assert entered.wait(3)
        second = pool.submit(service.pull, repo, ["b", "c"], **args)
        assert set(first.result(3)["symbol"]) == {"a", "b"}
        assert set(second.result(3)["symbol"]) == {"b", "c"}
    assert calls == [["a", "b"], ["c"]]
    assert sum(frame.height for frame in writes) == 3
    service.pull(repo, ["b"], **args)
    assert len(calls) == 2
    service.pull(repo, ["b"], **{**args, "asset_type": "etf"})
    assert len(calls) == 3


def test_empty_results_have_short_cooldown_and_do_not_invent_rows(tmp_path, monkeypatch):
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path), _write_lock=threading.Lock())
    calls = []
    monkeypatch.setattr(service.kline_sync, "sync_minute_batch", lambda *a, **k: calls.append(1) or pl.DataFrame())
    args = {"asset_type": "stock", "start": datetime(2026, 11, 4, 9, 30),
            "end": datetime(2026, 11, 4, 15, 5), "batch_size": 200, "rpm": 48, "raw_basis": False}
    assert service.pull(repo, ["a"], **args).is_empty()
    assert service.pull(repo, ["a"], **args).is_empty()
    assert calls == [1]


@pytest.mark.parametrize(("field", "value"), [
    ("close", float("nan")),
    pytest.param("low", 0.0, id="invalid-price-zero-low"),
    pytest.param("open", 9.0, id="invalid-price-open-below-low"),
    pytest.param("close", 11.0, id="invalid-price-close-above-high"),
    ("volume", float("inf")),
    ("volume", True),
    ("symbol", "000002.SZ"),
    ("datetime", datetime(2026, 11, 5, 9, 31)),
    ("datetime", datetime(2026, 11, 4, 9, 31, 1)),
    ("datetime", datetime(2026, 11, 4, 12, 0)),
])
def test_invalid_provider_row_does_not_reach_shared_pull_or_partition(
    tmp_path, monkeypatch, field, value,
):
    symbol = "000001.SZ"
    # UTC-aware timestamps from a custom provider, with zero volume and no amount.
    good = dict(symbol=symbol, datetime=datetime(2026, 11, 4, 1, 30, tzinfo=UTC),
                open=10.0, high=10.0, low=10.0, close=10.0, volume=0.0)
    bad = dict(good, datetime=datetime(2026, 11, 4, 1, 31, tzinfo=UTC))
    bad[field] = value
    if field == "datetime":
        bad[field] = (value - timedelta(hours=8)).replace(tzinfo=UTC)
    frames = [pl.DataFrame([row]) for row in (good, bad)]
    source = SimpleNamespace(
        get_minute=lambda *args, **kwargs: pl.concat(
            [service.kline_sync._normalize_minute(frame) for frame in frames], how="diagonal_relaxed",
        ),
    )
    monkeypatch.setattr(service.kline_sync, "_selected_minute_provider_name", lambda: "fixture")
    monkeypatch.setattr(service.kline_sync, "_resolve_minute_provider", lambda _: (source, False, None))
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path), _write_lock=threading.Lock())
    out = service.pull(
        repo, [symbol], asset_type="stock", start=datetime(2026, 11, 4, 9, 25),
        end=datetime(2026, 11, 4, 15, 5), batch_size=100, rpm=30, raw_basis=False,
    )
    expected = pl.DataFrame([dict(good, datetime=datetime(2026, 11, 4, 9, 30))])
    assert out.equals(expected)
    parts = list(tmp_path.glob("kline_minute/date=*/part.parquet"))
    assert [part.parent.name for part in parts] == ["date=2026-11-04"]
    assert pl.read_parquet(parts[0]).equals(expected)
    single = service.kline_sync._fetch_minute_single(
        symbol, datetime(2026, 11, 4).date(), "stock", capset=CapabilitySet({}), raw_basis=False,
    )
    assert single.equals(expected)
