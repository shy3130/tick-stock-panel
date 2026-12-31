"""enriched 表计算流水线(§7.5 / §7.7 Step 2)。

存储层 (enriched parquet):
  仅存储基础行情窄表 (18 列, 含分红因子 3 列), 指标和信号由各服务即时计算。

  存储列: symbol, date, OHLCV(前复权), volume, amount,
          raw_close, raw_high, raw_low, turnover_rate,
          consecutive_limit_ups, consecutive_limit_downs,
          dividend_yield, dividend_count, payout_ratio

设计:
  - 100% Polars 表达式(SQL 窗口无法表达递归 EMA)
  - 每只标的独立计算(`.over("symbol")`)
  - 有 adj_factor 时先应用前复权再算指标;无因子时直接用 raw
  - streaming collect 控制内存
"""
from __future__ import annotations

import logging
import shutil
import time
import uuid
from collections.abc import Callable
from datetime import date
from datetime import timedelta as _timedelta
from pathlib import Path

import polars as pl
from tivelo_data.legacy.frame import filter_halt_days

from app.config import settings
from app.enriched_generation import (
    EnrichedPublication,
    enriched_publication_incomplete,
)
from app.market_time import cn_today
from app.parquet import parquet_glob, scan_daily_parquet, scan_enriched_parquet, scan_parquet_compat
from app.price_limits import (
    no_limit_window_days,
    no_limit_window_margin_days,
    parse_listing_date,
    polars_is_risk_warning_name,
    polars_limit_price,
    polars_price_limit_pct,
    polars_tick_scale,
)
from app.share_capital import apply_historical_float_shares, load_share_history

logger = logging.getLogger(__name__)


# ── 自定义信号缓存 ─────────────────────────────────────
# 从 data/user_data/custom_signals/*.json 加载并编译为 Polars 表达式。
# 两套表达式分别用于全量路径 (allow_shift=True, 支持日期偏移条件)
# 和盘中增量热路径 (allow_shift=False, 跳过偏移条件)。
# 模块级缓存：首次调用时加载，invalidate_custom_signals() 后下次重载。
# 增量路径每秒级执行, 若不缓存则每轮 glob + 读所有 JSON + 重编译表达式。
_custom_signal_exprs: dict[str, pl.Expr] | None = None
_custom_signal_exprs_today: dict[str, pl.Expr] | None = None
_custom_prev_fields_cache: set[str] | None = None


def _get_custom_signal_exprs() -> dict[str, pl.Expr]:
    """懒加载自定义信号表达式（带模块级缓存，allow_shift=True）。"""
    global _custom_signal_exprs
    if _custom_signal_exprs is None:
        from app.strategy import custom_signals
        try:
            sigs = custom_signals.load_all(settings.data_dir)
            _custom_signal_exprs = custom_signals.build_expressions(sigs)
        except Exception as e:
            logger.warning("custom signals load failed: %s", e)
            _custom_signal_exprs = {}
    return _custom_signal_exprs


def _get_custom_signal_exprs_today() -> dict[str, pl.Expr]:
    """当日(实时)路径的自定义信号表达式 (模块级缓存)。

    与全量版的差异: 偏移=1 的字段改读 ``_prev_{field}`` 昨日值 join 列
    (compute_enriched_today 预先 join, 字段集见 _custom_prev_fields_today);
    偏移 >1 的信号无法在单日快照求值, 跳过并告警。
    """
    global _custom_signal_exprs_today, _custom_prev_fields_cache
    if _custom_signal_exprs_today is None or _custom_prev_fields_cache is None:
        from app.strategy import custom_signals
        try:
            sigs = custom_signals.load_all(settings.data_dir)
            prev_fields = custom_signals.prev_day_fields(sigs)
            _custom_prev_fields_cache = prev_fields
            _custom_signal_exprs_today = custom_signals.build_expressions_prev(
                sigs, prev_fields
            )
        except Exception as e:
            logger.warning("custom signals load failed (today): %s", e)
            _custom_signal_exprs_today = {}
            _custom_prev_fields_cache = set()
    return _custom_signal_exprs_today


def _custom_prev_fields_today() -> set[str]:
    """当日路径需要 join 昨日值的字段集合 (与表达式缓存同源同失效)。"""
    _get_custom_signal_exprs_today()
    return _custom_prev_fields_cache or set()


def invalidate_custom_signals() -> None:
    """失效自定义信号缓存（保存/删除信号后调用，下次计算重新加载）。"""
    global _custom_signal_exprs, _custom_signal_exprs_today, _custom_prev_fields_cache
    _custom_signal_exprs = None
    _custom_signal_exprs_today = None
    _custom_prev_fields_cache = None


# enriched parquet 仅存储的列 (18 列)
# 分红因子 3 列 (2026-12-11 并入标准 schema): 值由 dividend_factors 低频补齐
# (每日管道全量回填 + 实时写入路径 carry-forward), compute 阶段恒为 null
ENRICHED_STORAGE_COLS = [
    "symbol", "date",
    "open", "high", "low", "close",          # 前复权
    "volume", "amount",
    "raw_close", "raw_high", "raw_low",       # 不复权原始价
    "turnover_rate",                           # 依赖当时的 float_shares, 不可回推
    "consecutive_limit_ups",                   # 递推状态, 需从历史 cum_sum
    "consecutive_limit_downs",
    "quote_ts",                                # 行情时间戳(ms): 盘后校验/量比折算/跨天完整性
    "dividend_yield",                          # 近 12 个月股息率 (%)
    "dividend_count",                          # 近 12 个月分红事件次数
    "payout_ratio",                            # 股利支付率 (%)
]

# 长任务等待实时发布让出的上限。实时行情每轮持有发布几毫秒到几百毫秒,
# 60s 足以跨过任意一轮; 超过则说明确有其他长任务在跑, 继续等没有意义。
_PUBLICATION_CLAIM_WAIT_S = 60.0


# ================================================================
# enriched 完整列清单 (存储 + 运行时计算)
# 供 AI 审查代码时参考: 策略/筛选/回测 可直接使用以下列名。
# 分类: 存储列 → 指标列 → 信号列 → JOIN 列
# ================================================================
ENRICHED_COLUMNS: dict[str, dict[str, str]] = {
    # ── 存储列 (parquet 持久化) ──────────────────────────
    "symbol":                  "股票代码",
    "date":                    "交易日期",
    "open":                    "前复权开盘价",
    "high":                    "前复权最高价",
    "low":                     "前复权最低价",
    "close":                   "前复权收盘价",
    "volume":                  "成交量",
    "amount":                  "成交额",
    "raw_close":               "原始收盘价(未复权)",
    "raw_high":                "原始最高价(未复权)",
    "raw_low":                 "原始最低价(未复权)",
    "turnover_rate":           "换手率",
    "consecutive_limit_ups":   "连板数",
    "consecutive_limit_downs": "连跌数",
    "dividend_yield":          "股息率 (近12个月每股分红/不复权收盘×100, %)",
    "dividend_count":          "近12个月分红事件次数",
    "payout_ratio":            "股利支付率 (近12个月每股分红/最近年报EPS×100, %)",
    # ── 基础指标 ─────────────────────────────────────────
    "prev_close":              "前收盘价",
    "change_pct":              "日涨跌幅(小数, 如 0.05 = 5%)",
    "change_amount":           "日涨跌额",
    "amplitude":               "日振幅 (最高-最低)/昨收",
    # ── 均线 MA ──────────────────────────────────────────
    "ma5":                     "5日简单均线",
    "ma10":                    "10日简单均线",
    "ma20":                    "20日简单均线",
    "ma30":                    "30日简单均线",
    "ma60":                    "60日简单均线(季线)",
    # ── 指数均线 EMA ─────────────────────────────────────
    "ema5":                    "5日指数均线",
    "ema10":                   "10日指数均线",
    "ema20":                   "20日指数均线",
    "ema30":                   "30日指数均线",
    "ema60":                   "60日指数均线",
    # ── MACD ─────────────────────────────────────────────
    "macd_dif":                "MACD DIF线(快线-慢线)",
    "macd_dea":                "MACD DEA线(信号线)",
    "macd_hist":               "MACD柱状图 (DIF-DEA)×2",
    # ── 布林带 BOLL ──────────────────────────────────────
    "boll_upper":              "布林带上轨 MA20+2σ",
    "boll_lower":              "布林带下轨 MA20-2σ",
    # ── KDJ ──────────────────────────────────────────────
    "kdj_k":                   "KDJ K值",
    "kdj_d":                   "KDJ D值",
    "kdj_j":                   "KDJ J值 (3K-2D)",
    # ── ATR ──────────────────────────────────────────────
    "atr_14":                  "14日平均真实波幅",
    # ── 量价 ─────────────────────────────────────────────
    "vol_ma5":                 "5日成交均量",
    "vol_ma10":                "10日成交均量",
    "vol_ratio_5d":            "量比 (成交量/5日均量)",
    # ── 极值 ─────────────────────────────────────────────
    "high_60d":                "60日最高价",
    "low_60d":                 "60日最低价",
    # ── 动量 ─────────────────────────────────────────────
    "momentum_5d":             "5日动量(涨跌幅小数)",
    "momentum_10d":            "10日动量",
    "momentum_20d":            "20日动量",
    "momentum_30d":            "30日动量",
    "momentum_60d":            "60日动量",
    # ── 异动偏离 (运行时由 repository 附着, 不落盘) ────────
    "deviate_3d":              "3日涨跌幅偏离值(vs对应指数, 小数)",
    "deviate_10d":             "10日涨跌幅偏离值",
    "deviate_30d":             "30日涨跌幅偏离值",
    # ── 波动率 ───────────────────────────────────────────
    "annual_vol_20d":          "20日年化波动率",
    # ── RSI ──────────────────────────────────────────────
    "rsi_6":                   "6日相对强弱指标",
    "rsi_14":                  "14日相对强弱指标",
    "rsi_24":                  "24日相对强弱指标",
    # ── 涨跌停判定价 (bool 信号列已迁移为自定义信号定义, 见 user_data/custom_signals) ──
    "limit_up_price":         "涨停判定价 (生效价减半个报价单位; raw_close>=即涨停)",
    "limit_down_price":       "跌停判定价 (生效价加半个报价单位; raw_close<=即跌停)",
    # ── JOIN 列 (由 repository 从 instruments 表补充) ───
    "name":                    "股票名称 (来自 instruments)",
    "total_shares":            "总股本 (来自 instruments)",
    "float_shares":            "流通股本 (来自 instruments)",
}

# 仅供 AI/开发者快速索引: 按类别的列名列表
ENRICHED_COLUMNS_BY_CATEGORY: dict[str, list[str]] = {
    "storage":  [k for k in ENRICHED_COLUMNS if k in ENRICHED_STORAGE_COLS],
    "basic":    ["prev_close", "change_pct", "change_amount", "amplitude"],
    "ma":       ["ma5", "ma10", "ma20", "ma30", "ma60"],
    "ema":      ["ema5", "ema10", "ema20", "ema30", "ema60"],
    "macd":     ["macd_dif", "macd_dea", "macd_hist"],
    "boll":     ["boll_upper", "boll_lower"],
    "kdj":      ["kdj_k", "kdj_d", "kdj_j"],
    "atr":      ["atr_14"],
    "volume":   ["vol_ma5", "vol_ma10", "vol_ratio_5d"],
    "extremes": ["high_60d", "low_60d"],
    "momentum": ["momentum_5d", "momentum_10d", "momentum_20d", "momentum_30d", "momentum_60d"],
    "deviation": ["deviate_3d", "deviate_10d", "deviate_30d"],
    "volatility": ["annual_vol_20d"],
    "rsi":      ["rsi_6", "rsi_14", "rsi_24"],
    "signals":  [k for k in ENRICHED_COLUMNS if k.startswith("signal_")],
    "join":     ["name", "total_shares", "float_shares"],
}


def _ema_alpha(span: int) -> float:
    return 2.0 / (span + 1)


def _math_half_up(expr: pl.Expr, decimals: int = 2) -> pl.Expr:
    """交易所四舍五入 (round half up)，替代 Python round()（银行家舍入）。

    round(2.625, 2) = 2.62  ← Python 银行家舍入
    exchange_round(2.625) = 2.63  ← 交易所四舍五入
    """
    factor = 10 ** decimals
    return (expr * factor + 0.5).floor() / factor


def _apply_adj_factor(raw: pl.DataFrame, factors: pl.DataFrame) -> pl.DataFrame:
    """对 raw K 线应用前复权 (forward adjustment)。

    adj_factor 结构: symbol, trade_date, ex_factor
    ex_factor 含义: 每次除权事件的 pre/post 比值(个股级,非累积)。

    前复权原理:
      - 保持最新价格不变,将历史价格向下调整以消除除权缺口
      - adjusted = raw × cumprod_at_D / total_cumprod
      - 等价于: adjusted = raw / (该日期之后所有事件的 ex_factor 乘积)
    """
    if factors.is_empty():
        return raw

    # 确保类型一致
    factors = factors.with_columns(
        pl.col("trade_date").cast(pl.Date, strict=False),
        pl.col("ex_factor").cast(pl.Float64, strict=False),
    ).select("symbol", "trade_date", "ex_factor").drop_nulls()

    if factors.is_empty():
        return raw

    # 去重 + 排序 + 累积乘积 (一趟完成)
    factors_sorted = (
        factors.sort(["symbol", "trade_date"])
        .unique(subset=["symbol", "trade_date"])
        .sort(["symbol", "trade_date"])
        .with_columns(
            pl.col("ex_factor").cum_prod().over("symbol").alias("cum_factor"),
        )
    )

    # 每个 symbol 的总累积因子
    total_factors = (
        factors_sorted
        .group_by("symbol")
        .agg(pl.col("cum_factor").last().alias("total_factor"))
    )

    raw_sorted = raw.sort(["symbol", "date"])

    # join_asof backward: 每根 K 线取 <= 其 date 的最新累积因子
    # 同时带 trade_date 列用于判断除权日标记
    df = raw_sorted.join_asof(
        factors_sorted.select("symbol", "trade_date", "cum_factor"),
        left_on="date",
        right_on="trade_date",
        by="symbol",
        strategy="backward",
    )

    # 补充 total_factor + 前复权 + 除权标记,一次 with_columns 完成
    df = df.join(total_factors, on="symbol", how="left")

    is_ex = pl.col("trade_date") == pl.col("date")
    ratio = pl.col("cum_factor").fill_null(1.0) / pl.col("total_factor").fill_null(1.0)
    price_cols = [c for c in ("open", "high", "low", "close") if c in df.columns]

    df = df.with_columns(
        [pl.col(c) * ratio for c in price_cols]
        + [
            is_ex.alias("ex_rights"),
        ]
    ).drop(["trade_date", "cum_factor", "total_factor"])

    return df


# ================================================================
# 技术指标计算 (从 OHLCV 计算)
# ================================================================

