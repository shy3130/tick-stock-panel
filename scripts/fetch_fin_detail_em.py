# -*- coding: utf-8 -*-
"""财务明细三表在线源同步(东财按报告期全市场批量, 无逐票拉取)。

balance_sheet <- ak.stock_zcfz_em(date=报告期)  5226只/期 15列
cash_flow     <- ak.stock_xjll_em(date=报告期)  5226只/期 12列
落盘: DATA_DIR/financials/{balance_sheet,cash_flow}/part.parquet (全量覆盖, 与 _write_table 同布局)
用法: D:/hermes/venv019/Scripts/python.exe -X utf8 scripts/fetch_fin_detail_em.py [DATA_DIR]
"""
import sys
from pathlib import Path

import akshare as ak
import duckdb

BASE = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("D:/developer/apps/tickflow-data/financials")
PERIODS = ["20251231", "20260331", "20260630", "20260930"]
INTERVAL = 1.2  # 东财串行限流

ZCFZ_MAP = {  # 东财列 -> 平台列
    "资产-货币资金": "monetary_cap", "资产-应收账款": "accounts_rece",
    "资产-存货": "inventory", "资产-总资产": "total_assets",
    "资产-总资产同比": "total_assets_yoy", "负债-应付账款": "accounts_payable",
    "负债-预收账款": "advance_receipts", "负债-总负债": "total_liab",
    "负债-总负债同比": "total_liab_yoy", "资产负债率": "debt_ratio",
    "股东权益合计": "equity", "公告日期": "announce_date",
}
XJLL_MAP = {
    "净现金流-净现金流": "net_cashflow", "净现金流-同比增长": "net_cashflow_yoy",
    "经营性现金流-现金流量净额": "ocf_net", "经营性现金流-净现金流占比": "ocf_ratio",
    "投资性现金流-现金流量净额": "icf_net", "投资性现金流-净现金流占比": "icf_ratio",
    "融资性现金流-现金流量净额": "fin_net", "融资性现金流-净现金流占比": "fin_ratio",
    "公告日期": "announce_date",
}


def to_symbol(code: str) -> str | None:
    code = str(code).zfill(6)
    if code[0] in "68":
        return code + ".SH"
    if code[0] in "03":
        return code + ".SZ"
    if code[0] in "48":
        return code + ".BJ"
    return None  # B股等不入库


def pull(table: str) -> list[dict]:
    rows = []
    for period in PERIODS:
        raw = (ak.stock_zcfz_em if table == "balance_sheet" else ak.stock_xjll_em)(date=period)
        mapping = ZCFZ_MAP if table == "balance_sheet" else XJLL_MAP
        n = 0
        for _, r in raw.iterrows():
            sym = to_symbol(r["股票代码"])
            if not sym:
                continue
            row = {"symbol": sym, "report_date": f"{period[:4]}-{period[4:6]}-{period[6:]}"}
            for src, dst in mapping.items():
                row[dst] = r[src]
            rows.append(row)
            n += 1
        print(f"[{table}] {period}: {n} 行 (源 {raw.shape[0]})", flush=True)
        import time; time.sleep(INTERVAL)
    return rows


def write_parquet(table: str, rows: list[dict]) -> None:
    out = BASE / table / "part.parquet"
    if out.exists():
        backup = out.with_suffix(".parquet.bak_em_1115")
        backup.write_bytes(out.read_bytes())
        print(f"备份: {backup.name}")
    con = duckdb.connect()
    import pandas as pd
    con.register("df", pd.DataFrame(rows))
    con.execute(f"COPY (SELECT * FROM df ORDER BY symbol, report_date) TO '{out.as_posix()}' (FORMAT PARQUET)")
    con.close()


def selfcheck(table: str) -> None:
    con = duckdb.connect()
    con.execute(f"CREATE VIEW v AS SELECT * FROM read_parquet('{(BASE / table / 'part.parquet').as_posix()}')")
    total = con.execute("SELECT count(*) FROM v").fetchone()[0]
    periods = con.execute("SELECT report_date, count(*) FROM v GROUP BY 1 ORDER BY 1").fetchall()
    print(f"== {table} 自检: 总行 {total}, 分期 {periods}")
    if table == "balance_sheet":
        print(con.execute("SELECT symbol, report_date, round(total_assets/1e8,1), round(total_liab/1e8,1), debt_ratio "
                          "FROM v WHERE symbol IN ('688981.SH','600036.SH') ORDER BY report_date DESC LIMIT 4").fetchall())
    else:
        print(con.execute("SELECT symbol, report_date, round(ocf_net/1e8,1), round(icf_net/1e8,1), round(fin_net/1e8,1) "
                          "FROM v WHERE symbol IN ('688981.SH','600036.SH') ORDER BY report_date DESC LIMIT 4").fetchall())
    neg = con.execute("SELECT count(*) FROM v WHERE total_assets <= 0" if table == "balance_sheet"
                      else "SELECT count(*) FROM v WHERE ocf_net IS NULL").fetchone()[0]
    print(f"   异常值检查: {neg}")
    con.close()


if __name__ == "__main__":
    for table in ("balance_sheet", "cash_flow"):
        rows = pull(table)
        write_parquet(table, rows)
        selfcheck(table)
    print("DONE")
