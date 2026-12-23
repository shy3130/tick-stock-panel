"""分红因子: adj_factor 分红事件 + income 年报 EPS → 股息率/股利支付率/年度分红次数。

低频静态数据(分红方案年度更新), enriched 落盘后对日期分区补齐 3 列:
- dividend_yield: 近 12 个月每股分红合计 / 不复权收盘价 * 100 (%)
- dividend_count: 近 12 个月分红事件次数
- payout_ratio:   近 12 个月每股分红 / 最近年报 EPS * 100 (%)  [数学等价于 分红总额/归母净利润]
"""
import datetime
import logging
import os
import time
from pathlib import Path

import polars as pl

from app.enriched_generation import (
    EnrichedGenerationUnavailableError,
    bump_enriched_generation,
)

logger = logging.getLogger(__name__)

# 补列/回填落盘后换新 enriched generation 的重试上限: 命中并发发布(publishing)
# 时短暂让出, 有限次后放弃 —— 数据已原子落盘, 下一轮发布会换新 generation。
_BUMP_ATTEMPTS = 3
_BUMP_BACKOFF_S = 0.5


def load_dividend_events(data_dir: Path) -> pl.DataFrame:
    """adj_factor 全量除权事件(含 dividend 明细列); 缺文件/缺列返回空表。

    静态全量文件: 回填多个分区时只读一次, 由调用方以显式参数传给计算函数。
    """
    f = data_dir / "adj_factor" / "all.parquet"
    if not f.exists():
        logger.warning("adj_factor/all.parquet 不存在, 分红因子跳过")
        return pl.DataFrame()
    df = pl.read_parquet(f, glob=False)
    if "dividend" not in df.columns or "trade_date" not in df.columns:
        logger.warning("adj_factor 缺 dividend/trade_date 列 (除权明细未透传), 分红因子跳过")
        return pl.DataFrame()
    return df


