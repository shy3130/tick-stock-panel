# -*- coding: utf-8 -*-
"""采集入库器：vipdoc 离线文件直读（优先） + tdx_down 裸协议 7709 直连（补充）→ DuckDB。

用法：
    python sync.py --full            # instruments + vipdoc 全历史日线 + vipdoc 财务包
    python sync.py --daily           # vipdoc 变化文件增量 + 协议补最近缺口 + 除权因子 + 快照
    python sync.py --sector-index    # 88 段板块指数（880/881.SH）日K：清脏 + 增量入库
    python sync.py --realtime        # 只刷 realtime_snapshot
    python sync.py --minute          # vipdoc .lc5 批量入库（5m，可选大件）
    python sync.py --minute-live --symbols 600519.SH,000001.SZ   # 协议拉 1m 入库
    python sync.py --adj --symbols 600519.SH
    python sync.py --ths              # 同花顺无客户端：realhead 快照 + 概念板块 → ths_snapshot / ths_concept
    python sync.py --wind             # 万得 REST：龙虎榜/日历/体检/预告 → wind_* 四表
    python sync.py --extra            # 以上两源一起
    python sync.py --loop            # 常驻：盘中定时刷快照，每日一次增量

多源同表合并按优先级 vipdoc > tdx_down > ths > wind（见 DESIGN §4）。上游取不到只记 sync_log（skipped/failed），不造数。
同花顺/万得是**旁路源**：各自的表不进 tickflow 五端点，下游直接查库；任一源挂了不影响主链路。
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
import time

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import sources as src                                    # noqa: E402
from dscore import (infer_exchange, log_sync, load_config, normalize_symbol,  # noqa: E402
                    parse_date_arg, symbol_parts)

import logging

logger = logging.getLogger("sync")

STRPTIME = "strptime(CAST({col} AS VARCHAR), '%Y%m%d')::DATE"


def q(name: str) -> str:
    return '"%s"' % name


def upsert(conn, stage: pd.DataFrame, table: str, keys: list[str], exprs: list[tuple[str, str]], source: str) -> int:
    """暂存 -> 优先级条件删除 -> 插入。exprs = [(目标列, stage 上的 SQL 表达式)]。"""
    if stage is None or stage.empty:
        return 0
    conn.register("stage_raw", stage)
    names = [n for n, _ in exprs]
    select = ", ".join(f"{expr} AS {q(n)}" for n, expr in exprs)
    try:
        # 每条语句都 fetchall 消费结果：残留未完成结果会让下次 register 报 ResourceInUse（实测复现）
        conn.execute(f"CREATE OR REPLACE TEMP TABLE stage AS SELECT {select}, ? AS source FROM stage_raw",
                     [source]).fetchall()
        if keys:
            on = " AND ".join(f"t.{q(k)}=s.{q(k)}" for k in keys)
            conn.execute(f"DELETE FROM {table} t USING stage s WHERE {on} AND src_prio(t.source) <= src_prio(s.source)").fetchall()
        cols = names + ["source"]
        conn.execute(f"INSERT INTO {table} ({', '.join(q(c) for c in cols)}, synced_at) "
                     f"SELECT {', '.join(q(c) for c in cols)}, now() FROM stage").fetchall()
        return int(conn.execute("SELECT count(*) FROM stage").fetchall()[0][0])
    finally:
        # 兜底：DROP 失败也要 unregister，避免半完成 staging 残留
        try:
            conn.execute("DROP TABLE IF EXISTS stage").fetchall()
        finally:
            conn.unregister("stage_raw")


def replace_rows(conn, stage: pd.DataFrame, table: str, cols: list[str], source: str) -> int:
    """无优先级冲突的表（realtime_snapshot）：INSERT OR REPLACE。"""
    if stage is None or stage.empty:
        return 0
    conn.execute(f"INSERT OR REPLACE INTO {table} ({', '.join(q(c) for c in cols)}, source) "
                 f"SELECT {', '.join(q(c) for c in cols)}, ? FROM stage", [source]).fetchall()
    return len(stage)


# ---------------------------------------------------------------- instruments

def sync_instruments(conn, cfg) -> dict:
    t0 = time.time()
    files = src.list_files(cfg, "lday", "day")
    if not files:
        log_sync(conn, "instruments", "vipdoc", "failed", 0, time.time() - t0, "vipdoc lday 目录无 .day 文件")
        return {"vipdoc": 0, "tdx_names": 0}
    rows = []
    for sym, _path in files:
        code, _, ex = sym.partition(".")
        market, _ = symbol_parts(sym)
        atype = classify(code, ex)
        rows.append((sym, code, ex, market, atype))
    df = pd.DataFrame(rows, columns=["symbol", "code", "exchange", "market", "asset_type"])
    df["name"] = None
    df["source"] = "vipdoc"
    conn.register("stage_raw", df)
    conn.execute("CREATE OR REPLACE TEMP TABLE stage AS SELECT "
                 "symbol, code, name, exchange, market, asset_type, source, now() AS updated_at FROM stage_raw").fetchall()
    conn.execute("INSERT INTO instruments SELECT * FROM stage "
                 "ON CONFLICT(symbol) DO NOTHING").fetchall()     # 只补新代码，名称由协议侧回填
    vip_n = len(df)
    conn.execute("UPDATE instruments SET asset_type = 'index', updated_at = now() "
                 "WHERE symbol LIKE '88%.SH' AND asset_type <> 'index'").fetchall()
    conn.execute("DROP TABLE IF EXISTS stage").fetchall()
    conn.unregister("stage_raw")

    names_n = 0
    try:
        names = src.tdx_names(cfg, markets=(0, 1, 2))
        if names:
            nd = pd.DataFrame(
                [{"symbol": f"{code}.{ex}", "name": name}
                 for (market, code), name in names.items()
                 for ex in [{0: "SZ", 1: "SH", 2: "BJ"}.get(market, infer_exchange(code))]])
            conn.register("nm", nd)
            conn.execute("UPDATE instruments t SET name = s.name, updated_at = now() "
                         "FROM (SELECT DISTINCT symbol, name FROM nm WHERE name IS NOT NULL AND name <> '') s "
                         "WHERE t.symbol = s.symbol").fetchall()
            conn.unregister("nm")
            names_n = int(conn.execute("SELECT count(*) FROM instruments WHERE name IS NOT NULL").fetchall()[0][0])
    except Exception as e:  # noqa: BLE000
        log_sync(conn, "instruments", "tdx_down", "failed", 0, time.time() - t0, f"名称表失败: {e}")
        names_n = -1
    log_sync(conn, "instruments", "vipdoc", "ok", vip_n, time.time() - t0, f"协议名称补充 {names_n}")
    return {"vipdoc": vip_n, "tdx_names": names_n}


def classify(code: str, ex: str) -> str:
    """粗分类：股票 / 指数 / 其他（ETF、债券）。"""
    if ex == "BJ":
        # 指数判定走统一口径（sources.is_index_symbol，与 tdx_down 同步）：
        # BJ 899=指数；43/83/87/88/92 是北交所股票。
        if src.is_index_symbol(f"{code}.{ex}"):
            return "index"
        return "stock" if code.startswith(("43", "83", "87", "88", "92")) else "other"
    if ex == "SH":
        # 统一判定：SH 000/880/881/999 = 指数（000xxx.SZ 是股票，按后缀区分）
        if src.is_index_symbol(f"{code}.{ex}"):
            return "index"
        if code.startswith(("60", "68", "69")):
            return "stock"
        return "etf" if code.startswith(("5", "6")) else "other"
    if code.startswith(("00", "30")):
        return "stock"
    if src.is_index_symbol(f"{code}.{ex}"):      # SZ 399 = 指数（统一口径）
        return "index"
    return "etf" if code.startswith(("15", "16", "18")) else "other"


# ---------------------------------------------------------------- daily

def sync_daily_vipdoc(conn, cfg, files=None, label="vipdoc_daily") -> int:
    t0 = time.time()
    start = parse_date_arg(cfg.get("daily", {}).get("start_date"))
    all_files = files if files is not None else src.list_files(cfg, "lday", "day")
    batch = int(cfg.get("daily", {}).get("file_batch", 200))
    total, dirty = 0, [0]
    for i in range(0, len(all_files), batch):
        frames = []
        for sym, path in all_files[i:i + batch]:
            arr = src.read_day_file(path)
            if not arr.size:
                continue
            st = src.day_to_stage(sym, arr)
            keep_d = valid_ymd(st["d"])
            if not keep_d.all():
                dirty[0] += int((~keep_d).sum())
                st = {k: (v[keep_d] if isinstance(v, np.ndarray) else v) for k, v in st.items()}
            if start:
                keep = st["d"] >= int(start.strftime("%Y%m%d"))
                st = {k: (v[keep] if isinstance(v, np.ndarray) else v) for k, v in st.items()}
            if len(st["d"]):
                frames.append(pd.DataFrame(st))
        if not frames:
            continue
        stage = pd.concat(frames, ignore_index=True)
        total += upsert(conn, stage, "kline_daily",
                        ["symbol", "trade_date"],
                        [("symbol", "symbol"), ("trade_date", STRPTIME.format(col="d")),
                         ("open", "open"), ("high", "high"), ("low", "low"), ("close", "close"),
                         ("volume", "volume"), ("amount", "amount")], "vipdoc")
    log_sync(conn, "daily", "vipdoc", "ok" if total else "skipped", total, time.time() - t0,
             f"文件 {len(all_files)} 个，脏日期丢弃 {dirty[0]} 条")
    return total


def valid_ymd(ymd):
    """日期合法性掩码：上游脏记录（实测协议侧出现过 year=6421 之类）一律丢弃，不入库。"""
    a = np.asarray(ymd, dtype=np.int64)
    y, md = a // 10000, a % 10000
    return (a > 0) & (y >= 1900) & (y <= 2100) & (md // 100 >= 1) & (md // 100 <= 12) & (md % 100 >= 1) & (md % 100 <= 31)


def changed_files(cfg, since_ts: float) -> list[tuple[str, str]]:
    """mtime 晚于 since_ts 的 .day 文件（增量同步用）。"""
    return [(sym, path) for sym, path in src.list_files(cfg, "lday", "day")
            if os.path.getmtime(path) >= since_ts]


def sync_daily_tdx_gaps(conn, cfg, _unused, limit: int | None) -> int:
    """协议补齐：落后于库内最新交易日（且不超过窗口）的标的，取最近 gap_bars 根后只插缺口日期。"""
    t0 = time.time()
    # 88 段旧解码曾写入负价；入库前只清该段的协议侧非正价格。
    # 必须限定 source='tdx_down'：vipdoc 真值行不允许被本清理触碰；
    # 且统计型指数（涨停/涨跌家数类）协议值可能出现 0 家数（0.01 编码），非 vipdoc 专属判断。
    bad_n = int(conn.execute(
        "SELECT count(*) FROM kline_daily WHERE symbol LIKE '88%.SH' "
        "AND source='tdx_down' AND close <= 0"
    ).fetchall()[0][0])
    if bad_n:
        conn.execute("DELETE FROM kline_daily WHERE symbol LIKE '88%.SH' "
                     "AND source='tdx_down' AND close <= 0").fetchall()
    window = int(cfg.get("daily", {}).get("lag_window_days", 30))
    gap_bars = int(cfg.get("daily", {}).get("gap_bars", 15))
    newest = conn.execute("SELECT max(trade_date) FROM kline_daily").fetchall()[0][0]
    if newest is None:
        log_sync(conn, "daily", "tdx_down", "skipped", 0, time.time() - t0, "kline_daily 为空，先跑 --full")
        return 0
    api = src.tdx_connect(cfg)
    # 水位不能只取库内 max(trade_date)：vipdoc 一落后（mock 数据停在 T-1）全库整体停在
    # 当天之前，「HAVING max(trade_date) < newest」没有一只落后 → 当天数据永远补不进来
    # （2026-12-31 实测：库内最新 12-30，8239 只全都「已最新」，12-31 只写了 37 只）。
    # 以协议侧基准票的最新 bar 日期为权威水位，与库内水位取大者。
    probe = newest
    try:
        p_sym = cfg.get("daily", {}).get("probe_symbol", "600519.SH")
        p_bars = src.tdx_bars(cfg, p_sym, "day", 5, api=api)
        p_dates = [int(b["date"]) for b in p_bars
                   if str(b["date"]).isdigit() and valid_ymd(int(b["date"]))]
        if p_dates:
            probe = max(p_dates)
    except Exception as e:  # noqa: BLE001
        logger.warning("协议水位探测失败（回落库内水位 %s）: %s", newest, e)
    if probe and str(probe).isdigit():
        probe = dt.date(int(str(probe)[:4]), int(str(probe)[4:6]), int(str(probe)[6:8]))
    else:
        probe = newest
    newest = max(newest, probe)
    # 只补「落后不超过 window 天」的标的：更久的通常是停牌/退市，留给 --full 处理
    sql = ("SELECT symbol, max(trade_date) FROM kline_daily GROUP BY symbol "
           "HAVING max(trade_date) < ? AND max(trade_date) >= ? - INTERVAL %d DAY ORDER BY 2" % window)
    lag = conn.execute(sql, [newest, newest]).fetchall()   # [(symbol, 该标的最后一条日线日期)]
    if not lag:
        api.disconnect()
        log_sync(conn, "daily", "tdx_down", "skipped", 0, time.time() - t0,
                 f"所有标的已到最新交易日 {newest}")
        return 0
    if limit:
        lag = lag[: int(limit)]                 # 落后标的太多时按上限截断，剩下的下次再补
    floor = {sym: int(str(last).replace("-", "")) for sym, last in lag}
    rows, done, bad = [], 0, 0
    try:
        for sym, _last in lag:
            try:
                bars = src.tdx_bars(cfg, sym, "day", gap_bars, api=api)
            except Exception:  # noqa: BLE000
                continue
            for b in bars:
                if not str(b["date"]).isdigit() or not valid_ymd(int(b["date"])):
                    bad += 1
                    continue
                d = int(b["date"])
                if d > floor[sym]:                            # 只补该标的自己的缺口，不重复写
                    rows.append((sym, d, b["open"], b["high"], b["low"], b["close"],
                                 b["vol"], b["amount"]))     # 协议 vol 已是手，不换算
            done += 1
    finally:
        api.disconnect()
    if not rows:
        log_sync(conn, "daily", "tdx_down", "failed", 0, time.time() - t0,
                 f"协议未返回任何日线；清理 88 段脏行 {bad_n}")
        return 0
    stage = pd.DataFrame(rows, columns=["symbol", "d", "open", "high", "low", "close", "volume", "amount"])
    n = upsert(conn, stage, "kline_daily", ["symbol", "trade_date"],
               [("symbol", "symbol"), ("trade_date", STRPTIME.format(col="d")),
                ("open", "open"), ("high", "high"), ("low", "low"), ("close", "close"),
                ("volume", "volume"), ("amount", "amount")], "tdx_down")
    log_sync(conn, "daily", "tdx_down", "ok", n, time.time() - t0,
             f"补齐 {done}/{len(lag)} 只落后标的（库内最新 {max(floor.values())}），"
             f"清理 88 段脏行 {bad_n}，脏日期丢弃 {bad} 条")
    return n

def sync_sector_index(conn, cfg, symbols: list[str] | None = None) -> dict:
    """88 段板块指数（880xxx/881xxx.SH）日K增量入库。

    根因：服务端对指数码的 K 线响应每根带 up/down 家数字段（多 4 字节），
    股票解析器错位 → 2026-11-04~10 写入的 506 行 tdx_down 全是解码垃圾
    （63 行负价 + 443 行假正值）。修复走 tdx_down.index_bars 双解析；
    检测到负价残留时先整段清掉协议侧旧行再补。vipdoc 行优先级更高、
    不受影响；只写各票既有水位之后的日期（与 sync_daily_tdx_gaps 同规则）。
    """
    t0 = time.time()
    gap_bars = int(cfg.get("daily", {}).get("gap_bars", 15))
    mod = src.tdx(cfg)
    ib = mod.get("index_bars") if mod else None
    if not ib:
        log_sync(conn, "sector_index", "tdx_down", "failed", 0, time.time() - t0,
                 "tdx_down.index_bars 不可用（tdx_down 版本过旧或未启用）")
        return {"purged": 0, "rows": 0}
    uni = {r[0] for r in conn.execute(
        "SELECT DISTINCT symbol FROM kline_daily WHERE symbol LIKE '88%.SH'").fetchall()}
    if symbols:
        uni &= set(symbols)
    if not uni:
        log_sync(conn, "sector_index", "tdx_down", "skipped", 0, time.time() - t0, "库内无 88 段票")
        return {"purged": 0, "rows": 0}
    # 脏数据自愈：88 段协议行一旦出现非正值（旧解码残留），整段清掉重拉
    n_bad = conn.execute("SELECT count(*) FROM kline_daily WHERE symbol LIKE '88%.SH' AND source='tdx_down' "
                         "AND (close<=0 OR open<=0 OR high<=0 OR low<=0)").fetchall()[0][0]
    purged = 0
    if n_bad:
        purged = conn.execute("DELETE FROM kline_daily WHERE symbol LIKE '88%.SH' "
                              "AND source='tdx_down'").fetchall()[0][0]
    # 水位用 vipdoc 行（协议行可能被旧解码污染/只写过零星 bar0）；
    # 重复写入由 upsert 优先级覆盖（tdx_down 替换 tdx_down，不动 vipdoc），幂等。
    floor = {s: int(str(d).replace("-", "")) for s, d in conn.execute(
        "SELECT symbol, max(trade_date) FROM kline_daily WHERE symbol LIKE '88%.SH' "
        "AND source='vipdoc' GROUP BY symbol").fetchall()}
    api = src.tdx_connect(cfg)
    rows, done, bad = [], 0, 0
    # 四轮 finding-1：本函数的 conn 是 local.duckdb 写连接（run() connect_write 传入），
    # tdx_down 源库缺省即同一文件——把写连接注入 index_bars，_connect_sector_db 命中
    # 同路径复用之；否则对拍侧 read_only 直连被 DuckDB「different configuration」拒绝
    # → 8 连败 → 闩锁 → 整轮仅信封校验（对拍防线静默失效）。老版 tdx_down 无此接口
    # 则跳过注入，维持原重试/闩锁路径。
    if hasattr(ib, "register_external_conn"):
        try:
            ib.register_external_conn(cfg["db_path"], conn)
        except Exception as e:  # noqa: BLE001
            logger.warning("对拍连接注入失败（回退重试/闩锁路径）: %s", e)
    try:
        for sym in sorted(uni):
            market, code = symbol_parts(sym)
            try:
                bars = ib.fetch(api, market, code, "day", gap_bars)
            except Exception:  # noqa: BLE001
                bad += 1
                continue
            for b in bars:
                if not str(b["date"]).isdigit() or not valid_ymd(int(b["date"])):
                    bad += 1
                    continue
                if min(b["open"], b["high"], b["low"], b["close"]) <= 0:
                    bad += 1
                    continue
                d = int(b["date"])
                if d > floor.get(sym, 0):                     # 只补各票自己的缺口
                    rows.append((sym, d, b["open"], b["high"], b["low"], b["close"],
                                 b["vol"], b["amount"]))         # 协议 vol 已是手，不换算
            done += 1
    finally:
        api.disconnect()
        if hasattr(ib, "unregister_external_conn"):
            try:
                ib.unregister_external_conn(cfg["db_path"])
            except Exception:  # noqa: BLE001
                pass
    n = 0
    if rows:
        stage = pd.DataFrame(rows, columns=["symbol", "d", "open", "high", "low", "close", "volume", "amount"])
        n = upsert(conn, stage, "kline_daily", ["symbol", "trade_date"],
                   [("symbol", "symbol"), ("trade_date", STRPTIME.format(col="d")),
                    ("open", "open"), ("high", "high"), ("low", "low"), ("close", "close"),
                    ("volume", "volume"), ("amount", "amount")], "tdx_down")
    # 历史上 88 段被 classify 归 other → instruments 里修正为 index
    try:
        upd = conn.execute("UPDATE instruments SET asset_type='index', updated_at=now() "
                           "WHERE symbol LIKE '88%.SH' AND asset_type <> 'index'").fetchall()
        n_inst = int(upd[0][0]) if upd else 0
    except Exception:  # noqa: BLE001
        n_inst = -1
    log_sync(conn, "sector_index", "tdx_down", "ok" if (n or purged or done) else "skipped",
             n, time.time() - t0,
             f"{done}/{len(uni)} 只，补 {n} 行，清脏 {purged} 行，异常 {bad}，分类修正 {n_inst}")
    return {"purged": purged, "rows": n, "symbols": done, "errors": bad, "inst_fixed": n_inst}


# ---------------------------------------------------------------- minute

def sync_minute_vipdoc(conn, cfg) -> int:
    t0 = time.time()
    cfg_min = cfg.get("minute", {})
    only_stock = bool(cfg_min.get("stock_only", True))
    floor = int(str(cfg_min.get("start_date", "")).replace("-", "")) if cfg_min.get("start_date") else 0
    files = src.list_files(cfg, "fzline", "lc5",
                           symbols=_stock_symbols(conn) if only_stock else None)
    batch = int(cfg_min.get("file_batch", 100))
    total = 0
    for i in range(0, len(files), batch):
        frames = []
        for sym, path in files[i:i + batch]:
            arr = np.fromfile(path, dtype=src.LC_DTYPE, count=os.path.getsize(path) // 32)
            if arr.size and floor:
                arr = arr[_keep_lc(arr, floor)]
            if arr.size:
                frames.append(pd.DataFrame(src.lc5_to_stage(sym, arr)))
        if not frames:
            continue
        stage = pd.concat(frames, ignore_index=True)
        total += upsert(conn, stage, "kline_minute", ["symbol", "period", "bar_time"],
                        [("symbol", "symbol"), ("period", "'5m'"),
                         ("bar_time", "strptime(ts, '%Y-%m-%d %H:%M:%S')::TIMESTAMP"),
                         ("open", "open"), ("high", "high"), ("low", "low"), ("close", "close"),
                         ("volume", "volume"), ("amount", "amount")], "vipdoc")
    log_sync(conn, "minute", "vipdoc", "ok" if total else "skipped", total, time.time() - t0,
             f"lc5 文件 {len(files)} 个，start_date={cfg_min.get('start_date')}，stock_only={only_stock}")
    return total


def _keep_lc(arr, floor: int) -> np.ndarray:
    """lc5 日期编码 -> YYYYMMDD 整数，用于按 start_date 截窗。"""
    dh = arr["d"].astype(np.int64)
    ymd = (2004 + (dh >> 11)) * 10000 + ((dh & 0x7FF) // 100) * 100 + ((dh & 0x7FF) % 100)
    return ymd >= floor


def _stock_symbols(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT symbol FROM instruments WHERE asset_type = 'stock'").fetchall()}


def sync_minute_live(conn, cfg, symbols: list[str]) -> int:
    t0 = time.time()
    cfg_min = cfg.get("minute", {})
    period, count = str(cfg_min.get("live_period", "1min")), int(cfg_min.get("live_count", 480))
    label = "1m" if period.startswith("1") else "5m"
    api = src.tdx_connect(cfg)
    rows = []
    try:
        for sym in symbols:
            try:
                for b in src.tdx_bars(cfg, sym, period, count, api=api):
                    # 实测标定（DESIGN 0）：分钟协议 vol 单位=股（amount/vol ~= close），
                    # 与日线协议（单位=手）不同；入库统一到「手」，与 vipdoc .lc5 / 日线一致。
                    rows.append((sym, "%s %s:00" % (b["date"], b["time"]), b["open"], b["high"],
                                 b["low"], b["close"], (b["vol"] or 0) / 100.0, b["amount"]))
            except Exception:  # noqa: BLE000
                continue
    finally:
        api.disconnect()
    if not rows:
        log_sync(conn, "minute", "tdx_down", "failed", 0, time.time() - t0, "协议 1m 无返回")
        return 0
    stage = pd.DataFrame(rows, columns=["symbol", "ts", "open", "high", "low", "close", "volume", "amount"])
    stage["period"] = label
    n = upsert(conn, stage, "kline_minute", ["symbol", "period", "bar_time"],
               [("symbol", "symbol"), ("period", "period"),
                ("bar_time", "strptime(ts, '%Y%m%d %H:%M:%S')::TIMESTAMP"),
                ("open", "open"), ("high", "high"), ("low", "low"), ("close", "close"),
                ("volume", "volume"), ("amount", "amount")], "tdx_down")
    log_sync(conn, "minute", "tdx_down", "ok", n, time.time() - t0, f"{label} × {len(symbols)} 只")
    return n


# ---------------------------------------------------------------- adj_factor

def sync_adj_factor(conn, cfg, symbols: list[str] | None) -> int:
    """除权因子 ex_factor = 除权前收盘 / 除权价（个股级、非累积，见 DESIGN §3）。

    默认只处理库里还没有因子的标的（首次全量回填，之后每天只碰新上市/未覆盖的），
    显式传 symbols（--adj --symbols ...）则强制重算。
    """
    t0 = time.time()
    if symbols:
        todo = list(symbols)
    else:
        limit = int(cfg.get("adj", {}).get("max_symbols", 5000))
        todo = [r[0] for r in conn.execute(
            "SELECT i.symbol FROM instruments i LEFT JOIN (SELECT DISTINCT symbol FROM adj_factor) a "
            "ON i.symbol = a.symbol WHERE i.asset_type = 'stock' AND a.symbol IS NULL ORDER BY i.symbol LIMIT ?",
            [limit]).fetchall()]
    if not todo:
        log_sync(conn, "adj_factor", "tdx_down", "skipped", 0, time.time() - t0, "所有股票标的已有因子")
        return 0

    closes: dict[str, list] = {}
    conn.register("adj_syms", pd.DataFrame({"symbol": todo}))
    for sym, d, c in conn.execute(
            "SELECT k.symbol, k.trade_date, k.close FROM kline_daily k JOIN adj_syms s USING(symbol) "
            "ORDER BY k.symbol, k.trade_date").fetchall():
        closes.setdefault(sym, []).append((str(d), c))
    conn.unregister("adj_syms")

    api = src.tdx_connect(cfg)
    rows, errs, no_prev = [], 0, 0
    try:
        for sym in todo:
            series = closes.get(sym)
            if not series:
                continue
            try:
                events = src.tdx_xdxr_events(cfg, sym, api=api)
            except Exception:  # noqa: BLE000
                errs += 1
                continue
            for ev in events:
                prev = None
                for d, c in series:
                    if d < ev["date"]:
                        prev = c
                    else:
                        break
                if not prev:
                    no_prev += 1
                    continue
                cash = ev["fenhong"] / 10.0
                bonus = ev["songzhuangu"] / 10.0
                rights = ev["peigu"] / 10.0
                p_ex = (prev - cash + rights * ev["peigujia"]) / (1.0 + bonus + rights)
                if p_ex > 0:
                    rows.append((sym, ev["date"], round(prev / p_ex, 8)))
    finally:
        api.disconnect()
    if not rows:
        log_sync(conn, "adj_factor", "tdx_down", "failed", 0, time.time() - t0,
                 f"无因子（扫描 {len(todo)} 只，协议失败 {errs}，缺前收盘 {no_prev}）")
        return 0
    stage = pd.DataFrame(rows, columns=["symbol", "trade_date", "ex_factor"])
    n = upsert(conn, stage, "adj_factor", ["symbol", "trade_date"],
               [("symbol", "symbol"), ("trade_date", "trade_date"), ("ex_factor", "ex_factor")], "tdx_down")
    log_sync(conn, "adj_factor", "tdx_down", "ok", n, time.time() - t0,
             f"扫描 {len(todo)} 只，协议失败 {errs}，缺前收盘 {no_prev}")
    return n


# ---------------------------------------------------------------- financial

def code_to_symbol_map(conn) -> dict[str, str]:
    try:
        return {r[1]: r[0] for r in conn.execute("SELECT symbol, code FROM instruments").fetchall()}
    except Exception:  # noqa: BLE000
        return {}


def sync_financial(conn, cfg) -> int:
    """vipdoc/cw/gpcw*.dat 最新 keep_periods 期入库（财务 + 股本两张表）。"""
    t0 = time.time()
    periods = src.gpcw_periods(cfg)
    keep = int(cfg.get("financial", {}).get("keep_periods", 8))
    periods = periods[-keep:] if keep else periods
    if not periods:
        log_sync(conn, "financial", "vipdoc", "failed", 0, time.time() - t0, "cw 目录无可用 gpcw 包")
        return 0
    have = {str(r[0]).replace("-", "") for r in conn.execute("SELECT DISTINCT report_date FROM financial_report").fetchall()}
    cmap = code_to_symbol_map(conn)
    fin_cols = list(src.FINANCIAL_FIELDS)
    total = 0
    for rdate, path in periods:
        if rdate in have:
            continue
        report_date, codes, columns = src.read_gpcw(path)
        data = {"symbol": [cmap.get(c) or f"{c}.{infer_exchange(c)}" for c in codes], "d": int(report_date)}
        for name in fin_cols + list(src.SHARE_FIELDS):
            data[name] = columns.get(name)
        stage = pd.DataFrame(data).drop_duplicates(subset=["symbol"], keep="first")
        exprs = [("symbol", "symbol"), ("report_date", STRPTIME.format(col="d"))]
        total += upsert(conn, stage, "financial_report", ["symbol", "report_date"],
                        exprs + [(c, c) for c in fin_cols], "vipdoc")
        upsert(conn, stage, "share_capital", ["symbol", "report_date"],
               exprs + [(c, c) for c in src.SHARE_FIELDS], "vipdoc")
    log_sync(conn, "financial", "vipdoc", "ok" if total else "skipped", total, time.time() - t0,
             f"处理 {len(periods)} 期（已有 {len(have)} 期跳过）")
    return total


# ---------------------------------------------------------------- realtime

def sync_realtime(conn, cfg, universe_limit: int | None = None) -> tuple[int, str | None]:
    t0 = time.time()
    sql = "SELECT symbol, name, market FROM instruments WHERE asset_type = 'stock'"
    if universe_limit:
        sql += f" LIMIT {int(universe_limit)}"
    inst = conn.execute(sql).fetchall()
    if not inst:
        log_sync(conn, "realtime", "tdx_down", "failed", 0, time.time() - t0, "instruments 为空，无 universe")
        return 0, "instruments 为空"
    sym_by_code = {(m, s.split(".")[0]): s for s, _n, m in inst}
    sym_names = {s: n for s, n, _m in inst}
    codes = [(int(m), s.split(".")[0]) for s, _n, m in inst]
    try:
        quotes, partial = src.tdx_quotes_batched(cfg, codes)
    except Exception as e:  # noqa: BLE000
        log_sync(conn, "realtime", "tdx_down", "failed", 0, time.time() - t0, str(e))
        return 0, str(e)
    fl = {r[0]: r[1] for r in conn.execute(
        "SELECT symbol, float_share FROM share_capital WHERE report_date = (SELECT max(report_date) FROM share_capital)"
    ).fetchall()}
    rows = []
    for q_ in quotes:
        sym = sym_by_code.get((q_.get("market"), q_.get("code")))
        if not sym:
            continue
        f = src.derive_snapshot_fields(q_, sym_names.get(sym), fl.get(sym))
        rows.append({"symbol": sym, "snap_time": dt.datetime.now(), "market": q_.get("market"), **f})
    if not rows:
        log_sync(conn, "realtime", "tdx_down", "failed", 0, time.time() - t0, "报价返回 0 行")
        return 0, partial or "报价返回 0 行"
    stage = pd.DataFrame(rows)
    cols = ["symbol", "snap_time", "market", "name", "last_price", "prev_close", "open", "high", "low",
            "volume", "amount", "change_pct", "change_amount", "amplitude", "turnover_rate"]
    n = replace_rows(conn, stage[cols], "realtime_snapshot", cols, "tdx_down")
    log_sync(conn, "realtime", "tdx_down", "ok", n, time.time() - t0, partial or f"universe {len(codes)}")
    return n, partial


# ---------------------------------------------------------------- 同花顺（无客户端）

THS_SNAPSHOT_COLS = ["symbol", "ths_code", "name", "snap_time", "last_price", "prev_close", "open",
                     "high", "low", "volume", "amount", "change_pct", "limit_up", "limit_down"]
THS_CONCEPT_COLS = ["concept_code", "concept_name", "parent_code", "depth", "degree",
                    "concept_degree", "market_id"]

def ths_universe(conn, cfg, limit: int | None = None) -> list[str]:
    """universe = 库内 realtime_snapshot 成交额 top N（与 tickflow 覆盖面同源），--symbols 覆盖。"""
    n = int(cfg.get("optional_sources", {}).get("ths", {}).get("snapshot_limit", 200)) if limit is None else int(limit)
    if n <= 0:
        return []
    return [r[0] for r in conn.execute(
        "SELECT symbol FROM realtime_snapshot ORDER BY amount DESC NULLS LAST LIMIT ?", [n]).fetchall()]

def _log_extra(conn, dataset: str, source: str, status: str, seconds: float, message: str) -> int:
    """上游不可用(skipped)/出错(failed)：只记 sync_log，一律不产数。"""
    log_sync(conn, dataset, source, status, 0, seconds, str(message)[:400])
    return 0

def sync_ths_snapshot(conn, cfg, symbols: list[str] | None = None) -> int:
    t0 = time.time()
    universe = symbols or ths_universe(conn, cfg)
    if not universe:
        return _log_extra(conn, "ths_snapshot", "ths", "skipped", time.time() - t0,
                          "realtime_snapshot 无 universe（先跑 sync.py --realtime 或给 --symbols）")
    try:
        rows, note = src.ths_snapshot(cfg, universe)
    except src.SourceUnavailable as e:
        return _log_extra(conn, "ths_snapshot", "ths", "skipped", time.time() - t0, e)
    except Exception as e:  # noqa: BLE000
        return _log_extra(conn, "ths_snapshot", "ths", "failed", time.time() - t0, repr(e))
    if not rows:
        return _log_extra(conn, "ths_snapshot", "ths", "skipped", time.time() - t0, note or "同花顺返回 0 行")
    stage = pd.DataFrame(rows)
    cols = [c for c in THS_SNAPSHOT_COLS if c in stage.columns]
    n = replace_rows(conn, stage[cols], "ths_snapshot", cols, "ths")
    log_sync(conn, "ths_snapshot", "ths", "ok", n, time.time() - t0, note)
    return n

def sync_ths_concept(conn, cfg) -> int:
    """概念板块树入 ths_concept。实测 total_list 只给概念层级（无成分股清单），
    ponytail: 上游补出成分接口时再加 ths_concept_member 表，不在这里猜接口。"""
    t0 = time.time()
    try:
        rows, note = src.ths_concepts(cfg)
    except src.SourceUnavailable as e:
        return _log_extra(conn, "ths_concept", "ths", "skipped", time.time() - t0, e)
    except Exception as e:  # noqa: BLE000
        return _log_extra(conn, "ths_concept", "ths", "failed", time.time() - t0, repr(e))
    n = upsert(conn, pd.DataFrame(rows)[THS_CONCEPT_COLS], "ths_concept", ["concept_code"],
               [(c, c) for c in THS_CONCEPT_COLS], "ths")
    log_sync(conn, "ths_concept", "ths", "ok" if n else "skipped", n, time.time() - t0, note)
    return n

def sync_ths(conn, cfg, symbols: list[str] | None = None) -> dict:
    return {"ths_snapshot": sync_ths_snapshot(conn, cfg, symbols),
            "ths_concept": sync_ths_concept(conn, cfg)}

# ---------------------------------------------------------------- 万得（无客户端 REST）

WIND_DATASETS = ("wind_lhb", "wind_calendar", "wind_stockcheck", "wind_forecast")
WIND_STEPS = [
    ("wind_lhb", "label", ["trade_date", "symbol"],
     ["trade_date", "symbol", "name", "chg_pct", "seats", "on_bill_num"], ("trade_date",)),
    ("wind_calendar", None, ["trade_date"], ["trade_date"], ("trade_date",)),
    ("wind_stockcheck", "symbols", ["trade_date", "symbol"],
     ["trade_date", "symbol", "report_date", "payload"], ("trade_date", "report_date")),
    ("wind_forecast", "label", ["trade_date", "symbol"],
     ["trade_date", "symbol", "name", "report_year", "report_period", "pre_alert_type",
      "net_profit_range", "net_profit_changing", "growth_lower_pct", "growth_upper_pct",
      "alert_date", "prepare_date"], ("trade_date", "alert_date", "prepare_date")),
]

def sync_wind(conn, cfg, symbols: list[str] | None = None) -> dict:
    out: dict[str, object] = {}
    entry = cfg.get("optional_sources", {}).get("wind", {})
    t0 = time.time()
    if not entry.get("enabled", True):
        # 万得项目 2026-11-13 已终止、wind-data 目录随之删除：显式禁用时只记一条，
        # 不再每天刷 5 条「runtime 无会话文件」的 skipped（配置残影清不掉才导致的白跑）。
        log_sync(conn, "wind", "wind", "skipped", 0, 0.0,
                 "已禁用（optional_sources.wind.enabled=false，万得项目已终止）")
        out["session"] = "disabled"
        return out
    # 0102001 资金流：账号权益死锁，按约定不再请求，只留表位 + 一条 skipped 说明
    out["wind_moneyflow"] = _log_extra(conn, "wind_moneyflow", "wind", "skipped", 0.0,
                                       "0102001 账号权益死锁，不再请求；表留位")
    sid, why = src.wind_session(cfg)
    if not sid:
        # 会话不可用：只跳过 + 记原因；顺带用已落盘的**真实响应**验一遍解析映射（不入库，证明代码可用）
        for dataset in WIND_DATASETS:
            _log_extra(conn, dataset, "wind", "skipped", time.time() - t0, why)
        for dataset, (rows, note, stamp) in sorted(src.wind_replay(cfg, str(entry.get("evidence_dir") or "")).items()):
            log_sync(conn, dataset + ".parser", "wind", "ok" if rows else "failed", len(rows), 0.0,
                     "离线真实响应解析自检（响应 %s）：%s" % (stamp, note))
        out["session"] = "skipped: " + why
        return out
    out["session"] = why
    label_code = str(entry.get("label_code", "600519"))
    check_symbols = symbols or [s for s in (normalize_symbol(x) for x in entry.get("check_symbols", [])) if s]
    fetchers = {"wind_lhb": lambda: src.wind_lhb(cfg, sid, label_code),
                "wind_calendar": lambda: src.wind_calendar(cfg, sid),
                "wind_stockcheck": lambda: src.wind_stock_check(cfg, sid, check_symbols),
                "wind_forecast": lambda: src.wind_forecast(cfg, sid, label_code)}
    for dataset, arg, keys, cols, date_cols in WIND_STEPS:
        step_t0 = time.time()
        if arg == "symbols" and not check_symbols:
            out[dataset] = _log_extra(conn, dataset, "wind", "skipped", step_t0,
                                      "wind.check_symbols 未配置且无 --symbols")
            continue
        try:
            rows, note = fetchers[dataset]()
            if not rows:
                out[dataset] = _log_extra(conn, dataset, "wind", "skipped", time.time() - step_t0,
                                          note or "上游返回 0 行")
                continue
            stage = pd.DataFrame(rows)
            exprs = [(c, STRPTIME.format(col=c) if c in date_cols else c) for c in cols]
            out[dataset] = upsert(conn, stage, dataset, keys, exprs, "wind")
            log_sync(conn, dataset, "wind", "ok", out[dataset], time.time() - step_t0, note)
        except src.SourceUnavailable as e:
            out[dataset] = _log_extra(conn, dataset, "wind", "skipped", time.time() - step_t0, e)
        except Exception as e:  # noqa: BLE000
            out[dataset] = _log_extra(conn, dataset, "wind", "failed", time.time() - step_t0, repr(e))
    return out

def sync_extra(conn, cfg, symbols: list[str] | None = None) -> dict:
    """两个无客户端补充源。任一失败只影响自己那条 sync_log，不阻塞 tdx/vipdoc 主链路。"""
    out = {}
    out.update(sync_ths(conn, cfg, symbols))
    out.update(sync_wind(conn, cfg, symbols))
    return out

# ---------------------------------------------------------------- 编排

def last_sync_ts(conn, dataset: str, source: str) -> dt.datetime | None:
    # fetchall 而非 fetchone：fetchone 不消费完整结果集，连接残留未完成结果，后续 register 报 ResourceInUse（实测复现）
    rows = conn.execute("SELECT max(ts) FROM sync_log WHERE dataset=? AND source=?", [dataset, source]).fetchall()
    row = rows[0] if rows else None
    return row[0] if row and row[0] else None


def run(mode: str, cfg, symbols: list[str] | None = None, quiet=False) -> dict:
    import dscore

    conn = dscore.connect_write(cfg)
    out = {}
    try:
        def say(*a):
            if not quiet:
                print("·", *a, flush=True)

        if mode in ("full", "daily"):
            out["instruments"] = sync_instruments(conn, cfg)
            if mode == "full":
                out["daily_vipdoc"] = sync_daily_vipdoc(conn, cfg)
            else:
                since = last_sync_ts(conn, "daily", "vipdoc")
                files = changed_files(cfg, (since or dt.datetime.fromtimestamp(0)).timestamp() - 1)
                out["daily_vipdoc"] = sync_daily_vipdoc(conn, cfg, files=files) if files else 0
                out["daily_tdx"] = sync_daily_tdx_gaps(conn, cfg, None, cfg["daily"].get("gap_limit"))
                out["sector_index"] = sync_sector_index(conn, cfg, symbols or None)
                out["adj_factor"] = sync_adj_factor(conn, cfg, symbols)
            out["financial"] = sync_financial(conn, cfg)
            n, err = sync_realtime(conn, cfg)
            out["realtime"] = {"rows": n, "error": err}
            out.update(sync_extra(conn, cfg, symbols))
        elif mode == "realtime":
            n, err = sync_realtime(conn, cfg)
            out["realtime"] = {"rows": n, "error": err}
        elif mode == "minute":
            out["minute_vipdoc"] = sync_minute_vipdoc(conn, cfg)
        elif mode == "minute_live":
            out["minute_live"] = sync_minute_live(conn, cfg, symbols or [])
        elif mode == "adj":
            out["adj_factor"] = sync_adj_factor(conn, cfg, symbols)
        elif mode == "sector_index":
            out["sector_index"] = sync_sector_index(conn, cfg, symbols or None)
        elif mode in ("ths", "wind", "extra"):
            if mode == "ths":
                out.update(sync_ths(conn, cfg, symbols))
            elif mode == "wind":
                out.update(sync_wind(conn, cfg, symbols))
            else:
                out.update(sync_extra(conn, cfg, symbols))
        else:
            raise SystemExit(f"未知模式: {mode}")
        for key, val in out.items():
            say(key, val)
    except BaseException:
        # 异常路径先回滚（autocommit 下为空操作），避免未提交事务与残留结果随连接关闭
        try:
            conn.rollback()
        except Exception:  # noqa: BLE000
            pass
        raise
    finally:
        conn.close()
    return out


def loop(cfg) -> None:
    import dscore

    interval = int(cfg.get("loop", {}).get("realtime_interval_sec", 30))
    daily_at = str(cfg.get("loop", {}).get("daily_at", "15:10"))
    hh, mm = (int(x) for x in daily_at.split(":"))
    done_day = None
    print(f"[sync] loop 常驻：快照每 {interval}s，每日增量 {daily_at}（Ctrl+C 退出）", flush=True)
    while True:
        now = dt.datetime.now()
        if now.weekday() < 5 and (now.hour, now.minute) >= (hh, mm) and done_day != now.date():
            try:
                run("daily", cfg)
                done_day = now.date()
            except Exception as e:  # noqa: BLE000
                print("[sync] 增量失败:", e, flush=True)
        try:
            conn = dscore.connect_write(cfg)
            try:
                n, err = sync_realtime(conn, cfg)
            finally:
                conn.close()
            print(f"[{now:%H:%M:%S}] 快照 {n} 行 {err or ''}", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"[{now:%H:%M:%S}] 快照失败: {e}", flush=True)
        time.sleep(interval)


def main() -> int:
    ap = argparse.ArgumentParser(description="local_datasource 采集入库器")
    ap.add_argument("--full", action="store_true", help="instruments + vipdoc 全历史日线 + 财务 + 快照")
    ap.add_argument("--daily", action="store_true", help="增量：变化文件 + 协议补缺口 + 除权因子 + 快照")
    ap.add_argument("--realtime", action="store_true", help="只刷 realtime_snapshot")
    ap.add_argument("--minute", action="store_true", help="vipdoc .lc5 批量入库（5m）")
    ap.add_argument("--minute-live", action="store_true", help="协议拉 1m 入库（需 --symbols）")
    ap.add_argument("--adj", action="store_true", help="只算除权因子")
    ap.add_argument("--sector-index", action="store_true",
                    help="88 段板块指数（880/881.SH）日K：清脏 + 增量入库（可 --symbols 过滤）")
    ap.add_argument("--loop", action="store_true", help="常驻模式")
    ap.add_argument("--ths", action="store_true", help="同花顺无客户端：快照 + 概念板块入库")
    ap.add_argument("--wind", action="store_true", help="万得无客户端 REST：龙虎榜/日历/体检/预告入库")
    ap.add_argument("--extra", action="store_true", help="--ths + --wind 一起跑")
    ap.add_argument("--symbols", default="", help="逗号分隔，如 600519.SH,000001.SZ")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    cfg = load_config()
    symbols = [s for s in (normalize_symbol(x) for x in args.symbols.split(",") if x.strip()) if s]
    if args.loop:
        loop(cfg)
        return 0
    mode = ("full" if args.full else "daily" if args.daily else "realtime" if args.realtime
            else "minute" if args.minute else "minute_live" if args.minute_live
            else "adj" if args.adj else "extra" if args.extra
            else "sector_index" if args.sector_index
            else "ths" if args.ths else "wind" if args.wind else "")
    if not mode:
        ap.print_help()
        return 2
    if mode == "minute_live" and not symbols:
        print("需 --symbols", file=sys.stderr)
        return 2
    run(mode, cfg, symbols, quiet=args.quiet)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
