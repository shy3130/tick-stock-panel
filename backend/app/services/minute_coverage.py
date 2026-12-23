"""分钟回填的增量计数和按日期核实的覆盖摘要。状态查询只读小文件。"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

import polars as pl

from app.services.fs_utils import atomic_write_text
from app.services.minute_gaps import (
    FULL_DAY_BARS,
    _daily_active_symbols,
    _read_minute_activity,
    daily_dir_for,
    minute_groups,
)

logger = logging.getLogger(__name__)


# 旧版只比较日线代码集合，不能复用其“完整”结论。
_MANIFEST_VERSION = 2


def _manifest(part: Path) -> Path:
    return part.parent / "minute-coverage.json"


def _stamp(path: Path):
    try:
        stat = path.stat()
        return [stat.st_mtime_ns, stat.st_size, stat.st_ino]
    except FileNotFoundError:
        return None


def signature(part: Path) -> list:
    daily = daily_dir_for(part.parent.parent) / part.parent.name / "part.parquet"
    return [_stamp(part), _stamp(daily), _MANIFEST_VERSION]


def inspect_day(
    part: Path, stamp: list, frame: pl.DataFrame | None = None, *,
    checked: tuple[pl.DataFrame, set[str] | None] | None = None,
) -> dict:
    """同时核对有成交的日线和实际收到的分钟，缺日线对照时不能认定完整。"""
    day = part.parent.name.removeprefix("date=")
    if frame is None:
        frame = _read_minute_activity(part, None)
    if checked is None:
        groups = minute_groups(frame, date.fromisoformat(day), FULL_DAY_BARS)
        active = _daily_active_symbols(daily_dir_for(part.parent.parent), day)
    else:
        groups, active = checked
    complete = set(groups.filter(pl.col("covered") == FULL_DAY_BARS)["symbol"])
    symbols = sorted(groups["symbol"].to_list())
    observed = set(groups.filter(~pl.col("zero_activity"))["symbol"])
    unverified = observed - (active or set())
    if (observed | (active or set())) - complete:
        level = "partial"
    elif not active or unverified:
        level = "unknown"
    else:
        level = "full"
    result = dict(date=day, rows=frame.height, symbols=len(symbols), complete_symbols=len(complete),
                  expected_symbols=len(active) if active else None, unverified_symbols=len(unverified), level=level)
    if stamp[0] is not None and stamp == signature(part):
        try:
            atomic_write_text(_manifest(part), json.dumps(dict(stamp=stamp, symbols=symbols, result=result)))
        except OSError:
            logger.warning("无法保存 %s 分钟覆盖摘要", day)
    else:
        result["level"] = "unknown"
    return result


def summary(folder: Path, days: list[str]) -> dict:
    full = []
    rows = partial = checked = 0
    symbols = set()
    for day in days:
        part = folder / f"date={day}" / "part.parquet"
        try:
            saved = json.loads(_manifest(part).read_bytes())
            if saved["stamp"] != signature(part):
                continue
            row = saved["result"]
            if row["date"] != day:
                continue
            symbols.update(saved["symbols"])
            rows += row["rows"]
            checked += 1
            if row["level"] == "full":
                full.append(day)
            elif row["level"] == "partial":
                partial += 1
        except (OSError, KeyError, ValueError, TypeError):
            continue
    return dict(rows=rows, symbols_covered=len(symbols), checked_days=checked,
                full_days=len(full), partial_days=partial, unknown_days=len(days) - len(full) - partial,
                earliest_full=full[0] if full else None, latest_full=full[-1] if full else None)


@dataclass
class MinuteAudit:
    received: int = 0
    rejected: int = 0
    added: int = 0
    updated: int = 0
    symbols: set[str] = field(default_factory=set)
    parts: set[Path] = field(default_factory=set)
    folders: set[Path] = field(default_factory=set)

    def record(self, part: Path, incoming: pl.DataFrame, old: pl.DataFrame | None) -> None:
        self.parts.add(part)
        self.received += incoming.height
        self.symbols.update(incoming["symbol"].unique().to_list())
        keys = ["symbol", "datetime"]
        batch = incoming.unique(subset=keys, keep="last")
        if old is None or old.is_empty():
            self.added += batch.height
            return
        old = old.filter(pl.col("symbol").is_in(batch["symbol"].unique().implode()))
        if old.is_empty():
            self.added += batch.height
            return
        aligned = pl.concat([old, batch], how="diagonal_relaxed")
        before, after = aligned.head(old.height), aligned.slice(old.height)
        before = before.unique(subset=keys, keep="last")
        matched = after.join(before, on=keys, how="semi")
        self.added += after.height - matched.height
        self.updated += matched.join(before, on=after.columns, how="anti", nulls_equal=True).height

    def finish(
        self, universe: list[str], date_range: tuple[date, date] | None,
        on_check: Callable[[int, int], None] | None = None,
    ) -> dict:
        # 在写锁外按交易日核实。区间起点早于日线和分钟历史时，也不能把尾部样本当完整。
        parts = self.parts.copy()
        calendar_unknown = False
        if date_range and self.folders:
            from app.services.etf_calendar import HISTORICAL_CLOSURES
            from app.services.trading_day import announced_weekday_closures

            start, end = date_range
            closed = announced_weekday_closures() | HISTORICAL_CLOSURES
            years = {day.year for day in closed}
            calendar_unknown = any(year not in years for year in range(start.year, end.year + 1))
            for folder in self.folders:
                for daily in daily_dir_for(folder).glob("date=*/part.parquet"):
                    if str(start) <= daily.parent.name[5:] <= str(end):
                        parts.add(folder / daily.parent.name / "part.parquet")
                for year in sorted(years.intersection(range(start.year, end.year + 1))):
                    first, last = max(start, date(year, 1, 1)), min(end, date(year, 12, 31))
                    for offset in range((last - first).days + 1):
                        day = first + timedelta(days=offset)
                        if day.weekday() < 5 and day not in closed:
                            parts.add(folder / f"date={day}" / "part.parquet")
        days = []
        for index, part in enumerate(sorted(parts), 1):
            if on_check:
                on_check(index, len(parts))
            day = part.parent.name[5:]
            try:
                stamp = signature(part)
                row = inspect_day(part, stamp) if stamp[0] else dict(date=day, level="missing", rows=0)
            except (OSError, ValueError, pl.exceptions.PolarsError):
                logger.warning("无法核对 %s 的分钟覆盖", day)
                row = dict(date=day, level="unknown")
            days.append(dict(asset_type="stock" if part.parent.parent.name == "kline_minute" else "etf", **row))
        returned = len(self.symbols.intersection(universe))
        partial = self.rejected > 0 or calendar_unknown or returned < len(universe) or not days or any(d["level"] != "full" for d in days)
        return dict(
            minute_rows=self.added + self.updated, minute_received=self.received, minute_added=self.added,
            minute_source_rows=self.received + self.rejected, minute_rejected=self.rejected,
            minute_updated=self.updated, minute_skipped=self.received - self.added - self.updated,
            symbols_covered=returned, symbols_missing=len(universe) - returned, minute_requested=len(universe),
            distinct_days=len({d["date"] for d in days if d.get("rows")}),
            coverage_by_day=days, coverage_status="partial" if partial else "full",
        )
