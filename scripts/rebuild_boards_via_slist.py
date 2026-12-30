# -*- coding: utf-8 -*-
"""东财 clist(板块目录)被 IP 风控封禁期间的替代重建: 全市场逐票扫 slist(个股→板块归属, f19=类型)。

f19: 1=地域 2=行业 3=概念。输出:
  data/ext_data/ext_hy_ths/slist_rows.jsonl  (行业)
  data/ext_data/ext_gn_ths/slist_rows.jsonl  (概念)
每行: {"symbol","code","股票代码","股票简称","所属"}  所属列名在 finalize 时映射为 schema 名。
串行 1.2s/票, 空响应重试 2 次; 断点续扫 (已有 jsonl 的 symbol 跳过)。
"""
import json
import time
import urllib.request
from pathlib import Path

import duckdb

BASE = Path("D:/developer/apps/tickflow-data/ext_data")  # 平台后端 DATA_DIR 真读取路径 (仓库 data/ext_data 只是工作目录)
FIELDS = "f12,f14,f19"
INTERVAL = 1.2
HDRS = {
    "Referer": "https://quote.eastmoney.com/",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
}


def load_symbols():
    con = duckdb.connect()
    rows = con.execute(
        "select symbol, code, name from read_parquet('D:/developer/apps/tickflow-data/instruments/instruments.parquet') "
        "where region='CN' and type='stock' order by symbol"
    ).fetchall()
    con.close()
    return rows


def secid(code: str) -> str:
    return ("1." if code.startswith(("6", "9")) else "0.") + code


def fetch_boards(code: str):
    """返回 (boards, note)。note: ''=正常, 'EMPTY'=疑似封禁的空响应(已重试), 'FAIL'=三次异常。
    东财封禁典型表现 = HTTP 200 + data:null, 不能当真实空响应计 ok(红队丙实锤)。"""
    url = (
        "https://push2.eastmoney.com/api/qt/slist/get?spt=3&fltt=2&invt=2&f19=1"
        f"&secid={secid(code)}&pi=0&pz=100&po=1&fields={FIELDS}"
    )
    req = urllib.request.Request(url, headers=HDRS)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read().decode("utf-8"))
            if data.get("data") is None:
                time.sleep(3 * (attempt + 1))  # data:null = 封禁特征, 重试
                continue
            diff = (data.get("data") or {}).get("diff") or []
            boards = [(d["f12"], d["f14"], d.get("f19")) for d in diff.values()] if isinstance(diff, dict) else [
                (d["f12"], d["f14"], d.get("f19")) for d in diff]
            if not boards:
                time.sleep(3 * (attempt + 1))  # A股必有行业板块, 空响应一律可疑, 重试
                continue
            return boards, ""
        except Exception:
            time.sleep(3 * (attempt + 1))
    return None, "FAIL"


def main():
    symbols = load_symbols()
    out = {}
    done = set()
    for tag, f19v in (("ext_hy_ths", 2), ("ext_gn_ths", 3)):
        p = BASE / tag / "slist_rows.jsonl"
        out[tag] = p.open("a", encoding="utf-8")
        if p.exists():
            for line in p.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    done.add(json.loads(line)["secid"])
    total = len(symbols)
    t0 = time.time()
    ok = fail = 0
    for i, (symbol, code, name) in enumerate(symbols, 1):
        sid = secid(code)
        if sid in done:
            continue
        boards, note = fetch_boards(code)
        if boards is None:
            fail += 1
            print(f"[{i}/{total}] {code} {note}", flush=True)
            continue
        wrote = 0
        for bk, bname, t in boards:
            if t is None:
                print(f"[{i}/{total}] {code} WARN f19缺失 板块={bname} 已丢弃", flush=True)
                continue
            if t == 2:
                out["ext_hy_ths"].write(json.dumps(
                    {"secid": sid, "symbol": symbol, "code": bk, "股票代码": code, "股票简称": name, "所属": bname},
                    ensure_ascii=False) + "\n")
                wrote += 1
            elif t == 3:
                out["ext_gn_ths"].write(json.dumps(
                    {"secid": sid, "symbol": symbol, "code": bk, "股票代码": code, "股票简称": name, "所属": bname},
                    ensure_ascii=False) + "\n")
                wrote += 1
        if wrote == 0:
            fail += 1  # 有响应但一行没落: f19 全缺/全地域, 计失败防静默丢(红队丙实锤)
            print(f"[{i}/{total}] {code} WARN 0行落盘 boards={len(boards)}", flush=True)
            continue
        ok += 1
        out["ext_hy_ths"].flush()
        out["ext_gn_ths"].flush()
        if i % 50 == 0:
            rate = i / (time.time() - t0)
            print(f"[{i}/{total}] ok={ok} fail={fail} 剩余≈{(total-i)/rate/60:.0f}m", flush=True)
        time.sleep(INTERVAL)
    for f in out.values():
        f.close()
    print(f"DONE ok={ok} fail={fail} elapsed={(time.time()-t0)/60:.0f}m", flush=True)


if __name__ == "__main__":
    main()
