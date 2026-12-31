"""分红因子: adj_factor 分红事件 + income 年报 EPS → 股息率/股利支付率/年度分红次数。

低频静态数据(分红方案年度更新), enriched 落盘后对日期分区补齐 3 列:
- dividend_yield: 近 12 个月每股分红合计 / 不复权收盘价 * 100 (%)
- dividend_count: 近 12 个月分红事件次数
- payout_ratio:   近 12 个月每股分红 / 最近年报 EPS * 100 (%)  [数学等价于 分红总额/归母净利润]

每股分红统一折算到目标交易日的股份口径 (先分红后送转时按送转比例摊薄),
避免不同股份口径直接相加高估股息率。
"""
import datetime
import json
import logging
import os
import time
import uuid
from functools import lru_cache
from pathlib import Path

import polars as pl

from app.enriched_generation import (
    EnrichedGenerationUnavailableError,
    bump_enriched_generation,
    enriched_partition_guard,
)

logger = logging.getLogger(__name__)

# 补列/回填落盘后换新 enriched generation 的重试上限: 命中并发发布(publishing)
# 时短暂让出, 有限次后放弃 —— 数据已原子落盘, 下一轮发布会换新 generation。
_BUMP_ATTEMPTS = 3
_BUMP_BACKOFF_S = 0.5

# 单分区写入遇到并发改写时的重读重算次数 (对齐 writer_mixin 的乐观 upsert 语义)
_WRITE_RETRIES = 5

FACTOR_COLS = ("dividend_yield", "dividend_count", "payout_ratio")


class _PartitionChangedError(RuntimeError):
    """写入前发现分区基底已被其他写入方修改, 需要重读重算。"""


def _partition_fingerprint(path: Path) -> tuple[int, ...] | None:
    from app.repository.writer_mixin import partition_fingerprint

    return partition_fingerprint(path)


def _partition_write_lock(data_dir: Path):
    from app.repository.writer_mixin import partition_write_lock

    return partition_write_lock(data_dir)


def load_dividend_events(data_dir: Path) -> pl.DataFrame:
    """adj_factor 全量除权事件(含 dividend 明细列); 缺文件/缺列返回空表。

    静态全量文件: 回填多个分区时只读一次, 由调用方以显式参数传给计算函数。
    """
    events, available = _load_dividend_events_checked(data_dir)
    return events if available else pl.DataFrame()


def _load_dividend_events_checked(data_dir: Path) -> tuple[pl.DataFrame, bool]:
    """读取除权事件并返回数据是否可用。

    ``available=False`` 表示数据源缺失/结构不完整 (不可判定分红状态, 不能清理
    已有因子); ``available=True`` 但窗口内无分红事件才是「确认无分红」。
    """
    f = data_dir / "adj_factor" / "all.parquet"
    if not f.exists():
        logger.warning("adj_factor/all.parquet 不存在, 分红因子跳过")
        return pl.DataFrame(), False
    df = pl.read_parquet(f, glob=False)
    if "dividend" not in df.columns or "trade_date" not in df.columns:
        logger.warning("adj_factor 缺 dividend/trade_date 列 (除权明细未透传), 分红因子跳过")
        return pl.DataFrame(), False
    return df, True


def _empty_metrics(events: pl.DataFrame | None = None) -> pl.DataFrame:
    symbol_dtype = (
        events.schema.get("symbol", pl.Utf8)
        if events is not None and "symbol" in events.columns
        else pl.Utf8
    )
    return pl.DataFrame({
        "symbol": pl.Series([], dtype=symbol_dtype),
        "_psd_ltm": pl.Series([], dtype=pl.Float64),
        "_div_count": pl.Series([], dtype=pl.Int64),
    })


