# -*- coding: utf-8 -*-
"""三轮 finding-2 修复：平台 kline_daily 存量指数行迁出 → kline_index_daily。

范围：kline_daily 里 symbol 以 000 开头且后缀 .SH、999 开头 .SH、399 开头 .SZ 的行
（上证/深证指数被旧入库链路写进股票表 → kline_daily_all 视图双身份重复）。

机制（参照 handover/secidx_round2_1115/migrate_secidx.py，可直接回滚）：
  - 只动 parquet 数据文件，不碰 DuckDB 源库，不停 :3018/:3021（平台读 parquet 不持写锁）；
  - 反连接防重：kline_index_daily 同 (symbol,date) 已有行 → 平台行优先保留（在线源），
    本地行只在缺日期时补；同日两源 close 差异 >0.5% 的清单落 diffs CSV 供人工核；
  - 逐分区备份 kline_daily 侧 .bak_399mig_1115（固定后缀，回滚 = 逐分区用 .bak
    覆盖回去并删除 index 侧新增行/新分区）；
  - 四轮 finding-3：index 侧既有分区覆写前同样留字节备份 .bak_399mig_idx_1115
    （固定后缀，已存在则保留最初原件，复跑不覆盖）；
  - 原子替换：.tmp 写盘 + os.replace 短退避重试（平台读句柄瞬时存在时穿过）。

四轮 finding-3 崩溃恢复顺序：⑤ 两步替换先写 index 侧、后写 daily 侧，两步之间崩溃
会出现 (symbol,date) 双身份窗口（指数行同时存在于两侧）。恢复顺序：先复跑本脚本
（幂等靠反连接——平台已有行跳过、缺日期补齐、daily 侧重写剔指数行），仍异常再用
.bak 覆盖回滚。不改此逻辑，仅在此备忘。

manifest（scripts/ 同目录）：
  migrate_399_manifest.csv: partition, moved_rows, skipped_dup, diff_gt_0.5pct
  migrate_399_diffs.csv:    partition, symbol, date, close_platform, close_local, diff_pct
"""
from __future__ import annotations

import os
import shutil
import sys
import time

import duckdb

DATA = os.environ.get("SECIDX_DATA_ROOT", r"D:/developer/apps/tickflow-data")
DAILY = os.path.join(DATA, "kline_daily")
INDEX = os.path.join(DATA, "kline_index_daily")
BACKUP_SUFFIX = ".bak_399mig_1115"
INDEX_BACKUP_SUFFIX = ".bak_399mig_idx_1115"
DIFF_TOL = 0.005
COLS = "symbol, date, open, high, low, close, volume, amount"
LEGACY_SQL = "(symbol LIKE '000%.SH' OR symbol LIKE '999%.SH' OR symbol LIKE '399%.SZ')"

def replace_with_retry(src: str, dst: str, tries: int = 6, delay: float = 0.25) -> None:
    """平台侧读句柄瞬时存在时 os.replace 会 PermissionError，短退避重试穿过。"""
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(delay)

def _schema(con: duckdb.DuckDBPyConnection, path: str) -> list[tuple[str, str]]:
    return [(r[0], r[1]) for r in
            con.execute("DESCRIBE SELECT * FROM read_parquet(?)", [path]).fetchall()]

