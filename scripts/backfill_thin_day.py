# -*- coding: utf-8 -*-
"""补齐「瘦分区」(覆盖度不足) 缺失的标的 —— 复用精准修补管线。

背景: 自检的覆盖度检查 (data_integrity._CoverageProbe) 会在某日分区行数远低于邻域
中位数时给出 thin 异常, 并列出「邻域正常分区有、这天没有」的缺失标的。
面板的「自检 → 修补」在绝大多数情况下能直接补上; 但修补管线要求 requested 的每只
标的都要么从数据源拿到当天记录、要么被确认为非交易记录, 只要有一只标的当天在源里
本来就没有 (停牌), 整批就会放弃写入。

这个脚本把缺失清单先和源库对一遍, 只把「源里确实有」的标的交给
repair_integrity_issues: 数据源取数、备份、原子写入、指标重算、依赖刷新、
daily_health 状态清理全部沿用正式修补路径, 停牌的那几只留给下一轮自检。

用法 (backend 目录下, 用 backend 的 .venv):
    .venv/Scripts/python.exe -X utf8 ../scripts/backfill_thin_day.py --day 2026-12-04
    .venv/Scripts/python.exe -X utf8 ../scripts/backfill_thin_day.py --day 2026-12-04 --dry-run
"""
from __future__ import annotations

import argparse
import sys
import time
import uuid
from datetime import date
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND))

import duckdb  # noqa: E402

from app.services import data_integrity as di  # noqa: E402
from app.services.local_import import source_db_path  # noqa: E402
from app.services.repair_daily import repair_integrity_issues  # noqa: E402
from app.tickflow.policy import detect_capabilities  # noqa: E402
from app.tickflow.repository import DataStore, KlineRepository, daily_dirname  # noqa: E402


def _source_symbols(day: date, tries: int = 6) -> set[str]:
    """源库当天有日线的标的 (read_only, 同步循环可能正持有写锁 → 重试)。"""
    db = source_db_path()
    for i in range(tries):
        try:
            con = duckdb.connect(str(db), read_only=True)
            try:
                rows = con.execute(
                    "SELECT DISTINCT symbol FROM kline_daily WHERE trade_date = ?", [day]
                ).fetchall()
            finally:
                con.close()
            return {r[0] for r in rows}
        except duckdb.Error:
            if i == tries - 1:
                raise
            time.sleep(2 * (i + 1))
    return set()


def main() -> int:
    ap = argparse.ArgumentParser(description="补齐瘦分区缺失标的")
    ap.add_argument("--day", required=True, help="YYYY-MM-DD")
    ap.add_argument("--asset", default="stock", choices=["stock", "etf", "index"])
    ap.add_argument("--dry-run", action="store_true", help="只报告能补多少, 不写库")
    args = ap.parse_args()

    day = date.fromisoformat(args.day)
    store = DataStore()
    repo = KlineRepository(store)
    root = Path(store.data_dir)
    table = daily_dirname(args.asset)
    base = root / table
    existing = {date.fromisoformat(p.name[5:]) for p in base.glob("date=*") if p.is_dir()}

    probe = di._CoverageProbe(base, existing)
    issue = probe.check(day, table)
    if issue is None:
        print(f"[thin] {day} {table} 不是瘦分区, 无需回补 (行数 {probe.rows(day)})")
        return 0
    print(f"[thin] {day} {table}: {issue.reason}")

    available = _source_symbols(day)
    keep = tuple(sorted(set(issue.symbols) & available))
    skipped = sorted(set(issue.symbols) - available)
    print(f"[thin] 源库当天 {len(available)} 只, 缺失 {len(issue.symbols)} 只 → "
          f"可补 {len(keep)} 只, 源里没有 {len(skipped)} 只")
    if skipped:
        print(f"[thin] 源里没有 (停牌, 留给下一轮自检): {', '.join(skipped[:10])}"
              + (" ..." if len(skipped) > 10 else ""))
    if args.dry_run or not keep:
        return 0

    issue = di.IntegrityIssue(day=day, table=table, kind="thin", symbols=keep,
                              reason=issue.reason, files=())
    repair_integrity_issues(
        repo, detect_capabilities(), [issue],
        backup_dir=root / "integrity_backups" / uuid.uuid4().hex,
        on_progress=lambda stage, pct, msg, **kw: print(f"  [{pct:3d}%] {msg}", flush=True),
    )
    after = probe.rows(day)
    print(f"[thin] 完成: {day} {table} 现有 {after} 行 (补前 {after - len(keep)} 行)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
