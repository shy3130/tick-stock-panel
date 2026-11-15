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
_HUB_EXT_TIMEOUT = 30.0  # 个股扩展域 (研报分页/问财降级/cninfo 慢), 对齐 data-hub 路由侧 30s 保护
_ext_client = httpx.Client(timeout=_HUB_EXT_TIMEOUT)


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

def _norm_code(code: str) -> str:
    """600036.SH → 600036: data-hub 个股域函数只收 6 位裸码 (zfill 不剥后缀)。"""
    return (code or "").strip().split(".", 1)[0]

def _proxy_ext(path: str, params: dict[str, str] | None = None) -> dict:
    """扩展域转发: 与 _proxy 同降级语义 (HTTP 200 + 空数据 + error), 但走 30s 超时客户端。"""
    try:
        resp = _ext_client.get(f"{settings.data_hub_url}{path}", params=params)
        resp.raise_for_status()
        payload = resp.json()
        if isinstance(payload, dict) and "data" in payload:
            return payload
        return {"data": [], "error": "data-hub 返回结构异常", "meta": None}
    except Exception as e:  # noqa: BLE001 — 同 _proxy, 上游任何异常都折叠给前端降级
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


# ── 个股扩展域 (2026-11-16, 下钻页 6 页签): 路径与 data-hub /api/hub/* 1:1 ──

@router.get("/money_flow")
def money_flow(code: str = Query(max_length=16), mode: str = Query(default="minute", max_length=8)):
    """个股资金流 (mode=minute 当日分时 / daily 近120日, 单位元)。"""
    return _proxy_ext("/api/hub/money_flow", {"code": _norm_code(code), "mode": mode})

@router.get("/margin")
def margin(code: str = Query(max_length=16)):
    """融资融券明细 (近30日, 单位元)。"""
    return _proxy_ext("/api/hub/margin", {"code": _norm_code(code)})

@router.get("/lhb_stock")
def lhb_stock(code: str = Query(max_length=16)):
    """单票龙虎榜聚合 (上榜记录+席位TOP5+机构动向, 金额单位万)。"""
    return _proxy_ext("/api/hub/lhb_stock", {"code": _norm_code(code)})

@router.get("/block_trade")
def block_trade(code: str = Query(max_length=16)):
    """大宗交易记录 (近20笔)。"""
    return _proxy_ext("/api/hub/block_trade", {"code": _norm_code(code)})

@router.get("/lockup")
def lockup(code: str = Query(max_length=16)):
    """限售解禁 (历史 + 未来90天待解禁)。"""
    return _proxy_ext("/api/hub/lockup", {"code": _norm_code(code)})

@router.get("/reports")
def reports(code: str = Query(max_length=16), max_pages: int = Query(default=1, ge=1, le=5)):
    """个股研报列表 (东财 reportapi)。"""
    return _proxy_ext("/api/hub/reports", {"code": _norm_code(code), "max_pages": str(max_pages)})

@router.get("/announcements")
def announcements(code: str = Query(max_length=16)):
    """巨潮公告 (降级时 meta.source=tdx, data 形状为 {f10_summary})。"""
    return _proxy_ext("/api/hub/announcements", {"code": _norm_code(code)})

@router.get("/news")
def news(code: str = Query(max_length=16)):
    """东财个股新闻。"""
    return _proxy_ext("/api/hub/news", {"code": _norm_code(code)})

@router.get("/eps")
def eps(code: str = Query(max_length=16)):
    """机构一致预期 EPS (THS 表透传, 键为中文列名)。"""
    return _proxy_ext("/api/hub/eps", {"code": _norm_code(code)})

@router.get("/hot_concept")
def hot_concept(code: str = Query(max_length=16)):
    """东财个股热门概念命中。"""
    return _proxy_ext("/api/hub/hot_concept", {"code": _norm_code(code)})

@router.get("/fund_etf_quote")
def fund_etf_quote(symbol: str = Query(max_length=32)):
    """腾讯场内 ETF 实时行情 (symbol 如 sh510300, data-hub 侧自动补前缀)。"""
    return _proxy_ext("/api/hub/fund_etf_quote", {"symbol": symbol})

@router.get("/dividend_history")
def dividend_history(code: str = Query(max_length=16)):
    """分红送转历史 (近20条)。"""
    return _proxy_ext("/api/hub/dividend_history", {"code": _norm_code(code)})
