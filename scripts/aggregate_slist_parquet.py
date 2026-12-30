# -*- coding: utf-8 -*-
"""slist_rows.jsonl → ext_data part.parquet 聚合(快照读侧)。

覆盖式重写: 备份 part.parquet.bak_agg_1115, 按 (symbol,code) 去重,
列名对齐既有 schema(gn=所属概念 / hy=所属同花顺行业)。
用法: backend/.venv/Scripts/python.exe -X utf8 scripts/aggregate_slist_parquet.py
"""
import json
import os
import shutil
import sys

import polars as pl

BASE = "D:/developer/apps/tickflow-data/ext_data"
TAGS = {
    "ext_gn_ths": ("所属概念", ".bak_agg_1115"),
    "ext_hy_ths": ("所属同花顺行业", ".bak_agg_1115"),
}


def main() -> int:
    ok_all = True
    for tag, (col, bak_suffix) in TAGS.items():
        d = f"{BASE}/{tag}"
        src = f"{d}/slist_rows.jsonl"
        dst = f"{d}/part.parquet"
        rows = {}
        with open(src, encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                r = json.loads(line)
                key = (r["symbol"], r["code"])
                rows[key] = {
                    "symbol": r["symbol"], "code": r["code"],
                    "股票代码": r["股票代码"], "股票简称": r["股票简称"],
                    col: r["所属"],
                }
        df = pl.DataFrame(list(rows.values())).sort("symbol")
        n_sym = df["symbol"].n_unique()
        bak = dst + bak_suffix
        if not os.path.exists(bak):
            shutil.copy2(dst, bak)
        tmp = dst + ".tmp"
        df.write_parquet(tmp)
        os.replace(tmp, dst)
        old = pl.read_parquet(bak).height
        print(f"{tag}: {df.height} 行 / {n_sym} 票 (旧 {old} 行, 备份在 {bak})")
        if n_sym < 5000:
            print(f"  WARN: 票数 {n_sym} < 5000, 存在缺口(预期 668 张失败票未入)")
        ok_all = ok_all and df.height > 0
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
