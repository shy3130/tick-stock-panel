"""增量读取 TSP Hub 盘中累计资金流，并按归档发布时间追加独立收盘记录。"""
from __future__ import annotations

import asyncio
import math
import re
from datetime import date, datetime
from typing import ClassVar
from urllib.parse import urlsplit

import httpx
import polars as pl

from app.extensions import (
    BACKEND_EXTENSION_API_VERSION,
    BackendExtensionRegistrar,
    ExtCollector,
    ExtCollectorContext,
    ExtCollectorResult,
)
from app.market_time import CN_TZ, cn_now
from app.services import ext_pull
from app.services.ext_data import ExtConfigStore, PullConfig

EXTENSION_ID = "hub_capital_flow"
EXTENSION_API_VERSION = BACKEND_EXTENSION_API_VERSION
COLLECTOR_ID = "hub_capital_flow.intraday"
_CLOSE = "收盘"
_CLOSE_START = "15:10"
_PARTIAL = "__hub_partial__"

_FIELDS = {
    "name": "股票简称", "date": "日期", "net": "主力净流入", "ratio": "主力净占比",
    "super_large_net": "超大单净流入", "large_net": "大单净流入",
    "medium_net": "中单净流入", "small_net": "小单净流入", "total_net": "总净额",
    "buy_ratio": "主动占比", "total_amount": "总成交额", "change_pct": "涨跌幅", "rank": "排名",
}
_SLOT = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")


def _base_url(context: ExtCollectorContext) -> str:
    base = str(context.params.get("base_url") or "").strip().rstrip("/")
    parts = urlsplit(base)
    local = parts.scheme == "http" and parts.hostname in {"127.0.0.1", "localhost", "::1"}
    if (
        not parts.hostname or parts.username is not None or parts.path or parts.query or parts.fragment
        or (parts.scheme != "https" and not local)
    ):
        raise ValueError("请配置 Hub 的 HTTPS 地址，不含路径、凭据或查询参数")
    return f"{base}/api/v1/capital-flow"


def _cursor(context: ExtCollectorContext) -> tuple[str | None, str, str]:
    """返回盘中游标、末次盘中采集时间、收盘时间。后两项均为北京时间 ISO 字符串。"""
    path = ext_pull._day_partition(context.data_dir, context.config_id, context.target_date)
    # 旧表的 __pull_ts__ 是面板请求时间，不能作为 Hub 盘次或收盘凭证。
    if context.is_test or not path.exists():
        return None, "", ""
    schema = pl.read_parquet_schema(path)
    if not {"盘次", "采集时间"}.issubset(schema):
        return None, "", ""
    columns = ["盘次", "采集时间"]
    if _PARTIAL in schema:
        columns.append(_PARTIAL)
    pairs = pl.read_parquet(path, columns=columns, glob=False).unique()
    complete, partial = set(), set()
    last_time, closed = "", ""
    for row in pairs.iter_rows(named=True):
        slot, stamp = row["盘次"], row["采集时间"]
        if not stamp or stamp[:10] != context.target_date.isoformat():
            continue
        if slot == _CLOSE:
            closed = max(closed, stamp)
        elif slot and _SLOT.fullmatch(slot):
            (partial if row.get(_PARTIAL) else complete).add(slot)
            last_time = max(last_time, stamp)
    # since 是开区间。保留已到的行，但后续成功的盘次不能把较早的缺口盖掉。
    first_gap = min(partial - complete, default=None)
    since = max((s for s in complete if not first_gap or s < first_gap), default=None)
    return since, last_time, closed


def _request(pull: PullConfig, config_id: str, url: str, params: dict | None = None) -> dict | None:
    # 宿主在线程中调用，沿用面板已有的请求头、API Key 引用和超时。
    try:
        data = asyncio.run(ext_pull._request_json(
            pull, config_id, url_override=url, extra_params=params,
        ))
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return None
        raise
    if not isinstance(data, dict):
        raise ValueError("Hub 资金流响应格式异常")
    return data


