"""ETF 回测专用五档分区。自动数据与手工分区隔离，按证券和时间去重。"""

from __future__ import annotations

import logging
import math
from collections import defaultdict
from datetime import datetime, time
from decimal import Decimal
from threading import Lock

import polars as pl
from tivelo_market_cn.etf_rules import is_etf_symbol, tick_price

from app.market_time import CN_TZ
from app.services.etf_access import EtfDataError
from app.services.fs_utils import atomic_write_parquet

_publish = Lock()
log = logging.getLogger(__name__)
SLOTS = frozenset([565, *range(570, 691), *range(780, 897)])


def local_time(stamp):
    if not isinstance(stamp, datetime):
        stamp = datetime.fromisoformat(str(stamp))
    return stamp.astimezone(CN_TZ).replace(tzinfo=None) if stamp.tzinfo else stamp


def slot(stamp):
    minute = stamp.hour * 60 + stamp.minute
    return minute + int(bool(stamp.second or stamp.microsecond))


def in_session(stamp):
    # 集合竞价虚拟盘口不能用于开盘排队。09:25 后的秒级行情只对下一分钟可见。
    minute = slot(stamp)
    return (stamp.hour == 9 and stamp.minute >= 25 and minute < 570) or (
        minute in SLOTS and minute != 565
    )


def valid_levels(row):
    bids, asks = levels(row, "bid"), levels(row, "ask")
    return bool(bids or asks) and not (bids and asks and max(bids) >= min(asks))


def levels(row, side):
    levels = {}
    for k in range(1, 6):
        px = row.get(f"{side}{k}")
        vol = row.get(f"{side}_volume{k}")
        if not px and not vol:
            continue
        if not all(isinstance(v, (float, int)) and math.isfinite(v) and v > 0 for v in (px, vol)):
            raise EtfDataError(f"etf_depth5 {side}{k} 的价格或手数无效")
        if px != tick_price(px) or px in levels:
            raise EtfDataError("etf_depth5 价格须为千分位且不能重复")
        units = Decimal(str(vol)) * 100
        if units != units.to_integral_value():
            raise EtfDataError("etf_depth5 档位数量不足整份")
        levels[px] = int(units)
    if list(levels) != sorted(levels, reverse=side == "bid"):
        raise EtfDataError("etf_depth5 档位顺序错误")
    return levels


def path_for(root, day, auto):
    folder = "etf_depth5_auto" if auto else "etf_depth5"
    return root / "ext_data" / folder / "timeseries" / f"date={day}" / "part.parquet"


def read_books(root, day, symbols, evidence=None):
    result = {}
    for auto in (True, False):
        path = path_for(root, day, auto)
        if not path.is_file():
            continue
        scan = pl.scan_parquet(path, glob=False)
        if not {"symbol", "datetime"}.issubset(scan.collect_schema().names()):
            log.warning("%s 五档分区缺少代码或时间，已跳过", day)
            continue
        frame = scan.filter(pl.col("symbol").is_in(sorted(symbols))).collect()
        if evidence is not None:
            evidence.record_frame(f"{path.parents[2].name}/{day}", frame)
        batch = {}
        invalid = 0
        for row in frame.iter_rows(named=True):
            try:
                stamp = local_time(row.get("datetime"))
                if stamp.date() != day or not in_session(stamp) or not valid_levels(row):
                    invalid += 1
                    continue
            except (ValueError, TypeError, ArithmeticError):
                invalid += 1
                continue
            # 信号是 HH:MM:00，秒级快照只对之后的分钟可见。
            key = row["symbol"], slot(stamp)
            if key in batch:
                previous = batch[key][0]
                if previous == stamp:
                    raise EtfDataError(f"{key} 五档快照重复")
                if previous > stamp:
                    continue
            batch[key] = (stamp, row)
        if invalid:
            log.warning("%s 跳过 %d 条无效五档，保留其他来源的有效快照", day, invalid)
        result.update(batch)  # 对相同决策分钟，用户的手工数据优先。
    return result


def normalize(rows, *, symbols=None, day=None, now=None, live=False):
    groups = defaultdict(dict)
    skipped = 0
    for row in rows:
        symbol = row.get("symbol")
        stamp = local_time(row.get("datetime"))
        if (
            not isinstance(symbol, str)
            or not is_etf_symbol(symbol)
            or (symbols is not None and symbol not in symbols)
        ):
            raise EtfDataError("ETF 五档标的错误，请核对证券代码和市场")
        if day and stamp.date() != day:
            raise EtfDataError("ETF 五档日期与请求不符")
        if now:
            age = (local_time(now) - stamp).total_seconds()
            if age < (-30 if live else 0) or (live and age >= 60):
                raise EtfDataError(f"{symbol} 盘口时间过期或晚于当前时间")
        if stamp.weekday() >= 5 or not in_session(stamp):
            skipped += 1
            continue
        # 每个回测分钟仅需最后一笔有效盘口。逐日流式归并，避免保留全市场逐笔数据。
        item = dict(symbol=symbol, datetime=stamp)
        for side in ("bid", "ask"):
            for i in range(1, 6):
                for key in (f"{side}{i}", f"{side}_volume{i}"):
                    if key not in row:
                        raise EtfDataError(f"五档缺少 {key}，不接受分钟线或收盘封单")
                    item[key] = float(row[key] or 0)
        if not valid_levels(item):
            skipped += 1
            continue
        entries = groups[stamp.date()]
        key = symbol, slot(stamp)
        if existing := entries.get(key):
            if existing["datetime"] == stamp and existing != item:
                raise EtfDataError(f"{symbol} 同一时刻存在冲突盘口")
            if existing["datetime"] >= stamp:
                continue
        entries[key] = item
    return groups, skipped


def publish(root, groups, source):
    """仅新增实际快照，不修改同一证券、同一时刻的已有数据。"""
    added = 0
    for day, entries in sorted(groups.items()):
        path = path_for(root, day, True)
        data = pl.DataFrame(list(entries.values())).with_columns(
            pl.lit(source).alias("source"),
            pl.Series("slot", [m for _, m in entries], dtype=pl.Int32),
        )
        with _publish:
            if path.exists():
                old = pl.read_parquet(path)
                if "slot" not in old.columns:
                    old = old.with_columns(
                        pl.Series("slot", [slot(t) for t in old["datetime"]], dtype=pl.Int32)
                    )
                # 旧版本可能已把 09:24 的虚拟盘口记在 09:25。保留原始行，
                # 但不能让它占住真正的 09:25 快照名额。
                existing = old.select("symbol", "slot", "datetime").filter(
                    (pl.col("slot") != 565) | (pl.col("datetime").dt.time() >= time(9, 25))
                )
                new = data.join(existing, on=["symbol", "slot"], how="anti")
                if new.is_empty():
                    continue
                data = pl.concat([old, new], how="vertical_relaxed")
                n = len(new)
            else:
                n = len(data)
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_parquet(data.sort(["symbol", "datetime"]), path)
            added += n
    return added


def coverage(root, day, symbols):
    slots = defaultdict(set)
    for s, m in read_books(root, day, symbols):
        # 09:25–09:29 中第一笔有效快照覆盖一个隔夜委托时点。
        slots[s].add(565 if 565 <= m < 570 else m)
    return {s: len(slots[s] & SLOTS) for s in symbols}
