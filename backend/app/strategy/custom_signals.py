"""自定义信号 — 用户用「字段 + 运算符 + 值」组合出的布尔信号。

职责:
  - 从 data/user_data/custom_signals/*.json 加载信号定义
  - 把每个信号的 conditions 编译成一条 Polars 布尔表达式（AND 组合）
  - 供 pipeline 在 compute_signals / compute_enriched_today 末尾注入为列

不知道: 引擎、AI、API、回测、监控。纯函数 + 模块级缓存。

设计:
  - 信号列名加前缀 ``csg_`` 避免与内置 ``signal_`` 列冲突。
  - 回测/策略/监控都按列名找信号，因此注入列后零特殊处理即可三处生效。
  - 字段白名单 + 固定运算符集，杜绝任意表达式注入。
  - 第一版只支持 AND（多条件同时满足）。
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

import polars as pl
from tivelo_backtest.research.signals import (  # noqa: F401
    _col,
    _expr_root_columns,
    _parse_days,
    _parse_right_intraday,
    _validate_intraday,
    apply_intraday_edges,
    build_intraday_expressions,
    column_name,
    expression_dependencies,
    inject,
    intraday_column_name,
    overlay_max_days,
    overlay_missing_columns,
    prev_day_fields,
    resolve_column,
)

from app.definitions import DefinitionKind, JsonDefinitionStore, register_kind
from app.strategy.intraday_features import INTRADAY_FEATURES as INTRADAY_FEATURES

logger = logging.getLogger(__name__)

# ── 常量 ────────────────────────────────────────────────
PREFIX = "csg_"                       # 自定义信号列名前缀
ID_RE = re.compile(r"^[a-z0-9_]{1,40}$")
OPS = {">", ">=", "<", "<=", "==", "!="}
# string 扩展字段 (概念/行业归属等) 的运算符: contains 为字面量包含
# (非正则, 用户输入不进入 pattern 编译), ==/!= 为字符串精确比较。
STRING_OPS = {"contains", "==", "!="}
_MAX_STR_RIGHT = 64

# 字段白名单：只允许这些列出现在条件里（防注入）。均为数值型。
# 与 ENRICHED_COLUMNS 的数值列保持一致，排除 symbol/date/name 等非数值列。
# raw_* 为存储列(未复权原始价); limit_*_price 为涨跌停判定价运行时列
# (compute_limit_signals 产出, 已含 0.005 交易所容差)。
ALLOWED_FIELDS: frozenset[str] = frozenset({
    # 行情
    "open", "high", "low", "close", "volume", "amount", "turnover_rate",
    "consecutive_limit_ups", "consecutive_limit_downs",
    # 原始价 (涨跌停类信号判定用)
    "raw_close", "raw_high", "raw_low",
    # 涨跌停判定价 (运行时列: 生效价∓0.005 容差)
    "limit_up_price", "limit_down_price",
    # 基础
    "prev_close", "change_pct", "change_amount", "amplitude",
    # 均线 / 指数均线
    "ma5", "ma10", "ma20", "ma30", "ma60",
    "ema5", "ema10", "ema20", "ema30", "ema60",
    # MACD / BOLL / KDJ / ATR
    "macd_dif", "macd_dea", "macd_hist",
    "boll_upper", "boll_lower",
    "kdj_k", "kdj_d", "kdj_j",
    "atr_14",
    # 量价 / 极值 / 动量 / 波动率 / RSI
    "vol_ma5", "vol_ma10", "vol_ratio_5d",
    "high_60d", "low_60d",
    "momentum_5d", "momentum_10d", "momentum_20d", "momentum_30d", "momentum_60d",
    "annual_vol_20d",
    "rsi_6", "rsi_14", "rsi_24",
    # 异动偏离 (交易所异动规则口径, 运行时列)
    "deviate_3d", "deviate_10d", "deviate_30d",
    # 注: 价均偏离 vwap_dev 是监控评估期注入的运行时列, 不进本公共白名单
    # (日线信号/叠加条件/策略筛选引用它会在运行期缺列)。监控规则条件走
    # monitor_rules.MONITOR_ONLY_FIELDS 单独放行 (review #641 问题⑤)。
})

# 运算符 → Polars 表达式构造器（输入 col_expr, value）
_OP_BUILDERS = {
    ">":   lambda c, v: c > v,
    ">=":  lambda c, v: c >= v,
    "<":   lambda c, v: c < v,
    "<=":  lambda c, v: c <= v,
    "==":  lambda c, v: c == v,
    "!=":  lambda c, v: c != v,
    # literal=True: 右值按字面量匹配, 不当正则编译 (用户输入含 .* 等也安全)
    "contains": lambda c, v: c.cast(pl.Utf8).str.contains(v, literal=True),
}


def _string_ext_fields() -> frozenset[str]:
    """string 扩展字段列名 (概念/行业等); 解析/校验按字段 dtype 分发。"""
    try:
        from app.factors.ext_factors import ext_string_fields

        return ext_string_fields()
    except Exception:
        return frozenset()


def allowed_fields() -> frozenset[str]:
    """条件可引用字段 = 物化列白名单 并入 注册表因子 与 string 扩展字段。

    因子列在历史路径 (compute_signals) 由 materialize_factor_columns 复用
    评分物化管线补算; 盘中单日快照无滚动窗口, 依赖因子的信号被 inject 以
    缺列告警跳过 (与日期偏移条件同样的优雅降级)。
    string 扩展字段 (ext_{表}_{字段}, 概念/行业归属) 只支持 contains/==/!=,
    在帧组装时由 attach_ext_columns 注入, 不注册为因子 (数值口径约束)。
    """
    from app.factors.registry import all_factors

    return frozenset(ALLOWED_FIELDS | {spec.id for spec in all_factors()} | _string_ext_fields())


def materialize_factor_columns(
    df: pl.DataFrame,
    exprs: dict[str, pl.Expr],
    needed: set[str] | None = None,
) -> pl.DataFrame:
    """把信号表达式引用、且 df 缺失的注册表因子列补算出来。

    复用评分物化路径 (materialize_scoring_columns) — 与检验/评分同一条计算
    逻辑, 不引入第二套实现。非注册表列不在此处理 (缺列仍由 inject 告警跳过)。
    """
    if df.is_empty() or not exprs:
        return df
    cols = set(df.columns)
    missing: set[str] = set()
    for name, roots in expression_dependencies(exprs).items():
        if needed is not None and name not in needed:
            continue
        missing.update(root for root in roots if root not in cols)
    if not missing:
        return df
    from app.factors.registry import all_factors

    factor_ids = {spec.id for spec in all_factors()}
    to_compute = missing & factor_ids
    if not to_compute:
        return df
    from app.strategy.scoring import materialize_scoring_columns

    return materialize_scoring_columns(df, sorted(to_compute))


# ── 持久化（统一契约 Store, 镜像写法收口见 app/definitions.py）──
_STORE = JsonDefinitionStore("user_data/custom_signals", label="custom signal")


def _dir(data_dir: Path) -> Path:
    return _STORE.dir(data_dir)


def load_all(data_dir: Path) -> list[dict]:
    """读取全部自定义信号定义。损坏的文件被跳过。"""
    return _STORE.load_all(data_dir)


def load_one(data_dir: Path, signal_id: str) -> dict | None:
    """读取单个信号定义; 不存在或损坏返回 None。"""
    return _STORE.load_one(data_dir, signal_id)


def save_one(data_dir: Path, sig: dict) -> None:
    _STORE.save_one(data_dir, sig)


def delete_one(data_dir: Path, signal_id: str) -> bool:
    return _STORE.delete_one(data_dir, signal_id)


# ── 校验 ────────────────────────────────────────────────

MAX_DAYS = 60  # 偏移天数上限 (前N日的 N)


def _parse_right(right: str, *, string_mode: bool = False) -> tuple[str, object]:
    """解析右值。返回 ('field', colname) / ('const', float) / ('const_str', str)。

    数值模式接受三种形式:
      - 数字 (int / float / 数字字符串) → 常量
      - "field:字段名" → 字段引用
      - 裸字段名 (在白名单内) → 自动视为字段引用
        (AI 生成偶尔漏写 field: 前缀; 白名单字段名不可能是数字, 无歧义)

    string 模式 (左字段是 string 扩展字段): 只接受非空字符串字面量
    (概念/行业名), 不支持字段引用 —— "字段A包含字段B" 无业务语义且
    会与 field: 前缀解析产生歧义。
    """
    if string_mode:
        if not isinstance(right, str) or not right.strip():
            raise ValueError("字符串条件的右值必须是非空字符串 (如概念/行业名)")
        if right.startswith("field:"):
            raise ValueError("字符串条件不支持字段引用右值, 请填字符串字面量")
        if len(right) > _MAX_STR_RIGHT:
            raise ValueError(f"字符串右值过长 (≤{_MAX_STR_RIGHT} 字符): {right[:20]}…")
        return ("const_str", right.strip())
    if isinstance(right, (int, float)):
        return ("const", float(right))
    if not isinstance(right, str):
        raise ValueError(f"非法右值: {right!r}")
    allowed = allowed_fields()
    if right.startswith("field:"):
        col = right[len("field:"):]
        if col not in allowed:
            raise ValueError(f"右值字段不在白名单: {col}")
        return ("field", col)
    # 纯数字
    try:
        return ("const", float(right))
    except ValueError:
        pass
    # 裸字段名 — 兜底容错, 仍受白名单约束
    if right in allowed:
        return ("field", right)
    raise ValueError(f"非法右值（应为 field:xxx 或数字）: {right!r}")


def validate(sig: dict) -> None:
    """校验一个信号定义，非法则抛 ValueError（含中文信息）。"""
    sid = sig.get("id", "")
    if not isinstance(sid, str) or not ID_RE.match(sid):
        raise ValueError(f"信号 id 非法（仅小写字母数字下划线，1-40字符）: {sid!r}")
    explicit_column = sig.get("column")
    if explicit_column is not None and (
        not isinstance(explicit_column, str) or not COLUMN_RE.match(explicit_column)
    ):
        raise ValueError(f"信号 column 非法（仅小写字母数字下划线，1-48字符）: {explicit_column!r}")
    if not isinstance(sig.get("name"), str) or not sig["name"].strip():
        raise ValueError("信号 name 不能为空")
    if sig.get("kind") not in ("entry", "exit", "both"):
        raise ValueError("kind 必须是 entry / exit / both")
    timeframe = sig.get("timeframe", TIMEFRAME_DAILY)
    if timeframe not in (TIMEFRAME_DAILY, TIMEFRAME_INTRADAY):
        raise ValueError(f"timeframe 必须是 {TIMEFRAME_DAILY} / {TIMEFRAME_INTRADAY}: {timeframe!r}")
    conds = sig.get("conditions")
    if not isinstance(conds, list) or len(conds) == 0:
        raise ValueError("conditions 不能为空")
    if len(conds) > 8:
        raise ValueError("conditions 最多 8 条")
    if timeframe == TIMEFRAME_INTRADAY:
        _validate_intraday(sig)
        return
    string_fields = _string_ext_fields()
    for i, c in enumerate(conds):
        if not isinstance(c, dict):
            raise ValueError(f"第 {i+1} 个条件格式错误")
        left = c.get("left", "")
        if left not in allowed_fields():
            raise ValueError(f"第 {i+1} 个条件: 字段 {left!r} 不在白名单")
        is_str = left in string_fields
        if is_str:
            if c.get("op") not in STRING_OPS:
                raise ValueError(
                    f"第 {i+1} 个条件: 字符串字段 {left!r} 仅支持 "
                    f"{'/'.join(sorted(STRING_OPS))} 运算符"
                )
        elif c.get("op") == "contains":
            raise ValueError(f"第 {i+1} 个条件: contains 仅用于字符串扩展字段")
        elif c.get("op") not in OPS:
            raise ValueError(f"第 {i+1} 个条件: 运算符 {c.get('op')!r} 非法")
        _parse_right(c.get("right"), string_mode=is_str)   # 会校验右值字段/数字/字符串
        _parse_days(c, "leftDays", i)   # 左字段偏移
        _parse_days(c, "rightDays", i)  # 右字段偏移


# ── 编译为 Polars 表达式 ─────────────────────────────────


COLUMN_RE = re.compile(r"^[a-z0-9_]{1,48}$")


# ── 叠加条件 (策略 overlay_filter) ──────────────────────
# 每策略「叠加条件」: {left, op, right, leftDays?, rightDays?} 条件列表,
# AND 组合的硬过滤, 直接叠加在策略自身规则之上 (策略/回测/监控三处一致),
# 不落信号 JSON。条件结构/白名单/运算符/日期偏移与自定义信号完全同源:
# leftDays/rightDays 为按交易日回看的偏移 (0..MAX_DAYS, 按 symbol 分组 shift)。
_OVERLAY_MAX_CONDITIONS = 8


def validate_overlay_conditions(conditions: object) -> None:
    """校验叠加条件列表 (策略 override 的 overlay_filter 键)。非法抛 ValueError。

    空列表合法 (= 清空叠加条件)。字段白名单与运算符同自定义信号
    (allowed_fields 含注册表因子与字符串扩展字段); 日期偏移同源支持
    (leftDays/rightDays, 0..MAX_DAYS)。
    """
    if not isinstance(conditions, list):
        raise ValueError("overlay_filter 必须是条件数组")
    if not conditions:
        return
    if len(conditions) > _OVERLAY_MAX_CONDITIONS:
        raise ValueError(f"叠加条件最多 {_OVERLAY_MAX_CONDITIONS} 条")
    string_fields = _string_ext_fields()
    for i, c in enumerate(conditions):
        if not isinstance(c, dict):
            raise ValueError(f"第 {i+1} 个叠加条件格式错误")
        left = c.get("left", "")
        if left not in allowed_fields():
            raise ValueError(f"第 {i+1} 个叠加条件: 字段 {left!r} 不在白名单")
        is_str = left in string_fields
        if is_str:
            if c.get("op") not in STRING_OPS:
                raise ValueError(
                    f"第 {i+1} 个叠加条件: 字符串字段 {left!r} 仅支持 "
                    f"{'/'.join(sorted(STRING_OPS))} 运算符"
                )
        elif c.get("op") not in OPS:
            raise ValueError(f"第 {i+1} 个叠加条件: 运算符 {c.get('op')!r} 非法")
        _parse_right(c.get("right"), string_mode=is_str)
        _parse_days(c, "leftDays", i)   # 左字段偏移
        _parse_days(c, "rightDays", i)  # 右字段偏移


def build_overlay_expr(conditions: list[dict]) -> pl.Expr | None:
    """把叠加条件编译成一条 AND 组合的布尔表达式 (无 csg_ 前缀, 不落盘)。

    与 build_expressions 同一套编译件 (_OP_BUILDERS/_parse_right/_col);
    日期偏移 (leftDays/rightDays) 与自定义信号同口径, 按 symbol 分组 shift。
    条件已被 validate_overlay_conditions 拦过一遍, 这里编译失败直接抛
    ValueError (fail-closed, 不静默跳过 — 静默跳过等于悄悄放宽过滤,
    与硬过滤语义冲突)。
    null 语义: 表达式不做 fill, 由调用方统一 fill_null(False)
    (缺数据日不入选)。
    """
    if not conditions:
        return None
    string_fields = _string_ext_fields()
    parts: list[pl.Expr] = []
    for c in conditions:
        left, op = c["left"], c["op"]
        is_str = left in string_fields
        kind, val = _parse_right(c["right"], string_mode=is_str)
        left_days = int(c.get("leftDays", 0) or 0)
        right_days = int(c.get("rightDays", 0) or 0)
        right_expr = _col(val, right_days) if kind == "field" else val
        parts.append(_OP_BUILDERS[op](_col(left, left_days), right_expr))
    combined = parts[0]
    for p in parts[1:]:
        combined = combined & p
    return combined


def build_expressions(signals: list[dict], allow_shift: bool = True) -> dict[str, pl.Expr]:
    """把多个自定义信号编译成 {column_name: pl.Expr}。

    - 只处理 enabled != False 的信号。
    - 单个信号内多条件用 ``&`` 串联（AND）。
    - allow_shift=False 时, 跳过带日期偏移 (leftDays/rightDays>0) 的信号
      (盘中单日快照上 .shift 跨 symbol 语义不正确, 优雅降级)。
    - 编译失败的信号被跳过并告警（不影响其它信号）。
    """
    out: dict[str, pl.Expr] = {}
    string_fields = _string_ext_fields()
    for sig in signals:
        if sig.get("enabled") is False:
            continue
        try:
            conds = sig["conditions"]
            col_name = resolve_column(sig)
            parts: list[pl.Expr] = []
            for c in conds:
                left_days = int(c.get("leftDays", 0) or 0)
                right_days = int(c.get("rightDays", 0) or 0)
                # 盘中路径不支持偏移 → 跳过整个信号
                if not allow_shift and (left_days > 0 or right_days > 0):
                    raise ValueError("盘中实时路径不支持日期偏移条件, 已跳过")
                left = c["left"]
                op = c["op"]
                is_str = left in string_fields
                if is_str and op not in STRING_OPS:
                    raise ValueError(f"字符串字段 {left!r} 不支持运算符 {op!r}")
                if op == "contains" and not is_str:
                    raise ValueError(f"contains 仅用于字符串扩展字段: {left!r}")
                kind, val = _parse_right(c["right"], string_mode=is_str)
                right_expr = _col(val, right_days) if kind == "field" else val
                parts.append(_OP_BUILDERS[op](_col(left, left_days), right_expr))
            combined = parts[0]
            for p in parts[1:]:
                combined = combined & p
            out[col_name] = combined
        except Exception as e:
            logger.warning("custom signal compile failed %s: %s", sig.get("id"), e)
    return out


def build_expressions_prev(
    signals: list[dict],
    prev_available: set[str],
) -> dict[str, pl.Expr]:
    """当日(实时)路径的表达式构建: 偏移=1 的字段改读 ``_prev_{field}`` join 列。

    - 昨日值列缺失 (prev_available 不含该字段) 或偏移 >1 的信号被跳过并告警
      (单日快照无法回看多日; 与旧内置行为的差异在于昨日值由 join 提供)。
    - 其余编译逻辑与 build_expressions 完全同源。
    """
    def _col_prev(name: str, days: int) -> pl.Expr:
        if days == 0:
            return pl.col(name)
        if days == 1:
            return pl.col(f"_prev_{name}")
        raise ValueError(f"当日路径不支持 {days} 日偏移: {name}")

    out: dict[str, pl.Expr] = {}
    string_fields = _string_ext_fields()
    for sig in signals:
        if sig.get("enabled") is False:
            continue
        try:
            col_name = resolve_column(sig)
            parts: list[pl.Expr] = []
            for c in sig["conditions"]:
                left_days = int(c.get("leftDays", 0) or 0)
                right_days = int(c.get("rightDays", 0) or 0)
                if left_days > 1 or right_days > 1:
                    raise ValueError("当日实时路径不支持 >1 日偏移, 已跳过")
                left = c["left"]
                op = c["op"]
                is_str = left in string_fields
                kind, val = _parse_right(c["right"], string_mode=is_str)
                # 偏移字段须已由调用方 join 出 _prev_ 列
                for name, days in ((left, left_days), (val if kind == "field" else None, right_days)):
                    if name is None:
                        continue
                    if days == 1 and name not in prev_available:
                        raise ValueError(f"当日路径缺少昨日值列: _prev_{name}")
                right_expr = _col_prev(val, right_days) if kind == "field" else val
                parts.append(_OP_BUILDERS[op](_col_prev(left, left_days), right_expr))
            combined = parts[0]
            for p in parts[1:]:
                combined = combined & p
            out[col_name] = combined
        except Exception as e:
            logger.warning("custom signal (today) compile failed %s: %s", sig.get("id"), e)
    return out


# ══ 盘中信号(timeframe="intraday")═════════════════════════
# 与日线自定义信号同一套 left/op/right 条件结构, 但:
#   - 字段白名单换成分钟特征(intraday_features.INTRADAY_FEATURES);
#   - 运算符额外支持 cross_up / cross_down(序列上穿/下穿 另一序列或阈值);
#   - 不支持 leftDays/rightDays 日期偏移;
#   - 信号列名前缀 csgi_, 注入对象是分钟特征帧而非日线 enriched。
# 语义: 信号输出 = 当日条件组合的上升沿(false→true), 首根 bar 不触发。

TIMEFRAME_DAILY = "daily"
TIMEFRAME_INTRADAY = "intraday"
INTRADAY_PREFIX = "csgi_"
INTRADAY_OPS = OPS | {"cross_up", "cross_down"}
_EDGE_GROUP = ["symbol", "date"]


# ── 盘中信号定义加载(带指纹缓存: 引擎/监控高频路径用) ──────────
_intraday_cache: dict[Path, tuple[object, list[dict]]] = {}


def load_intraday_all(data_dir: Path) -> list[dict]:
    """读取全部启用的盘中信号定义(带缓存)。

    盘中评估与引擎注入每分钟执行, 不宜每次全量读盘; save/delete 端点
    调用 invalidate_intraday_cache() 主动失效。
    """
    fp = _STORE.fingerprint(data_dir)
    cached = _intraday_cache.get(data_dir)
    if cached is not None and cached[0] == fp:
        return cached[1]
    sigs = [
        s for s in load_all(data_dir)
        if s.get("timeframe") == TIMEFRAME_INTRADAY and s.get("enabled") is not False
    ]
    _intraday_cache[data_dir] = (fp, sigs)
    return sigs


def invalidate_intraday_cache() -> None:
    _intraday_cache.clear()


# ── 信号命名映射 (告警文案把 csg_/csgi_ 列名翻译成用户命名) ──────────
_names_cache: dict[Path, tuple[object, dict[str, str]]] = {}


def seed_if_empty(data_dir: Path) -> int:
    """去内置化迁移: 首次运行种入 20 个默认信号定义 (与已有用户定义共存)。

    - 幂等: ``.seeded_v1`` 标记存在 (无论目录后来是否被用户清空) 不再种入,
      用户删除全部信号后重启不会"复活"。
    - 仅写目录中缺失的 id, 已有文件一律不覆盖: 旧环境整体拷贝 (已含全部
      种子) 时零写入; 仅有旧版自定义信号的升级用户也能拿到默认信号。
      (曾因「目录非空即整体跳过」令升级用户丢失内置涨跌停信号,
      表现为看板跌停恒 0、连板梯队无数据。)
    - 历史遗留: 旧逻辑写过 ``skipped: user signals present`` 标记, 该标记
      同样视为未种子化, 升级后自动补种缺失项。
    """
    from app.strategy.signal_seeds import SEED_SIGNALS

    d = _dir(data_dir)
    marker = d / ".seeded_v1"
    if marker.exists():
        try:
            if "skipped" not in marker.read_text(encoding="utf-8"):
                return 0
        except OSError:
            return 0
    existing = {p.stem for p in d.glob("*.json")}
    written = 0
    for sig in SEED_SIGNALS:
        if sig["id"] in existing:
            continue
        save_one(data_dir, sig)
        written += 1
    marker.write_text(f"seeded: {written}\n", encoding="utf-8")
    return written


def signal_names(data_dir: Path) -> dict[str, str]:
    """自定义信号列名 (csg_/csgi_) → 用户命名的映射, 带目录指纹缓存。

    指纹含文件名 + mtime, 保存/删除信号后自动失效重载, 调用方无需配合失效。
    """
    fp = _STORE.fingerprint(data_dir)
    cached = _names_cache.get(data_dir)
    if cached is not None and cached[0] == fp:
        return cached[1]
    names: dict[str, str] = {}
    for s in load_all(data_dir):
        sid, name = s.get("id"), s.get("name")
        if sid and name:
            # 显式 column (迁移自内置的 signal_*) 优先于默认 csg_ 前缀
            names[resolve_column(s)] = name
            names[intraday_column_name(sid)] = name
    _names_cache[data_dir] = (fp, names)
    return names


# ── 统一定义契约注册 (P1b) ───────────────────────────────
def _definition_dependencies(sig: dict) -> frozenset[str]:
    """信号定义 → 输入列 (统一契约的依赖提取器)。

    复用编译路径本身 (build_expressions / build_intraday_expressions →
    meta.root_names), 与回测/管线看到的依赖同源, 不引入第二套提取。
    编译失败 (build_* 已告警) 返回空集 — 上游本就按缺列跳过该信号。
    """
    exprs = (
        build_intraday_expressions([sig])
        if sig.get("timeframe") == TIMEFRAME_INTRADAY
        else build_expressions([sig])
    )
    if not exprs:
        return frozenset()
    return frozenset(_expr_root_columns(next(iter(exprs.values()))))


register_kind(DefinitionKind(
    kind="signal",
    store=_STORE,
    id_pattern=ID_RE,
    validate=validate,
    dependencies=_definition_dependencies,
))
