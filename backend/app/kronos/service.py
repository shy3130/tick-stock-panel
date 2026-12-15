"""Kronos 量价预测服务。

职责:
  1. 从仓库读取指定标的最近 N 根 K 线 (股票/ETF/指数, 日线/月线/1/5/15/30/60 分钟)。
  2. 在仓库边界外做周期聚合 (分钟线合成、日线合成月线), 不在页面或 API 层直接读文件。
  3. 懒加载 Kronos 模型, 首次使用下载权重 (约 115MB) 并缓存到 data/kronos/hub。
  4. 生成未来 K 线, 并计算可复核的量价指标与中文解读。

不知道: HTTP 路由、前端状态、模型训练。Kronos 权重来自 NeoQuasar (MIT);
本目录 model/ 是上游 shiyu-coder/Kronos 的只读副本, 仅调整了相对导入。
"""
from __future__ import annotations

import importlib.util
import inspect
import json
import logging
import math
import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from typing import Any

import polars as pl

from app.config import settings
from app.market_time import cn_today
from app.price_limits import (
    is_no_limit_day,
    is_risk_warning_name,
    parse_listing_date,
    price_limit_pct,
)

logger = logging.getLogger(__name__)

MIN_CONTEXT = 32
MAX_CONTEXT = 512
MAX_PRED_LEN = 60
DAILY_STALE_LIMIT_SESSIONS = 5
_DATE_DIR_RE = re.compile(r"^date=(\d{4}-\d{2}-\d{2})$")
DEFAULT_MODEL = "NeoQuasar/Kronos-small"
DEFAULT_TOKENIZER = "NeoQuasar/Kronos-Tokenizer-base"
DEFAULT_PRED_LEN = 10
KRONOS_MAX_DOWNLOAD_BYTES = 4 * 1024 ** 3
_ALLOWED_HF_ORG_PREFIX = "NeoQuasar/"
_SHA_RE = re.compile(r"^[0-9a-f]{40}$", re.IGNORECASE)

_MORNING_OPEN = 9 * 3600 + 30 * 60
_MORNING_CLOSE = 11 * 3600 + 30 * 60
_AFTERNOON_OPEN = 13 * 3600
_AFTERNOON_CLOSE = 15 * 3600
_MORNING_MINUTES = 120
_AFTERNOON_MINUTES = 120
# 预测价格下限必须在 round(..., 4) 后仍严格为正；1e-6 四舍五入会变成 0.0。
MIN_FORECAST_PRICE = 0.0001


@dataclass(frozen=True)
class TimeframeSpec:
    label: str
    minutes: int | None
    intraday: bool
    default_lookback: int

    @property
    def bars_per_day(self) -> int:
        if not self.minutes:
            return 1
        return 240 // self.minutes


TIMEFRAMES: dict[str, TimeframeSpec] = {
    "1m": TimeframeSpec("1 分钟", 1, True, 240),
    "5m": TimeframeSpec("5 分钟", 5, True, 240),
    "15m": TimeframeSpec("15 分钟", 15, True, 240),
    "30m": TimeframeSpec("30 分钟", 30, True, 240),
    "60m": TimeframeSpec("60 分钟", 60, True, 240),
    "1d": TimeframeSpec("日线", None, False, 250),
    "1M": TimeframeSpec("月线", None, False, 120),
}


class KronosUnavailableError(RuntimeError):
    """运行依赖或模型权重不可用。"""


class KronosDataError(ValueError):
    """标的数据不足或数据口径无法用于预测。"""


class KronosCancelledError(RuntimeError):
    """用户取消或任务超时导致回测中止。"""


# ================================================================
# 周期聚合
# ================================================================


def _with_amount(df: pl.DataFrame) -> pl.DataFrame:
    if "amount" not in df.columns:
        return df.with_columns((pl.col("close") * pl.col("volume")).alias("amount"))
    return df


