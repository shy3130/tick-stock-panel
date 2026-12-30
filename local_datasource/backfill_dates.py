# -*- coding: utf-8 -*-
"""按指定交易日回补源库 (local.duckdb) 的缺口 —— 协议 7709 直连。

为什么需要它：`sync.py --daily` 的协议补数只挑「最后一条日线落后于库内最新交易日」的
标的 (`max(trade_date) < newest`)。库内最新已是 12-28(fuyao 灌入)，而 12-10 / 12-11 /
12-14 三天是**中间的洞**：没有任何标的「落后」，于是这三天永远补不上，平台侧
12-14 ~ 12-21 的日K缺口就卡在这里。vipdoc 目录是 mock (最新到 12-03)，也补不了。

用法（用带 pytdx 的解释器，如 C:/Python314/python.exe）：
    python backfill_dates.py --dates 2026-12-10,2026-12-11,2026-12-14
    python backfill_dates.py --dates 2026-12-14 --limit 50      # 先小样本试
    python backfill_dates.py --dates 2026-12-14 --dry-run       # 只统计不写库
"""
from __future__ import annotations

import argparse
import datetime as dt
import time

import pandas as pd

import sources as src
from dscore import connect_write, load_config
from sync import STRPTIME, log_sync, upsert

NON_STOCK_PREFIX = ("88",)          # 88 段板块指数走 --sector-index，不在这里补


def _universe(conn) -> list[str]:
    """当前全市场标的（取库内最新交易日的 symbol 列表）。"""
    newest = conn.execute("SELECT max(trade_date) FROM kline_daily").fetchall()[0][0]
    rows = conn.execute(
        "SELECT DISTINCT symbol FROM kline_daily WHERE trade_date = ? ORDER BY 1", [newest]
    ).fetchall()
    return [r[0] for r in rows if not (r[0].startswith(NON_STOCK_PREFIX) and r[0].endswith(".SH"))]


def main() -> int:
    ap = argparse.ArgumentParser(description="按指定交易日回补源库缺口")
    ap.add_argument("--dates", required=True, help="逗号分隔 YYYY-MM-DD")
    ap.add_argument("--count", type=int, default=25, help="每只标的拉多少根日线（要盖住目标日）")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 只（试跑用）")
    ap.add_argument("--dry-run", action="store_true", help="只报告能补到多少行，不写库")
    args = ap.parse_args()

    wanted = {d.strip() for d in args.dates.split(",") if d.strip()}
    for d in wanted:
        dt.date.fromisoformat(d)                       # 日期格式早失败
    # 协议侧 bars 的 date 是紧凑数字串 'YYYYMMDD'（quotes._bar_date），指数路径同；
    # 但 market.bars_adjusted 返回 'YYYY-MM-DD' —— 两边都归一成紧凑串再比。
    compact = {d.replace("-", "") for d in wanted}
    cfg = load_config()
    conn = connect_write(cfg)
    t0 = time.time()
    try:
        symbols = _universe(conn)
        if args.limit:
            symbols = symbols[: args.limit]
        have = conn.execute(
            "SELECT trade_date, count(*) FROM kline_daily WHERE trade_date IN ("
            + ",".join("CAST(? AS DATE)" for _ in wanted) + ") GROUP BY 1 ORDER BY 1",
            sorted(wanted),
        ).fetchall()
        print(f"[backfill] 目标 {sorted(wanted)}；补前库内: "
              f"{ {str(d): n for d, n in have} or '0 行' }；标的 {len(symbols)} 只", flush=True)

        api = src.tdx_connect(cfg)
        rows, failed, batch = [], 0, []
        try:
            for i, sym in enumerate(symbols, 1):
                try:
                    bars = src.tdx_bars(cfg, sym, "day", args.count, api=api)
                except Exception:                   # noqa: BLE000  单只失败继续，不造数
                    failed += 1
                    continue
                for b in bars:
                    d = str(b["date"]).replace("-", "")
                    if d in compact and b["close"] and b["close"] > 0:
                        batch.append((sym, d, b["open"], b["high"], b["low"],
                                      b["close"], b["vol"], b["amount"]))
                if len(batch) >= 2000:
                    rows.append(batch)
                    batch = []
                if i % 500 == 0:
                    print(f"[backfill] {i}/{len(symbols)} 失败 {failed} 用时 {time.time()-t0:.0f}s",
                          flush=True)
            if batch:
                rows.append(batch)
        finally:
            api.disconnect()

        total = sum(len(r) for r in rows)
        if args.dry_run or not total:
            print(f"[backfill] dry-run/无数据: 可补 {total} 行, 失败 {failed} 只", flush=True)
            return 0
        written = 0
        for chunk in rows:
            stage = pd.DataFrame(chunk, columns=["symbol", "d", "open", "high", "low", "close",
                                                 "volume", "amount"])
            written += upsert(conn, stage, "kline_daily", ["symbol", "trade_date"],
                              [("symbol", "symbol"), ("trade_date", STRPTIME.format(col="d")),
                               ("open", "open"), ("high", "high"), ("low", "low"),
                               ("close", "close"), ("volume", "volume"), ("amount", "amount")],
                              "tdx_down")
        after = conn.execute(
            "SELECT trade_date, count(*) FROM kline_daily WHERE trade_date IN ("
            + ",".join("CAST(? AS DATE)" for _ in wanted) + ") GROUP BY 1 ORDER BY 1",
            sorted(wanted)).fetchall()
        log_sync(conn, "daily_backfill", "tdx_down", "ok", written, time.time() - t0,
                 f"按日回补 {sorted(wanted)}: 写 {written} 行，失败 {failed} 只")
        print(f"[backfill] 写入 {written} 行；补后库内: "
              f"{ {str(d): n for d, n in after} }；失败 {failed} 只；用时 {time.time()-t0:.0f}s",
              flush=True)
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
