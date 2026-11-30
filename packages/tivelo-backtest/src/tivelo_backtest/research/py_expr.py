"""T2 表达式级 Python — 自定义因子的中间层 (P3)。

「只返回 Polars 表达式」的受限 Python: 源码先过 AST 白名单文法校验
(只有赋值与表达式语句、名字仅限 ctx/pl 与已赋值局部量、禁 import/def/
lambda/推导式/下划线开头属性), 再在 {ctx, pl} + 空 builtins 的命名空间里
求值, 结果必须是单个 pl.Expr。

- 依赖提取: ctx.col("x") 构造期自证记录 (与 P1a 推导同目的, 但无需推导
  — 引用即登记), 进 FactorSpec.dependencies → 回测计划/P2b 缓存键同源;
- warmup: 从窗口调用常量保守推断 (rolling_* 的 window_size 与 ewm 的
  span/alpha 沿链路求和 +1)。只多不少 — 预热多算是安全方向, 少算失真;
- 安全: 文法白名单 + 方法黑名单 (map_*/apply/read_*/scan_* 等), 与引擎
  策略安全校验同一威胁模型 (用户自建定义, 防意外越权而非对抗)。

三档编译层: T1 DSL (最强受限, 一切可静态分析) < 本层 T2 (表达式级自由,
依赖可追踪) < T3 自由 Python 策略 (现状保留, 第三方导入成真时再子进程)。
"""
from __future__ import annotations

import ast
import logging
import textwrap
from dataclasses import dataclass, field

import polars as pl

from .catalog import BUILTIN_CATALOG, FactorLookup, factor_warmup_bars
from .dsl import DslError

logger = logging.getLogger(__name__)

_MAX_SOURCE_CHARS = 4000
_MAX_STATEMENTS = 30

# 文法白名单: 表达式节点 (方法链/算术/比较/三元/切片常量)
_ALLOWED_EXPR_NODES = (
    ast.Expression, ast.Expr, ast.Assign, ast.Name, ast.Attribute, ast.Call,
    ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare, ast.IfExp,
    ast.Constant, ast.Tuple, ast.List, ast.Subscript, ast.Slice,
)
# 会被调度任意 Python 回调或触发 IO 的 polars 面 — 一律拒绝。
_FORBIDDEN_ATTRS = frozenset({
    "map_batches", "map_elements", "apply", "reinterpret",
    "rolling_apply", "cumulative_eval",
})
_FORBIDDEN_PL_PREFIXES = ("read_", "scan_")
_ROOT_NAMES = frozenset({"ctx", "pl"})
# 窗口调用 → warmup 推断 (span=2/alpha-1 由 alpha 折算)
_WINDOW_METHODS = frozenset({
    "rolling_min", "rolling_max", "rolling_mean", "rolling_sum",
    "rolling_std", "rolling_var", "rolling_median", "rolling_quantile", "rolling_skew",
})


@dataclass(frozen=True)
class CompiledPyExpr:
    ok: bool
    errors: list[DslError] = field(default_factory=list)
    expr: pl.Expr | None = None
    dependencies: frozenset[str] = frozenset()
    referenced_factors: frozenset[str] = frozenset()
    warmup_bars: int = 1
    input_windows: tuple[tuple[str, int], ...] = ()
    cross_sectional: bool = False
    formula_text: str = ""
    history_partition: str | None = None

    def frame_transform(self, frame: pl.DataFrame) -> pl.DataFrame | None:
        """与 DSL CompiledFormula.frame_transform 同形: 缺依赖返回 None (跳过),
        产出列别名 FACTOR_COLUMN (消费方按约定取列)。"""
        if self.expr is None:
            return None
        if not self.dependencies.issubset(set(frame.columns)):
            return None
        from .dsl import FACTOR_COLUMN

        expr = date_ordered_expression(self.expr, frame, self.history_partition)
        return frame.with_columns(expr.alias(FACTOR_COLUMN))


class _Ctx:
    """ctx.col 构造期登记引用列 (依赖提取的单一事实来源)。"""

    def __init__(self) -> None:
        self.columns: set[str] = set()

    def col(self, name: str) -> pl.Expr:
        if not isinstance(name, str) or not name:
            raise ValueError(f"ctx.col 的列名必须是非空字符串: {name!r}")
        self.columns.add(name)
        return pl.col(name)


