# -*- coding: utf-8 -*-
"""local_datasource 服务层：FastAPI 127.0.0.1:3021，tickflow 自定义数据源五端点 + /healthz。

原则：只读 DuckDB（每次请求一条短连接，见 DESIGN §0 文件锁实测）；
唯一例外是 realtime 超龄时进程内直连 7709 刷新一次（结果只进内存，不回写库）。
取不到一律 {"data": [], "error": "..."}，不编造。
"""
from __future__ import annotations

import datetime as dt
import sys
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).resolve().parent))

import sources as src                                     # noqa: E402
from dscore import (clean, connect_read, load_config,      # noqa: E402
                    normalize_symbols, parse_date_arg)

CFG = load_config()
app = FastAPI(title="local_datasource", version="1.0", docs_url=None, redoc_url=None)

FINANCIAL_COLUMNS = {
    "metrics": ["eps", "eps_deducted", "retained_per_share", "bvps",
                "cap_reserve_per_share", "roe", "ocf_per_share"],
    "income": ["revenue", "operating_cost", "net_profit", "net_profit_attrib"],
    "balance_sheet": ["cash", "total_assets", "total_liab", "equity"],
    "cash_flow": ["ocf_net", "icf_net", "fcf_net"],
    "shares": ["total_share", "float_share"],
}

_LIVE_CACHE: dict = {"rows": [], "ts": 0.0, "error": None}


class BatchBody(BaseModel):
    symbols: list[str] = []
    start_time: str | None = None
    end_time: str | None = None
    asset_type: str | None = None
    period: str | None = None
    table: str | None = None
    latest: bool = True


def _placeholders(n: int) -> str:
    return ", ".join("?" * n)


_BUSY_HINTS = ("db busy", "cannot open file", "being used by another process")


def _is_busy(err: str | None) -> bool:
    e = (err or "").lower()
    return any(h in e for h in _BUSY_HINTS)


def _symbols(body: BatchBody) -> tuple[list[str], list[str]]:
    return normalize_symbols(body.symbols[: int(CFG.get("request", {}).get("max_symbols", 2000))])


def _window(body: BatchBody) -> tuple[str | None, str | None]:
    start = parse_date_arg(body.start_time)
    end = parse_date_arg(body.end_time)
    return (start.isoformat() if start else None, end.isoformat() if end else None)


def _query(sql: str, params: list, date_keys=(), datetime_keys=(), busy_503: bool = False) -> tuple[list[dict], str | None]:
    try:
        conn = connect_read(CFG)
    except Exception as e:  # noqa: BLE000
        if busy_503 and _is_busy(str(e)):
            # 静默返回空数组会被上层当成「源里没有这只票」, 一定要报错让调用方重试
            raise HTTPException(status_code=503, detail=str(e)) from e
        return [], str(e)
    try:
        cur = conn.execute(sql, params)
        cols = [d[0] for d in cur.description]
        out = []
        for raw in cur.fetchall():
            rec = {}
            for key, val in zip(cols, raw, strict=False):
                if isinstance(val, dt.datetime) and key in datetime_keys:
                    val = val.strftime("%Y-%m-%d %H:%M:%S")
                elif isinstance(val, (dt.date, dt.datetime)):
                    val = val.strftime("%Y-%m-%d")
                rec[key] = clean(val)
            out.append(rec)
        return out, None
    except Exception as e:  # noqa: BLE000
        return [], str(e)
    finally:
        conn.close()


def _note(errs: list[str | None]) -> str | None:
    return "; ".join(str(e) for e in errs if e) or None


def _empty_note(errs: list[str | None], rows, what: str) -> str | None:
    """铁律：上游取不到 = 空数组 + error，不能静默空。"""
    if rows:
        return _note(errs)
    msgs = [e for e in errs if e]
    return "; ".join(msgs) if msgs else f"no data: {what}"


def _sanitize_ohlc(rows: list[dict]) -> tuple[list[dict], int]:
    """OHLC 包络一致性修正：low/high 夹回四价包络内（通达信 8800 系板块指数早期脏K）。

    ponytail: 仅机械包络修正，不造价格；若需源头级修复应在 sync.py 落库前做。
    """
    fixed = 0
    for r in rows:
        vals = [v for v in (r.get("open"), r.get("high"), r.get("low"), r.get("close"))
                if isinstance(v, (int, float))]
        if len(vals) < 2:
            continue
        lo, hi = min(vals), max(vals)
        l, h = r.get("low"), r.get("high")
        if isinstance(l, (int, float)) and l > lo:
            r["low"] = lo
            fixed += 1
        if isinstance(h, (int, float)) and h < hi:
            r["high"] = hi
            fixed += 1
    return rows, fixed


