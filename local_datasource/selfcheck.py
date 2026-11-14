# -*- coding: utf-8 -*-
"""local_datasource 自检：起服务 → 实调五个端点 → 断言字段/量纲/单位 → 打印证据。

用法：
    python selfcheck.py                # 库为空则先 sync --full，再刷 realtime/1m/adj，然后验五端点
    python selfcheck.py --skip-sync    # 库里已有数据，连同步都不跑，只验证服务
    python selfcheck.py --daily        # 额外再跑一次 sync.py --daily（协议补最近日线缺口）
退出码 0 = 全绿；非 0 = 有断言失败（打印失败项）。证据同时写入 data/selfcheck_latest.json。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import datetime as dt
from pathlib import Path

import httpx

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

import sources as src                                                 # noqa: E402
PY = sys.executable
SYMBOLS = ("600519.SH", "000001.SZ")
DAILY_FIELDS = {"symbol", "date", "open", "high", "low", "close", "volume", "amount"}
ADJ_FIELDS = {"symbol", "trade_date", "ex_factor"}
RT_FIELDS = {"symbol", "name", "last_price", "prev_close", "open", "high", "low", "volume"}
MIN_FIELDS = {"symbol", "datetime", "open", "high", "low", "close", "volume", "amount"}
RESULTS: list[dict] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append({"name": name, "ok": bool(ok), "detail": detail})
    print(("  [ok]   " if ok else "  [FAIL] ") + name + ("" if ok else "  -> " + detail))
    return bool(ok)


def sh(args: list[str], timeout: int = 3600) -> int:
    print("  $", " ".join(args), flush=True)
    proc = subprocess.run(args, cwd=str(BASE), timeout=timeout)
    return proc.returncode


def ensure_data(mode: str) -> None:
    """按需 bootstrap + 把自检要用的三件小事刷到最新（秒级），不跑重的 --daily。"""
    from dscore import connect_write, load_config  # noqa: PLC0415

    cfg = load_config()
    Path(cfg["data_dir"]).mkdir(parents=True, exist_ok=True)
    conn = connect_write(cfg)
    try:
        rows = conn.execute("SELECT count(*) FROM kline_daily").fetchone()[0]
        inst = conn.execute("SELECT count(*) FROM instruments").fetchone()[0]
    finally:
        conn.close()
    print(f"[selfcheck] 库内日线 {rows} 行 / instruments {inst} 行 (mode={mode})")
    if rows < 1000 or inst < 1000:
        print("[selfcheck] 库为空/太新，先 bootstrap：sync.py --full")
        sh([PY, "sync.py", "--full"])
    if mode == "bootstrap":
        return
    sh([PY, "sync.py", "--realtime"])
    sh([PY, "sync.py", "--minute-live", "--symbols", ",".join(SYMBOLS)])
    sh([PY, "sync.py", "--adj", "--symbols", ",".join(SYMBOLS)])
    sh([PY, "sync.py", "--extra"])   # 同花顺 + 万得旁路源（universe 走 config）
    if mode == "daily":
        sh([PY, "sync.py", "--daily"])


def start_server() -> subprocess.Popen:
    proc = subprocess.Popen([PY, "server.py"], cwd=str(BASE),
                            stdout=open(BASE / "data" / "server.out.log", "w", encoding="utf-8"),
                            stderr=subprocess.STDOUT)
    deadline = time.time() + 40
    last = None
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"server 启动即退出，code={proc.returncode}，见 data/server.out.log")
        try:
            r = httpx.get(f"{ROOT}/healthz", timeout=3)
            if r.status_code == 200:
                return proc
            last = r.text[:200]
        except Exception as e:  # noqa: BLE000
            last = str(e)
        time.sleep(0.5)
    raise RuntimeError(f"healthz 未就绪: {last}")


def run_checks() -> None:
    print("\n[selfcheck] 1) /healthz")
    h = httpx.get(f"{ROOT}/healthz", timeout=10).json()
    check("healthz ok", h.get("ok") is True, json.dumps(h, ensure_ascii=False)[:300])
    check("healthz 报告日线行数", (h.get("kline_daily_rows") or 0) > 1000, str(h.get("kline_daily_rows")))

    print("[selfcheck] 2) /daily 600519.SH + 000001.SZ（含 symbol 容错 sz000001）")
    body = {"symbols": ["600519.SH", "sz000001", "000001"], "start_time": "2026-01-01T00:00:00",
            "end_time": "2026-11-07T00:00:00"}
    d = httpx.post(f"{ROOT}/daily", json=body, timeout=60).json()
    rows = d.get("data") or []
    check("daily 返回非空", bool(rows), str(d.get("error")))
    check("daily 字段齐全", bool(rows) and DAILY_FIELDS <= set(rows[0]), str(sorted(set(rows[0]) - DAILY_FIELDS) if rows else "no rows"))
    syms = sorted({r["symbol"] for r in rows})
    check("daily symbol 标准化为 CODE.EX", all(len(s.split(".")) == 2 and s.split(".")[1] in ("SH", "SZ", "BJ") for s in syms), str(syms[:6]))
    check("daily 覆盖两只标的", set(syms) >= {"600519.SH", "000001.SZ"}, str(syms))
    check("daily 日期在窗口内", all("2026-01-01" <= r["date"] <= "2026-11-07" for r in rows), min(r["date"] for r in rows) + "~" + max(r["date"] for r in rows) if rows else "")
    ohlc_ok = all(r["high"] >= r["low"] and r["high"] >= r["open"] * 0.99 and r["close"] > 0 for r in rows)
    check("daily OHLC 关系成立", ohlc_ok)
    maoutai = [r for r in rows if r["symbol"] == "600519.SH"]
    check("daily 不复权价纲正确（茅台千元级、平银十元级）",
          bool(maoutai) and 500 < max(r["close"] for r in maoutai) < 5000 and max(r["close"] for r in rows if r["symbol"] == "000001.SZ") < 100,
          f"moutai max close={max((r['close'] for r in maoutai), default=None)}")
    vol_ok = all(r["volume"] is None or r["volume"] >= 0 for r in rows)
    amount_ok = any((r["amount"] or 0) > 1e7 for r in rows)
    check("daily 量额非负且成交额为元量级", vol_ok and amount_ok, str(rows[0] if rows else None))
    lot_check = next((r for r in maoutai if r["volume"] and r["amount"]), None)
    check("daily volume 单位=手（amount/close/100 与 volume 同量级）",
          bool(lot_check) and 0.5 < (lot_check["amount"] / 100.0 / lot_check["close"]) / lot_check["volume"] < 2.0,
          json.dumps(lot_check, ensure_ascii=False) if lot_check else "n/a")
    empty = httpx.post(f"{ROOT}/daily", json={"symbols": ["600519.SH"], "start_time": "2030-01-01",
                                              "end_time": "2030-12-31"}, timeout=30).json()
    check("daily 无数据窗口 → 空数组 + error（不造数）", empty.get("data") == [] and bool(empty.get("error")), json.dumps(empty)[:200])

    print("[selfcheck] 3) /adj_factor")
    a = httpx.post(f"{ROOT}/adj_factor", json={"symbols": list(SYMBOLS), "start_time": "2020-01-01T00:00:00",
                                               "end_time": "2026-11-07T00:00:00"}, timeout=60).json()
    arows = a.get("data") or []
    check("adj_factor 返回非空", bool(arows), str(a.get("error")))
    check("adj_factor 字段齐全", bool(arows) and ADJ_FIELDS <= set(arows[0]), str(sorted(set(arows[0]) - ADJ_FIELDS) if arows else ""))
    check("adj_factor ex_factor>0 且 trade_date 规范",
          all(r["ex_factor"] and r["ex_factor"] > 0 and len(str(r["trade_date"])) == 10 for r in arows),
          json.dumps(arows[:2], ensure_ascii=False))
    check("adj_factor 为个股级单次比值（1~3 之间为主）",
          sum(1 for r in arows if 0.9 < r["ex_factor"] < 3.5) >= len(arows) * 0.9, str(len(arows)) + " 条")

    print("[selfcheck] 4) /realtime 全市场快照")
    r_ = httpx.get(f"{ROOT}/realtime", timeout=120).json()
    rrows = r_.get("data") or []
    check("realtime 全市场行数 > 1000", len(rrows) > 1000, f"{len(rrows)} 行; error={str(r_.get('error'))[:120]}")
    check("realtime 字段齐全", bool(rrows) and RT_FIELDS <= set(rrows[0]), str(sorted(set(rrows[0]) - RT_FIELDS) if rrows else ""))
    have = {row["symbol"] for row in rrows}
    check("realtime 含 600519.SH / 000001.SZ", set(SYMBOLS) <= have, str(list(have)[:5]))
    one = next((row for row in rrows if row["symbol"] == "600519.SH"), None)
    check("realtime 600519 有价量", bool(one) and (one.get("last_price") or 0) > 0 and (one.get("volume") or 0) > 0,
          json.dumps(one, ensure_ascii=False)[:220])
    pct_ok = all(abs(row["change_pct"]) < 0.35 for row in rrows if row.get("change_pct") is not None and row["symbol"].split(".")[1] in ("SH", "SZ"))
    check("realtime change_pct 小数制（|值|<0.35）", pct_ok,
          str([row["change_pct"] for row in rrows[:5]]))
    ext_ok = all(len(row["symbol"].split(".")) == 2 and row["symbol"].split(".")[1] in ("SH", "SZ", "BJ") for row in rrows)
    check("realtime symbol 标准化", ext_ok)

    print("[selfcheck] 5) /minute")
    m = httpx.post(f"{ROOT}/minute", json={"symbols": list(SYMBOLS), "start_time": "2026-10-19T00:00:00",
                                           "end_time": "2026-11-08T00:00:00", "asset_type": "stock",
                                           "period": "1m"}, timeout=120).json()
    mrows = m.get("data") or []
    check("minute 返回非空", bool(mrows), str(m.get("error")))
    check("minute 字段齐全", bool(mrows) and MIN_FIELDS <= set(mrows[0]), str(sorted(set(mrows[0]) - MIN_FIELDS) if mrows else ""))
    check("minute datetime 格式 YYYY-MM-DD HH:MM:SS",
          bool(mrows) and all(len(str(r["datetime"])) == 19 and str(r["datetime"])[10] == " " for r in mrows[:50]),
          str(mrows[0]["datetime"]) if mrows else "")
    minutes = {int(str(r["datetime"])[14:16]) for r in mrows if r["symbol"] == "600519.SH"}
    check("minute 是 1m 粒度（出现非 5 分钟整数倍的分钟）",
          bool(minutes - {0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55}),
          "minutes=%s" % sorted(minutes)[:12])
    check("minute 覆盖两只标的",
          {r["symbol"] for r in mrows} >= set(SYMBOLS), str(sorted({r["symbol"] for r in mrows}))[:120])
    # 量纲防回归：分钟成交量之和（手）应与同日日线成交量（手）一致
    dv = {r["date"]: r["volume"] for r in rows if r["symbol"] == "600519.SH" and r["volume"]}
    mv: dict[str, float] = {}
    for r in mrows:
        if r["symbol"] == "600519.SH" and r.get("volume") is not None:
            mv[str(r["datetime"])[:10]] = mv.get(str(r["datetime"])[:10], 0.0) + r["volume"]
    pairs = sorted(set(dv) & set(mv))
    ratios = [(d, mv[d] / dv[d]) for d in pairs if dv[d]]
    check("minute volume 单位=手（sum(1m) 与日线 volume 同日一致，容差 30%）",
          bool(ratios) and all(0.7 < rt < 1.3 for _, rt in ratios),
          json.dumps([(d, round(rt, 4)) for d, rt in ratios], ensure_ascii=False)[:200])

    print("[selfcheck] 5b) /depth5 五档盘口（盘中实时数据；休市回最后快照，允许空）")
    d5_resp = httpx.post(f"{ROOT}/depth5", json={"symbols": list(SYMBOLS) + ["920000.BJ"]}, timeout=60)
    check("depth5 HTTP 200", d5_resp.status_code == 200, str(d5_resp.status_code) + " " + d5_resp.text[:200])
    d5 = d5_resp.json()
    drows = d5.get("data") or []
    if drows:
        check("depth5 行含契约字段 symbol/asks/bids", all({"symbol", "asks", "bids"} <= set(r) for r in drows),
              str(sorted(set(drows[0]) - {"symbol", "asks", "bids"})))
        ok_shape = all(isinstance(r["asks"], list) and isinstance(r["bids"], list)
                       and 0 < len(r["asks"]) <= 5 and 0 < len(r["bids"]) <= 5
                       and all(len(lv) == 2 and lv[0] > 0 and lv[1] >= 0 for lv in r["asks"] + r["bids"])
                       for r in drows)
        check("depth5 asks/bids 为 [[价,量]×≤5] 且价>0 量≥0（手）", ok_shape,
              json.dumps(drows[0], ensure_ascii=False)[:220])
        check("depth5 平铺列 bid_price1/ask_vol1 存在", all("bid_price1" in r and "ask_vol1" in r for r in drows),
              str(sorted(drows[0])[:14]))
        mo = next((r for r in drows if r["symbol"] == "600519.SH"), None)
        check("depth5 600519 价纲正确（千元级）", bool(mo) and any(500 < lv[0] < 5000 for lv in mo["bids"] + mo["asks"]),
              json.dumps(mo, ensure_ascii=False)[:200] if mo else "no row")
        check("depth5 买一 ≤ 卖一（同一快照）",
              bool(mo) and (not mo["bids"] or not mo["asks"] or mo["bids"][0][0] <= mo["asks"][0][0]),
              json.dumps(mo, ensure_ascii=False)[:200] if mo else "no row")
    else:
        check("depth5 休市空数据 PASS（error 说明存在）", bool(d5.get("error")), json.dumps(d5, ensure_ascii=False)[:200])

    print("[selfcheck] 5c) /full_minute 全量分钟修复轮 + 落盘（近 6 个自然日窗口）")
    today = dt.date.today()
    win = {"symbols": list(SYMBOLS),
           "start_time": (today - dt.timedelta(days=6)).isoformat(),
           "end_time": today.isoformat()}
    fm_resp = httpx.post(f"{ROOT}/full_minute", json=win, timeout=150)
    check("full_minute HTTP 200", fm_resp.status_code == 200, str(fm_resp.status_code) + " " + fm_resp.text[:200])
    fm = fm_resp.json()
    frows = fm.get("data") or []
    if frows:
        check("full_minute 字段同 minute（+period）", MIN_FIELDS <= set(frows[0]),
              str(sorted(set(frows[0]) - MIN_FIELDS)))
        check("full_minute datetime 北京墙钟格式",
              all(len(str(r["datetime"])) == 19 and str(r["datetime"])[10] == " " for r in frows[:50]),
              str(frows[0]["datetime"]))
        check("full_minute period ∈ {1m,5m}（协议=1m / lc5=5m）",
              all(r.get("period") in ("1m", "5m") for r in frows),
              str(sorted({r.get("period") for r in frows})))
        check("full_minute 量额非负", all((r["volume"] or 0) >= 0 and (r["amount"] or 0) >= 0 for r in frows))
        check("full_minute 覆盖两只标的", {r["symbol"] for r in frows} >= set(SYMBOLS),
              str(sorted({r["symbol"] for r in frows})))
        fm2 = httpx.post(f"{ROOT}/full_minute", json=win, timeout=150).json()
        check("full_minute 二次调用幂等（行数不减少，历史日不重算）",
              len(fm2.get("data") or []) >= len(frows), f"{len(frows)} -> {len(fm2.get('data') or [])}")
        dup = db_rows("SELECT count(*) n FROM (SELECT symbol, period, bar_time, count(*) c "
                      "FROM kline_minute_full GROUP BY symbol, period, bar_time HAVING c > 1) t")
        check("full_minute 落盘 PK 幂等无重复", dup and dup[0]["n"] == 0, json.dumps(dup))
    else:
        check("full_minute 空数据 PASS（error 说明存在）", bool(fm.get("error")), json.dumps(fm, ensure_ascii=False)[:200])

    print("[selfcheck] 6) /financial")
    f = httpx.post(f"{ROOT}/financial", json={"table": "metrics", "symbols": list(SYMBOLS), "latest": True}, timeout=60).json()
    frows = f.get("data") or []
    check("financial metrics 非空", bool(frows), str(f.get("error")))
    check("financial 映射出 symbol", bool(frows) and "symbol" in frows[0])
    check("financial 含 report_date 与 eps/bvps/roe",
          bool(frows) and {"report_date", "eps", "bvps", "roe"} <= set(frows[0]), str(sorted(frows[0]) if frows else ""))
    mt = next((r for r in frows if r["symbol"] == "600519.SH"), None)
    check("financial 600519 eps>0 且量纲合理", bool(mt) and 1 < (mt.get("eps") or 0) < 200, json.dumps(mt, ensure_ascii=False)[:200])
    sh_rows = httpx.post(f"{ROOT}/financial", json={"table": "shares", "symbols": ["600519.SH"], "latest": True}, timeout=60).json().get("data") or []
    check("financial shares 股本 1e8~1e11",
          bool(sh_rows) and 1e8 < (sh_rows[0].get("total_share") or 0) < 1e11, json.dumps(sh_rows[:1], ensure_ascii=False)[:200])
    bad = httpx.post(f"{ROOT}/financial", json={"table": "nope", "symbols": ["600519.SH"]}, timeout=30).json()
    check("financial 未知表名 → 空数组 + error", bad.get("data") == [] and bool(bad.get("error")), json.dumps(bad)[:160])

    print("[selfcheck] 7) 反编造：不存在的标的")
    ghost = httpx.post(f"{ROOT}/daily", json={"symbols": ["999999.SZ"], "start_time": "2026-01-01",
                                              "end_time": "2026-11-07"}, timeout=30).json()
    check("未知 symbol → 空数组", ghost.get("data") == [], json.dumps(ghost)[:200])


# ---------------------------------------------------------------- 旁路源（同花顺 / 万得）

def db_rows(sql: str, params: tuple = ()) -> list[dict]:
    """自检直接查库（旁路源不占 tickflow 五端点，见 DESIGN §2）。只读短连接，与服务层互不阻塞。"""
    from dscore import connect_read, load_config  # noqa: PLC0415

    conn = connect_read(load_config())
    try:
        cur = conn.execute(sql, list(params))
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]
    finally:
        conn.close()


def last_sync(dataset: str) -> dict | None:
    rows = db_rows("SELECT status, rows, message FROM sync_log WHERE dataset=? ORDER BY seq DESC LIMIT 1",
                   (dataset,))
    return rows[0] if rows else None


def check_ths() -> None:
    print("\n[selfcheck] 8) 同花顺无客户端源（ths_snapshot / ths_concept）")
    try:
        ths = db_rows("SELECT * FROM ths_snapshot WHERE symbol IN (?, ?)", tuple(SYMBOLS))
    except Exception as e:  # noqa: BLE000
        check("ths_snapshot 可读", False, repr(e)[:200])
        return
    log = last_sync("ths_snapshot")
    check("ths_snapshot 有行", len(ths) > 0, json.dumps(log, ensure_ascii=False)[:260])
    check("ths 覆盖 600519.SH/000001.SZ", {r["symbol"] for r in ths} >= set(SYMBOLS),
          str(sorted(r["symbol"] for r in ths)))
    tdx = {r["symbol"]: r for r in
           db_rows("SELECT symbol, last_price, volume, amount FROM realtime_snapshot WHERE symbol IN (?, ?)",
                   tuple(SYMBOLS))}
    ths_by = {r["symbol"]: r for r in ths}
    pairs = [(sym, ths_by[sym], tdx[sym]) for sym in sorted(tdx) if sym in ths_by]
    check("ths 快照可与 tdx_down 快照配对", len(pairs) == len(SYMBOLS), str([p[0] for p in pairs]))
    diffs = [(s, a["last_price"], b["last_price"]) for s, a, b in pairs
             if a["last_price"] and b["last_price"] and abs(a["last_price"] - b["last_price"]) / b["last_price"] > 0.02]
    check("ths 现价与 tdx_down 一致（相对差 ≤2%）", bool(pairs) and not diffs, json.dumps(diffs, default=str)[:240])
    ratios = [(s, round(a["volume"] / b["volume"], 4)) for s, a, b in pairs if a["volume"] and b["volume"]]
    check("ths volume 单位=手（与 tdx_down 同日比值 ≈1）", bool(ratios) and all(0.95 < r < 1.05 for _, r in ratios),
          json.dumps(ratios)[:240])
    concepts = db_rows("SELECT count(*) n FROM ths_concept")[0]["n"]
    clog = last_sync("ths_concept")
    check("ths_concept 有行或有明确 skipped 原因",
          concepts > 0 or (clog and clog["status"] == "skipped" and len(str(clog["message"])) > 4),
          json.dumps({"rows": concepts, "log": clog}, ensure_ascii=False)[:260])
    conv = [(src.ths_to_code("600519.SH"), src.ths_to_symbol("hs_920000", "", "151"),
             src.ths_to_symbol("hs_300750", "HS_stock_gem"))]
    check("ths 代码互转（hs_ ↔ CODE.EX，沪/深/北）",
          conv[0][0] == "hs_600519" and conv[0][1] == "920000.BJ" and conv[0][2] == "300750.SZ", str(conv))


def check_wind() -> None:
    print("[selfcheck] 9) 万得无客户端 REST（wind_lhb / wind_calendar / wind_stockcheck / wind_forecast）")
    try:
        tables = {r["table_name"] for r in db_rows(
            "SELECT table_name FROM information_schema.tables WHERE table_name LIKE 'wind_%'")}
    except Exception as e:  # noqa: BLE000
        check("wind 表可读", False, repr(e)[:200])
        return
    check("wind 五表建表（含 0102001 留位表）",
          {"wind_lhb", "wind_calendar", "wind_stockcheck", "wind_forecast", "wind_moneyflow"} <= tables,
          str(sorted(tables)))
    for table in ("wind_lhb", "wind_calendar", "wind_stockcheck", "wind_forecast"):
        n = db_rows(f"SELECT count(*) n FROM {table}")[0]["n"]          # noqa: B950, S608 名字来自白名单
        log = last_sync(table)
        ok = n > 0 or (log and log["status"] in ("skipped", "failed") and len(str(log["message"])) > 4)
        check(f"{table} 行数>0 或有明确 skipped/failed 原因", ok,
              json.dumps({"rows": n, "log": log}, ensure_ascii=False)[:300])
    parsed = db_rows("SELECT dataset, rows, message FROM sync_log WHERE dataset LIKE 'wind_%.parser' "
                     "AND status = 'ok' ORDER BY seq DESC LIMIT 4")
    check("wind 解析器对真实响应用例通过（离线自检，会话不可用时仍守映射）", len(parsed) == 4,
          json.dumps(parsed, ensure_ascii=False)[:300])
    known = "81265723D521548DA3460E223E502F60"      # §9.1 实测 200 请求里的 checkKey
    got = src.wind_check_key("600519.SH", "20261106", 100820805, "test")
    check("wind checkKey 公式（MD5 大写，seed=test）", got == known, "%s != %s" % (got, known))
    mf = last_sync("wind_moneyflow")
    check("0102001 资金流按约定不再请求（表留位）",
          "wind_moneyflow" in tables and not (mf and mf["status"] == "ok"),
          json.dumps(mf, ensure_ascii=False)[:200])


def run_extra_checks() -> None:
    """旁路源：同花顺 / 万得不占 tickflow 五端点，直接查库并与 tdx_down 交叉校验。"""
    check_ths()
    check_wind()


ROOT = ""


def main() -> int:
    global ROOT
    mode = "quick"
    if "--skip-sync" in sys.argv:
        mode = "bootstrap"          # 库已有数据，连 realtime/1m 都不刷
    if "--daily" in sys.argv:
        mode = "daily"
    cfg = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
    ROOT = f"http://{cfg['host']}:{cfg['port']}"
    print(f"[selfcheck] python={PY}\n[selfcheck] service={ROOT}  vipdoc={cfg['vipdoc_dir']}")
    ensure_data(mode)
    proc = start_server()
    code = 1
    try:
        run_checks()
        run_extra_checks()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    passed = sum(1 for r in RESULTS if r["ok"])
    print("\n" + "=" * 72)
    print(f"[selfcheck] {passed}/{len(RESULTS)} 项通过")
    for r in RESULTS:
        if not r["ok"]:
            print("  FAILED:", r["name"], "|", r["detail"][:300])
    out = Path(cfg["data_dir"]) / "selfcheck_latest.json"
    out.write_text(json.dumps({"time": time.strftime("%F %T"), "root": ROOT,
                               "passed": passed, "total": len(RESULTS), "checks": RESULTS},
                              ensure_ascii=False, indent=2), encoding="utf-8")
    print("[selfcheck] 证据写入:", out)
    code = 0 if passed == len(RESULTS) else 1
    return code


if __name__ == "__main__":
    raise SystemExit(main())