def dividend_metrics_for_date(events: pl.DataFrame, as_of: datetime.date) -> pl.DataFrame:
    """按 symbol 聚合 as_of 近 12 个月每股分红合计/次数。

    窗口锚在**目标行情交易日** as_of, 不是运行当天: 回填历史分区时用当天日期
    会把未来才除权的分红算进来 (point-in-time 污染)。

    股份口径: 每股现金分红发生在先、送转发生在后时, 分红需按送转比例折算
    到目标日股份口径 (10送1后每股 0.30 元对应目标日 0.15 元), 纯现金分红
    不调整; 同时覆盖 bonus 明细列缺省的旧数据 (仅凭 ex_factor 识别送转)。
    """
    if events.is_empty() or not {"symbol", "trade_date", "dividend"} <= set(events.columns):
        return _empty_metrics(events)
    ltm_start = as_of - datetime.timedelta(days=365)
    casted = events.with_columns(
        pl.col("trade_date").cast(pl.Date, strict=False),
        pl.col("dividend").cast(pl.Float64, strict=False).fill_null(0.0),
    )
    has_ex = "ex_factor" in casted.columns
    has_bonus = "bonus" in casted.columns
    if has_ex:
        casted = casted.with_columns(
            pl.col("ex_factor").cast(pl.Float64, strict=False).fill_null(1.0).alias("_ex")
        )
    else:
        casted = casted.with_columns(pl.lit(1.0, dtype=pl.Float64).alias("_ex"))
    if has_bonus:
        casted = casted.with_columns(
            pl.col("bonus").cast(pl.Float64, strict=False).fill_null(0.0).alias("_bonus")
        )
    else:
        casted = casted.with_columns(pl.lit(0.0, dtype=pl.Float64).alias("_bonus"))
    ev = casted.filter(
        (pl.col("trade_date") <= as_of) & (pl.col("trade_date") >= ltm_start)
    )
    if ev.is_empty():
        return _empty_metrics(events)

    grouped = (
        ev.group_by(["symbol", "trade_date"])
        .agg(
            pl.col("dividend").cast(pl.Float64).sum().alias("_div"),
            pl.col("_ex").product().alias("_ex"),
            pl.col("_bonus").sum().alias("_bonus"),
        )
        .sort(["symbol", "trade_date"])
    )
    # 送转事件的股份扩张倍数: 优先 bonus 明细 (10送3 → bonus=0.3 → 1.3 股);
    # 缺 bonus 时, 纯送转 (div=0 且 ex_factor>1) 用 ex_factor 识别。
    share_ratio = pl.lit(1.0, dtype=pl.Float64)
    if has_bonus:
        inferred = (
            pl.when((pl.col("_div") <= 0) & (pl.col("_ex") > 1))
            .then(pl.col("_ex"))
            .otherwise(1.0)
            if has_ex
            else pl.lit(1.0, dtype=pl.Float64)
        )
        share_ratio = (
            pl.when(pl.col("_bonus") > 0)
            .then(1.0 + pl.col("_bonus"))
            .otherwise(inferred)
        )
    elif has_ex:
        share_ratio = (
            pl.when((pl.col("_div") <= 0) & (pl.col("_ex") > 1))
            .then(pl.col("_ex"))
            .otherwise(1.0)
        )
    grouped = grouped.with_columns(share_ratio.alias("_share_ratio"))
    grouped = grouped.with_columns(
        pl.col("_share_ratio").cum_prod().over("symbol").alias("_cum_ratio")
    )
    totals = grouped.group_by("symbol").agg(pl.col("_cum_ratio").last().alias("_total_ratio"))
    grouped = grouped.join(totals, on="symbol", how="left").with_columns(
        # 含当日的后续送转累计倍数 = total * ratio / cum(含当日)
        (pl.col("_total_ratio") * pl.col("_share_ratio") / pl.col("_cum_ratio"))
        .fill_null(1.0)
        .alias("_share_mult")
    )
    dividends = grouped.filter(pl.col("_div") > 0).with_columns(
        (pl.col("_div") / pl.col("_share_mult")).alias("_adj_div")
    )
    if dividends.is_empty():
        return _empty_metrics(events)
    return dividends.group_by("symbol").agg([
        pl.col("_adj_div").sum().alias("_psd_ltm"),
        pl.len().cast(pl.Int64).alias("_div_count"),
    ])


