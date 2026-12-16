"""扩展数据服务 — 配置管理 + 文件解析 + Parquet 存储。"""
from __future__ import annotations

import asyncio
import codecs
import copy
import json
import logging
import re
import threading
from contextlib import suppress
from datetime import date, datetime
from pathlib import Path
from typing import Literal

import anyio
import polars as pl

from app.db_safe import is_valid_ext_ident
from app.market_time import cn_now, cn_today
from app.services.fs_utils import atomic_write_parquet, atomic_write_text

logger = logging.getLogger(__name__)

# Preserve the serial read/merge/write order previously provided by the event
# loop, without blocking it or multiplying peak memory for simultaneous imports.
_EXT_IO_LIMITER = anyio.CapacityLimiter(1)
_EXT_IO_TASKS: set[asyncio.Task] = set()


def _ext_io_done(task: asyncio.Task) -> None:
    _EXT_IO_TASKS.discard(task)
    if not task.cancelled():
        task.exception()  # A disconnected request may no longer await its result.


async def run_ext_data_io(func, *args, **kwargs):
    cancelled = threading.Event()

    def run():
        if not cancelled.is_set():
            return func(*args, **kwargs)

    # Raw asyncio cancellation otherwise releases AnyIO's limiter while its
    # worker is still writing. Keep the limiter owned until the worker finishes;
    # queued cancelled requests skip their work, running imports clean up in situ.
    task = asyncio.create_task(anyio.to_thread.run_sync(run, limiter=_EXT_IO_LIMITER))
    _EXT_IO_TASKS.add(task)
    task.add_done_callback(_ext_io_done)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        cancelled.set()
        raise

# ---------------------------------------------------------------------------
# 配置模型
# ---------------------------------------------------------------------------

class ExtField:
    """扩展字段定义。"""
    __slots__ = ("name", "dtype", "label")

    def __init__(self, name: str, dtype: str = "string", label: str = "") -> None:
        self.name = name
        self.dtype = dtype      # string | int | float | bool
        self.label = label or name

    def to_dict(self) -> dict:
        return {"name": self.name, "dtype": self.dtype, "label": self.label}

    @classmethod
    def from_dict(cls, d: dict) -> ExtField:
        return cls(d["name"], d.get("dtype", "string"), d.get("label", ""))


# 日期参数值的序列化格式 (date_format):
#   iso=YYYY-MM-DD (默认) / compact=YYYYMMDD / ts_s=unix秒 / ts_ms=unix毫秒
# 时间戳约定为该交易日北京时间 00:00:00
PULL_DATE_FORMATS = ("iso", "compact", "ts_s", "ts_ms")

# 每日固定拉取时刻 (schedule_time) 的合法格式: HH:MM (00:00~23:59)
SCHEDULE_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

# 多盘扩展列选盘时刻 (ext_columns 的 "@HH:MM[:SS]" 后缀) 的合法格式
EXT_SNAPSHOT_AT_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?$")

# time_field 保留名: 源数据没有时间列时 (人气榜/资金流等每日快照表), 配置它
# 让写入路径注入拉取时刻, 快照表同样获得日内多盘能力 (去重键 [symbol, 拉取时刻])。
# 注入值是北京时间 ISO 串, 与 collapse_ext_rows_at 的时刻切片口径兼容。
PLATE_TS_FIELD = "__pull_ts__"


def _pull_ts_value() -> str:
    """注入用拉取时刻 (北京时间 ISO 串); 测试 monkeypatch 本函数固定时刻。"""
    return cn_now().isoformat()


def norm_ext_snapshot_at(raw: str) -> str:
    """选盘时刻归一为 "HH:MM:SS" ("09:20" → "09:20:00"); 非法值抛 ValueError。"""
    m = EXT_SNAPSHOT_AT_RE.match(raw or "")
    if not m:
        raise ValueError(f"非法选盘时刻 {raw!r} (应为 HH:MM 或 HH:MM:SS)")
    return f"{raw}:00" if len(raw) == 5 else raw


def _norm_hhmm(raw: str | None) -> str | None:
    """"HH:MM" 归一; 空/非法返回 None (fail-closed, 不启用该时刻)。"""
    text = str(raw or "").strip()
    if len(text) != 5 or text[2] != ":":
        return None
    hour, minute = text[:2], text[3:]
    if not (hour.isdigit() and minute.isdigit()):
        return None
    if int(hour) > 23 or int(minute) > 59:
        return None
    return text


def parse_ext_columns(ext_columns: str) -> list[tuple[str, str, str | None]]:
    """解析扩展列并按输出列名保序去重，非法项沿用跳过语义。

    输出列名不含选盘时刻，同一输出指定不同时刻或不同字段时拒绝整个请求，
    避免 JOIN 重名、静默覆盖或把一个时刻的值显示成另一个时刻。
    """
    columns: dict[str, tuple[str, str, str | None]] = {}
    for part in ext_columns.split(","):
        part = part.strip()
        if "." not in part:
            continue
        config_id, field_name = part.split(".", 1)
        at: str | None = None
        if "@" in field_name:
            field_name, at_raw = field_name.rsplit("@", 1)
            try:
                at = norm_ext_snapshot_at(at_raw)
            except ValueError:
                continue
        config_id = config_id.strip()
        field_name = field_name.strip()
        if not config_id or not field_name or not is_valid_ext_ident(config_id) or "\x00" in field_name:
            continue
        spec = (config_id, field_name, at)
        output = f"{config_id}__{field_name}"
        previous = columns.get(output)
        if previous is not None and previous != spec:
            if previous[:2] == spec[:2]:
                raise ValueError(f"扩展字段 {config_id}.{field_name} 不能同时指定不同选盘时刻")
            raise ValueError(f"扩展字段输出列名冲突：{output}")
        columns[output] = spec
    return list(columns.values())


