# -*- coding: utf-8 -*-
"""取数层：vipdoc 离线文件直读（优先） + tdx_down 裸协议 7709 直连（补充） + THS/Wind 探活。

- 不重写协议：行情/代码表/除权事件全部 import tdx_down（config.tdx_down_path 注入 sys.path）。
- 铁律：只用 vipdoc 文件 + 7709 裸协议，不涉及任何客户端 / TQ / 17709。
"""
from __future__ import annotations

import glob
import os
import re
import struct
import sys
import time
import datetime as dt

import numpy as np

from dscore import symbol_parts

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
        _TDX = {"market": tdx_market, "quotes": tdx_quotes}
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
    """全市场批量报价。单批失败只跳过该批并在 error 说明，不做任何补数。"""
    mod = tdx(cfg)
    if not mod:
        raise RuntimeError("tdx_down 不可用")
    api = tdx_connect(cfg)
    batch = int(cfg.get("tdx", {}).get("quote_batch", 80))
    rows, failed = [], 0
    try:
        for i in range(0, len(codes), batch):
            try:
                rows.extend(api.get_security_quotes(codes[i:i + batch]) or [])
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


# ================================================================ THS / Wind（只探活）

def probe_optional(cfg: dict, name: str) -> tuple[str, str]:
    """无客户端 THS/Wind 通道探活 -> (status, message)。不可用即 skipped，不阻塞、不产数。"""
    entry = (cfg.get("optional_sources") or {}).get(name) or {}
    if not entry.get("enabled"):
        return "skipped", "%s 未在 config.optional_sources 启用" % name
    url = str(entry.get("probe_url") or "").strip()
    if not url:
        return "skipped", "%s 未配置 probe_url" % name
    try:
        import httpx

        resp = httpx.get(url, timeout=float(entry.get("timeout_sec", 5)))
        return ("ok", "%s 探活 %s" % (name, resp.status_code)) if resp.status_code < 400 \
            else ("skipped", "%s 探活 HTTP %s" % (name, resp.status_code))
    except Exception as e:  # noqa: BLE000
        return "skipped", "%s 探活失败: %s" % (name, e)


def elapsed(t0: float) -> float:
    return time.time() - t0