@lru_cache(maxsize=2)
def _live_cash_per_share(path: Path, day: datetime.date, version: tuple[int, ...]) -> pl.DataFrame:
    """Cache exact cash amounts for active days, invalidating on event-file replacement."""
    scan = pl.scan_parquet(path, glob=False)
    schema = scan.collect_schema()
    if not {"symbol", "trade_date", "dividend"}.issubset(schema):
        return _empty_metrics()
    columns = [c for c in ("symbol", "trade_date", "dividend", "bonus", "ex_factor") if c in schema]
    start = day - datetime.timedelta(days=365)
    events = (
        scan.select(columns)
        .filter(pl.col("trade_date").cast(pl.Date, strict=False).is_between(start, day))
        .collect()
    )
    return dividend_metrics_for_date(events, day)


def live_cash_per_share(data_dir: Path, day: datetime.date) -> pl.DataFrame:
    path = data_dir / "adj_factor" / "all.parquet"
    version = _partition_fingerprint(path)
    if version is None:
        return _empty_metrics()
    try:
        return _live_cash_per_share(path, day, version)
    except (OSError, pl.exceptions.PolarsError) as exc:
        logger.warning("实时股息率缺少可用的分红明细 (%s)", type(exc).__name__)
        return _empty_metrics()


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


def _resolve_raw_prices(
    data_dir: Path,
    df: pl.DataFrame,
    as_of: datetime.date,
    events: pl.DataFrame,
) -> pl.DataFrame:
    """解析目标交易日不复权原价 (每股分红口径的分母)。

    优先顺序:
    1. 分区已有 raw_close (>0) —— 正常 enriched 分区自带;
    2. 当日原始日K ``kline_daily/date=as_of`` 的 close —— 旧分区缺 raw_close 时补取;
    3. 由前复权 close 与 adj_factor 中 as_of 之后除权事件的 ex_factor 反推原价
       (raw = close × Π_{trade_date > as_of} ex_factor) —— 未来除权只摊薄 close,
       反推后原价不随未来事件变化;
    4. 仍无法确定(缺 ex_factor 明细、该标的无除权记录、close 缺失) → 返回 null,
       绝不回退受未来除权影响的前复权 close。
    """
    if df.is_empty() or "symbol" not in df.columns:
        return pl.DataFrame(schema={"symbol": pl.Utf8, "_raw_price": pl.Float64})
    result = df.select(pl.col("symbol").unique()).sort("symbol")

    if "raw_close" in df.columns:
        raw = (
            df.select(["symbol", "raw_close"])
            .unique(subset=["symbol"], keep="last")
            .with_columns(
                pl.when(pl.col("raw_close").cast(pl.Float64, strict=False) > 0)
                .then(pl.col("raw_close").cast(pl.Float64))
                .otherwise(None)
                .alias("_raw_close")
            )
            .select(["symbol", "_raw_close"])
        )
    else:
        raw = result.select(["symbol", pl.lit(None, dtype=pl.Float64).alias("_raw_close")])

    daily_raw = result.select(["symbol", pl.lit(None, dtype=pl.Float64).alias("_daily_raw")])
    daily_path = data_dir / "kline_daily" / f"date={as_of.isoformat()}" / "part.parquet"
    if daily_path.exists():
        try:
            daily = pl.read_parquet(daily_path, glob=False)
            if "symbol" in daily.columns and "close" in daily.columns:
                daily_raw = (
                    daily.select(["symbol", "close"])
                    .unique(subset=["symbol"], keep="last")
                    .with_columns(
                        pl.when(pl.col("close").cast(pl.Float64, strict=False) > 0)
                        .then(pl.col("close").cast(pl.Float64))
                        .otherwise(None)
                        .alias("_daily_raw")
                    )
                    .select(["symbol", "_daily_raw"])
                )
        except Exception as e:  # noqa: BLE001
            logger.warning("分红因子读取原始日K失败 (%s): %s", daily_path, e)

    derived = result.select(["symbol", pl.lit(None, dtype=pl.Float64).alias("_derived_raw")])
    if (
        "close" in df.columns
        and not events.is_empty()
        and {"symbol", "trade_date", "ex_factor"} <= set(events.columns)
    ):
        ev = events.select(["symbol", "trade_date", "ex_factor"]).with_columns(
            pl.col("trade_date").cast(pl.Date, strict=False),
            pl.col("ex_factor").cast(pl.Float64, strict=False).fill_null(1.0),
        )
        future = (
            ev.filter(pl.col("trade_date") > as_of)
            .group_by("symbol")
            .agg(pl.col("ex_factor").product().alias("_future_factor"))
        )
        known = ev.select(pl.col("symbol").unique()).with_columns(pl.lit(True).alias("_known"))
        # 用分区内每标的的 close; 同行多行取最后一非空
        closes = (
            df.select(["symbol", "close"])
            .unique(subset=["symbol"], keep="last")
            .with_columns(pl.col("close").cast(pl.Float64, strict=False))
        )
        merged = (
            closes.join(known, on="symbol", how="left")
            .join(future, on="symbol", how="left")
            .with_columns(pl.col("_future_factor").fill_null(1.0))
        )
        derived = merged.select([
            "symbol",
            pl.when(
                pl.col("_known").fill_null(False)
                & (pl.col("close") > 0)
            )
            .then(pl.col("close") * pl.col("_future_factor"))
            .otherwise(None)
            .alias("_derived_raw"),
        ])

    out = (
        result.join(raw, on="symbol", how="left")
        .join(daily_raw, on="symbol", how="left")
        .join(derived, on="symbol", how="left")
        .with_columns(
            pl.coalesce(["_raw_close", "_daily_raw", "_derived_raw"])
            .cast(pl.Float64)
            .alias("_raw_price")
        )
        .select(["symbol", "_raw_price"])
    )
    return out


