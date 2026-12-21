"""统一标签层: 前向收益 y 的唯一定义、稳定序列化与计算入口。

因子分析 (``factor.py``) 与因子挖掘 (``mining_runtime.py``) 共用同一口径:

- y = 未来 h 个交易日的收盘到收盘简单收益 (h ∈ {1, 3, 5});
- ``_forward_return_{h}d`` 始终是按全局交易日轴对齐的日频前瞻列;
- ``_next_return`` 在日频调仓时等于 ``_forward_return_{h}d``, 周/月频调仓时
  等于调仓日到下个调仓日的收盘收益;
- 标签只用收盘价, 不含基准扣减 (excess 见 ``LabelSpec`` 的 roadmap)。

全局交易日轴必须由调用方传入完整市场日历。停牌或缺行时目标日仍然按日历
前进, 不会把"下一条标的数据"当成下一交易日。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Literal

import polars as pl

# 与既有 `_forward_return_{h}d` 列兼容的日频前瞻视界, 也是挖掘允许的 y 持有期。
DAILY_FORWARD_HORIZONS = (1, 3, 5)

ReturnType = Literal["simple", "excess"]
Rebalance = Literal["daily", "weekly", "monthly"]

_REBALANCE_VALUES = ("daily", "weekly", "monthly")


@dataclass(frozen=True)
class LabelSpec:
    """一个 y 标签的完整定义, 供证据、run_card 与缓存键复用。

    ``return_type="excess"`` 时需要 ``benchmark`` (指数代码)。v1 只实现
    simple 收益; excess 字段先保留, 计算入口显式抛 ``NotImplementedError``。
    """

    horizon: int
    return_type: ReturnType = "simple"
    benchmark: str | None = None
    rebalance: Rebalance = "daily"

    def __post_init__(self) -> None:
        if self.horizon not in DAILY_FORWARD_HORIZONS:
            raise ValueError(
                f"horizon must be one of {DAILY_FORWARD_HORIZONS}, got {self.horizon!r}"
            )
        if self.return_type not in ("simple", "excess"):
            raise ValueError(f"unsupported return_type: {self.return_type!r}")
        if self.rebalance not in _REBALANCE_VALUES:
            raise ValueError(f"unsupported rebalance: {self.rebalance!r}")
        if self.return_type == "excess" and not self.benchmark:
            raise ValueError("benchmark is required when return_type is 'excess'")

    def canonical_key(self) -> str:
        """短且稳定的键, 用于 run 摘要、证据与缓存键。"""
        parts = [self.return_type, f"h{self.horizon}", self.rebalance]
        if self.return_type == "excess" and self.benchmark:
            parts.append(self.benchmark)
        return ":".join(parts)

    def definition(self) -> dict[str, object]:
        """JSON 安全的完整定义 (字段顺序固定)。"""
        return {
            "horizon": self.horizon,
            "return_type": self.return_type,
            "benchmark": self.benchmark,
            "rebalance": self.rebalance,
        }


def attach_labels(
    panel: pl.DataFrame,
    spec: LabelSpec,
    trading_dates: list[date] | None = None,
    *,
    start: date | None = None,
    end: date | None = None,
) -> pl.DataFrame:
    """在全局交易日轴上物化 ``_next_return`` 与 ``_forward_return_{h}d``。

    与历史内联实现逐位一致: 只在 ``[start, end]`` 内有有效收盘价的行上计算,
    已存在的标签列先删除再整体重算。``start`` / ``end`` 缺省时取 panel 自身的
    日期边界; 因子分析会显式传入配置区间, 因为 panel 可能含预热期数据。
    """
    if spec.return_type != "simple":
        # roadmap: 接入指数日线基准后, 用 benchmark 同期收盘收益做扣减。
        raise NotImplementedError(
            "excess 标签 (基准扣减) 尚未实现; 计划在接入指数日线基准后支持"
        )

    forward_columns = [f"_forward_return_{horizon}d" for horizon in DAILY_FORWARD_HORIZONS]
    prepared_columns = ["_next_return", *forward_columns]
    if all(column in panel.columns for column in prepared_columns):
        return panel
    existing_columns = [column for column in prepared_columns if column in panel.columns]
    if existing_columns:
        panel = panel.drop(existing_columns)

    if start is None or end is None:
        if panel.is_empty():
            return panel.with_columns(
                [pl.lit(None).cast(pl.Float64).alias(column) for column in forward_columns]
                + [pl.lit(None).cast(pl.Float64).alias("_next_return")]
            )
        date_column = panel["date"]
        start = start if start is not None else date_column.min()
        end = end if end is not None else date_column.max()

    base = (
        panel.filter((pl.col("date") >= start) & (pl.col("date") <= end))
        .filter(pl.col("close").is_not_null() & (pl.col("close") > 0))
        .select(["symbol", "date", "close"])
        .unique(subset=["symbol", "date"], keep="last")
        .sort(["symbol", "date"])
    )
    if base.is_empty():
        return panel.with_columns(
            [pl.lit(None).cast(pl.Float64).alias(column) for column in forward_columns]
            + [pl.lit(None).cast(pl.Float64).alias("_next_return")]
        )

    all_dates = sorted(
        value
        for value in (
            trading_dates if trading_dates is not None else base["date"].unique().to_list()
        )
        if start <= value <= end
    )
    date_dtype = base.schema["date"]
    for horizon, return_column in zip(
        DAILY_FORWARD_HORIZONS,
        forward_columns,
        strict=True,
    ):
        if len(all_dates) <= horizon:
            base = base.with_columns(pl.lit(None).cast(pl.Float64).alias(return_column))
            continue
        target_column = f"_target_date_{horizon}d"
        target_close_column = f"_target_close_{horizon}d"
        date_map = pl.DataFrame({
            "date": all_dates[:-horizon],
            target_column: all_dates[horizon:],
        }).with_columns(
            pl.col("date").cast(date_dtype),
            pl.col(target_column).cast(date_dtype),
        )
        price_lookup = base.select(
            "symbol",
            pl.col("date").alias(target_column),
            pl.col("close").alias(target_close_column),
        )
        base = (
            base.join(date_map, on="date", how="left")
            .join(price_lookup, on=["symbol", target_column], how="left")
            .with_columns(
                pl.when(pl.col(target_close_column).is_not_null())
                .then(pl.col(target_close_column) / pl.col("close") - 1.0)
                .otherwise(None)
                .cast(pl.Float64)
                .alias(return_column)
            )
            .drop([target_column, target_close_column])
        )

    if spec.rebalance == "daily":
        base = base.with_columns(
            pl.col(f"_forward_return_{spec.horizon}d").alias("_next_return")
        )
    else:
        base = calc_period_return(base, spec.rebalance)

    return panel.join(
        base.select(["symbol", "date", "_next_return", *forward_columns]),
        on=["symbol", "date"],
        how="left",
    )


def calc_period_return(panel: pl.DataFrame, rebalance: str) -> pl.DataFrame:
    """计算到下个调仓日的收益。

    weekly: 下个周调仓日 close / 今日 close - 1
    monthly: 下个月调仓日 close / 今日 close - 1
    只在调仓日标记行有效，其他行为 null。
    """
    all_dates = sorted(panel["date"].unique().to_list())
    if rebalance == "weekly":
        rebalance_dates = set()
        seen_weeks: set[tuple[int, int]] = set()
        for current_date in all_dates:
            normalized_date = (
                current_date
                if hasattr(current_date, "isocalendar")
                else date.fromisoformat(str(current_date)[:10])
            )
            iso_year, iso_week, _ = normalized_date.isocalendar()
            week = (iso_year, iso_week)
            if week not in seen_weeks:
                seen_weeks.add(week)
                rebalance_dates.add(current_date)
    else:  # monthly
        # 调仓日 = 每月首个交易日
        seen_months: set[str] = set()
        rebalance_dates = set()
        for d in sorted(all_dates):
            m = str(d)[:7]  # "YYYY-MM"
            if m not in seen_months:
                seen_months.add(m)
                rebalance_dates.add(d)

    if not rebalance_dates:
        panel = panel.with_columns(pl.lit(None).cast(pl.Float64).alias("_next_return"))
        return panel

    # 对每个调仓日，找到下一个调仓日 (仅在 unique 日期上做, 成本极低)
    sorted_rebalance = sorted(rebalance_dates)
    reb_dates: list = []
    next_dates: list = []
    for i, d in enumerate(sorted_rebalance):
        if i + 1 < len(sorted_rebalance):
            reb_dates.append(d)
            next_dates.append(sorted_rebalance[i + 1])
        # 最后一个调仓日没有下一个，不计算收益

    if not reb_dates:
        panel = panel.with_columns(pl.lit(None).cast(pl.Float64).alias("_next_return"))
        return panel

    panel = panel.sort(["symbol", "date"])
    date_dtype = panel.schema["date"]

    # 调仓日 → 下一调仓日 的映射表 (向量化 JOIN, 替代 Python 逐行 price_map 循环)
    rebal_df = pl.DataFrame(
        {"date": reb_dates, "_next_reb_date": next_dates}
    ).with_columns(
        pl.col("date").cast(date_dtype),
        pl.col("_next_reb_date").cast(date_dtype),
    )

    # (symbol, 下一调仓日) → 该日 close 的查找表 (等价于原 price_map, 重复取 last)
    price_lookup = (
        panel.select(
            pl.col("symbol"),
            pl.col("date").alias("_next_reb_date"),
            pl.col("close").alias("_next_close"),
        )
        .unique(subset=["symbol", "_next_reb_date"], keep="last")
    )

    # 只在调仓日标记行有效: 下一调仓日该股 close / 当日 close - 1; 缺价或非调仓日为 null
    panel = (
        panel.join(rebal_df, on="date", how="left")
        .join(price_lookup, on=["symbol", "_next_reb_date"], how="left")
        .with_columns(
            pl.when(
                pl.col("_next_reb_date").is_not_null()
                & pl.col("_next_close").is_not_null()
                & (pl.col("close") > 0)
            )
            .then(pl.col("_next_close") / pl.col("close") - 1.0)
            .otherwise(None)
            .cast(pl.Float64)
            .alias("_next_return")
        )
        .drop(["_next_reb_date", "_next_close"])
        .sort(["symbol", "date"])
    )
    return panel