def _intraday_bucket_index(elapsed: pl.Expr, minutes: int) -> pl.Expr:
    """分钟桶号：全程 Int64 向上取整，避免整除边界上的浮点 ceil 溢出。"""
    step_seconds = pl.lit(minutes * 60, dtype=pl.Int64)
    return ((elapsed + step_seconds - 1) // step_seconds).clip(lower_bound=1)


def resample_intraday(df: pl.DataFrame, minutes: int) -> pl.DataFrame:
    """把分钟 K 聚合成 5/15/30/60 分钟 K。

    A 股上午 09:30-11:30、下午 13:00-15:00 分开成桶, 不跨午休。
    分钟 K 的 datetime 按北京时间墙钟保存; 桶时间取桶结束时刻 (09:35/11:30/...)。
    """
    if df.is_empty():
        return df
    if minutes <= 1:
        return df

    required = {"datetime", "open", "high", "low", "close", "volume"}
    missing = required - set(df.columns)
    if missing:
        raise KronosDataError(f"分钟 K 缺少字段: {', '.join(sorted(missing))}")
    df = _with_amount(df.select(
        "datetime", "open", "high", "low", "close", "volume", "amount"
    ).sort("datetime"))

    seconds = (
        pl.col("datetime").dt.hour().cast(pl.Int64) * 3600
        + pl.col("datetime").dt.minute().cast(pl.Int64) * 60
        + pl.col("datetime").dt.second().cast(pl.Int64)
    )
    morning = (seconds >= _MORNING_OPEN) & (seconds <= _MORNING_CLOSE)
    afternoon = (seconds >= _AFTERNOON_OPEN) & (seconds <= _AFTERNOON_CLOSE)
    elapsed = (
        pl.when(morning).then(seconds - _MORNING_OPEN)
        .otherwise(seconds - _AFTERNOON_OPEN)
        .cast(pl.Int64)
    )
    bucket_index = _intraday_bucket_index(elapsed, minutes)
    bucket_seconds = (
        pl.when(morning).then(_MORNING_OPEN + bucket_index * minutes * 60)
        .otherwise(_AFTERNOON_OPEN + bucket_index * minutes * 60)
    )
    bucket = pl.datetime(
        year=pl.col("datetime").dt.year(),
        month=pl.col("datetime").dt.month(),
        day=pl.col("datetime").dt.day(),
        hour=(bucket_seconds // 3600).cast(pl.Int64),
        minute=((bucket_seconds % 3600) // 60).cast(pl.Int64),
        second=pl.lit(0).cast(pl.Int64),
    )

    return (
        df.filter(morning | afternoon)
        .with_columns(bucket.alias("_bucket"))
        .group_by("_bucket")
        .agg(
            pl.col("open").first().alias("open"),
            pl.col("high").max().alias("high"),
            pl.col("low").min().alias("low"),
            pl.col("close").last().alias("close"),
            pl.col("volume").sum().alias("volume"),
            pl.col("amount").sum().alias("amount"),
        )
        .sort("_bucket")
        .rename({"_bucket": "datetime"})
    )


def resample_daily_to_monthly(df: pl.DataFrame) -> pl.DataFrame:
    """日 K 聚合成月 K; 月线日期取该月最后一个交易日。"""
    if df.is_empty():
        return df
    required = {"date", "open", "high", "low", "close", "volume"}
    missing = required - set(df.columns)
    if missing:
        raise KronosDataError(f"日 K 缺少字段: {', '.join(sorted(missing))}")
    df = _with_amount(df.select(
        "date", "open", "high", "low", "close", "volume", "amount"
    ).sort("date"))
    return (
        df.with_columns(pl.col("date").dt.truncate("1mo").alias("_month"))
        .group_by("_month")
        .agg(
            pl.col("open").first().alias("open"),
            pl.col("high").max().alias("high"),
            pl.col("low").min().alias("low"),
            pl.col("close").last().alias("close"),
            pl.col("volume").sum().alias("volume"),
            pl.col("amount").sum().alias("amount"),
            pl.col("date").max().alias("date"),
        )
        .sort("_month")
        .drop("_month")
    )


# ================================================================
# 数据加载
# ================================================================


def _daily_bounds(timeframe: str, lookback: int) -> tuple[date, date]:
    end = cn_today()
    if timeframe == "1M":
        return end - timedelta(days=lookback * 32 + 120), end
    return end - timedelta(days=lookback * 2 + 60), end


def _weekday_sessions_between(after: date, through: date) -> int:
    """after 之后到 through(含)之间的工作日数; 用于新鲜度提示的交易日近似。"""
    if through <= after:
        return 0
    count = 0
    cursor = after + timedelta(days=1)
    while cursor <= through:
        if _is_weekday(cursor):
            count += 1
        cursor += timedelta(days=1)
    return count


def _market_latest_daily_date(repo) -> date | None:
    getter = getattr(repo, "latest_daily_date", None)
    if not callable(getter):
        return None
    try:
        value = getter()
    except Exception as exc:  # noqa: BLE001 - 读取失败时不阻断单次预测
        logger.info("Kronos 读取全市场最新日K日期失败: %s", exc)
        return None
    if isinstance(value, datetime):
        return value.date()
    return value if isinstance(value, date) else None


def _check_market_daily_freshness(repo, today: date) -> tuple[date | None, int]:
    latest = _market_latest_daily_date(repo)
    if latest is None:
        return None, 0
    lag = _weekday_sessions_between(latest, today)
    if lag > DAILY_STALE_LIMIT_SESSIONS:
        raise KronosDataError(
            f"日K数据落后 {lag} 个交易日，请先在数据页同步后再预测"
            f"（本地最新 {latest.isoformat()}）"
        )
    return latest, lag


def _intraday_dates(repo, asset_type: str, symbol: str, lookback: int, spec: TimeframeSpec) -> list[date]:
    """用日线日期确定需要读取的分钟分区; 日线缺失时退化为自然日扫描。"""
    days_needed = math.ceil(lookback / max(spec.bars_per_day, 1)) + 5
    end = cn_today()
    start = end - timedelta(days=days_needed * 2 + 20)
    try:
        daily = repo.get_daily_asset(asset_type, symbol, start, end, columns=["date"])
        if not daily.is_empty():
            values = sorted({v for v in daily["date"].to_list() if isinstance(v, date)})
            if values:
                # 日线只是索引: 保留最近的日线日期, 同时把日线末日至今天的自然日
                # 候选并进去, 避免日线停更 1~14 天时漏掉最新分钟分区。
                recent = values[-days_needed:]
                tail_end = max(end, values[-1])
                tail = [
                    values[-1] + timedelta(days=offset)
                    for offset in range(1, (tail_end - values[-1]).days + 1)
                ]
                return sorted(set(recent) | set(tail))
    except Exception as exc:  # noqa: BLE001 - 日线只是索引, 失败时回退分钟范围扫描
        logger.info("Kronos 读取分钟分区日期失败, 回退范围扫描: %s", exc)
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def _select_minute_columns(df: pl.DataFrame) -> pl.DataFrame:
    keep = ("datetime", "open", "high", "low", "close", "volume", "amount")
    if "amount" not in df.columns and {"close", "volume"} <= set(df.columns):
        df = df.with_columns((pl.col("close") * pl.col("volume")).alias("amount"))
    return df.select([column for column in keep if column in df.columns])


def load_history(repo, symbol: str, timeframe: str, lookback: int) -> tuple[list[dict[str, Any]], str]:
    """返回 (最近 N 根 K 线, 资产类型)。数据不足由调用方判断。"""
    spec = TIMEFRAMES[timeframe]
    asset_type = repo.resolve_asset_type(symbol)
    start, end = _daily_bounds(timeframe, lookback)
    if spec.intraday:
        days_needed = math.ceil(lookback / max(spec.bars_per_day, 1)) + 5
        start = end - timedelta(days=days_needed * 2 + 20)

    if spec.intraday:
        dates = _intraday_dates(repo, asset_type, symbol, lookback, spec)
        df = pl.DataFrame()
        if dates and hasattr(repo, "get_minute_by_dates"):
            try:
                df = repo.get_minute_by_dates([symbol], dates, asset_type)
            except Exception as exc:  # noqa: BLE001 - 分区路径不可用时回退范围扫描
                logger.info("Kronos 按日期读取分钟 K 失败, 回退范围扫描: %s", exc)
        if df.is_empty():
            df = repo.get_minute_range([symbol], start, end, asset_type)
        if df.is_empty():
            raise KronosDataError(
                f"{symbol} 没有 {spec.label} K 线数据; 请先在数据页同步分钟 K 后重试"
            )
        if "symbol" in df.columns:
            df = df.filter(pl.col("symbol") == symbol)
        df = _select_minute_columns(df)
        if spec.minutes and spec.minutes > 1:
            df = resample_intraday(df, spec.minutes)
        source = df
    else:
        df = repo.get_daily_asset(asset_type, symbol, start, end)
        if df.is_empty():
            raise KronosDataError(f"{symbol} 没有日 K 数据; 请先同步日 K 后重试")
        keep = [c for c in ("date", "open", "high", "low", "close", "volume", "amount") if c in df.columns]
        df = df.select(keep).sort("date")
        if timeframe == "1M":
            df = resample_daily_to_monthly(df)
        source = df

    if source.is_empty():
        raise KronosDataError(f"{symbol} 的 {spec.label} K 线为空")
    return _clean_rows(source.tail(lookback)), asset_type


def _clean_rows(df: pl.DataFrame) -> list[dict[str, Any]]:
    """清洗 OHLCV 并转成 JSON 安全的行; 时间列统一为 t。"""
    time_col = "datetime" if "datetime" in df.columns else "date"
    df = _with_amount(df)
    df = df.with_columns([
        pl.col("open").cast(pl.Float64),
        pl.col("high").cast(pl.Float64),
        pl.col("low").cast(pl.Float64),
        pl.col("close").cast(pl.Float64),
        pl.col("volume").cast(pl.Float64).fill_null(0.0).fill_nan(0.0).clip(lower_bound=0.0),
        pl.col("amount").cast(pl.Float64).fill_null(0.0).fill_nan(0.0).clip(lower_bound=0.0),
    ]).filter(pl.col("close").is_finite() & (pl.col("close") > 0))
    # 部分历史分钟 K 没有真实 open; 用当日收盘兜底, 避免整段被当成无数据。
    df = df.with_columns(
        pl.when(pl.col("open").is_finite() & (pl.col("open") > 0))
        .then(pl.col("open")).otherwise(pl.col("close")).alias("open")
    ).with_columns([
        pl.when(pl.col("high").is_finite()).then(pl.col("high"))
        .otherwise(pl.max_horizontal("open", "close")).alias("high"),
        pl.when(pl.col("low").is_finite() & (pl.col("low") > 0))
        .then(pl.col("low")).otherwise(pl.min_horizontal("open", "close")).alias("low"),
    ]).drop_nulls(["open", "high", "low", "close"])
    df = df.with_columns([
        pl.max_horizontal("open", "high", "low", "close").alias("high"),
        pl.min_horizontal("open", "high", "low", "close").alias("low"),
    ])

    out: list[dict[str, Any]] = []
    for row in df.select(
        time_col, "open", "high", "low", "close", "volume", "amount"
    ).to_dicts():
        raw_t = row.pop(time_col)
        t = raw_t.isoformat() if hasattr(raw_t, "isoformat") else str(raw_t)
        out.append({"t": t, **row})
    return out


# ================================================================
# 未来时间轴
# ================================================================


def _is_weekday(value: date) -> bool:
    return value.weekday() < 5


def _local_trading_days(data_dir: Path | None = None) -> set[date]:
    """本地日K分区目录名 = 已知交易日集合; 扫描失败返回空集。"""
    root = Path(data_dir or settings.data_dir) / "kline_daily"
    out: set[date] = set()
    try:
        for entry in root.iterdir():
            match = _DATE_DIR_RE.match(entry.name)
            if not match or not entry.is_dir():
                continue
            try:
                out.add(date.fromisoformat(match.group(1)))
            except ValueError:
                continue
    except OSError:
        return set()
    return out


def _future_trading_dates(
    start: date, needed: int, known_days: set[date], *, fallback_anchor: date,
) -> tuple[list[tuple[date, bool]], date | None]:
    """从 start(含)起取 needed 个交易日; 已知区间用真实分区, 其余工作日近似。"""
    if needed <= 0:
        return [], None
    known = sorted(known_days)
    known_set = set(known)
    known_min = known[0] if known else None
    known_max = known[-1] if known else None
    out: list[tuple[date, bool]] = []
    approx_after: date | None = None
    cursor = start
    while len(out) < needed:
        inside_known = (
            known_min is not None and known_max is not None
            and known_min <= cursor <= known_max
        )
        if inside_known:
            is_trading = cursor in known_set
            approximated = False
        else:
            is_trading = _is_weekday(cursor)
            approximated = True
        if is_trading:
            out.append((cursor, approximated))
            if approximated:
                approx_after = (
                    known_max
                    if known_max is not None and cursor > known_max
                    else fallback_anchor
                )
        cursor += timedelta(days=1)
    return out, approx_after


def future_timestamps_with_info(
    timeframe: str, last_t: str, count: int, *,
    known_days: set[date] | None = None,
) -> tuple[list[str], str, str | None]:
    """生成未来时间轴, 同时返回日历来源与近似起点。

    - 日线/分钟线: 本地 kline_daily 分区能覆盖的日期使用真实已知交易日;
      超出的未来日期按工作日近似 (不联网抓节假日表)。
    - 月线: 保持自然月末, 来源标记为 month_end。
    """
    spec = TIMEFRAMES[timeframe]
    if count <= 0:
        return [], ("month_end" if timeframe == "1M" else "local_known"), None

    if timeframe == "1M":
        cursor = datetime.fromisoformat(last_t).date().replace(day=1)
        out: list[str] = []
        while len(out) < count:
            cursor = (cursor + timedelta(days=32)).replace(day=1)
            month_end = cursor + timedelta(days=31)
            month_end = month_end.replace(day=1) - timedelta(days=1)
            out.append(month_end.isoformat())
        return out, "month_end", None

    known = set(known_days) if known_days is not None else _local_trading_days()

    if timeframe == "1d":
        last_date = datetime.fromisoformat(last_t).date()
        dates_info, approx_after = _future_trading_dates(
            last_date + timedelta(days=1), count, known, fallback_anchor=last_date,
        )
        out = [day.isoformat() for day, _approx in dates_info]
        source = "weekday_approx" if approx_after is not None else "local_known"
        return out, source, approx_after.isoformat() if approx_after is not None else None

    # 分钟线: 上午 09:30-11:30 / 下午 13:00-15:00 分别成桶
    last = datetime.fromisoformat(last_t)
    minutes = spec.minutes or 1
    morning_ends = [
        _MORNING_OPEN + i * minutes * 60 for i in range(1, _MORNING_MINUTES // minutes + 1)
    ]
    afternoon_ends = [
        _AFTERNOON_OPEN + i * minutes * 60 for i in range(1, _AFTERNOON_MINUTES // minutes + 1)
    ]
    sessions_per_day = len(morning_ends) + len(afternoon_ends)
    needed_dates = math.ceil(count / max(sessions_per_day, 1)) + 2
    dates_info, approx_after = _future_trading_dates(
        last.date(), needed_dates, known, fallback_anchor=last.date(),
    )
    out = []
    for day, _approx in dates_info:
        for seconds in morning_ends + afternoon_ends:
            moment = datetime.combine(day, dt_time()) + timedelta(seconds=seconds)
            if moment <= last:
                continue
            out.append(moment.isoformat(timespec="seconds"))
            if len(out) >= count:
                break
        if len(out) >= count:
            break
    source = "weekday_approx" if approx_after is not None else "local_known"
    return out, source, approx_after.isoformat() if approx_after is not None else None


def future_timestamps(
    timeframe: str, last_t: str, count: int, *,
    known_days: set[date] | None = None,
) -> list[str]:
    """生成未来时间轴 (兼容旧调用方, 不带日历来源信息)。"""
    return future_timestamps_with_info(timeframe, last_t, count, known_days=known_days)[0]


# ================================================================
# 模型与推理
# ================================================================


@dataclass
class _Engine:
    predictor: Any
    model_id: str
    tokenizer_id: str
    device: str
    model_revision: str = "unknown"
    tokenizer_revision: str = "unknown"


_ENGINE_LOCK = threading.Lock()
_INFER_LOCK = threading.Lock()
_ENGINE: _Engine | None = None
ENGINE_LOAD_FAILURE_COOLDOWN_SECONDS = 300
_ENGINE_LOAD_ERROR: str | None = None
_ENGINE_LAST_LOAD_ATTEMPT: datetime | None = None
_ENGINE_LAST_FAILURE_AT: float | None = None


def _requirements() -> tuple[bool, list[str]]:
    missing = [
        package for package in ("torch", "pandas", "einops", "huggingface_hub", "safetensors")
        if importlib.util.find_spec(package) is None
    ]
    return not missing, missing


def model_cache_dir(*, create: bool = True) -> Path:
    path = settings.data_dir / "kronos" / "hub"
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def _model_id() -> str:
    return os.environ.get("TSP_KRONOS_MODEL", DEFAULT_MODEL)


def _tokenizer_id() -> str:
    return os.environ.get("TSP_KRONOS_TOKENIZER", DEFAULT_TOKENIZER)


def _model_revision() -> str | None:
    return os.environ.get("TSP_KRONOS_REVISION", "").strip() or None


def _tokenizer_revision() -> str | None:
    return os.environ.get("TSP_KRONOS_TOKENIZER_REVISION", "").strip() or None


def _max_download_bytes() -> int:
    raw = os.environ.get("TSP_KRONOS_MAX_DOWNLOAD_BYTES", "").strip()
    if not raw:
        return KRONOS_MAX_DOWNLOAD_BYTES
    try:
        value = int(raw)
    except ValueError:
        logger.warning("TSP_KRONOS_MAX_DOWNLOAD_BYTES 不是整数, 使用默认上限: %s", raw)
        return KRONOS_MAX_DOWNLOAD_BYTES
    if value <= 0:
        logger.warning("TSP_KRONOS_MAX_DOWNLOAD_BYTES 必须为正数, 使用默认上限")
        return KRONOS_MAX_DOWNLOAD_BYTES
    return value


def _is_local_model_path(model_id: str) -> bool:
    expanded = Path(model_id).expanduser()
    if expanded.exists() or expanded.is_absolute():
        return True
    return model_id.startswith(("~", ".", "/", "\\"))


def _validate_repo_id(repo_id: str, role: str) -> None:
    if _is_local_model_path(repo_id):
        return
    if repo_id.startswith(_ALLOWED_HF_ORG_PREFIX) and ".." not in repo_id:
        return
    allow_any = os.environ.get("TSP_KRONOS_ALLOW_ANY_REPO", "").strip().lower()
    if allow_any in {"1", "true", "yes", "on"}:
        return
    raise KronosUnavailableError(
        f"Kronos {role} 仓库 ID 不在白名单内: {repo_id}; 默认只允许 "
        f"{_ALLOWED_HF_ORG_PREFIX} 下的仓库或本地目录; 如确认信任其他来源, "
        "请设置 TSP_KRONOS_ALLOW_ANY_REPO=1 后重启进程"
    )


def _check_download_size(path: Path, repo_id: str) -> None:
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise KronosUnavailableError(
            f"Kronos 下载文件大小读取失败 ({repo_id}, {path}): {exc}"
        ) from exc
    limit = _max_download_bytes()
    if size > limit:
        raise KronosUnavailableError(
            f"Kronos 模型文件超过下载体积上限: {repo_id} {path.name} "
            f"= {size} 字节, 上限 {limit} 字节（{limit / (1024 ** 3):.2f} GB）; "
            "可设置 TSP_KRONOS_MAX_DOWNLOAD_BYTES 调整"
        )


def _revision_from_path(path: Path) -> str | None:
    try:
        parts = path.expanduser().resolve().parts
    except OSError:
        parts = path.parts
    for part in reversed(parts):
        if _SHA_RE.fullmatch(part):
            return part.lower()
    return None


def _loaded_revision(path: Path, *, local: bool) -> str:
    try:
        if local:
            return _revision_from_path(path) or "local"
        sha = _revision_from_path(path)
        if sha:
            return sha
        return "local-cache" if path.exists() else "unknown"
    except Exception:  # noqa: BLE001 - 版本来源只是元数据, 不允许阻断加载
        return "unknown"


def _revision_for_status(model_id: str, revision: str | None, cache_dir: Path) -> str:
    """只读本地缓存元数据推断版本; 不访问网络, 失败返回 unknown。"""
    try:
        local = Path(model_id).expanduser()
        if _is_local_model_path(model_id):
            if not local.is_dir():
                return "unknown"
            return _revision_from_path(local) or "local"
        repo_dir = Path(cache_dir) / ("models--" + model_id.replace("/", "--"))
        if not repo_dir.exists():
            return "unknown"
        refs = repo_dir / "refs"
        ref_path = refs / (revision or "main")
        if ref_path.is_file():
            value = ref_path.read_text(encoding="utf-8").strip()
            if _SHA_RE.fullmatch(value):
                return value.lower()
        snapshots = repo_dir / "snapshots"
        if snapshots.is_dir():
            if revision and _SHA_RE.fullmatch(revision) and (snapshots / revision).is_dir():
                return revision.lower()
            sha_dirs = sorted(
                part.name for part in snapshots.iterdir()
                if part.is_dir() and _SHA_RE.fullmatch(part.name)
            )
            if len(sha_dirs) == 1:
                return sha_dirs[0].lower()
        return "local-cache"
    except Exception:  # noqa: BLE001 - 状态推断失败不影响 /status
        return "unknown"


def _device() -> str:
    explicit = os.environ.get("TSP_KRONOS_DEVICE", "").strip()
    if explicit:
        return explicit
    try:
        import torch

        if torch.cuda.is_available():
            return "cuda:0"
        if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
            return "mps"
    except Exception:  # noqa: BLE001 - 仅设备探测, 导入失败由依赖检查负责
        pass
    return "cpu"


def _download_hf_file(
    repo_id: str, filename: str, cache_dir: Path, *, revision: str | None = None,
) -> Path:
    """从本地 HF 缓存或远程下载单个文件; 本地命中时不访问网络。"""
    from huggingface_hub import hf_hub_download

    try:
        path = hf_hub_download(
            repo_id=repo_id,
            filename=filename,
            revision=revision,
            cache_dir=str(cache_dir),
            local_files_only=True,
        )
        return Path(path)
    except Exception as exc:  # noqa: BLE001 - 缓存未命中才需要联网下载
        logger.info("Kronos 本地缓存未命中, 尝试下载 %s/%s: %s", repo_id, filename, exc)
    try:
        path = hf_hub_download(
            repo_id=repo_id,
            filename=filename,
            revision=revision,
            cache_dir=str(cache_dir),
        )
    except Exception as exc:
        raise KronosUnavailableError(
            f"Kronos 权重下载失败 ({repo_id}/{filename}): {exc}"
        ) from exc
    return Path(path)


def _read_model_config(path: Path, source: str) -> dict[str, Any]:
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise KronosUnavailableError(
            f"Kronos config.json 读取失败 ({source}, {path}): {exc}"
        ) from exc
    if not isinstance(config, dict):
        raise KronosUnavailableError(f"Kronos config.json 必须是 JSON 对象 ({source}, {path})")
    return config


def _filter_model_config(cls, config: dict[str, Any], source: str) -> dict[str, Any]:
    """按 __init__ 签名过滤 config 未知键, 并对缺失必填字段给出明确错误。"""
    params = inspect.signature(cls.__init__).parameters
    allows_kwargs = any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values())
    allowed = {
        name for name, param in params.items()
        if name != "self" and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
    }
    unknown = sorted(key for key in config if key not in allowed)
    if unknown and not allows_kwargs:
        logger.warning(
            "Kronos %s config.json 忽略未知字段: %s",
            source, ", ".join(unknown[:10]),
        )
    filtered = dict(config) if allows_kwargs else {
        key: value for key, value in config.items() if key in allowed
    }
    required = [
        name for name, param in params.items()
        if name != "self"
        and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
        and param.default is inspect.Parameter.empty
    ]
    missing = [name for name in required if name not in filtered]
    if missing:
        raise KronosUnavailableError(
            f"Kronos 模型配置缺少字段 ({source}): {', '.join(missing)}"
        )
    return filtered


def _instantiate_model(cls, config: dict[str, Any], source: str):
    filtered = _filter_model_config(cls, config, source)
    try:
        return cls(**filtered)
    except KronosUnavailableError:
        raise
    except Exception as exc:
        raise KronosUnavailableError(
            f"Kronos 模型初始化失败 ({source}): {exc}"
        ) from exc


def _safetensors_load_file(path: str):
    from safetensors.torch import load_file

    return load_file(path)


def _load_safetensors_weights(path: Path, source: str) -> dict[str, Any]:
    try:
        state_dict = _safetensors_load_file(str(path))
    except Exception as exc:
        raise KronosUnavailableError(
            f"Kronos 权重文件读取失败 ({source}, {path}): {exc}"
        ) from exc
    if not isinstance(state_dict, dict):
        raise KronosUnavailableError(f"Kronos 权重格式无效 ({source}, {path})")
    return state_dict


def _load_state_dict_strict(model, state_dict: dict[str, Any], source: str) -> None:
    expected_keys = set(model.state_dict().keys())
    checkpoint_keys = set(state_dict.keys())
    missing = sorted(expected_keys - checkpoint_keys)
    unexpected = sorted(checkpoint_keys - expected_keys)
    if missing or unexpected:
        raise KronosUnavailableError(
            f"Kronos 权重与模型结构不匹配 ({source}): 缺失 {len(missing)} 个键, "
            f"多余 {len(unexpected)} 个键; "
            f"缺失示例: {', '.join(missing[:5]) or '无'}; "
            f"多余示例: {', '.join(unexpected[:5]) or '无'}"
        )
    try:
        model.load_state_dict(state_dict, strict=True)
    except Exception as exc:
        raise KronosUnavailableError(
            f"Kronos 权重加载失败 ({source}): {exc}"
        ) from exc


def _load_pretrained_tracked(
    cls, model_id: str, cache_dir: Path, *, revision: str | None = None,
    role: str = "model",
) -> tuple[Any, str]:
    """兼容 HF 仓库 ID 与本地目录; 返回 (model, 实际使用版本)。"""
    _validate_repo_id(model_id, role)
    local = Path(model_id).expanduser()
    if _is_local_model_path(model_id):
        if not local.is_dir():
            raise KronosUnavailableError(f"Kronos 本地模型目录不存在: {local}")
        source = str(local)
        config = _read_model_config(local / "config.json", source)
        model = _instantiate_model(cls, config, source)
        state_dict = _load_safetensors_weights(local / "model.safetensors", source)
        _load_state_dict_strict(model, state_dict, source)
        return model, _loaded_revision(local, local=True)
    source = model_id
    config_path = _download_hf_file(
        model_id, "config.json", cache_dir, revision=revision,
    )
    _check_download_size(config_path, model_id)
    weights_path = _download_hf_file(
        model_id, "model.safetensors", cache_dir, revision=revision,
    )
    _check_download_size(weights_path, model_id)
    config = _read_model_config(config_path, source)
    model = _instantiate_model(cls, config, source)
    state_dict = _load_safetensors_weights(weights_path, source)
    _load_state_dict_strict(model, state_dict, source)
    resolved_revision = (
        _revision_from_path(weights_path)
        or _revision_from_path(config_path)
        or _loaded_revision(weights_path, local=False)
    )
    return model, resolved_revision


def _load_pretrained(
    cls, model_id: str, cache_dir: Path, *, revision: str | None = None,
    role: str = "model",
):
    """兼容旧调用方: 返回已严格加载的模型, 不返回解析后的版本元数据。"""
    model, _resolved = _load_pretrained_tracked(
        cls, model_id, cache_dir, revision=revision, role=role,
    )
    return model


def reset_engine() -> None:
    """测试钩子: 清空进程级模型单例与加载失败冷却状态。"""
    global _ENGINE, _ENGINE_LOAD_ERROR, _ENGINE_LAST_LOAD_ATTEMPT, _ENGINE_LAST_FAILURE_AT
    with _ENGINE_LOCK:
        _ENGINE = None
        _ENGINE_LOAD_ERROR = None
        _ENGINE_LAST_LOAD_ATTEMPT = None
        _ENGINE_LAST_FAILURE_AT = None


def _record_engine_failure(reason: str) -> None:
    global _ENGINE_LOAD_ERROR, _ENGINE_LAST_FAILURE_AT
    _ENGINE_LOAD_ERROR = reason
    _ENGINE_LAST_FAILURE_AT = time.monotonic()


def _get_engine() -> _Engine:
    global _ENGINE, _ENGINE_LOAD_ERROR, _ENGINE_LAST_LOAD_ATTEMPT, _ENGINE_LAST_FAILURE_AT
    if _ENGINE is not None:
        return _ENGINE
    if _ENGINE_LOAD_ERROR is not None and _ENGINE_LAST_FAILURE_AT is not None:
        elapsed = time.monotonic() - _ENGINE_LAST_FAILURE_AT
        remaining = ENGINE_LOAD_FAILURE_COOLDOWN_SECONDS - elapsed
        if remaining > 0:
            wait_seconds = max(1, math.ceil(remaining))
            raise KronosUnavailableError(
                f"Kronos 模型加载失败（冷却中，{wait_seconds}s 后可重试）: "
                f"{_ENGINE_LOAD_ERROR}"
            )
    # 首次加载可能持续数十秒到数分钟; 不阻塞其他请求线程, 让后来者明确重试。
    if not _ENGINE_LOCK.acquire(blocking=False):
        raise KronosUnavailableError("Kronos 模型正在首次加载, 请稍后重试")
    try:
        if _ENGINE is not None:
            return _ENGINE
        _ENGINE_LAST_LOAD_ATTEMPT = datetime.now(UTC)
        try:
            available, missing = _requirements()
            if not available:
                raise KronosUnavailableError(
                    "Kronos 运行依赖未安装: "
                    + ", ".join(missing)
                    + "; 在 backend 目录执行 `uv sync --extra kronos` 后重启进程"
                    "（模型为进程级单例，TSP_KRONOS_MODEL 等环境变量修改后也需重启生效）"
                )
            import torch  # noqa: F401 - 显式确认 torch 可导入

            from app.kronos.model import Kronos, KronosPredictor, KronosTokenizer

            cache_dir = model_cache_dir()
            model_id = _model_id()
            tokenizer_id = _tokenizer_id()
            tokenizer, tokenizer_revision = _load_pretrained_tracked(
                KronosTokenizer, tokenizer_id, cache_dir,
                revision=_tokenizer_revision(), role="tokenizer",
            )
            model, model_revision = _load_pretrained_tracked(
                Kronos, model_id, cache_dir,
                revision=_model_revision(), role="model",
            )
            # tokenizer 的 TransformerBlock/FeedForward 含 dropout; 推理路径
            # auto_regressive_inference 已在 torch.no_grad() 下调用 encode/decode。
            tokenizer.eval()
            model.eval()
            device = _device()
            predictor = KronosPredictor(model, tokenizer, device=device, max_context=MAX_CONTEXT)
            _ENGINE = _Engine(
                predictor, model_id, tokenizer_id, device,
                model_revision=model_revision,
                tokenizer_revision=tokenizer_revision,
            )
            _ENGINE_LOAD_ERROR = None
            _ENGINE_LAST_FAILURE_AT = None
            logger.info(
                "Kronos 模型已加载: model=%s@%s tokenizer=%s@%s device=%s",
                model_id, model_revision, tokenizer_id, tokenizer_revision, device,
            )
            return _ENGINE
        except KronosUnavailableError as exc:
            _record_engine_failure(str(exc))
            raise
        except Exception as exc:
            logger.exception("Kronos 模型加载失败")
            message = f"Kronos 模型加载失败: {exc}"
            _record_engine_failure(message)
            raise KronosUnavailableError(message) from exc
    finally:
        _ENGINE_LOCK.release()


def engine_status() -> dict[str, Any]:
    deps_available, missing = _requirements()
    engine = _ENGINE
    load_error = _ENGINE_LOAD_ERROR if engine is None else None
    last_attempt = _ENGINE_LAST_LOAD_ATTEMPT
    model_id = _model_id()
    tokenizer_id = _tokenizer_id()
    cache_dir = model_cache_dir(create=False)
    available = bool(deps_available and load_error is None)
    if missing:
        reason = "未安装: " + ", ".join(missing)
    elif load_error is not None:
        reason = f"最近加载失败: {load_error}"
    else:
        reason = None
    status: dict[str, Any] = {
        "available": available,
        "reason": reason,
        "model": model_id,
        "tokenizer": tokenizer_id,
        "model_revision": (
            engine.model_revision if engine
            else _revision_for_status(model_id, _model_revision(), cache_dir)
        ),
        "tokenizer_revision": (
            engine.tokenizer_revision if engine
            else _revision_for_status(tokenizer_id, _tokenizer_revision(), cache_dir)
        ),
        "cache_dir": str(cache_dir),
        "loaded": engine is not None,
        "device": engine.device if engine else None,
        "load_error": load_error,
        "last_load_attempt": (
            last_attempt.astimezone(UTC).isoformat() if last_attempt else None
        ),
    }
    if deps_available:
        try:
            import torch

            status["torch"] = torch.__version__
            status["cuda"] = bool(torch.cuda.is_available())
        except Exception as exc:  # noqa: BLE001 - 状态接口不因探测失败而不可用
            status["torch_error"] = str(exc)
    return status


def _revisions_for_response(engine: _Engine | None) -> tuple[str, str]:
    if engine is not None:
        return engine.model_revision, engine.tokenizer_revision
    cache_dir = model_cache_dir(create=False)
    return (
        _revision_for_status(_model_id(), _model_revision(), cache_dir),
        _revision_for_status(_tokenizer_id(), _tokenizer_revision(), cache_dir),
    )


def _repair_forecast(values: list[float]) -> list[float]:
    """只做非负与 OHLC 一致性修正, 不做涨跌停裁剪 (避免伪装成交易所约束)。"""
    out: list[float] = []
    for value in values:
        try:
            number = float(value)
        except (TypeError, ValueError):
            number = 0.0
        out.append(number if math.isfinite(number) else 0.0)
    return out


def _validate_forecast_length(forecast: list[dict[str, Any]], expected: int) -> None:
    if len(forecast) != expected:
        raise KronosUnavailableError(
            f"Kronos 模型输出长度不匹配: 期望 {expected} 根, 实际 {len(forecast)} 根"
        )


def _forecast_rows(pred_df, timestamps: list[str]) -> list[dict[str, Any]]:
    values = pred_df[["open", "high", "low", "close", "volume", "amount"]].to_numpy().tolist()
    _validate_forecast_length(values, len(timestamps))
    rows: list[dict[str, Any]] = []
    for timestamp, item in zip(timestamps, values, strict=True):
        open_, high, low, close, volume, amount = _repair_forecast(item)
        # 模型输出可能破坏 OHLC 关系; 只修正到可绘制的合法 K 线, 不做涨跌停裁剪。
        open_ = max(open_, MIN_FORECAST_PRICE)
        close = max(close, MIN_FORECAST_PRICE)
        high = max(high, open_, close, MIN_FORECAST_PRICE)
        low = min(max(low, MIN_FORECAST_PRICE), open_, close, high)
        high = max(high, low)
        rows.append({
            "t": timestamp,
            "open": round(open_, 4),
            "high": round(high, 4),
            "low": round(low, 4),
            "close": round(close, 4),
            "volume": round(max(volume, 0.0), 2),
            "amount": round(max(amount, 0.0), 2),
        })
    return rows


def _instrument_meta(
    repo, symbol: str, asset_type: str,
) -> tuple[str | None, date | None]:
    """从仓库 instruments 入口取展示名称与上市日 (失败只降级元数据)。"""
    name: str | None = None
    listing_date: date | None = None
    getter = getattr(repo, "get_instruments_asset", None)
    if callable(getter):
        try:
            instruments = getter(asset_type)
            if (
                isinstance(instruments, pl.DataFrame)
                and not instruments.is_empty()
                and "symbol" in instruments.columns
            ):
                columns = [
                    column
                    for column in ("symbol", "name", "listing_date")
                    if column in instruments.columns
                ]
                hit = (
                    instruments.filter(pl.col("symbol") == symbol)
                    .select(columns)
                    .head(1)
                )
                if not hit.is_empty():
                    row = hit.to_dicts()[0]
                    raw_name = row.get("name")
                    if raw_name is not None and str(raw_name).strip():
                        name = str(raw_name)
                    listing_date = parse_listing_date(row.get("listing_date"))
        except Exception as exc:  # noqa: BLE001 - 维表读取失败不阻断预测
            logger.info("Kronos 读取 instruments 元数据失败: %s", exc)
    if name is None:
        try:
            name = repo.get_name_map([symbol]).get(symbol)
        except Exception as exc:  # noqa: BLE001 - 名称只是展示, 失败不阻断预测
            logger.info("Kronos 读取标的名称失败: %s", exc)
    return name, listing_date


def _limits_to_percent(limits: list[float | None]) -> list[float | None]:
    return [round(value * 100.0, 2) if value is not None else None for value in limits]


def _summarize_limit_pct(limits_pct: list[float | None]) -> float | None:
    values = [value for value in limits_pct if value is not None]
    return max(values) if values else None


def _clip_daily_forecast(
    forecast: list[dict[str, Any]], previous_close: float, symbol: str, asset_type: str,
    *, name: str | None = None, listing_date: date | None = None,
) -> tuple[list[dict[str, Any]], list[float | None], bool]:
    """日线预测按逐日适用涨跌停上限做近似修正。

    Kronos 是零样本生成模型, 单根日 K 可能给出超过交易所限制的跳空。规则复用
    price_limits: 逐 bar 按交易日取限幅 (含 ST 日期分界), 上市初期无涨跌幅窗口
    跳过裁剪, 指数豁免。使用前复权价格计算名义涨跌幅, 除权日附近是近似值。
    """
    if asset_type not in ("stock", "etf"):
        return forecast, [None] * len(forecast), False
    is_risk_warning = asset_type == "stock" and is_risk_warning_name(name)
    prev = previous_close
    clipped = False
    limits: list[float | None] = []
    out: list[dict[str, Any]] = []
    for row in forecast:
        trade_date = date.fromisoformat(str(row["t"])[:10])
        if is_no_limit_day(symbol, listing_date, trade_date):
            limits.append(None)
            prev = float(row["close"])
            out.append(row)
            continue
        limit = price_limit_pct(symbol, trade_date, is_risk_warning=is_risk_warning)
        limits.append(limit)
        upper = prev * (1.0 + limit)
        lower = prev * (1.0 - limit)
        open_, high, low, close = (float(row[key]) for key in ("open", "high", "low", "close"))
        if any(value > upper or value < lower for value in (open_, high, low, close)):
            clipped = True
        open_ = min(max(open_, lower), upper)
        close = min(max(close, lower), upper)
        high = min(max(high, open_, close), upper)
        low = max(min(low, open_, close), lower)
        high = max(high, low)
        prev = close
        out.append({
            **row,
            "open": round(open_, 4),
            "high": round(high, 4),
            "low": round(low, 4),
            "close": round(close, 4),
        })
    return out, limits, clipped


def _run_inference(bars: list[dict[str, Any]], timestamps: list[str], pred_len: int,
                   temperature: float, top_p: float, sample_count: int,
                   seed: int | None = None) -> list[dict[str, Any]]:
    import pandas as pd

    engine = _get_engine()
    frame = pd.DataFrame({
        "open": [b["open"] for b in bars],
        "high": [b["high"] for b in bars],
        "low": [b["low"] for b in bars],
        "close": [b["close"] for b in bars],
        "volume": [b["volume"] for b in bars],
        "amount": [b["amount"] for b in bars],
    })
    x_timestamp = pd.Series(pd.to_datetime([b["t"] for b in bars]))
    y_timestamp = pd.Series(pd.to_datetime(timestamps))
    with _INFER_LOCK:
        if seed is not None:
            import torch

            torch.manual_seed(seed)
        pred_df = engine.predictor.predict(
            df=frame,
            x_timestamp=x_timestamp,
            y_timestamp=y_timestamp,
            pred_len=pred_len,
            T=temperature,
            top_p=top_p,
            sample_count=sample_count,
            verbose=False,
        )
    return _forecast_rows(pred_df, timestamps)


# ================================================================
# 量价指标与解读
# ================================================================


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _std_pct(values: list[float]) -> float | None:
    if len(values) < 2:
        return None
    mean = sum(values) / len(values)
    variance = sum((v - mean) ** 2 for v in values) / len(values)
    return math.sqrt(variance) * 100.0


def _returns(closes: list[float]) -> list[float]:
    return [
        closes[i] / closes[i - 1] - 1.0
        for i in range(1, len(closes))
        if closes[i - 1] > 0
    ]


def _slope_pct(closes: list[float], base: float) -> float | None:
    if len(closes) < 2 or base <= 0:
        return None
    n = len(closes)
    x_mean = (n - 1) / 2.0
    y_mean = sum(closes) / n
    denominator = sum((i - x_mean) ** 2 for i in range(n))
    if denominator == 0:
        return None
    slope = sum((i - x_mean) * (value - y_mean) for i, value in enumerate(closes)) / denominator
    return slope / base * 100.0


def _max_drawdown_pct(closes: list[float]) -> float | None:
    if not closes:
        return None
    peak = closes[0]
    worst = 0.0
    for close in closes:
        peak = max(peak, close)
        if peak > 0:
            worst = min(worst, close / peak - 1.0)
    return worst * 100.0


def _volume_state(ratio: float | None) -> str:
    if ratio is None:
        return "量能未知"
    if ratio >= 1.2:
        return "放量"
    if ratio <= 0.8:
        return "缩量"
    return "平量"


def compute_metrics(history: list[dict[str, Any]], forecast: list[dict[str, Any]]) -> dict[str, Any]:
    if not history or not forecast:
        return {}
    hist_close = [float(b["close"]) for b in history]
    fore_close = [float(b["close"]) for b in forecast]
    last_close = hist_close[-1]
    forecast_close = fore_close[-1]
    change = forecast_close / last_close - 1.0 if last_close > 0 else None
    direction = "上涨" if change is not None and change > 0.01 else (
        "下跌" if change is not None and change < -0.01 else "震荡"
    )
    recent_volume = [float(b["volume"]) for b in history[-min(5, len(history)):]]
    forecast_volume = [float(b["volume"]) for b in forecast[:min(5, len(forecast))]]
    hist_avg_volume = _mean(recent_volume)
    fore_avg_volume = _mean(forecast_volume)
    volume_ratio = (
        fore_avg_volume / hist_avg_volume
        if hist_avg_volume and hist_avg_volume > 0 and fore_avg_volume is not None
        else None
    )
    hist_returns = _returns(hist_close[-min(20, len(hist_close)):])
    fore_returns = _returns(fore_close)
    highs = [float(b["high"]) for b in forecast]
    lows = [float(b["low"]) for b in forecast]
    up_bars = sum(1 for b in forecast if float(b["close"]) >= float(b["open"]))
    return {
        "last_close": round(last_close, 4),
        "forecast_close": round(forecast_close, 4),
        "change_abs": round(forecast_close - last_close, 4),
        "change_pct": round(change * 100.0, 2) if change is not None else None,
        "forecast_high": round(max(highs), 4),
        "forecast_low": round(min(lows), 4),
        "forecast_high_pct": round((max(highs) / last_close - 1.0) * 100.0, 2) if last_close > 0 else None,
        "forecast_low_pct": round((min(lows) / last_close - 1.0) * 100.0, 2) if last_close > 0 else None,
        "max_drawdown_pct": round(_max_drawdown_pct(fore_close), 2) if _max_drawdown_pct(fore_close) is not None else None,
        "hist_vol_pct": round(_std_pct(hist_returns), 2) if _std_pct(hist_returns) is not None else None,
        "forecast_vol_pct": round(_std_pct(fore_returns), 2) if _std_pct(fore_returns) is not None else None,
        "volume_ratio": round(volume_ratio, 2) if volume_ratio is not None else None,
        "volume_state": _volume_state(volume_ratio),
        "direction": direction,
        "up_bars": up_bars,
        "down_bars": len(forecast) - up_bars,
        "slope_pct": round(_slope_pct(fore_close, last_close), 3) if _slope_pct(fore_close, last_close) is not None else None,
    }


def build_analysis(
    metrics: dict[str, Any], timeframe: str, count: int, *,
    asset_type: str | None = None,
    stale_sessions: int = 0,
    last_bar_date: str | None = None,
    calendar_source: str | None = None,
    calendar_approx_after: str | None = None,
) -> list[str]:
    label = TIMEFRAMES[timeframe].label
    if not metrics:
        return []
    lines: list[str] = []
    change_pct = metrics.get("change_pct")
    if change_pct is not None:
        lines.append(
            f"未来 {count} 根{label}的预测收盘为 {metrics['forecast_close']:.2f}, "
            f"相对最新收盘 {metrics['last_close']:.2f} 变化 {change_pct:+.2f}%。"
        )
    high_pct = metrics.get("forecast_high_pct")
    low_pct = metrics.get("forecast_low_pct")
    if high_pct is not None and low_pct is not None:
        lines.append(
            f"预测区间最高 {metrics['forecast_high']:.2f} ({high_pct:+.2f}%), "
            f"最低 {metrics['forecast_low']:.2f} ({low_pct:+.2f}%)。"
        )
    volume_ratio = metrics.get("volume_ratio")
    if volume_ratio is not None:
        if abs(volume_ratio - 1.0) < 0.005:
            volume_text = "与最近 5 根均量基本持平"
        else:
            volume_text = (
                f"较最近 5 根{label}均量{'放大' if volume_ratio > 1 else '缩减'} "
                f"{abs(volume_ratio - 1) * 100:.1f}%"
            )
        lines.append(
            f"预测量能{volume_text}, 量价组合为「{metrics['volume_state']}{metrics['direction']}」。"
        )
    hist_vol = metrics.get("hist_vol_pct")
    fore_vol = metrics.get("forecast_vol_pct")
    if hist_vol is not None and fore_vol is not None:
        if abs(fore_vol - hist_vol) < 0.005:
            vol_text = "与最近 20 根历史波动率基本持平"
        else:
            vol_text = (
                f"{'高于' if fore_vol > hist_vol else '低于'}最近 20 根历史波动率 {hist_vol:.2f}%"
            )
        lines.append(f"预测逐根波动率 {fore_vol:.2f}%, {vol_text}。")
    drawdown = metrics.get("max_drawdown_pct")
    if drawdown is not None:
        lines.append(f"预测路径内部最大回撤 {drawdown:.2f}%, 可作为路径风险的参考。")
    if timeframe == "1d" and asset_type in ("stock", "etf"):
        limits_pct = metrics.get("price_limit_pct_by_bar")
        if isinstance(limits_pct, list) and limits_pct:
            unique_limits = sorted({value for value in limits_pct if value is not None})
            no_limit_count = sum(1 for value in limits_pct if value is None)
            if not unique_limits:
                lines.append(
                    "本次预测日期处于无涨跌幅限制窗口，未施加单日涨跌停限制。"
                )
            else:
                if len(unique_limits) == 1:
                    limit_text = f"±{unique_limits[0]:.2f}%"
                else:
                    joined = "、".join(f"±{value:.2f}%" for value in unique_limits)
                    limit_text = f"逐日适用上限（{joined}）"
                if metrics.get("limit_clipped"):
                    lines.append(
                        f"模型原始输出存在超出单日涨跌停的价格, 已按 {limit_text} 近似修正; "
                        "修正后的方向与幅度可能已偏离原始采样。"
                    )
                else:
                    lines.append(
                        f"日线预测已按 {limit_text} 的单日涨跌停上限校验。"
                    )
                if no_limit_count:
                    lines.append(
                        f"其中 {no_limit_count} 根处于无涨跌幅限制窗口，未施加单日涨跌停限制。"
                    )
    if stale_sessions > 0 and last_bar_date:
        lines.append(
            f"最后一根 K 线日期为 {last_bar_date}，其后 {stale_sessions} 个交易日无新数据。"
        )
    if calendar_source == "weekday_approx" and calendar_approx_after:
        lines.append(
            f"未接入节假日日历，{calendar_approx_after} 之后的日期为工作日近似，可能包含休市日。"
        )
    lines.append(
        f"预测 K 线中 {metrics['up_bars']} 根收阳、{metrics['down_bars']} 根收阴; "
        "Kronos 为生成式模型, 多路径采样后再平均, 本结果不是概率保证。"
    )
    return lines


# ================================================================
# 历史区间准确率回测
# ================================================================

MAX_BACKTEST_WINDOWS = 120
MAX_BACKTEST_STEPS = 20
DEFAULT_BACKTEST_WINDOWS = 40


def _load_backtest_bars(
    repo, symbol: str, start_date: date, end_date: date, lookback: int,
) -> tuple[list[dict[str, Any]], str]:
    """读取回测用的原始日 K。

    不能用 enriched 前复权序列: 前复权因子包含评估区间之后的除权事件, 会让历史
    回测产生未来函数。原始 OHLC 来自回测专用仓库入口, 量额沿用 enriched 原始单位。
    """
    asset_type = repo.resolve_asset_type(symbol)
    if asset_type != "stock":
        raise KronosDataError("历史准确率回测暂支持 A 股正股; ETF/指数请使用单次预测")
    context_start = start_date - timedelta(days=lookback * 2 + 90)
    try:
        raw = repo.get_backtest_raw_daily([symbol], context_start, end_date)
    except Exception as exc:
        raise KronosDataError(f"{symbol} 原始日 K 读取失败: {exc}") from exc
    if raw.is_empty():
        raise KronosDataError(
            f"{symbol} 在 {context_start} ~ {end_date} 没有原始日 K; 请先同步行情"
        )
    raw = raw.filter(pl.col("symbol") == symbol)
    if raw.is_empty():
        raise KronosDataError(f"{symbol} 没有原始日 K")

    volume = pl.DataFrame()
    try:
        volume = repo.get_daily_asset(
            "stock", symbol, context_start, end_date, columns=["date", "volume", "amount"],
        )
    except Exception as exc:  # noqa: BLE001 - 量额缺失时仍可用 OHLC 回测, 量能指标降级
        logger.info("Kronos 回测量额读取失败, 量能指标降级: %s", exc)
    if not volume.is_empty():
        raw = raw.join(volume, on="date", how="left")
    else:
        raw = raw.with_columns([
            pl.lit(0.0).alias("volume"),
            pl.lit(0.0).alias("amount"),
        ])

    frame = raw.select([
        pl.col("date"),
        pl.col("raw_open").alias("open"),
        pl.col("raw_high").alias("high"),
        pl.col("raw_low").alias("low"),
        pl.col("raw_close").alias("close"),
        pl.col("volume").fill_null(0.0).cast(pl.Float64),
        pl.col("amount").fill_null(pl.col("raw_close") * pl.col("volume")).cast(pl.Float64),
    ]).sort("date")

    bars = _clean_rows(frame)
    if not bars:
        raise KronosDataError(f"{symbol} 原始日 K 清洗后为空")
    return bars, asset_type


def _candidate_origins(
    bars: list[dict[str, Any]], start_date: date, end_date: date,
    lookback: int, pred_len: int, step: int, max_windows: int,
) -> tuple[list[int], int, bool]:
    dates = [date.fromisoformat(bar["t"][:10]) for bar in bars]
    candidates = [
        index for index in range(lookback - 1, len(bars) - pred_len)
        if dates[index] >= start_date and dates[index + pred_len] <= end_date
    ]
    if not candidates:
        raise KronosDataError(
            "评估区间内没有可用的预测窗口; 请检查区间长度、上下文根数和预测根数"
        )
    selected = candidates[::max(step, 1)]
    sampled = False
    if len(selected) > max_windows:
        sampled = True
        if max_windows == 1:
            selected = [selected[len(selected) // 2]]
        else:
            positions = [
                round(i * (len(selected) - 1) / (max_windows - 1))
                for i in range(max_windows)
            ]
            selected = [selected[i] for i in sorted(set(positions))]
    return selected, len(candidates), sampled


def _pearson(xs: list[float], ys: list[float]) -> float | None:
    if len(xs) < 2 or len(xs) != len(ys):
        return None
    mean_x = sum(xs) / len(xs)
    mean_y = sum(ys) / len(ys)
    covariance = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=False))
    var_x = sum((x - mean_x) ** 2 for x in xs)
    var_y = sum((y - mean_y) ** 2 for y in ys)
    if var_x <= 0 or var_y <= 0:
        return None
    return covariance / math.sqrt(var_x * var_y)


def _progress_window_summary(window: dict[str, Any]) -> dict[str, Any]:
    """进度事件只需要窗口关键指标，不重复传输完整预测/实际 K 线。"""
    return {
        key: value
        for key, value in window.items()
        if key not in ("forecast", "actual")
    }


def _window_metrics(
    forecast: list[dict[str, Any]], actual: list[dict[str, Any]], origin_close: float,
) -> dict[str, Any]:
    if not forecast:
        raise KronosUnavailableError("Kronos 回测预测为空, 无法计算窗口指标")
    if not actual:
        raise KronosDataError("回测实际 K 线为空, 无法计算窗口指标")
    if len(forecast) != len(actual):
        raise KronosUnavailableError(
            f"Kronos 回测预测长度与实际长度不匹配: 期望 {len(actual)} 根, 实际 {len(forecast)} 根"
        )
    pred_close = [float(bar["close"]) for bar in forecast]
    actual_close = [float(bar["close"]) for bar in actual]
    errors = [abs(pred - real) for pred, real in zip(pred_close, actual_close, strict=False)]
    baseline_errors = [abs(origin_close - real) for real in actual_close]
    ape = [
        abs(pred / real - 1.0) * 100.0
        for pred, real in zip(pred_close, actual_close, strict=False)
        if real > 0
    ]
    baseline_ape = [
        abs(origin_close / real - 1.0) * 100.0
        for real in actual_close
        if real > 0
    ]
    volume_ape = [
        abs(float(pred["volume"]) / float(real["volume"]) - 1.0) * 100.0
        for pred, real in zip(forecast, actual, strict=False)
        if float(real["volume"]) > 0
    ]

    predicted_return = pred_close[-1] / origin_close - 1.0 if origin_close > 0 else None
    actual_return = actual_close[-1] / origin_close - 1.0 if origin_close > 0 else None
    direction_hit = None
    if predicted_return is not None and actual_return is not None:
        direction_hit = (predicted_return >= 0) == (actual_return >= 0)

    bar_hits = 0
    for index in range(len(pred_close)):
        pred_prev = origin_close if index == 0 else pred_close[index - 1]
        real_prev = origin_close if index == 0 else actual_close[index - 1]
        if (pred_close[index] >= pred_prev) == (actual_close[index] >= real_prev):
            bar_hits += 1

    return {
        "origin_date": forecast[0]["t"] if forecast else None,
        "target_end_date": actual[-1]["t"],
        "predicted_return_pct": round(predicted_return * 100.0, 2) if predicted_return is not None else None,
        "actual_return_pct": round(actual_return * 100.0, 2) if actual_return is not None else None,
        "direction_hit": direction_hit,
        "bar_direction_hits": bar_hits,
        "bars": len(forecast),
        "mae": round(sum(errors) / len(errors), 4) if errors else None,
        "rmse": round(math.sqrt(sum(error * error for error in errors) / len(errors)), 4) if errors else None,
        "mape_pct": round(sum(ape) / len(ape), 3) if ape else None,
        "baseline_mae": round(sum(baseline_errors) / len(baseline_errors), 4) if baseline_errors else None,
        "baseline_rmse": round(
            math.sqrt(sum(error * error for error in baseline_errors) / len(baseline_errors)), 4
        ) if baseline_errors else None,
        "baseline_mape_pct": round(sum(baseline_ape) / len(baseline_ape), 3) if baseline_ape else None,
        "volume_mape_pct": round(sum(volume_ape) / len(volume_ape), 3) if volume_ape else None,
        "forecast": forecast,
        "actual": actual,
    }


def _aggregate_windows(windows: list[dict[str, Any]], pred_len: int) -> dict[str, Any]:
    errors: list[float] = []
    squared: list[float] = []
    ape: list[float] = []
    baseline_errors: list[float] = []
    baseline_squared: list[float] = []
    baseline_ape: list[float] = []
    volume_ape: list[float] = []
    direction_hits = 0
    bar_hits = 0
    bar_total = 0
    pred_returns: list[float] = []
    actual_returns: list[float] = []
    step_ape: list[list[float]] = [[] for _ in range(pred_len)]
    step_baseline_ape: list[list[float]] = [[] for _ in range(pred_len)]

    for window in windows:
        pred_close = [float(bar["close"]) for bar in window["forecast"]]
        actual_close = [float(bar["close"]) for bar in window["actual"]]
        # 生产路径由 backtest() 写入窗口起点收盘; 直接调用单窗口时退化为首个实际收盘。
        origin = window.get("origin_close")
        if origin is None:
            origin = actual_close[0]
        for index, (pred, real) in enumerate(zip(pred_close, actual_close, strict=False)):
            errors.append(abs(pred - real))
            squared.append((pred - real) ** 2)
            baseline_errors.append(abs(origin - real))
            baseline_squared.append((origin - real) ** 2)
            if real > 0:
                ape.append(abs(pred / real - 1.0) * 100.0)
                baseline_ape.append(abs(origin / real - 1.0) * 100.0)
                step_ape[index].append(abs(pred / real - 1.0) * 100.0)
                step_baseline_ape[index].append(abs(origin / real - 1.0) * 100.0)
            if float(real) > 0 and index < len(window["forecast"]):
                actual_volume = float(window["actual"][index]["volume"])
                if actual_volume > 0:
                    volume_ape.append(
                        abs(float(window["forecast"][index]["volume"]) / actual_volume - 1.0) * 100.0
                    )
        if window.get("direction_hit"):
            direction_hits += 1
        bar_hits += int(window.get("bar_direction_hits") or 0)
        bar_total += int(window.get("bars") or 0)
        if window.get("predicted_return_pct") is not None and window.get("actual_return_pct") is not None:
            pred_returns.append(float(window["predicted_return_pct"]))
            actual_returns.append(float(window["actual_return_pct"]))

    mape = sum(ape) / len(ape) if ape else None
    baseline_mape = sum(baseline_ape) / len(baseline_ape) if baseline_ape else None
    skill = (
        (baseline_mape - mape) / baseline_mape * 100.0
        if mape is not None and baseline_mape not in (None, 0)
        else None
    )
    step_mape = [
        {
            "step": index + 1,
            "mape_pct": round(sum(values) / len(values), 3) if values else None,
            "baseline_mape_pct": (
                round(sum(step_baseline_ape[index]) / len(step_baseline_ape[index]), 3)
                if step_baseline_ape[index] else None
            ),
        }
        for index, values in enumerate(step_ape)
    ]
    return {
        "windows": len(windows),
        "bars": len(errors),
        "mae": round(sum(errors) / len(errors), 4) if errors else None,
        "rmse": round(math.sqrt(sum(squared) / len(squared)), 4) if squared else None,
        "mape_pct": round(mape, 3) if mape is not None else None,
        "baseline_mae": round(sum(baseline_errors) / len(baseline_errors), 4) if baseline_errors else None,
        "baseline_rmse": round(
            math.sqrt(sum(baseline_squared) / len(baseline_squared)), 4
        ) if baseline_squared else None,
        "baseline_mape_pct": round(baseline_mape, 3) if baseline_mape is not None else None,
        "skill_pct": round(skill, 2) if skill is not None else None,
        "direction_accuracy_pct": round(direction_hits / len(windows) * 100.0, 2) if windows else None,
        "bar_direction_accuracy_pct": round(bar_hits / bar_total * 100.0, 2) if bar_total else None,
        "volume_mape_pct": round(sum(volume_ape) / len(volume_ape), 3) if volume_ape else None,
        "return_pearson": round(_pearson(pred_returns, actual_returns), 4) if _pearson(pred_returns, actual_returns) is not None else None,
        "step_mape": step_mape,
    }


def backtest(
    repo,
    symbol: str,
    start_date: date,
    end_date: date,
    timeframe: str = "1d",
    lookback: int = 120,
    pred_len: int = 5,
    step: int = 5,
    temperature: float = 1.0,
    top_p: float = 0.9,
    sample_count: int = 1,
    max_windows: int = DEFAULT_BACKTEST_WINDOWS,
    seed: int | None = 42,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """滚动起点评估 Kronos 的历史准确率, 不使用评估点之后的数据。

    progress_callback 每完成一个窗口调用一次, 传入窗口进度与累计聚合中间值;
    cancel_event 在每个窗口开始前检查, 置位后抛出 KronosCancelledError 中止后续窗口。
    """
    if timeframe != "1d":
        raise KronosDataError("历史准确率回测暂支持日线; 分钟线请使用单次预测")
    if start_date > end_date:
        raise KronosDataError("评估开始日期不能晚于结束日期")
    if (end_date - start_date).days > 3 * 365:
        raise KronosDataError("评估区间最长 3 年; 请缩短区间后重试")
    lookback = max(MIN_CONTEXT, min(MAX_CONTEXT, int(lookback)))
    pred_len = max(1, min(MAX_BACKTEST_STEPS, int(pred_len)))
    step = max(1, min(60, int(step)))
    max_windows = max(1, min(MAX_BACKTEST_WINDOWS, int(max_windows)))
    sample_count = max(1, min(10, int(sample_count)))

    bars, asset_type = _load_backtest_bars(repo, symbol, start_date, end_date, lookback)
    name, listing_date = _instrument_meta(repo, symbol, asset_type)
    origins, candidate_count, sampled = _candidate_origins(
        bars, start_date, end_date, lookback, pred_len, step, max_windows,
    )

    windows: list[dict[str, Any]] = []
    total_windows = len(origins)
    clipped_windows = 0
    clipped_limits: set[float] = set()
    for offset, index in enumerate(origins):
        if cancel_event is not None and cancel_event.is_set():
            raise KronosCancelledError("Kronos 回测已取消")
        context = bars[index - lookback + 1:index + 1]
        actual = bars[index + 1:index + 1 + pred_len]
        if len(actual) < pred_len:
            continue
        timestamps = [bar["t"] for bar in actual]
        forecast = _run_inference(
            context, timestamps, pred_len, temperature, top_p, sample_count,
            seed=(seed + offset if seed is not None else None),
        )
        _validate_forecast_length(forecast, pred_len)
        forecast, window_limits, clipped = _clip_daily_forecast(
            forecast, float(context[-1]["close"]), symbol, asset_type,
            name=name, listing_date=listing_date,
        )
        window_limits_pct = _limits_to_percent(window_limits)
        if clipped:
            clipped_windows += 1
            clipped_limits.update(value for value in window_limits if value is not None)
        window = _window_metrics(forecast, actual, float(context[-1]["close"]))
        window["origin_date"] = context[-1]["t"]
        window["origin_close"] = float(context[-1]["close"])
        window["price_limit_pct"] = _summarize_limit_pct(window_limits_pct)
        window["price_limit_pct_by_bar"] = window_limits_pct
        window["limit_clipped"] = clipped
        windows.append(window)
        if progress_callback is not None:
            progress_callback({
                "completed_windows": len(windows),
                "total_windows": total_windows,
                "window": _progress_window_summary(window),
                "aggregate": _aggregate_windows(windows, pred_len),
            })

    if not windows:
        raise KronosDataError("评估区间没有产生有效预测窗口, 请放宽区间或上下文限制")

    aggregate = _aggregate_windows(windows, pred_len)
    warnings: list[str] = []
    if sampled:
        warnings.append(
            f"候选窗口 {candidate_count} 个, 超过单次上限 {max_windows} 个; "
            f"已均匀抽样 {len(windows)} 个窗口。"
        )
    if sample_count == 1:
        warnings.append("当前只采样 1 条路径, 结果会随随机种子波动; 建议用 3/5 条采样对比。")
    if clipped_windows:
        limits_text = "、".join(
            f"±{round(value * 100.0, 2):.2f}%" for value in sorted(clipped_limits)
        )
        warnings.append(
            f"{clipped_windows} 个窗口的原始输出超出单日涨跌停, 已按逐日适用规则近似修正"
            f"（适用上限: {limits_text or '对应规则'}）。"
        )
    engine = _ENGINE
    model_revision, tokenizer_revision = _revisions_for_response(engine)
    return {
        "symbol": symbol,
        "name": name,
        "asset_type": asset_type,
        "timeframe": timeframe,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "data_start": bars[0]["t"],
        "data_end": bars[-1]["t"],
        "lookback": lookback,
        "pred_len": pred_len,
        "step": step,
        "candidate_windows": candidate_count,
        "sampled": sampled,
        "model": {
            "id": engine.model_id if engine else _model_id(),
            "device": engine.device if engine else _device(),
            "model_revision": model_revision,
            "tokenizer_revision": tokenizer_revision,
        },
        "windows": windows,
        "aggregate": aggregate,
        "warnings": warnings,
        "disclaimer": "历史回测只使用预测点之前的数据和原始未复权价格; 结果不代表未来表现, 不构成投资建议。",
    }


# ================================================================
# 入口
# ================================================================


def predict(
    repo,
    symbol: str,
    timeframe: str = "1d",
    lookback: int = 250,
    pred_len: int = DEFAULT_PRED_LEN,
    temperature: float = 1.0,
    top_p: float = 0.9,
    sample_count: int = 1,
) -> dict[str, Any]:
    if timeframe not in TIMEFRAMES:
        raise KronosDataError(f"不支持的周期: {timeframe}")
    lookback = max(MIN_CONTEXT, min(MAX_CONTEXT, int(lookback)))
    pred_len = max(1, min(MAX_PRED_LEN, int(pred_len)))
    sample_count = max(1, min(10, int(sample_count)))

    history, asset_type = load_history(repo, symbol, timeframe, lookback)
    if len(history) < MIN_CONTEXT:
        raise KronosDataError(
            f"{symbol} 的 {TIMEFRAMES[timeframe].label} K 线只有 {len(history)} 根, "
            f"至少需要 {MIN_CONTEXT} 根; 请同步更多历史数据后重试"
        )
    stale_sessions = 0
    if timeframe in ("1d", "1M"):
        today = cn_today()
        latest_market, _ = _check_market_daily_freshness(repo, today)
        last_bar_day = date.fromisoformat(str(history[-1]["t"])[:10])
        reference_day = latest_market or today
        stale_sessions = _weekday_sessions_between(last_bar_day, reference_day)
    is_stale = stale_sessions > 0
    name, listing_date = _instrument_meta(repo, symbol, asset_type)
    timestamps, calendar_source, calendar_approx_after = future_timestamps_with_info(
        timeframe, history[-1]["t"], pred_len,
    )
    forecast = _run_inference(history, timestamps, pred_len, temperature, top_p, sample_count)
    _validate_forecast_length(forecast, pred_len)
    limit_clipped = False
    limits_pct: list[float | None] = []
    if timeframe == "1d":
        forecast, limits, limit_clipped = _clip_daily_forecast(
            forecast, float(history[-1]["close"]), symbol, asset_type,
            name=name, listing_date=listing_date,
        )
        limits_pct = _limits_to_percent(limits)
    metrics = compute_metrics(history, forecast)
    metrics["price_limit_pct"] = _summarize_limit_pct(limits_pct)
    metrics["price_limit_pct_by_bar"] = limits_pct
    metrics["limit_clipped"] = limit_clipped
    engine = _ENGINE
    model_revision, tokenizer_revision = _revisions_for_response(engine)
    return {
        "symbol": symbol,
        "name": name,
        "asset_type": asset_type,
        "timeframe": timeframe,
        "timeframe_label": TIMEFRAMES[timeframe].label,
        "lookback": len(history),
        "pred_len": pred_len,
        "as_of": history[-1]["t"],
        "stale_sessions": stale_sessions,
        "is_stale": is_stale,
        "calendar_source": calendar_source,
        "calendar_approx_after": calendar_approx_after,
        "model": {
            "id": engine.model_id if engine else _model_id(),
            "tokenizer": engine.tokenizer_id if engine else _tokenizer_id(),
            "device": engine.device if engine else _device(),
            "model_revision": model_revision,
            "tokenizer_revision": tokenizer_revision,
        },
        "history": history,
        "forecast": forecast,
        "metrics": metrics,
        "analysis": build_analysis(
            metrics, timeframe, pred_len,
            asset_type=asset_type,
            stale_sessions=stale_sessions,
            last_bar_date=str(history[-1]["t"]),
            calendar_source=calendar_source,
            calendar_approx_after=calendar_approx_after,
        ),
        "disclaimer": "Kronos 预测基于历史量价与生成式采样, 不代表未来真实走势, 不构成投资建议。",
    }