def _attach_columns(
    df: pl.DataFrame,
    metrics: pl.DataFrame,
    eps: pl.DataFrame,
    *,
    raw_prices: pl.DataFrame | None = None,
) -> pl.DataFrame:
    """把分红因子 3 列并进行情分区 DataFrame (apply 与 backfill 共用, 防逻辑漂移)。

    股息率分母用**不复权**原价 (raw_prices / raw_close): _psd_ltm 是折算到目标日
    股份口径的每股现金分红, 而 close 是前复权价 —— _apply_adj_factor 会用**后续**
    除权事件摊薄历史价, 分红金额却不变, 于是未来除权会凭空抬高过去的股息率。
    旧分区缺 raw_close 时由 ``_resolve_raw_prices`` 补取/反推原价; 仍无法确定时
    股息率返回 null, 不回退前复权 close。
    """
    if metrics.is_empty():
        metrics = _empty_metrics(df)
    if not eps.is_empty():
        metrics = metrics.join(eps.select(["symbol", "basic_eps"]), on="symbol", how="left")
    else:
        metrics = metrics.with_columns(pl.lit(None, dtype=pl.Float64).alias("basic_eps"))

    drop_cols = [c for c in (*FACTOR_COLS, "_psd_ltm", "_div_count", "basic_eps") if c in df.columns]
    if drop_cols:
        df = df.drop(drop_cols)

    if raw_prices is not None and {"symbol", "_raw_price"} <= set(raw_prices.columns):
        df = df.join(raw_prices.unique(subset=["symbol"], keep="last"), on="symbol", how="left")
        price_expr = pl.when(pl.col("_raw_price") > 0).then(pl.col("_raw_price"))
    elif "raw_close" in df.columns:
        price_expr = pl.when(pl.col("raw_close").cast(pl.Float64, strict=False) > 0).then(
            pl.col("raw_close").cast(pl.Float64)
        )
    else:
        price_expr = pl.lit(None, dtype=pl.Float64)

    out = df.join(metrics, on="symbol", how="left").with_columns([
        pl.when((price_expr > 0) & pl.col("_psd_ltm").is_not_null())
          .then((pl.col("_psd_ltm") / price_expr * 100).round(2))
          .otherwise(None)
          .alias("dividend_yield"),
        pl.col("_div_count").fill_null(0).cast(pl.Int64).alias("dividend_count"),
        pl.when((pl.col("basic_eps") > 0) & pl.col("_psd_ltm").is_not_null())
          .then((pl.col("_psd_ltm") / pl.col("basic_eps") * 100).round(2))
          .otherwise(None)
          .alias("payout_ratio"),
    ]).drop(["_psd_ltm", "_div_count", "basic_eps"])
    if "_raw_price" in out.columns:
        out = out.drop("_raw_price")
    return out


