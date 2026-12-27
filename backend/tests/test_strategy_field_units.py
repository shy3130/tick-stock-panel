from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.strategy import _validate_change_params
from app.strategy.ai_generator import AIStrategyGenerator
from app.strategy.engine import StrategyEngine
from app.strategy.field_units import validate_comparisons


@pytest.mark.parametrize("rule", [
    'pl.col("change_pct") > 4',
    'pl.col("change_pct") * 100 > 0.04',
    '0.04 < matrix_feature(market, "change_pct") * 100',
    'pl.col("change_pct").is_between(1, 5)',
    'pl.col("change_pct").gt(params.get("minimum", 3))',
    'df["change_pct"] <= -3',
])
def test_ai_rejects_mismatched_ratios(rule):
    with pytest.raises(ValueError, match="change_pct"):
        AIStrategyGenerator._validate_meta_semantics(f"def filter(df,params):\n    return {rule}", {})


def test_valid_rate_inputs_and_percent_defaults():
    item = {"id": "change_pct_min", "label": "最低涨幅%", "default": 4.0}
    meta = {"params": [item]}
    code = 'def filter(df,params):\n    x = float(params.get("change_pct_min", 4.0))\n    return pl.col("change_pct") > x'
    with pytest.raises(ValueError, match="单位不一致"):
        validate_comparisons(code, meta)
    validate_comparisons(code + " / 100", meta)
    validate_comparisons('def filter(df,params):\n    return pl.col("turnover_rate") >= 5', {})
    item.update(label="最低涨幅（小数）", default=0.04)
    validate_comparisons(code.replace("4.0", "0.04"), meta)
    strategy = SimpleNamespace(meta=meta)
    assert StrategyEngine.resolve_params(strategy)["change_pct_min"] == 0.04
    with pytest.raises(HTTPException, match=r"0\.04"):
        _validate_change_params(strategy, {"params": {"change_pct_min": 4}})
    with pytest.raises(ValueError, match=r"0\.04"):
        StrategyEngine.resolve_params(strategy, params={"change_pct_min": 4})


@pytest.mark.parametrize("example", ["3%", "3％", "百分之三"])
def test_decimal_label_examples_in_ai_validation_and_saved_overrides(example):
    from app.api.strategy import StrategyCodeValidateRequest, _prepare_strategy_code

    meta = {"id": "custom_ratio", "name": "涨幅区间", "params": [
        {"id": "change_pct_min", "label": f"涨幅下限（小数，0.03 表示 {example}）", "default": 0.03},
        {"id": "change_pct_max", "label": "涨幅上限（小数，0.06 表示 6%）", "default": 0.06},
    ]}
    code = (
        f"import polars as pl\nMETA = {meta!r}\n"
        "def filter(df, params):\n"
        "    low = params.get('change_pct_min', 0.03)\n"
        "    high = params.get('change_pct_max', 0.06)\n"
        "    return pl.col('change_pct').is_between(low, high) & (pl.col('turnover_rate') >= 5)\n"
    )
    result = AIStrategyGenerator().validate_code(code)
    assert result["valid"], result["error"]
    prepared = _prepare_strategy_code(StrategyCodeValidateRequest(code=code))
    assert prepared["code"] == code
    strategy = SimpleNamespace(meta=prepared["meta"])
    assert StrategyEngine.resolve_params(strategy) == {"change_pct_min": 0.03, "change_pct_max": 0.06}
    with pytest.raises(HTTPException, match="change_pct_min"):
        _validate_change_params(strategy, {"params": {"change_pct_min": 3}})
    with pytest.raises(ValueError, match="change_pct_max"):
        StrategyEngine.resolve_params(strategy, params={"change_pct_max": 6})


@pytest.mark.parametrize(("unit", "label", "ratio"), [
    ("ratio", "涨幅（%）", True),
    ("decimal", "涨幅（百分数）", True),
    ("percent", "涨幅（小数示例）", False),
    (None, "涨幅（%，可保留两位小数）", False),
    (None, "涨幅（保留两位小数，单位为%）", False),
])
def test_explicit_unit_precedes_label_and_precision_is_not_a_unit(unit, label, ratio):
    meta = {"params": [{"id": "change_pct_min", "label": label, "unit": unit, "default": 0.5}]}
    code = 'def filter(df, params):\n    return pl.col("change_pct") > params["change_pct_min"]'
    if ratio:
        validate_comparisons(code, meta)
    else:
        with pytest.raises(ValueError, match="单位不一致"):
            validate_comparisons(code, meta)
        validate_comparisons(code + " / 100", meta)


@pytest.mark.parametrize("expr", [
    'pl.col("change_pct").mul(100).gt(0.04)',
    'pl.col("change_pct").mul(other=pl.lit(100)).round(2).gt(other=0.04)',
    '(pl.col("change_pct") * 100).round(2) > 0.04',
    'pl.col("change_pct").round(4).is_between(lower_bound=1, upper_bound=5)',
    'np.round(matrix_feature(market, "change_pct") * 100, 2) > 0.04',
    'pl.col("change_pct").truediv(0.01).alias("daily") >= 0.04',
    'round(df["change_pct"], 4) <= -3',
])
def test_chained_change_units_checked_before_strategy_save(expr):
    from app.api.strategy import StrategyCodeValidateRequest, _prepare_strategy_code

    code = (
        'import polars as pl\nimport numpy as np\n'
        'META={"id":"check_etf","name":"单位检查","asset_types":["etf"],"params":[]}\n'
        f'def filter(df, params):\n    return {expr}\n'
    )
    with pytest.raises(ValueError, match="change_pct"):
        _prepare_strategy_code(StrategyCodeValidateRequest(code=code))


@pytest.mark.parametrize("expr", [
    'daily.mul(100).round(2) > 4',
    'daily.gt(0.04)',
    'daily.mul(100).truediv(100).gt(0.04)',
    'daily.is_between(lower_bound=0.01, upper_bound=0.05)',
    'pl.col("turnover_rate").round(2) > 4',
])
def test_chain_units_keep_correct_formulas(expr):
    validate_comparisons(f'def filter(df, params):\n    daily = pl.col("change_pct")\n    return {expr}', {})