def _capture(value: object, day: date) -> datetime:
    stamp = datetime.fromisoformat(str(value))
    if stamp.tzinfo is None or stamp.astimezone(CN_TZ).date() != day:
        raise ValueError(f"Hub 资金流采集时间缺少时区或与 {day} 不符")
    return stamp.astimezone(CN_TZ)


def _map_rows(records: list, count: int, day: date, slot: str, stamp: str, field_map: dict) -> list[dict]:
    if not isinstance(records, list) or not records or type(count) is not int or len(records) != count:
        raise ValueError(f"Hub {slot} 资金流记录为空或条数不符")
    symbols = set()
    business_date = day.isoformat()
    for row in records:
        symbol = row.get("symbol") if isinstance(row, dict) else None
        if not isinstance(symbol, str) or not symbol.strip() or row.get("date") != business_date:
            raise ValueError(f"Hub {slot} 资金流缺少标的或交易日与 {day} 不符")
        if symbol in symbols:
            raise ValueError(f"Hub {slot} 资金流标的重复")
        symbols.add(symbol)
        net = row.get("net")
        if slot == _CLOSE and row.get("total_amount") and net is None:
            raise ValueError(f"Hub {slot} 有成交但主力净流入为空")
        if "net" not in row or (net is not None and (type(net) not in (float, int) or not math.isfinite(net))):
            raise ValueError(f"Hub {slot} 主力净流入字段缺失或无效")
    mapped = ext_pull._apply_field_map(records, field_map)
    for output in mapped:
        output["盘次"] = slot
        output["采集时间"] = stamp
    return mapped


def _close_rows(context: ExtCollectorContext, pull: PullConfig, base: str, last_time: str) -> list[dict]:
    # Hub 先写历史归档、再发布 records。读一行确认发布时间和全量条数，避免轮询旧日全表。
    day = context.target_date
    latest = _request(pull, context.config_id, f"{base}/records", {"limit": "1"})
    if latest is None or latest.get("date") != day.isoformat():
        return []
    stamp = _capture(latest.get("updated_at"), day)
    if stamp.strftime("%H:%M") < _CLOSE_START:
        return []
    if stamp.isoformat() <= last_time:
        raise ValueError("Hub 收盘时间未晚于盘中记录，保留原数据")
    compact = day.strftime("%Y%m%d")
    archive = _request(pull, context.config_id, f"{base}/history/{compact}")
    if archive is None:
        return []
    records = archive.get("records")
    if archive.get("date") != compact or not isinstance(records, list) or records[:1] != latest.get("records"):
        raise ValueError("Hub 收盘归档与最新发布记录不一致")
    return _map_rows(records, latest.get("count"), day, _CLOSE, stamp.isoformat(), pull.field_map or _FIELDS)


def _unpack(payload: dict, day: date, since: str | None, field_map: dict[str, str]) -> ExtCollectorResult:
    compact = day.strftime("%Y%m%d")
    if payload.get("date") != compact or not isinstance(payload.get("slots"), list):
        raise ValueError(f"Hub 盘中资金流响应格式或日期异常，要求 {day}")
    rows, errors = [], []
    last = since
    for snapshot in payload["slots"]:
        if not isinstance(snapshot, dict) or snapshot.get("date") != compact:
            raise ValueError(f"Hub 资金流盘次日期与 {day} 不符")
        slot = snapshot.get("slot")
        if not isinstance(slot, str) or not _SLOT.fullmatch(slot) or (last and slot <= last):
            raise ValueError("Hub 资金流盘次格式或顺序异常")
        captured = _capture(snapshot.get("captured_at"), day)
        if captured.strftime("%H:%M") < slot:
            raise ValueError(f"Hub {slot} 资金流采集时间与 {day} 不符")
        mapped = _map_rows(
            snapshot.get("records"), snapshot.get("count"), day, slot, captured.isoformat(), field_map,
        )
        if snapshot.get("failed_batches"):
            for row in mapped:
                row[_PARTIAL] = True
            errors.append(f"{slot} 有 {snapshot['failed_batches']} 批未采集成功")
        rows.extend(mapped)
        last = slot
    if not rows:
        return ExtCollectorResult(skipped_reason=f"{day} 暂无新盘次")
    return ExtCollectorResult(
        rows=tuple(rows), allow_empty=False, replace_partition=False, partial_errors=tuple(errors),
        message=f"{day} 更新至 {last}，新增 {len(rows)} 条资金流",
    )


