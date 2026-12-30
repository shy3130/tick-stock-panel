"""自然语言 → 选股条件 → ScreenerService."""
from __future__ import annotations

import logging
import re
from datetime import date
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.services import nl_strategy
from app.services.daily_health import DailyIntegrityError
from app.services.screener import ScreenerService

logger = logging.getLogger(__name__)
router = APIRouter(tags=["strategy"])


class NaturalStrategyRequest(BaseModel):
    text: str = Field(default="", max_length=500)
    engine: Literal["local", "wencai"] = "local"
    # 前端条件卡可微调后重筛；与首次 LLM 产物同 schema。
    conditions: dict[str, Any] | None = None
    limit: int = Field(default=50, ge=1, le=200)
    as_of: date | None = None


def _local_rows(request: Request, req: NaturalStrategyRequest) -> dict[str, Any] | None:
    """Run local conditions; None means fallback is needed."""
    conditions = req.conditions or {}
    sql_conditions, parsed_fields, needs_wencai = nl_strategy.compile_conditions(conditions)
    if not sql_conditions or needs_wencai:
        return None
    pool: set[str] | None = None
    concepts = conditions.get("concepts")
    if isinstance(concepts, list) and concepts:
        concept_symbols = nl_strategy.concept_pool(request.app.state.repo, [str(v) for v in concepts])
        if not concept_symbols:
            return None
        pool = concept_symbols
    svc = ScreenerService(request.app.state.repo, asset_type="stock")
    as_of = req.as_of or svc.latest_date()
    if not as_of:
        raise HTTPException(400, "无可用数据日期 — 请先运行盘后管道")
    result = svc.run(as_of=as_of, conditions=sql_conditions, pool=pool, limit=req.limit)
    return {
        "engine": "local",
        "text": req.text,
        "conditions": conditions,
        "parsed_fields": parsed_fields,
        "sql_conditions": sql_conditions,
        "pool": sorted(pool or []),
        "rows": result.rows,
        "total": result.total,
        "as_of": as_of.isoformat(),
        "elapsed_ms": result.elapsed_ms,
        "warnings": [],
        "message": "",
        "strategy_code": nl_strategy.strategy_code(conditions, req.text),
    }


def _symbol_from_wencai(row: dict[str, Any], columns: list[dict[str, Any]]) -> str | None:
    for column in columns:
        key = str(column.get("key") or column.get("index_name") or "")
        if key and any(word in key.upper() for word in ("CODE", "SYMBOL", "股票代码", "代码")):
            value = row.get(key)
            if value:
                return str(value).strip().upper()
    for key in ("股票代码", "代码", "code", "symbol"):
        if row.get(key):
            return str(row[key]).strip().upper()
    return None


def _wencai_result(text: str) -> dict[str, Any]:
    try:
        data = nl_strategy.query_wencai(text)
        if data["row_count"] == 0 and "概念" in text:
            match = re.search(r"(.{1,12}?)概念", text)
            if match:
                core = match.group(1)
                retry_query = f"贵州{core}概念股" if core == "茅台" else f"{core}概念股"
                data = nl_strategy.query_wencai(retry_query)
    except nl_strategy.WencaiBudgetError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        logger.warning("wencai fallback failed: %s", exc)
        raise HTTPException(502, f"问财兜底失败: {exc}") from exc
    symbols: list[str] = []
    for row in data["datas"]:
        symbol = _symbol_from_wencai(row, data["columns"])
        if symbol and symbol not in symbols:
            symbols.append(symbol)
    return {
        "engine": "wencai",
        "text": text,
        "conditions": {"query": text},
        "parsed_fields": ["wencai_query"],
        "sql_conditions": [],
        "pool": symbols,
        "rows": data["datas"],
        "total": data["row_count"],
        "as_of": None,
        "elapsed_ms": None,
        "warnings": [],
        "message": "已使用问财兜底",
        "wencai_columns": data["columns"],
    }


@router.post("/api/strategy/nl")
def natural_strategy(req: NaturalStrategyRequest, request: Request):
    text = req.text.strip()
    if req.engine == "wencai":
        if not text:
            raise HTTPException(400, "text 不能为空")
        return _wencai_result(text)

    conditions = req.conditions
    if not conditions:
        if not text:
            raise HTTPException(400, "text 或 conditions 必须提供其一")
        try:
            parsed = nl_strategy.parse_llm_conditions(text, nl_strategy.call_9router)
        except Exception as exc:  # noqa: BLE001 — key缺失/网络/JSON解析都统一走问财
            logger.info("local LLM unavailable, using wencai: %s", exc)
            parsed = None
        if parsed is None:
            return _wencai_result(text)
        conditions = parsed["conditions"]

    concepts = conditions.get("concepts")
    if isinstance(concepts, list) and concepts and not nl_strategy.concept_pool(
        request.app.state.repo, [str(v) for v in concepts]
    ):
        return _wencai_result(req.text)

    try:
        local = _local_rows(request, req.model_copy(update={"conditions": conditions}))
    except DailyIntegrityError as exc:
        logger.warning("local screener blocked by data integrity, using wencai: %s", exc)
        return _wencai_result(text)
    if local:
        return local
    # 本地字段缺失/概念表无数据时问财兜底；若 A 路曾可用但结果为空，也算完成。
    sql_conditions, parsed_fields, needs_wencai = nl_strategy.compile_conditions(conditions)
    if sql_conditions and not needs_wencai:
        return {
            "engine": "local",
            "text": text,
            "conditions": conditions,
            "parsed_fields": parsed_fields,
            "sql_conditions": sql_conditions,
            "pool": [],
            "rows": [],
            "total": 0,
            "as_of": None,
            "elapsed_ms": None,
            "warnings": [],
            "message": "本地条件命中 0",
            "strategy_code": nl_strategy.strategy_code(conditions, text),
        }
    return _wencai_result(text)
