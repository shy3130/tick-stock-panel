# -*- coding: utf-8 -*-
"""取数层：vipdoc 离线文件直读（优先） + tdx_down 裸协议 7709 直连（补充） + 同花顺/万得无客户端通道。

- 不重写协议：行情/代码表/除权事件全部 import tdx_down（config.tdx_down_path 注入 sys.path）。
- 铁律：只用 vipdoc 文件 + 7709 裸协议 + 无客户端 HTTP/TCP 通道，不涉及任何客户端 / TQ / 17709。
- 同花顺/万得的登录与会话铸造**不在本仓库实现**：只引用兄弟仓库已验证的纯协议脚本
  （ths-data `mint_session.py`、wind-data `cosmos_client.py`），凭据留在本机 secrets，不打印、不入库。
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import struct
import sys
import subprocess
import threading
import time
import datetime as dt

import numpy as np
import pandas as pd

from dscore import (connect_read, connect_write, infer_exchange, log_sync,
                    normalize_symbol, parse_date_arg, symbol_parts)

DAY_DTYPE = np.dtype([("d", "<u4"), ("o", "<u4"), ("h", "<u4"), ("l", "<u4"), ("c", "<u4"),
                      ("amt", "<f4"), ("vol", "<u4"), ("r", "<u4")])
LC_DTYPE = np.dtype([("d", "<u2"), ("t", "<u2"), ("o", "<f4"), ("h", "<f4"), ("l", "<f4"),
                     ("c", "<f4"), ("amt", "<f4"), ("vol", "<u4"), ("r", "<u4")])
VIP_DIR = {"sh": "SH", "sz": "SZ", "bj": "BJ"}

# gpcw 中文字段表约定：名称表第 k 项 == 记录数组第 k-1 个 float（标定见 DESIGN §0）
FINANCIAL_FIELDS = {
    "eps": 1, "eps_deducted": 2, "retained_per_share": 3, "bvps": 4,
    "cap_reserve_per_share": 5, "roe": 6, "ocf_per_share": 7, "cash": 8,
    "total_assets": 40, "total_liab": 63, "equity": 72,
    "revenue": 74, "operating_cost": 75, "net_profit": 95, "net_profit_attrib": 96,
    "ocf_net": 107, "icf_net": 119, "fcf_net": 128,
}
SHARE_FIELDS = {"total_share": 238, "float_share": 239}


# ================================================================ vipdoc

def vipdoc_dir(cfg: dict) -> str:
    return cfg["vipdoc_dir"]


def list_files(cfg: dict, folder: str, ext: str, symbols=None) -> list[tuple[str, str]]:
    """[(symbol, path)]，folder ∈ lday|fzline|minline；symbol 由文件名推得。"""
    out = []
    for sub, ex in VIP_DIR.items():
        for path in sorted(glob.glob(os.path.join(vipdoc_dir(cfg), sub, folder, "*." + ext))):
            code = os.path.basename(path)[2:8]
            if len(code) != 6 or not code.isdigit():
                continue
            sym = code + "." + ex
            if symbols and sym not in symbols:
                continue
            out.append((sym, path))
    return out


def read_day_file(path: str) -> np.ndarray:
    """32B 定长记录；尾部残字节丢弃（DESIGN §5）。"""
    n = os.path.getsize(path) // 32
    if n <= 0:
        return np.empty(0, dtype=DAY_DTYPE)
    return np.fromfile(path, dtype=DAY_DTYPE, count=n)


def day_to_stage(sym: str, arr: np.ndarray) -> dict:
    """.day -> 统一列：价格 ÷100，成交量 股→手 ÷100，成交额保持元。"""
    return {
        "symbol": sym,
        "d": arr["d"].astype(np.int64),
        "open": arr["o"].astype(np.float64) / 100.0,
        "high": arr["h"].astype(np.float64) / 100.0,
        "low": arr["l"].astype(np.float64) / 100.0,
        "close": arr["c"].astype(np.float64) / 100.0,
        "amount": arr["amt"].astype(np.float64),
        "volume": arr["vol"].astype(np.float64) / 100.0,
    }


def lc5_to_stage(sym: str, arr: np.ndarray) -> dict:
    """.lc5 -> 统一列：价格已是元，成交量 股→手；ts 为 'YYYY-MM-DD HH:MM:SS'。"""
    dh = arr["d"].astype(np.int64)
    years = 2004 + (dh >> 11)
    rem = dh & 0x7FF
    minutes = arr["t"].astype(np.int64)
    ts = ["%04d-%02d-%02d %02d:%02d:00" % (y, m, d, hh, mm)
          for y, m, d, hh, mm in zip(years, rem // 100, rem % 100, minutes // 60, minutes % 60, strict=True)]
    return {
        "symbol": sym, "ts": ts,
        "open": arr["o"].astype(np.float64), "high": arr["h"].astype(np.float64),
        "low": arr["l"].astype(np.float64), "close": arr["c"].astype(np.float64),
        "amount": arr["amt"].astype(np.float64), "volume": arr["vol"].astype(np.float64) / 100.0,
    }


def gpcw_periods(cfg: dict) -> list[tuple[str, str]]:
    """[(report_date, path)] 升序；跳过未发布的占位包（实测 20B / 35KB）。"""
    min_size = int(cfg.get("financial", {}).get("min_size", 1_000_000))
    out = []
    for path in sorted(glob.glob(os.path.join(vipdoc_dir(cfg), "cw", "gpcw*.dat"))):
        if os.path.getsize(path) < min_size:
            continue
        m = re.search(r"gpcw(\d{8})\.dat", os.path.basename(path))
        if m:
            out.append((m.group(1), path))
    return out


def read_gpcw(path: str) -> tuple[int, list[str], dict[str, np.ndarray]]:
    """gpcw .dat -> (report_date, codes, {输出列名: 与 codes 等长的 float64 数组})。"""
    with open(path, "rb") as fh:
        buf = fh.read()
    header = struct.unpack("<hI1H3L", buf[:20])
    report_date, max_count, report_size = header[1], header[2], header[4]
    n_fields = report_size // 4
    item_size = struct.calcsize("<6s1c1L")
    seen, codes, offsets = set(), [], []
    for i in range(max_count):
        code, _ch, off = struct.unpack_from("<6s1c1L", buf, 20 + i * item_size)
        text = code.decode("gbk", "ignore").strip().strip("\x00")
        if len(text) == 6 and text.isdigit() and text not in seen:   # 包内重复代码只取首次出现
            seen.add(text)
            codes.append(text)
            offsets.append(off)
    rows = np.empty((len(codes), n_fields), dtype="<f4")
    for i, off in enumerate(offsets):
        rows[i] = np.frombuffer(buf, dtype="<f4", count=n_fields, offset=off)
    columns = {}
    for name, k in {**FINANCIAL_FIELDS, **SHARE_FIELDS}.items():
        idx = k - 1
        if 0 <= idx < n_fields:
            col = rows[:, idx].astype(np.float64)
            col[np.abs(col) > 1e30] = np.nan          # 异常哨兵值置空，不折算成 0
            columns[name] = col
    return int(report_date), codes, columns


# ================================================================ tdx_down 协议

_TDX: dict | bool | None = None


def tdx(cfg: dict) -> dict | None:
    """惰性 import tdx_down；不可用返回 None（由调用方回退）。"""
    global _TDX
    if not cfg.get("tdx", {}).get("enabled", True):
        return None
    if _TDX is not None:
        return _TDX or None
    _TDX = False
    try:
        path = cfg.get("tdx_down_path")
        if path and path not in sys.path:
            sys.path.insert(0, path)
        from tdx_down import market as tdx_market, quotes as tdx_quotes  # noqa: PLC0415
        try:
            from tdx_down import index_bars as tdx_index_bars  # noqa: PLC0415
        except Exception:  # noqa: BLE001   旧版 tdx_down 无此模块
            tdx_index_bars = None
        _TDX = {"market": tdx_market, "quotes": tdx_quotes, "index_bars": tdx_index_bars}
    except Exception as e:  # noqa: BLE000
        sys.stderr.write("[tdx] tdx_down 不可用: %s\n" % e)
    return _TDX or None


def _servers(cfg: dict):
    raw = cfg.get("tdx", {}).get("hq_servers") or []
    return [(str(h), int(p)) for h, p in raw] or None


def tdx_code_list(cfg: dict, markets=(0, 1)) -> list[tuple[int, str]]:
    mod = tdx(cfg)
    if not mod:
        raise RuntimeError("tdx_down 不可用")
    return mod["market"].code_list(markets=markets, kind="stock", servers=_servers(cfg))


def tdx_quotes_batched(cfg: dict, codes: list[tuple[int, str]]) -> tuple[list[dict], str | None]:
    """全市场批量报价。单批失败只跳过该批并在 error 说明，不做任何补数。

    实测（2026-11-14）：北交 (market 2) 代码与沪深混批会整批失败（坏码毒化），
    曾导致每轮 ~400 只沪深标的永远刷不上 → 沪深 / 北交分组各自分批。
    """
    mod = tdx(cfg)
    if not mod:
        raise RuntimeError("tdx_down 不可用")
    api = tdx_connect(cfg)
    batch = int(cfg.get("tdx", {}).get("quote_batch", 80))
    groups = ([c for c in codes if c[0] != 2], [c for c in codes if c[0] == 2])
    rows, failed = [], 0
    try:
        for group in groups:
            for i in range(0, len(group), batch):
                try:
                    rows.extend(api.get_security_quotes(group[i:i + batch]) or [])
                except Exception:  # noqa: BLE000
                    failed += 1
    finally:
        api.disconnect()
    return rows, ("%d 个报价批次失败已跳过" % failed if failed else None)


def tdx_names(cfg: dict, markets=(0, 1)) -> dict[tuple[int, str], str]:
    """(market, code) -> 名称。失败返回已得部分。"""
    mod = tdx(cfg)
    if not mod:
        return {}
    api = tdx_connect(cfg)
    out: dict[tuple[int, str], str] = {}
    try:
        for m in markets:
            cnt = api.get_security_count(m) or 0
            for start in range(0, cnt, 1000):
                for it in api.get_security_list(m, start) or []:
                    out[(m, it["code"])] = (it.get("name") or "").strip()
    except Exception:  # noqa: BLE000
        pass
    finally:
        api.disconnect()
    return out


def tdx_connect(cfg: dict):
    """复用一条 7709 连接（批量入库时用，避免每只重连）。"""
    mod = tdx(cfg)
    if not mod:
        raise RuntimeError("tdx_down 不可用")
    return mod["quotes"]._hq_api(_servers(cfg))


def tdx_bars(cfg: dict, symbol: str, period: str = "day", count: int = 800,
             start: str = "", end: str = "", api=None) -> list[dict]:
    """协议 K 线（amount=元）。period: day|1min|5min。

    vol 单位按周期不同（实测标定，见 DESIGN 0）：日线=手；分钟线=股。
    本函数**不做换算**，保持协议原值；统一换算由调用方（sync.py）负责。
    """
    mod = tdx(cfg)
    if not mod:
        raise RuntimeError("tdx_down 不可用")
    market, code = symbol_parts(symbol)
    own = api is None
    api = api or tdx_connect(cfg)
    try:
        ib = mod.get("index_bars")
        # 指数码（SH 000/880/881/999、SZ 399、BJ 899）：响应带 up/down 家数字段，
        # 股票解析器自第 2 根错位 4 字节 → 负价垃圾；走 index_bars 双解析修复。
        # 统一判定走 is_index_symbol（与 tdx_down.index_bars 同步，见下），不再散落前缀。
        if ib and is_index_symbol(symbol):
            return ib.fetch(api, market, code, period, count, start, end)
        return mod["quotes"].fetch(api, market, code, period, count, start, end)
    finally:
        if own:
            api.disconnect()


def tdx_xdxr_events(cfg: dict, symbol: str, api=None) -> list[dict]:
    """除权除息事件（category==1）。"""
    mod = tdx(cfg)
    if not mod:
        raise RuntimeError("tdx_down 不可用")
    market, code = symbol_parts(symbol)
    own = api is None
    api = api or tdx_connect(cfg)
    try:
        return mod["market"]._xdxr_events(api, market, code)
    finally:
        if own:
            api.disconnect()


def derive_snapshot_fields(q: dict, name: str | None, float_share: float | None) -> dict:
    """报价 -> realtime 契约字段；change_pct / amplitude / turnover_rate 小数制。"""
    price, prev, high, low = q.get("price"), q.get("last_close"), q.get("high"), q.get("low")
    vol, amount = q.get("vol"), q.get("amount")
    change_pct = change_amount = amplitude = turnover = None
    if price and prev:
        change_amount = round(price - prev, 4)
        change_pct = round((price - prev) / prev, 6)
        if high and low:
            amplitude = round((high - low) / prev, 6)
    if vol and float_share:
        turnover = round(float(vol) * 100.0 / float(float_share), 6)     # 手→股 ÷ 流通股本
    return {
        "name": name or None, "last_price": price, "prev_close": prev,
        "open": q.get("open"), "high": high, "low": low, "volume": vol, "amount": amount,
        "change_pct": change_pct, "change_amount": change_amount,
        "amplitude": amplitude, "turnover_rate": turnover,
    }


# ================================================================ 指数/股票统一判定

# 指数类代码前缀（按交易所后缀）。与 tdx_down.index_bars.is_index_symbol 保持同步
# （两处任一改动必须同步另一处）。000xxx.SH 是指数、000xxx.SZ 是股票，必须按后缀区分。
_INDEX_PREFIX_BY_SUFFIX = {"SH": ("000", "880", "881", "999"), "SZ": ("399",), "BJ": ("899",)}

def is_index_symbol(symbol: str) -> bool:
    """统一指数判定 —— tickflow 侧权威副本（tdx_down.index_bars.is_index_symbol 同步）。
    quotes.fetch / tdx_bars 路由 / sync.classify / local_import 分流共用同一口径。
    无后缀时只按前缀可唯一判定的段（88/999/399/899）判定；000 歧义按股票处理。"""
    s = (symbol or "").strip().upper()
    code, _, ex = s.partition(".")
    prefixes = _INDEX_PREFIX_BY_SUFFIX.get(ex)
    if prefixes:
        return code.startswith(prefixes)
    return code.startswith(("880", "881", "999", "399", "899"))


# ================================================================ 五档盘口（7709 裸协议同族）
# 实测（2026-11-13/14，hermes data_client.get_depth 同族参考）：get_security_quotes
# 回 bid1-5/ask1-5 价量；沪深 market 0/1 混批稳定；北交所走 market 2 但部分服务器/
# 代码不回，且一个坏码会毒化整批 → BJ 单独分批 + 退单票隔离。休市时段主站回最后一笔
# 快照（周六仍回周五收盘五档，与 realtime 行为一致），无盘口的代码整行跳过不造 0。

def tdx_depth5(cfg: dict, symbols: list[str]) -> tuple[list[dict], str | None]:
    """五档盘口批量。行 = {symbol, datetime, servertime, asks, bids, bid_price1..5,
    bid_vol1..5, ask_price1..5, ask_vol1..5}；asks/bids = [[价,量(手)]×≤5]，
    卖一至卖五 / 买一至买五（契约 docs/custom-data-source.md §depth5），平铺列附加。
    盘口是盘中实时数据无历史，没有可给即整行跳过；源不可用抛异常由路由层转 error。
    """
    mod = tdx(cfg)
    if not mod:
        raise SourceUnavailable("tdx_down 不可用")
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    main, bj = [], []                       # 沪深混批 / 北交单批（实测混 market2 整批失败）
    for sym in symbols:
        market, code = symbol_parts(sym)
        (bj if market == 2 else main).append((market, code, sym))
    api = tdx_connect(cfg)
    rows: list[dict] = []
    stats = {"failed": 0, "skipped": 0}
    batch = int(cfg.get("tdx", {}).get("quote_batch", 80))

    def _levels(raw) -> list[list[float]]:
        return [[float(p), float(v)] for p, v in raw if p is not None and v is not None and p > 0]

    def _collect(quotes, chunk) -> None:
        by_code = {(q.get("market"), q.get("code")): q for q in quotes}
        for m, c, sym in chunk:
            qq = by_code.get((m, c))
            if not qq:
                continue
            bids = [(qq.get(f"bid{k}"), qq.get(f"bid_vol{k}")) for k in range(1, 6)]
            asks = [(qq.get(f"ask{k}"), qq.get(f"ask_vol{k}")) for k in range(1, 6)]
            lv_b, lv_a = _levels(bids), _levels(asks)
            if not lv_b and not lv_a:       # 停牌/无盘口：无五档可给，不编 0
                stats["skipped"] += 1
                continue
            row = {"symbol": sym, "datetime": now, "servertime": qq.get("servertime"),
                   "bids": lv_b, "asks": lv_a}
            for k, (p, v) in enumerate(bids, 1):
                ok = p is not None and v is not None and p > 0
                row[f"bid_price{k}"] = float(p) if ok else None
                row[f"bid_vol{k}"] = float(v) if ok else None
            for k, (p, v) in enumerate(asks, 1):
                ok = p is not None and v is not None and p > 0
                row[f"ask_price{k}"] = float(p) if ok else None
                row[f"ask_vol{k}"] = float(v) if ok else None
            rows.append(row)

    try:
        for i in range(0, len(main), batch):
            try:
                _collect(api.get_security_quotes([(m, c) for m, c, _ in main[i:i + batch]]) or [],
                         main[i:i + batch])
            except Exception:               # noqa: BLE001 单批失败只跳过
                stats["failed"] += 1
        for i in range(0, len(bj), batch):
            chunk = bj[i:i + batch]
            try:
                quotes = api.get_security_quotes([(m, c) for m, c, _ in chunk]) or []
            except Exception:               # noqa: BLE001
                quotes = []
                stats["failed"] += 1
            if quotes:
                _collect(quotes, chunk)
                continue
            for m, c, sym in chunk:         # BJ 坏码毒化整批（实测）→ 退单票隔离
                time.sleep(0.05)
                try:
                    _collect(api.get_security_quotes([(m, c)]) or [], [(m, c, sym)])
                except Exception:           # noqa: BLE001
                    stats["failed"] += 1
    finally:
        api.disconnect()
    notes = []
    if stats["failed"]:
        notes.append("%d 个盘口批次失败已跳过" % stats["failed"])
    if stats["skipped"]:
        notes.append("%d 只无盘口已跳过" % stats["skipped"])
    return rows, ("; ".join(notes) or None)


# ================================================================ 全量分钟（落盘 kline_minute_full）
# /full_minute 修复轮：DB 已落盘的历史日不重算（按日增量）；当日（工作日）走 7709
# 协议 1min 全天重拉（PK 幂等 upsert）；历史日 vipdoc .lc5 直读优先（文件覆盖该日
# 才用，5m 真数据，period='5m'），协议兜底。窗口按本地工作日枚举，节假日源返回空
# 不落库不造数；单请求预算内拉不完的缺口留待下一轮（不阻塞分批返回）。

def _fm_lc5_day(cfg: dict, symbol: str, day: dt.date) -> list[dict]:
    """vipdoc .lc5 单日直读；文件不存在或未覆盖该日返回 []。"""
    ex, code = symbol.split(".")
    path = os.path.join(vipdoc_dir(cfg), ex.lower(), "fzline", "%s%s.lc5" % (ex.lower(), code))
    if not os.path.exists(path):
        return []
    n = os.path.getsize(path) // 32
    if n <= 0:
        return []
    arr = np.fromfile(path, dtype=LC_DTYPE, count=n)
    dh = arr["d"].astype(np.int64)
    ymd = (2004 + (dh >> 11)) * 10000 + ((dh & 0x7FF) // 100) * 100 + ((dh & 0x7FF) % 100)
    arr = arr[ymd == int(day.strftime("%Y%m%d"))]
    if not arr.size:
        return []
    stage = lc5_to_stage(symbol, arr)
    return [{"symbol": symbol, "period": "5m",
             "bar_time": dt.datetime.strptime(ts, "%Y-%m-%d %H:%M:%S"),
             "trade_date": day,
             "open": float(stage["open"][i]), "high": float(stage["high"][i]),
             "low": float(stage["low"][i]), "close": float(stage["close"][i]),
             "volume": float(stage["volume"][i]), "amount": float(stage["amount"][i])}
            for i, ts in enumerate(stage["ts"])]


def rows_of_full_minute(cfg: dict, symbols: list[str], start, end) -> list[dict]:
    """kline_minute_full 窗口读回（JSON 行，datetime 北京墙钟字符串，同 /minute 形状+period）。"""
    conn = connect_read(cfg)
    try:
        try:
            ph = ", ".join("?" * len(symbols))
            max_rows = int(cfg.get("request", {}).get("max_rows", 200000))
            cur = conn.execute(
                f"SELECT symbol, period, bar_time, open, high, low, close, volume, amount FROM kline_minute_full "
                f"WHERE symbol IN ({ph}) AND bar_time >= ? AND bar_time <= ? ORDER BY symbol, bar_time LIMIT {max_rows + 1}",
                list(symbols) + [f"{start} 00:00:00", f"{end} 23:59:59"])
            out = []
            for sym, per, bt, o, h, l, c, v, a in cur.fetchall():
                out.append({"symbol": sym, "period": per, "datetime": bt.strftime("%Y-%m-%d %H:%M:%S"),
                            "open": clean_num(o), "high": clean_num(h), "low": clean_num(l),
                            "close": clean_num(c), "volume": clean_num(v), "amount": clean_num(a)})
            return out[:max_rows]
        except Exception:                   # noqa: BLE001 表未建 = 无数据（DDL 随首次写创建）
            return []
    finally:
        conn.close()


def clean_num(value):
    """float NaN/Inf -> None（不编 0），其余原样。"""
    if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
        return None
    return value


def full_minute_universe(cfg: dict, symbols: list[str], start, end,
                         period: str = "1m") -> tuple[list[dict], str | None]:
    """全市场分钟K修复轮 + 落盘。返回 (rows, note)，rows 字段同 /minute（+period）。"""
    today = dt.date.today()
    start = parse_date_arg(start) or today
    end = parse_date_arg(end) or today
    max_span = int(cfg.get("full_minute", {}).get("max_span_days", 30))
    if end < start or (end - start).days > max_span:
        return [], "window %s~%s 不合法或超过 %d 天" % (start, end, max_span)
    days = [start + dt.timedelta(days=i) for i in range((end - start).days + 1)]
    days = [d for d in days if d.weekday() < 5]     # 工作日历：节假日源回空不落库
    if not days:
        return [], "window %s~%s 无工作日（休市）" % (start, end)
    proto = "5min" if str(period or "").lower() == "5m" else "1min"
    label = "5m" if proto == "5min" else "1m"
    have: set[tuple[str, dt.date]] = set()
    conn = connect_read(cfg)
    try:
        try:
            ph = ", ".join("?" * len(symbols))
            have = {(s, d) for s, d in conn.execute(
                f"SELECT symbol, CAST(bar_time AS DATE) FROM kline_minute_full WHERE symbol IN ({ph})",
                list(symbols)).fetchall()}
        except Exception:                   # noqa: BLE001 表未建 = 全部缺口（首次冷启动）
            have = set()
    finally:
        conn.close()
    # 当日盘中增长 → 工作日当天始终重拉（幂等）；历史日只补缺口（增量按日追加不重算）
    missing = [(s, d) for d in days for s in symbols if (s, d) not in have or d == today]
    budget = float(cfg.get("full_minute", {}).get("fetch_budget_sec", 90))
    pause_every = int(cfg.get("full_minute", {}).get("pause_every", 50))
    pause_sec = float(cfg.get("full_minute", {}).get("pause_sec", 0.25))
    deadline, api, fetched, pending = time.time() + budget, None, [], 0
    t0 = time.time()
    try:
        for i, (sym, day) in enumerate(missing):
            if time.time() >= deadline:
                pending = len(missing) - i
                break
            rows_day: list[dict] = []
            source = "vipdoc"
            if day < today:
                rows_day = _fm_lc5_day(cfg, sym, day)   # 已归一（价/手），直接落
            if not rows_day:
                source = "tdx_down"
                if api is None:
                    api = tdx_connect(cfg)
                bars: list[dict] = []
                try:
                    bars = tdx_bars(cfg, sym, proto, 300, start=day.strftime("%Y%m%d"),
                                    end=day.strftime("%Y%m%d"), api=api)
                except Exception:           # noqa: BLE001 单只失败只跳过，不拖垮整批
                    bars = []
                ymd = day.strftime("%Y%m%d")
                for b in bars:
                    if str(b.get("date")) != ymd:   # 协议窗过滤兜底（只落窗口内真数据）
                        continue
                    rows_day.append({"symbol": sym, "period": label,
                                     "bar_time": dt.datetime.strptime(f"{b['date']} {b['time']}", "%Y%m%d %H:%M"),
                                     "trade_date": day,
                                     "open": b["open"], "high": b["high"], "low": b["low"], "close": b["close"],
                                     # 实测标定（DESIGN 0）：分钟协议 vol 单位=股 → 统一手
                                     "volume": (b["vol"] or 0) / 100.0,
                                     "amount": b["amount"], "source": source})
            fetched.extend(rows_day)
            if (i + 1) % pause_every == 0:
                time.sleep(pause_sec)
    finally:
        if api is not None:
            api.disconnect()
    if fetched:
        stage = pd.DataFrame(fetched)
        wconn = connect_write(cfg)
        try:
            wconn.register("fm_stage", stage)
            wconn.execute("INSERT OR REPLACE INTO kline_minute_full "
                          "(symbol, period, bar_time, trade_date, open, high, low, close, volume, amount, source, synced_at) "
                          "SELECT symbol, period, bar_time, trade_date, open, high, low, close, volume, amount, source, now() "
                          "FROM fm_stage")
            wconn.unregister("fm_stage")
            log_sync(wconn, "full_minute", source, "partial" if pending else "ok",
                     len(fetched), time.time() - t0,
                     "%d 组 (symbol, day)，period=%s%s" % (len(missing), label,
                                                           f"，budget 剩 {pending} 组留待下轮" if pending else ""))
        finally:
            wconn.close()
    notes = [f"fetch budget {budget:.0f}s 已到，{pending} 组 (symbol, day) 留待下一轮"] if pending else []
    return rows_of_full_minute(cfg, symbols, start, end), ("; ".join(notes) or None)


# ================================================================ 同花顺（无客户端 HTTP）
# 实测链路（勿重新逆向）：session.json(纯协议 RSA 登录产物) → docookie2.php 换全域 SSO cookie
# → d.10jqka.com.cn / basic.10jqka.com.cn 各数据域，UA=Mozilla/4.0 + Referer=www.10jqka.com.cn。


class SourceUnavailable(RuntimeError):
    """上游凭据/会话不可用：调用方记 sync_log=skipped，不阻塞其它源，不造数。"""


THS_HEADERS = {"User-Agent": "Mozilla/4.0", "Referer": "http://www.10jqka.com.cn/", "Accept": "*/*"}
# 交易所判定：marketid 17=沪 33=深 151=北（实测），marketType 后缀作二级回退，最后回退本地前缀规则。
THS_MARKET_ID = {"17": "SH", "33": "SZ", "151": "BJ"}
THS_MARKET_TYPE = {"sh": "SH", "sz": "SZ", "gem": "SZ", "bj": "BJ"}
# realhead 字段号（实测 600519/000001/300750/920000 与 tdx_down 快照逐项对齐）
THS_FIELD = {"last": "10", "prev_close": "6", "open": "7", "high": "8", "low": "9",
             "volume": "13", "amount": "19", "limit_up": "69", "limit_down": "70"}
_THS_COOKIE_CACHE: dict = {}
_THS_LOCK = threading.Lock()


def opt(cfg: dict, name: str) -> dict:
    return (cfg.get("optional_sources") or {}).get(name) or {}


def ths_to_code(symbol: str) -> str:
    """'600519.SH' -> 'hs_600519'（沪深北统一 hs_ 前缀，实测）。"""
    code = str(symbol or "").split(".")[0].strip()
    if len(code) != 6 or not code.isdigit():
        raise ValueError("symbol 无法转同花顺代码: %r" % symbol)
    return "hs_" + code


def ths_to_symbol(code: str, market_type: str = "", market_id: str = "") -> str | None:
    """'hs_600519' + 'HS_stock_sh' / marketid -> '600519.SH'；识别不了返回 None。"""
    raw = re.sub(r"^(hs|HS)_", "", str(code or "").strip())
    digits = re.sub(r"\D", "", raw)
    if len(digits) != 6:
        return None
    ex = THS_MARKET_ID.get(str(market_id or "").strip())
    if not ex:
        suffix = str(market_type or "").rsplit("_", 1)[-1].lower()
        if suffix in ("sh", "sz", "gem", "bj"):
            ex = THS_MARKET_TYPE[suffix]
    return f"{digits}.{ex or infer_exchange(digits)}"


def _ths_num(value):
    """同花顺数值字段 -> float；空串与占位 '-1' 一律 None（不猜 0）。"""
    text = str(value if value is not None else "").strip().replace(",", "")
    if not text or text in ("-1", "-1.0", "-1.00"):
        return None
    try:
        out = float(text)
    except ValueError:
        return None
    return None if out != out or out in (float("inf"), float("-inf")) else out


def _ths_parse_time(text):
    """'2026-11-08 10:33:33 北京时间' / '2026-11-06 15:30' -> datetime；失败 None。"""
    m = re.search(r"(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}:\d{2}(?::\d{2})?))?", str(text or ""))
    if not m:
        return None
    hm = m.group(2) or "00:00:00"
    if len(hm) == 5:                                  # '15:30' -> '15:30:00'
        hm += ":00"
    try:
        return dt.datetime.strptime(f"{m.group(1)} {hm}", "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _ths_session(entry: dict) -> dict | None:
    path = os.path.abspath(str(entry.get("session_file") or ""))
    if not entry.get("session_file") or not os.path.exists(path):
        return None
    try:
        sess = json.loads(open(path, encoding="utf-8").read())
    except Exception:  # noqa: BLE000
        return None
    return sess if sess.get("sessionid") and sess.get("userid") else None


def _ths_hours_left(sess: dict) -> float:
    stamp = _ths_parse_time(sess.get("expires"))
    return ((stamp - dt.datetime.now()).total_seconds() / 3600.0) if stamp else -1.0


def _ths_mint(entry: dict) -> dict | None:
    """续票：引用 ths-data 的纯协议 RSA 登录脚本（子进程，不 import 其客户端、不复制代码）。"""
    script = str(entry.get("mint_script") or "")
    if not script or not os.path.exists(script):
        raise SourceUnavailable("未配置/未找到同花顺出票脚本 mint_session.py")
    proc = subprocess.run([sys.executable, script], cwd=os.path.dirname(script),
                          capture_output=True, text=True,
                          timeout=float(entry.get("mint_timeout_sec", 120)))
    sess = _ths_session(entry)
    if sess and _ths_hours_left(sess) > 0:
        return sess
    # 脚本只打印长度/前缀，不含凭据全文；仍截断后再写日志
    tail = ((proc.stdout or "") + (proc.stderr or "")).strip().replace("\n", " ")[-180:]
    raise SourceUnavailable("同花顺续票失败(exit=%s): %s" % (proc.returncode, tail or "无输出"))


def ths_cookie(cfg: dict, force: bool = False) -> str:
    """sessionid → docookie2.php 全域 SSO cookie（仿写 ths_data.get_auth_cookie()）。"""
    entry = opt(cfg, "ths")
    if not entry.get("enabled"):
        raise SourceUnavailable("config.optional_sources.ths.enabled=false")
    with _THS_LOCK:
        sess = _ths_session(entry)
        if sess is None:
            sess = _ths_mint(entry)
        elif force or _ths_hours_left(sess) < float(entry.get("refresh_hours", 2)):
            sess = _ths_mint(entry) or sess
        if not sess:
            raise SourceUnavailable("同花顺 session.json 不可用（出票失败）")
        sid, uid = str(sess["sessionid"]), str(sess["userid"])
        ttl = float(entry.get("cookie_ttl_sec", 600))
        cache = _THS_COOKIE_CACHE
        if not force and cache.get("sid") == sid and time.time() - cache.get("ts", 0) < ttl:
            return cache["value"]
        base = "@#!rsa_version!#@=default_5; @#!sessionid!#@=%s; @#!userid!#@=%s" % (sid, uid)
        try:
            import httpx

            resp = httpx.get(entry.get("sso_url", "http://upass.10jqka.com.cn/docookie2.php"),
                             params={"userid": uid, "sessionid": sid,
                                     "signvalid": entry.get("signvalid", "")},
                             headers={"Cookie": base, **THS_HEADERS},
                             timeout=float(entry.get("timeout_sec", 15)), follow_redirects=True)
        except Exception as e:  # noqa: BLE000
            raise SourceUnavailable("docookie2.php 请求失败: %r" % (e,)) from e
        if resp.status_code != 200:
            raise SourceUnavailable("docookie2.php HTTP %d" % resp.status_code)
        extra = "; ".join(v.split(";")[0] for k, v in resp.headers.items() if k.lower() == "set-cookie")
        value = base + ("; " + extra if extra else "")
        cache.update({"sid": sid, "value": value, "ts": time.time()})
        return value


def _ths_jsonpx(text: str) -> dict:
    """'quotebridge_v2_realhead_hs_600519_last(({...}))' -> dict。"""
    m = re.search(r"\((\{.*\})\)?\s*;?\s*$", text or "", re.S)
    if not m:
        raise SourceUnavailable("非 JSONP 响应: %s" % (text or "")[:120])
    return json.loads(m.group(1))


def _ths_get(cfg: dict, url: str, cookie: str | None, client=None):
    """单发 GET（401/403 → 强刷 cookie 重试一次）。批量调用请传同一个 client 复用连接。"""
    import httpx

    own = client is None
    client = client or httpx.Client(headers=THS_HEADERS, follow_redirects=True,
                                    timeout=float(opt(cfg, "ths").get("timeout_sec", 15)))
    try:
        resp = client.get(url, headers={"Cookie": cookie or ""})
        if resp.status_code in (401, 403):
            resp = client.get(url, headers={"Cookie": ths_cookie(cfg, force=True)})
        return resp
    finally:
        if own:
            client.close()


def ths_snapshot(cfg: dict, symbols: list[str]) -> tuple[list[dict], str]:
    """realhead 快照。单只失败只计数跳过，不补数（返回 (rows, note)）。"""
    entry = opt(cfg, "ths")
    tpl = entry.get("snapshot_url", "https://d.10jqka.com.cn/v2/realhead/{code}/last.js")
    cookie = ths_cookie(cfg)
    rows, failed = [], 0
    import httpx

    with httpx.Client(headers=THS_HEADERS, follow_redirects=True,
                      timeout=float(entry.get("timeout_sec", 15))) as client:      # 连接复用，200 只 ≈1 分钟
        for sym in symbols:
            try:
                resp = _ths_get(cfg, tpl.format(code=ths_to_code(sym)), cookie, client)
                if resp.status_code != 200:
                    raise SourceUnavailable("HTTP %d" % resp.status_code)
                items = _ths_jsonpx(resp.text).get("items") or {}
                last, prev = _ths_num(items.get(THS_FIELD["last"])), _ths_num(items.get(THS_FIELD["prev_close"]))
                vol = _ths_num(items.get(THS_FIELD["volume"]))
                rows.append({
                    "symbol": ths_to_symbol(items.get("5") or ths_to_code(sym), items.get("marketType"),
                                            items.get("marketid")) or sym,
                    "ths_code": ths_to_code(sym),
                    "name": (items.get("name") or "").strip() or None,
                    # updateTime = 行情时刻（闭市时是最后成交时刻）；time = 回包生成时刻，只作兜底。
                    "snap_time": _ths_parse_time(items.get("updateTime")) or _ths_parse_time(items.get("time")),
                    "last_price": last, "prev_close": prev,
                    "open": _ths_num(items.get(THS_FIELD["open"])), "high": _ths_num(items.get(THS_FIELD["high"])),
                    "low": _ths_num(items.get(THS_FIELD["low"])),
                    "volume": None if vol is None else vol / 100.0,      # 实测单位=股 → 手
                    "amount": _ths_num(items.get(THS_FIELD["amount"])),   # 元
                    "change_pct": round((last - prev) / prev, 6) if last is not None and prev else None,
                    "limit_up": _ths_num(items.get(THS_FIELD["limit_up"])),
                    "limit_down": _ths_num(items.get(THS_FIELD["limit_down"])),
                })
            except Exception:  # noqa: BLE000
                failed += 1
    note = "%d/%d 只请求失败已跳过" % (failed, len(symbols)) if failed else "universe %d" % len(symbols)
    if not rows and failed:
        raise SourceUnavailable("同花顺快照全部失败（%d 只）" % failed)
    return rows, note


def ths_concepts(cfg: dict) -> tuple[list[dict], str]:
    """概念板块树（total_list）展平：{concept_code, concept_name, parent_code, depth, ...}。"""
    entry = opt(cfg, "ths")
    resp = _ths_get(cfg, entry.get("concept_url", ""), ths_cookie(cfg))
    if resp.status_code != 200:
        raise SourceUnavailable("概念板块 HTTP %d" % resp.status_code)
    body = json.loads(resp.text)
    if int(body.get("status_code", -1)) != 0:
        raise SourceUnavailable("概念板块 status_code=%s %s" % (body.get("status_code"), body.get("status_msg")))
    out: list[dict] = []

    def walk(nodes, depth: int, parent: str):
        for node in nodes or []:
            code = str(node.get("index_code") or "").strip()
            if not code:
                continue
            out.append({"concept_code": code, "concept_name": node.get("concept_name"),
                        "parent_code": parent, "depth": depth, "degree": node.get("degree"),
                        "concept_degree": node.get("concept_degree"),
                        "market_id": str(node.get("market_id") or "")})
            walk(node.get("children_concepts"), depth + 1, code)

    walk(body.get("data"), 0, "")
    if not out:
        raise SourceUnavailable("概念板块返回 0 条")
    return out, "概念 %d 个（含子概念）" % len(out)

# ================================================================ 万得（无客户端 REST）
# 实测模板（wmstock_api.md §8.1 / §9.1）：会话头 windsessionid=<Sky sessionId>，
# POST {strategyservice|conversionservice}/app/expoHttp(.htm|/{cmd})，信封 resultCode∈{"0","200"}。
# 0102001 资金流 = 账号权益死锁，代码里不发（表留位，见 DESIGN §8-9）。

WIND_CLIENT_INFO = {"appType": "210", "clientType": "210", "appVersion": "8.2.0", "channelCode": "0"}
WIND_SID_RE = re.compile(r"[0-9a-f]{32}")


def wind_check_key(wind_code: str, trade_date: str, user_id, seed: str) -> str:
    """checkKey = MD5(windCode + tradeDate + userId + seed) 大写十六进制（§9.1 实锤）。

    目前只被 0102001（权益死锁、禁止再试）使用；公式留此并由 selfcheck 用实测向量守住。
    """
    raw = "%s%s%s%s" % (wind_code, trade_date, user_id, seed)
    return hashlib.md5(raw.encode()).hexdigest().upper()


def _wind_headers(entry: dict, sid: str) -> dict:
    return {"User-Agent": entry.get("user_agent", "okhttp/4.9.3"),
            "windsessionid": sid, "Cookie": "windsessionid=" + sid}


def _wind_enabled(cfg: dict) -> dict:
    entry = opt(cfg, "wind")
    if not entry.get("enabled"):
        raise SourceUnavailable("config.optional_sources.wind.enabled=false")
    return entry


def _wind_sid_files(entry: dict) -> list[str]:
    files = entry.get("session_files") or ([entry.get("session_file")] if entry.get("session_file") else [])
    out: list[str] = []
    for pattern in files:
        out.extend(sorted(glob.glob(str(pattern))))
    return out


def _read_json(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE000
        return None


def wind_cached_sids(cfg: dict) -> list[str]:
    """从 runtime 会话文件里取候选 sid（不打印值）。"""
    entry = _wind_enabled(cfg)
    out = []
    for path in _wind_sid_files(entry):
        data = _read_json(path)
        if not data:
            continue
        for value in data.values():
            if isinstance(value, str) and WIND_SID_RE.fullmatch(value) and value not in out:
                out.append(value)
    return out


def wind_request(cfg: dict, sid: str, service: str, cmd: str, param: dict,
                 form_extra: dict | None = None, with_client_info: bool = True) -> dict:
    """expoHttp 一发。401/403=会话问题(SourceUnavailable)，其它错误抛 RuntimeError。"""
    import httpx

    entry = _wind_enabled(cfg)
    base = entry.get("base_url", "https://wmstock.wind.com.cn").rstrip("/")
    if service == "conversionservice":
        url = base + entry.get("conversion_path", "/conversionservice/app/expoHttp.htm")
    else:
        url = base + entry.get("strategy_path", "/strategyservice/app/expoHttp") + "/" + cmd
    form = {"cmdCode": cmd, "param": json.dumps(param, ensure_ascii=False)}
    if with_client_info:
        form["clientInfo"] = json.dumps(entry.get("client_info", WIND_CLIENT_INFO), ensure_ascii=False)
    form.update(form_extra or {})
    resp = httpx.post(url, headers=_wind_headers(entry, sid), data=form,
                      timeout=float(entry.get("timeout_sec", 25)))
    if resp.status_code in (401, 403):
        raise SourceUnavailable("wind 会话拒绝 HTTP %d %s" % (resp.status_code, resp.text[:120]))
    if resp.status_code != 200:
        raise RuntimeError("wind %s HTTP %d %s" % (cmd, resp.status_code, resp.text[:160]))
    body = json.loads(resp.text)
    if str(body.get("resultCode")) not in ("0", "200"):
        raise RuntimeError("wind %s resultCode=%s %s" % (cmd, body.get("resultCode"),
                                                         str(body.get("resultMessage"))[:120]))
    return body


def wind_alive(cfg: dict, sid: str) -> bool:
    """0501001 会话活性（只判 HTTP 层，200=会话有效）。"""
    try:
        wind_request(cfg, sid, "strategyservice", "0501001",
                     {"stockCode": "600519.SH", "version": 7},
                     form_extra={"sessionId": sid}, with_client_info=False)
    except SourceUnavailable:
        return False
    except Exception:  # noqa: BLE000  业务层报错但会话已通过 = 活性可用
        return True
    return True


def wind_mint(cfg: dict) -> str | None:
    """重铸会话：引用 wind-data 的 cosmos_client.py（纯协议 TCP 握手），从 run log 取 SESSION ID。

    带冷却（mint_cooldown_sec）：铸造失败时不每次同步都重打上游。
    """
    entry = _wind_enabled(cfg)
    script = str(entry.get("mint_script") or "")
    if not script or not os.path.exists(script):
        raise SourceUnavailable("未配置/未找到 wind 会话铸造脚本 cosmos_client.py")
    script = os.path.abspath(script)
    # cosmos_client.py 把 run log 写在 <wind 仓库根>/runtime/logs/cosmos_client_run1（src/scripts 上两级）
    logs = str(entry.get("mint_log_dir") or
                os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(script))),
                             "runtime", "logs", "cosmos_client_run1"))
    state_path = os.path.join(cfg["data_dir"], "wind_mint_state.json")
    cooldown = float(entry.get("mint_cooldown_sec", 1800))
    if os.path.exists(state_path) and time.time() - os.path.getmtime(state_path) < cooldown:
        prev = _read_json(state_path) or {}
        raise SourceUnavailable("%ds 冷却内不重铸（上次 %s：%s）"
                                % (cooldown, prev.get("ts"), prev.get("reason")))
    py = str(entry.get("mint_python") or sys.executable)
    try:
        proc = subprocess.run([py, script], cwd=os.path.dirname(script),
                              capture_output=True, text=True,
                              timeout=float(entry.get("mint_timeout_sec", 120)))
        rc, err = proc.returncode, (proc.stderr or proc.stdout or "")
    except OSError as e:
        rc, err = -1, repr(e)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    files = sorted(glob.glob(os.path.join(logs, "run_*.log")), key=os.path.getmtime, reverse=True)
    sid, reason = None, "exit=%s %s" % (rc, err.strip().replace("\n", " ")[-160:])
    if files:
        text = open(files[0], encoding="utf-8", errors="replace").read()
        hit = re.search(r"SESSION ID = ([0-9a-f]{32})", text)
        sid = hit.group(1) if hit else None
        if not sid:
            why = re.search(r"(Session Auth fail[^\n]*|Auth.{0,4}Fail|login failed[^\n]*)", text)
            if why:
                reason = why.group(1)[:160]
    if not sid:
        os.makedirs(cfg["data_dir"], exist_ok=True)
        json.dump({"ts": stamp, "reason": reason}, open(state_path, "w", encoding="utf-8"))
        raise SourceUnavailable("cosmos_client 重铸未得会话：%s" % reason)
    cache = str(entry.get("session_file") or "")
    if cache:
        os.makedirs(os.path.dirname(os.path.abspath(cache)), exist_ok=True)
        json.dump({"windsessionid": sid, "minted_at": stamp},
                  open(cache, "w", encoding="utf-8"))
    return sid


def wind_session(cfg: dict, force_mint: bool = False) -> tuple[str | None, str]:
    """可用 sid 或 (None, 原因)。缓存会话逐个活性校验，全失效才重铸一次。"""
    try:
        sids = wind_cached_sids(cfg)
    except SourceUnavailable as e:
        return None, str(e)
    if not force_mint:
        for sid in sids:
            if wind_alive(cfg, sid):
                return sid, "复用 runtime 缓存会话（候选 %d 个）" % len(sids)
    if sids:
        reason = "runtime 缓存会话全部失效（403 SessionId 无效或已过期，候选 %d 个）" % len(sids)
    else:
        reason = "runtime 无会话文件"
    try:
        sid = wind_mint(cfg)
    except SourceUnavailable as e:
        return None, "%s；重铸未成功：%s" % (reason, e)
    except Exception as e:  # noqa: BLE000
        return None, "%s；重铸异常：%r" % (reason, e)
    if sid and wind_alive(cfg, sid):
        return sid, "重铸会话有效"
    return None, "%s；重铸会话未通过网关校验" % reason


def _wind_trade_date(body: dict, param_date: str | None = None) -> str:
    stamp = body.get("returnTime")
    if stamp:
        try:
            return dt.datetime.fromtimestamp(int(stamp) / 1000.0).strftime("%Y%m%d")
        except (TypeError, ValueError, OSError):
            pass
    return param_date or ""


def _ymd(value) -> str:
    """'2026-10-24' / '20260930' / None -> 'YYYYMMDD'（入库前统一成 strptime 可用的整数串）。"""
    digits = re.sub(r"\D", "", str(value or ""))
    return digits[:8] if len(digits) >= 8 else ""


def parse_lhb(body: dict) -> tuple[list[dict], str]:
    """0101001 龙虎榜：resultObject=["YYYYMMDD", [{windCode,name,chg,seats,onBillNum}]]。"""
    obj = body.get("resultObject")
    if not isinstance(obj, list) or len(obj) < 2 or not isinstance(obj[1], list):
        raise SourceUnavailable("0101001 resultObject 结构异常: %s" % str(obj)[:80])
    trade_date = str(obj[0] or _wind_trade_date(body))
    rows = []
    for item in obj[1]:
        chg = _ths_num(item.get("chg"))                      # 上游给百分数：-0.68 = -0.68%
        rows.append({"trade_date": trade_date,
                     "symbol": normalize_symbol(item.get("windCode")) or str(item.get("windCode") or ""),
                     "name": item.get("name"),
                     "chg_pct": None if chg is None else round(chg / 100.0, 8),
                     "seats": item.get("seats"), "on_bill_num": item.get("onBillNum")})
    return rows, "榜单日 %s，席位标的 %d 条" % (trade_date, len(rows))


def parse_calendar(body: dict) -> tuple[list[dict], str]:
    """0100001 复盘日历：resultObject=["YYYYMMDD", ...]（新→旧）。"""
    obj = body.get("resultObject")
    if not isinstance(obj, list) or not obj:
        raise SourceUnavailable("0100001 resultObject 非日期数组: %s" % str(obj)[:80])
    rows = [{"trade_date": str(d)} for d in obj if re.fullmatch(r"\d{8}", str(d))]
    if not rows:
        raise SourceUnavailable("0100001 无可解析交易日")
    return rows, "交易日 %d 天（最新 %s）" % (len(rows), obj[0])


def parse_forecast(body: dict) -> tuple[list[dict], str]:
    """0246001 业绩预告列表。"""
    obj = body.get("resultObject")
    if not isinstance(obj, list):
        raise SourceUnavailable("0246001 resultObject 结构异常: %s" % str(obj)[:80])
    trade_date = _wind_trade_date(body)                      # 分区基准 = 网关返回日
    rows = []
    for item in obj:
        low, high = _ths_num(item.get("growthLowerLimit")), _ths_num(item.get("growthUpperLimit"))
        rows.append({"trade_date": trade_date,
                     "symbol": normalize_symbol(item.get("windCode")) or str(item.get("windCode") or ""),
                     "name": item.get("windName"),
                     "report_year": str(item.get("year") or ""), "report_period": str(item.get("period") or ""),
                     "pre_alert_type": item.get("preAlertType"),
                     "net_profit_range": item.get("foretellingNetProfit"),
                     "net_profit_changing": item.get("foretellingNetProfitChanging"),
                     "growth_lower_pct": None if low is None else round(low / 100.0, 8),
                     "growth_upper_pct": None if high is None else round(high / 100.0, 8),
                     "alert_date": _ymd(item.get("recentAlertDate")),
                     "prepare_date": _ymd(item.get("prepareDaylightDate"))})
    return rows, "预告 %d 条" % len(rows)


def parse_stock_check(body: dict, symbol: str) -> tuple[list[dict], str]:
    """0501001 个股体检/扫雷：resultObject 是单个 dict，整体存 payload JSON（字段太多且不固定）。"""
    obj = body.get("resultObject")
    if not isinstance(obj, dict) or not obj:
        raise SourceUnavailable("0501001 resultObject 结构异常: %s" % str(obj)[:80])
    return [{"trade_date": _wind_trade_date(body), "symbol": symbol,
             "report_date": _ymd(obj.get("achievementTime")),
             "payload": json.dumps(obj, ensure_ascii=False)}], "体检 %s" % symbol


def wind_lhb(cfg: dict, sid: str, label_code: str) -> tuple[list[dict], str]:
    return parse_lhb(wind_request(cfg, sid, "strategyservice", "0101001", {"labelCode": label_code}))


def wind_calendar(cfg: dict, sid: str) -> tuple[list[dict], str]:
    entry = opt(cfg, "wind")
    return parse_calendar(wind_request(cfg, sid, "conversionservice", "0100001",
                                       {"userId": entry.get("user_id")}))


def wind_forecast(cfg: dict, sid: str, label_code: str) -> tuple[list[dict], str]:
    return parse_forecast(wind_request(cfg, sid, "strategyservice", "0246001", {"labelCode": label_code}))


def wind_stock_check(cfg: dict, sid: str, symbols: list[str]) -> tuple[list[dict], str]:
    """逐个标的发 0501001（param + sessionId 同 body，F5MineBusiness 原样复刻）。"""
    rows, failed = [], 0
    for sym in symbols:
        try:
            body = wind_request(cfg, sid, "strategyservice", "0501001",
                                {"stockCode": sym, "version": 7},
                                form_extra={"sessionId": sid}, with_client_info=False)
            got, _ = parse_stock_check(body, sym)
            rows.extend(got)
        except SourceUnavailable:
            raise
        except Exception:  # noqa: BLE000
            failed += 1
    note = "体检 %d/%d 只" % (len(rows), len(symbols)) + ("，失败 %d" % failed if failed else "")
    if not rows:
        raise SourceUnavailable("0501001 未返回任何个股体检数据")
    return rows, note


# ---- 离线回放：会话不可用时用 wind-data 存档的真实响应喂解析器（selfcheck 用，不产库数据）

WIND_CMD_CODE = {"0101001": "wind_lhb", "0100001": "wind_calendar",
                 "0501001": "wind_stockcheck", "0246001": "wind_forecast"}
WIND_PARSERS = {"0101001": parse_lhb, "0100001": parse_calendar,
                "0246001": parse_forecast, "0501001": None}   # 0501001 需从请求里取 symbol

def wind_replay(cfg: dict, evidence_dir: str) -> dict[str, tuple[list[dict], str, str]]:
    """{dataset: (rows, note, 响应日期)}，来自已存档的真实响应（不联网）。文件缺失即该项缺席。"""
    out: dict[str, tuple[list[dict], str, str]] = {}
    for path in sorted(glob.glob(os.path.join(evidence_dir, "*.json"))):
        rec = _read_json(path) or {}
        cmd = str(rec.get("cmdCode") or "") or next(
            (c for c in WIND_CMD_CODE
             if c in str(rec.get("name") or "") or c in os.path.basename(path)), "")
        parser, dataset = WIND_PARSERS.get(cmd), WIND_CMD_CODE.get(cmd, "")
        if not dataset or not rec.get("body"):
            continue
        try:
            body = json.loads(rec["body"])
            if cmd == "0501001":
                param = json.loads((rec.get("form") or {}).get("param") or "{}")
                parser = lambda b, s=normalize_symbol(param.get("stockCode")) or "": parse_stock_check(b, s)
            rows, note = parser(body)
        except (SourceUnavailable, ValueError, TypeError):
            continue
        out[WIND_CMD_CODE[cmd]] = (rows, note, str(rec.get("resp_headers", {}).get("Date", ""))[:29])
    return out


def elapsed(t0: float) -> float:
    return time.time() - t0
