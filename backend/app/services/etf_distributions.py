"""公开分红送配表。回测只读，定时同步独立保存。"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from threading import Lock

from tivelo_market_cn.etf_rules import is_etf_symbol

from app.data_providers.etf_events import fund_history as fund_history
from app.data_providers.etf_events import parse_fund_history as parse_fund_history
from app.data_providers.etf_events import plugin_history
from app.services.etf_access import EtfDataError, config
from app.services.fs_utils import atomic_write_text

_write_lock = Lock()


# 折算公告按代码和公开表标注的折算日定位。同一只基金不同年份不能共用比例。
_SSE = "https://www.sse.com.cn/disclosure/fund/announcement/c/new/"
# 除权日、完整比例、持有人尾数规则、公告。停牌或上市前折算另用因子核实生效日。
_NOTICES = {
    ("512800.SH", "2025-07-04"): (
        "2025-07-07",
        "2",
        None,
        _SSE + "2025-07-07/512800_20250707_PJ9L.pdf",
    ),
    ("588200.SH", "2026-07-20"): (
        "2026-07-21",
        "3",
        None,
        "https://money.finance.sina.com.cn/fund/go.php/vAkFundInfo_JJGKXX/q/5387435.phtml",
    ),
    ("512760.SH", "2026-03-26"): (
        "2026-03-27",
        "2",
        None,
        _SSE + "2026-03-27/512760_20260327_2DS9.pdf",
    ),
    ("512760.SH", "2020-09-09"): (
        "2020-09-09",
        "2",
        None,
        "https://pdf.dfcfw.com/pdf/H2_AN202009101409976493_1.pdf",
    ),
    ("510210.SH", "2021-01-22"): (
        "2021-01-22",
        "5",
        None,
        "https://www.sse.com.cn/disclosure/fund/announcement/c/2021-01-18/510210_20210118_1.pdf",
    ),
    ("159934.SZ", "2025-09-19"): (
        "2025-09-22",
        "0.948126035",
        "ceil",
        "https://static.cninfo.com.cn/finalpage/2025-09-22/1224672814.PDF",
    ),
    ("512100.SH", "2022-09-02"): (
        "2022-09-02",
        "0.36555",
        "ceil",
        "https://www.nffund.com/DownLoader.java?filePath=%252Fmain%252Ffiles%252F2022%252F09%252F02%252F252556513557.pdf&utf8=1",
    ),
    ("510500.SH", "2022-08-26"): (
        "2022-08-29",
        "1.14539",
        "ceil",
        _SSE + "2022-08-23/510500_20220823_1_aMMa3ZNB.pdf",
    ),
    ("510500.SH", "2015-04-14"): (
        "2015-04-14",
        "0.28032483",
        "floor",
        "https://www.sse.com.cn/disclosure/fund/announcement/c/2015-04-15/510500_20150415_2.pdf",
    ),
    ("159919.SZ", "2019-01-11"): (
        "2019-01-11",
        "1.110680861",
        "ceil",
        "https://static.cninfo.com.cn/finalpage/2019-01-11/1205733463.PDF",
    ),
    ("159919.SZ", "2012-11-30"): (
        "2012-11-30",
        "0.38221954",
        "floor",
        "https://static.cninfo.com.cn/finalpage/2012-11-30/61851726.PDF",
    ),
    ("159901.SZ", "2014-08-29"): (
        "2014-08-29",
        "0.2",
        "ceil",
        "https://epaper.cs.com.cn/zgzqb/html/2014-08/30/nw.D110000zgzqb_20140830_3-A16.htm?div=-1",
    ),
    # 下列首发折算没有可交易的前一日。保留原始公告，不向上市后首根 K 线顺延。
    ("588000.SH", "2020-11-09"): (
        None,
        "0.69448528",
        "floor",
        "https://pdf.dfcfw.com/pdf/H2_AN202011111428154576_1.pdf",
    ),
    ("159934.SZ", "2013-12-11"): (
        None,
        "0.40739099",
        "floor",
        "https://gubapost.eastmoney.com/news%2Csz159934%2C1047816977.html",
    ),
    ("518880.SH", "2013-07-24"): (
        None,
        "0.37761358",
        "half_up",
        "https://q.fund.sohu.com/q/read.php?code=518880&id=4218121",
    ),
    ("511010.SH", "2013-03-05"): (
        None,
        "0.01",
        "floor",
        "https://static.cninfo.com.cn/finalpage/2016-10-19/1202769613.PDF#page=31",
    ),
    # 认购份额按 100:1 折算，公告没有另行规定非整份的进舍方式。
    ("511990.SH", "2012-12-27"): (
        None,
        "0.01",
        None,
        _SSE + "2023-11-29/511990_20231129_K6HC.pdf#page=22",
    ),
    ("510300.SH", "2012-05-11"): (
        None,
        "0.37094933",
        "half_up",
        "https://pdf.dfcfw.com/pdf/H2_AN201205230005255414_1.pdf#page=8",
    ),
    ("159915.SZ", "2011-11-30"): (
        None,
        "1.14558776",
        "floor",
        "https://static.cninfo.com.cn/finalpage/2011-12-02/60271509.PDF",
    ),
    ("510880.SH", "2007-01-10"): (
        None,
        "0.65527799",
        "half_up",
        "https://static.cninfo.com.cn/finalpage/2021-06-24/1210324470.PDF#page=46",
    ),
    ("159901.SZ", "2006-04-14"): (
        None,
        "0.94948342",
        "floor",
        "https://finance.sina.com.cn/fund/jjxy/20060419/09262512135.shtml",
    ),
    ("510050.SH", "2005-02-04"): (
        None,
        "1.18384087",
        "half_up",
        "https://static.cninfo.com.cn/finalpage/2014-02-12/63562986.PDF#page=34",
    ),
    ("510100.SH", "2025-03-07"): (
        "2025-03-10",
        "0.49719902",
        "ceil",
        _SSE + "2025-03-10/510100_20250310_F7LV.pdf",
    ),
    ("510310.SH", "2024-09-20"): (
        "2024-09-23",
        "0.49977589",
        "ceil",
        _SSE + "2024-09-23/510310_20240923_G18B.pdf",
    ),
    ("510580.SH", "2024-08-30"): (
        "2024-09-02",
        "0.24798687",
        "ceil",
        _SSE + "2024-09-02/510580_20240902_8PI0.pdf",
    ),
    ("510100.SH", "2023-02-10"): (
        None,
        "0.83788015",
        "ceil",
        _SSE + "2023-02-13/510100_20230213_3MSO.pdf",
    ),
    ("510210.SH", "2011-03-11"): (
        None,
        "0.34223209",
        "half_up",
        _SSE + "2021-09-13/510210_20210913_1_grihf0PU.pdf#page=37",
    ),
    # 比例见 2015 年年报，尾数规则见 9 月 7 日折算公告。
    ("510580.SH", "2015-09-09"): (
        None,
        "0.15409267",
        "floor",
        "https://epaper.stcn.com/paper/zqsb/page/1/2015-09/07/B023/20150907B023_pdf.pdf",
    ),
}

# 公开表使用停牌折算日的事件，公告中另有权益登记日。
_RECORD_DATES = {
    ("512760.SH", "2020-09-09"): "2020-09-08",
    ("510210.SH", "2021-01-22"): "2021-01-21",
    ("512100.SH", "2022-09-02"): "2022-09-01",
    ("510500.SH", "2015-04-14"): "2015-04-13",
}

# 汇总表有时只发布场外份额的登记和发放日。按场内公告单独校正。
_CASH_NOTICES = {
    ("159901.SZ", "2025-11-17"): (
        "2025-11-14",
        "2025-11-19",
        "https://static.cninfo.com.cn/finalpage/2025-11-01/1224779398.PDF",
    ),
    # 深市历史同日登记除息。按公告，登记日卖出仍有权益，当日买入不享有。
    ("159920.SZ", "2018-06-22"): (
        "2018-06-22",
        "2018-06-26",
        "https://pdf.dfcfw.com/pdf/H2_AN201806191156679402_1.pdf",
    ),
    ("159902.SZ", "2014-03-13"): (
        "2014-03-13",
        "2014-03-17",
        "https://static.cninfo.com.cn/finalpage/2014-08-25/1200154138.PDF#page=26",
    ),
    ("159902.SZ", "2009-11-26"): (
        "2009-11-26",
        "2009-11-30",
        "https://pdf.dfcfw.com/pdf/H2_AN201202290004503531_1.pdf",
    ),
    ("159901.SZ", "2007-07-11"): (
        "2007-07-11",
        "2007-07-16",
        "https://fund.10jqka.com.cn/content/200707/09/1243704.shtml",
    ),
    ("510310.SH", "2025-08-01"): (
        "2025-07-31",
        "2025-08-06",
        "https://static.cninfo.com.cn/finalpage/2025-07-30/1224331105.PDF",
    ),
    ("510310.SH", "2025-09-19"): (
        "2025-09-18",
        "2025-09-24",
        _SSE + "2025-09-17/510310_20250917_GCQL.pdf",
    ),
    ("510310.SH", "2025-11-21"): (
        "2025-11-20",
        "2025-11-26",
        _SSE + "2025-11-19/510310_20251119_ASSF.pdf",
    ),
    ("510310.SH", "2026-01-20"): (
        "2026-01-19",
        "2026-01-23",
        _SSE + "2026-01-16/510310_20260116_4A6L.pdf",
    ),
}


def verified_event(symbol, row):
    # 旧缓存中待核实的事件可能已有新公告。
    if row.get("unconfirmed"):
        row = {k: v for k, v in row.items() if k != "unconfirmed"}
    if row.get("dividend"):
        correction = _CASH_NOTICES.get((symbol, str(row["ex_date"])))
        if correction:
            record, payment, notice = correction
            return {
                **row,
                "record_date": date.fromisoformat(record),
                "payment_date": date.fromisoformat(payment),
                "notice": notice,
            }
        if row["record_date"] == row["ex_date"]:
            return {**row, "unconfirmed": True}
    if not row.get("quantity_ratio"):
        return row
    key = symbol, str(row.get("source_date") or row["record_date"])
    notice = _NOTICES.get(key)
    if not notice:
        ratio = Decimal(row["quantity_ratio"])
        if ratio != ratio.to_integral_value() and not row.get("fraction_policy"):
            return {**row, "unconfirmed": True}
        return row
    day, ratio, policy, url = notice
    if abs(Decimal(row["quantity_ratio"]) - Decimal(ratio)) > Decimal("0.00005"):
        raise EtfDataError(f"{symbol} 数据源与折算公告不符")
    return {
        **row,
        **(
            {
                "source_date": date.fromisoformat(key[1]),
                "record_date": date.fromisoformat(_RECORD_DATES[key]),
            }
            if key in _RECORD_DATES
            else {}
        ),
        "quantity_ratio": ratio,
        "fraction_policy": policy,
        "notice": url,
        **({"ex_date": date.fromisoformat(day)} if day else {}),
    }


def _path(root, symbol):
    if not is_etf_symbol(symbol):
        raise EtfDataError("无效的 ETF 代码")
    return root / "ext_data" / "etf_actions_auto" / f"{symbol}.json"


def cached_history(root, symbol):
    if root is None:
        return None
    path = _path(root, symbol)
    if not path.exists():
        return None
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload["symbol"] != symbol:
        raise EtfDataError("自动同步的分红文件与标的不符")
    return [
        {k: date.fromisoformat(v) if k.endswith("_date") else v for k, v in row.items()}
        for row in payload["events"]
    ]


def _keyed(symbol, items):
    result = {}
    for item in items:
        row = verified_event(symbol, item)
        field = "dividend" if "dividend" in row else "quantity_ratio"
        stamp = (
            row["ex_date"] if field == "dividend" else row.get("source_date", row["record_date"])
        )
        key = stamp, field
        amount = Decimal(str(row[field]))
        if key in result or not amount.is_finite() or amount <= 0:
            raise EtfDataError(f"{symbol} 分红送配表重复或数值错误")
        if field == "dividend" and not row["record_date"] <= stamp <= row["payment_date"]:
            raise EtfDataError(f"{symbol} 现金分红日期次序异常")
        result[key] = row
    return result


def _merge(symbol, old, current):
    """同一事件发生金额或日期冲突时，不能通过来源顺序猜测正确值。"""
    merged = old.copy()
    for key, row in current.items():
        previous = old.get(key)
        if previous is None or (previous.get("unconfirmed") and not row.get("unconfirmed")):
            merged[key] = row
            continue
        if row.get("unconfirmed") and not previous.get("unconfirmed"):
            continue
        field = key[1]
        if Decimal(previous[field]) != Decimal(row[field]) or any(
            previous[k] != row[k]
            for k in ("ex_date", "record_date", "payment_date", "fraction_policy")
            if k in row and k in previous
        ):
            raise EtfDataError(f"{symbol} {key[0]} 数据源与缓存分红送配数据冲突")
        # 不用精度更低或缺字段的远端结果覆盖已核实的本地记录。
        merged[key] = {**row, **previous}
    return merged


def _announced_splits(symbol, until):
    for (code, stamp), (effective, ratio, _, _) in _NOTICES.items():
        if code == symbol and effective and date.fromisoformat(effective) <= until:
            yield dict(record_date=date.fromisoformat(stamp), quantity_ratio=ratio)


def local_price_events(root, symbol, until):
    """只用已缓存明细和有明确除权日的公告，不触发联网或改变分红设置。"""
    cached = _keyed(symbol, cached_history(root, symbol) or [])
    notices = _keyed(symbol, _announced_splits(symbol, until))
    for row in _merge(symbol, cached, notices).values():
        day = row.get("ex_date")
        if day and day <= until and not row.get("unconfirmed"):
            yield row


def history_for_run(root, symbol, public, until):
    """只读补查，逐行保留来源。手工明细在调用方按除权日优先处理。"""
    old = _keyed(symbol, cached_history(root, symbol) or [])
    if not public:
        return [(row, "local.etf_actions_auto") for row in old.values()]
    cfg = config(root)
    cfg.require_access("actions")
    try:
        remote = (
            plugin_history(symbol, cfg.authorized_routes["adj_factor"])
            if cfg.actions_source == "route"
            else fund_history(symbol)
        )
    except ValueError:
        if not old:
            raise
        remote = []
    current = _keyed(symbol, remote)
    merged = _merge(symbol, old, current)
    announced = _keyed(symbol, _announced_splits(symbol, until))
    merged = _merge(symbol, merged, announced)
    return [
        (
            row,
            "local.etf_actions_auto"
            if key in old and row == old[key]
            else ("plugin.etf_actions" if cfg.actions_source == "route" else "eastmoney.fundf10")
            if key in current
            else "fund.notice",
        )
        for key, row in merged.items()
    ]


def sync_history(root, symbol, today):
    cfg = config(root)
    cfg.require_access("actions")
    current = _keyed(
        symbol,
        plugin_history(symbol, cfg.authorized_routes["adj_factor"])
        if cfg.actions_source == "route"
        else fund_history(symbol),
    )
    path = _path(root, symbol)
    with _write_lock:
        old = _keyed(symbol, cached_history(root, symbol) or [])
        if not current and any(not row.get("notice_only") for row in old.values()):
            raise EtfDataError(f"{symbol} 分红送配表缺失历史记录，保留上一版")
        merged = _merge(symbol, old, current)
        # 空表或部分历史缺行时，仍能从已核实的公告恢复有明确生效日的折算。
        complete = _merge(symbol, merged, _keyed(symbol, _announced_splits(symbol, today)))
        rows = []
        for key, row in complete.items():
            item = {k: v for k, v in row.items() if k not in {"notice_only", "cache_only"}}
            if key not in current:
                if key not in old or row.get("notice_only"):
                    item["notice_only"] = True
                else:
                    item["cache_only"] = True
            rows.append(item)
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            path,
            json.dumps(
                dict(symbol=symbol, as_of=today, source=cfg.actions_source, events=rows),
                default=str,
            ),
        )
    return len(rows), sum(bool(r.get("unconfirmed")) for r in rows)
