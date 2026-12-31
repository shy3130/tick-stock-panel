# -*- coding: utf-8 -*-
"""补齐「最新分区」缺失的标的 —— 走正式精准修补管线。

为什么需要它: 自检的覆盖度探针 (_CoverageProbe) 用「左右邻域都有的标的」当基准,
最新一个交易日没有右邻域, 探针永远判不出缺谁, 于是当天补多少算多少
(2026-12-31 实测: 平台只有 5290 只, 12-30 是 5577 只, 缺 290 只, 自检却是 clean)。
这里改成用「上一交易日有、当天没有」的差集, 再和源库对一遍:
只把源库当天确实有成交 (volume > 0) 的标的交给 repair_integrity_issues,
停牌/无成交的 (源里 volume=0) 不算缺失, 否则整批会被判「数据源未返回」而放弃写入。

用法 (backend 目录下, 用 backend 的 .venv):
    .venv/Scripts/python.exe -X utf8 ../scripts/backfill_newest_day.py --day 2026-12-31
    .venv/Scripts/python.exe -X utf8 ../scripts/backfill_newest_day.py --day 2026-12-31 --dry-run
"""
from __future__ import annotations

import argparse
import sys
import uuid
from datetime import date
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND))

import duckdb  # noqa: E402
import polars as pl  # noqa: E402

from app.services import data_integrity as di  # noqa: E402
from app.services.local_import import source_db_path  # noqa: E402
from app.services.repair_daily import repair_integrity_issues  # noqa: E402
from app.tickflow.policy import detect_capabilities  # noqa: E402
from app.tickflow.repository import DataStore, KlineRepository, daily_dirname  # noqa: E402


def _partition_symbols(base: Path, day: date) -> set[str]:
    out: set[str] = set()
    for p in sorted((base / f"date={day.isoformat()}").glob("*.parquet")):
        out |= set(pl.read_parquet(p, columns=["symbol"])["symbol"].to_list())
    return out


def _source_traded_symbols(day: date) -> set[str]:
    """源库当天有成交 (volume > 0) 的标的。"""
    con = duckdb.connect(str(source_db_path()), read_only=True)
    try:
        rows = con.execute(
            "SELECT DISTINCT symbol FROM kline_daily WHERE trade_date = ? AND volume > 0",
            [day]).fetchall()
    finally:
        con.close()
    return {r[0] for r in rows}


def main() -> int:
    ap = argparse.ArgumentParser(description="补齐最新分区缺失的标的")
    ap.add_argument("--day", required=True, help="YYYY-MM-DD (应为最新分区)")
    ap.add_argument("--asset", default="stock", choices=["stock", "etf", "index"])
    ap.add_argument("--dry-run", action="store_true", help="只报告能补多少, 不写库")
    args = ap.parse_args()

    day = date.fromisoformat(args.day)
    store = DataStore()
    repo = KlineRepository(store)
    root = Path(store.data_dir)
    table = daily_dirname(args.asset)
    base = root / table
    days = sorted(date.fromisoformat(p.name[5:]) for p in base.glob("date=*") if p.is_dir())
    prev = [d for d in days if d < day]
    if not prev:
        print(f"[newest] {day} 之前没有可用分区, 无法对比")
        return 1
    prev_day = prev[-1]

    have, prevs = _partition_symbols(base, day), _partition_symbols(base, prev_day)
    miss = prevs - have
    available = _source_traded_symbols(day)
    keep = tuple(sorted(miss & available))
    print(f"[newest] {day} 现有 {len(have)} 只 / {prev_day} 有 {len(prevs)} 只 / 缺 {len(miss)} 只 → "
          f"源库当天有成交可补 {len(keep)} 只, 停牌或源里没有 {len(miss - available)} 只", flush=True)
    if not keep or args.dry_run:
        return 0

    issue = di.IntegrityIssue(
        day=day, table=table, kind="thin", symbols=keep,
        reason=f"{day} 覆盖 {len(have)}/{len(prevs)}, 缺 {len(miss)} 只", files=())
    repair_integrity_issues(
        repo, detect_capabilities(), [issue],
        backup_dir=root / "integrity_backups" / uuid.uuid4().hex,
        on_progress=lambda stage, pct, msg, **kw: print(f"  [{pct:3d}%] {stage}: {msg}", flush=True),
    )
    after = _partition_symbols(base, day)
    print(f"[newest] 完成: {day} 现有 {len(after)} 只 (补前 {len(have)} 只, 仍缺 {len(prevs - after)} 只)",
          flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