def collapse_ext_rows_at(
    df: pl.DataFrame, at: str | None, time_field: str | None
) -> pl.DataFrame:
    """日内多盘行收敛为每标的一行 (列表/富化取值用)。

    - at=None 或表未配置 time_field / 列缺失 → 末行收敛 (历史行为, 末盘定型值)。
    - at="HH:MM[:SS]" → 时间列时刻部分 <= at 的行中取最后一行, 即「该时刻或
      之前最近一盘」(与 tickflow-hub /snapshot?at= 同语义); 该时刻之前无任何
      行的标的不出现 (fail-closed, 不拿后盘伪造前盘值)。

    时间列兼容 ISO-T / 空格两种日期前缀 (时刻都在 [11:19]); 纯时刻列原样比较。
    """
    key_cols = ["symbol"] if "symbol" in df.columns else df.columns[:1]
    if (
        at is None
        or not time_field
        or time_field not in df.columns
    ):
        return df.unique(subset=key_cols, keep="last")
    want = norm_ext_snapshot_at(at)
    ts = pl.col(time_field).cast(pl.Utf8)
    tod = (
        pl.when(ts.str.len_chars() >= 11)
        .then(ts.str.slice(11, 8))
        .otherwise(ts)
    )
    return (
        df.with_columns(tod.alias("_ext_tod"))
        .filter(pl.col("_ext_tod") <= want)
        .drop("_ext_tod")
        .sort(["symbol", time_field] if "symbol" in df.columns else [time_field])
        .unique(subset=key_cols, keep="last")
    )