def _storage_frame(df: pl.DataFrame) -> pl.DataFrame:
    """按 enriched 标准存储列裁剪 (写入方统一列集: 分红因子列缺则补 null)。

    延迟导入: app.indicators.pipeline 是重模块, 只有落盘时才需要。
    """
    from app.indicators.pipeline import _select_storage_cols

    return _select_storage_cols(df)


def _read_partition_snapshot(path: Path) -> tuple[pl.DataFrame, tuple[int, ...] | None]:
    """从同一已打开文件读取分区内容与其版本指纹 (文件不存在返回空帧与 None)。"""
    try:
        source = path.open("rb")
    except FileNotFoundError:
        return pl.DataFrame(), None
    with source:
        version = _partition_fingerprint_fd(source.fileno())
        data = source.read()
    if not data:
        return pl.DataFrame(), version
    return pl.read_parquet(data, glob=False), version


def _partition_fingerprint_fd(fd: int) -> tuple[int, ...] | None:
    try:
        st = os.fstat(fd)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)


def _write_partition(df: pl.DataFrame, target: Path, *, data_dir: Path, expected: tuple[int, ...]) -> None:
    """Stage without locks, then check and replace under the same locks as live and batch writes."""
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        _storage_frame(df).write_parquet(tmp)
        with _partition_write_lock(data_dir), enriched_partition_guard(data_dir, "stock"):
            if _partition_fingerprint(target) != expected:
                raise _PartitionChangedError(f"partition changed during dividend write: {target}")
            os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def _same_partition(existing: pl.DataFrame, incoming: pl.DataFrame) -> bool:
    """比较两个分区在标准存储列上是否等价 (列集/行序归一, 值完全相同)。"""
    try:
        left = _storage_frame(existing)
        right = _storage_frame(incoming)
    except Exception:  # noqa: BLE001
        return False
    if left.columns != right.columns or left.height != right.height:
        return False
    if not left.is_empty() and {"symbol", "date"} <= set(left.columns):
        left = left.sort(["symbol", "date"])
        right = right.sort(["symbol", "date"])
    try:
        return left.equals(right)
    except Exception:  # noqa: BLE001
        return False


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


