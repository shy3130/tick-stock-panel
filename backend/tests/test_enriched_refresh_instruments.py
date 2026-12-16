"""懒加载重建 enriched 历史缓存时必须先加载 instruments。

扩展数据手动拉取后 API 层调用 repo.clear_cache(), 它会把 instruments 缓存一并
清掉; 随后策略请求触发的 _refresh_enriched 不经 refresh_cache, 若直接拿空表去算
历史, 历史帧就缺 limit_up_price / consecutive_limit_ups / turnover_rate 等涨跌停
相关列: 引用它们的策略在选股页报缺列, 声明 REQUIRED_FEATURES 的策略静默返回空。
"""
from __future__ import annotations

from datetime import date, timedelta

import polars as pl

from app.parquet import ENRICHED_STORAGE_SCHEMA
from app.tickflow.repository import DataStore, KlineRepository


def _trading_days(n: int) -> list[date]:
    days: list[date] = []
    d = date(2026, 9, 1)
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


def _bars(symbol: str, days: list[date], **stored: list) -> pl.DataFrame:
    close = [round(10 + i * 0.05, 2) for i in range(len(days))]
    raw = pl.DataFrame({
        **stored,
        "symbol": [symbol] * len(days),
        "date": days,
        "open": close,
        "high": close,
        "low": close,
        "close": close,
        "volume": [1000.0] * len(days),
        "amount": [c * 1000 for c in close],
        "raw_close": close,
        "raw_high": close,
        "raw_low": close,
    })
    return raw.select(
        [pl.col(name).cast(dtype).alias(name) if name in raw.columns
         else pl.lit(None).cast(dtype).alias(name)
         for name, dtype in ENRICHED_STORAGE_SCHEMA.items()]
    )


def _write_store(tmp_path, *, with_instruments: bool, stored: dict | None = None) -> date:
    days = _trading_days(40)
    bars = pl.concat([_bars("600000.SH", days, **(stored or {})), _bars("000001.SZ", days)])
    for day in days:
        part = tmp_path / "kline_daily_enriched" / f"date={day.isoformat()}" / "part.parquet"
        part.parent.mkdir(parents=True)
        bars.filter(pl.col("date") == day).write_parquet(part)
    if with_instruments:
        inst_dir = tmp_path / "instruments"
        inst_dir.mkdir()
        pl.DataFrame({
            "symbol": ["600000.SH", "000001.SZ"],
            "name": ["浦发银行", "平安银行"],
            "float_shares": [29_352_080_397.0, 19_405_918_198.0],
            "limit_up": [10.0, 10.0],
            "limit_down": [10.0, 10.0],
            "listing_date": ["19991110", "19910403"],
        }).write_parquet(inst_dir / "instruments.parquet")
    return days[-1]


def _refresh_after_clear_cache(repo: KlineRepository, latest: date, monkeypatch) -> None:
    """复现手动拉取后的状态: 全部内存缓存已清, 由策略请求走懒加载重建。"""
    repo.clear_cache()
    assert repo._instruments_cache is None
    # 与本用例无关的重依赖: 最新日走 DuckDB、盘口递推基准, 这里直接给定/跳过
    monkeypatch.setattr(repo, "_latest_enriched_date_duckdb", lambda: latest)
    monkeypatch.setattr(repo, "_build_live_agg", lambda *_a, **_k: None)
    assert repo._refresh_enriched() is False


def test_lazy_enriched_refresh_loads_instruments_after_clear_cache(tmp_path, monkeypatch):
    latest = _write_store(tmp_path, with_instruments=True)
    repo = KlineRepository(DataStore(tmp_path))

    _refresh_after_clear_cache(repo, latest, monkeypatch)

    history = repo._enriched_history_cache
    assert history is not None
    missing = {"limit_up_price", "limit_down_price", "consecutive_limit_ups", "turnover_rate", "name"} - set(
        history.columns
    )
    assert not missing, f"历史帧缺列: {sorted(missing)}"
    # 首个交易日无昨收基准, 判定价按契约为 null; 其余交易日必须全部可算
    priced = history.filter(pl.col("date") > history["date"].min())
    assert priced["limit_up_price"].null_count() == 0
    assert repo._instruments_cache is not None


def test_lazy_enriched_refresh_without_instruments_still_builds_history(tmp_path, monkeypatch):
    """没有 instruments 数据时保持原降级: 历史照常建成, 只是不含涨跌停相关列。"""
    latest = _write_store(tmp_path, with_instruments=False)
    repo = KlineRepository(DataStore(tmp_path))

    _refresh_after_clear_cache(repo, latest, monkeypatch)

    history = repo._enriched_history_cache
    assert history is not None
    assert history["date"].max() == latest
    assert "limit_up_price" not in history.columns


def test_refresh_without_instruments_keeps_stored_turnover_and_boards(tmp_path, monkeypatch):
    """#622: 无 instruments 无从重算时, 已落盘的换手率/连板列必须随行透传。"""
    n = 40
    stored = {
        "turnover_rate": [1.5 + i * 0.01 for i in range(n)],
        "consecutive_limit_ups": [0] * (n - 2) + [1, 2],
        "consecutive_limit_downs": [0] * n,
    }
    latest = _write_store(tmp_path, with_instruments=False, stored=stored)
    repo = KlineRepository(DataStore(tmp_path))

    _refresh_after_clear_cache(repo, latest, monkeypatch)

    row = repo._enriched_history_cache.filter(
        (pl.col("symbol") == "600000.SH") & (pl.col("date") == latest)
    ).row(0, named=True)
    assert row["turnover_rate"] == stored["turnover_rate"][-1]
    assert row["consecutive_limit_ups"] == 2
    assert row["consecutive_limit_downs"] == 0


def test_refresh_keeps_history_stored_cols_when_latest_partition_lacks_them(tmp_path, monkeypatch):
    """#622: 最新日分区本身缺少换手/连板列时, 不得连带丢掉历史分区里已落盘的列。"""
    n = 40
    stored = {
        "turnover_rate": [2.0 + i * 0.01 for i in range(n)],
        "consecutive_limit_ups": [0] * (n - 3) + [1, 2, 0],
        "consecutive_limit_downs": [0] * n,
    }
    latest = _write_store(tmp_path, with_instruments=False, stored=stored)
    latest_part = tmp_path / "kline_daily_enriched" / f"date={latest.isoformat()}" / "part.parquet"
    pl.read_parquet(latest_part).drop(
        ["turnover_rate", "consecutive_limit_ups", "consecutive_limit_downs"]
    ).write_parquet(latest_part)

    repo = KlineRepository(DataStore(tmp_path))
    _refresh_after_clear_cache(repo, latest, monkeypatch)

    prev_day = _trading_days(n)[-2]
    row = repo._enriched_history_cache.filter(
        (pl.col("symbol") == "600000.SH") & (pl.col("date") == prev_day)
    ).row(0, named=True)
    assert row["turnover_rate"] == stored["turnover_rate"][-2]
    assert row["consecutive_limit_ups"] == 2
    assert row["consecutive_limit_downs"] == 0