class HubCapitalFlow(ExtCollector):
    label = "TSP Hub 盘中资金流"
    description = "按盘次增量读取，15:10 起追加收盘归档。时间列选「采集时间」，建议每 5 分钟拉取至 15:50"
    params_schema: ClassVar[dict] = {"base_url": {"type": "string", "label": "Hub 地址", "default": ""}}
    default_fields = (
        {"name": "盘次", "dtype": "string"},
        {"name": "采集时间", "dtype": "string"},
        *(
            {"name": name, "dtype": {"name": "string", "date": "string", "rank": "int"}.get(key, "float")}
            for key, name in _FIELDS.items()
        ),
    )

    def collect(self, context: ExtCollectorContext) -> ExtCollectorResult:
        config = ExtConfigStore(context.data_dir).get(context.config_id)
        if not config or not config.pull or config.mode != "timeseries" or config.pull.time_field != "采集时间":
            raise ValueError("Hub 资金流需要时序表，时间列请设为「采集时间」")
        day, pull, now = context.target_date, config.pull, cn_now()
        since, last_time, closed = _cursor(context)
        clock = now.strftime("%H:%M")
        if since == "11:30" and day == now.date() and "11:30" <= clock < "13:00":
            return ExtCollectorResult(skipped_reason="上午资金流已更新至 11:30，午休暂停拉取")
        if closed and since == "15:00":
            return ExtCollectorResult(skipped_reason=f"{day} 已同步 15:00 和收盘归档 {closed[11:19]}")

        base = _base_url(context)
        due = not context.is_test and not closed and day == now.date() and clock >= _CLOSE_START
        live = ExtCollectorResult(skipped_reason=f"Hub 暂无 {day} 新盘次")
        if since != "15:00":
            params = {"tail": "1"} if context.is_test else ({"since": since} if since else {})
            try:
                payload = _request(pull, context.config_id, f"{base}/intraday/day/{day}", params)
            except (httpx.HTTPError, ValueError) as exc:
                if not due:
                    raise
                # 盘中接口临时不可用时仍独立取归档。缺失的盘次下次从原游标继续。
                live = ExtCollectorResult(partial_errors=(f"盘中资金流待重试 ({type(exc).__name__})",))
                payload = None
            if payload is not None:
                live = _unpack(payload, day, since, pull.field_map or _FIELDS)
                if live.rows:
                    last_time = max(last_time, max(row["采集时间"] for row in live.rows))
                    if closed and last_time >= closed:
                        raise ValueError("盘中采集时间与已同步的收盘记录冲突")
        if not due:
            return live
        try:
            closing = _close_rows(context, pull, base, last_time)
        except (httpx.HTTPError, ValueError) as exc:
            if not live.rows:
                raise
            # 同一轮补到了盘中末盘，即使归档暂时失败也保留它，下一轮再取收盘。
            return ExtCollectorResult(
                rows=live.rows, message=live.message, replace_partition=False,
                partial_errors=(*live.partial_errors, f"收盘归档待重试 ({type(exc).__name__})"),
            )
        if not closing:
            if live.rows:
                return live
            if live.partial_errors:
                raise ValueError(live.partial_errors[0])
            return ExtCollectorResult(skipped_reason=f"{day} 等待 Hub 发布收盘归档")
        return ExtCollectorResult(
            rows=(*live.rows, *closing), allow_empty=False, replace_partition=False,
            partial_errors=live.partial_errors,
            message=f"{day} 已同步收盘归档 {closing[0]['采集时间'][11:19]}，共 {len(closing)} 条",
        )


def setup(registrar: BackendExtensionRegistrar) -> None:
    registrar.register_ext_collector(COLLECTOR_ID, HubCapitalFlow())