# ── compute_indicators 的列依赖关系 (供 needed 裁剪时求闭包) ────────────
# target -> 其计算所依赖的中间/指标列 (仅列出依赖非原始 OHLCV 的项)
_INDICATOR_DEPS: dict[str, set[str]] = {
    "macd_dif": {"_ema12", "_ema26"},
    "boll_upper": {"ma20", "_boll_std"},
    "boll_lower": {"ma20", "_boll_std"},
    "macd_dea": {"macd_dif"},
    "macd_hist": {"macd_dif", "macd_dea"},
    "kdj_k": {"_kdj_ln", "_kdj_hn"},
    "kdj_d": {"kdj_k"},
    "kdj_j": {"kdj_k", "kdj_d"},
    "atr_14": {"_tr"},
    "vol_ratio_5d": {"_vol_ma5"},
    "annual_vol_20d": {"_daily_pct"},
    "rsi_6": {"_delta", "_gain", "_loss"},
    "rsi_14": {"_delta", "_gain", "_loss"},
    "rsi_24": {"_delta", "_gain", "_loss"},
}

# compute_indicators 可产出的全部指标/临时列 (needed=None 时即为此全集, 行为不变)
_ALL_INDICATOR_COLS: frozenset[str] = frozenset({
    "prev_close", "ma5", "ma10", "ma20", "ma30", "ma60",
    "ema5", "ema10", "ema20", "ema30", "ema60", "_ema12", "_ema26",
    "_boll_std", "_kdj_ln", "_kdj_hn", "_tr", "vol_ma5", "vol_ma10",
    "_vol_ma5", "high_60d", "low_60d",
    "macd_dif", "boll_upper", "boll_lower", "macd_dea", "macd_hist",
    "kdj_k", "kdj_d", "kdj_j",
    "atr_14", "vol_ratio_5d",
    "momentum_5d", "momentum_10d", "momentum_20d", "momentum_30d", "momentum_60d",
    "change_pct", "change_amount", "amplitude", "_daily_pct", "annual_vol_20d",
    "rsi_6", "rsi_14", "rsi_24",
})


def _resolve_needed(needed: set[str] | None) -> set[str]:
    """把 needed 展开为闭包 (含所依赖的中间列)。needed=None → 全集。"""
    if needed is None:
        return set(_ALL_INDICATOR_COLS)
    want = set(needed)
    changed = True
    while changed:
        changed = False
        for target in list(want):
            deps = _INDICATOR_DEPS.get(target)
            if deps and not deps <= want:
                want |= deps
                changed = True
    return want


def compute_indicators(
    df: pl.DataFrame,
    needed: set[str] | None = None,
    *,
    assume_sorted: bool = False,
) -> pl.DataFrame:
    """从 OHLCV 数据计算全套技术指标。

    输入必须包含: symbol, date, open, high, low, close, volume
    返回添加了所有指标列的 DataFrame。

    needed:
        None (默认) — 计算全部指标, 行为与历史逐位一致 (所有 gate 为真, 表达式/顺序不变)。
        列名集合   — 仅计算这些列及其依赖闭包, 跳过无关的 EMA/KDJ/RSI 等 pass;
                     输出保留输入列 + 所需指标列。被保留列的数值与全量计算逐位一致
                     (逐列 window/rolling 相互独立, 跳过其它列不影响保留列)。
    """
    if df.is_empty():
        return df

    import time as _time
    _t0 = _time.perf_counter()

    want = _resolve_needed(needed)

    df = df if assume_sorted else df.sort(["symbol", "date"])

    # Pass 1: 均线 + EMA + MACD 基础 + BOLL 基础 + KDJ 基础 + ATR 基础 + 量价 + 极值
    prev_close = pl.col("close").shift(1).over("symbol")
    _p1: list[pl.Expr] = []
    if "prev_close" in want:
        _p1.append(prev_close.alias("prev_close"))
    if "ma5" in want:
        _p1.append(pl.col("close").rolling_mean(5).over("symbol").alias("ma5"))
    if "ma10" in want:
        _p1.append(pl.col("close").rolling_mean(10).over("symbol").alias("ma10"))
    if "ma20" in want:
        _p1.append(pl.col("close").rolling_mean(20).over("symbol").alias("ma20"))
    if "ma30" in want:
        _p1.append(pl.col("close").rolling_mean(30).over("symbol").alias("ma30"))
    if "ma60" in want:
        _p1.append(pl.col("close").rolling_mean(60).over("symbol").alias("ma60"))
    if "ema5" in want:
        _p1.append(pl.col("close").ewm_mean(alpha=_ema_alpha(5), adjust=False).over("symbol").alias("ema5"))
    if "ema10" in want:
        _p1.append(pl.col("close").ewm_mean(alpha=_ema_alpha(10), adjust=False).over("symbol").alias("ema10"))
    if "ema20" in want:
        _p1.append(pl.col("close").ewm_mean(alpha=_ema_alpha(20), adjust=False).over("symbol").alias("ema20"))
    if "ema30" in want:
        _p1.append(pl.col("close").ewm_mean(alpha=_ema_alpha(30), adjust=False).over("symbol").alias("ema30"))
    if "ema60" in want:
        _p1.append(pl.col("close").ewm_mean(alpha=_ema_alpha(60), adjust=False).over("symbol").alias("ema60"))
    if "_ema12" in want:
        _p1.append(pl.col("close").ewm_mean(alpha=_ema_alpha(12), adjust=False).over("symbol").alias("_ema12"))
    if "_ema26" in want:
        _p1.append(pl.col("close").ewm_mean(alpha=_ema_alpha(26), adjust=False).over("symbol").alias("_ema26"))
    if "_boll_std" in want:
        _p1.append(pl.col("close").rolling_std(20).over("symbol").alias("_boll_std"))
    if "_kdj_ln" in want:
        _p1.append(pl.col("low").rolling_min(9).over("symbol").alias("_kdj_ln"))
    if "_kdj_hn" in want:
        _p1.append(pl.col("high").rolling_max(9).over("symbol").alias("_kdj_hn"))
    if "_tr" in want:
        _p1.append(pl.max_horizontal(
            pl.col("high") - pl.col("low"),
            (pl.col("high") - prev_close).abs(),
            (pl.col("low") - prev_close).abs(),
        ).alias("_tr"))
    if "vol_ma5" in want:
        _p1.append(pl.col("volume").rolling_mean(5).over("symbol").alias("vol_ma5"))
    if "vol_ma10" in want:
        _p1.append(pl.col("volume").rolling_mean(10).over("symbol").alias("vol_ma10"))
    if "_vol_ma5" in want:
        _p1.append(pl.col("volume").rolling_mean(5).over("symbol").alias("_vol_ma5"))
    if "vol_ratio_5d" in want:
        # 前5日平均成交量(不含当天), 标准量比分母: volume.shift(1).rolling_mean(5)
        _p1.append(pl.col("volume").shift(1).rolling_mean(5).over("symbol").alias("_vol_ma5_prev"))
    if "high_60d" in want:
        _p1.append(pl.col("close").rolling_max(60).over("symbol").alias("high_60d"))
    if "low_60d" in want:
        _p1.append(pl.col("close").rolling_min(60).over("symbol").alias("low_60d"))
    if _p1:
        df = df.with_columns(_p1)

    # Pass 2: MACD + BOLL (基于 Pass 1 基础列)
    _p2: list[pl.Expr] = []
    if "macd_dif" in want:
        _p2.append((pl.col("_ema12") - pl.col("_ema26")).alias("macd_dif"))
    if "boll_upper" in want:
        _p2.append((pl.col("ma20") + 2 * pl.col("_boll_std")).alias("boll_upper"))
    if "boll_lower" in want:
        _p2.append((pl.col("ma20") - 2 * pl.col("_boll_std")).alias("boll_lower"))
    if _p2:
        df = df.with_columns(_p2)
    if "macd_dea" in want:
        df = df.with_columns(
            pl.col("macd_dif").ewm_mean(alpha=_ema_alpha(9), adjust=False).over("symbol").alias("macd_dea"),
        )
    if "macd_hist" in want:
        df = df.with_columns(
            ((pl.col("macd_dif") - pl.col("macd_dea")) * 2).alias("macd_hist"),
        )

    # Pass 3: KDJ
    if "kdj_k" in want:
        # 9 日内最高价=最低价 (场内货币 ETF、长期无成交标的) 时分母是 0 而不是空值,
        # fill_null 拦不住: 0/0 得到 NaN, 再被 ewm 递推永久传染。与矩阵路径口径一致 ——
        # 该日 RSV 置空, EWM 跳过空值后继续递推。
        _kdj_range = pl.col("_kdj_hn") - pl.col("_kdj_ln")
        _kdj_rsv = pl.when(_kdj_range > 0).then(
            100 * (pl.col("close") - pl.col("_kdj_ln")) / _kdj_range
        )
        df = df.with_columns([
            _kdj_rsv.ewm_mean(alpha=1.0 / 3, adjust=False, ignore_nulls=True)
            .over("symbol").alias("kdj_k"),
        ])
    if "kdj_d" in want:
        df = df.with_columns([
            pl.col("kdj_k").ewm_mean(alpha=1.0 / 3, adjust=False, ignore_nulls=True)
            .over("symbol").alias("kdj_d"),
        ])
    if "kdj_j" in want:
        df = df.with_columns([
            (3 * pl.col("kdj_k") - 2 * pl.col("kdj_d")).alias("kdj_j"),
        ])

    # Pass 4: ATR + 量比 + 动量 + 波动 + 涨跌幅 + 涨跌额 + 振幅
    if "atr_14" in want:
        df = df.with_columns(
            pl.col("_tr").ewm_mean(alpha=1.0 / 14, adjust=False).over("symbol").alias("atr_14"),
        )
    if "vol_ratio_5d" in want:
        # 标准量比(同花顺/东财): 今日成交量 / 前5日均量(不含当天)
        # 盘后/历史: 当日 volume 是完整全天量, 直接相除。
        # 盘中 refresh-cache 重建缓存: 最新分区是实时快照的「部分量」,
        # 与 live 增量路径 (compute_enriched_today) 同口径, 按已交易分钟
        # 折算到全天量级 — 否则量比被低估约 240/elapsed 倍 (盘中手动重载
        # 曾出现放量占比 1.8% vs 实时路径 40% 的口径撕裂)。
        from app.market_time import cn_today, trading_minutes_elapsed

        _vr = pl.col("volume") / pl.col("_vol_ma5_prev")
        elapsed = trading_minutes_elapsed()
        if (
            0 < elapsed < 240
            and "date" in df.columns
            and df["date"].max() == cn_today()
        ):
            _vr = (
                pl.when(pl.col("date") == cn_today())
                .then(pl.col("volume") * (240.0 / elapsed) / pl.col("_vol_ma5_prev"))
                .otherwise(_vr)
            )
        df = df.with_columns(_vr.alias("vol_ratio_5d"))
    _p4mom: list[pl.Expr] = []
    if "momentum_5d" in want:
        _p4mom.append((pl.col("close") / pl.col("close").shift(5).over("symbol") - 1).alias("momentum_5d"))
    if "momentum_10d" in want:
        _p4mom.append((pl.col("close") / pl.col("close").shift(10).over("symbol") - 1).alias("momentum_10d"))
    if "momentum_20d" in want:
        _p4mom.append((pl.col("close") / pl.col("close").shift(20).over("symbol") - 1).alias("momentum_20d"))
    if "momentum_30d" in want:
        _p4mom.append((pl.col("close") / pl.col("close").shift(30).over("symbol") - 1).alias("momentum_30d"))
    if "momentum_60d" in want:
        _p4mom.append((pl.col("close") / pl.col("close").shift(60).over("symbol") - 1).alias("momentum_60d"))
    if "change_pct" in want:
        _p4mom.append((pl.col("close") / pl.col("close").shift(1).over("symbol") - 1).alias("change_pct"))
    if _p4mom:
        df = df.with_columns(_p4mom)
    if "change_amount" in want:
        df = df.with_columns(
            (pl.col("close") - pl.col("close").shift(1).over("symbol")).alias("change_amount"),
        )
    if "amplitude" in want:
        df = df.with_columns(
            pl.when(pl.col("close").shift(1).over("symbol") > 0)
              .then((pl.col("high") - pl.col("low")) / pl.col("close").shift(1).over("symbol"))
              .otherwise(None)
              .alias("amplitude"),
        )
    if "_daily_pct" in want:
        df = df.with_columns(
            pl.col("close").pct_change().over("symbol").alias("_daily_pct"),
        )
    if "annual_vol_20d" in want:
        df = df.with_columns(
            (pl.col("_daily_pct").rolling_std(20).over("symbol") * (252 ** 0.5))
                .alias("annual_vol_20d"),
        )

    # Pass 5: RSI
    if want & {"rsi_6", "rsi_14", "rsi_24"}:
        df = df.with_columns(
            pl.col("close").diff().over("symbol").alias("_delta"),
        ).with_columns([
            pl.when(pl.col("_delta") > 0).then(pl.col("_delta")).otherwise(0.0).alias("_gain"),
            pl.when(pl.col("_delta") < 0).then(-pl.col("_delta")).otherwise(0.0).alias("_loss"),
        ])
        for n in (6, 14, 24):
            if f"rsi_{n}" not in want:
                continue
            a = 1.0 / n
            df = df.with_columns([
                pl.col("_gain").ewm_mean(alpha=a, adjust=False).over("symbol").alias(f"_rsi_avg_gain_{n}"),
                pl.col("_loss").ewm_mean(alpha=a, adjust=False).over("symbol").alias(f"_rsi_avg_loss_{n}"),
            ]).with_columns(
                (100 - 100 / (1 + pl.col(f"_rsi_avg_gain_{n}") /
                             pl.when(pl.col(f"_rsi_avg_loss_{n}") == 0)
                               .then(1e-12)
                               .otherwise(pl.col(f"_rsi_avg_loss_{n}"))
                             )).alias(f"rsi_{n}"),
            )

    # Pass 6: 换手率 (需要 float_shares, 后续在 compute_all 中 JOIN instruments 后补充)

    # 清理临时列 (只丢弃实际存在的临时列)
    _temp_cols = ["_boll_std", "_tr", "_ema12", "_ema26",
                  "_kdj_ln", "_kdj_hn", "_vol_ma5", "_vol_ma5_prev", "_daily_pct",
                  "_delta", "_gain", "_loss",
                  "_rsi_avg_gain_6", "_rsi_avg_loss_6",
                  "_rsi_avg_gain_14", "_rsi_avg_loss_14",
                  "_rsi_avg_gain_24", "_rsi_avg_loss_24"]
    df = df.drop([c for c in _temp_cols if c in df.columns])

    _elapsed = (_time.perf_counter() - _t0) * 1000
    import logging as _logging
    _logging.getLogger(__name__).debug("compute_indicators: %.1fms, %d rows", _elapsed, len(df))

    return df


# 内置信号表达式已全部迁移为 data/user_data/custom_signals/*.json 定义
# (列名沿用 signal_* 前缀, 由 custom_signals 注入管线计算); 本模块不再
# 硬编码任何信号布尔表达式 —— 依赖关系见 get_signal_dependencies()。

# compute_limit_signals 的可请求输出 (涨跌停判定价 + 连板状态 + 换手率)。
# 涨跌停判定价 = 交易所生效价 ∓半个报价单位 (raw_close >= limit_up_price 即涨停),
# 供迁移后的 signal_limit_* 自定义信号条件引用。
LIMIT_SIGNAL_OUTPUTS: frozenset[str] = frozenset({
    "limit_up_price",
    "limit_down_price",
    "consecutive_limit_ups",
    "consecutive_limit_downs",
    "turnover_rate",
})

