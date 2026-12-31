"""Stock order books must agree with the trading day of the limit candidates."""
from datetime import date, datetime
from types import SimpleNamespace

import polars as pl
import pytest

from app.market_time import CN_TZ
from app.services.depth_service import DepthService

DAY = date(2026, 12, 21)
STAMP = datetime(2026, 12, 21, 10, 0, tzinfo=CN_TZ)
LAST = datetime(2026, 12, 18, 14, 55, tzinfo=CN_TZ)
UP = "600000.SH"
DOWN = "000001.SZ"


def _service(tmp_path):
    svc = DepthService()
    frame = pl.DataFrame({
        "symbol": [UP, DOWN], "signal_limit_up": [True, False], "signal_limit_down": [False, True],
    })
    svc.set_repo(SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path), get_enriched_latest=lambda: (frame, DAY),
    ))
    return svc


def _file(tmp_path):
    return tmp_path / "depth5" / f"date={DAY}" / "part.parquet"


@pytest.mark.parametrize("source_time", [
    {"timestamp": LAST.timestamp() * 1000},
    {"datetime": LAST.replace(tzinfo=None)},
    {"datetime": "2026-12-21T16:01:00Z"},  # already Dec 22 in Beijing
    {"datetime": LAST.isoformat(), "timestamp": STAMP.timestamp() * 1000},
    {"datetime": STAMP.isoformat(), "timestamp": LAST.timestamp() * 1000},
    {"datetime": "invalid"},
    {"timestamp": float("nan")},
    {"timestamp": 1e30},
    {"timestamp": 0},
    {"timestamp": None},
])
def test_bad_book_isolated_before_cache_and_disk(tmp_path, monkeypatch, source_time):
    svc = _service(tmp_path)
    monkeypatch.setattr("app.services.depth_service.time.time", STAMP.timestamp)
    books = {
        UP: {"ask_volumes": [0], "bid_volumes": [10], **source_time},
        DOWN: {"bid_volumes": [0], "ask_volumes": [6.5], "datetime": "2026-12-20T16:15:00Z"},
    }
    monkeypatch.setattr(svc, "_call_depth_batch", lambda symbols: books)
    svc._fetch_and_seal(persist=True)

    assert set(svc.get_sealed_map(DAY, False)) == {DOWN}
    assert svc.get_sealed_map(DAY, True)[DOWN]["sealed"] is True
    row, = pl.read_parquet(_file(tmp_path)).to_dicts()
    assert row["symbol"] == DOWN
    assert row["fetched_at"] == datetime(2026, 12, 21, 0, 15, tzinfo=CN_TZ).timestamp()


def test_stale_poll_does_not_replace_valid_snapshot_or_report_previous_count(tmp_path, monkeypatch):
    svc = _service(tmp_path)
    monkeypatch.setattr(svc, "_has_capability", lambda: True)
    notices = []
    monkeypatch.setattr(svc, "_notify_depth_updated", notices.append)
    book = {"ask_volumes": [10], "bid_volumes": [15], "datetime": STAMP.replace(tzinfo=None)}
    monkeypatch.setattr(svc, "_call_depth_batch", lambda symbols: {UP: book})
    assert svc.run_once()["count"] == 1
    original = _file(tmp_path).read_bytes()
    assert pl.read_parquet(_file(tmp_path))["fetched_at"][0] == STAMP.timestamp()

    book.update(ask_volumes=[0], datetime=LAST)
    result = svc.run_once()
    assert not result["ok"] and result["count"] == 0
    assert notices == [1]
    assert svc.get_sealed_map(DAY, False)[UP]["sealed"] is False
    assert _file(tmp_path).read_bytes() == original


def test_undated_books_only_allowed_on_receipt_day(tmp_path, monkeypatch):
    svc = _service(tmp_path)
    book = {UP: {"ask_volumes": [0], "bid_volumes": [10]}}
    monkeypatch.setattr("app.services.depth_service.time.time", STAMP.timestamp)
    svc._seal_locked(book, [UP], [], LAST.date(), persist=True)
    assert not svc.is_sealed_ready(LAST.date())
    svc._seal_locked(book, [UP], [], DAY, persist=True)
    assert pl.read_parquet(_file(tmp_path))["fetched_at"][0] == STAMP.timestamp()


def test_old_partition_cannot_restore_cross_day_book(tmp_path):
    path = _file(tmp_path)
    path.parent.mkdir(parents=True)
    pl.DataFrame({
        "symbol": [UP, DOWN], "sealed_up": [True, None], "sealed_down": [None, True],
        "ask1_vol": [0, 1], "bid1_vol": [1, 0], "fetched_at": [LAST.timestamp(), STAMP.timestamp()],
    }).write_parquet(path)
    svc = _service(tmp_path)
    assert set(svc.get_sealed_map(DAY, True)) == {DOWN}
    svc._restore_from_parquet(DAY)
    assert set(svc.get_sealed_map(DAY, True)) == {DOWN}
    assert svc.get_sealed_map(DAY, True)[DOWN]["sealed"] is True
    assert pl.read_parquet(path).height == 2


def test_partition_replacement_rechecks_session_date(tmp_path):
    path = _file(tmp_path)
    path.parent.mkdir(parents=True)
    svc = _service(tmp_path)
    frame = pl.DataFrame({
        "symbol": [UP], "sealed_up": [True], "ask1_vol": [0.0], "fetched_at": [LAST.timestamp()],
    })
    frame.write_parquet(path)
    assert not svc.is_sealed_ready(DAY)
    assert not svc.get_sealed_map(DAY, False)

    replacement = path.with_suffix(".new")
    frame.with_columns(pl.lit(STAMP.timestamp()).alias("fetched_at")).write_parquet(replacement)
    replacement.replace(path)
    assert svc.is_sealed_ready(DAY)
    assert svc.get_sealed_map(DAY, False)[UP]["sealed"] is True