def dividend_metrics_for_date(events: pl.DataFrame, as_of: datetime.date) -> pl.DataFrame:
    """按 symbol 聚合 as_of 近 12 个月每股分红合计/次数。

    窗口锚在**目标行情交易日** as_of, 不是运行当天: 回填历史分区时用当天日期
    会把未来才除权的分红算进来 (point-in-time 污染)。
    """
    if events.is_empty():
        return pl.DataFrame()
    ltm_start = as_of - datetime.timedelta(days=365)
    ev = events.filter(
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


def load_dividend_metrics(
    data_dir: Path,
    as_of: datetime.date,
    *,
    events_df: pl.DataFrame | None = None,
) -> pl.DataFrame:
    """读 adj_factor 并聚合 as_of 的近 12 个月分红; events_df 传入时不再读盘。"""
    events = events_df if events_df is not None else load_dividend_events(data_dir)
    return dividend_metrics_for_date(events, as_of)


# 年报法定披露截止: 次年 4 月 30 日。announce_date 缺失时用它兜底判断可得性。
_ANNUAL_DISCLOSURE_DAYS = 120


def load_annual_reports(data_dir: Path) -> pl.DataFrame:
    """income 全量财报; 缺文件/缺列返回空表 (静态全量文件, 供多处复用)。"""
    f = data_dir / "financials" / "income" / "part.parquet"
    if not f.exists():
        return pl.DataFrame()
    df = pl.read_parquet(f, glob=False)
    if "period_end" not in df.columns or "basic_eps" not in df.columns:
        return pl.DataFrame()
    return df


def annual_eps_for_date(reports: pl.DataFrame, as_of: datetime.date) -> pl.DataFrame:
    """每标的 as_of 时点已公告的最近年报 basic_eps。

    只认 announce_date <= as_of 的版本: 3 月 31 日的行情不能使用 4 月 30 日才
    公告的年报, 否则支付率会用到当时尚未公开的数据。
    """
    if reports.is_empty():
        return pl.DataFrame()
    annual = reports.filter(pl.col("period_end").cast(pl.Utf8).str.slice(5, 2) == "12")
    if annual.is_empty():
        return pl.DataFrame()
    annual = annual.with_columns(pl.col("period_end").cast(pl.Utf8).str.slice(0, 10).alias("_period"))
    cutoff = (as_of - datetime.timedelta(days=_ANNUAL_DISCLOSURE_DAYS)).isoformat()
    if "announce_date" in annual.columns:
        announced = pl.col("announce_date").cast(pl.Utf8).str.slice(0, 10)
        # 有公告日: 严格按公告日; 缺失时按法定披露期限兜底, 避免提前使用
        annual = annual.filter(
            pl.when(announced.is_not_null() & (announced != ""))
            .then(announced <= as_of.isoformat())
            .otherwise(pl.col("_period") <= cutoff)
        )
    else:
        annual = annual.filter(pl.col("_period") <= cutoff)
    if annual.is_empty():
        return pl.DataFrame()
    return (annual.sort("_period")
            .group_by("symbol", maintain_order=True)
            .last()
            .select(["symbol", "basic_eps"]))


def load_annual_eps(
    data_dir: Path,
    as_of: datetime.date,
    *,
    reports_df: pl.DataFrame | None = None,
) -> pl.DataFrame:
    """读 income 并取 as_of 时点已公告的最近年报 EPS; reports_df 传入时不再读盘。"""
    reports = reports_df if reports_df is not None else load_annual_reports(data_dir)
    return annual_eps_for_date(reports, as_of)


def _partition_date(path: Path) -> datetime.date | None:
    """从 ``date=YYYY-MM-DD`` 分区目录解析交易日。"""
    name = path.parent.name
    if not name.startswith("date="):
        return None
    try:
        return datetime.date.fromisoformat(name[5:])
    except ValueError:
        return None


def _attach_columns(df: pl.DataFrame, metrics: pl.DataFrame, eps: pl.DataFrame) -> pl.DataFrame:
    """把分红因子 3 列并进行情分区 DataFrame (apply 与 backfill 共用, 防逻辑漂移)。

    股息率分母用**不复权** raw_close: _psd_ltm 是 adj_factor 的原始每股现金分红
    (除权日的股份口径), 而 close 是前复权价 —— _apply_adj_factor 会用**后续**
    除权事件摊薄历史价, 分红金额却不变, 于是未来除权会凭空抬高过去的股息率
    (评审 2026-12-22 P1: 2026-06-15 的 2:1 除权让 2026-03-31 的 0.30/10=3%
    变成 0.30/5=6%)。raw_close 与原始分红天然同口径; 旧分区无 raw_close 或
    raw_close ≤0 时回退 close, 保证仍能算出值。
    """
    if not eps.is_empty():
        metrics = metrics.join(eps.select(["symbol", "basic_eps"]), on="symbol", how="left")
    else:
        metrics = metrics.with_columns(pl.lit(None, dtype=pl.Float64).alias("basic_eps"))

    price = (
        pl.when(pl.col("raw_close").is_not_null() & (pl.col("raw_close") > 0))
        .then(pl.col("raw_close"))
        .otherwise(pl.col("close"))
        if "raw_close" in df.columns
        else pl.col("close")
    )
    drop_cols = [c for c in ("dividend_yield", "dividend_count", "payout_ratio", "_psd_ltm", "_div_count", "basic_eps") if c in df.columns]
    if drop_cols:
        df = df.drop(drop_cols)
    return df.join(metrics, on="symbol", how="left").with_columns([
        pl.when(price > 0)
          .then((pl.col("_psd_ltm") / price * 100).round(2))
          .otherwise(None)
          .alias("dividend_yield"),
        pl.col("_div_count").fill_null(0).cast(pl.Int64).alias("dividend_count"),
        pl.when(pl.col("basic_eps") > 0)
          .then((pl.col("_psd_ltm") / pl.col("basic_eps") * 100).round(2))
          .otherwise(None)
          .alias("payout_ratio"),
    ]).drop(["_psd_ltm", "_div_count", "basic_eps"])


def _storage_frame(df: pl.DataFrame) -> pl.DataFrame:
    """按 enriched 标准存储列裁剪 (写入方统一列集: 分红因子列缺则补 null)。

    延迟导入: app.indicators.pipeline 是重模块, 只有落盘时才需要。
    """
    from app.indicators.pipeline import _select_storage_cols

    return _select_storage_cols(df)


def _write_partition(df: pl.DataFrame, target: Path) -> None:
    """原子覆盖写单个分区 parquet (列集统一为标准存储列)。"""
    tmp = target.with_name(target.name + ".tmp")
    _storage_frame(df).write_parquet(tmp)
    os.replace(tmp, target)


def _bump_generation(data_dir: Path) -> str | None:
    """落盘成功后换新 enriched generation, 让按代缓存/快照失效。

    bump 要求发布标记处于 ready 态: 实时行情发布占用期间 (publishing) 会抛
    EnrichedGenerationUnavailableError, 这里有限次退避重试后放弃并返回 None
    —— 数据已原子落盘, 下一次发布会换新 generation 自然失效缓存, 不能因为
    版本号没换成而把已完成的补列当失败。
    """
    for attempt in range(1, _BUMP_ATTEMPTS + 1):
        try:
            return bump_enriched_generation(data_dir, "stock")
        except EnrichedGenerationUnavailableError as e:
            if attempt >= _BUMP_ATTEMPTS:
                logger.warning("分红因子落盘后未能更新 enriched generation (%s), 由下一轮发布刷新", e)
                return None
            time.sleep(_BUMP_BACKOFF_S)
    return None


def apply_dividend_factors(data_dir: Path) -> int:
    """enriched 最新日期分区追加分红因子 3 列, 返回行数。

    分红事件与年报 EPS 都按该分区的**交易日**截取, 而不是运行当天 —— 否则
    历史回填会把之后才除权的分红、之后才公告的年报算进当天。

    落盘后换新 enriched generation (发布语义), 读端按代缓存随之失效。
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
    df = _attach_columns(df, metrics, eps)

    _write_partition(df, latest)
    _bump_generation(data_dir)
    logger.info("dividend factors: %d 行补列 (%s)", df.height, latest)
    return df.height


def backfill_dividend_factors(data_dir: Path, on_progress=None) -> dict:
    """历史分区补齐分红因子 3 列 (每日管道 Step 2.0.5 的全量回填入口)。

    逐分区按该分区**交易日**截取近 12 个月分红事件与已公告年报 EPS
    (point-in-time 正确, 与 apply_dividend_factors 同口径); 当日无 LTM
    分红事件的分区跳过(该分区三列为 null, 与标准 schema 一致)。

    性能与隔离: 两个静态全量文件 (adj_factor/all.parquet、
    financials/income/part.parquet) 在本函数内**只读一次**, 以显式参数
    (events_df / reports_df) 传给计算函数 —— 不再全局替换
    ``pl.read_parquet``; 旧做法在回填期间会把调用方带 ``columns`` 的读取
    也劫持成整表(进度回调里读 ``columns=["symbol"]`` 会拿到全部列)。
    静态帧不可变、跨分区共享安全; 任务结束即释放, 不常驻内存。

    发布语义: 每个分区原子替换落盘, 全部结束后换新 enriched generation
    (返回值里的 ``generation``) —— 版本不更新时读端按代缓存会继续返回补列前
    的快照, 下游也看不到新因子。调用方仍需自行刷新视图并失效运行时缓存。

    返回: {"partitions", "updated", "skipped", "generation"}。
    """
    enriched_dir = data_dir / "kline_daily_enriched"
    parts = sorted(enriched_dir.glob("date=*/part.parquet"))
    if not parts:
        return {"partitions": 0, "updated": 0, "skipped": 0, "generation": None}

    events = load_dividend_events(data_dir)
    reports = load_annual_reports(data_dir)
    updated = skipped = 0
    generation: str | None = None
    try:
        for i, p in enumerate(parts):
            d = _partition_date(p)
            if d is None:
                continue
            metrics = dividend_metrics_for_date(events, d)
            if metrics.is_empty():
                skipped += 1
                continue
            df = pl.read_parquet(p, glob=False)
            eps = annual_eps_for_date(reports, d)
            df = _attach_columns(df, metrics, eps)
            _write_partition(df, p)
            updated += 1
            if on_progress and i % 100 == 0:
                on_progress(i, len(parts))
        if updated:
            generation = _bump_generation(data_dir)
    finally:
        # 静态全量帧可能很大 (全市场多年除权事件): 回填结束即释放
        del events, reports
    logger.info(
        "dividend factors 回填完成: %d/%d 分区补列, %d 分区无 LTM 分红事件跳过 (generation=%s)",
        updated, len(parts), skipped, generation,
    )
    return {
        "partitions": len(parts),
        "updated": updated,
        "skipped": skipped,
        "generation": generation,
    }