_LIMIT_PRICE_COLUMNS = frozenset({"limit_up_price", "limit_down_price"})

INDICATOR_COLUMNS: frozenset[str] = frozenset(
    col for col in _ALL_INDICATOR_COLS if not col.startswith("_")
)


def get_signal_dependencies() -> dict[str, frozenset[str]]:
    """返回 JSON 自定义信号(含迁移自内置的 signal_* 定义)的唯一依赖映射。"""
    from app.strategy import custom_signals

    return custom_signals.expression_dependencies(_get_custom_signal_exprs())


def _split_custom_exprs_by_limit_deps(
    exprs: dict[str, pl.Expr],
) -> tuple[dict[str, pl.Expr], dict[str, pl.Expr]]:
    """按根依赖是否含涨跌停判定价列, 把自定义信号表达式拆成 (前置, 后置)。

    后置组必须在 compute_limit_signals 产出 limit_*_price 列之后注入。
    """
    from app.strategy import custom_signals

    pre: dict[str, pl.Expr] = {}
    post: dict[str, pl.Expr] = {}
    for name, expr in exprs.items():
        roots = custom_signals.expression_dependencies({name: expr})[name]
        (post if roots & _LIMIT_PRICE_COLUMNS else pre)[name] = expr
    return pre, post


def _needed_references_limit_prices(needed: set[str]) -> bool:
    """请求列里是否有自定义信号(定义)的根依赖引用涨跌停判定价。"""
    from app.strategy import custom_signals

    deps = custom_signals.expression_dependencies(_get_custom_signal_exprs())
    for name in needed:
        dep = deps.get(name)
        if dep and (dep & _LIMIT_PRICE_COLUMNS):
            return True
    return False

def compute_signals(
    df: pl.DataFrame, needed: set[str] | None = None, *, attach_extensions: bool = True,
) -> pl.DataFrame:
    """注入自定义信号布尔列 (含迁移自内置的 signal_* 定义)。

    输入必须包含 compute_indicators() 产出的指标列。
    """
    if df.is_empty():
        return df

    # 自定义信号（用户配置的字段+运算符+值组合，编译为布尔列）。
    # 扩展表数值列先行 join (ext_ 因子列 = 帧上已有列): 信号条件与评分引用
    # 都按列存在性解析。历史多日帧仅注入时序模式 —— 快照代表"最新值",
    # 历史回看注入会引入未来数据 (CONTRIBUTING §5.3)。
    from app.factors import ext_factors
    if attach_extensions:
        df = ext_factors.attach_ext_columns(df, include_snapshot=False)
    # 条件引用的注册表因子列先复用评分物化管线补算 (虚拟/自定义/复合均可)。
    from app.strategy import custom_signals
    exprs = _get_custom_signal_exprs()
    # 依赖涨跌停判定价的信号 (signal_limit_* 等) 由 compute_limit_signals 末尾注入,
    # 此处只注入指标列可满足的部分 (避免每帧告警缺列)。
    pre, _post = _split_custom_exprs_by_limit_deps(exprs)
    df = custom_signals.materialize_factor_columns(df, pre, needed=needed)
    df = custom_signals.inject(df, pre, needed=needed)

    return df


def _attach_no_limit_window(inst_subset: pl.DataFrame) -> pl.DataFrame:
    """给 instruments 子集附上无涨跌幅窗口列 (单一事实源: app.price_limits)。

    _no_limit_days: 窗口交易日数 (0/null = 不适用, 改革前老股或无上市日)
    _no_limit_until: 窗口边界日历日 = listing_date + 保守边际 (供 date <= 边界
                    的向量化比较; 精确交易日序号门控由调用方补足)
    """
    if inst_subset.is_empty() or "listing_date" not in inst_subset.columns:
        return inst_subset
    info: list[dict] = []
    for sym, raw in zip(
        inst_subset["symbol"].to_list(),
        inst_subset["listing_date"].to_list(),
        strict=True,
    ):
        listing = parse_listing_date(raw)
        days = no_limit_window_days(sym, listing)
        if days > 0 and listing is not None:
            info.append({
                "symbol": sym,
                "_no_limit_days": days,
                "_no_limit_until": listing + _timedelta(days=no_limit_window_margin_days(sym)),
            })
    if not info:
        return inst_subset
    return inst_subset.join(
        pl.DataFrame(
            info,
            schema={"symbol": pl.Utf8, "_no_limit_days": pl.Int64, "_no_limit_until": pl.Date},
        ),
        on="symbol",
        how="left",
    )


def compute_limit_signals(
    df: pl.DataFrame,
    instruments: pl.DataFrame,
    needed: set[str] | None = None,
    historical_shares: pl.DataFrame | None = None,
) -> pl.DataFrame:
    """计算涨跌停判定价与连板状态 (信号布尔列由自定义信号定义注入)。

    产出:
      limit_up_price / limit_down_price  涨跌停判定价 (生效价∓半个报价单位;
                                         raw_close >= limit_up_price 即涨停;
                                         无涨跌幅限制日为 null)
      consecutive_limit_ups / consecutive_limit_downs  连板数

    依赖涨跌停判定价的自定义信号 (迁移自内置的 signal_limit_up /
    signal_limit_down / signal_limit_down_recovery / signal_broken_limit_up)
    在本函数末尾注入 —— 价格列彼时才存在。

    输入必须包含: symbol, date, raw_close, raw_high, raw_low, open, high, low, close,
                  change_pct, vol_ratio_5d。
    """
    if df.is_empty():
        return df

    want = set(LIMIT_SIGNAL_OUTPUTS) if needed is None else set(needed) & set(LIMIT_SIGNAL_OUTPUTS)
    # 请求里可能含自定义信号列 (signal_limit_* 等), 其根依赖引用判定价列 →
    # 也需要计算价格。仅显式输出为空且无信号引用时短路返回。
    needed_limit_signals = (
        needed is not None and _needed_references_limit_prices(set(needed))
    )
    if not want and not needed_limit_signals:
        return df

    need_price_limits = needed is None or bool(
        want & {"limit_up_price", "limit_down_price", "consecutive_limit_ups", "consecutive_limit_downs"}
    ) or needed_limit_signals

    # 从 instruments 取 ST 标记、流通股本(换手率用)以及最新日涨跌停价
    inst_cols = ["symbol"]
    instrument_needs = set()
    if need_price_limits:
        instrument_needs.add("name")
        # limit_up 哨兵值 (>= 10000) 同时标记跌停侧「无涨跌停限制」
        instrument_needs.add("limit_up")
        instrument_needs.add("limit_down")
        # listing_date: 注册制新股无涨跌幅窗口判定 (历史行哨兵覆盖不到时兜底)
        instrument_needs.add("listing_date")
    if "turnover_rate" in want:
        instrument_needs.add("float_shares")
    for c in ["name", "float_shares", "limit_up", "limit_down", "listing_date"]:
        if c not in instrument_needs:
            continue
        if c in instruments.columns:
            inst_cols.append(c)
    if need_price_limits and "as_of" in instruments.columns:
        inst_cols.append(
            pl.col("as_of").cast(pl.Date, strict=False).alias("_instrument_as_of")
        )
    inst_subset = instruments.select(inst_cols).unique(subset=["symbol"])

    if need_price_limits and "name" in instruments.columns:
        st_flag = (
            instruments
            .select(
                "symbol",
                polars_is_risk_warning_name(pl.col("name")).alias("_is_st"),
            )
            .unique(subset=["symbol"])
        )
        inst_subset = inst_subset.join(st_flag, on="symbol", how="left")

    if need_price_limits:
        inst_subset = _attach_no_limit_window(inst_subset)

    df = df.join(inst_subset, on="symbol", how="left", suffix="_inst")

    if "turnover_rate" in want:
        df = apply_historical_float_shares(df, historical_shares, today=cn_today())

    # 计算换手率(%) = volume(手) * 10000 / float_shares(股)
    if "turnover_rate" in want and "float_shares" in df.columns and "volume" in df.columns:
        computed = (
            pl.when(pl.col("float_shares") > 0)
              .then(pl.col("volume") * 10000.0 / pl.col("float_shares"))
              .otherwise(None)
        )
        # 股本缺失算不出时保留已落盘的换手率 (同为百分数口径), 不把有效值冲成空 (#622)
        if "turnover_rate" in df.columns:
            computed = pl.coalesce(computed, pl.col("turnover_rate").cast(pl.Float64, strict=False))
        df = df.with_columns(computed.alias("turnover_rate"))
    elif "turnover_rate" in want and "turnover_rate" not in df.columns:
        df = df.with_columns(pl.lit(None).cast(pl.Float64).alias("turnover_rate"))

    # 前一日参考收盘价（交易所涨跌停基准价）
    # 仅在 adj_factor 发生变化（除权除息 XD/DR）时用 前复权昨收/当日复权比例 还原到
    # 当日口径 (即交易所除权参考价 = raw_prev / ex_factor); 否则使用原始
    # raw_close.shift(1) 以避免浮点精度误差。注意不能直接用前复权昨收 —— 它还被
    # 更晚的除权事件缩放过, 会把限价压低 F(prev)/F(today) 倍 (除权日误判封板)。
    if not need_price_limits:
        cleanup = [c for c in ("name", "float_shares", "limit_up", "limit_down", "listing_date") if c in df.columns]
        return df.drop(cleanup)

    _adj_today = pl.col("close") / pl.col("raw_close")
    _adj_yesterday = pl.col("close").shift(1).over("symbol") / pl.col("raw_close").shift(1).over("symbol")
    # raw_close=0 等脏行会让 _adj_today 变 inf: 不守卫的话 then 分支除以 inf 得
    # 参考价 0, 产出行内一致的"涨停价 0"; 这里要求比例有限且为正, 脏行退化为
    # 原始昨收口径 (与 matrix 路径的 current_raw>0 守卫对齐)。
    _adj_changed = (
        (_adj_today - _adj_yesterday).abs() > 1e-6
    ) & _adj_today.is_finite() & (_adj_today > 0)
    df = df.with_columns(
        pl.when(_adj_changed)
        .then(pl.col("close").shift(1).over("symbol") / _adj_today)  # 除权: 除权参考价
        .otherwise(pl.col("raw_close").shift(1).over("symbol"))      # 正常: 原始昨收
        .alias("_prev_raw_close")
    )

    is_risk_warning = pl.col("_is_st") if "_is_st" in df.columns else pl.lit(False)
    df = df.with_columns(
        polars_price_limit_pct(pl.col("symbol"), pl.col("date"), is_risk_warning)
        .alias("_limit_pct")
    )

    # 理论涨停价 = prev_close × (1 + limit_pct)  整数算术，避免浮点误差
    df = df.with_columns(
        polars_limit_price(pl.col("_prev_raw_close"), pl.col("_limit_pct"), up=True, scale=polars_tick_scale())
        .alias("_theoretical_limit_up")
    )

    # 理论跌停价 = prev_close × (1 - limit_pct)
    df = df.with_columns(
        polars_limit_price(pl.col("_prev_raw_close"), pl.col("_limit_pct"), up=False, scale=polars_tick_scale())
        .alias("_theoretical_limit_down")
    )

    # 生效涨跌停价: 维表日期与行情日期一致时使用权威值, 否则使用理论价。
    # 旧版维表没有 as_of, 保持仅在最新行情日使用权威值的兼容行为。
    _SENTINEL = 10000.0
    if "_instrument_as_of" in df.columns:
        authoritative_date = (
            pl.col("_instrument_as_of") == pl.col("date").cast(pl.Date, strict=False)
        )
    else:
        authoritative_date = pl.col("date") == pl.col("date").max()
    if "limit_up" in df.columns:
        # >0 与实时路径 (_compute_limit_signals_today) 同守卫: 维表 limit_up 为 0
        # (数据源未提供该字段的占位值) 不是权威价, 直接采用会让 raw_close >= -0.005
        # 恒成立, 全部标的被判涨停。
        effective_limit_up = pl.when(
            authoritative_date
            & pl.col("limit_up").is_not_null()
            & (pl.col("limit_up") > 0)
            & (pl.col("limit_up") < _SENTINEL)
        ).then(pl.col("limit_up")).otherwise(pl.col("_theoretical_limit_up"))
    else:
        effective_limit_up = pl.col("_theoretical_limit_up")
    if "limit_down" in df.columns:
        effective_limit_down = pl.when(
            authoritative_date
            & pl.col("limit_down").is_not_null()
            & (pl.col("limit_down") > 0)
            & (pl.col("limit_down") < _SENTINEL)
        ).then(pl.col("limit_down")).otherwise(pl.col("_theoretical_limit_down"))
    else:
        effective_limit_down = pl.col("_theoretical_limit_down")
    # 维表 limit_up 为哨兵值 = 当日无涨跌停限制 (注册制新股上市前 5 日), 与实时路径
    # _compute_limit_signals_today 同口径: 涨停/跌停/炸板/翘板一律不成立, 不回退理论价
    no_price_limit = pl.lit(False)
    if "limit_up" in df.columns:
        no_price_limit = (
            authoritative_date
            & pl.col("limit_up").is_not_null()
            & (pl.col("limit_up") >= _SENTINEL)
        )
    # listing_date 窗口兜底: 哨兵只在「维表 as_of == 行情日」那一天生效, 窗口内其余
    # 交易日 (以及 as_of 漂移后的历史重算) 由 listing_date 判定补齐。精确性用
    # 「symbol 内日期序号 <= 窗口交易日数」门控 — 新股本地日K必从上市首日起;
    # 序号不可信的场景 (老股本地历史被裁剪, 首行晚于上市+边际) 不标记, 回退理论价。
    if "_no_limit_days" in df.columns:
        _day_rank = pl.col("date").rank("ordinal").over("symbol")
        _first_date = pl.col("date").min().over("symbol")
        window_no_limit = (
            (pl.col("_no_limit_days").fill_null(0) > 0)
            & (_first_date <= pl.col("_no_limit_until"))
            & (pl.col("date") <= pl.col("_no_limit_until"))
            & (_day_rank <= pl.col("_no_limit_days"))
        )
        no_price_limit = no_price_limit | window_no_limit.fill_null(False)
    df = df.with_columns(
        no_price_limit.fill_null(False).alias("_no_price_limit")
    )
    if need_price_limits:
        # 涨跌停判定价 (含半个报价单位容差): raw_close >= limit_up_price 即涨停。
        # 无涨跌幅限制日 / 昨收缺失 → null (引用它的信号条件为 null, 下游按未命中处理)。
        _prev_ok = (
            pl.col("_prev_raw_close").is_not_null() & (pl.col("_prev_raw_close") > 0)
        )
        df = df.with_columns(
            pl.when(pl.col("_no_price_limit") | ~_prev_ok)
              .then(None)
              .otherwise(effective_limit_up - 0.5 / polars_tick_scale())
              .alias("limit_up_price"),
            pl.when(pl.col("_no_price_limit") | ~_prev_ok)
              .then(None)
              .otherwise(effective_limit_down + 0.5 / polars_tick_scale())
              .alias("limit_down_price"),
        )

    # ── 连板数 (内部用判定价直接判定涨停/跌停, 不依赖信号列) ──
    if "consecutive_limit_ups" in want:
        df = df.with_columns(
        pl.when(pl.col("_no_price_limit") | pl.col("limit_up_price").is_null())
        .then(None)
        .when(pl.col("raw_close") > 0)
        .then(pl.col("raw_close") >= pl.col("limit_up_price"))
        .otherwise(None).cast(pl.Boolean)
        .alias("_is_limit_up")
        ).with_columns(
        (~pl.col("_is_limit_up").fill_null(False))
        .cast(pl.UInt32)
        .cum_sum()
        .over("symbol")
        .alias("_grp_up")
        ).with_columns(
        pl.col("_is_limit_up")
        .cast(pl.UInt32)
        .cum_sum()
        .over("symbol", "_grp_up")
        .cast(pl.UInt32)
        .alias("consecutive_limit_ups")
        ).with_columns(
        pl.when(pl.col("_is_limit_up").fill_null(False))
        .then(pl.col("consecutive_limit_ups"))
        .otherwise(0)
        .cast(pl.UInt32)
        .alias("consecutive_limit_ups")
        )

    if "consecutive_limit_downs" in want:
        df = df.with_columns(
        pl.when(pl.col("_no_price_limit") | pl.col("limit_down_price").is_null())
        .then(None)
        .when(pl.col("raw_close") > 0)
        .then(pl.col("raw_close") <= pl.col("limit_down_price"))
        .otherwise(None).cast(pl.Boolean)
        .alias("_is_limit_down")
        ).with_columns(
        (~pl.col("_is_limit_down").fill_null(False))
        .cast(pl.UInt32)
        .cum_sum()
        .over("symbol")
        .alias("_grp_down")
        ).with_columns(
        pl.col("_is_limit_down")
        .cast(pl.UInt32)
        .cum_sum()
        .over("symbol", "_grp_down")
        .cast(pl.UInt32)
        .alias("consecutive_limit_downs")
        ).with_columns(
        pl.when(pl.col("_is_limit_down").fill_null(False))
        .then(pl.col("consecutive_limit_downs"))
        .otherwise(0)
        .cast(pl.UInt32)
        .alias("consecutive_limit_downs")
        )

    # 清理临时列 + JOIN 引入的 instruments 列 (不存入 enriched)
    cleanup = ["_prev_raw_close", "_limit_pct",
               "_theoretical_limit_up", "_theoretical_limit_down",
               "_no_price_limit",
               "_grp_up", "_grp_down", "_instrument_as_of",
               "_no_limit_days", "_no_limit_until",
               "_is_limit_up", "_is_limit_down"]
    if "_is_st" in df.columns:
        cleanup.append("_is_st")
    # 清理 join 产生的重复列
    for c in df.columns:
        if c.endswith("_inst"):
            cleanup.append(c)
    # name / float_shares / limit_up / limit_down / listing_date 只用于计算, 不存入 enriched
    for c in ["name", "float_shares", "limit_up", "limit_down", "listing_date"]:
        if c in df.columns and c != "turnover_rate":
            cleanup.append(c)
    df = df.drop([c for c in cleanup if c in df.columns])

    # 依赖涨跌停判定价的自定义信号 (signal_limit_up / signal_limit_down /
    # signal_limit_down_recovery / signal_broken_limit_up) 在价格列产出后注入。
    if need_price_limits:
        from app.strategy import custom_signals
        _pre, post = _split_custom_exprs_by_limit_deps(_get_custom_signal_exprs())
        if post:
            df = custom_signals.inject(df, post, needed=needed)

    return df


