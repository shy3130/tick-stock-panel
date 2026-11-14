from __future__ import annotations

import ast
import json
from dataclasses import dataclass
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api import nl_strategy as api
from app.services import nl_strategy as service


def test_parse_llm_conditions_accepts_only_whitelisted_fields():
    def llm(messages):
        return '```json\n{"price":{"min":1,"max":10},"market_cap_yi":{"max":100},"volume_ratio":{"direction":"up"},"concepts":"新能源汽车","boards":["创业板"],"junk":{"x":1}}\n```'

    parsed = service.parse_llm_conditions("任意", llm)
    assert parsed is not None
    assert parsed["conditions"]["price"] == {"min": 1.0, "max": 10.0}
    assert parsed["conditions"]["volume_ratio"]["min"] == 1.5
    assert parsed["conditions"]["concepts"] == ["新能源汽车"]
    assert "junk" not in parsed["conditions"]
    assert set(parsed["parsed_fields"]) == {"price", "market_cap_yi", "volume_ratio", "concepts", "boards"}


def test_parse_llm_conditions_rejects_non_json():
    assert service.parse_llm_conditions("x", lambda messages: "不是 JSON") is None


def test_compile_conditions_matches_screener_columns():
    sql, parsed, needs_wencai = service.compile_conditions({
        "market_cap_yi": {"max": 100},
        "volume_ratio": {"min": 1.5, "direction": "up"},
        "ma": {"period": 20, "relation": "above"},
        "change_pct": {"min": 10, "window": 5},
        "turnover_rate": {"min": 5},
        "boards": ["创业板"],
        "exclude_st": True,
    })
    assert sql == [
        "(close * total_shares) <= 10000000000.0",
        "momentum_5d >= 0.1",
        "turnover_rate >= 5.0",
        "close > ma20",
        "vol_ratio_5d >= 1.5",
        "upper(coalesce(name, '')) NOT LIKE '%ST%'",
        "(symbol LIKE '300%')",
    ]
    assert parsed
    assert needs_wencai is False


def test_pe_ttm_compiles_to_wencai_fallback():
    sql, parsed, needs_wencai = service.compile_conditions({"price": {"max": 10}, "pe_ttm": {"max": 30}})
    assert sql == ["close <= 10.0"]
    assert parsed == ["price", "pe_ttm"]
    assert needs_wencai is True


def test_strategy_code_is_safe_python(tmp_path):
    code = service.strategy_code({"market_cap_yi": {"max": 100}, "volume_ratio": {"direction": "up"}}, "市值小于100亿放量")
    assert code and "import polars as pl" in code
    ast.parse(code)
    from app.strategy.ai_generator import AIStrategyGenerator

    meta = AIStrategyGenerator._extract_meta(code)
    AIStrategyGenerator._validate_safety(code)
    AIStrategyGenerator._validate_meta_semantics(code, meta)
    assert service.strategy_code({"pe_ttm": {"max": 30}}, "PE") is None


@dataclass
class _Result:
    rows: list[dict]
    total: int
    elapsed_ms: float = 1.0


class _Service:
    def __init__(self, repo, asset_type="stock"):
        del repo, asset_type

    def latest_date(self):
        from datetime import date

        return date(2026, 11, 14)

    def run(self, **kwargs):
        assert kwargs["conditions"]
        return _Result(rows=[{"symbol": "300001.SZ"}], total=1)


def _request(tmp_path):
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=repo)))


def test_local_endpoint_uses_screener_service(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "ScreenerService", _Service)
    req = api.NaturalStrategyRequest(text="市值小于100亿且放量", conditions={"market_cap_yi": {"max": 100}})
    result = api._local_rows(_request(tmp_path), req)
    assert result and result["engine"] == "local"
    assert result["total"] == 1
    assert result["strategy_code"]


def test_forced_wencai_without_key_is_graceful(tmp_path, monkeypatch):
    monkeypatch.delenv("IWENCAI_API_KEY", raising=False)
    with pytest.raises(HTTPException) as excinfo:
        api._wencai_result("茅台概念")
    assert excinfo.value.status_code == 400
    assert "IWENCAI_API_KEY" in excinfo.value.detail


def test_wencai_budget_is_rolling(tmp_path, monkeypatch):
    service.BUDGET_PATH = tmp_path / "budget.json"
    from datetime import date

    today = date.today().isoformat()
    service.BUDGET_PATH.write_text(json.dumps({"date": today, "count": service.WENCAI_DAILY_BUDGET}))
    with pytest.raises(service.WencaiBudgetError, match="今日问财额度已用完"):
        service.consume_wencai_budget()