def _update_partition(
    path: Path,
    as_of: datetime.date,
    events: pl.DataFrame,
    reports: pl.DataFrame,
    *,
    data_dir: Path,
) -> tuple[str, int]:
    """重读-重算-校验写入单个分区, 返回 (状态, 行数)。

    状态: ``updated`` 已写入; ``unchanged`` 数值未变跳过; ``skipped`` 旧分区
    无需补列 (无分红事件且无可清理旧值)。
    """
    metrics = dividend_metrics_for_date(events, as_of)
    for _ in range(_WRITE_RETRIES):
        existing, fp = _read_partition_snapshot(path)
        if fp is None:
            return "skipped", 0
        if metrics.is_empty():
            # 数据可用但窗口内无现金分红 = 已确认撤销/无分红: 只有分区里存在旧
            # 因子列时才需要清理旧值; 从未补列的旧 15 列分区保持原样跳过。
            if not any(c in existing.columns for c in FACTOR_COLS):
                return "skipped", 0
            new_df = _attach_columns(existing, metrics, pl.DataFrame())
            if _same_partition(existing, new_df):
                return "skipped", existing.height
        else:
            eps = annual_eps_for_date(reports, as_of)
            raw_prices = _resolve_raw_prices(data_dir, existing, as_of, events)
            new_df = _attach_columns(existing, metrics, eps, raw_prices=raw_prices)
            if _same_partition(existing, new_df):
                return "unchanged", existing.height
        try:
            _write_partition(new_df, path, data_dir=data_dir, expected=fp)
            return "updated", new_df.height
        except _PartitionChangedError:
            continue  # 期间被并发写入改写, 出锁重读并重算
    raise RuntimeError(f"分红因子写入并发冲突重试耗尽: {path}")