class PullConfig:
    """定时拉取配置。"""
    __slots__ = (
        "url", "collector", "collector_params", "method", "headers", "body", "response_path",
        "field_map", "schedule_minutes", "schedule_seconds", "enabled",
        "last_run", "last_status", "last_message", "last_rows",
        "next_run", "time_window_start", "time_window_end", "date_param",
        "date_format", "time_field", "auth", "timeout_seconds",
        "page_param", "page_size_param", "page_size", "page_start", "max_pages",
        "fanout", "schedule_time", "schedule_period", "schedule_day",
        "schedule_trading_only", "since_param", "full_pull_after", "granularity",
    )

    def __init__(
        self,
        url: str = "",
        method: str = "GET",
        headers: dict[str, str] | None = None,
        body: str | None = None,
        response_path: str = "",
        field_map: dict[str, str] | None = None,
        schedule_minutes: int = 1440,
        schedule_seconds: int | None = None,
        enabled: bool = False,
        last_run: str | None = None,
        last_status: str | None = None,
        last_message: str | None = None,
        last_rows: int | None = None,
        next_run: str | None = None,
        time_window_start: str | None = None,
        time_window_end: str | None = None,
        date_param: str | None = None,
        date_format: str = "iso",
        time_field: str | None = None,
        auth: dict | None = None,
        timeout_seconds: int = 30,
        page_param: str | None = None,
        page_size_param: str | None = None,
        page_size: int = 0,
        page_start: int = 1,
        max_pages: int = 20,
        fanout: dict | None = None,
        schedule_time: str | None = None,
        schedule_period: str | None = None,
        schedule_day: int | None = None,
        schedule_trading_only: bool = False,
        since_param: str | None = None,
        full_pull_after: str | None = None,
        granularity: str = "auto",
        collector: str | None = None,
        collector_params: dict | None = None,
    ) -> None:
        self.fanout = fanout or None       # 两级拉取配方 (见 fanout.py), None=单请求
        self.url = url
        # 扩展采集器 ID (如 "auction_scan.market_925"): 与 url 二选一,
        # 复用同一套 PullScheduler 调度与 Parquet 存储链路。
        self.collector = (
            collector.strip() or None if isinstance(collector, str) else None
        )
        # 采集器自定义参数 (透传为 ExtCollectorContext.params), 允许同一采集器复用多套方案
        self.collector_params = (
            dict(collector_params) if isinstance(collector_params, dict) and collector_params else None
        )
        self.method = method              # GET | POST
        self.headers = headers or {}
        self.body = body                  # JSON string (POST body template)
        self.response_path = response_path  # dot-path to rows array, e.g. "data.list"
        self.field_map = field_map or {}    # external_name → config_field_name
        self.schedule_minutes = schedule_minutes
        # 间隔秒数: 配置后优先于 schedule_minutes 生效 (秒级拉取, 如集合竞价
        # 30s 快照)。config.json 手改写入非法值时归一 None (fail-closed, 回退
        # 分钟制); 调度侧另有下限钳制兜底。
        self.schedule_seconds = (
            int(schedule_seconds) if isinstance(schedule_seconds, (int, float))
            and 10 <= schedule_seconds <= 2_592_000 else None
        )
        self.enabled = enabled
        self.last_run = last_run
        self.last_status = last_status      # "success" | "error"
        self.last_message = last_message
        self.last_rows = last_rows
        self.next_run = next_run            # 下次预计运行 (ISO, 调度器写入)
        self.time_window_start = time_window_start  # 每日拉取窗口起始 "HH:MM", None=不限
        self.time_window_end = time_window_end      # 每日拉取窗口结束 "HH:MM", None=不限
        # 接口按日期查询的参数名 (如 "date"): 非 None 时请求
        # 带 ?{date_param}={按 date_format 序列化的日期}, 支持历史回补; None = 接口只有当日快照
        self.date_param = date_param
        # 日期参数值的格式; config.json 被手改写入非法值时归一为 iso (fail-closed)
        self.date_format = date_format if date_format in PULL_DATE_FORMATS else "iso"
        # 日内序列表: 响应行里的时间列名 (字段映射后的列名, 如 "ts")。配置后同一
        # symbol 允许多行 (按 [symbol, time_field] 去重), 用于集合竞价等日内多盘
        # 数据; None = 每日快照表 (按 symbol 去重, 默认)
        self.time_field = (time_field or "").strip() or None
        # 增量续传参数名 (如 "since"): 配置后每次拉取自动带上本地目标日分区
        # time_field 列的最大值, 源只返回该值之后的数据 —— 盘中多盘表免全量重拉
        # (缺口感知: 本地缺多少源补多少; 无本地数据时不带参数=全量, 见 ext_pull)。
        # 依赖 time_field (游标值取自该列), 未配置 time_field 时归一 None (失效);
        # PLATE_TS_FIELD 是本地注入的拉取时刻, 源无法按它过滤, 同样失效。
        self.since_param = (
            (since_param or "").strip() or None
        ) if self.time_field and self.time_field != PLATE_TS_FIELD else None
        # 全量兜底时刻 "HH:MM": 该时刻之后的拉取不带 since (整日全量), 用于收盘后
        # 补齐盘中增量可能漏掉的盘次。仅在配置 since_param 时有意义; 非法值归一 None。
        self.full_pull_after = (
            _norm_hhmm(full_pull_after)
        ) if self.since_param else None
        # 拉取接口鉴权方式 {"type": "none|bearer|header|query", "header": ..., "param": ...},
        # 与自定义行情源 AuthConfig 同口径; Key 本体存 secrets_store, 不落 config.json
        self.auth = auth
        # 单次拉取请求超时 (秒)。默认 30 与历史硬编码一致; 大响应接口 (如全量
        # 集合竞价 /day ~77s) 可调高。config.json 手改写入非法值时归一 30 (fail-closed)
        self.timeout_seconds = (
            int(timeout_seconds) if isinstance(timeout_seconds, (int, float))
            and 5 <= timeout_seconds <= 300 else 30
        )
        # ── 分页协议 (仅 GET; 页码经 query 参数传递) ──
        # page_param: 页码参数名 (如 "page"), 配置后按页循环拉取直到空页/短页/上限;
        #             None = 单次请求 (默认, 历史行为)。POST body 分页不支持 (body 是固定模板)
        self.page_param = (page_param or "").strip() or None
        # page_size_param: 每页条数参数名 (如 "pageSize"/"per_page"); 配合 page_size 一起发送
        self.page_size_param = (page_size_param or "").strip() or None
        # page_size: 每页条数值 (>0 且 page_size_param 已配置才发送); 也用于短页判停
        self.page_size = (
            int(page_size) if isinstance(page_size, (int, float)) and page_size > 0 else 0
        )
        # page_start: 起始页码 (有的接口从 0 计数)
        self.page_start = (
            int(page_start) if isinstance(page_start, (int, float)) and page_start >= 0 else 1
        )
        # max_pages: 安全上限, 防止接口永远返回数据把拉取循环拖死; 手改非法值归一 20
        self.max_pages = (
            int(max_pages) if isinstance(max_pages, (int, float))
            and 1 <= max_pages <= 200 else 20
        )
        # 每日固定拉取时刻 "HH:MM" (北京时间): 间隔制锁相在启用时刻, 表达不了
        # 「每天 09:30 拉一次」; 配置后调度器按墙钟对齐到该时刻每天拉一次,
        # schedule_minutes 被忽略。config.json 手改写入非法值时归一 None
        # (fail-closed, 回退间隔制)。
        self.schedule_time = (
            schedule_time if isinstance(schedule_time, str)
            and SCHEDULE_TIME_RE.match(schedule_time) else None
        )
        # 固定时刻的重复周期 (仅 schedule_time 配置时生效): daily=每天 |
        # weekly=每周 (schedule_day 1=周一..7=周日) | monthly=每月 (schedule_day
        # 1..31, 短月无该日则该月跳过)。手改非法值归一 daily (fail-closed)。
        self.schedule_period = (
            schedule_period if schedule_period in ("daily", "weekly", "monthly")
            else "daily"
        )
        # weekly: ISO 周几 (1=周一..7=周日); monthly: 几号 (1..31)。
        # 与 period 的合法交由调度侧解释 (weekly 配 8..31 视为 1=周一)。越界归一 1
        self.schedule_day = (
            int(schedule_day) if isinstance(schedule_day, (int, float))
            and 1 <= schedule_day <= 31 else 1
        )
        # 仅交易日: 跳过周六日。法定节假日无法离线判定, 仍会按期尝试 —
        # 拉取幂等且失败仅记 last_status, 不影响后续调度
        self.schedule_trading_only = bool(schedule_trading_only)
        # 序列粒度声明: auto=按数据形态自动判断 (api 层 _granularity_effective) |
        # intraday=日内多盘 (当日逐盘序列) | daily=日级别 (近 N 日每日一值)。
        # 决定 series 端点口径与列表迷你图形态; 手改非法值归一 auto (fail-closed)。
        self.granularity = granularity if granularity in ("auto", "intraday", "daily") else "auto"

    def is_configured(self) -> bool:
        """是否已配置拉取来源 (外部 HTTP URL 或注册的扩展采集器)。"""
        return bool((self.url or "").strip() or self.collector)

    def to_dict(self) -> dict:
        return {
            "url": self.url,
            "collector": self.collector,
            "collector_params": self.collector_params,
            "method": self.method,
            "headers": self.headers,
            "body": self.body,
            "response_path": self.response_path,
            "field_map": self.field_map,
            "schedule_minutes": self.schedule_minutes,
            "schedule_seconds": self.schedule_seconds,
            "enabled": self.enabled,
            "last_run": self.last_run,
            "last_status": self.last_status,
            "last_message": self.last_message,
            "last_rows": self.last_rows,
            "next_run": self.next_run,
            "time_window_start": self.time_window_start,
            "time_window_end": self.time_window_end,
            "date_param": self.date_param,
            "date_format": self.date_format,
            "time_field": self.time_field,
            "since_param": self.since_param,
            "full_pull_after": self.full_pull_after,
            "granularity": self.granularity,
            "auth": self.auth,
            "timeout_seconds": self.timeout_seconds,
            "page_param": self.page_param,
            "page_size_param": self.page_size_param,
            "page_size": self.page_size,
            "page_start": self.page_start,
            "max_pages": self.max_pages,
            "fanout": self.fanout,
            "schedule_time": self.schedule_time,
            "schedule_period": self.schedule_period,
            "schedule_day": self.schedule_day,
            "schedule_trading_only": self.schedule_trading_only,
        }

    @classmethod
    def from_dict(cls, d: dict) -> PullConfig:
        if not d:
            return cls()
        return cls(
            url=d.get("url", ""),
            collector=d.get("collector"),
            collector_params=d.get("collector_params"),
            method=d.get("method", "GET"),
            headers=d.get("headers"),
            body=d.get("body"),
            response_path=d.get("response_path", ""),
            field_map=d.get("field_map"),
            schedule_minutes=d.get("schedule_minutes", 1440),
            schedule_seconds=d.get("schedule_seconds"),
            enabled=d.get("enabled", False),
            last_run=d.get("last_run"),
            last_status=d.get("last_status"),
            last_message=d.get("last_message"),
            last_rows=d.get("last_rows"),
            next_run=d.get("next_run"),
            time_window_start=d.get("time_window_start"),
            time_window_end=d.get("time_window_end"),
            date_param=d.get("date_param"),
            date_format=d.get("date_format", "iso"),
            time_field=d.get("time_field"),
            since_param=d.get("since_param"),
            full_pull_after=d.get("full_pull_after"),
            granularity=d.get("granularity", "auto"),
            auth=d.get("auth"),
            timeout_seconds=d.get("timeout_seconds", 30),
            page_param=d.get("page_param"),
            page_size_param=d.get("page_size_param"),
            page_size=d.get("page_size", 0),
            page_start=d.get("page_start", 1),
            max_pages=d.get("max_pages", 20),
            fanout=d.get("fanout"),
            schedule_time=d.get("schedule_time"),
            schedule_period=d.get("schedule_period"),
            schedule_day=d.get("schedule_day"),
            schedule_trading_only=d.get("schedule_trading_only", False),
        )