def compute_all(
    df: pl.DataFrame,
    instruments: pl.DataFrame | None = None,
    historical_shares: pl.DataFrame | None = None,
) -> pl.DataFrame:
    """从 OHLCV 计算全套指标 + 信号。一站式调用。

    输入: symbol, date, open, high, low, close, volume, amount, raw_close
    """
    df = compute_indicators(df)
    df = compute_signals(df)
    if instruments is not None and not instruments.is_empty():
        df = compute_limit_signals(df, instruments, historical_shares=historical_shares)

    # 清理 NaN / Inf
    float_cols = [c for c in df.columns if df[c].dtype.is_float()]
    if float_cols:
        df = df.with_columns([
            pl.when(pl.col(c).is_nan() | pl.col(c).is_infinite())
              .then(None)
              .otherwise(pl.col(c))
              .alias(c)
            for c in float_cols
        ])

    return df


# ================================================================
# Pipeline: 盘后全量计算 + 写入
# ================================================================

def compute_enriched(
    raw: pl.DataFrame,
    factors: pl.DataFrame | None = None,
    instruments: pl.DataFrame | None = None,
    historical_shares: pl.DataFrame | None = None,
) -> pl.DataFrame:
    """对原始日 K 应用前复权 + 全量计算指标 + 信号, 产出完整 enriched (含全部指标列)。

    输入应包含至少: symbol, date, open, high, low, close, volume (可选 amount)。
    如果提供了 factors, 先应用前复权再算指标。
    如果提供了 instruments, 计算涨跌停信号和换手率。
    """
    if raw.is_empty():
        return raw

    # 过滤停牌日 (会污染指标计算)
    raw = filter_halt_days(raw)

    if raw.is_empty():
        return raw

    # 保留不复权原始价格（涨停/炸板/跌停判断需用不复权价格）
    raw = raw.with_columns(
        pl.col("close").alias("raw_close"),
        pl.col("high").alias("raw_high"),
        pl.col("low").alias("raw_low"),
    )

    # 应用前复权（只改 open/high/low/close，raw_close 不受影响）
    if factors is not None and not factors.is_empty():
        raw = _apply_adj_factor(raw, factors)

    # 排序
    df = raw.sort(["symbol", "date"])

    # 全量计算指标 + 信号
    df = compute_all(
        df,
        instruments=instruments,
        historical_shares=historical_shares,
    )

    return df


def _select_storage_cols(df: pl.DataFrame) -> pl.DataFrame:
    """写入 parquet 前裁剪到存储列 (18 列); 分红因子列缺失时以 null 补齐,
    保证 enriched 分区 schema 与写入方无关地统一。"""
    cols = [c for c in ENRICHED_STORAGE_COLS if c in df.columns]
    out = df.select(cols)
    null_fills = {
        "dividend_yield": pl.Float64,
        "dividend_count": pl.Int64,
        "payout_ratio": pl.Float64,
    }
    missing = [c for c, dtype in null_fills.items() if c not in out.columns]
    if missing:
        out = out.with_columns(
            [pl.lit(None, dtype=null_fills[c]).alias(c) for c in missing]
        )
    return out


# ================================================================
# 异动偏离列 (deviate_3d/10d/30d)
#
# N 日涨跌幅偏离值 = 个股 N 日累计涨跌幅 - 对应指数同期涨跌幅,
# 是交易所「异常波动 / 严重异常波动」规则的量化口径 (如主板 3日±20%,
# 10日+100%, 30日+200%)。不属于 compute_indicators 的纯函数范围
# (需要指数数据), 因此在 repository 读取路径上附着, 不随 parquet 落盘。
# ================================================================

DEVIATION_WINDOWS: tuple[int, ...] = (3, 10, 30)

# 各板块基准指数 (偏离值规则的「对应指数」, 按交易所官方口径): 优先首选, 缺失时回退
# - 沪主板:   上证A指 → 上证指数 (两者差异可忽略)
# - 科创板:   科创50 (上交所《交易规则》2026修订 6.12 指定基准) → 上证A指
# - 深主板:   深证A指 → 深证成指 (深交所投教口径)
# - 创业板:   创业板综合指数 → 深证A指 (深交所投教口径)
# - 北交所:   北证50 → 上证指数 (北交所《交易规则》5.4.4)
_BENCHMARK_PREFERENCE: dict[str, list[str]] = {
    "SH": ["000002.SH", "000001.SH"],
    "STAR": ["000688.SH", "000002.SH"],
    "SZ": ["399107.SZ", "399001.SZ"],
    "GEM": ["399102.SZ", "399107.SZ"],
    "BJ": ["899050.BJ", "000001.SH"],
}

# 偏离值计算需要的全部基准指数 (quote_service 并入实时显式拉取, 不依赖监控规则)
BENCHMARK_INDEX_SYMBOLS: frozenset[str] = frozenset(
    sym for cands in _BENCHMARK_PREFERENCE.values() for sym in cands
)

# 全部板块基准键 (SH/STAR/SZ/GEM/BJ)
BENCH_KEYS: tuple[str, ...] = tuple(_BENCHMARK_PREFERENCE)

_benchmark_cache: dict[str, tuple[float, pl.DataFrame | None]] = {}
_BENCHMARK_CACHE_TTL = 600.0


def load_benchmark_momentum(data_dir: Path) -> pl.DataFrame | None:
    """读取指数日K, 计算各基准指数的滚动 N 日涨跌幅。

    返回长表: date, bench_key, bench_close, bench_mom3d, bench_mom10d, bench_mom30d。
    bench_key 为板块基准键 (SH/STAR/SZ/GEM/BJ, 见 _BENCHMARK_PREFERENCE)。
    bench_close 供盘中路径外推今日基准动量 (benchmark_momentum_today)。
    无可用指数数据时返回 None (偏离列置 null, 不阻塞主流程)。
    进程内按 data_dir 缓存 (TTL 10 分钟)。
    """
    import time as _time

    now = _time.monotonic()
    key = str(Path(data_dir).resolve())
    cached = _benchmark_cache.get(key)
    if cached is not None and now - cached[0] < _BENCHMARK_CACHE_TTL:
        return cached[1]

    frame: pl.DataFrame | None = None
    try:
        index_glob = parquet_glob(Path(data_dir) / "kline_index_daily")
        wanted: list[str] = []
        bench_of: dict[str, str] = {}
        for bench_key, candidates in _BENCHMARK_PREFERENCE.items():
            for sym in candidates:
                if sym not in bench_of:
                    wanted.append(sym)
                    bench_of[sym] = bench_key
        lf = scan_daily_parquet(
            index_glob, cast_options=pl.ScanCastOptions(integer_cast="allow-float")
        )
        df_idx = (
            lf.filter(pl.col("symbol").is_in(wanted))
            .select(["symbol", "date", "close"])
            .sort(["symbol", "date"])
            .collect()
        )
        if not df_idx.is_empty():
            available = set(df_idx["symbol"].to_list())
            picked = [s for s in wanted if s in available]
            # 每个板块取优先级最高的可用基准; 全缺时回退到任一可用基准。
            # 同一基准可服务多个板块 (如科创50 缺失时科创板回退上证A指)。
            pairs: list[tuple[str, str]] = []
            for bench_key, candidates in _BENCHMARK_PREFERENCE.items():
                hit = next((s for s in candidates if s in available), None)
                if hit is None and picked:
                    hit = picked[0]
                if hit is not None:
                    pairs.append((hit, bench_key))
            df_bench = df_idx.filter(pl.col("symbol").is_in([p[0] for p in pairs]))
            if not df_bench.is_empty():
                df_bench = df_bench.with_columns(
                    pl.col("close").cast(pl.Float64, strict=False)
                ).with_columns([
                    (pl.col("close") / pl.col("close").shift(n).over("symbol") - 1).alias(f"_bm{n}")
                    for n in DEVIATION_WINDOWS
                ]).rename({f"_bm{n}": f"bench_mom{n}d" for n in DEVIATION_WINDOWS})
                key_map = pl.DataFrame({
                    "symbol": [p[0] for p in pairs],
                    "bench_key": [p[1] for p in pairs],
                })
                frame = (
                    df_bench.join(key_map, on="symbol", how="inner")
                    .select(["date", "bench_key", "close",
                             *[f"bench_mom{n}d" for n in DEVIATION_WINDOWS]])
                    .rename({"close": "bench_close"})
                    .unique(subset=["date", "bench_key"])
                )
    except Exception as exc:  # noqa: BLE001
        logger.warning("基准指数偏离数据加载失败: %s", exc)
        frame = None

    _benchmark_cache[key] = (now, frame)
    return frame


def _bench_key_expr() -> pl.Expr:
    """symbol → 板块基准键 (SH/STAR/SZ/GEM/BJ), 无法识别时 null。

    北交所按后缀; 沪市按 68 前缀区分科创板; 深市按 30 前缀区分创业板。
    与 abnormal_moves.board_of 的板块判定同口径。
    """
    code = pl.col("symbol").str.slice(0, 6)
    suffix = pl.col("symbol").str.slice(-2).str.to_uppercase()
    return (
        pl.when(suffix == "BJ").then(pl.lit("BJ"))
        .when((suffix == "SH") & code.str.starts_with("68")).then(pl.lit("STAR"))
        .when(suffix == "SH").then(pl.lit("SH"))
        .when((suffix == "SZ") & code.str.starts_with("30")).then(pl.lit("GEM"))
        .when(suffix == "SZ").then(pl.lit("SZ"))
        .otherwise(pl.lit(None, dtype=pl.Utf8))
    )


def attach_deviation_columns(df: pl.DataFrame, data_dir: Path) -> pl.DataFrame:
    """为已含 momentum_Nd 的 enriched 帧附着 deviate_Nd 偏离列 (全量/冷路径)。

    缺失的动量列 (如 momentum_3d 不在指标全集里) 就地按 close 补算,
    与 compute_indicators 在同一帧上的 shift 语义一致。
    基准按 symbol 后缀分交易所匹配, join 不上的行 (新上市/基准缺失) 置 null。
    """
    if df.is_empty():
        return df
    bench = load_benchmark_momentum(data_dir)
    dev_cols = [f"deviate_{n}d" for n in DEVIATION_WINDOWS]
    if bench is None or bench.is_empty():
        return df.with_columns([pl.lit(None, dtype=pl.Float64).alias(c) for c in dev_cols])
    if "close" not in df.columns:
        logger.warning("偏离列附着跳过: 缺少 close 列")
        return df.with_columns([pl.lit(None, dtype=pl.Float64).alias(c) for c in dev_cols])
    missing = [n for n in DEVIATION_WINDOWS if f"momentum_{n}d" not in df.columns]
    if missing:
        df = df.sort(["symbol", "date"]).with_columns([
            (pl.col("close") / pl.col("close").shift(n).over("symbol") - 1).alias(f"momentum_{n}d")
            for n in missing
        ])
    out = (
        df.with_columns(_bench_key_expr().alias("_bench_ex"))
        .join(bench, left_on=["_bench_ex", "date"], right_on=["bench_key", "date"], how="left")
        .with_columns([
            (pl.col(f"momentum_{n}d") - pl.col(f"bench_mom{n}d")).alias(f"deviate_{n}d")
            for n in DEVIATION_WINDOWS
        ])
        .drop(["_bench_ex", "bench_close", *[f"bench_mom{n}d" for n in DEVIATION_WINDOWS]])
    )
    return out