def main() -> int:
    con = duckdb.connect()
    here = os.path.dirname(os.path.abspath(__file__))
    manifest_path = os.path.join(here, "migrate_399_manifest.csv")
    diffs_path = os.path.join(here, "migrate_399_diffs.csv")
    part_dirs = sorted(
        d for d in os.listdir(DAILY) if d.startswith("date="))
    total_moved = total_dup = total_diff = 0
    touched = 0
    t0 = time.time()
    with open(manifest_path, "w", encoding="utf-8") as fm, \
         open(diffs_path, "w", encoding="utf-8") as fd:
        fm.write("partition,moved_rows,skipped_dup,diff_gt_0.5pct\n")
        fd.write("partition,symbol,date,close_platform,close_local,diff_pct\n")
        for d in part_dirs:
            part = os.path.join(DAILY, d, "part.parquet")
            if not os.path.isfile(part):
                continue
            n_mig = con.execute(
                f"SELECT count(*) FROM read_parquet(?) WHERE {LEGACY_SQL}",
                [part]).fetchone()[0]
            if n_mig == 0:
                continue
            ipart = os.path.join(INDEX, d, "part.parquet")
            has_index = os.path.exists(ipart)
            if has_index:
                # 双侧 schema 必须一致才动手（fail fast，防写坏平台分区）
                if _schema(con, part) != _schema(con, ipart):
                    raise RuntimeError(f"{d}: kline_daily 与 kline_index_daily schema 不一致")
            # ① 备份（固定后缀；已存在则保留最初原件）
            bak = part + BACKUP_SUFFIX
            if not os.path.exists(bak):
                shutil.copy2(part, bak)
            # ② 同日两源 close 差异 >0.5% 清单（平台行优先保留，仅记录供人工核）
            n_diff = 0
            if has_index:
                con.execute("DROP TABLE IF EXISTS _diffs")
                con.execute(
                    "CREATE TABLE _diffs AS "
                    "SELECT s.symbol, s.date, e.close AS close_platform, s.close AS close_local, "
                    "abs(s.close / e.close - 1) AS diff_pct "
                    f"FROM read_parquet(?) s JOIN read_parquet(?) e "
                    "ON e.symbol = s.symbol AND e.date = s.date "
                    f"WHERE {LEGACY_SQL.replace('symbol', 's.symbol')} "
                    "AND s.close > 0 AND e.close > 0 AND abs(s.close / e.close - 1) > ?",
                    [part, ipart, DIFF_TOL])
                diffs = con.execute("SELECT * FROM _diffs ORDER BY symbol").fetchall()
                n_diff = len(diffs)
            else:
                diffs = []
            # ③ 指数侧合并：平台行全保留 + 本地行反连接（NOT EXISTS on symbol,date）补缺
            con.execute("DROP TABLE IF EXISTS _merge")
            if has_index:
                con.execute(
                    "CREATE TABLE _merge AS "
                    f"SELECT {COLS} FROM read_parquet(?) "
                    "UNION ALL "
                    f"SELECT {COLS} FROM read_parquet(?) s "
                    f"WHERE {LEGACY_SQL.replace('symbol', 's.symbol')} "
                    "AND NOT EXISTS (SELECT 1 FROM read_parquet(?) e "
                    "WHERE e.symbol = s.symbol AND e.date = s.date) "
                    "ORDER BY symbol, date", [ipart, part, ipart])
                moved = con.execute(
                    "SELECT count(*) FROM read_parquet(?) s "
                    f"WHERE {LEGACY_SQL.replace('symbol', 's.symbol')} "
                    "AND NOT EXISTS (SELECT 1 FROM read_parquet(?) e "
                    "WHERE e.symbol = s.symbol AND e.date = s.date)",
                    [part, ipart]).fetchone()[0]
            else:
                con.execute(
                    "CREATE TABLE _merge AS "
                    f"SELECT {COLS} FROM read_parquet(?) "
                    f"WHERE {LEGACY_SQL} ORDER BY symbol, date", [part])
                moved = n_mig
            # ④ 股票侧重写：去掉已迁出行
            con.execute("DROP TABLE IF EXISTS _keep")
            con.execute(
                "CREATE TABLE _keep AS SELECT * FROM read_parquet(?) "
                f"WHERE NOT {LEGACY_SQL} ORDER BY symbol, date", [part])
            # ⑤ 原子写回两侧（index 侧可能全新分区，无备份即可回滚=整目录删除）
            os.makedirs(os.path.dirname(ipart), exist_ok=True)
            if has_index:
                # 四轮 finding-3：index 侧覆写前字节备份（固定后缀；已存在则保留最初原件）
                ibak = ipart + INDEX_BACKUP_SUFFIX
                if not os.path.exists(ibak):
                    shutil.copy2(ipart, ibak)
            tmp_i = ipart + ".tmp"
            con.execute("COPY _merge TO ? (FORMAT PARQUET)", [tmp_i])
            replace_with_retry(tmp_i, ipart)
            tmp_d = part + ".tmp"
            con.execute("COPY _keep TO ? (FORMAT PARQUET)", [tmp_d])
            replace_with_retry(tmp_d, part)
            fm.write(f"{d},{moved},{n_mig - moved},{n_diff}\n")
            for sym, day, cp, cl, pct in diffs:
                fd.write(f"{d},{sym},{day},{cp},{cl},{pct:.6f}\n")
            total_moved += moved
            total_dup += n_mig - moved
            total_diff += n_diff
            touched += 1
            if touched % 300 == 0:
                print(f"  ... {touched} 分区 / 迁出 {total_moved} 行 / 跳过重复 {total_dup}"
                      f" / 差异 {total_diff} ({time.time()-t0:.0f}s)", flush=True)
            con.execute("DROP TABLE IF EXISTS _merge")
            con.execute("DROP TABLE IF EXISTS _keep")
            if has_index:
                con.execute("DROP TABLE IF EXISTS _diffs")
    print(f"分区数={touched} 迁出行数={total_moved} 跳过重复(平台已有)={total_dup}"
          f" close差异>0.5%={total_diff} 耗时={time.time()-t0:.0f}s")
    print(f"manifest: {manifest_path}")
    print(f"diffs:    {diffs_path}")
    return 0

if __name__ == "__main__":
    sys.exit(main())