def ext_api_key_field(config_id: str) -> str:
    """扩展数据拉取 API Key 在 secrets.json 中的字段名。"""
    return f"ext_{config_id}_api_key"


def get_ext_api_key(config_id: str) -> str:
    """取扩展数据拉取接口的 API Key: secrets.json 优先, 环境变量 EXT_{ID}_API_KEY 兜底。"""
    from app import secrets_store

    return secrets_store.get_env_backed_secret(
        ext_api_key_field(config_id), f"EXT_{config_id.upper()}_API_KEY"
    )


class ExtConfig:
    """一个扩展数据源的完整配置。"""
    __slots__ = (
        "id", "label", "mode", "fields", "description",
        "symbol_map", "code_map", "market_level",
        "created_at", "updated_at", "pull",
    )

    def __init__(
        self,
        id: str,
        label: str,
        mode: Literal["snapshot", "timeseries"],
        fields: list[ExtField],
        description: str = "",
        symbol_map: dict | None = None,
        code_map: dict | None = None,
        created_at: str | None = None,
        updated_at: str | None = None,
        pull: PullConfig | None = None,
        market_level: bool = False,
    ) -> None:
        self.id = id
        self.label = label
        self.mode = mode
        self.fields = fields
        self.description = description
        # 映射关系: {"type": "mapped", "col": "原始列名"} 或 {"type": "computed", "from": "symbol|code", "method": "strip_exchange|append_exchange"}
        self.symbol_map = symbol_map or {}
        self.code_map = code_map or {}
        # 市场级表: 行 = 全市场每日一条 (无 symbol 列), 如市场环境/情绪指数/择时
        # 状态序列。上传/写入/拉取跳过标的关联强制; 供 /rows API 与未来的
        # "市场级过滤数据集" 契约消费 (策略 JOIN 面向 symbol, 不适用此类表)。
        self.market_level = bool(market_level)
        self.created_at = created_at or datetime.now().isoformat()
        self.updated_at = updated_at or datetime.now().isoformat()
        self.pull = pull

    def to_dict(self) -> dict:
        d = {
            "id": self.id,
            "label": self.label,
            "mode": self.mode,
            "fields": [f.to_dict() for f in self.fields],
            "description": self.description,
            "symbol_map": self.symbol_map,
            "code_map": self.code_map,
            "market_level": self.market_level,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        if self.pull:
            d["pull"] = self.pull.to_dict()
        return d

    @classmethod
    def from_dict(cls, d: dict) -> ExtConfig:
        return cls(
            id=d["id"],
            label=d["label"],
            mode=d["mode"],
            fields=[ExtField.from_dict(f) for f in d.get("fields", [])],
            description=d.get("description", ""),
            symbol_map=d.get("symbol_map"),
            code_map=d.get("code_map"),
            created_at=d.get("created_at"),
            updated_at=d.get("updated_at"),
            pull=PullConfig.from_dict(d["pull"]) if d.get("pull") else None,
            market_level=bool(d.get("market_level", False)),
        )


# ---------------------------------------------------------------------------
# 配置持久化
# ---------------------------------------------------------------------------

# load_all 进程内缓存: kline/screener/watchlist 等热路径每请求调用, 每次都
# iterdir + 逐 config.json read_text+parse 纯重复; 以配置目录的
# (目录名, mtime_ns, size) 签名失效 (新增/编辑/删除配置都会改变签名)。
_load_all_cache: dict[str, tuple[tuple, list[ExtConfig]]] = {}


def _ext_config_dir_signature(base: Path) -> tuple | None:
    """配置目录下所有 config.json 的 (目录名, mtime_ns, size) 签名; 出错返回 None (禁用缓存)。"""
    try:
        sig = []
        for d in sorted(base.iterdir()):
            cp = d / "config.json"
            if d.is_dir() and cp.exists():
                st = cp.stat()
                sig.append((d.name, st.st_mtime_ns, st.st_size))
        return tuple(sig)
    except Exception:  # noqa: BLE001
        return None


class ExtConfigStore:
    """扩展数据配置文件读写 — 每个表独立目录 data/ext/{config_id}/config.json。"""

    # 与创建端点 CreateExtReq.id 的 pattern 一致; load_all 之外的 config_id
    # 来自 URL path 参数, 必须先过白名单再拼路径, 防止 ../ 穿越删除。
    _VALID_ID = re.compile(r"^[a-zA-Z0-9_]+$")

    def __init__(self, data_dir: Path) -> None:
        self._base = data_dir / "ext_data"

    def _config_path(self, config_id: str) -> Path:
        if not self._VALID_ID.match(config_id):
            raise ValueError(f"非法 config_id: {config_id!r}")
        return self._base / config_id / "config.json"

    def load_all(self) -> list[ExtConfig]:
        # 兼容旧版: 如果目录为空且旧配置文件存在则迁移
        sig = _ext_config_dir_signature(self._base)
        if sig is not None:
            cached = _load_all_cache.get(str(self._base))
            if cached is not None and cached[0] == sig:
                return copy.deepcopy(cached[1])
        if not self._base.exists() or not any(self._base.iterdir()):
            old = self._base.parent / "ext_configs.json"
            if not old.exists():
                old = self._base.parent / "ext_configs.json.bak"
            if old.exists():
                self._migrate_legacy(old)
        if not self._base.exists():
            return []
        configs = []
        for d in sorted(self._base.iterdir()):
            cp = d / "config.json"
            if d.is_dir() and cp.exists():
                try:
                    raw = json.loads(cp.read_text(encoding="utf-8"))
                    configs.append(ExtConfig.from_dict(raw))
                except Exception as e:
                    logger.warning("扩展表配置解析失败 %s: %s", cp, e)
        if sig is not None and configs:
            # 缓存存私有副本, 命中时返回深拷贝, 调用方改配置对象不会污染缓存。
            _load_all_cache[str(self._base)] = (sig, copy.deepcopy(configs))
        return configs

    def get(self, config_id: str) -> ExtConfig | None:
        try:
            cp = self._config_path(config_id)
        except ValueError:
            return None
        if not cp.exists():
            return None
        try:
            raw = json.loads(cp.read_text(encoding="utf-8"))
            return ExtConfig.from_dict(raw)
        except Exception:
            return None

    def create(self, config: ExtConfig) -> None:
        """Reserve a new table directory before publication; never replace data."""
        directory = self._config_path(config.id).parent
        directory.parent.mkdir(parents=True, exist_ok=True)
        directory.mkdir(exist_ok=False)
        try:
            self.upsert(config)
        except BaseException:
            # Clean up our unpublished temporary file so a failed import can be
            # retried, while retaining any committed configuration or data.
            path = self._config_path(config.id)
            if not path.exists():
                with suppress(OSError):
                    path.with_suffix(path.suffix + ".tmp").unlink(missing_ok=True)
                with suppress(OSError):
                    directory.rmdir()
            raise

    def upsert(self, config: ExtConfig, *, keep_strategy_cache: bool = False) -> None:
        config.updated_at = datetime.now().isoformat()
        cp = self._config_path(config.id)
        cp.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            cp, json.dumps(config.to_dict(), ensure_ascii=False, indent=2),
        )
        # 字段集/模式变化会改变扩展列集合: 失效扩展帧缓存与策略结果缓存。
        # 定时拉取循环的 last_run/next_run 例行回写传 keep_strategy_cache=True,
        # 否则每轮拉取后策略页缓存被状态回写清空 (数据写入链路已另行放行)。
        _invalidate_ext_derived(self._base.parent, keep_strategy_cache=keep_strategy_cache)

    def delete(self, config_id: str) -> bool:
        import shutil
        try:
            cp = self._config_path(config_id)
        except ValueError:
            return False
        if not cp.exists():
            return False
        shutil.rmtree(cp.parent, ignore_errors=True)
        _invalidate_ext_derived(self._base.parent)
        return True

    def _migrate_legacy(self, old_path: Path) -> None:
        """一次性迁移旧版 ext_configs.json 到独立目录结构。"""
        try:
            raw = json.loads(old_path.read_text(encoding="utf-8"))
            configs = [ExtConfig.from_dict(d) for d in raw]
            for c in configs:
                cp = self._config_path(c.id)
                cp.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text(
                    cp, json.dumps(c.to_dict(), ensure_ascii=False, indent=2),
                )
            # 迁移完成后重命名旧文件作为备份
            backup = old_path.with_suffix(".json.bak")
            old_path.rename(backup)
            logger.info("ext_configs.json 已迁移至 ext/ (备份: %s)", backup.name)
        except Exception as e:
            logger.warning("ext_configs 迁移失败: %s", e)