def _bench_rt_pct_of(index_quotes: pl.DataFrame | None, candidates: list[str]) -> float:
    """从实时指数行情取某交易所首选基准的今日涨跌 (小数制), 缺数据时 0。

    入参 index_quotes 来自 quote_service 的指数展示缓存, 其 change_pct/pct/pct_change
    列为百分数口径 (CONTRIBUTING §3.1), 消费前必须显式 /100 (#232);
    close/prev_close 兜底路径本身就是小数, 不转换。
    """
    if index_quotes is None or index_quotes.is_empty():
        return 0.0
    df = index_quotes.filter(pl.col("symbol").is_in(candidates))
    if df.is_empty():
        return 0.0
    # 候选按优先级排序, 取第一个有有效涨跌的
    by_sym = {r["symbol"]: r for r in df.iter_rows(named=True)}
    for sym in candidates:
        row = by_sym.get(sym)
        if row is None:
            continue
        for col in ("change_pct", "pct", "pct_change"):
            v = row.get(col)
            if v is not None:
                return float(v) / 100.0
        if row.get("close") is not None and row.get("prev_close") is not None and row["prev_close"]:
            return float(row["close"] / row["prev_close"] - 1)
    return 0.0


def bench_rt_pct_for(index_quotes: pl.DataFrame | None, bench_key: str) -> float:
    """板块基准键的指数今日实时涨跌 (小数制), 供异动总览实时叠加等外部消费。"""
    return _bench_rt_pct_of(index_quotes, _BENCHMARK_PREFERENCE.get(bench_key, []))


def benchmark_momentum_today(
    data_dir: Path,
    index_quotes: pl.DataFrame | None = None,
) -> pl.DataFrame | None:
    """各板块基准指数的「今日」N 日动量 (盘中实时外推)。

    基准日K parquet 盘中不含今日, 今日基准收盘 = 昨收 × (1 + 实时涨跌)。
    N 日动量 = 今日基准收盘 / N 个交易日前的收盘 - 1; 板块与
    load_benchmark_momentum 的选基逻辑一致 (同一 TTL 缓存帧)。
    返回小表: bench_key, bench_mom3d, bench_mom10d, bench_mom30d。
    无基准数据时 None。
    """
    bench = load_benchmark_momentum(data_dir)
    if bench is None or bench.is_empty():
        return None
    # 指数监控 (mode=all) 盘中会向 kline_index_daily 写入今日行;
    # 「昨收」必须排除今日, 否则实时涨跌被重复叠加
    today = cn_today()
    bench = bench.filter(pl.col("date") < today)
    if bench.is_empty():
        return None
    rows: list[dict[str, float | str]] = []
    for k in sorted(bench["bench_key"].unique().to_list()):
        sub = bench.filter(pl.col("bench_key") == k).sort("date")
        closes = sub["bench_close"]
        if closes.len() == 0:
            continue
        yesterday_close = closes[-1]
        rt = _bench_rt_pct_of(index_quotes, _BENCHMARK_PREFERENCE.get(k, []))
        row: dict[str, float | str] = {
            "bench_key": k,
        }
        for n in DEVIATION_WINDOWS:
            base = closes[-n] if closes.len() >= n else None  # N 个交易日前 (不含今日)
            row[f"bench_mom{n}d"] = (
                (yesterday_close * (1.0 + rt)) / base - 1.0
                if base is not None and yesterday_close is not None and base > 0
                else None
            )
        rows.append(row)
    if not rows:
        return None
    schema = {"bench_key": pl.Utf8, **{f"bench_mom{n}d": pl.Float64 for n in DEVIATION_WINDOWS}}
    return pl.DataFrame(rows, schema=schema)


def attach_deviation_columns_today(
    df: pl.DataFrame,
    data_dir: Path,
    index_quotes: pl.DataFrame | None = None,
) -> pl.DataFrame:
    """为盘中单日 enriched 帧附着 deviate_Nd 偏离列 (增量热路径)。

    与 attach_deviation_columns 的区别: 入参是「仅今日」的单日帧, 无法用
    shift 补算动量, 直接使用帧上已有的 momentum_Nd (compute_enriched_today
    产出); 基准动量用 benchmark_momentum_today 的实时外推值。
    缺失动量的窗口 (如全量回退路径无 momentum_3d) 置 null, 不阻塞主流程。
    """
    dev_cols = [f"deviate_{n}d" for n in DEVIATION_WINDOWS]
    if df.is_empty():
        return df
    bench = benchmark_momentum_today(data_dir, index_quotes)
    if bench is None or bench.is_empty():
        return df.with_columns([
            pl.lit(None, dtype=pl.Float64).alias(c) for c in dev_cols if c not in df.columns
        ])
    exprs = [
        (pl.col(f"momentum_{n}d") - pl.col(f"bench_mom{n}d")).alias(f"deviate_{n}d")
        if f"momentum_{n}d" in df.columns
        else pl.lit(None, dtype=pl.Float64).alias(f"deviate_{n}d")
        for n in DEVIATION_WINDOWS
    ]
    return (
        df.with_columns(_bench_key_expr().alias("_bench_ex"))
        .join(bench, left_on="_bench_ex", right_on="bench_key", how="left")
        .with_columns(exprs)
        .drop(["_bench_ex", *[f"bench_mom{n}d" for n in DEVIATION_WINDOWS]])
    )


# ================================================================
# 全量重建流式暂存 + 自适应批次 (#208/#174)
#
# 旧全量模式把所有批次结果累积在内存 date_buffers 直到统一写盘:
# 延长历史后 (5年 × 5500 只 ≈ 800 万行) 「全表驻留 + 单批宽表」双双
# 超出小内存机器上限, 重建必然 OOM。现改为:
#   - 每批结果立即写暂存文件 (enriched 树外的隐藏目录 —— polars/duckdb
#     的 **/*.parquet glob 均会匹配点目录, 树内暂存会被业务读取扫到),
#     最后按日期分块流式合并、逐分区原子替换;
#   - 批次大小按单批目标行数自适应收缩 (指标/信号全部 over("symbol")
#     分组, symbol 级分批不改变计算结果, 只约束单批宽表峰值)。
# 任一时刻峰值内存 = 单批计算 + 单个日期块合并, 与总历史长度无关。
# ================================================================

_STAGING_ROOT = Path(".staging") / "enriched_rebuild"
_STALE_STAGING_MAX_AGE_S = 24 * 3600
_RAM_LARGE_BYTES = 8 * 1024 ** 3      # ≥8GB 视为内存充裕, 批次保持用户设置
_BATCH_TARGET_ROWS = 150_000          # 小内存单批目标行数 (宽表 ~60-80MB)
_BATCH_MIN_SYMBOLS = 50
_MERGE_DATE_CHUNKS = 15               # 最终合并按日期切 15 块流式执行


def _total_ram_bytes() -> int | None:
    try:
        from app.services.memory_budget import memory_budget
        return memory_budget().total_bytes
    except Exception:
        return None