_UNKNOWN = object()


def _literal(node: ast.AST | None, constants: dict[str, object]) -> object:
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        return constants.get(node.id, _UNKNOWN)
    return _UNKNOWN


def _statements_with_constants(tree: ast.Module):
    constants: dict[str, object] = {}
    for statement in tree.body:
        yield statement, constants
        if isinstance(statement, ast.Assign):
            value = _literal(statement.value, constants)
            for target in statement.targets:
                if isinstance(target, ast.Name):
                    constants[target.id] = value


def window_warmup(tree: ast.Module) -> int:
    """Conservatively add trailing windows, including named constants used by the formula."""
    total = 0
    for statement, constants in _statements_with_constants(tree):
        for call in ast.walk(statement):
            if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                continue
            name = call.func.attr
            opts = {kw.arg: _literal(kw.value, constants) for kw in call.keywords}
            span = None
            if name in _WINDOW_METHODS:
                index = 2 if name == "rolling_quantile" else 0
                positional = _literal(call.args[index], constants) if len(call.args) > index else None
                span = opts.get("window_size", 2 if positional is None and name == "rolling_quantile" else positional)
            elif name in {"shift", "diff", "pct_change"}:
                span = opts.get("n", _literal(call.args[0], constants) if call.args else 1)
            elif name in {"ewm_mean", "ewm_var", "ewm_std"}:
                span = opts.get("span")
                alpha = opts.get("alpha")
                if isinstance(alpha, (float, int)) and 0 < alpha <= 1:
                    span = 2.0 / alpha - 1.0
            if isinstance(span, (int, float)) and 0 < span < float("inf"):
                total += max(int(span), 1)
    return total


# Functions with row-local semantics and explicitly trailing windows. New temporal
# operations need a cutoff-invariance test before they join the T2 language.
_ROW_METHODS = frozenset("""
    col lit when then otherwise alias cast abs neg sign sqrt cbrt exp log log10
    floor ceil round round_sig_figs clip pow add sub mul truediv floordiv mod
    eq ne lt le gt ge and_ or_ xor not_ is_null is_not_null is_nan is_not_nan
    is_finite is_infinite is_between fill_nan eq_missing ne_missing
    max_horizontal min_horizontal mean_horizontal sum_horizontal all_horizontal
    any_horizontal coalesce forward_fill ewm_mean ewm_var ewm_std
""".split())
_REDUCTIONS = frozenset("min max mean median sum std var quantile rank first last count len".split())
_CUMULATIVE = frozenset("cum_min cum_max cum_sum cum_prod cum_count".split())


def _history_call(node: ast.Call) -> bool:
    if not isinstance(node.func, ast.Attribute):
        return False
    name = node.func.attr
    if name == "fill_null":
        return len(node.args) > 1 or any(kw.arg == "strategy" for kw in node.keywords)
    return name in _WINDOW_METHODS or name in _CUMULATIVE or name in {
        "shift", "diff", "pct_change", "forward_fill", "ewm_mean", "ewm_std", "ewm_var",
    }


def history_partition(tree: ast.Module) -> str | None:
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    if not any(_history_call(node) for node in calls):
        return None
    if any(isinstance(node.func, ast.Attribute) and node.func.attr == "over" for node in calls):
        return "explicit"
    return "symbol"


def date_ordered_expression(expr: pl.Expr, frame: pl.DataFrame, partition: str | None) -> pl.Expr:
    if partition is None:
        return expr
    date = "date" if "date" in frame.columns else None
    if partition == "symbol" and "symbol" in frame.columns:
        return expr.over("symbol", order_by=date)
    if date and not frame[date].is_sorted():
        # Evaluate existing inner partitions chronologically, then map values back to input rows.
        return expr.over(pl.lit(1), order_by=date)
    return expr


def _partition_keys(call: ast.Call) -> set[str]:
    keys = [*call.args, *(kw.value for kw in call.keywords if kw.arg == "partition_by")]
    names = set()
    for key in keys:
        for item in key.elts if isinstance(key, (ast.Tuple, ast.List)) else [key]:
            if not isinstance(item, ast.Constant) or not isinstance(item.value, str):
                return set()
            names.add(item.value)
    return names