def apply_dividend_factors(data_dir: Path) -> int:
    """enriched 最新日期分区追加分红因子 3 列, 返回行数 (未变化返回 0)。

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

    events, available = _load_dividend_events_checked(data_dir)
    if not available:
        return 0
    reports = load_annual_reports(data_dir)
    try:
        status, rows = _update_partition(latest, as_of, events, reports, data_dir=data_dir)
    finally:
        del events, reports
    if status != "updated":
        return 0
    _bump_generation(data_dir)
    logger.info("dividend factors: %d 行补列 (%s)", rows, latest)
    return rows


def _input_versions(frame: pl.DataFrame, key: str, columns: list[str]) -> dict[str, int]:
    """Order-independent summaries by effective date; rewriting identical files is a no-op."""
    if frame.is_empty():
        return {}
    selected = frame.select([col for col in columns if col in frame.columns])
    versions = (
        selected.with_columns(selected.hash_rows().alias("_row_version"))
        .group_by(key).agg(pl.col("_row_version").sum())
    )
    return {str(day)[:10]: value for day, value in versions.iter_rows() if day is not None}


def _daily_changes(
    parts: list[Path], events: pl.DataFrame, reports: pl.DataFrame, checkpoint: Path,
) -> tuple[list[Path], dict, bool]:
    """Track changed event dates, annual reports and live writes independently of ex_factor."""
    try:
        previous = json.loads(checkpoint.read_text(encoding="utf-8"))
        if not isinstance(previous, dict) or not all(
            isinstance(previous.get(key), dict) for key in ("events", "reports", "parts")
        ):
            previous = {}
    except (OSError, ValueError):
        previous = {}

    if not reports.is_empty():
        reports = reports.filter(pl.col("period_end").cast(pl.Utf8).str.slice(5, 2) == "12")
    current = {
        "events": _input_versions(events, "trade_date", ["symbol", "trade_date", "dividend", "bonus", "ex_factor"]),
        # A correction may change the announcement date itself. Start at the report period;
        # annual_eps_for_date still applies the actual disclosure cutoff to each partition.
        "reports": _input_versions(reports, "period_end", ["symbol", "period_end", "announce_date", "basic_eps"]),
        "parts": {p.parent.name: list(_partition_fingerprint(p) or ()) for p in parts},
    }
    changed = [
        day for key in ("events", "reports")
        for day in current[key].keys() | previous.get(key, {}).keys()
        if current[key].get(day) != previous.get(key, {}).get(day)
    ]
    first = min(changed, default=None)
    old_parts = previous.get("parts", {})
    due = [
        p for p in parts
        if old_parts.get(p.parent.name) != current["parts"][p.parent.name]
        or (first is not None and p.parent.name[5:] >= first)
    ]
    return due, current, current != previous


def backfill_dividend_factors(
    data_dir: Path,
    on_progress=None,
    *,
    dates: set[str] | list[str] | tuple[str, ...] | None = None,
    incremental: bool = False,
) -> dict:
    """历史分区补齐分红因子 3 列 (每日管道 Step 2.0.5 的全量回填入口)。

    逐分区按该分区**交易日**截取近 12 个月分红事件与已公告年报 EPS
    (point-in-time 正确, 与 apply_dividend_factors 同口径); 当日无 LTM
    分红事件且分区无旧因子值时跳过 ; 数值与现有分区完全一致时也跳过写入
    (重复回填不再重写文件/无谓换代)。

    并发与隔离: 每个分区读-算在写锁外, 锁内按读取时的分区指纹校对后原子替换,
    期间被实时行情等写入改写则重读重算 (不覆盖新行情/新增股票); 不回退全局
    读函数。``dates`` 传入时只处理这些交易日分区 (管道增量场景缩小范围)。

    发布语义: 任一分区实际改写后换新 enriched generation; 若中途异常中断
    (已有部分分区落盘), 异常退出前也会换新 generation 并重新抛出 —— 读端
    不会继续把新旧混合状态当成原来的版本, 缓存也会随代失效; 重跑可从
    中断处恢复 (已更新分区因数值一致跳过)。

    返回: {"partitions", "updated", "skipped", "unchanged", "generation"}。
    """
    enriched_dir = data_dir / "kline_daily_enriched"
    parts = sorted(enriched_dir.glob("date=*/part.parquet"))
    if dates is not None:
        if incremental:
            raise ValueError("incremental selection cannot be combined with explicit dates")
        wanted = {str(d)[:10] for d in dates}
        parts = [p for p in parts if p.parent.name.removeprefix("date=") in wanted]
    if not parts:
        return {"partitions": 0, "updated": 0, "skipped": 0, "unchanged": 0, "generation": None}

    events, available = _load_dividend_events_checked(data_dir)
    if not available:
        return {
            "partitions": len(parts), "updated": 0, "skipped": len(parts),
            "unchanged": 0, "generation": None,
        }
    reports = load_annual_reports(data_dir)
    checkpoint = enriched_dir / ".dividend-inputs-v1.json"
    save_checkpoint = False
    if incremental:
        parts, versions, save_checkpoint = _daily_changes(parts, events, reports, checkpoint)
    updated = skipped = unchanged = 0
    generation: str | None = None
    try:
        try:
            for i, p in enumerate(parts):
                d = _partition_date(p)
                if d is None:
                    continue
                status, _ = _update_partition(p, d, events, reports, data_dir=data_dir)
                if status == "updated":
                    updated += 1
                    if incremental:
                        versions["parts"][p.parent.name] = list(_partition_fingerprint(p) or ())
                elif status == "unchanged":
                    unchanged += 1
                else:
                    skipped += 1
                if on_progress and i % 100 == 0:
                    on_progress(i, len(parts))
        except BaseException:
            # 部分分区已改写但发布未完成: 换新 generation, 避免读端/缓存继续把
            # 新旧混合分区当成原来的版本。
            if updated:
                try:
                    _bump_generation(data_dir)
                except Exception as e:  # noqa: BLE001
                    logger.warning("分红因子中断后更新 generation 失败: %s", e)
            raise
        if updated:
            generation = _bump_generation(data_dir)
        if save_checkpoint and (not updated or generation is not None):
            from app.services.fs_utils import atomic_write_text

            # Publish only after a complete pass. A failed pass must be retried.
            atomic_write_text(checkpoint, json.dumps(versions, sort_keys=True))
    finally:
        # 静态全量帧可能很大 (全市场多年除权事件): 回填结束即释放
        del events, reports
    logger.info(
        "dividend factors 回填完成: %d/%d 分区补列, %d 分区跳过, %d 未变化 (generation=%s)",
        updated, len(parts), skipped, unchanged, generation,
    )
    return {
        "partitions": len(parts),
        "updated": updated,
        "skipped": skipped,
        "unchanged": unchanged,
        "generation": generation,
    }