# ---------------------------------------------------------------------------
# CSV / Excel 解析 → Parquet 写入
# ---------------------------------------------------------------------------

_POLARS_DTYPE_MAP = {
    "string": pl.Utf8,
    "int": pl.Int64,
    "float": pl.Float64,
    "bool": pl.Boolean,
}

_POLARS_TYPE_MAP = {
    "Int64": "int", "Int32": "int", "Int16": "int", "Int8": "int",
    "UInt64": "int", "UInt32": "int", "UInt16": "int", "UInt8": "int",
    "Float64": "float", "Float32": "float",
    "Boolean": "bool",
    "Utf8": "string", "String": "string",
    "Date": "string", "Datetime": "string", "Duration": "string",
    "Categorical": "string",
}

_CODE_PAT = re.compile(r"^\d{6}$")
_SYMBOL_PAT = re.compile(r"^\d{6}\.[A-Z]{2}$")


def infer_fields_from_df(df: pl.DataFrame) -> list[dict]:
    """从 DataFrame 推断扩展字段定义。"""
    fields = []
    for col_name in df.columns:
        pl_type = df[col_name].dtype
        dtype = _POLARS_TYPE_MAP.get(str(pl_type.base_type()), "string")
        fields.append({"name": col_name, "dtype": dtype, "label": col_name})
    return fields


def detect_symbol_candidates(df: pl.DataFrame) -> tuple[list[str], list[str]]:
    """识别 symbol/code 候选列。"""
    symbol_candidates: list[str] = []
    code_candidates: list[str] = []

    for col in df.columns:
        try:
            col_data = df[col].cast(pl.Utf8).drop_nulls()
        except Exception:
            continue
        if len(col_data) == 0:
            continue
        sample = col_data.head(200).to_list()
        sym_hits = sum(1 for v in sample if _SYMBOL_PAT.match(str(v).strip()))
        code_hits = sum(1 for v in sample if _CODE_PAT.match(str(v).strip()))
        total = len(sample)
        if total > 0:
            if sym_hits / total > 0.5:
                symbol_candidates.append(col)
            elif code_hits / total > 0.5:
                code_candidates.append(col)

    return symbol_candidates, code_candidates


