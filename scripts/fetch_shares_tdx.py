# -*- coding: utf-8 -*-
"""股本快照同步(TDX 协议 get_finance_info, 全市场逐票, 无客户端无在线源)。

shares 表: symbol, as_of_date, total_shares, float_shares
落盘: DATA_DIR/financials/shares/part.parquet (全量覆盖)
用法: D:/hermes/venv019/Scripts/python.exe -X utf8 scripts/fetch_shares_tdx.py [DATA_DIR]
"""
import datetime
import sys
import time
from pathlib import Path

import duckdb

sys.path.insert(0, "D:/developer/apps/tdx_down")
from tdx_down.market import snapshot  # noqa: E402

BASE = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("D:/developer/apps/tickflow-data/financials")
TODAY = datetime.date.today().isoformat()


def to_symbol(market: int, code: str) -> str | None:
    if market == 0 and code[0] in "03":
        return code + ".SZ"
    if market == 1 and code[0] in "68":
        return code + ".SH"
    if market == 1 and code[0] in "9":
        return None  # B股跳过
    return None


def main() -> None:
    rows = []
    codes_seen = 0
    df = snapshot(all=True, with_finance=True)
    for r in (df if isinstance(df, list) else df.to_dict("records")):
        sym = to_symbol(r["market"], str(r["code"]).zfill(6))
        zg, lg = r.get("zongguben"), r.get("liutongguben")
        if not sym or not zg:
            continue
        rows.append({
            "symbol": sym,
            "as_of_date": TODAY,
            "total_shares": int(zg),
            "float_shares": int(lg) if lg else None,
        })
        codes_seen += 1
    print(f"快照完成: {len(rows)} 行 (snapshot {codes_seen} 票)", flush=True)
    out = BASE / "shares" / "part.parquet"
    if out.exists():
        backup = out.with_suffix(".parquet.bak_shares_1115")
        backup.write_bytes(out.read_bytes())
        print(f"备份: {backup.name}")
    con = duckdb.connect()
    import pandas as pd
    con.register("df", pd.DataFrame(rows))
    con.execute(f"COPY (SELECT * FROM df ORDER BY symbol) TO '{out.as_posix()}' (FORMAT PARQUET)")
    print(con.execute(
        "SELECT count(*), count(DISTINCT symbol) FROM read_parquet(?)", [str(out)]).fetchone())
    print(con.execute(
        "SELECT * FROM read_parquet(?) WHERE symbol IN ('600036.SH','002594.SZ')", [str(out)]).fetchall())
    con.close()
    print("DONE")


if __name__ == "__main__":
    t0 = time.time()
    main()
    print(f"elapsed: {time.time() - t0:.0f}s")
