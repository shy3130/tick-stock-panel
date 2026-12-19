"""同步沪深交易所两类 ETF 名单。四个报表构成一份快照，失败时不发布部分结果。"""

from __future__ import annotations

import logging
import re
from datetime import date
from threading import Lock
from typing import TYPE_CHECKING

import httpx
from tivelo_market_cn.etf_rules import (
    ETFRules,
    ExchangeChange,
    ExchangeHistory,
    is_etf_symbol,
    load_etf_rules,
)

from app.etf_rules import HISTORY_FILE, invalidate_etf_rules
from app.market_time import cn_today
from app.services.etf_access import EtfDataError, config
from app.services.fs_utils import atomic_write_text

if TYPE_CHECKING:
    from app.repository import KlineRepository

logger = logging.getLogger(__name__)
_sync_lock = Lock()
_SSE = "https://query.sse.com.cn/commonSoaQuery.do"
_SZSE = "https://www.szse.cn/api/report/ShowReport/data"
_SZ_FUND = "https://fund.szse.cn/api/report/ShowReport/data"
_MAX_PAGES = 100


def _sse(client: httpx.Client, same_day: bool) -> list[tuple[str, str]]:
    # 上交所基金列表的「日内回转」和「20% 涨跌幅」页签。后者包含非 ETF。
    page_url = "https://www.sse.com.cn/assortment/fund/list/"
    listing = client.get(page_url, params={"tabActive": 8 if same_day else 6})
    listing.raise_for_status()
    if "基金" not in listing.text or "text/html" not in listing.headers.get("content-type", ""):
        raise ValueError("上交所基金列表页面不可用")
    filters = (
        {"swingTrade": "是"}
        if same_day
        else {
            "fundType": "",
            "subClass": "09,15,31",
            "etfApType": "",
            "order": "fundType|asc,subClass|asc,fundCode|asc",
        }
    )
    rows = []
    expected = None
    for page in range(1, _MAX_PAGES + 1):
        response = client.get(
            _SSE,
            # 仅在读到实际列表页面后向关联报表传递该页地址。
            headers={"Referer": str(listing.url)},
            params={
                "sqlId": "FUND_LIST",
                "isPagination": "true",
                "pageHelp.pageSize": 1000,
                "pageHelp.pageNo": page,
                "pageHelp.beginPage": page,
                "pageHelp.cacheSize": 1,
                "pageHelp.endPage": page,
                "pagecache": "false",
                **filters,
            },
        )
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or "pageHelp" not in data or "result" not in data:
            raise ValueError("上交所未返回基金列表报表")
        meta = data["pageHelp"]
        counts = int(meta["pageCount"]), int(meta["total"])
        if int(meta["pageNo"]) != page or (expected and counts != expected):
            raise ValueError("上交所名单分页不一致")
        expected = counts
        rows.extend(data["result"])
        if page == counts[0]:
            break
    if not expected or page != expected[0] or len(rows) != expected[1]:
        raise ValueError("上交所名单不完整")
    if not same_day and any(row["subClass"] not in ("09", "15", "31") for row in rows):
        raise ValueError("上交所涨跌幅名单分类不符")
    return [
        (row["fundCode"] + ".SH", row["listingDate"]) for row in rows if row["fundType"] == "00"
    ]


def _szse(client: httpx.Client, same_day: bool, today: date) -> list[tuple[str, str]]:
    endpoint, catalog, tab, title = (
        (_SZ_FUND, "1000_lf", "tab3", "日内回转交易基金列表")
        if same_day
        else (_SZSE, "1105", "tab2", "20%涨跌幅限制基金列表")
    )
    rows = []
    expected = None
    for page in range(1, _MAX_PAGES + 1):
        response = client.get(
            endpoint,
            params={"SHOWTYPE": "JSON", "CATALOGID": catalog, "TABKEY": tab, "PAGENO": page},
        )
        response.raise_for_status()
        (report,) = (r for r in response.json() if r["metadata"]["tabkey"] == tab)
        meta = report["metadata"]
        counts = int(meta["pagecount"]), int(meta["recordcount"])
        if (
            int(meta["pageno"]) != page
            or (expected and counts != expected)
            or meta["name"] != title
            or date.fromisoformat(meta["subname"].strip()) != today
        ):
            raise ValueError("深交所名单名称、日期或分页不一致")
        expected = counts
        rows.extend(report["data"])
        if page == counts[0]:
            break
    if not expected or page != expected[0] or len(rows) != expected[1]:
        raise ValueError("深交所名单不完整")
    result = []
    for row in rows:
        if row["jjlb"] != "ETF":
            continue
        match = re.search(r"code=([0-9]{6})(?![0-9])", row["sys_key"])
        if not match or (not same_day and row["zdfxz"] != "20%"):
            raise ValueError("深交所 ETF 代码或涨跌幅异常")
        result.append((match[1] + ".SZ", row["ssrq"]))
    return result


