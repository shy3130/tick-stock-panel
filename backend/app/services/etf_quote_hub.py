"""ETF 实时行情兜底 — data-hub fund_etf_quote (腾讯场内基金源)。

主链自定义实时源 (:3021 全市场快照) universe 仅股票, ETF 实时价结构性缺失;
自选/订阅的 ETF 走 :3022 腾讯快照补拉。仅按 demand 拉取 (自选 ETF 量级为
个位数), 任何失败折叠为空列表由上层跳过, 不阻塞行情轮 (单函数失败不阻塞)。
"""
from __future__ import annotations

import logging
from datetime import datetime

import httpx

from app.config import settings
from app.services import data_hub_local
from app.market_time import CN_TZ

logger = logging.getLogger(__name__)

_HUB_TIMEOUT_S = 6.0
_client = httpx.Client(timeout=_HUB_TIMEOUT_S)


def _to_tencent_symbol(symbol: str) -> str:
    """'510300.SH' → 'sh510300'; 与 data-hub fund_etf_quote 同前缀规则。"""
    code = symbol.strip().split(".", 1)[0]
    prefix = "sh" if code.startswith(("5", "6", "9")) else "sz"
    return f"{prefix}{code}"


def _quote_ts_ms(raw: str | None) -> int | None:
    """'20261113161447' (北京墙钟) → epoch ms; 解析失败返回 None。"""
    if not raw:
        return None
    try:
        dt = datetime.strptime(str(raw).strip(), "%Y%m%d%H%M%S").replace(tzinfo=CN_TZ)
    except ValueError:
        return None
    return int(dt.timestamp() * 1000)


def _to_float(value) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out else None  # NaN 剔除


def _map_quote(data: dict, symbol: str) -> dict | None:
    """腾讯场内基金字段 → quote_service realtime record 契约。

    volume 单位与主链快照一致 (手) 原样透传; amount 上游 (data-hub
    fund_etf_quote) 已按真成交额口径统一返回元 (腾讯 field35 第三段,
    2026-11-16 probe 实测, 证据 data-hub tmp/probe_etf_amount_20261116.json),
    此处直接透传, 不再做万元换算。
    price 缺失/为 0 的快照丢弃 (fail-closed, 不造零价蜡烛)。
    """
    price = _to_float(data.get("price"))
    if not price:
        return None
    prev = _to_float(data.get("prev_close"))
    pct = _to_float(data.get("pct"))
    change = _to_float(data.get("change"))
    return {
        "symbol": symbol,
        "name": data.get("name") or None,
        "last_price": price,
        "prev_close": prev,
        "open": _to_float(data.get("open")),
        "volume": _to_float(data.get("volume")),
        # 上游已是元 (腾讯 field35 第三段真成交额口径), 与主链/日K一致
        "amount": _to_float(data.get("amount")),
        # quote_service 契约: change_pct 小数制 (0.05 = 5%); 腾讯为百分数
        "change_pct": pct / 100.0 if pct is not None else None,
        "change_amount": change,
        "timestamp": _quote_ts_ms(data.get("time")),
    }


def fetch_etf_realtime(symbols: list[str]) -> list[dict]:
    """按 symbol 列表补拉 ETF 实时快照。失败逐只跳过, 全部失败返回 []。"""
    records: list[dict] = []
    for symbol in symbols:
        params = {"symbol": _to_tencent_symbol(symbol)}
        payload = data_hub_local.call("/api/hub/fund_etf_quote", params)
        if payload is None:  # 本地 data-hub 不可用 → 退回 :3022 HTTP 转发
            try:
                resp = _client.get(
                    f"{settings.data_hub_url}/api/hub/fund_etf_quote",
                    params=params,
                )
                resp.raise_for_status()
                payload = resp.json()
            except Exception as e:  # noqa: BLE001 — 兜底源不可达不阻塞行情轮
                logger.warning("ETF 实时兜底拉取失败 %s: %s", symbol, e)
                continue
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            continue
        mapped = _map_quote(data, symbol)
        if mapped is not None:
            records.append(mapped)
    if symbols and not records:
        logger.warning("ETF 实时兜底本轮 0 条 (请求 %d 只)", len(symbols))
    return records
