"""ETF 历史前复权核对。只修派生日线，绝不从价格跳空推断除权事件。"""
from __future__ import annotations

import logging
from datetime import date
from decimal import InvalidOperation
from pathlib import Path

import polars as pl

from app.indicators.pipeline import _apply_adj_factor
from app.parquet import (
    DAILY_STORAGE_SCHEMA,
    parquet_glob,
    partition_parquet_files,
    scan_daily_parquet,
    scan_enriched_parquet,
)
from app.repository import KlineRepository
from app.services import etf_distributions, kline_sync

logger = logging.getLogger(__name__)
_KEYS = ["symbol", "date"]
_PRICES = ["open", "high", "low", "close"]


def load_factors(root: Path) -> pl.DataFrame:
    path = root / "adj_factor_etf" / "all.parquet"
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("ETF 因子路径不能是符号链接")
    if not path.exists():
        return pl.DataFrame()
    # 文件损坏不能降级为空表，否则下次重建会把已复权的历史覆盖为原价。
    frame = pl.read_parquet(path, glob=False).with_columns(
        pl.col("trade_date").cast(pl.Date), pl.col("ex_factor").cast(pl.Float64),
    )
    if not frame.is_empty():
        valid = pl.col("ex_factor").is_finite() & (pl.col("ex_factor") > 0) & pl.col("trade_date").is_not_null()
        if not frame.select(valid.fill_null(False).all()).item():
            raise ValueError("ETF 除权因子文件含无效数据，已停止改写历史")
    return frame


def _parts(repo: KlineRepository, table: str) -> list[Path]:
    folder = repo.store.data_dir / table
    repo._validate_repair_path(folder)
    parts = partition_parquet_files(folder, "date=*/*.parquet")
    for path in parts:
        repo._validate_repair_path(path)
    return parts


def has_history(repo: KlineRepository) -> bool:
    root = repo.store.data_dir
    if any(any((root / name).glob("date=*")) for name in ("kline_etf_daily", "kline_etf_enriched")):
        return True
    if not any(any((root / name).glob("date=*")) for name in ("kline_index_daily", "kline_index_enriched")):
        return False
    return bool(repo.get_etf_symbol_set())


def local_symbols(repo: KlineRepository) -> list[str]:
    """按实际落盘标的修复，不依赖自动拉取开关，也不遗漏已从维表移除的旧标的。"""
    if not has_history(repo):
        return []
    codes: set[str] = set()
    for table in ("kline_etf_daily", "kline_etf_enriched"):
        files = _parts(repo, table)
        if files:
            codes.update(scan_daily_parquet(files, glob=False).select("symbol").unique().collect()["symbol"].drop_nulls())
    # 早期版本共用指数目录。只采用维表明确标为 ETF 的代码。
    legacy = repo.get_etf_symbol_set() - codes
    if legacy:
        for table in ("kline_index_daily", "kline_index_enriched"):
            if files := _parts(repo, table):
                codes.update(scan_daily_parquet(files, glob=False).filter(pl.col("symbol").is_in(sorted(legacy)))
                             .select("symbol").unique().collect()["symbol"].drop_nulls())
    return sorted(codes)


def supplement_local(
    repo: KlineRepository, symbols: list[str], until: date, raw: pl.DataFrame | None = None,
) -> tuple[int, list[str]]:
    """用有确切日期的本地事件补漏。现金分红必须有登记日原始收盘，线上同日因子优先。"""
    root = repo.store.data_dir
    events: dict[tuple[str, date], dict] = {}
    for symbol in symbols:
        try:
            rows = list(etf_distributions.local_price_events(root, symbol, until))
        except (OSError, ValueError, KeyError, TypeError, InvalidOperation):
            logger.warning("%s 本地 ETF 权益记录不可用，跳过公告补充", symbol)
            continue
        for row in rows:
            event = events.setdefault((symbol, row["ex_date"]), {})
            if row.get("dividend"):
                event.update(dividend=row["dividend"], record_date=row["record_date"])
            elif row.get("quantity_ratio"):
                event["quantity_ratio"] = row["quantity_ratio"]
    if not events:
        return 0, []
    closes = {}
    for day in {row["record_date"] for row in events.values() if row.get("dividend")}:
        path = root / "kline_etf_daily" / f"date={day}" / "part.parquet"
        repo._validate_repair_path(path)
        if path.is_file():
            frame = pl.read_parquet(path, columns=["symbol", "close"], glob=False)
            closes.update({(s, day): c for s, c in frame.iter_rows()})
        if raw is not None:
            closes.update({(s, day): c for s, c in raw.filter(pl.col("date") == day).select("symbol", "close").iter_rows()})
    factors = []
    for (symbol, day), row in events.items():
        ratio = float(row.get("quantity_ratio") or 1)
        cash = float(row.get("dividend") or 0)
        if cash:
            prev = closes.get((symbol, row["record_date"]))
            if not prev or not 0 < cash < prev or row["record_date"] >= day:
                continue
            ratio *= prev / (prev - cash)
        if ratio != 1:
            factors.append({"symbol": symbol, "trade_date": day, "ex_factor": ratio})
    if not factors:
        return 0, []
    return kline_sync._merge_adj_factor_store(
        root / "adj_factor_etf" / "all.parquet", pl.DataFrame(factors), missing_only=True,
    )