# ---------------------------------------------------------------- 端点

@app.get("/healthz")
def healthz():
    rows, err = _query(
        "SELECT (SELECT count(*) FROM instruments) AS instruments, "
        "       (SELECT count(*) FROM kline_daily) AS kline_daily_rows, "
        "       (SELECT count(*) FROM kline_minute) AS kline_minute_rows, "
        "       (SELECT count(*) FROM adj_factor) AS adj_factor_rows, "
        "       (SELECT count(*) FROM financial_report) AS financial_rows, "
        "       (SELECT count(*) FROM realtime_snapshot) AS snapshot_rows, "
        "       (SELECT max(snap_time) FROM realtime_snapshot) AS snapshot_time", [],
        datetime_keys=("snapshot_time",))
    rec = rows[0] if rows else {}
    age = None
    snap_time = rec.get("snapshot_time")
    if snap_time:
        try:
            age = round((dt.datetime.now() - dt.datetime.strptime(snap_time, "%Y-%m-%d %H:%M:%S")).total_seconds(), 1)
        except ValueError:
            age = None
    return {"ok": err is None, "db": CFG["db_path"], "error": err,
            "snapshot_age_sec": age, "live_cache_age_sec": round(time.time() - _LIVE_CACHE["ts"], 1) if _LIVE_CACHE["ts"] else None,
            **{k: clean(v) for k, v in rec.items()}}


@app.post("/daily")
def daily(body: BatchBody):
    symbols, unresolved = _symbols(body)
    if not symbols:
        return {"data": [], "error": "no recognizable symbols"}
    start, end = _window(body)
    max_rows = int(CFG.get("request", {}).get("max_rows", 200000))
    conds, params = [f"symbol IN ({_placeholders(len(symbols))})"], list(symbols)
    if start:
        conds.append("trade_date >= ?")
        params.append(start)
    if end:
        conds.append("trade_date <= ?")
        params.append(end)
    sql = (f"SELECT symbol, trade_date AS \"date\", open, high, low, close, volume, amount FROM kline_daily "
           f"WHERE {' AND '.join(conds)} ORDER BY symbol, trade_date LIMIT {max_rows + 1}")
    rows, err = _query(sql, params, date_keys=("date",), busy_503=True)
    errs = [err]
    rows, fixed = _sanitize_ohlc(rows)
    if fixed:
        errs.append("sanitized %d bars (low/high clamped into OHLC envelope)" % fixed)
    if unresolved:
        errs.append("unresolved symbols: %s" % ",".join(unresolved[:20]))
    if rows and len(rows) > max_rows:
        rows = rows[:max_rows]
        errs.append("truncated at %d rows" % max_rows)
    return {"data": rows, "error": _empty_note(errs, rows, "kline_daily empty for these symbols/window")}


@app.post("/adj_factor")
def adj_factor(body: BatchBody):
    symbols, unresolved = _symbols(body)
    if not symbols:
        return {"data": [], "error": "no recognizable symbols"}
    start, end = _window(body)
    conds, params = [f"symbol IN ({_placeholders(len(symbols))})"], list(symbols)
    if start:
        conds.append("trade_date >= ?")
        params.append(start)
    if end:
        conds.append("trade_date <= ?")
        params.append(end)
    rows, err = _query(f"SELECT symbol, trade_date, ex_factor FROM adj_factor WHERE {' AND '.join(conds)} "
                       f"ORDER BY symbol, trade_date", params, date_keys=("trade_date",), busy_503=True)
    errs = [err]
    if unresolved:
        errs.append("unresolved symbols: %s" % ",".join(unresolved[:20]))
    if not rows:
        errs.append("adj_factor table has no rows for these symbols (run sync.py --adj)")
    return {"data": rows, "error": _empty_note(errs, rows, "adj_factor empty")}