def _adaptive_sym_batch(default_batch: int, rows_per_symbol: int) -> int:
    """小内存机器按单批目标行数收缩批次; 大内存机器保持原值 (#208)。"""
    if (_total_ram_bytes() or 0) >= _RAM_LARGE_BYTES:
        return default_batch
    return max(
        _BATCH_MIN_SYMBOLS,
        min(default_batch, _BATCH_TARGET_ROWS // max(rows_per_symbol, 1)),
    )


def _sweep_stale_staging(data_dir: Path) -> None:
    """清理崩溃/取消运行残留的暂存目录 (按 mtime 判定, 不碰活跃目录)。"""
    root = data_dir / _STAGING_ROOT
    if not root.exists():
        return
    cutoff = time.time() - _STALE_STAGING_MAX_AGE_S
    for run_dir in root.iterdir():
        try:
            if run_dir.is_dir() and run_dir.stat().st_mtime < cutoff:
                shutil.rmtree(run_dir, ignore_errors=True)
        except OSError:
            pass


def compute_enriched_history_window(
    df_hist: pl.DataFrame,
    data_dir: Path,
    instruments: pl.DataFrame | None = None,
    historical_shares: pl.DataFrame | None = None,
    sym_batch: int | None = None,
    *,
    include_instrument_metadata: bool = False,
) -> pl.DataFrame:
    """按 symbol 分批执行历史窗口计算: 指标 → 偏离列 → 信号 → 涨跌停。

    分批约束计算中间表, 最终完整历史仍常驻内存。排序和可选元数据关联
    均在单批完成, 避免合并后再复制整张宽表。
    sym_batch 显式传入时跳过自适应 (测试用)。
    """
    if df_hist.is_empty() or "symbol" not in df_hist.columns:
        return df_hist
    symbols = df_hist["symbol"].unique().sort().to_list()
    if sym_batch is None:
        rows_per_sym = max(1, df_hist.height // max(len(symbols), 1))
        sym_batch = _adaptive_sym_batch(2000, rows_per_sym)
    parts: list[pl.DataFrame] = []
    for bs in range(0, len(symbols), sym_batch):
        batch = symbols[bs:bs + sym_batch]
        part = df_hist.filter(pl.col("symbol").is_in(batch)).sort(["symbol", "date"])
        part = compute_indicators(part)
        part = attach_deviation_columns(part, data_dir)
        part = compute_signals(part)
        if instruments is not None and not instruments.is_empty():
            inst_batch = instruments.filter(pl.col("symbol").is_in(batch))
            shares_batch = (
                historical_shares.filter(pl.col("symbol").is_in(batch))
                if historical_shares is not None and not historical_shares.is_empty()
                else historical_shares
            )
            part = compute_limit_signals(part, inst_batch, historical_shares=shares_batch)
            if include_instrument_metadata:
                inst_cols = [c for c in ("name", "total_shares", "float_shares")
                             if c in inst_batch.columns and c not in part.columns]
                if inst_cols:
                    part = part.join(
                        inst_batch.select("symbol", *inst_cols).unique(subset=["symbol"]),
                        on="symbol", how="left",
                    )
        # 连续、互不重叠的已排序 symbol 批次, 拼接后天然有序。
        parts.append(part.sort(["symbol", "date"]))
    return parts[0] if len(parts) == 1 else pl.concat(parts, how="diagonal_relaxed", rechunk=False)


def _compute_storage_batches(
    raw: pl.DataFrame,
    *,
    factors: pl.DataFrame,
    instruments: pl.DataFrame,
    historical_shares: pl.DataFrame,
) -> pl.DataFrame:
    """保留完整标的历史输入, 单批计算宽表后仅累积落盘窄表。"""
    from app.services import preferences

    if raw.is_empty():
        return _select_storage_cols(raw)
    symbols = raw["symbol"].unique().sort().to_list()
    rows_per_sym = max(1, -(-raw.height // len(symbols)))
    batch_size = _adaptive_sym_batch(preferences.get_enriched_batch_size(), rows_per_sym)
    parts = []
    for start in range(0, len(symbols), batch_size):
        batch = symbols[start:start + batch_size]
        part = compute_enriched(
            raw.filter(pl.col("symbol").is_in(batch)),
            factors=factors.filter(pl.col("symbol").is_in(batch)) if not factors.is_empty() else factors,
            instruments=(instruments.filter(pl.col("symbol").is_in(batch))
                         if not instruments.is_empty() else instruments),
            historical_shares=(historical_shares.filter(pl.col("symbol").is_in(batch))
                               if not historical_shares.is_empty() else historical_shares),
        )
        # 下一批开始前释放宽表; 分区发布仍在所有计算批次成功之后。
        if not part.is_empty():
            parts.append(_select_storage_cols(part))
        del part
    if not parts:
        return _select_storage_cols(raw.head(0))
    return pl.concat(parts, how="diagonal_relaxed", rechunk=False)


def recompute_daily_symbols(
    repo, asset_type: str, *, start: date, symbols: list[str] | None,
    on_batch_done: Callable[[int, int], None] | None = None, preserve_missing: bool = False,
) -> int:
    """修补后按股票重算: 输入使用完整本地原始历史, 只发布 start 起的受影响行。

    复用正式的复权、历史股本、停牌及连板计算, 不用已有 enriched 作原始价格前缀。
    均线/MACD 等宽指标由现有读取链按新版本重新计算。
    """
    from app.repository import daily_dirname, enriched_dirname
    from app.services import daily_health, data_integrity, preferences

    root = Path(repo.store.data_dir)
    files = repo.daily_repair_files(asset_type)
    if not files:
        raise ValueError("没有可用于重算的原始日K")

    def register_defects(issues):
        if not issues:
            return
        daily_health.record_issues(root, issues)
        first = issues[0]
        codes = "、".join(first.symbols[:5]) or "无法定位具体标的"
        raise data_integrity.HistoricalDataError(
            f"{daily_health.ASSET_LABELS[asset_type]}在 {first.day} 的原始历史日K仍异常"
            f"（{codes}：{first.reason}），未发布指标。"
            "已登记待处理项，请到 数据→自检/修补 处理后重试", issues,
        )

    def collect_history(scan: pl.LazyFrame) -> pl.DataFrame:
        try:
            return scan.collect(engine="streaming")
        except (OSError, pl.exceptions.PolarsError):
            register_defects(data_integrity.inspect_unreadable_history(root, daily_dirname(asset_type), files))
            raise

    raw_scan = scan_daily_parquet(files, glob=False, cast_options=pl.ScanCastOptions(integer_cast="allow-float"))
    selected = sorted(set(symbols)) if symbols is not None else collect_history(raw_scan.select("symbol").unique())["symbol"].to_list()
    if not selected:
        raise ValueError("没有可用于重算的股票")
    if asset_type == "etf":
        from app.services import etf_adjustment

        factors = etf_adjustment.load_factors(root)
    else:
        factors = _load_factors(root / "adj_factor" / "all.parquet") if asset_type != "index" else pl.DataFrame()
    instruments = repo.get_instruments_asset("stock") if asset_type == "stock" else pl.DataFrame()
    shares = load_share_history(root) if asset_type == "stock" else pl.DataFrame()
    batch_size = max(1, min(preferences.get_enriched_batch_size(), 200))
    publication = EnrichedPublication(root, asset_type, recover=True,
                                     claim_wait_s=_PUBLICATION_CLAIM_WAIT_S, purpose="daily_repair")
    written = 0
    total = (len(selected) + batch_size - 1) // batch_size
    try:
        for offset in range(0, len(selected), batch_size):
            batch = selected[offset:offset + batch_size]
            raw = collect_history(raw_scan.filter(pl.col("symbol").is_in(batch)).sort(["symbol", "date"]))
            bad = data_integrity.invalid_daily_rows(raw)
            if not bad.is_empty():
                register_defects(data_integrity.inspect_invalid_history(root, daily_dirname(asset_type), files, bad))
                raise ValueError("原始日K未通过校验或在检查期间发生变化，请重新自检或完成当日日K同步后重试，未发布指标")
            enriched = compute_enriched(
                raw,
                factors=factors.filter(pl.col("symbol").is_in(batch)) if not factors.is_empty() else factors,
                instruments=instruments.filter(pl.col("symbol").is_in(batch)) if not instruments.is_empty() else instruments,
                historical_shares=shares.filter(pl.col("symbol").is_in(batch)) if not shares.is_empty() else shares,
            )
            output = _select_storage_cols(enriched.filter(pl.col("date") >= start))
            if asset_type == "etf":
                output = etf_adjustment.retain_adjusted_prices(root, output, factors)
            written += repo.replace_enriched_rows(
                asset_type, output, start=start, symbols=batch, publication=publication, preserve_missing=preserve_missing,
            )
            publication.heartbeat()
            if on_batch_done:
                on_batch_done(offset // batch_size + 1, total)
        publication.commit()
    except BaseException:
        publication.abandon()
        raise
    table = enriched_dirname(asset_type)
    if not repo.refresh_view("kline_enriched" if asset_type == "stock" else table, parquet_glob(root / table)):
        raise RuntimeError(f"{daily_health.ASSET_LABELS[asset_type]}指标视图刷新失败，请检查数据目录后继续重算")
    repo.invalidate_enriched_asset(asset_type)
    return written


def run_pipeline(data_dir: Path | None = None,
                 symbols: list[str] | None = None,
                 new_dates_only: bool = False,
                 on_batch_done: Callable[[int, int], None] | None = None) -> int:
    """运行盘后管道; 异常中断时释放尚未写入的发布认领。

    真正实现见 _run_pipeline_impl。包装层单独存在, 是为了保证任何异常都
    能结束发布会话: 计算/校验阶段失败时磁盘没有新数据, abandon 直接把标记
    恢复 ready; 已写入部分分区时保持 fail-closed, 由心跳超时后的读取方接管。
    没有这层收尾时, 一次异常就会把 publishing 标记永久留在磁盘上, 之后所有
    读写持续失败, 且停止实时行情 (运行期唯一频繁的写入方) 也无法自愈。
    """
    d = Path(data_dir or settings.data_dir)
    publication = EnrichedPublication(
        d, "stock", recover=True, claim_wait_s=_PUBLICATION_CLAIM_WAIT_S,
    )
    try:
        return _run_pipeline_impl(
            data_dir=data_dir,
            symbols=symbols,
            new_dates_only=new_dates_only,
            on_batch_done=on_batch_done,
            publication=publication,
        )
    except BaseException:
        publication.abandon()
        raise


def _run_pipeline_impl(data_dir: Path | None = None,
                       symbols: list[str] | None = None,
                       new_dates_only: bool = False,
                       on_batch_done: Callable[[int, int], None] | None = None,
                       *,
                       publication: EnrichedPublication) -> int:
    """运行盘后管道:读 kline_daily + adj_factor → 前复权 + 计算存储列 → 写 enriched。

    enriched 表仅存储 18 列基础行情窄表 (OHLCV + raw_close/high/low + turnover_rate + 连板数 + 分红因子)。

    模式:
      - 全量 (symbols=None, new_dates_only=False):
          读全部 kline_daily, 全部重写 enriched 分区。
          用于首次同步、往前扩展历史。
      - 向后增量 (new_dates_only=True):
          只读 enriched 中尚不存在的日期分区对应的 daily 数据,
          为所有标的生成新的 enriched 分区;
          若同时传 symbols, 还会对这些个股的全部已有日期做重算
          (因为除权因子链变了,历史数据的复权比例也要更新)。
      - 除权因子增量 (symbols 指定, new_dates_only=False):
          只对指定 symbol 做局部重算并合并回已有 enriched。
          用于无新日K数据、仅除权因子变更的场景。
    返回写入的行数。
    """
    import time as _t
    t0 = _t.perf_counter()

    d = Path(data_dir or settings.data_dir)
    if enriched_publication_incomplete(d, "stock"):
        logger.warning("检测到未完成的 enriched 发布,改为全量重建")
        symbols = None
        new_dates_only = False
    daily_dir = d / "kline_daily"
    enriched_base = d / "kline_daily_enriched"
    factor_path = d / "adj_factor" / "all.parquet"
    inst_glob = parquet_glob(d / "instruments")

    if not daily_dir.exists() or not any(daily_dir.rglob("*.parquet")):
        logger.info("无日K数据, 跳过管道")
        return 0

    daily_glob = parquet_glob(daily_dir)
    _cast = pl.ScanCastOptions(integer_cast="allow-float")
    written = 0

    # 加载 instruments (涨跌停+换手率需要)
    instruments = pl.DataFrame()
    try:
        instruments = scan_parquet_compat(inst_glob, cast_options=_cast).collect()
    except Exception as e:  # noqa: BLE001
        logger.warning("instruments 读取失败: %s", e)
    historical_shares = load_share_history(d)

    if new_dates_only:
        # ── 向后增量模式 ──
        # 1. 找出 daily 有但 enriched 还没有的日期
        enriched_dates = set()
        if enriched_base.exists():
            enriched_dates = {p.stem.split("=")[1] for p in enriched_base.glob("date=*")}

        # 读新增日期的 daily 数据 (所有标的)
        new_date_dirs = sorted(
            p for p in daily_dir.glob("date=*")
            if p.stem.split("=")[1] not in enriched_dates
        )
        if not new_date_dirs and not symbols:
            logger.info("增量模式: 无新日期, 无需重算")
            return 0

        # 加载复权因子 (全量,因为所有标的都可能需要)
        factors = _load_factors(factor_path)

        # 2. 为新日期计算 enriched (所有标的)
        if new_date_dirs:
            # 计算阶段可能持续数分钟且不写分区, 先续一次心跳再开始。
            publication.heartbeat()
            raw_new = scan_daily_parquet(parquet_glob(new_date_dirs[0], "*.parquet"), cast_options=_cast)
            for nd in new_date_dirs[1:]:
                raw_new = pl.concat([raw_new, scan_daily_parquet(parquet_glob(nd, "*.parquet"), cast_options=_cast)], how="diagonal_relaxed")
            raw_new = raw_new.sort(["symbol", "date"]).collect(streaming=True)

            # 增量模式: 只算新日期, 但指标需要历史窗口
            # 读已有 enriched 最近 60 天作为历史前缀
            sym_list = raw_new["symbol"].unique().to_list()
            hist_df = _load_recent_history(enriched_base, sym_list, days=60)

            # 合并历史 + 新数据
            if not hist_df.is_empty():
                # 只取基础行情列做历史前缀
                hist_cols = [c for c in ["symbol", "date", "open", "high", "low", "close",
                                         "volume", "amount", "raw_close", "raw_high", "raw_low"]
                             if c in hist_df.columns]
                raw_full = pl.concat([hist_df.select(hist_cols), raw_new], how="diagonal_relaxed")
            else:
                raw_full = raw_new

            enriched_new = _compute_storage_batches(
                raw_full,
                factors=factors,
                instruments=instruments,
                historical_shares=historical_shares,
            )

            # 只保留新日期的行
            new_date_set = set()
            for nd in new_date_dirs:
                ds = nd.stem.split("=")[1]
                new_date_set.add(ds)
            enriched_new = enriched_new.filter(
                pl.col("date").map_elements(lambda x: x.isoformat(), return_dtype=pl.Utf8).is_in(list(new_date_set))
            )

            t_new = _t.perf_counter()
            logger.info("增量计算: %d 个新日期, %d 行, 耗时 %.2fs",
                        len(new_date_dirs), enriched_new.height, t_new - t0)

            if not enriched_new.is_empty():
                for date_df in enriched_new.partition_by("date"):
                    dt = date_df["date"][0]
                    ds = dt.isoformat() if hasattr(dt, "isoformat") else str(dt)
                    out = enriched_base / f"date={ds}" / "part.parquet"
                    out.parent.mkdir(parents=True, exist_ok=True)
                    date_df = _select_storage_cols(date_df).sort(["symbol"])
                    publication.write_parquet(date_df, out)
                    written += date_df.height
                t_write_new = _t.perf_counter()
                logger.info("增量写入: %.2fs, %d 行", t_write_new - t_new, written)
            del raw_new, hist_df, raw_full, enriched_new

        # 3. 受除权因子影响的个股: 重算全部已有日期 (累积因子链变了)
        if symbols:
            sym_set = set(symbols)
            raw_sym = scan_daily_parquet(daily_glob, cast_options=_cast).sort(["symbol", "date"])
            raw_sym = raw_sym.filter(pl.col("symbol").is_in(list(sym_set)))
            raw_sym = raw_sym.collect(streaming=True)
            if not raw_sym.is_empty():
                factors_sym = factors.filter(pl.col("symbol").is_in(list(sym_set))) if not factors.is_empty() else factors
                inst_sym = instruments.filter(pl.col("symbol").is_in(list(sym_set))) if not instruments.is_empty() else instruments
                shares_sym = historical_shares.filter(pl.col("symbol").is_in(list(sym_set))) if not historical_shares.is_empty() else historical_shares
                enriched_sym = _compute_storage_batches(
                    raw_sym,
                    factors=factors_sym,
                    instruments=inst_sym,
                    historical_shares=shares_sym,
                )
                for date_df in enriched_sym.partition_by("date"):
                    dt = date_df["date"][0]
                    ds = dt.isoformat() if hasattr(dt, "isoformat") else str(dt)
                    out = enriched_base / f"date={ds}" / "part.parquet"
                    out.parent.mkdir(parents=True, exist_ok=True)
                    date_df_storage = _select_storage_cols(date_df)
                    if out.exists():
                        existing = pl.read_parquet(out, glob=False)
                        existing = existing.filter(~pl.col("symbol").is_in(list(sym_set)))
                        date_df_storage = pl.concat([existing, date_df_storage], how="diagonal_relaxed")
                    date_df_storage = date_df_storage.sort(["symbol"])
                    publication.write_parquet(date_df_storage, out)
                    written += date_df.height
                logger.info("除权重算: %d 只, 共写入 %d 行", len(sym_set), written)
        publication.commit()
        t_done = _t.perf_counter()
        logger.info("增量管道完成: %.2fs, %d 行", t_done - t0, written)
        return written

    # ── 全量 或 除权因子增量 模式 ──
    mode = f"incremental ({len(symbols)} symbols)" if symbols else "full"
    base = d / "kline_daily_enriched"

    # 加载复权因子 (全量加载一次,每批复用)
    factors = _load_factors(factor_path)

    # 局部模式: 过滤 instruments
    inst_use = instruments

    import gc

    # ── 按 symbol 分批处理: 指标全部 over("symbol") 分组, 分批不改变结果 ──
    # 文件列表只收集一次, 批间复用 (避免每批重新展开 glob)
    daily_files = sorted(str(p) for p in daily_dir.rglob("*.parquet"))
    lf_all = scan_daily_parquet(daily_files, glob=False, cast_options=_cast)
    if symbols:
        sym_set = set(symbols)
        lf_all = lf_all.filter(pl.col("symbol").is_in(list(sym_set)))

    all_symbols = (
        lf_all.select("symbol").unique().sort("symbol")
        .collect(streaming=True)["symbol"].to_list()
    )
    if not all_symbols:
        logger.info("无日K数据, 跳过管道")
        return 0

    total_syms = len(all_symbols)

    if not factors.is_empty() and symbols:
        factors = factors.filter(pl.col("symbol").is_in(list(sym_set)))
    if not factors.is_empty():
        logger.info("读取复权因子: %d 行", factors.height)
    if not instruments.is_empty() and symbols:
        inst_use = instruments.filter(pl.col("symbol").is_in(list(sym_set)))

    from app.services import preferences as prefs_mod
    # 自适应批次 (#208): 单批体积按目标行数恒定, 与总历史长度解耦;
    # 小内存机器自动收缩, 大内存机器保持用户设置
    total_rows = lf_all.select(pl.len()).collect(streaming=True).item()
    rows_per_sym = max(1, -(-int(total_rows) // total_syms))
    SYM_BATCH = _adaptive_sym_batch(prefs_mod.get_enriched_batch_size(), rows_per_sym)
    total_batches = (total_syms + SYM_BATCH - 1) // SYM_BATCH
    logger.info("全量计算: %d 只标的 (%d 行, ~%d 行/只), symbol 分批 %d 只/批, %d 批 [%s]",
                total_syms, total_rows, rows_per_sym, SYM_BATCH, total_batches, mode)

    # 全量模式: 流式暂存发布 (#208) —— 每批落盘暂存文件, 不再内存累积;
    # 暂存目录在 enriched 树外, 不会被任何 **/*.parquet 业务 glob 扫到
    staging_dir: Path | None = None
    staging_files: list[str] = []
    if not symbols:
        _sweep_stale_staging(d)
        staging_dir = d / _STAGING_ROOT / uuid.uuid4().hex
        staging_dir.mkdir(parents=True, exist_ok=True)

    try:
        for batch_start in range(0, total_syms, SYM_BATCH):
            batch_end = min(batch_start + SYM_BATCH, total_syms)
            batch_syms = all_symbols[batch_start:batch_end]

            # 只读取本批 symbol 的数据
            lf_batch = scan_daily_parquet(daily_files, glob=False, cast_options=_cast)
            lf_batch = lf_batch.filter(pl.col("symbol").is_in(batch_syms))
            raw = lf_batch.sort(["symbol", "date"]).collect(streaming=True)

            if raw.is_empty():
                continue

            # 本批的 factors / instruments
            batch_factors = (
                factors.filter(pl.col("symbol").is_in(batch_syms))
                if not factors.is_empty() else factors
            )
            batch_inst = (
                inst_use.filter(pl.col("symbol").is_in(batch_syms))
                if not inst_use.is_empty() else inst_use
            )
            batch_shares = (
                historical_shares.filter(pl.col("symbol").is_in(batch_syms))
                if not historical_shares.is_empty() else historical_shares
            )

            # 计算
            enriched = compute_enriched(
                raw,
                factors=batch_factors,
                instruments=batch_inst,
                historical_shares=batch_shares,
            )

            if not enriched.is_empty():
                if symbols:
                    # 局部模式: 直接按日期合并写入
                    for date_df in _select_storage_cols(enriched).partition_by("date"):
                        dt = date_df["date"][0]
                        ds = dt.isoformat() if hasattr(dt, "isoformat") else str(dt)
                        out = base / f"date={ds}" / "part.parquet"
                        out.parent.mkdir(parents=True, exist_ok=True)
                        date_df_storage = _select_storage_cols(date_df)
                        if out.exists():
                            existing = pl.read_parquet(out, glob=False)
                            existing = existing.filter(~pl.col("symbol").is_in(batch_syms))
                            date_df_storage = pl.concat([existing, date_df_storage], how="diagonal_relaxed")
                        date_df_storage = date_df_storage.sort(["symbol"])
                        publication.write_parquet(date_df_storage, out)
                        written += date_df_storage.height
                else:
                    # 全量模式: 写单批暂存文件 (按 date,symbol 排序 →
                    # 合并期 parquet 行组统计可按日期裁剪), 随即释放本批内存
                    out = staging_dir / f"batch-{batch_start // SYM_BATCH:04d}.parquet"
                    _select_storage_cols(enriched).sort(["date", "symbol"]).write_parquet(out)
                    staging_files.append(str(out))
                    written += enriched.height

            del raw, enriched, batch_factors, batch_inst, batch_shares
            gc.collect()

            logger.info("symbol 批次 %d/%d (%s ~ %s), 已处理 %d 行",
                         batch_start // SYM_BATCH + 1,
                         total_batches,
                         batch_syms[0], batch_syms[-1], written)

            # 通知进度
            if on_batch_done:
                on_batch_done(batch_start // SYM_BATCH + 1, total_batches)

            # 续期发布心跳: 计算阶段可能长时间不写分区, 不续期会被别的进程
            # 判为心跳超时并接管, 导致两个写入方同时改 enriched。
            publication.heartbeat()

        # 全量模式: 日期覆盖校验 → 按日期分块流式合并 → 逐分区原子替换
        if not symbols and staging_files:
            daily_dates = {
                p.name.removeprefix("date=")
                for p in daily_dir.glob("date=*")
                if p.is_dir()
            }
            existing_dates = {
                p.name.removeprefix("date=")
                for p in base.glob("date=*")
                if p.is_dir()
            }
            unique_dates = sorted(
                scan_enriched_parquet(staging_files, glob=False).select("date").unique()
                .collect()["date"].to_list()
            )
            rebuilt_dates = {
                ds.isoformat() if hasattr(ds, "isoformat") else str(ds)
                for ds in unique_dates
            }
            # 孤儿分区 = enriched 有而日K已无 (清空日K重拉/手动删目录等历史操作残留):
            # 重建以日K为源, 永远不可能覆盖它们; 若仍按「必须覆盖全部分区」校验,
            # 「发布被中断 → 强制全量重建」会与孤儿分区互相锁死, 同步永久失败。
            # 合并落盘只重写重建范围内的分区、不删旧目录, 孤儿保留原地 — 告警放行,
            # 覆盖校验只针对日K中仍存在的日期 (防重建读漏日K的真实保护场景不变)。
            orphan_dates = existing_dates - daily_dates
            if orphan_dates:
                sample = ", ".join(sorted(orphan_dates)[:5])
                logger.warning(
                    "enriched 存在 %d 个日K已不存在的孤儿分区(保留不动): %s",
                    len(orphan_dates), sample,
                )
            missing_dates = (existing_dates & daily_dates) - rebuilt_dates
            if missing_dates:
                sample = ", ".join(sorted(missing_dates)[:5])
                raise RuntimeError(f"全量重建结果缺少已有日期分区,拒绝覆盖: {sample}")

            base.mkdir(parents=True, exist_ok=True)

            chunk = max(1, -(-len(unique_dates) // _MERGE_DATE_CHUNKS))
            for ci in range(0, len(unique_dates), chunk):
                lo = unique_dates[ci]
                hi = unique_dates[min(ci + chunk, len(unique_dates)) - 1]
                block = (
                    scan_enriched_parquet(staging_files, glob=False)
                    .filter((pl.col("date") >= lo) & (pl.col("date") <= hi))
                    .sort(["date", "symbol"])
                    .collect(streaming=True)
                )
                for date_df in block.partition_by("date"):
                    ds = date_df["date"][0]
                    ds_str = ds.isoformat() if hasattr(ds, "isoformat") else str(ds)
                    out = base / f"date={ds_str}" / "part.parquet"
                    out.parent.mkdir(parents=True, exist_ok=True)
                    publication.write_parquet(date_df.sort(["symbol"]), out)
            gc.collect()
            logger.info("全量暂存合并完成: %d 个日期分区", len(unique_dates))
    finally:
        # 无论成功/失败/取消都清掉本次暂存 (历史残留由 _sweep_stale_staging 兜底)
        if staging_dir is not None:
            shutil.rmtree(staging_dir, ignore_errors=True)

    publication.commit()
    t_done = _t.perf_counter()
    adj_label = "含复权" if not factors.is_empty() else "无复权"
    logger.info("enriched 完成 [%s]: %.2fs, 共 %d 行, %s",
                mode, t_done - t0, written, adj_label)
    return written


def _load_factors(factor_path: Path) -> pl.DataFrame:
    """加载复权因子文件。"""
    if not factor_path.exists():
        return pl.DataFrame()
    try:
        return pl.read_parquet(factor_path, glob=False)
    except Exception as e:  # noqa: BLE001
        logger.warning("复权因子读取失败: %s", e)
        return pl.DataFrame()


def _load_recent_history(enriched_base: Path, symbols: list[str], days: int) -> pl.DataFrame:
    """从已有 enriched parquet 加载最近 N 天的历史数据(用于增量模式的指标计算窗口)。

    只读基础行情列, 作为指标计算的历史前缀。
    """
    from datetime import date, timedelta
    cutoff = date.today() - timedelta(days=days + 30)  # 多读 30 天余量

    cast_options = pl.ScanCastOptions(integer_cast="allow-float")
    try:
        lf = (
            scan_enriched_parquet(
                parquet_glob(enriched_base),
                cast_options=cast_options,
            )
            .filter(
                (pl.col("symbol").is_in(symbols))
                & (pl.col("date") >= cutoff)
            )
            .sort(["symbol", "date"])
        )
        hist_cols = [c for c in ["symbol", "date", "open", "high", "low", "close",
                                 "volume", "amount", "raw_close", "raw_high", "raw_low"]
                    if c in lf.schema]
        return lf.select(hist_cols).collect()
    except Exception as e:  # noqa: BLE001
        logger.warning("历史数据加载失败: %s", e)
        return pl.DataFrame()


def compute_enriched_single(daily_for_symbol: pl.DataFrame) -> pl.DataFrame:
    """单股版本 — Free 用户用,拉下来单股 K 后即时计算全部指标+信号返回给前端。"""
    if daily_for_symbol.is_empty():
        return daily_for_symbol

    # 过滤停牌
    daily_for_symbol = filter_halt_days(daily_for_symbol)
    if daily_for_symbol.is_empty():
        return daily_for_symbol

    # 保留 raw_close 用于涨停判断
    daily_for_symbol = daily_for_symbol.with_columns(pl.col("close").alias("raw_close"))

    # 即时计算全套指标 + 信号 (无复权因子, 无 instruments)
    return compute_all(daily_for_symbol)


# ================================================================
# 盘中增量计算: 只算今天 5500 行 (不复算历史)
# ================================================================

def compute_enriched_today(
    live_agg: pl.DataFrame,
    prev_enriched: pl.DataFrame,
    today_ohlcv: pl.DataFrame,
    instruments: pl.DataFrame | None = None,
    elapsed_minutes: float | None = None,
) -> pl.DataFrame:
    """用昨天的递推状态 + 今天的 OHLCV 增量计算今天的 enriched 数据。

    只处理 ~5500 行, 耗时 ~10-50ms (替代全量 compute_enriched 的 1.5-2s)。

    参数:
        live_agg:       repo.get_live_agg() — 包含所有递推状态 + 窗口聚合
        prev_enriched:  repo.get_enriched_latest() — 昨天的完整 enriched (用于信号交叉判断)
        today_ohlcv:    今天的 OHLCV (symbol, date, open, high, low, close, volume, amount)
        instruments:    维表 (涨跌停/换手率需要)
        elapsed_minutes: 当日已交易分钟数(用于标准量比的时间折算)。
            None 或 0 表示不折算(盘后或时间不可用, 此时 volume 已是全天量)。

    返回:
        今天的 enriched DataFrame (~5500 行, 64 列)
    """
    if today_ohlcv.is_empty() or live_agg.is_empty():
        return pl.DataFrame()

    alpha = _ema_alpha

    # ---- JOIN: 今天的 OHLCV + 各股票最后一个有效交易日的递推状态 ----
    # 当日行情是主表, 复牌或新上市股票不能因为没有历史状态而被静默删除。
    live_state = live_agg.with_columns(pl.lit(True).alias("_has_history_state"))
    df = today_ohlcv.join(live_state, on="symbol", how="left")
    has_history_state = pl.col("_has_history_state").fill_null(False)

    # ---- 前复权: 保存原始价 → 调整 OHLCV ----
    df = df.with_columns([
        pl.col("close").alias("raw_close"),
        pl.col("high").alias("raw_high"),
        pl.col("low").alias("raw_low"),
    ])
    af = pl.lit(1.0)
    if "_adj_factor" in df.columns:
        af = pl.col("_adj_factor").fill_null(1.0)
        df = df.with_columns([
            (pl.col("open") * af).alias("open"),
            (pl.col("high") * af).alias("high"),
            (pl.col("low") * af).alias("low"),
            (pl.col("close") * af).alias("close"),
        ])

    # ---- volume 统一 Float64 ----
    df = df.with_columns(pl.col("volume").cast(pl.Float64))

    # ---- ex_rights: 盘中除权极罕见, 直接 false ----
    df = df.with_columns(pl.lit(False).alias("ex_rights"))

    # ---- 基础涨跌 ----
    # 同一批快照可能仅部分股票有参考价。历史收盘价已复权，只用于补算指标，
    # 不能代替行情源的原始参考价来推断当日涨跌停。
    def positive_price(column: str) -> pl.Expr:
        if column not in df.columns:
            return pl.lit(None, dtype=pl.Float64)
        price = pl.col(column).cast(pl.Float64, strict=False)
        return pl.when(price.is_finite() & (price > 0)).then(price)

    raw_prev = positive_price("prev_close")
    df = df.with_columns(
        raw_prev.alias("_prev_close_raw"),
        pl.coalesce(raw_prev * af, positive_price("close_right")).alias("prev_close"),
    )
    prev = pl.col("prev_close")
    close = positive_price("close")
    changes = []
    for field, computed in (
        ("change_pct", close / prev - 1),
        ("change_amount", close - prev),
        ("amplitude", pl.when(close.is_not_null()).then((pl.col("high") - pl.col("low")) / prev)),
    ):
        if field in df.columns:
            value = pl.col(field).cast(pl.Float64, strict=False)
            computed = pl.when(value.is_finite()).then(value).otherwise(computed)
        changes.append(computed.alias(field))
    df = df.with_columns(changes)

    # ---- EMA (递推) ----
    df = df.with_columns([
        (alpha(5)  * pl.col("close") + (1 - alpha(5))  * pl.col("ema5")).alias("ema5"),
        (alpha(10) * pl.col("close") + (1 - alpha(10)) * pl.col("ema10")).alias("ema10"),
        (alpha(20) * pl.col("close") + (1 - alpha(20)) * pl.col("ema20")).alias("ema20"),
        (alpha(30) * pl.col("close") + (1 - alpha(30)) * pl.col("ema30")).alias("ema30"),
        (alpha(60) * pl.col("close") + (1 - alpha(60)) * pl.col("ema60")).alias("ema60"),
    ])

    # ---- MACD (递推) ----
    ema12 = alpha(12) * pl.col("close") + (1 - alpha(12)) * pl.col("_ema12")
    ema26 = alpha(26) * pl.col("close") + (1 - alpha(26)) * pl.col("_ema26")
    dif = ema12 - ema26
    dea = alpha(9) * dif + (1 - alpha(9)) * pl.col("macd_dea")
    df = df.with_columns([
        dif.alias("macd_dif"),
        dea.alias("macd_dea"),
        ((dif - dea) * 2).alias("macd_hist"),
    ])

    # ---- MA (用部分和) ----
    df = df.with_columns([
        ((pl.col("_ma5_partial_sum") + pl.col("close")) / 5).alias("ma5"),
        ((pl.col("_ma10_partial_sum") + pl.col("close")) / 10).alias("ma10"),
        ((pl.col("_ma20_partial_sum") + pl.col("close")) / 20).alias("ma20"),
        ((pl.col("_ma30_partial_sum") + pl.col("close")) / 30).alias("ma30"),
        ((pl.col("_ma60_partial_sum") + pl.col("close")) / 60).alias("ma60"),
    ])

    # ---- Bollinger ----
    boll_sum = pl.col("_boll_partial_sum") + pl.col("close")
    boll_sq_sum = pl.col("_boll_partial_sq_sum") + pl.col("close") ** 2
    boll_ma = boll_sum / 20
    # 样本方差 (ddof=1), 与全量 rolling_std(20) / 回测矩阵 ddof=1 同口径
    boll_var = (boll_sq_sum - boll_sum ** 2 / 20) / 19
    boll_std = pl.when(boll_var > 0).then(boll_var.sqrt()).otherwise(0.0)
    df = df.with_columns([
        (boll_ma + 2 * boll_std).alias("boll_upper"),
        (boll_ma - 2 * boll_std).alias("boll_lower"),
    ])

    # ---- KDJ (递推) ----
    kdj_ln = pl.min_horizontal(pl.col("_kdj_8d_low"), pl.col("low"))
    kdj_hn = pl.max_horizontal(pl.col("_kdj_8d_high"), pl.col("high"))
    rsv = (pl.col("close") - kdj_ln) / (kdj_hn - kdj_ln).fill_null(1e-12) * 100
    k_today = rsv / 3 + pl.col("kdj_k") * 2 / 3
    d_today = k_today / 3 + pl.col("kdj_d") * 2 / 3
    df = df.with_columns([
        k_today.alias("kdj_k"),
        d_today.alias("kdj_d"),
        (3 * k_today - 2 * d_today).alias("kdj_j"),
    ])

    # ---- ATR (递推) ----
    tr = pl.max_horizontal(
        pl.col("high") - pl.col("low"),
        (pl.col("high") - pl.col("prev_close")).abs(),
        (pl.col("low") - pl.col("prev_close")).abs(),
    )
    df = df.with_columns(
        (tr / 14 + pl.col("atr_14") * 13 / 14).alias("atr_14"),
    )

    # ---- RSI (递推, n=6,14,24) ----
    delta = pl.col("close") - pl.col("prev_close")
    gain = pl.when(delta > 0).then(delta).otherwise(0.0)
    loss = pl.when(delta < 0).then(-delta).otherwise(0.0)
    for n in (6, 14, 24):
        a = 1.0 / n
        avg_gain = (1 - a) * pl.col(f"_rsi_avg_gain_{n}") + a * gain
        avg_loss = (1 - a) * pl.col(f"_rsi_avg_loss_{n}") + a * loss
        df = df.with_columns([
            avg_gain.alias(f"_rsi_avg_gain_{n}"),
            avg_loss.alias(f"_rsi_avg_loss_{n}"),
            (100 - 100 / (1 + avg_gain / pl.when(avg_loss == 0).then(1e-12).otherwise(avg_loss)))
            .alias(f"rsi_{n}"),
        ])

    # ---- 量比 ----
    # vol_ma5/vol_ma10 保留原语义(含当天的均量), 其他地方在用
    vol_ma5 = (pl.col("_vol_ma5_partial_sum") + pl.col("volume")) / 5
    vol_ma10 = (pl.col("_vol_ma10_partial_sum") + pl.col("volume")) / 10
    # 标准量比(同花顺/东财): 今日累计成交量 / (前5日均量 × 已交易分钟数/240)
    # _vol_ma5_prev_sum 是前5个交易日成交量之和(tail(5)), 不含当天
    # 盘中 volume 是部分量, 按 elapsed_minutes 折算到全天量级
    vol_ma5_prev = pl.col("_vol_ma5_prev_sum") / 5  # 前5日均量(不含当天)
    if elapsed_minutes and elapsed_minutes > 0:
        time_factor = 240.0 / elapsed_minutes  # 盘中折算: 部分量 → 全天量级
    else:
        time_factor = 1.0  # 盘后/无效时间: 不折算(此时 volume 已是全天量)
    df = df.with_columns([
        vol_ma5.alias("vol_ma5"),
        vol_ma10.alias("vol_ma10"),
        ((pl.col("volume") * time_factor) / vol_ma5_prev).alias("vol_ratio_5d"),
    ])

    # ---- 极值 60 日 (收盘价口径, 与全量 close.rolling_max/min(60) 一致) ----
    df = df.with_columns([
        pl.when(has_history_state)
          .then(pl.max_horizontal(pl.col("_high_59d"), pl.col("close")))
          .otherwise(None)
          .alias("high_60d"),
        pl.when(has_history_state)
          .then(pl.min_horizontal(pl.col("_low_59d"), pl.col("close")))
          .otherwise(None)
          .alias("low_60d"),
    ])

    # ---- 动量 (5d/10d/20d/30d/60d) ----
    df = df.with_columns([
        (pl.col("close") / pl.col("_close_5d_ago") - 1).alias("momentum_5d"),
        (pl.col("close") / pl.col("_close_10d_ago") - 1).alias("momentum_10d"),
        (pl.col("close") / pl.col("_close_20d_ago") - 1).alias("momentum_20d"),
        (pl.col("close") / pl.col("_close_30d_ago") - 1).alias("momentum_30d"),
        (pl.col("close") / pl.col("_close_60d_ago") - 1).alias("momentum_60d"),
    ])

    # ---- 动量 3d (异动偏离 deviate_3d 用; 旧 live_agg 未带该状态时跳过, 偏离列自然置 null) ----
    if "_close_3d_ago" in df.columns:
        df = df.with_columns(
            (pl.col("close") / pl.col("_close_3d_ago") - 1).alias("momentum_3d")
        )

    # ---- 年化波动率 20d (递推) ----
    # 用 Welford 简化: sum + sum_sq of 19 historical returns + today's return
    today_ret = pl.col("close") / pl.col("prev_close") - 1
    total_sum = pl.col("_vol_19d_pct_sum").fill_null(0.0) + today_ret
    total_sq_sum = pl.col("_vol_19d_pct_sq_sum").fill_null(0.0) + today_ret ** 2
    # 样本方差 (ddof=1), 与全量 _daily_pct.rolling_std(20) / 回测矩阵 ddof=1 同口径
    vol_var = (total_sq_sum - total_sum ** 2 / 20) / 19
    df = df.with_columns(
        pl.when(has_history_state & (vol_var > 0))
          .then(vol_var.sqrt() * (252 ** 0.5))
          .otherwise(None)
          .alias("annual_vol_20d"),
    )

    # ---- 窗口不满置空 ----
    # live_agg 的部分和 / 极值 / N 日前收盘用 tail(N) 取, 历史 K 线不足 N 根 (次新股) 时
    # 取到的是残缺窗口; 全量 rolling_*(N) / shift(N) 窗口不满为空, 按窗口内实际根数同口径置空。
    min_history_bars = {
        "ma5": 4, "ma10": 9, "ma20": 19, "ma30": 29, "ma60": 59,
        "vol_ma5": 4, "vol_ma10": 9, "vol_ratio_5d": 5,
        "boll_upper": 19, "boll_lower": 19, "high_60d": 59, "low_60d": 59,
        "momentum_3d": 3, "momentum_5d": 5, "momentum_10d": 10,
        "momentum_20d": 20, "momentum_30d": 30, "momentum_60d": 60,
        "annual_vol_20d": 20,
    }
    if "_window_len" in df.columns:
        df = df.with_columns([
            pl.when(pl.col("_window_len") >= need).then(pl.col(column)).otherwise(None).alias(column)
            for column, need in min_history_bars.items()
            if column in df.columns
        ])

    # ---- 昨日指标值 join (交叉类自定义信号的前1日条件用) ----
    # 字段集由信号定义驱动 (prev_day_fields); 保留至自定义信号注入后再清理。
    prev_fields = _custom_prev_fields_today()
    if not prev_enriched.is_empty() and prev_fields:
        available = [f for f in sorted(prev_fields) if f in prev_enriched.columns]
        if available:
            sig_prev = prev_enriched.select(
                "symbol",
                *[pl.col(f).alias(f"_prev_{f}") for f in available],
            )
            df = df.join(sig_prev, on="symbol", how="left")

    # ---- 涨跌停判定价 + 换手率 + 连板 (信号布尔列由定义注入) ----
    if instruments is not None and not instruments.is_empty():
        df = _compute_limit_signals_today(df, instruments)
    else:
        # 无 instruments 时无法可靠算换手率与连板: 补显式空值列保持存储 schema 完整,
        # 绝不伪装为 0, 同时避免下游策略按列名引用直接 ColumnNotFoundError (#622)
        missing_storage: list[pl.Expr] = []
        if "turnover_rate" not in df.columns:
            missing_storage.append(pl.lit(None, dtype=pl.Float64).alias("turnover_rate"))
        if "consecutive_limit_ups" not in df.columns:
            missing_storage.append(pl.lit(None, dtype=pl.UInt32).alias("consecutive_limit_ups"))
        if "consecutive_limit_downs" not in df.columns:
            missing_storage.append(pl.lit(None, dtype=pl.UInt32).alias("consecutive_limit_downs"))
        if missing_storage:
            df = df.with_columns(missing_storage)

    # ---- 清理内部列 ----
    drop_cols = [
        "close_right", "high_right", "low_right", "_prev_close_raw",
        "_ma5_partial_sum", "_ma10_partial_sum", "_ma20_partial_sum",
        "_ma30_partial_sum", "_ma60_partial_sum",
        "_boll_partial_sum", "_boll_partial_sq_sum",
        "_high_59d", "_low_59d",
        "_close_5d_ago", "_close_10d_ago", "_close_20d_ago",
        "_close_30d_ago", "_close_60d_ago",
        "_vol_ma5_partial_sum", "_vol_ma10_partial_sum", "_vol_ma5_prev_sum",
        "_kdj_8d_low", "_kdj_8d_high",
        "_window_len",
        "_rsi_avg_gain_6", "_rsi_avg_loss_6",
        "_rsi_avg_gain_14", "_rsi_avg_loss_14",
        "_rsi_avg_gain_24", "_rsi_avg_loss_24",
        "_ema12", "_ema26",
        "_adj_factor",
        "_vol_19d_pct_sum", "_vol_19d_pct_sq_sum",
        "_prev_consec_up", "_prev_consec_down",
        "_has_history_state",
    ]
    df = df.drop([c for c in drop_cols if c in df.columns])

    # 扩展表数值列注入: 当日单日帧, 时序按当日分区对齐 + 快照最新值
    # (include_snapshot 仅此处为 True —— 单日帧不存在"回看历史"的未来函数问题)。
    # 帧缓存由 ext_factors 按分区/文件签名管理, 写入端变更自动失效。
    from app.factors import ext_factors
    df = ext_factors.attach_ext_columns(df, include_snapshot=True)

    # 自定义信号（日级实时路径注入; 偏移=1 条件读 _prev_ 昨日值列,
    # 增量热路径复用模块级缓存 _custom_signal_exprs_today, 失效由
    # invalidate_custom_signals 统一管理）。
    from app.strategy import custom_signals
    df = custom_signals.inject(df, _get_custom_signal_exprs_today())
    # 昨日值列使命完成 (连板递推状态 _prev_consec_* 已在上方 drop_cols 清理)
    df = df.drop([
        c for c in df.columns
        if c.startswith("_prev_") and c not in {"_prev_consec_up", "_prev_consec_down"}
    ])

    # 清理 NaN / Inf
    float_cols = [c for c in df.columns if df[c].dtype.is_float()]
    if float_cols:
        df = df.with_columns([
            pl.when(pl.col(c).is_nan() | pl.col(c).is_infinite())
              .then(None)
              .otherwise(pl.col(c))
              .alias(c)
            for c in float_cols
        ])

    return df


def _compute_limit_signals_today(df: pl.DataFrame, instruments: pl.DataFrame) -> pl.DataFrame:
    """盘中增量版的涨跌停/换手率/炸板/连板计算。"""
    inst_cols = ["symbol"]
    for c in ["float_shares", "limit_up", "limit_down", "listing_date"]:
        if c in instruments.columns:
            inst_cols.append(c)
    if "as_of" in instruments.columns:
        inst_cols.append(
            pl.col("as_of").cast(pl.Date, strict=False).alias("_instrument_as_of")
        )
    inst_subset = instruments.select(inst_cols).unique(subset=["symbol"])
    if "name" in instruments.columns:
        st_flag = (
            instruments
            .select(
                "symbol",
                polars_is_risk_warning_name(pl.col("name")).alias("_is_st"),
            )
            .unique(subset=["symbol"])
        )
        inst_subset = inst_subset.join(st_flag, on="symbol", how="left")

    inst_subset = _attach_no_limit_window(inst_subset)

    df = df.join(inst_subset, on="symbol", how="left", suffix="_inst")

    # 换手率: API 有则直接用, 缺失值或无列时从 float_shares 补算; 都不可用时补空列防缺列 (#622)
    if "float_shares" in df.columns and "volume" in df.columns:
        computed = (
            pl.when(pl.col("float_shares").is_finite() & (pl.col("float_shares") > 0))
              .then(pl.col("volume") * 10000.0 / pl.col("float_shares"))
              .otherwise(None)
        )
        if "turnover_rate" in df.columns:
            supplied = pl.col("turnover_rate").cast(pl.Float64, strict=False)
            df = df.with_columns(
                pl.when(supplied.is_finite()).then(supplied).otherwise(computed).alias("turnover_rate")
            )
        else:
            df = df.with_columns(computed.alias("turnover_rate"))
    elif "turnover_rate" not in df.columns:
        df = df.with_columns(pl.lit(None, dtype=pl.Float64).alias("turnover_rate"))

    # 涨跌停 (用 raw_close / raw_high 和前一日原始收盘价)
    # 历史复权因子无法证明当日的除权参考价。缺少行情参考价时，仅采用当日权威限价。
    reference = pl.col("_prev_close_raw") if "_prev_close_raw" in df.columns else pl.lit(None, dtype=pl.Float64)
    prev_raw = pl.when(reference.is_finite() & (reference > 0)).then(reference)
    is_risk_warning = pl.col("_is_st") if "_is_st" in df.columns else pl.lit(False)
    trade_date = pl.col("date") if "date" in df.columns else pl.lit(cn_today())
    limit_pct = polars_price_limit_pct(
        pl.col("symbol"),
        trade_date,
        is_risk_warning,
    ).alias("_limit_pct")

    limit_up_price = polars_limit_price(prev_raw, limit_pct, up=True, scale=polars_tick_scale())
    limit_down_price = polars_limit_price(prev_raw, limit_pct, up=False, scale=polars_tick_scale())

    # 生效涨跌停价: 维表日期与行情日期一致时优先使用交易所权威值;
    # 维表过期或价格缺失时回退自算理论价。旧版无 as_of 维表保持兼容。
    # 哨兵阈值 10000 用于识别 "新股无涨跌停限制" 的占位值 (实际涨停价不可能上万)。
    _SENTINEL = 10000.0
    authoritative_date = (
        pl.col("_instrument_as_of") == trade_date.cast(pl.Date, strict=False)
        if "_instrument_as_of" in df.columns
        else pl.lit(True)
    )
    has_authoritative_up = pl.lit(False)
    has_authoritative_down = pl.lit(False)
    no_price_limit = pl.lit(False)
    if "limit_up" in df.columns:
        has_authoritative_up = (
            authoritative_date
            & pl.col("limit_up").is_not_null()
            & (pl.col("limit_up") > 0)
            & (pl.col("limit_up") < _SENTINEL)
        )
        no_price_limit = (
            authoritative_date
            & pl.col("limit_up").is_not_null()
            & (pl.col("limit_up") >= _SENTINEL)
        )
        effective_limit_up = pl.when(
            has_authoritative_up
        ).then(pl.col("limit_up")).otherwise(limit_up_price)
    else:
        effective_limit_up = limit_up_price
    if "limit_down" in df.columns:
        has_authoritative_down = (
            authoritative_date
            & pl.col("limit_down").is_not_null()
            & (pl.col("limit_down") > 0)
            & (pl.col("limit_down") < _SENTINEL)
        )
        effective_limit_down = pl.when(
            has_authoritative_down
        ).then(pl.col("limit_down")).otherwise(limit_down_price)
    else:
        effective_limit_down = limit_down_price

    # listing_date 窗口兜底: 维表 as_of 过期/未命中时 (哨兵路径失效), 用上市日
    # + 保守日历边际近似判定无涨跌幅窗口。单日行情无历史序列, 不做序号门控;
    # 多标 1-2 天的后果 (漏一个涨停标记) 远轻于误判无涨跌幅日为涨停。
    if "_no_limit_until" in df.columns:
        window_no_limit = (
            (pl.col("_no_limit_days").fill_null(0) > 0)
            & (trade_date.cast(pl.Date, strict=False) <= pl.col("_no_limit_until"))
        )
        no_price_limit = no_price_limit | window_no_limit.fill_null(False)

    valid_prev_raw = prev_raw.is_not_null() & (prev_raw > 0)
    up_ok = valid_prev_raw | has_authoritative_up
    down_ok = valid_prev_raw | has_authoritative_down

    # 涨跌停判定价 (含半个报价单位容差): raw_close >= limit_up_price 即涨停。
    # 无涨跌幅限制日 / 昨收与权威价均缺失 → null; 引用它的自定义信号
    # (signal_limit_* 等) 由 compute_enriched_today 末尾按定义注入。
    df = df.with_columns([
        pl.when(no_price_limit | ~up_ok).then(None)
          .otherwise(effective_limit_up - 0.5 / polars_tick_scale())
          .alias("limit_up_price"),
        pl.when(no_price_limit | ~down_ok).then(None)
          .otherwise(effective_limit_down + 0.5 / polars_tick_scale())
          .alias("limit_down_price"),
    ])

    # 连板数: 同向 +1, 不同向归零 (内部用判定价直接判定, 不依赖信号列)
    # _prev_consec_up / _prev_consec_down 来自 live_agg (昨日 enriched)
    is_limit_up = (
        pl.when(pl.col("limit_up_price").is_null())
          .then(None)
          .when(pl.col("raw_close") > 0)
          .then(pl.col("raw_close") >= pl.col("limit_up_price"))
          .otherwise(None).cast(pl.Boolean)
    )
    is_limit_down = (
        pl.when(pl.col("limit_down_price").is_null())
          .then(None)
          .when(pl.col("raw_close") > 0)
          .then(pl.col("raw_close") <= pl.col("limit_down_price"))
          .otherwise(None).cast(pl.Boolean)
    )
    if "_prev_consec_up" not in df.columns:
        df = df.with_columns(pl.lit(0).cast(pl.UInt32).alias("_prev_consec_up"))
    if "_prev_consec_down" not in df.columns:
        df = df.with_columns(pl.lit(0).cast(pl.UInt32).alias("_prev_consec_down"))
    prev_up = pl.col("_prev_consec_up").fill_null(0).cast(pl.UInt32)
    prev_down = pl.col("_prev_consec_down").fill_null(0).cast(pl.UInt32)
    df = df.with_columns([
        pl.when(is_limit_up.fill_null(False))
          .then((prev_up + 1).cast(pl.UInt32))
          .otherwise(pl.lit(0).cast(pl.UInt32))
          .alias("consecutive_limit_ups"),
        pl.when(is_limit_down.fill_null(False))
          .then((prev_down + 1).cast(pl.UInt32))
          .otherwise(pl.lit(0).cast(pl.UInt32))
          .alias("consecutive_limit_downs"),
    ])

    # 清理
    cleanup = ["_limit_pct", "_is_st", "limit_up", "limit_down", "_instrument_as_of",
               "_no_limit_days", "_no_limit_until", "listing_date"]
    for c in df.columns:
        if c.endswith("_inst"):
            cleanup.append(c)
    for c in ["name", "float_shares"]:
        if c in df.columns:
            cleanup.append(c)
    df = df.drop([c for c in cleanup if c in df.columns])

    return df
