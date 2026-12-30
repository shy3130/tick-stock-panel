# -*- coding: utf-8 -*-
"""平台 kline_index_daily 88 段 11-04~13 缺口回补(红队二轮 finding-1)。

增量水位(>11-13)导致该缺口永久无法自愈 → 一次性直灌:
源库 local.duckdb(read_only) 88 段 trade_date>=2026-11-04 → 平台指数分区,
逐分区备份 .bak_gapfill_1115, 反连接防重, 原子替换。
用法: D:/hermes/venv019/Scripts/python.exe -X utf8 scripts/backfill_secidx_gap.py
"""
import datetime as dt
import os
import shutil
import sys

import duckdb

SRC = "D:/developer/apps/tickflow-stock-panel/local_datasource/data/local.duckdb"
INDEX = "D:/developer/apps/tickflow-data/kline_index_daily"
BACKUP_SUFFIX = ".bak_gapfill_1115"
START = dt.date(2026, 11, 4)


def replace_with_retry(src: str, dst: str, tries: int = 6, delay: float = 0.25) -> None:
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except OSError:
            import time
            time.sleep(delay * (i + 1))
    raise OSError(f"replace 失败: {dst}")


IDX_PATTERNS = ["880%", "881%", "000%.SH", "399%.SZ", "999%.SH"]  # 红队三轮 Major-2: 000/399/999 同型缺口一并补


def idx_where() -> str:
    conds = ["symbol LIKE '880%'", "symbol LIKE '881%'",
             "symbol LIKE '000%.SH'", "symbol LIKE '399%.SZ'", "symbol LIKE '999%.SH'"]
    return "(" + " OR ".join(conds) + ")"


def main() -> int:
    con = duckdb.connect()
    con.execute(f"attach '{SRC}' as src (read_only)")
    W = idx_where()
    days = [r[0] for r in con.execute(
        f"SELECT DISTINCT trade_date FROM src.kline_daily "
        f"WHERE {W} AND trade_date >= ? ORDER BY 1", [START]).fetchall()]
    print(f"待回补分区: {len(days)} 个 {days[0]}~{days[-1]}")
    total = 0
    for day in days:
        d = f"date={day.isoformat()}"
        ipart = os.path.join(INDEX, d, "part.parquet")
        os.makedirs(os.path.dirname(ipart), exist_ok=True)
        if not os.path.exists(ipart):
            # 新分区: 直接灌
            con.execute("DROP TABLE IF EXISTS _new")
            con.execute(
                "CREATE TABLE _new AS SELECT symbol, trade_date AS date, open, high, low, close, volume, amount "
                f"FROM src.kline_daily WHERE {W} AND trade_date = ? "
                "AND close > 0 ORDER BY symbol", [day])
        else:
            bak = ipart + BACKUP_SUFFIX
            if not os.path.exists(bak):
                shutil.copy2(ipart, bak)
            con.execute("DROP TABLE IF EXISTS _new")
            con.execute(
                "CREATE TABLE _new AS "
                "SELECT symbol, trade_date AS date, open, high, low, close, volume, amount "
                f"FROM src.kline_daily s WHERE {W.replace('symbol', 's.symbol')} AND s.trade_date = ? "
                "AND s.close > 0 AND NOT EXISTS (SELECT 1 FROM read_parquet(?) e WHERE e.symbol = s.symbol AND e.date = s.trade_date) "
                "ORDER BY s.symbol", [day, ipart])
        n = con.execute("SELECT count(*) FROM _new").fetchone()[0]
        if n:
            tmp = ipart + ".tmp"
            con.execute("COPY _new TO ? (FORMAT PARQUET)", [tmp])
            replace_with_retry(tmp, ipart)
        total += n
        print(f"  {d}: +{n} 行")
    print(f"回补完成: 共 {total} 行")
    # 验收
    ki = con.execute(
        f"SELECT count(*), count(distinct symbol), max(date), "
        f"sum(CASE WHEN close <= 0 THEN 1 ELSE 0 END) FROM read_parquet('D:/developer/apps/tickflow-data/kline_index_daily/*/part.parquet') "
        f"WHERE {idx_where()}").fetchone()
    print(f"验收: 平台指数段行={ki[0]} 票={ki[1]} max={ki[2]} 负价={ki[3]}")
    ok = con.execute(
        "SELECT count(*) FROM read_parquet('D:/developer/apps/tickflow-data/kline_index_daily/*/part.parquet') p "
        "JOIN src.kline_daily s ON s.symbol = p.symbol AND s.trade_date = p.date "
        f"WHERE {idx_where().replace('symbol', 'p.symbol')} AND p.date >= ? AND abs(p.close - s.close) > 0.005", [START]).fetchone()[0]
    print(f"对源库逐行差值>0.005 的行数: {ok} (预期 0)")
    return 0 if ki[2] >= dt.date(2026, 11, 13) and ki[3] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
