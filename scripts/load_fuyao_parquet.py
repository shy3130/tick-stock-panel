"""fuyao Parquet dump -> 龙行本地 DuckDB 离线库。

把 fuyao 全量日K 灌入 local_datasource/data/local.duckdb，
作为 tdx_down / vipdoc 的第三校验源。

设计：
  - kline_daily 新增 source='fuyao' 行，三源并存
  - 幂等：重跑先删旧 source 再写
  - 复权因子不灌（fuyao 返回事件流，与 DuckDB 的"乘数"语义不同）

用法:
  C:/Python314/python.exe scripts/load_fuyao_parquet.py \
      --parquet <path>  --db <duckdb path>  --source fuyao
"""
import argparse
import datetime as dt
import sys

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

KLINE_COLS = [
    ("symbol", "VARCHAR"),
    ("trade_date", "DATE"),
    ("open", "DOUBLE"),
    ("high", "DOUBLE"),
    ("low", "DOUBLE"),
    ("close", "DOUBLE"),
    ("volume", "DOUBLE"),   # fuyao 单位：股，与 tdx_down 原始口径一致
    ("amount", "DOUBLE"),   # fuyao 单位：元
    ("source", "VARCHAR"),
]


def ms_to_date(ms: int) -> dt.date:
    return dt.date.fromtimestamp(ms / 1000.0)


def load_parquet(path: str):
    return pq.read_table(path).to_pandas()


def upsert_kline(con, df, source):
    if df.empty:
        return 0
    df = df.copy()
    df["trade_date"] = df["date_ms"].apply(ms_to_date)
    df["symbol"] = df["thscode"].astype(str)
    df["open"] = df["open_price"]
    df["high"] = df["high_price"]
    df["low"] = df["low_price"]
    df["close"] = df["close_price"]
    # fuyao volume 单位=股，tdx_down/vipdoc 单位=手；统一为手入库，方便三源对拍
    df["volume"] = df["volume"] / 100.0
    df["amount"] = df["turnover"]
    df["source"] = source

    cols = [c for c, _ in KLINE_COLS]
    for sym in sorted(df["symbol"].unique()):
        con.execute("DELETE FROM kline_daily WHERE source = ? AND symbol = ?", (source, sym))

    arrow_tbl = pa.Table.from_pandas(df[cols])
    con.register("__fuyao_tmp", arrow_tbl)
    con.execute(
        "INSERT INTO kline_daily (symbol, trade_date, open, high, low, close, volume, amount, source) "
        "SELECT symbol, trade_date, open, high, low, close, volume, amount, source FROM __fuyao_tmp"
    )
    con.unregister("__fuyao_tmp")
    return len(df)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--parquet", required=True)
    ap.add_argument("--db", required=True)
    ap.add_argument("--source", default="fuyao")
    ap.add_argument("--skip-adj", action="store_true", help="保留，暂不灌复权因子")
    args = ap.parse_args()

    print(f"[load] parquet={args.parquet} db={args.db} source={args.source}")

    df = load_parquet(args.parquet)
    print(f"[load] parquet rows={len(df)} cols={list(df.columns)}")
    print(f"[load] symbols={df['thscode'].nunique()} "
          f"date_range={df['date_ms'].min()} .. {df['date_ms'].max()}")

    con = duckdb.connect(args.db)
    n = upsert_kline(con, df, args.source)
    con.execute("ANALYZE")
    con.commit()

    k_total = con.execute(
        "SELECT source, COUNT(*) FROM kline_daily GROUP BY source ORDER BY 2 DESC"
    ).fetchall()
    print(f"[ok] kline_daily: inserted {n} rows ({args.source}); totals={k_total}")

    # 交叉校验：对拍 tdx_down
    check = con.execute("""
        SELECT k1.symbol, COUNT(*) AS n_fuyao, COUNT(k2.symbol) AS n_tdx,
               ROUND(AVG(k1.close - k2.close), 4) AS avg_diff
        FROM kline_daily k1
        LEFT JOIN kline_daily k2
          ON k1.symbol = k2.symbol AND k1.trade_date = k2.trade_date AND k2.source = 'tdx_down'
        WHERE k1.source = ?
        GROUP BY k1.symbol
        LIMIT 5
    """, (args.source,)).fetchall()
    print("[check] sample (fuyao vs tdx_down):", check)


if __name__ == "__main__":
    sys.exit(main())