def build_code_lookup(data_dir: Path) -> dict[str, str]:
    """从 instruments 维表构建 code → symbol 映射。"""
    path = data_dir / "instruments" / "instruments.parquet"
    if not path.exists():
        return {}
    try:
        df = pl.read_parquet(path, glob=False, columns=["code", "symbol"])
        return dict(zip(df["code"].to_list(), df["symbol"].to_list()))
    except Exception:
        return {}


def normalize_symbol(series: pl.Series, lookup: dict[str, str] | None = None) -> pl.Series:
    """将 symbol 列标准化为 代码.交易所 格式。

    优先使用 instruments 维表查找 code → symbol，确保 100% 准确。
    查不到时按规则兜底：6开头 → .SH，其余 → .SZ。
    """
    _lookup = lookup or {}

    def _fix_one(val: str) -> str:
        if not val:
            return val
        val = val.strip()
        # 已经是标准格式（含 .），直接返回
        if "." in val:
            return val
        # 纯6位数字代码 → 优先查维表
        if len(val) == 6 and val.isdigit():
            mapped = _lookup.get(val)
            if mapped:
                return mapped
            # 兜底规则
            if val.startswith(("6",)):
                return f"{val}.SH"
            else:
                return f"{val}.SZ"
        return val

    return series.map_elements(_fix_one, return_dtype=pl.Utf8)


def apply_config_mapping(df: pl.DataFrame, config: ExtConfig, data_dir: Path) -> pl.DataFrame:
    """根据 config 的 symbol_map / code_map 自动生成 symbol 和 code 列。"""
    sm = config.symbol_map or {}
    cm = config.code_map or {}

    if sm.get("type") == "mapped" and sm["col"] in df.columns:
        df = df.with_columns(df[sm["col"]].cast(pl.Utf8).alias("symbol"))

    if cm.get("type") == "mapped" and cm["col"] in df.columns:
        df = df.with_columns(df[cm["col"]].cast(pl.Utf8).alias("code"))

    if "symbol" not in df.columns and sm.get("type") == "computed":
        if sm.get("from") == "code" and "code" in df.columns:
            lookup = build_code_lookup(data_dir)
            df = df.with_columns(normalize_symbol(df["code"].cast(pl.Utf8), lookup).alias("symbol"))

    if "code" not in df.columns and cm.get("type") == "computed":
        if cm.get("from") == "symbol" and "symbol" in df.columns:
            df = df.with_columns(
                df["symbol"].cast(pl.Utf8).str.split(".").list.first().alias("code")
            )

    if "symbol" in df.columns and "code" not in df.columns:
        df = df.with_columns(
            df["symbol"].cast(pl.Utf8).str.split(".").list.first().alias("code")
        )
    elif "code" in df.columns and "symbol" not in df.columns:
        lookup = build_code_lookup(data_dir)
        df = df.with_columns(normalize_symbol(df["code"].cast(pl.Utf8), lookup).alias("symbol"))

    if "symbol" in df.columns:
        lookup = build_code_lookup(data_dir)
        df = df.with_columns(normalize_symbol(df["symbol"].cast(pl.Utf8), lookup))

    return df


# 编码识别与转换的分块大小，与 ext_data 上传写入用的块大小一致。
_TRANSCODE_CHUNK_BYTES = 1024 * 1024


def _decodes_as(file_path: Path, encoding: str) -> bool:
    """整个文件能否按 encoding 完整解码，逐块判断，不把文件读进内存。"""
    decoder = codecs.getincrementaldecoder(encoding)()
    try:
        with file_path.open("rb") as src:
            while chunk := src.read(_TRANSCODE_CHUNK_BYTES):
                decoder.decode(chunk)
            decoder.decode(b"", True)  # 结尾处的半个字符也算解码失败
    except UnicodeDecodeError:
        return False
    return True


def _transcode_to_utf8(file_path: Path, out_path: Path, encoding: str) -> bool:
    """按 encoding 逐块转成 UTF-8 写入 out_path；解码失败则删除半成品返回 False。

    增量解码器负责跨块边界的多字节字符：GBK 一个汉字两字节，正好落在块边界
    上时前半截会被留到下一块，不会被误判成解码失败。
    """
    decoder = codecs.getincrementaldecoder(encoding)()
    try:
        with (
            file_path.open("rb") as src,
            out_path.open("w", encoding="utf-8", newline="") as dst,
        ):
            while chunk := src.read(_TRANSCODE_CHUNK_BYTES):
                dst.write(decoder.decode(chunk))
            dst.write(decoder.decode(b"", True))
    except UnicodeDecodeError:
        out_path.unlink(missing_ok=True)
        return False
    return True


def ensure_utf8_csv(file_path: Path) -> Path:
    """确保 CSV 文件以 UTF-8 编码可读，非 UTF-8（如 GBK/GB18030）则转换。

    国内行情软件（同花顺/东财/通达信）和 Windows 中文 Excel 导出的 CSV 多为
    GBK 系编码，Polars 的 read_csv 默认按 UTF-8 解析会抛 "invalid utf-8 sequence"。
    这里在交给 Polars 前做一次编码规范化。

    返回值：若已是 UTF-8 则返回原路径；否则在同目录写一个 *.utf8 文件并返回它
    （调用方用临时目录，随目录一起清理）。
    """
    # BOM 处理：UTF-8-SIG 等带 BOM 文件直接交给 Polars（它认识 BOM）
    if _decodes_as(file_path, "utf-8"):
        return file_path  # 已是合法 UTF-8
    # 依次尝试常见中文编码，第一个能完整解码的即为命中
    for enc in ("gb18030", "gbk", "gb2312", "big5"):
        out_path = file_path.with_suffix(file_path.suffix + ".utf8")
        if not _transcode_to_utf8(file_path, out_path, enc):
            continue
        logger.info("CSV 编码转换 %s → %s (%s)", file_path.name, out_path.name, enc)
        return out_path
    # 都无法解码：返回原路径，让 Polars 抛出更精确的原始错误
    return file_path