def temporal_error(tree: ast.Module) -> str | None:
    """Reject expressions with unverified time direction before constructing a Polars plan."""
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    explicit = any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                   and node.func.attr == "over" for node in parents)
    for statement, constants in _statements_with_constants(tree):
        for node in ast.walk(statement):
            if isinstance(node, ast.Subscript):
                return "T2 不支持按位置索引序列，请用非负滞后"
            if isinstance(node, ast.Attribute):
                parent = parents.get(node)
                if not (isinstance(parent, ast.Call) and parent.func is node):
                    if isinstance(node.value, ast.Name) and node.value.id == "pl" and node.attr in {
                        "Float32", "Float64", "Int8", "Int16", "Int32", "Int64", "UInt8",
                        "UInt16", "UInt32", "UInt64", "Boolean", "String", "Utf8", "Date", "Datetime",
                    }:
                        continue
                    return "T2 方法须直接调用，以便验证时间方向"
            if not isinstance(node, ast.Call):
                continue
            if not isinstance(node.func, ast.Attribute):
                return "T2 仅支持可验证时间方向的直接方法调用"
            name = node.func.attr
            options = {kw.arg: kw.value for kw in node.keywords}
            if None in options:
                return "T2 不支持展开未知参数"
            if explicit and _history_call(node):
                enclosing = parents.get(node)
                while enclosing is not None:
                    if (isinstance(enclosing, ast.Call) and isinstance(enclosing.func, ast.Attribute)
                            and enclosing.func.attr == "over"):
                        break
                    enclosing = parents.get(enclosing)
                if enclosing is None:
                    return "混用分组表达式时，每段历史窗口须显式声明 over 分组"
            if name in _ROW_METHODS:
                continue
            if name in {"shift", "diff", "pct_change"}:
                lag = _literal(options.get("n", node.args[0] if node.args else ast.Constant(1)), constants)
                if type(lag) is int and lag >= 0:
                    continue
            elif name in _WINDOW_METHODS:
                if _literal(options.get("center", ast.Constant(False)), constants) is False:
                    continue
            elif name in _CUMULATIVE:
                if _literal(options.get("reverse", ast.Constant(False)), constants) is False:
                    continue
            elif name == "fill_null":
                strategy = options.get("strategy", node.args[1] if len(node.args) > 1 else ast.Constant(None))
                if _literal(strategy, constants) in (None, "forward", "zero", "one", "min_bound", "max_bound"):
                    continue
            elif name == "over":
                order = _literal(options.get("order_by", ast.Constant(None)), constants)
                descending = _literal(options.get("descending", ast.Constant(False)), constants)
                if (not (options.keys() - {"partition_by", "order_by", "descending"})
                        and order in (None, "date") and descending is False
                        and _partition_keys(node) & {"symbol", "date"}):
                    continue
            elif name in _REDUCTIONS:
                parent = parents.get(node)
                outer = parents.get(parent)
                if isinstance(parent, ast.Attribute) and parent.attr == "over" and isinstance(outer, ast.Call):
                    if "date" in _partition_keys(outer):
                        continue
            return f"T2 无法保证 {name} 仅使用当前或历史数据"
    return None


