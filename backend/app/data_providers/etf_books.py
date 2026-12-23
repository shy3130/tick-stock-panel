"""工作台 ETF 盘口数据源。所有接口返回带原始时间戳的快照，价格为元，数量为手。"""

from __future__ import annotations

import os
from datetime import datetime

import httpx
import polars as pl

from app.market_time import CN_TZ
from app.services.etf_access import EtfDataError, require_direct_source


def _flat(symbol, stamp, asks, bids):
    item = {"symbol": symbol, "datetime": stamp}
    for side, levels in (("ask", asks), ("bid", bids)):
        if len(levels) > 5:
            raise EtfDataError("盘口超过五档")
        for i in range(5):
            price, volume = levels[i][:2] if i < len(levels) else (0, 0)
            item[f"{side}{i + 1}"] = float(price or 0)
            item[f"{side}_volume{i + 1}"] = float(volume or 0)
    return item


def _tencent(symbols):
    require_direct_source("tencent")
    codes = {s[-2:].lower() + s[:6]: s for s in symbols}
    response = httpx.get("https://qt.gtimg.cn/q=" + ",".join(codes), timeout=8)
    response.raise_for_status()
    rows = []
    for line in response.content.decode("gb18030").splitlines():
        key, _, payload = line.partition("=")
        symbol = codes.get(key.removeprefix("v_"))
        if not symbol:
            continue
        values = payload.split("~")
        if len(values) < 31 or values[2] != symbol[:6]:
            raise EtfDataError(f"{symbol} 腾讯盘口响应格式或代码错误")
        stamp = datetime.strptime(values[30], "%Y%m%d%H%M%S")
        asks = [values[n : n + 2] for n in range(19, 29, 2)]
        bids = [values[n : n + 2] for n in range(9, 19, 2)]
        rows.append(_flat(symbol, stamp, asks, bids))
    return rows


def _route(approved_provider):
    from app.data_providers import custom
    from app.data_providers.registry import get_provider
    from app.services import preferences

    name = preferences.configured_depth5_data_provider()
    if not approved_provider or name != approved_provider:
        raise EtfDataError("五档来源已变更，请重新核对接收方和授权")
    if name == "tickflow":
        return get_provider(name)
    if not custom.provider_has_dataset(name, "depth5"):
        raise EtfDataError("当前数据源未声明 depth5 能力")
    return custom.get_provider(name)


def _levels(book, side):
    if side + "s" in book:
        return book[side + "s"]
    return list(zip(book[side + "_prices"], book[side + "_volumes"], strict=True))


def live_books(source, symbols, approved_provider=None):
    try:
        return _live_books(source, symbols, approved_provider)
    except Exception as exc:
        if isinstance(exc, EtfDataError):
            raise
        raise EtfDataError("五档请求失败，请检查数据源、授权和行情格式") from None


def _live_books(source, symbols, approved_provider):
    if source == "tencent":
        return _tencent(symbols)
    data = _route(approved_provider).get_depth_batch(symbols)
    rows = []
    for symbol in symbols:
        book = data.get(symbol)
        if not book:
            continue
        stamp = book.get("datetime") or book.get("timestamp")
        if not stamp:
            raise EtfDataError(f"{symbol} 当前五档源没有行情时间，不能用本机时间代替")
        if isinstance(stamp, (int, float)):
            stamp = datetime.fromtimestamp(stamp / 1000, CN_TZ).replace(tzinfo=None)
        rows.append(_flat(symbol, stamp, _levels(book, "ask"), _levels(book, "bid")))
    return rows


def _zhun_rows(payload, symbol, day):
    if payload.get("code") != "00000":
        raise EtfDataError("历史五档接口拒绝请求，请检查订阅年份、密钥和频率")
    data = payload.get("data")
    if not data:
        return []
    fields = data["keys"]
    if len(set(fields)) != len(fields):
        raise EtfDataError("历史五档接口存在重复字段")
    rows = []
    for values in data["data"]:
        r = dict(zip(fields, values, strict=True))
        if r["date"] != day.isoformat() or r["code"] != symbol[:6]:
            raise EtfDataError("历史盘口代码或日期与请求不符")
        stamp = datetime.strptime(str(r["time"]), "%Y%m%d%H%M%S")
        # 集合竞价虚拟匹配价与未匹配量不构成同一时刻的连续竞价委托簿。
        if stamp.strftime("%H:%M:%S") < "09:25:00":
            continue
        sides = [
            [(r[f"{side}{i}_p"], float(r[f"{side}{i}_v"]) / 100) for i in range(1, 6)]
            for side in "ab"
        ]
        rows.append(_flat(symbol, stamp, *sides))
    return rows


def history_source(source, approved_provider=None):
    if source == "route":
        try:
            fn = getattr(_route(approved_provider), "get_etf_depth_history", None)
        except EtfDataError:
            raise
        except Exception:  # noqa: BLE001
            raise EtfDataError("五档插件加载失败，请检查数据源和授权") from None
        if not callable(fn):
            raise EtfDataError(
                "当前五档源只提供快照。请使用支持 get_etf_depth_history 的插件、历史接口或导入历史文件"
            )

        def history(symbol, day):
            try:
                data = fn(symbol, day)
                return data.to_dicts() if isinstance(data, pl.DataFrame) else list(data)
            except Exception:  # noqa: BLE001
                raise EtfDataError("历史五档插件请求失败，请核对授权、日期和数据格式") from None

        return history
    if source != "zhundata":
        raise EtfDataError("请先选择一个历史五档源")
    key = os.environ.get("ZHUNDATA_API_KEY", "").strip()
    if not key:
        raise EtfDataError("历史五档需要 ZHUNDATA_API_KEY 和对应年份的 ETF Tick 权限")

    def zhun(symbol, day):
        response = httpx.post(
            "https://zhundata.cn/api/zhunzi_v1/hist-quotes/etf-tick",
            headers={"x-api-key": key},
            json={"code": symbol[:6], "date": day.isoformat()},
            timeout=18,
        )
        response.raise_for_status()
        return _zhun_rows(response.json(), symbol, day)

    return zhun
