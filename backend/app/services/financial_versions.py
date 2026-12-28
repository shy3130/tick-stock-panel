"""财务报表读端的公告选版。普通报表和原始文件保留全部版本。"""

from datetime import date

import polars as pl

from app.market_time import cn_today


class ReportConflictError(ValueError):
    """同一期最新公告出现不同内容，不允许按物理行序猜测。"""


def report_day(column: str) -> pl.Expr:
    text = pl.col(column).cast(pl.String)
    return pl.coalesce(
        text.str.slice(0, 10).str.to_date("%Y-%m-%d", strict=False),
        text.str.to_date("%Y%m%d", strict=False),
    )


def select_reports(
    df: pl.DataFrame, symbol: str, table: str, periods: int, *, as_of: date | None = None,
) -> pl.DataFrame:
    """返回最近 N 个不同报告期，升序。单标的过滤后再去重，兼容未清理的旧文件。"""
    if df.is_empty():
        return df
    period = next((k for k in ("period_end", "report_date", "end_date", "date") if k in df.columns), None)
    announced = next((k for k in ("announce_date", "ann_date") if k in df.columns), None)
    if not period:
        return df.clear()
    cutoff = min(as_of or cn_today(), cn_today())
    rows = df.filter(pl.col("symbol") == symbol).unique()
    rows = rows.with_columns(report_day(period).alias("_period")).filter(pl.col("_period") <= cutoff)
    if announced:
        rows = rows.with_columns(report_day(announced).alias("_published")).filter(
            pl.col("_published") <= cutoff
        )
    elif as_of is not None:
        # 无公告日的旧表只允许用于当前摘要，不能回推过去已经公开。
        return df.clear()
    else:
        rows = rows.with_columns(pl.lit(None, dtype=pl.Date).alias("_published"))
    if rows.is_empty():
        return df.clear()
    rows = rows.with_columns(pl.len().over("_period").alias("versions_available"))
    if announced:
        rows = rows.filter(pl.col("_published") == pl.col("_published").max().over("_period"))
    latest = rows["_period"].unique().sort().tail(periods)
    rows = rows.filter(pl.col("_period").is_in(latest.implode())).sort("_period")
    conflict = rows.filter(pl.col("_period").is_duplicated())
    if conflict.height:
        raise ReportConflictError(f"{symbol} {table} {conflict['_period'][0]} 公告版本冲突，请核对原始财报")
    return rows.with_columns(
        pl.col("_published").cast(pl.String).alias("selected_announce_date"),
        (pl.col("versions_available") > 1).alias("restated"),
    ).drop("_period", "_published")
