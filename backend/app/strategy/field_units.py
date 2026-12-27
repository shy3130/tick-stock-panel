"""日线策略的字段单位。只检查能静态识别的直接比较，不改写策略或用户参数。"""

import ast
import math
import re
from itertools import pairwise


def _parameter_unit(item: dict) -> str | None:
    """先看声明，再看标签的第一个单位。“保留两位小数”只描述精度。"""
    unit = str(item.get("unit", "")).strip().lower()
    if unit in ("ratio", "decimal"):
        return "ratio"
    if unit in ("percent", "percentage", "%", "％"):
        return "percent"
    marker = re.search(r"[%％]|百分|(?<!位)小数(?!点)", str(item.get("label", "")))
    if marker:
        return "ratio" if marker[0] == "小数" else "percent"
    return None


def ratio_parameter(item: dict) -> bool:
    """显式百分数输入沿用旧策略的 /100 换算。"""
    unit = _parameter_unit(item)
    return unit == "ratio" or (unit is None and item.get("id") in ("change_pct_min", "change_pct_max"))


def validate_change_params(meta: dict, values: dict) -> None:
    for item in meta.get("params") or []:
        if not isinstance(item, dict) or not ratio_parameter(item):
            continue
        key = item.get("id")
        value = values.get(key, item.get("default"))
        if value is None or key not in ("change_pct_min", "change_pct_max"):
            continue
        try:
            valid = math.isfinite(float(value)) and abs(float(value)) < 1
        except (ValueError, TypeError):
            valid = False
        if not valid:
            raise ValueError(f"{key} 按小数填写，4% 应填 0.04。百分数输入请标明 % 并在比较前除以 100")


def _scale_operation(expr: ast.expr) -> tuple[ast.expr, ast.expr, bool] | None:
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.Mult, ast.Div)):
        return expr.left, expr.right, isinstance(expr.op, ast.Mult)
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute):
        name = expr.func.attr
        if name in ("mul", "truediv", "div"):
            other = expr.args[0] if expr.args else next((kw.value for kw in expr.keywords if kw.arg == "other"), None)
            if other is not None:
                return expr.func.value, other, name == "mul"
        if name in ("multiply", "divide", "true_divide") and len(expr.args) == 2:
            return expr.args[0], expr.args[1], name == "multiply"
    return None


def validate_comparisons(code: str, meta: dict) -> None:
    """检查 Polars 列、矩阵特征与简单参数别名。无法判断的自定义表达式保持兼容。"""
    params = {p["id"]: p for p in meta.get("params") or [] if isinstance(p, dict) and p.get("id")}
    validate_change_params(meta, {})
    tree = ast.parse(code)
    for scope in ast.walk(tree):
        if not isinstance(scope, ast.FunctionDef):
            continue
        bindings = {}
        for node in ast.walk(scope):
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target = node.targets[0]
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
                target = node.target
            else:
                continue
            if isinstance(target, ast.Name):
                bindings[target.id] = None if target.id in bindings or isinstance(node, ast.AugAssign) else node.value

        def unit(expr, depth=0, bindings=bindings):
            if depth > 8:
                return None, None
            if isinstance(expr, ast.Name) and expr.id in bindings:
                return unit(bindings[expr.id], depth + 1)
            if isinstance(expr, ast.Constant) and type(expr.value) in (int, float):
                return "number", abs(expr.value)
            if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, (ast.UAdd, ast.USub)):
                return unit(expr.operand, depth + 1)
            # Polars 方法与运算符使用同一单位推导。只识别能确认的常量倍数。
            operation = _scale_operation(expr)
            if operation:
                left, right, multiply = operation
                kind, value = unit(left, depth + 1)
                rhs, scale = unit(right, depth + 1)
                if multiply and kind == "number" and rhs != "number":
                    kind, value, rhs, scale = rhs, scale, kind, value
                if rhs == "number" and scale in (100, 0.01):
                    up = (scale == 100) == multiply
                    if kind == "change_pct" and up:
                        return "scaled_change", None
                    if kind == "scaled_change" and not up:
                        return "change_pct", None
                    if kind in ("number", "percent") and value is not None:
                        return "number", value * 100 if up else value / 100
            key = fallback = None
            if isinstance(expr, ast.Subscript):
                key = getattr(expr.slice, "value", None)
            elif isinstance(expr, ast.Call):
                name = getattr(expr.func, "attr", None) or getattr(expr.func, "id", None)
                if name in ("col", "matrix_feature") and expr.args:
                    key = getattr(expr.args[-1], "value", None)
                elif name == "get" and expr.args:
                    key = getattr(expr.args[0], "value", None)
                    if len(expr.args) > 1:
                        _, fallback = unit(expr.args[1], depth + 1)
                elif name in ("float", "int", "lit") and expr.args:
                    return unit(expr.args[0], depth + 1)
                elif name in ("round", "abs", "shift", "over", "cast", "fill_null", "fill_nan", "alias"):
                    if isinstance(expr.func, ast.Attribute):
                        base = expr.func.value
                        if not isinstance(base, ast.Name) or base.id not in ("np", "numpy", "pl"):
                            return unit(base, depth + 1)
                    if name in ("round", "abs") and expr.args:
                        return unit(expr.args[0], depth + 1)
            if key == "change_pct":
                return "change_pct", None
            if isinstance(key, str) and key in params:
                item = params[key]
                raw = item.get("default", fallback)
                percent = _parameter_unit(item) == "percent"
                if type(raw) in (int, float):
                    return ("percent" if percent else "number"), abs(raw)
            return "number" if fallback is not None else None, fallback

        for node in ast.walk(scope):
            if isinstance(node, ast.Compare):
                terms = [node.left, *node.comparators]
                pairs = pairwise(terms)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in {
                "gt", "ge", "lt", "le", "is_between",
            }:
                limits = [*node.args[:2], *(kw.value for kw in node.keywords if kw.arg in {
                    "other", "lower_bound", "upper_bound",
                })]
                pairs = ((node.func.value, arg) for arg in limits)
            else:
                continue
            for lhs, rhs in pairs:
                for field, limit in ((lhs, rhs), (rhs, lhs)):
                    column, _ = unit(field)
                    kind, value = unit(limit)
                    if value is None or kind not in ("number", "percent"):
                        continue
                    if (column == "change_pct" and (value >= 1 or kind == "percent")) or (
                        column == "scaled_change" and kind == "number" and 0 < value < 1
                    ):
                        raise ValueError(
                            f"第 {node.lineno} 行 change_pct 单位不一致。4% 应写成 change_pct 与 0.04 比较，"
                            "输入 4 时仅对参数除以 100"
                        )