def parse_upload_file(file_path: Path, symbol_col: str = "symbol", data_dir: Path | None = None) -> pl.DataFrame:
    """解析上传的 CSV / Excel 文件为 Polars DataFrame。"""
    suffix = file_path.suffix.lower()
    if suffix == ".csv":
        df = pl.read_csv(ensure_utf8_csv(file_path), infer_schema_length=10000)
    elif suffix in (".xlsx", ".xls"):
        df = pl.read_excel(file_path)
    else:
        raise ValueError(f"不支持的文件格式: {suffix}")

    if symbol_col not in df.columns:
        # 尝试模糊匹配
        candidates = [c for c in df.columns if c.lower() in ("symbol", "code", "代码", "标的")]
        if candidates:
            df = df.rename({candidates[0]: symbol_col})
        else:
            raise ValueError(f"未找到标的代码列 (symbol)，可选列: {df.columns}")

    # 确保 symbol 列为字符串并标准化
    lookup = build_code_lookup(data_dir) if data_dir else None
    df = df.with_columns(normalize_symbol(df[symbol_col].cast(pl.Utf8), lookup))
    return df


def cast_df_to_schema(df: pl.DataFrame, fields: list[ExtField]) -> pl.DataFrame:
    """按配置的字段类型转换 DataFrame 列类型。

    List → string 的处理: 上游接口常返回数组字段 (如 concepts: ["AI", "芯片"]),
    若声明为 string, 直接 cast 会抛 `cannot cast List type`。
    这里把列表元素先转字符串再以分号拼接, 与 _flatten_concept_rows 保持一致。
    """
    schema = df.schema
    for f in fields:
        target = _POLARS_DTYPE_MAP.get(f.dtype, pl.Utf8)
        if f.name not in df.columns:
            # Optional observations may not exist yet (for example the first
            # auction snapshot). Keep their declared type without inventing a value.
            df = df.with_columns(pl.lit(None, dtype=target).alias(f.name))
            schema[f.name] = target
            continue
        src = schema[f.name]
        if isinstance(src, pl.List) and target == pl.Utf8:
            df = df.with_columns(
                pl.col(f.name).cast(pl.List(pl.Utf8)).list.join(";").cast(target)
            )
        else:
            df = df.with_columns(pl.col(f.name).cast(target))
    return df


def _config_dir(config_id: str, data_dir: Path) -> Path:
    """返回扩展配置的根目录 data/ext_data/{config_id}/。"""
    return data_dir / "ext_data" / config_id


def empty_ext_dataframe(config: ExtConfig) -> pl.DataFrame:
    """按配置字段构造 0 行带类型的 DataFrame (用于合法 0 命中交易日落盘占位)。"""
    schema: dict[str, pl.DataType] = {}
    if not config.market_level:
        schema["symbol"] = pl.Utf8
    for f in config.fields:
        schema[f.name] = _POLARS_DTYPE_MAP.get(f.dtype, pl.Utf8)
    if not schema:
        schema["symbol"] = pl.Utf8
    return pl.DataFrame(schema=schema)


def write_ext_parquet(
    df: pl.DataFrame,
    config: ExtConfig,
    data_dir: Path,
    snapshot_date: date | None = None,
    *,
    keep_strategy_cache: bool = False,
    allow_empty: bool = False,
    replace_partition: bool = False,
) -> int:
    """将 DataFrame 写入扩展数据 Parquet。

    目录结构:
      - snapshot:  data/ext_data/{id}/part.parquet（与 config.json 同级，覆盖写）
      - timeseries: data/ext_data/{id}/timeseries/date=xxx/part.parquet（按日分区）

    allow_empty=True 时允许写入 0 行带类型分区，用于区分「当日已扫描但无命中」与「未扫描」。
    replace_partition=True 时以本次完整结果原子覆盖当日分区（适用于每日快照型采集器，
    避免重跑后残留旧行；不适用于带 time_field 的日内增量多盘表）。

    Returns:
        写入行数。
    """
    if df.is_empty():
        if not allow_empty:
            return 0
        df = empty_ext_dataframe(config)

    # 缺省分区日期按北京日期, 与定时拉取 (ext_pull.fetch_and_ingest) 同口径
    snap = snapshot_date or cn_today()
    cfg_dir = _config_dir(config.id, data_dir)

    # 标准化 symbol 列: 用维表查找 → 准确匹配交易所
    if not df.is_empty() and "symbol" in df.columns:
        lookup = build_code_lookup(data_dir)
        df = df.with_columns(normalize_symbol(df["symbol"], lookup))

    if config.mode == "snapshot":
        # 快照: 与 config.json 同级，直接覆盖
        cfg_dir.mkdir(parents=True, exist_ok=True)
        out_path = cfg_dir / "part.parquet"
    else:
        # 时序: timeseries/ 下按日期分区
        out_dir = cfg_dir / "timeseries" / f"date={snap}"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / "part.parquet"

        # time_field 配置为保留名: 注入拉取时刻, 盘中每次拉取各存一盘
        # (同批一次注入 → 批内仍按 symbol 收敛; 不同批次不同盘)。
        tf = config.pull.time_field if config.pull else None
        if tf == PLATE_TS_FIELD and PLATE_TS_FIELD not in df.columns:
            df = df.with_columns(pl.lit(_pull_ts_value()).alias(PLATE_TS_FIELD))

    tf = config.pull.time_field if config.pull and config.mode != "snapshot" else None
    if tf and not df.is_empty() and (tf not in df.columns or df[tf].null_count()):
        raise ValueError(f"扩展数据时间字段 '{tf}' 缺失或为空, 原数据保持不变")

    # Normalize configured types before merging: an initially empty float column
    # and a later integer/float observation still belong to the same field.
    df = cast_df_to_schema(df, config.fields)
    key = ["symbol" if "symbol" in df.columns else df.columns[0]]
    if tf and tf in df.columns and tf not in key:
        key.append(tf)

    if out_path.exists() and not (replace_partition and not tf):
        existing = cast_df_to_schema(pl.read_parquet(out_path, glob=False), config.fields)
        old_schema, new_schema = existing.schema, df.schema
        for name in old_schema.keys() & new_schema.keys():
            old_type, new_type = old_schema[name], new_schema[name]
            if (
                old_type != new_type and old_type != pl.Null and new_type != pl.Null
                and not (old_type.is_numeric() and new_type.is_numeric())
            ):
                raise ValueError(
                    f"扩展字段 '{name}' 类型不兼容 ({old_type} / {new_type}), 原数据保持不变"
                )
        # Union optional columns by name; incompatible schemas must fail before
        # atomic replacement, never fall back to discarding the existing rows.
        df = pl.concat([existing, df], how="diagonal_relaxed")

    if not df.is_empty():
        df = df.unique(subset=key, keep="last", maintain_order=True)
    if config.mode != "snapshot" and not df.is_empty():
        # 日内序列表: 分区内按 [symbol, 时间列] 升序落盘。读侧 (screener._load_ext_value_maps、
        # ext_factors 因子帧、板块资金流) 按 symbol unique(keep="last") 收敛到一行, 只认行序;
        # 上游及不同批次不保证时间序, 不排序时可能把更早的盘次当作末盘
        tf = config.pull.time_field if config.pull else None
        if tf and tf in df.columns:
            df = df.sort(["symbol", tf] if "symbol" in df.columns else [tf], maintain_order=True)
    # 中断时保留旧分区, 避免读侧看到半截文件。
    atomic_write_parquet(df, out_path)
    logger.info("扩展表写入: %s → %s (%d 行)", config.id, out_path, len(df))
    # 扩展列已接入 enriched 帧/因子注册表: 写入后必须失效相关缓存
    _invalidate_ext_derived(data_dir, keep_strategy_cache=keep_strategy_cache)
    return len(df)


