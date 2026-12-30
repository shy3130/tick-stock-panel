# -*- coding: utf-8 -*-
"""DATA_DIR 迁移: D:/9router → D:/developer/apps/tickflow-data (2026-11-15 用户拍板)。

平台数据整体迁出, 9router 网关文件(auth/db/job_store网关侧/npm/logs等)留守。
同卷 os.rename 原子移动; 迁前逐目录校验存在, 幂等(已迁跳过)。
前置: 停 :3018 后端 + 停 gapfill 写进程。
用法: backend/.venv/Scripts/python.exe -X utf8 scripts/migrate_data_dir_1115.py [--dry]
"""
import os
import shutil
import sys

SRC = "D:/9router"
DST = "D:/developer/apps/tickflow-data"

# 平台数据目录(迁)。未列出的 9router 网关文件一律留守。
MOVE = [
    ".backtest_matrix_cache", ".backtest_matrix_cache_cn", ".staging",
    "adj_factor", "adj_factor_etf", "backtest_results", "data_sources", "depth5",
    "ext_data", "ext_pages", "financials",
    "instruments", "instruments_etf", "instruments_ext", "instruments_index",
    "instruments_index_hk", "instruments_index_us",
    "job_store",
    "kline_daily", "kline_daily_enriched", "kline_daily_enriched_hk",
    "kline_daily_enriched_us", "kline_daily_hk", "kline_daily_us",
    "kline_etf_daily", "kline_etf_enriched", "kline_etf_minute", "kline_ext",
    "kline_index_daily", "kline_index_daily_hk", "kline_index_daily_us",
    "kline_index_enriched", "kline_minute",
    "mainline_history", "pools", "regime_history", "screener_results",
    "strategies", "user_data",
]


def main() -> int:
    dry = "--dry" in sys.argv
    os.makedirs(DST, exist_ok=True)
    moved, skipped = [], []
    for name in MOVE:
        src, dst = os.path.join(SRC, name), os.path.join(DST, name)
        if not os.path.exists(src):
            skipped.append((name, "源不存在"))
            continue
        if os.path.exists(dst):
            skipped.append((name, "目标已存在"))
            continue
        if not dry:
            shutil.move(src, dst)
        moved.append(name)
    print(f"迁移 {len(moved)} 项, 跳过 {len(skipped)} 项{'(DRY)' if dry else ''}")
    for n, why in skipped:
        print(f"  SKIP {n}: {why}")
    if not dry:
        # 迁后校验: 关键目录行数抽查
        import polars as pl
        checks = [
            ("financials/balance_sheet/part.parquet", 20931),
            ("financials/cash_flow/part.parquet", 20941),
            ("financials/shares/part.parquet", 5224),
            ("ext_data/ext_gn_ths/part.parquet", 77988),
        ]
        ok = True
        for rel, expect in checks:
            p = os.path.join(DST, rel)
            n = pl.read_parquet(p).height if os.path.exists(p) else -1
            tag = "OK" if n == expect else "FAIL"
            ok = ok and n == expect
            print(f"  [{tag}] {rel} = {n} (预期 {expect})")
        return 0 if ok else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