def _changes(client: httpx.Client, before: ETFRules, today: date) -> list[ExchangeChange]:
    changes = []
    known_dates = dict(before.listing_dates)
    for same_day in (True, False):
        previous = before.members(same_day=same_day)
        for suffix, rows in (
            (".SH", _sse(client, same_day)),
            (".SZ", _szse(client, same_day, today)),
        ):
            listings = {}
            for symbol, raw_date in rows:
                listed = date.fromisoformat(raw_date)
                if (
                    not is_etf_symbol(symbol)
                    or symbol in listings
                    or listed > today
                    or symbol in before.delisting_dates
                    or known_dates.setdefault(symbol, listed) != listed
                ):
                    raise ValueError(f"ETF 代码或上市日异常：{symbol}")
                listings[symbol] = listed
            old = {s for s in previous if s.endswith(suffix)}
            # 上交所接口无快照日期。批量消失可能是分类口径改变或接口漏行，保留旧版本。
            if not listings or len(old - listings.keys()) > max(3, len(old) // 10):
                raise ValueError(f"{suffix} ETF 名单空缺或大量移除")
            backfills = sum(listings[s] <= before.as_of for s in listings.keys() - old)
            if backfills > max(3, len(old) // 10):
                raise ValueError(f"{suffix} ETF 名单出现大量存量基金，需核对分类")
            for symbol in sorted(old ^ listings.keys()):
                enabled = symbol in listings
                listed = listings.get(symbol)
                new_issue = listed is not None and listed > before.as_of
                changes.append(
                    ExchangeChange(
                        symbol=symbol,
                        observed_on=today,
                        effective_from=listed if new_issue else today,
                        basis="listing" if new_issue else "observed",
                        sell_lag_sessions=(0 if enabled else 1) if same_day else None,
                        limit_pct=None if same_day else (0.20 if enabled else 0.10),
                    )
                )
    return changes


def refresh_etf_rules(
    repo: KlineRepository,
    *,
    today: date | None = None,
    force: bool = False,
    transport: httpx.BaseTransport | None = None,
) -> ExchangeHistory:
    """只写交易所变更日志。手工规则不参与对比，也不会被覆盖。"""
    today = today or cn_today()
    with _sync_lock:
        path = repo.store.data_dir / HISTORY_FILE
        try:
            history = ExchangeHistory.model_validate_json(path.read_bytes())
        except FileNotFoundError:
            history = ExchangeHistory(as_of=load_etf_rules().as_of)
        before = load_etf_rules(history=history)
        if today < before.as_of or (today == before.as_of and not force):
            return history

        def check_access(request: httpx.Request) -> None:
            if not config(repo.store.data_dir).rule_sync:
                raise EtfDataError("ETF 规则联网核对未启用")

        with httpx.Client(
            timeout=12,
            transport=transport,
            headers={"User-Agent": "Tick-Stock-Panel/ETF-Rules"},
            event_hooks={"request": [check_access]},
        ) as client:
            delta = _changes(client, before, today)
        updated = ExchangeHistory(as_of=today, changes=(*history.changes, *delta))
        atomic_write_text(path, updated.model_dump_json(indent=2), durable=True)
        invalidate_etf_rules()
        if delta:
            from app.services.screener import ScreenerService

            repo.invalidate_enriched_asset("etf")
            ScreenerService.clear_history_cache(asset_type="etf")
        logger.info("交易所 ETF 规则已核对至 %s，本次变更 %d 条", today, len(delta))
        return updated


def scheduled_etf_rule_sync(repo: KlineRepository) -> None:
    from app.services.etf_sync import record_rule_check

    root = repo.store.data_dir
    try:
        if not config(root).rule_sync:
            return
        history = refresh_etf_rules(repo)
    except Exception as exc:  # noqa: BLE001
        logger.warning("ETF 规则自动核对失败，保留原规则，下次调度重试 (%s)", type(exc).__name__)
        record_rule_check(root, None)
    else:
        record_rule_check(root, history.as_of)
