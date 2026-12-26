"""同花顺 1 分钟 K 客户端。

改编自 a-stock-data V3.11.2 的 ``ths_kline``（§1.9）：
https://github.com/simonlin1212/a-stock-data/tree/e48df42f8ca9fdd1096016f12d1e2db3e1caf2c1
Copyright 2026 Simon Lin，Apache-2.0。

本文件的主要修改：改用 httpx；只保留 TSP 需要的 1 分钟不复权路径；
输入输出改用标准交易所后缀；成交量由股/份转换为手；用日线核对历史截断。
"""
from __future__ import annotations

import math
import time
from datetime import datetime, timedelta, timezone
from datetime import time as datetime_time
from typing import Any

import httpx

THS_KLINE_URL = "https://quota-h.10jqka.com.cn/fuyao/common_hq_aggr/quote/v1/single_kline"
DATA_FIELDS = ["1", "7", "8", "9", "11", "13", "19"]
BEIJING = timezone(timedelta(hours=8))
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class ThsSourceError(RuntimeError):
    """上游请求失败或响应不再符合已验证的契约。"""


def ths_symbol(symbol: str) -> tuple[str, str]:
    """TSP 标准代码 →（同花顺代码，市场号），映射取自上游 §1.9。"""
    try:
        digits, suffix = symbol.strip().upper().split(".")
    except ValueError as exc:
        raise ValueError(f"标的使用 600519.SH / 000001.SZ / 920982.BJ 格式: {symbol!r}") from exc
    if len(digits) != 6 or not digits.isdigit() or suffix not in {"SH", "SZ", "BJ"}:
        raise ValueError(f"不支持的标的代码: {symbol!r}")
    if suffix == "BJ":
        return digits, "151"
    if suffix == "SH":
        if digits.startswith("000"):
            prefix = "1A" if digits in {"000001", "000002", "000003"} else "1B"
            return prefix + digits[2:], "16"
        if digits.startswith("5"):
            return digits, "20"
        if digits.startswith("11"):
            return digits, "19"
        return digits, "18" if digits.startswith("900") else "17"
    if digits.startswith("399"):
        return digits, "32"
    if digits.startswith(("15", "16", "18")):
        return digits, "36"
    if digits.startswith("12"):
        return digits, "35"
    if digits.startswith("11"):
        raise ValueError(f"沪市可转债应使用 .SH 后缀: {symbol!r}")
    return digits, "34" if digits.startswith("200") else "33"


