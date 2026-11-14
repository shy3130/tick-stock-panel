"""data-hub (:3022) 代理 — 在线事件类数据 (Wind 资金流/涨跌统计、东财龙虎榜/概念)。

平台后端 (.venv, python 3.14) 不能 import data_hub, 统一经本代理 HTTP 转发;
限流/缓存/双源校验全在 data-hub 服务内, 本模块只做转发与降级:
超时/不可达一律返回 {"data": [], "error": ...} (HTTP 200), 前端降级显示
「数据暂不可用」, 不崩页、不弹错。
"""
from __future__ import annotations

import httpx
from fastapi import APIRouter, Query

from app.config import settings

router = APIRouter(prefix="/api/hub", tags=["hub"])

_HUB_TIMEOUT = 8.0  # data-hub 上游限流 (东财 1.2s/票 / wind 串行), 8s 内不回就算取不到
_client = httpx.Client(timeout=_HUB_TIMEOUT)


def _proxy(path: str, params: dict[str, str] | None = None) -> dict:
    """转发 :3022; 任何失败都折叠成空数据 + error, 不抛 5xx。"""
    try:
        resp = _client.get(f"{settings.data_hub_url}{path}", params=params)
        resp.raise_for_status()
        payload = resp.json()
        if isinstance(payload, dict) and "data" in payload:
            return payload
        return {"data": [], "error": "data-hub 返回结构异常", "meta": None}
    except Exception as e:  # noqa: BLE001 — 上游任何异常都走前端降级, 不崩页
        return {"data": [], "error": f"data-hub 不可达: {type(e).__name__}", "meta": None}


@router.get("/market_moneyflow")
def market_moneyflow(code: str = Query(default="881001.WI", max_length=16)):
    """大盘/板块四档资金流分钟序列 (func77, 仅 88xxxx.WI)。"""
    return _proxy("/market_moneyflow", {"code": code})


@router.get("/moneyflow_ratio_daily")
def moneyflow_ratio_daily(code: str = Query(max_length=16)):
    """个股主力净流入占比历史日序列 (func16)。"""
    return _proxy("/moneyflow_ratio_daily", {"code": code})


@router.get("/updown_stat")
def updown_stat(code: str = Query(default="881001.WI", max_length=16)):
    """涨跌统计分钟序列 (func76, 协议只给最近交易日)。"""
    return _proxy("/updown_stat", {"code": code})


@router.get("/lhb")
def lhb(date: str | None = Query(default=None, max_length=10)):
    """全市场龙虎榜; date 缺省由 data-hub 回退最近有数据的交易日。"""
    params = {"date": date} if date else None
    return _proxy("/lhb", params)


@router.get("/concepts")
def concepts(code: str = Query(max_length=32)):
    """单票概念归属 (东财 slist spt=3, 1.2s/票限流)。data={code:[{name,bk,chg,lead}]}。"""
    return _proxy("/concepts", {"code": code})