def retain_adjusted_prices(root: Path, frame: pl.DataFrame, factors: pl.DataFrame) -> pl.DataFrame:
    """老版本按需补齐只存价格。缺该标的因子时，保留同根 K 线已有的复权比例。"""
    if frame.is_empty():
        return frame
    missing = set(frame["symbol"])
    if not factors.is_empty():
        missing.difference_update(factors["symbol"])
    folder = root / "kline_etf_enriched"
    if not missing or not any(folder.glob("date=*/[!.]*.parquet")):
        return frame
    prior = (
        scan_enriched_parquet(parquet_glob(folder))
        .filter(
            pl.col("symbol").is_in(sorted(missing)),
            pl.col("raw_close").is_finite(), pl.col("close").is_finite(),
            pl.col("raw_close") > 0, pl.col("close") > 0,
            (pl.col("close") - pl.col("raw_close")).abs() > 1e-9,
        )
        .select(*_KEYS, (pl.col("close") / pl.col("raw_close")).alias("_prior_ratio"))
        .collect()
    )
    if prior.is_empty():
        return frame
    return (
        frame.join(prior, on=_KEYS, how="left", validate="m:1", maintain_order="left")
        .with_columns([pl.col(c) * pl.col("_prior_ratio").fill_null(1.0) for c in _PRICES])
        .drop("_prior_ratio")
    )


def _original_bars(raw: pl.DataFrame, old: pl.DataFrame) -> pl.DataFrame:
    # 旧分区可能只余图表行。有可靠原价时才能反算开盘价，不能二次复权。
    if old.is_empty():
        return raw
    missing = old.join(raw.select(_KEYS), on=_KEYS, how="anti")
    if missing.is_empty():
        return raw
    scale = pl.col("raw_close") / pl.col("close")
    usable = missing.filter(
        (pl.col("raw_close") > 0) & (pl.col("close") > 0)
        & pl.all_horizontal([
            (pl.col("raw_" + c).is_null() & (scale == 1))
            | ((pl.col(c) * scale - pl.col("raw_" + c)).abs() < 1e-8)
            for c in ("high", "low")
        ])
    )
    if usable.height != missing.height:
        logger.warning("ETF 复权: %d 条旧日线缺少可靠原价，已保留原记录", missing.height - usable.height)
    restored = usable.with_columns([pl.col(c) * scale for c in _PRICES]).select(list(DAILY_STORAGE_SCHEMA))
    return pl.concat([raw, restored], how="diagonal_relaxed")


def reconcile(repo: KlineRepository, symbols: list[str], on_batch_done=None) -> list[str]:
    """从原始价重建应有的前复权价格，仅发布不一致的行。中断后重跑仍能发现差异。"""
    factors = load_factors(repo.store.data_dir)
    if factors.is_empty():
        return []
    selected = sorted(set(symbols).intersection(factors["symbol"]))
    if not selected:
        return []
    files = repo.daily_repair_files("etf")
    published = _parts(repo, "kline_etf_enriched")
    legacy = _parts(repo, "kline_index_daily")
    legacy_enriched = _parts(repo, "kline_index_enriched")
    repaired: set[str] = set()
    batch_size = 200
    try:
        for start in range(0, len(selected), batch_size):
            batch = selected[start:start + batch_size]
            keep = pl.col("symbol").is_in(batch)
            raw = (scan_daily_parquet(files, glob=False).filter(keep).collect()
                   if files else pl.DataFrame(schema=DAILY_STORAGE_SCHEMA))
            if legacy:
                earlier = scan_daily_parquet(legacy, glob=False).filter(keep).collect()
                raw = pl.concat([raw, earlier.join(raw.select(_KEYS), on=_KEYS, how="anti")])
            old = (scan_enriched_parquet(published, glob=False).filter(keep).collect()
                   if published else pl.DataFrame())
            raw = _original_bars(raw, old)
            if legacy_enriched:
                earlier = scan_enriched_parquet(legacy_enriched, glob=False).filter(keep).collect()
                raw = _original_bars(raw, earlier)
            if not raw.is_empty():
                valid = raw.filter(
                    pl.col("date").is_not_null(),
                    pl.all_horizontal([pl.col(c).is_finite() & (pl.col(c) > 0) for c in _PRICES]),
                )
                source = valid.with_columns([pl.col(c).alias("raw_" + c) for c in ("close", "high", "low")])
                expected = _apply_adj_factor(source, factors.filter(keep))
                if not old.is_empty():
                    check = [*_PRICES, "raw_close", "raw_high", "raw_low"]
                    compare = expected.join(old.select(_KEYS + check), on=_KEYS, how="left", suffix="_old")
                    differs = pl.any_horizontal([
                        (pl.col(c) - pl.col(c + "_old")).abs().gt(1e-9).fill_null(True) for c in check
                    ])
                    expected = compare.filter(differs).select(expected.columns)
                if not expected.is_empty():
                    for day in expected["date"].unique():
                        dest = repo.store.data_dir / "kline_etf_enriched" / f"date={day}" / "part.parquet"
                        repo._validate_repair_path(dest)
                    repaired.update(expected["symbol"])
                    repo.append_etf_enriched(expected)
            if on_batch_done:
                on_batch_done(start // batch_size + 1, (len(selected) + batch_size - 1) // batch_size)
    finally:
        if repaired:
            from app.services.screener import ScreenerService

            repo.invalidate_enriched_asset("etf")
            repo.refresh_index_views(etf_only=True)
            ScreenerService.clear_history_cache(asset_type="etf")
    return sorted(repaired)
