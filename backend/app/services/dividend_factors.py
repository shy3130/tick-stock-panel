"""分红因子: adj_factor 分红事件 + income 年报 EPS → 股息率/股利支付率/年度分红次数。

低频静态数据(分红方案年度更新), enriched 落盘后对最新日期分区追加 3 列:
- dividend_yield: 近 12 个月每股分红合计 / 收盘价 * 100 (%)
- dividend_count: 近 12 个月分红事件次数
- payout_ratio:   近 12 个月每股分红 / 最近年报 EPS * 100 (%)  [数学等价于 分红总额/归母净利润]
"""
import logging
import os
import datetime
from pathlib import Path

import polars as pl

logger = logging.getLogger(__name__)


def load_dividend_metrics(data_dir: Path, as_of: datetime.date) -> pl.DataFrame:
    """adj_factor 分红事件(dividend>0) → 按 symbol 聚合近 12 个月每股分红合计/次数。

    窗口锚在**目标行情交易日** as_of, 不是运行当天: 回填历史分区时用当天日期
    会把未来才除权的分红算进来 (point-in-time 污染)。
    """
    f = data_dir / "adj_factor" / "all.parquet"
    if not f.exists():
        logger.warning("adj_factor/all.parquet 不存在, 分红因子跳过")
        return pl.DataFrame()
    df = pl.read_parquet(f, glob=False)
    if "dividend" not in df.columns or "trade_date" not in df.columns:
        logger.warning("adj_factor 缺 dividend/trade_date 列 (除权明细未透传), 分红因子跳过")
        return pl.DataFrame()
    ltm_start = as_of - datetime.timedelta(days=365)
    ev = df.filter(
        (pl.col("dividend") > 0)
        & (pl.col("trade_date") <= as_of)
        & (pl.col("trade_date") >= ltm_start)
    )
    if ev.is_empty():
        return pl.DataFrame()
    return ev.group_by("symbol").agg([
        pl.col("dividend").sum().alias("_psd_ltm"),
        pl.len().alias("_div_count"),
    ])


# 年报法定披露截止: 次年 4 月 30 日。announce_date 缺失时用它兜底判断可得性。
_ANNUAL_DISCLOSURE_DAYS = 120


def load_annual_eps(data_dir: Path, as_of: datetime.date) -> pl.DataFrame:
    """income 财报 → 每标的 as_of 时点已公告的最近年报 basic_eps。

    只认 announce_date <= as_of 的版本: 3 月 31 日的行情不能使用 4 月 30 日才
    公告的年报, 否则支付率会用到当时尚未公开的数据。
    """
    f = data_dir / "financials" / "income" / "part.parquet"
    if not f.exists():
        return pl.DataFrame()
    df = pl.read_parquet(f, glob=False)
    if "period_end" not in df.columns or "basic_eps" not in df.columns:
        return pl.DataFrame()
    annual = df.filter(pl.col("period_end").cast(pl.Utf8).str.slice(5, 2) == "12")
    if annual.is_empty():
        return pl.DataFrame()
    annual = annual.with_columns(pl.col("period_end").cast(pl.Utf8).str.slice(0, 10).alias("_period"))
    if "announce_date" in annual.columns:
        announced = pl.col("announce_date").cast(pl.Utf8).str.slice(0, 10)
        cutoff = (as_of - datetime.timedelta(days=_ANNUAL_DISCLOSURE_DAYS)).isoformat()
        # 有公告日: 严格按公告日; 缺失时按法定披露期限兜底, 避免提前使用
        annual = annual.filter(
            pl.when(announced.is_not_null() & (announced != ""))
            .then(announced <= as_of.isoformat())
            .otherwise(pl.col("_period") <= cutoff)
        )
    else:
        cutoff = (as_of - datetime.timedelta(days=_ANNUAL_DISCLOSURE_DAYS)).isoformat()
        annual = annual.filter(pl.col("_period") <= cutoff)
    if annual.is_empty():
        return pl.DataFrame()
    return (annual.sort("_period")
            .group_by("symbol", maintain_order=True)
            .last()
            .select(["symbol", "basic_eps"]))


def _partition_date(path: Path) -> datetime.date | None:
    """从 ``date=YYYY-MM-DD`` 分区目录解析交易日。"""
    name = path.parent.name
    if not name.startswith("date="):
        return None
    try:
        return datetime.date.fromisoformat(name[5:])
    except ValueError:
        return None


def apply_dividend_factors(data_dir: Path) -> int:
    """enriched 最新日期分区追加分红因子 3 列, 返回行数。

    分红事件与年报 EPS 都按该分区的**交易日**截取, 而不是运行当天 —— 否则
    历史回填会把之后才除权的分红、之后才公告的年报算进当天。
    """
    enriched_dir = data_dir / "kline_daily_enriched"
    parts = sorted(enriched_dir.glob("date=*/part.parquet"))
    if not parts:
        return 0
    latest = parts[-1]
    as_of = _partition_date(latest) or datetime.date.today()

    metrics = load_dividend_metrics(data_dir, as_of)
    if metrics.is_empty():
        logger.info("dividend factors: 截至 %s 无分红事件数据, 跳过", as_of)
        return 0
    df = pl.read_parquet(latest, glob=False)

    eps = load_annual_eps(data_dir, as_of)
    if not eps.is_empty():
        metrics = metrics.join(eps.select(["symbol", "basic_eps"]), on="symbol", how="left")
    else:
        metrics = metrics.with_columns(pl.lit(None, dtype=pl.Float64).alias("basic_eps"))

    drop_cols = [c for c in ("dividend_yield", "dividend_count", "payout_ratio", "_psd_ltm", "_div_count", "basic_eps") if c in df.columns]
    if drop_cols:
        df = df.drop(drop_cols)
    df = df.join(metrics, on="symbol", how="left")
    df = df.with_columns([
        (pl.col("_psd_ltm") / pl.col("close") * 100).round(2).alias("dividend_yield"),
        pl.col("_div_count").fill_null(0).cast(pl.Int64).alias("dividend_count"),
        pl.when(pl.col("basic_eps") > 0)
          .then((pl.col("_psd_ltm") / pl.col("basic_eps") * 100).round(2))
          .otherwise(None)
          .alias("payout_ratio"),
    ]).drop(["_psd_ltm", "_div_count", "basic_eps"])

    tmp = latest.with_name(latest.name + ".tmp")
    df.write_parquet(tmp)
    os.replace(tmp, latest)
    logger.info("dividend factors: %d 行补列 (%s)", df.height, latest)
    return df.height