def _invalidate_ext_derived(data_dir: Path, *, keep_strategy_cache: bool = False) -> None:
    """扩展数据/配置变更 → 扩展帧缓存 + 因子同步状态 + 策略结果缓存。

    惰性导入避免与 ext_factors (反向惰性引用本模块) 构成模块级环。
    repo 内存 enriched 缓存由 API 层 repo.clear_cache() 补充清理。
    keep_strategy_cache 语义见 ext_factors.invalidate_ext_caches。
    """
    try:
        from app.factors.ext_factors import invalidate_ext_caches

        invalidate_ext_caches(data_dir, keep_strategy_cache=keep_strategy_cache)
    except Exception as e:
        logger.warning("扩展数据缓存失效失败: %s", e)


def delete_ext_parquet(config_id: str, data_dir: Path) -> None:
    """删除扩展数据源关联的所有 Parquet 数据（保留 config.json）。

    - snapshot: 删除 ext_data/{id}/part.parquet
    - timeseries: 删除 ext_data/{id}/timeseries/ 目录
    """
    cfg_dir = _config_dir(config_id, data_dir)
    # 删除快照文件
    snap = cfg_dir / "part.parquet"
    if snap.exists():
        snap.unlink()
    # 删除时序目录
    ts_dir = cfg_dir / "timeseries"
    if ts_dir.exists():
        import shutil
        shutil.rmtree(ts_dir, ignore_errors=True)
    _invalidate_ext_derived(data_dir)


def fix_symbol_format(config: ExtConfig, data_dir: Path) -> int:
    """扫描该扩展配置的所有 Parquet 文件，将 symbol 列标准化为 代码.交易所 格式。

    - snapshot: 扫描 ext_data/{id}/part.parquet
    - timeseries: 扫描 ext_data/{id}/timeseries/date=xxx/part.parquet

    Returns:
        修复的文件数。
    """
    cfg_dir = _config_dir(config.id, data_dir)
    if not cfg_dir.exists():
        return 0

    # 收集需要扫描的 parquet 文件列表
    parquet_files: list[Path] = []
    if config.mode == "snapshot":
        p = cfg_dir / "part.parquet"
        if p.exists():
            parquet_files.append(p)
    else:
        ts_dir = cfg_dir / "timeseries"
        if ts_dir.exists():
            for part_dir in sorted(ts_dir.iterdir()):
                if not part_dir.is_dir() or not part_dir.name.startswith("date="):
                    continue
                p = part_dir / "part.parquet"
                if p.exists():
                    parquet_files.append(p)

    fixed = 0
    lookup = build_code_lookup(data_dir)
    for parquet_path in parquet_files:
        try:
            df = pl.read_parquet(parquet_path, glob=False)
            if "symbol" not in df.columns:
                continue
            old = df["symbol"].to_list()
            df = df.with_columns(normalize_symbol(df["symbol"], lookup))
            new = df["symbol"].to_list()
            if old != new:
                atomic_write_parquet(df, parquet_path)
                fixed += 1
                logger.info("代码格式修复: %s/%s (%d 行)", config.id, parquet_path.parent.name, len(df))
        except Exception as e:
            logger.warning("代码格式修复跳过 %s: %s", parquet_path, e)

    return fixed


def rows_to_parquet(
    rows: list[dict],
    config: ExtConfig,
    data_dir: Path,
    snapshot_date: date | None = None,
    *,
    keep_strategy_cache: bool = False,
    allow_empty: bool = False,
    replace_partition: bool = False,
) -> int:
    """将 JSON 行列表转为 DataFrame 写入 Parquet，复用 write_ext_parquet 的存储逻辑。

    Returns:
        写入行数。
    """
    if not rows:
        if not allow_empty:
            return 0
        df = empty_ext_dataframe(config)
    else:
        # Sparse fields can first appear in later snapshots, beyond Polars' default
        # 100-row inference window. Infer across this response so those keys survive.
        df = pl.DataFrame(rows, infer_schema_length=None)
        df = apply_config_mapping(df, config, data_dir)
        if "symbol" in df.columns:
            df = df.with_columns(pl.col("symbol").cast(pl.Utf8))
    return write_ext_parquet(
        df, config, data_dir, snapshot_date=snapshot_date,
        keep_strategy_cache=keep_strategy_cache,
        allow_empty=allow_empty,
        replace_partition=replace_partition,
    )