@app.post("/minute")
def minute(body: BatchBody):
    symbols, unresolved = _symbols(body)
    if not symbols:
        return {"data": [], "error": "no recognizable symbols"}
    start, end = _window(body)
    want = (body.period or "1m").lower()
    max_rows = int(CFG.get("request", {}).get("max_rows", 200000))

    def fetch(period: str):
        conds, params = [f"symbol IN ({_placeholders(len(symbols))})", "period = ?"], list(symbols) + [period]
        if start:
            conds.append("bar_time >= ?")
            params.append(start + " 00:00:00")
        if end:
            conds.append("bar_time <= ?")
            params.append(end + " 23:59:59")
        sql = (f"SELECT symbol, bar_time AS \"datetime\", open, high, low, close, volume, amount FROM kline_minute "
               f"WHERE {' AND '.join(conds)} ORDER BY symbol, bar_time LIMIT {max_rows + 1}")
        return _query(sql, params, datetime_keys=("datetime",), busy_503=True)

    rows, err = fetch(want)
    errs = [err]
    if unresolved:
        errs.append("unresolved symbols: %s" % ",".join(unresolved[:20]))
    if not rows and want == "1m":
        rows, err2 = fetch("5m")   # vipdoc 无 .lc1：1m 缺失时退回 5m 真数据，并在 error 标注降级
        if rows:
            errs.append("no 1m rows in db (vipdoc has no .lc1); degraded to real 5m bars")
        elif err2:
            errs.append(err2)
    if rows and len(rows) > max_rows:
        rows = rows[:max_rows]
        errs.append("truncated at %d rows" % max_rows)
    return {"data": rows, "error": _empty_note(errs, rows, "kline_minute empty (run sync.py --minute 或 --minute-live)")}


@app.post("/depth5")
def depth5(body: BatchBody):
    """五档盘口批量快照（7709 裸协议，字段契约 docs/custom-data-source.md §depth5）。"""
    symbols, unresolved = _symbols(body)
    if not symbols:
        return {"data": [], "error": "no recognizable symbols"}
    rows, err = src.tdx_depth5(CFG, symbols)
    return {"data": rows, "error": _empty_note([err], rows, "depth5 snapshot empty (无盘口/休市且主站无快照)")}


@app.post("/full_minute")
def full_minute(body: BatchBody):
    """全市场分钟K修复轮 + 落盘（kline_minute_full，按日增量；字段同 /minute +period）。"""
    symbols, unresolved = _symbols(body)
    if not symbols:
        return {"data": [], "error": "no recognizable symbols"}
    rows, err = src.full_minute_universe(CFG, symbols, body.start_time, body.end_time,
                                         (body.period or "1m").lower())
    return {"data": rows, "error": _empty_note([err], rows, "kline_minute_full empty (休市或缺口待下一轮补齐)")}


@app.get("/realtime")
def realtime(symbols: str | None = None):  # noqa: ARG001 契约要求全市场快照，symbols 忽略
    max_age = float(CFG.get("realtime", {}).get("max_age_sec", 60))
    rows, err = _query("SELECT symbol, name, snap_time, last_price, prev_close, open, high, low, volume, amount, "
                       "change_pct, change_amount, amplitude, turnover_rate FROM realtime_snapshot "
                       "ORDER BY symbol", [], datetime_keys=("snap_time",))
    age = None
    if rows:
        try:
            newest = max(r["snap_time"] for r in rows)
            age = (dt.datetime.now() - dt.datetime.strptime(newest, "%Y-%m-%d %H:%M:%S")).total_seconds()
        except (TypeError, ValueError):
            age = None
    if rows and (age is None or age <= max_age):
        return {"data": rows, "error": err}

    # 快照缺失/超龄 → 进程内直连协议刷新（DESIGN §2；只读服务不回写库）
    if not CFG.get("realtime", {}).get("live_fallback", True):
        return {"data": rows, "error": _note([err, "live_fallback disabled, snapshot stale"]) if rows else _note([err, "snapshot empty and live_fallback disabled"])}
    fresh, live_err = _live_refresh()
    if fresh:
        return {"data": fresh, "error": live_err}
    if rows:
        return {"data": rows, "error": _note([err, "live refresh failed, serving stale snapshot"])}
    return {"data": [], "error": _note([err, live_err, "协议刷新失败且库内无快照"]) or "no data"}