def _validate_grammar(tree: ast.Module) -> list[DslError]:
    errors: list[DslError] = []
    if len(tree.body) == 0:
        return [DslError("E201", "表达式为空")]
    if len(tree.body) > _MAX_STATEMENTS:
        return [DslError("E202", f"语句数超限 (>{_MAX_STATEMENTS})")]
    assigned: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if not isinstance(target, ast.Name) or not target.id.isidentifier() or target.id.startswith("_"):
                    errors.append(DslError("E203", "赋值目标必须是简单变量名 (非下划线开头)"))
                else:
                    assigned.add(target.id)
        elif not isinstance(stmt, ast.Expr):
            errors.append(DslError("E204", f"只允许赋值与表达式语句, 不允许: {type(stmt).__name__}"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            if node.attr.startswith("_"):
                errors.append(DslError("E205", f"禁止访问下划线属性: {node.attr}"))
            elif node.attr in _FORBIDDEN_ATTRS:
                errors.append(DslError("E206", f"禁止调用会执行任意回调的方法: {node.attr}"))
            elif isinstance(node.value, ast.Name) and node.value.id == "pl" and node.attr.startswith(_FORBIDDEN_PL_PREFIXES):
                errors.append(DslError("E207", f"禁止 IO 类调用: pl.{node.attr}"))
        elif isinstance(node, ast.Name):
            if node.id not in assigned and node.id not in _ROOT_NAMES and node.id not in ("True", "False", "None"):
                errors.append(DslError("E208", f"未定义的名字 (只允许 ctx/pl 与已赋值变量): {node.id}"))
        elif isinstance(node, ast.Lambda | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
                        | ast.Import | ast.ImportFrom | ast.For | ast.While | ast.With | ast.Try
                        | ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp | ast.Yield | ast.YieldFrom):
            errors.append(DslError("E209", f"不允许的语法: {type(node).__name__}"))
        elif not isinstance(node, (*_ALLOWED_EXPR_NODES, ast.Load, ast.Store, ast.operator, ast.unaryop, ast.boolop, ast.cmpop, ast.mod, ast.expr_context, ast.keyword)):
            errors.append(DslError("E210", f"不允许的表达式节点: {type(node).__name__}"))
    return errors


def compile_python_expression(source: str, *, catalog: FactorLookup = BUILTIN_CATALOG) -> CompiledPyExpr:
    """编译 T2 表达式; 永不抛异常, 失败以 errors 表达 (fail-closed)。"""
    if not isinstance(source, str) or not source.strip():
        return CompiledPyExpr(ok=False, errors=[DslError("E201", "表达式为空")], formula_text=source or "")
    if len(source) > _MAX_SOURCE_CHARS:
        return CompiledPyExpr(ok=False, errors=[DslError("E202", f"源码超长 (>{_MAX_SOURCE_CHARS} 字符)")], formula_text=source)
    try:
        tree = ast.parse(textwrap.dedent(source), mode="exec")
    except SyntaxError as e:
        return CompiledPyExpr(ok=False, errors=[DslError("E201", f"语法错误: {e.msg}")], formula_text=source)

    errors = _validate_grammar(tree)
    if not errors and (message := temporal_error(tree)):
        errors.append(DslError("E215", message))
    if errors:
        return CompiledPyExpr(ok=False, errors=errors, formula_text=source)

    # 结果节点: 末尾裸表达式优先, 否则最后一个赋值的变量
    result_node: ast.expr | None = None
    for stmt in reversed(tree.body):
        if isinstance(stmt, ast.Expr):
            result_node = stmt.value
            break
        if isinstance(stmt, ast.Assign) and isinstance(stmt.targets[0], ast.Name):
            result_node = stmt.targets[0]
            break
    if result_node is None:
        return CompiledPyExpr(ok=False, errors=[DslError("E211", "缺少结果表达式 (末尾裸表达式或赋值)")], formula_text=source)

    ctx = _Ctx()
    namespace = {"ctx": ctx, "pl": pl, "__builtins__": {}}
    padded = f"{textwrap.dedent(source)}\n__t2_result__ = {ast.unparse(result_node)}"
    try:
        exec(compile(padded, "<t2-factor>", "exec"), namespace)  # 文法白名单已过 + 空 builtins
    except Exception as e:  # noqa: BLE001 — 用户表达式求值失败统一转为编译错误
        return CompiledPyExpr(ok=False, errors=[DslError("E212", f"求值失败: {type(e).__name__}: {e}")], formula_text=source)
    result = namespace.get("__t2_result__")
    if not isinstance(result, pl.Expr):
        return CompiledPyExpr(ok=False, errors=[DslError("E213", "结果必须是单个 Polars 表达式 (pl.Expr)")], formula_text=source)
    if not ctx.columns:
        return CompiledPyExpr(ok=False, errors=[DslError("E214", "至少通过 ctx.col 引用一个输入列")], formula_text=source)

    # 引用名里命中注册表因子 id 的, 单列为 referenced_factors (成员须先物化)
    referenced = frozenset(c for c in ctx.columns if catalog.get(c) is not None)
    bars = window_warmup(tree)
    return CompiledPyExpr(
        ok=True,
        expr=result,
        dependencies=frozenset(ctx.columns),
        referenced_factors=referenced,
        warmup_bars=factor_warmup_bars(ctx.columns, catalog=catalog) + bars,
        input_windows=tuple((name, bars) for name in sorted(ctx.columns)),
        formula_text=source,
        history_partition=history_partition(tree),
    )