def _wallclock(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(BEIJING).replace(tzinfo=None)
    return value


def _epoch_ms(value: datetime) -> int:
    return int(value.replace(tzinfo=BEIJING).timestamp() * 1000)


def _number(value: Any, *, required: bool = False) -> float | None:
    """沿用上游数值纪律：布尔值和无法识别的内容报错，不把 NaN 当行情。"""
    if value is None:
        if required:
            raise ThsSourceError("来源的必填数值为空")
        return None
    if isinstance(value, bool):
        raise ThsSourceError(f"来源在数值字段给了布尔值 {value!r}")
    if isinstance(value, str) and value.replace(",", "").strip() in {"", "-", "--", "None", "null"}:
        if required:
            raise ThsSourceError("来源的必填数值为空")
        return None
    try:
        number = float(str(value).replace(",", "").strip()) if isinstance(value, str) else float(value)
    except (TypeError, ValueError) as exc:
        raise ThsSourceError(f"来源返回了无法识别的数值 {value!r}") from exc
    if not math.isfinite(number):
        if required:
            raise ThsSourceError(f"来源的必填数值不是有限值 {value!r}")
        return None
    return number


class ThsMinuteClient:
    """有界请求客户端：每标的至多一次分钟请求和一次历史深度核对。"""

    def __init__(
        self,
        *,
        transport: httpx.BaseTransport | None = None,
        retries: int = 1,
        backoff_s: float = 0.5,
    ) -> None:
        self._http = httpx.Client(
            transport=transport,
            timeout=httpx.Timeout(40.0, connect=8.0),
            headers={"User-Agent": USER_AGENT, "Referer": "https://stock.10jqka.com.cn/"},
            follow_redirects=True,
        )
        self._retries = retries
        self._backoff_s = backoff_s

    def close(self) -> None:
        self._http.close()

    def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        last_error: httpx.HTTPError | None = None
        for attempt in range(self._retries + 1):
            if attempt:
                time.sleep(self._backoff_s * attempt)
            try:
                response = self._http.post(THS_KLINE_URL, json=body)
                response.raise_for_status()
                break
            except httpx.HTTPError as exc:
                last_error = exc
        else:
            raise ThsSourceError(f"同花顺分钟请求失败: {type(last_error).__name__}") from last_error
        try:
            payload = response.json()
        except ValueError as exc:
            raise ThsSourceError("同花顺返回的不是 JSON，可能是错误页") from exc
        if (
            not isinstance(payload, dict)
            or payload.get("status_code") != 0
            or not isinstance(payload.get("data"), dict)
        ):
            raise ThsSourceError(f"同花顺 K 线返回错误: {str(payload)[:160]}")
        return payload

    @staticmethod
    def _rows(payload: dict[str, Any], symbol: str, code: str, market: str) -> list[dict[str, Any]]:
        series = payload["data"].get("quote_data")
        if series is None:
            series = []
        if not isinstance(series, list) or not all(isinstance(item, dict) for item in series):
            raise ThsSourceError("同花顺 K 线 quote_data 应为对象列表")
        if not series:
            return []
        if len(series) != 1:
            raise ThsSourceError("同花顺单标的请求返回了多组行情")
        item = series[0]
        bars = item.get("value")
        if bars is None:
            bars = []
        if not isinstance(bars, list):
            raise ThsSourceError("同花顺 K 线 value 应为数组")
        if bars and (str(item.get("code")), str(item.get("market"))) != (code, market):
            raise ThsSourceError(
                f"同花顺返回的是 {item.get('market')}:{item.get('code')}，不是请求的 {market}:{code}"
            )
        if bars and item.get("data_fields") != DATA_FIELDS:
            raise ThsSourceError(f"同花顺 K 线的列变了: {item.get('data_fields')}")

        rows: list[dict[str, Any]] = []
        previous: datetime | None = None
        for bar in bars:
            if not isinstance(bar, list) or len(bar) != 7:
                raise ThsSourceError(f"同花顺 K 线行格式改变: {str(bar)[:120]}")
            stamp_ms = _number(bar[0], required=True)
            stamp = datetime.fromtimestamp(stamp_ms / 1000, BEIJING).replace(tzinfo=None)
            if previous is not None and stamp <= previous:
                raise ThsSourceError(f"同花顺 K 线 {symbol} 时间没有递增（{stamp}）")
            previous = stamp
            values = [_number(value, required=True) for value in bar[1:6]]
            if min(values[:4]) <= 0:
                raise ThsSourceError(f"同花顺 K 线 {symbol} 出现非正价格")
            rows.append({
                "symbol": symbol,
                "datetime": stamp,
                "open": values[0],
                "high": values[1],
                "low": values[2],
                "close": values[3],
                # 上游明确为股（基金为份），TSP 契约为手；不足一手的零头舍弃。
                "volume": math.floor(values[4] / 100.0),
                "amount": _number(bar[6]),
            })
        return rows

    def _request(
        self,
        symbol: str,
        period: str,
        start: datetime | None,
        end: datetime,
    ) -> list[dict[str, Any]]:
        code, market = ths_symbol(symbol)
        body = {
            "code_list": [{"codes": [code], "market": market}],
            "data_fields": DATA_FIELDS,
            "trade_class": "intraday",
            "time_period": period,
            "trade_date": -1,
            "begin_time": _epoch_ms(start) if start is not None else 0,
            "end_time": _epoch_ms(end),
            "adjust_type": "actual",
        }
        rows = self._rows(self._post(body), symbol, code, market)
        return [
            row for row in rows
            if (start is None or row["datetime"] >= start) and row["datetime"] <= end
        ]

    def fetch_minute(
        self,
        symbol: str,
        start_time: datetime | None,
        end_time: datetime | None,
    ) -> list[dict[str, Any]]:
        """返回 canonical 行；休市/停牌可空，来源截短或故障抛 ``ThsSourceError``。"""
        start = _wallclock(start_time)
        end = _wallclock(end_time) or datetime.now(BEIJING).replace(tzinfo=None)
        if start is not None and start > end:
            raise ValueError("分钟 K 开始时间不能晚于结束时间")
        rows = self._request(symbol, "min_1", start, end)
        if start is None:
            return rows

        # 与上游一致：第一根晚于请求起点时用日线判断缺失期间是否真的发生过交易。
        # 对完全空结果也核对，避免把超出约两个月深度误报为“当日无数据”。
        covered_from = rows[0]["datetime"].date() if rows else end.date() + timedelta(days=1)
        probe_end = covered_from - timedelta(days=1)
        if probe_end < start.date():
            return rows
        probe_start = datetime.combine(start.date(), datetime_time.min)
        probe_last = datetime.combine(probe_end + timedelta(days=1), datetime_time.min) - timedelta(milliseconds=1)
        daily = self._request(symbol, "day_1", probe_start, probe_last)
        if any(row["volume"] > 0 for row in daily):
            available = rows[0]["datetime"].date().isoformat() if rows else "无分钟数据"
            raise ThsSourceError(
                f"同花顺 {symbol} 的 1 分钟线未覆盖请求起点 {start.date()}，"
                f"本次最早结果为 {available}；缺失期间日线有成交，不能把截断当作空数据"
            )
        return rows