def _live_refresh() -> tuple[list[dict], str | None]:
    if _LIVE_CACHE["rows"] and time.time() - _LIVE_CACHE["ts"] < 60:
        return _LIVE_CACHE["rows"], _LIVE_CACHE["error"]
    universe_rows, err = _query("SELECT symbol, name, market FROM instruments WHERE asset_type = 'stock'", [])
    if not universe_rows:
        return [], _note([err, "instruments 为空，无法构造 universe"])
    fl_rows, _ = _query("SELECT symbol, float_share FROM share_capital "
                        "WHERE report_date = (SELECT max(report_date) FROM share_capital)", [])
    float_shares = {r["symbol"]: r["float_share"] for r in fl_rows}
    names = {r["symbol"]: r["name"] for r in universe_rows}
    codes = [(int(r["market"]) if r["market"] is not None else 0, r["symbol"].split(".")[0]) for r in universe_rows]
    try:
        quotes, partial = src.tdx_quotes_batched(CFG, codes)
    except Exception as e:  # noqa: BLE000
        return [], f"tdx_down 协议不可用: {e}"
    out = []
    for q in quotes:
        code = q.get("code")
        ex = {0: "SZ", 1: "SH", 2: "BJ"}.get(q.get("market"))
        sym = f"{code}.{ex}" if ex else code
        rec = {"symbol": sym, "snap_time": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
               **src.derive_snapshot_fields(q, names.get(sym), float_shares.get(sym))}
        out.append(rec)
    _LIVE_CACHE.update({"rows": out, "ts": time.time(), "error": partial})
    return out, partial


@app.post("/financial")
def financial(body: BatchBody):
    table = (body.table or "").strip().lower()
    cols = FINANCIAL_COLUMNS.get(table)
    if not cols:
        return {"data": [], "error": "unknown table %r; expect one of %s" % (table, sorted(FINANCIAL_COLUMNS))}
    symbols, unresolved = _symbols(body)
    if not symbols:
        return {"data": [], "error": "no recognizable symbols"}
    src_table = "share_capital" if table == "shares" else "financial_report"
    sql = (f"SELECT symbol, report_date, {', '.join(cols)} FROM {src_table} "
           f"WHERE symbol IN ({_placeholders(len(symbols))})")
    params = list(symbols)
    if body.latest:
        sql += " QUALIFY row_number() OVER (PARTITION BY symbol ORDER BY report_date DESC) = 1"
    sql += " ORDER BY symbol, report_date"
    rows, err = _query(sql, params, date_keys=("report_date",), busy_503=True)
    errs = [err]
    if unresolved:
        errs.append("unresolved symbols: %s" % ",".join(unresolved[:20]))
    return {"data": rows, "error": _empty_note(errs, rows, f"financial table '{table}' has no rows for these symbols")}


# ---------------------------------------------------------------- 同花顺板块 (新增, 只读)

_THS_SNAPSHOT_SELECT = ("symbol, ths_code, name, snap_time, last_price, prev_close, open, high, low, "
                        "volume, amount, change_pct, limit_up, limit_down, source, synced_at")
_THS_CONCEPT_SELECT = ("concept_code, concept_name, parent_code, depth, degree, "
                       "concept_degree, market_id, source, synced_at")


@app.get("/concepts")
def concepts():
    """ths_concept 全量。"""
    rows, err = _query(f"SELECT {_THS_CONCEPT_SELECT} FROM ths_concept ORDER BY concept_code", [],
                       datetime_keys=("synced_at",))
    return {"data": rows, "error": _empty_note([err], rows, "ths_concept empty (run sync.py --ths)")}


@app.get("/ths_snapshot")
def ths_snapshot(date: str | None = None):
    """ths_snapshot 按日查询 (snap_time 所在日), 缺省取库内最新一日。"""
    d = parse_date_arg(date) if date else None
    if date and d is None:
        return {"data": [], "error": "bad date %r; expect YYYY-MM-DD" % date}
    if d:
        where, params = "WHERE CAST(snap_time AS DATE) = ?", [d.isoformat()]
    else:
        where = "WHERE CAST(snap_time AS DATE) = (SELECT max(CAST(snap_time AS DATE)) FROM ths_snapshot)"
        params = []
    rows, err = _query(f"SELECT {_THS_SNAPSHOT_SELECT} FROM ths_snapshot {where} ORDER BY symbol", params,
                       datetime_keys=("snap_time", "synced_at"))
    return {"data": rows, "error": _empty_note([err], rows, "ths_snapshot empty (run sync.py --ths)")}


def main() -> None:
    import uvicorn

    uvicorn.run(app, host=CFG.get("host", "127.0.0.1"), port=int(CFG.get("port", 3021)),
                log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
