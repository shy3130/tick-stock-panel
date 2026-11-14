"""自然语言选股条件编译。

本地 A 路只产出结构化条件，最终筛选仍由 ScreenerService.run 完成；
不复制 screener 内核逻辑。
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import uuid
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)

NROUTER_URL = "http://localhost:20128/v1/chat/completions"
DEFAULT_NROUTER_MODEL = "my-chat"
WENCAI_URL = "https://openapi.iwencai.com/v1/query2data"
WENCAI_DAILY_BUDGET = 20
BUDGET_PATH = Path(__file__).with_name("wencai_budget.json")

SCHEMA_PROMPT = """你是 A 股选股条件解析器。把用户中文描述解析成 JSON，只输出 JSON，不输出解释。
允许字段（不得发明其他字段）：
{
  "price": {"min": 数值元, "max": 数值元},
  "market_cap_yi": {"min": 数值亿元, "max": 数值亿元},
  "pe_ttm": {"min": 数值, "max": 数值},
  "change_pct": {"min": 百分数值, "max": 百分数值, "window":交易日, 默认1},
  "turnover_rate": {"min": 百分数值, "max": 百分数值},
  "ma": {"period": 5|10|20|30|60, "relation": "above|below"},
  "volume_ratio": {"min": 数值, "max": 数值, "direction": "up|down"},
  "concepts": ["概念名"],
  "boards": ["主板","创业板","科创板","北交所"],
  "exclude_st": true,
  "name_keywords": ["关键词"]
}
放量默认 volume_ratio.min=1.5；缩量默认 volume_ratio.max=0.8。
示例：
市盈率低于30的低价题材股 -> {"price":{"max":10.0},"pe_ttm":{"max":30.0}}
市值小于100亿且放量突破20日线 -> {"market_cap_yi":{"max":100.0},"volume_ratio":{"min":1.5,"direction":"up"},"ma":{"period":20,"relation":"above"}}
近5日涨幅超10%换手率大于5%的创业板 -> {"change_pct":{"min":10.0,"window":5},"turnover_rate":{"min":5.0},"boards":["创业板"]}
"""


def _json_object(text: str) -> dict[str, Any] | None:
    """Extract and validate the top-level JSON object emitted by the model."""
    candidates = [text.strip()]
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL | re.IGNORECASE)
    if fenced:
        candidates.append(fenced.group(1).strip())
    for candidate in candidates:
        match = re.search(r"(\{.*\})", candidate, re.DOTALL)
        if not match:
            continue
        try:
            value = json.loads(match.group(1))
        except (json.JSONDecodeError, TypeError):
            continue
        return value if isinstance(value, dict) else None
    return None


def _bounded(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value == value and value not in (float("inf"), float("-inf")) else None


def _range(value: Any) -> dict[str, float] | None:
    if not isinstance(value, dict):
        return None
    out: dict[str, float] = {}
    for key in ("min", "max"):
        number = _bounded(value.get(key))
        if number is not None:
            out[key] = number
    return out or None


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def parse_llm_conditions(text: str, llm_call: Any) -> dict[str, Any] | None:
    """解析条件；非法/空结果返回 None，由调用方走问财。"""
    raw = llm_call(
        [
            {"role": "system", "content": SCHEMA_PROMPT},
            {"role": "user", "content": text},
        ]
    )
    value = _json_object(str(raw))
    if not value:
        return None
    out: dict[str, Any] = {}
    parsed: list[str] = []

    for key, converter in (
        ("price", _range),
        ("market_cap_yi", _range),
        ("pe_ttm", _range),
        ("turnover_rate", _range),
    ):
        converted = converter(value.get(key))
        if converted:
            out[key] = converted
            parsed.append(key)

    raw_change = value.get("change_pct")
    if isinstance(raw_change, dict):
        converted = _range(raw_change)
        window = raw_change.get("window")
        if converted:
            if isinstance(window, int) and not isinstance(window, bool) and 1 <= window <= 60:
                converted["window"] = window
            out["change_pct"] = converted
            parsed.append("change_pct")

    raw_ma = value.get("ma")
    if isinstance(raw_ma, dict) and raw_ma.get("period") in {5, 10, 20, 30, 60}:
        relation = str(raw_ma.get("relation") or "").lower()
        if relation in {"above", "below"}:
            out["ma"] = {"period": raw_ma["period"], "relation": relation}
            parsed.append("ma")

    raw_volume = value.get("volume_ratio")
    if isinstance(raw_volume, dict):
        converted = _range(raw_volume)
        direction = str(raw_volume.get("direction") or "").lower()
        if direction not in {"up", "down"} and converted:
            direction = "up" if converted.get("min") is not None else "down"
        if converted:
            out["volume_ratio"] = {"direction": direction, **converted}
            parsed.append("volume_ratio")
        elif direction in {"up", "down"}:
            out["volume_ratio"] = {"direction": direction, "min": 1.5 if direction == "up" else None}
            parsed.append("volume_ratio")

    concepts = _strings(value.get("concepts"))
    if concepts:
        out["concepts"] = concepts[:5]
        parsed.append("concepts")
    boards = [item for item in _strings(value.get("boards")) if item in {"主板", "创业板", "科创板", "北交所"}]
    if boards:
        out["boards"] = list(dict.fromkeys(boards))
        parsed.append("boards")
    if value.get("exclude_st") is True:
        out["exclude_st"] = True
        parsed.append("exclude_st")
    keywords = _strings(value.get("name_keywords"))
    if keywords:
        out["name_keywords"] = keywords[:5]
        parsed.append("name_keywords")

    return {"conditions": out, "parsed_fields": parsed} if out else None


def call_9router(messages: list[dict[str, str]]) -> str:
    """Call the local OpenAI-compatible router. Raises when key/network fails."""
    api_key = os.getenv("NROUTER_API_KEY", "")
    if not api_key:
        raise RuntimeError("NROUTER_API_KEY missing")
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    model = os.getenv("NROUTER_MODEL", DEFAULT_NROUTER_MODEL)
    payload = {"model": model, "messages": messages, "temperature": 0}
    with httpx.Client(timeout=30.0) as client:
        response = client.post(NROUTER_URL, json=payload, headers=headers)
        response.raise_for_status()
        try:
            data = response.json()
        except json.JSONDecodeError:
            # 9router may append a stream terminator even for non-stream chat completions.
            data = _json_object(response.text)
        if not isinstance(data, dict) or not data.get("choices"):
            raise ValueError("9router response missing choices")
    return str(data["choices"][0]["message"]["content"])


def _sql_quote(value: str) -> str:
    return value.replace("'", "''")


def _sql_like(value: str) -> str:
    escaped = _sql_quote(value).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _change_expr(window: int) -> str:
    if window == 5:
        return "momentum_5d"
    return f"(close / LAG(close, {window}) OVER (PARTITION BY symbol ORDER BY date) - 1)"


def compile_conditions(conditions: dict[str, Any]) -> tuple[list[str], list[str], bool]:
    """编译为 ScreenerService.run 可执行的 SQL 片段。

    返回 (sql_conditions, parsed_fields, needs_wencai)。needs_wencai 目前由
    pe_ttm 或本地概念表缺失触发，供 API 层兜底。
    """
    sql: list[str] = []
    parsed: list[str] = []
    for key in conditions:
        if key in {"price", "market_cap_yi", "pe_ttm", "change_pct", "turnover_rate", "ma",
                   "volume_ratio", "concepts", "boards", "exclude_st", "name_keywords"}:
            parsed.append(key)

    price = _range(conditions.get("price"))
    if price:
        if "min" in price:
            sql.append(f"close >= {price['min']}")
        if "max" in price:
            sql.append(f"close <= {price['max']}")

    cap = _range(conditions.get("market_cap_yi"))
    if cap:
        expr = "(close * total_shares)"
        if "min" in cap:
            sql.append(f"{expr} >= {cap['min'] * 1e8}")
        if "max" in cap:
            sql.append(f"{expr} <= {cap['max'] * 1e8}")

    change = _range(conditions.get("change_pct") or {})
    if change:
        window = 1
        raw = conditions.get("change_pct")
        if isinstance(raw, dict) and isinstance(raw.get("window"), int):
            window = max(1, min(60, raw["window"]))
        expr = "change_pct" if window == 1 else _change_expr(window)
        if "min" in change:
            sql.append(f"{expr} >= {change['min'] / 100}")
        if "max" in change:
            sql.append(f"{expr} <= {change['max'] / 100}")

    turnover = _range(conditions.get("turnover_rate"))
    if turnover:
        if "min" in turnover:
            sql.append(f"turnover_rate >= {turnover['min']}")
        if "max" in turnover:
            sql.append(f"turnover_rate <= {turnover['max']}")

    raw_ma = conditions.get("ma")
    if isinstance(raw_ma, dict) and raw_ma.get("period") in {5, 10, 20, 30, 60}:
        relation = "close > ma{period}" if raw_ma.get("relation") == "above" else "close < ma{period}"
        sql.append(relation.format(period=raw_ma["period"]))

    volume = conditions.get("volume_ratio")
    if isinstance(volume, dict):
        values = _range(volume) or {}
        if "min" in values:
            sql.append(f"vol_ratio_5d >= {values['min']}")
        if "max" in values:
            sql.append(f"vol_ratio_5d <= {values['max']}")
        if "min" not in values and volume.get("direction") == "up":
            sql.append("vol_ratio_5d >= 1.5")
        if "max" not in values and volume.get("direction") == "down":
            sql.append("vol_ratio_5d <= 0.8")

    if conditions.get("exclude_st") is True:
        sql.append("upper(coalesce(name, '')) NOT LIKE '%ST%'")

    boards = [item for item in _strings(conditions.get("boards")) if item in {"主板", "创业板", "科创板", "北交所"}]
    if boards:
        prefixes: list[str] = []
        if "主板" in boards:
            prefixes += ["60", "00"]
        if "创业板" in boards:
            prefixes.append("300")
        if "科创板" in boards:
            prefixes.append("688")
        if "北交所" in boards:
            prefixes += ["43", "83", "87", "92"]
        sql.append("(" + " OR ".join(f"symbol LIKE '{prefix}%'" for prefix in prefixes) + ")")

    for keyword in _strings(conditions.get("name_keywords")):
        sql.append(f"name LIKE '{_sql_like(keyword)}'")

    needs_wencai = "pe_ttm" in parsed
    return sql, parsed, needs_wencai


def _board_symbols(symbols: set[str], board: str) -> set[str]:
    if board == "主板":
        return {s for s in symbols if s.startswith(("60", "00"))}
    if board == "创业板":
        return {s for s in symbols if s.startswith("300")}
    if board == "科创板":
        return {s for s in symbols if s.startswith("688")}
    if board == "北交所":
        return {s for s in symbols if s.startswith(("43", "83", "87", "92"))}
    return set()


def concept_pool(repo: Any, names: list[str]) -> set[str]:
    """Read the local ext-data concept snapshot; empty means concept needs wencai."""
    from app.services.ext_data import ExtConfigStore
    from app.services.market_overview_builder import (
        _dimension_field,
        _dimension_values,
        _read_ext_rows,
        _symbol_keys,
    )

    wanted = {name.strip() for name in names if name.strip()}
    if not wanted:
        return set()
    data_dir = repo.store.data_dir
    pool: set[str] = set()
    for config in ExtConfigStore(data_dir).load_all():
        field = _dimension_field(config, "concept")
        if not field:
            continue
        for row in _read_ext_rows(data_dir, config, field):
            members = set(_dimension_values(row.get(field)))
            if not members.intersection(wanted):
                continue
            for raw in _symbol_keys(row, config):
                symbol = str(raw).strip().upper()
                if not symbol:
                    continue
                if "." not in symbol:
                    first = symbol[0]
                    suffix = ".SH" if first in {"5", "6"} else ".SZ" if first in {"0", "3"} else ".BJ"
                    symbol += suffix
                pool.add(symbol)
    return pool


def _code_bool(value: bool) -> str:
    return "True" if value else "False"


def strategy_code(conditions: dict[str, Any], text: str) -> str | None:
    """Generate a minimal custom strategy for currently supported NL conditions."""
    if "pe_ttm" in conditions or conditions.get("concepts"):
        return None
    basic: dict[str, Any] = {"amount_min": None}
    price = _range(conditions.get("price")) or {}
    if "min" in price:
        basic["price_min"] = price["min"]
    if "max" in price:
        basic["price_max"] = price["max"]
    cap = _range(conditions.get("market_cap_yi")) or {}
    if "min" in cap:
        basic["market_cap_min"] = cap["min"] * 1e8
    if "max" in cap:
        basic["market_cap_max"] = cap["max"] * 1e8
    turnover = _range(conditions.get("turnover_rate")) or {}
    if "min" in turnover:
        basic["turnover_min"] = turnover["min"]
    if "max" in turnover:
        basic["turnover_max"] = turnover["max"]

    boards = [item for item in _strings(conditions.get("boards")) if item in {"主板", "创业板", "科创板", "北交所"}]
    board_values: list[str] = []
    if "主板" in boards:
        board_values += ["沪主板", "深主板"]
    if "创业板" in boards:
        board_values.append("创业板")
    if "科创板" in boards:
        board_values.append("科创板")
    if "北交所" in boards:
        board_values.append("北交所")
    if board_values:
        basic["boards"] = board_values
    if conditions.get("exclude_st") is False:
        basic["exclude_st"] = False

    expr_lines: list[str] = ["expr = pl.lit(True)"]
    change = _range(conditions.get("change_pct")) or {}
    window = 1
    raw_change = conditions.get("change_pct")
    if isinstance(raw_change, dict) and isinstance(raw_change.get("window"), int):
        window = raw_change["window"]
    if change and window in {1, 5}:
        field = "change_pct" if window == 1 else "momentum_5d"
        if "min" in change:
            expr_lines.append(f'expr &= pl.col("{field}") >= {change["min"] / 100}')
        if "max" in change:
            expr_lines.append(f'expr &= pl.col("{field}") <= {change["max"] / 100}')
    raw_ma = conditions.get("ma")
    if isinstance(raw_ma, dict) and raw_ma.get("period") in {5, 10, 20, 30, 60}:
        op = ">" if raw_ma.get("relation") == "above" else "<"
        expr_lines.append(f'expr &= pl.col("close") {op} pl.col("ma{raw_ma["period"]}")')
    volume = conditions.get("volume_ratio")
    if isinstance(volume, dict):
        values = _range(volume) or {}
        if "min" in values:
            expr_lines.append(f'expr &= pl.col("vol_ratio_5d") >= {values["min"]}')
        if "max" in values:
            expr_lines.append(f'expr &= pl.col("vol_ratio_5d") <= {values["max"]}')
        if "min" not in values and volume.get("direction") == "up":
            expr_lines.append('expr &= pl.col("vol_ratio_5d") >= 1.5')
        if "max" not in values and volume.get("direction") == "down":
            expr_lines.append('expr &= pl.col("vol_ratio_5d") <= 0.8')
    for keyword in _strings(conditions.get("name_keywords")):
        pattern = re.escape(keyword)
        expr_lines.append(f'expr &= pl.col("name").str.contains("(?i){pattern}")')
    has_basic_filter = basic != {"amount_min": None, "exclude_st": False}
    if len(expr_lines) == 1 and not has_basic_filter:
        return None

    basic_repr = json.dumps(basic, ensure_ascii=False, indent=2)
    description = text.replace('"', "'")[:180]
    return f'''"""自然语言条件策略 — {description}"""

import polars as pl

META = {{
    "id": "custom_nl_strategy",
    "name": "自然语言策略",
    "description": {json.dumps(description, ensure_ascii=False)},
    "tags": ["自然语言"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "basic_filter": {basic_repr},
}}

def filter(df: pl.DataFrame, params: dict):
    del params
    {chr(10).join([expr_lines[0], *("    " + line for line in expr_lines[1:])])}
    return expr
'''


def _read_budget() -> dict[str, Any]:
    try:
        value = json.loads(BUDGET_PATH.read_text(encoding="utf-8"))
        if isinstance(value, dict):
            return value
    except (OSError, json.JSONDecodeError):
        pass
    return {}


class WencaiBudgetError(RuntimeError):
    pass


_budget_lock = threading.Lock()


def consume_wencai_budget() -> int:
    """Atomic-ish process-local daily ledger; raises WencaiBudgetError when full."""
    with _budget_lock:
        data = _read_budget()
        from datetime import date

        today = date.today().isoformat()
        if data.get("date") != today:
            data = {"date": today, "count": 0}
        count = int(data.get("count") or 0)
        if count >= WENCAI_DAILY_BUDGET:
            raise WencaiBudgetError(
                f"今日问财额度已用完({WENCAI_DAILY_BUDGET})，请用本地条件"
            )
        data["count"] = count + 1
        tmp = BUDGET_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(BUDGET_PATH)
        return WENCAI_DAILY_BUDGET - data["count"]




_budget_lock = threading.Lock()


def _wencai_headers(api_key: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "X-Claw-Call-Type": "normal",
        "X-Claw-Skill-Id": "report-search",
        "X-Claw-Skill-Version": "2.0.0",
        "X-Claw-Plugin-Id": "none",
        "X-Claw-Plugin-Version": "none",
        "X-Claw-Trace-Id": uuid.uuid4().hex,
    }


def query_wencai(text: str) -> dict[str, Any]:
    """问财 NL 选股。返回 columns/datas 原始结构，失败抛异常。"""
    api_key = os.getenv("IWENCAI_API_KEY", "")
    if not api_key:
        raise RuntimeError("未配置 IWENCAI_API_KEY，问财兜底不可用")
    consume_wencai_budget()
    headers = _wencai_headers(api_key)
    payload = {"query": text, "page": "1", "limit": "100", "is_cache": "1", "expand_index": "false"}
    with httpx.Client(timeout=30.0) as client:
        response = client.post(WENCAI_URL, json=payload, headers=headers)
        response.raise_for_status()
        data = response.json()
    if int(data.get("status_code") or 0) != 0:
        raise RuntimeError(f"问财返回异常: {data.get('error') or data.get('status_code')}")
    return {
        "columns": data.get("columns") or [],
        "datas": data.get("datas") or [],
        "row_count": data.get("row_count") or len(data.get("datas") or []),
    }
