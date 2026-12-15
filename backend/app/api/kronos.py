"""Kronos 量价预测 API。

路由前缀: /api/kronos

端点:
  GET  /status   运行依赖、模型加载状态、时间周期与上下文限制
  POST /predict  对指定标的生成未来 K 线与量价分析
"""
from __future__ import annotations

import logging
from datetime import date
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.kronos import service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/kronos", tags=["kronos"])


class BacktestRequest(BaseModel):
    symbol: str = Field(min_length=1, max_length=32, description="A 股正股代码")
    start_date: date
    end_date: date
    timeframe: Literal["1d"] = "1d"
    lookback: int = Field(default=120, ge=service.MIN_CONTEXT, le=service.MAX_CONTEXT)
    pred_len: int = Field(default=5, ge=1, le=service.MAX_BACKTEST_STEPS)
    step: int = Field(default=5, ge=1, le=60, description="窗口起点间隔(K 线根数)")
    temperature: float = Field(default=1.0, ge=0.1, le=2.0)
    top_p: float = Field(default=0.9, ge=0.1, le=1.0)
    sample_count: int = Field(default=1, ge=1, le=10)
    max_windows: int = Field(default=service.DEFAULT_BACKTEST_WINDOWS, ge=1, le=service.MAX_BACKTEST_WINDOWS)
    seed: int | None = Field(default=42, ge=0, le=2**31 - 1)


class PredictRequest(BaseModel):
    symbol: str = Field(min_length=1, max_length=32, description="标的代码, 如 600519.SH")
    timeframe: Literal["1m", "5m", "15m", "30m", "60m", "1d", "1M"] = "1d"
    lookback: int = Field(default=250, ge=service.MIN_CONTEXT, le=service.MAX_CONTEXT,
                          description="使用的最近 K 线根数")
    pred_len: int = Field(default=service.DEFAULT_PRED_LEN, ge=1, le=service.MAX_PRED_LEN,
                          description="预测未来 K 线根数")
    temperature: float = Field(default=1.0, ge=0.1, le=2.0)
    top_p: float = Field(default=0.9, ge=0.1, le=1.0)
    sample_count: int = Field(default=1, ge=1, le=10)


@router.get("/status")
def status() -> dict:
    return {
        **service.engine_status(),
        "min_context": service.MIN_CONTEXT,
        "max_context": service.MAX_CONTEXT,
        "max_pred_len": service.MAX_PRED_LEN,
        "timeframes": [
            {
                "value": key,
                "label": spec.label,
                "default_lookback": spec.default_lookback,
                "intraday": spec.intraday,
            }
            for key, spec in service.TIMEFRAMES.items()
        ],
    }


@router.post("/predict")
def predict(request: Request, req: PredictRequest):
    repo = getattr(request.app.state, "repo", None)
    if repo is None:
        raise HTTPException(503, "数据仓库尚未就绪")
    symbol = req.symbol.strip().upper()
    if not symbol:
        raise HTTPException(400, "symbol 不能为空")
    try:
        return service.predict(
            repo,
            symbol,
            timeframe=req.timeframe,
            lookback=req.lookback,
            pred_len=req.pred_len,
            temperature=req.temperature,
            top_p=req.top_p,
            sample_count=req.sample_count,
        )
    except service.KronosDataError as exc:
        raise HTTPException(400, str(exc)) from exc
    except service.KronosUnavailableError as exc:
        raise HTTPException(503, str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Kronos 预测失败: symbol=%s timeframe=%s", req.symbol, req.timeframe)
        raise HTTPException(500, f"Kronos 预测失败: {exc}") from exc


@router.post("/backtest")
def backtest(request: Request, req: BacktestRequest):
    repo = getattr(request.app.state, "repo", None)
    if repo is None:
        raise HTTPException(503, "数据仓库尚未就绪")
    symbol = req.symbol.strip().upper()
    if not symbol:
        raise HTTPException(400, "symbol 不能为空")
    try:
        return service.backtest(
            repo,
            symbol,
            req.start_date,
            req.end_date,
            timeframe=req.timeframe,
            lookback=req.lookback,
            pred_len=req.pred_len,
            step=req.step,
            temperature=req.temperature,
            top_p=req.top_p,
            sample_count=req.sample_count,
            max_windows=req.max_windows,
            seed=req.seed,
        )
    except service.KronosDataError as exc:
        raise HTTPException(400, str(exc)) from exc
    except service.KronosUnavailableError as exc:
        raise HTTPException(503, str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Kronos 回测失败: symbol=%s", req.symbol)
        raise HTTPException(500, f"Kronos 回测失败: {exc}") from exc
