"""用户偏好设置持久化。

存储位置: data/user_data/preferences.json
沿用 secrets_store 的 merge-write 模式,但不做 chmod 0600 (非敏感数据)。
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
import secrets
import threading
from collections.abc import Iterable
from contextlib import contextmanager
from pathlib import Path

from app.services.fs_utils import atomic_write_text

logger = logging.getLogger(__name__)

# 进程内缓存: 行情轮询线程一轮会调用 8~12 次 getter, 每次读盘+parse 是纯重复;
# 文件仅在用户改设置时变化, 以 (mtime_ns, size) 签名判断是否重读。
_cache: dict | None = None
_cache_sig: tuple[int, int] | None = None


def _path() -> Path:
    from app.config import settings
    p = settings.data_dir / "user_data" / "preferences.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


_SAVE_LOCK = threading.RLock()


def _invalidate_cache() -> None:
    global _cache, _cache_sig
    with _SAVE_LOCK:
        _cache = None
        _cache_sig = None


def data_source_stamp() -> tuple:
    """Opaque config version; routine last-fetch persistence must not invalidate pulls."""
    from app.config import settings

    data = load()
    data.pop("last_fetch_ms", None)
    data.pop("chart_indicators", None)
    data.pop("stock_preview_daily_bars", None)
    data.pop("stock_preview_prefetch", None)
    data.pop("stock_preview_periods", None)
    data.pop("stock_info_bar_layout", None)
    data.pop("screener_result_columns", None)
    data.pop("screener_column_profiles", None)
    data.pop("index_intraday_equal_weight_enabled", None)
    result = [hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()]
    for name in ("secrets.json",):
        path = settings.data_dir / "user_data" / name
        try:
            stat = path.stat()
            result.append((stat.st_mtime_ns, stat.st_size))
        except FileNotFoundError:
            result.append(None)
    return (str(settings.data_dir.resolve()), *result)


def load() -> dict:
    """读取 preferences.json (带 mtime 签名缓存)。返回深拷贝, 调用方可自由修改。

    整段读盘纳入 _SAVE_LOCK: 既消除 _cache 读写 TOCTOU, 也防止 Windows 下并发
    save() 的 os.replace 因读句柄未关闭触发 PermissionError (WinError 5/32)。
    """
    global _cache, _cache_sig
    with _SAVE_LOCK:
        p = _path()
        try:
            sig = (p.stat().st_mtime_ns, p.stat().st_size)
        except OSError:
            return {}
        if _cache is not None and sig == _cache_sig:
            return copy.deepcopy(_cache)
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except Exception as e:
            logger.warning("preferences.json malformed: %s", e)
            return {}
        _cache = data
        _cache_sig = sig
        return copy.deepcopy(data)


@contextmanager
def mutation():
    """Serialize multi-step preference changes with ordinary merge-writes."""
    with _SAVE_LOCK:
        yield


def save(updates: dict) -> dict:
    """合并写入。返回新内容。

    锁内 read-modify-write: FastAPI 同步端点跑线程池, 并行 PUT 各自基于旧快照
    写盘会互相覆盖 (实测: 压缩总开关并行写分时/日K两键, 后写者把先写者覆盖)。
    """
    with _SAVE_LOCK:
        current = load()
        current.update(updates)
        atomic_write_text(
            _path(), json.dumps(current, indent=2, ensure_ascii=False),
        )
        _invalidate_cache()
    return current


def get_realtime_quotes_enabled() -> bool:
    return load().get("realtime_quotes_enabled", False)


def get_index_intraday_equal_weight_enabled() -> bool:
    """是否开启侧栏指数分时等权黄线计算 (默认 True)。"""
    return bool(load().get("index_intraday_equal_weight_enabled", True))


# ── 集合竞价策略评估窗口 ──────────────────────────────
# 竞价策略要在开盘前出结果 (默认 9:26 左右), 才能在 9:30 前留出决策时间。
# 窗口必须晚于数据源的定型时刻: 9:25 撮合后逐股结果还要刷新 30~45s, TSP-Hub
# 的定型盘约 9:25:40~9:26:10 落盘, 本地增量拉取再等一个轮询周期。数据源行为
# 会变 (2026-11 之前 9:24 就有数据, 之后要到 9:25), 故做成可配置而非写死。
_AUCTION_WINDOW_DEFAULT_START = "09:25:30"
_AUCTION_WINDOW_DEFAULT_END = "09:30:00"


def _norm_clock(value, default: str) -> str:
    """"HH:MM" / "HH:MM:SS" 归一为 "HH:MM:SS"; 非法值回退默认 (fail-safe)。"""
    text = str(value or "").strip()
    parts = text.split(":")
    if len(parts) not in (2, 3):
        return default
    try:
        hh, mm = int(parts[0]), int(parts[1])
        ss = int(parts[2]) if len(parts) == 3 else 0
    except ValueError:
        return default
    if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
        return default
    return f"{hh:02d}:{mm:02d}:{ss:02d}"


def get_auction_strategy_window() -> tuple[bool, str, str]:
    """竞价策略评估窗口 (enabled, start, end)。默认 09:25:30~09:30:00 开启。

    窗口内只评估 type=strategy 规则: 竞价策略读的是 9:25 撮合定型盘 (口径正确),
    而价格/信号/板块类规则仍锁连续竞价时段, 避免用竞价指示价误触发。
    """
    data = load()
    enabled = bool(data.get("auction_strategy_window_enabled", True))
    start = _norm_clock(data.get("auction_strategy_window_start"), _AUCTION_WINDOW_DEFAULT_START)
    end = _norm_clock(data.get("auction_strategy_window_end"), _AUCTION_WINDOW_DEFAULT_END)
    return enabled, start, end


def set_auction_strategy_window(
    *, enabled: bool | None = None, start: str | None = None, end: str | None = None,
) -> tuple[bool, str, str]:
    """保存竞价策略评估窗口。只更新传入的字段, 其余保持原值。"""
    updates: dict = {}
    if enabled is not None:
        updates["auction_strategy_window_enabled"] = bool(enabled)
    if start is not None:
        updates["auction_strategy_window_start"] = _norm_clock(
            start, _AUCTION_WINDOW_DEFAULT_START)
    if end is not None:
        updates["auction_strategy_window_end"] = _norm_clock(
            end, _AUCTION_WINDOW_DEFAULT_END)
    if updates:
        save(updates)
    return get_auction_strategy_window()


def get_watchlist_groups_in_nav() -> bool:
    """自选分组是否显示在侧边栏（可展开二级子菜单）。默认 False。"""
    return load().get("watchlist_groups_in_nav", False)


def get_realtime_quote_interval() -> float:
    return load().get("realtime_quote_interval", 6.0)


def set_realtime_quote_interval(interval: float) -> float:
    """保存行情轮询间隔（不在此做 min/max 校验，由调用方按档位限制）。

    走 save() 而不是自己 load + write_text: 锁外的 read-modify-write 会用旧快照
    整体覆盖文件, 把并发写入的另一个偏好丢掉 (见 save 的 docstring)。
    """
    save({"realtime_quote_interval": interval})
    return interval


def get_minute_sync_enabled() -> bool:
    return load().get("minute_sync_enabled", False)


STOCK_PREVIEW_DAILY_BARS_MAX = 2**53 - 1  # JavaScript 安全整数上限


def valid_stock_preview_daily_bars(value: object) -> bool:
    return type(value) is int and 1 <= value <= STOCK_PREVIEW_DAILY_BARS_MAX


def get_stock_preview_daily_bars() -> int:
    value = load().get("stock_preview_daily_bars")
    return value if valid_stock_preview_daily_bars(value) else 60


def get_stock_preview_prefetch() -> bool:
    # 旧配置沿用原有的邻股预取行为。
    return load().get("stock_preview_prefetch") is not False


BUILTIN_STOCK_PREVIEW_PERIOD_IDS = frozenset(
    {"daily", "intraday", "weekly", "monthly", "quarterly", "yearly", "m1", "m5", "m15", "m30", "m60"}
)
_BUILTIN_MINUTE_MULTIPLIERS = frozenset({1, 5, 15, 30, 60})
STOCK_PREVIEW_SIDE_INTRADAY_MODES = frozenset({"daily_only", "always", "off"})
STOCK_PREVIEW_SIDE_PANEL_FIELDS = frozenset({"side_panel", "side_indicator_mode", "side_auto_pairs"})
_SIDE_PANEL_EXTENSION = re.compile(r"extension:[a-z0-9]+(?:[._-][a-z0-9]+)*")

DEFAULT_STOCK_PREVIEW_PERIODS: dict = {
    "default_period": "daily",
    "pinned": ["daily", "intraday"],
    "menu": ["weekly", "monthly", "m15", "m60"],
    "custom": [],
    "side_intraday": "daily_only",
    "side_panel": "intraday",
    "side_indicator_mode": "compact",
    "side_auto_pairs": {},
}


def validate_stock_preview_periods(raw: object) -> dict:
    """校验并规范化个股详情周期配置；非法时抛 ValueError。"""
    if not isinstance(raw, dict):
        raise ValueError("个股详情周期配置必须为对象")

    allowed_keys = {"default_period", "pinned", "menu", "custom", "side_intraday"} | STOCK_PREVIEW_SIDE_PANEL_FIELDS
    unknown = set(raw.keys()) - allowed_keys
    if unknown:
        raise ValueError(f"包含未知配置项: {', '.join(sorted(unknown))}")

    raw_custom = raw.get("custom", [])
    if not isinstance(raw_custom, list) or len(raw_custom) > 12:
        raise ValueError("自定义周期列表无效或超过上限(12)")
    custom: list[dict] = []
    custom_ids: set[str] = set()
    for item in raw_custom:
        if not isinstance(item, dict):
            raise ValueError("自定义周期项必须为对象")
        unit = item.get("unit")
        mult = item.get("multiplier")
        if unit not in ("day", "minute") or type(mult) is not int:
            raise ValueError("自定义周期单位仅支持 day/minute，倍数必须为整数")
        if unit == "day" and not (2 <= mult <= 120):
            raise ValueError("自定义日周期必须在 2~120 交易日之间")
        if unit == "minute" and (not (2 <= mult <= 240) or mult in _BUILTIN_MINUTE_MULTIPLIERS):
            raise ValueError("自定义分钟周期必须在 2~240 分钟之间且不能与内置周期重复")
        expected_id = f"custom:{mult}{'d' if unit == 'day' else 'm'}"
        item_id = item.get("id", expected_id)
        if item_id != expected_id:
            raise ValueError(f"自定义周期 ID 与规则不匹配: {item_id}")
        if expected_id in custom_ids:
            raise ValueError(f"自定义周期重复: {expected_id}")
        raw_label = item.get("label")
        default_label = f"{mult}日" if unit == "day" else f"{mult}分"
        label = (raw_label.strip() if isinstance(raw_label, str) else "") or default_label
        if len(label) > 16:
            raise ValueError("自定义周期名称不能超过 16 个字符")
        custom_ids.add(expected_id)
        custom.append({"id": expected_id, "unit": unit, "multiplier": mult, "label": label})

    valid_ids = BUILTIN_STOCK_PREVIEW_PERIOD_IDS | custom_ids

    def _clean_list(name: str, default: list[str], *, allow_empty: bool, max_len: int) -> list[str]:
        val = raw.get(name, default)
        if not isinstance(val, list):
            raise ValueError(f"{name} 必须为列表")
        cleaned: list[str] = []
        seen: set[str] = set()
        for entry in val:
            if not isinstance(entry, str) or entry not in valid_ids:
                raise ValueError(f"{name} 包含无效周期: {entry}")
            if entry not in seen:
                seen.add(entry)
                cleaned.append(entry)
        if not allow_empty and not cleaned:
            raise ValueError(f"{name} 至少保留一个周期")
        if len(cleaned) > max_len:
            raise ValueError(f"{name} 超过上限({max_len})")
        return cleaned

    pinned = _clean_list("pinned", list(DEFAULT_STOCK_PREVIEW_PERIODS["pinned"]), allow_empty=False, max_len=12)
    pinned_set = set(pinned)
    menu_raw = _clean_list("menu", list(DEFAULT_STOCK_PREVIEW_PERIODS["menu"]), allow_empty=True, max_len=24)
    menu = [pid for pid in menu_raw if pid not in pinned_set]

    default_period = raw.get("default_period", DEFAULT_STOCK_PREVIEW_PERIODS["default_period"])
    if not isinstance(default_period, str) or default_period not in valid_ids:
        raise ValueError(f"默认周期无效: {default_period}")

    side_intraday = raw.get("side_intraday", DEFAULT_STOCK_PREVIEW_PERIODS["side_intraday"])
    if not isinstance(side_intraday, str) or side_intraday not in STOCK_PREVIEW_SIDE_INTRADAY_MODES:
        raise ValueError(f"副面板展开模式无效: {side_intraday}")

    side_panel = raw.get("side_panel", DEFAULT_STOCK_PREVIEW_PERIODS["side_panel"])
    if not isinstance(side_panel, str) or (
        side_panel != "auto" and side_panel not in valid_ids and not _SIDE_PANEL_EXTENSION.fullmatch(side_panel)
    ):
        raise ValueError(f"副面板类型无效: {side_panel}")
    side_indicator_mode = raw.get("side_indicator_mode", DEFAULT_STOCK_PREVIEW_PERIODS["side_indicator_mode"])
    if side_indicator_mode not in ("compact", "custom"):
        raise ValueError("副面板指标模式仅支持 compact/custom")
    side_auto_pairs = raw.get("side_auto_pairs", {})
    if not isinstance(side_auto_pairs, dict):
        raise ValueError("副面板自动配对必须为对象")
    for source, target in side_auto_pairs.items():
        if source == "intraday" or source not in valid_ids or not isinstance(target, str) or (
            target not in valid_ids or target == source
        ):
            raise ValueError(f"副面板自动配对周期无效: {source}")

    return {
        "default_period": default_period,
        "pinned": pinned,
        "menu": menu,
        "custom": custom,
        "side_intraday": side_intraday,
        "side_panel": side_panel,
        "side_indicator_mode": side_indicator_mode,
        "side_auto_pairs": dict(side_auto_pairs),
    }


def get_stock_preview_periods() -> dict:
    raw = load().get("stock_preview_periods")
    try:
        return validate_stock_preview_periods({} if raw is None else raw)
    except ValueError:
        return validate_stock_preview_periods({})


def get_minute_intraday_refresh() -> bool:
    """自选列表分时图是否跟随实时行情刷新。

    默认值随权限: 有实时行情权限 (Pro+) 的用户默认开启, 否则关闭。
    用户主动设置过的 (key 存在) 以用户选择为准, 即使是 False 也尊重。
    """
    data = load()
    if "minute_intraday_refresh" in data:
        return bool(data["minute_intraday_refresh"])
    # 未设置过: 有权限默认开, 无权限默认关。
    try:
        from app.services.quote_service import QuoteService
        return QuoteService.is_realtime_allowed()
    except Exception:
        return False


# 分时图实时刷新间隔允许范围 (秒)。下限 3s, 上限 60s。
_INTRADAY_REFRESH_INTERVAL_MIN = 3
_INTRADAY_REFRESH_INTERVAL_MAX = 60


def get_minute_intraday_refresh_interval() -> int:
    """分时图实时刷新轮询间隔 (秒)。默认 6s, 范围 [3, 60]。"""
    return max(_INTRADAY_REFRESH_INTERVAL_MIN,
               min(_INTRADAY_REFRESH_INTERVAL_MAX,
                   int(load().get("minute_intraday_refresh_interval", 6))))


# 监控中心个股通知 ext 字段默认配置 (与 ext_presets 内置预设对齐)
_MONITOR_EXT_FIELDS_DEFAULT = {
    "concept": "ext_gn_ths.所属概念",
    "industry": "ext_hy_ths.所属同话顺行业",
}


def _normalize_ext_field(raw) -> dict | None:
    """规范化单个 ext 字段配置, 兼容旧字符串格式 ("id.field") 和新对象格式。

    新格式: {"field": "id.field", "maxTags": N, "hiddenIndices": [...]}
    maxTags=0 或缺省=不限制; hiddenIndices 指定要隐藏的位置 (0-based)。
    """
    if raw is None:
        return None
    # 旧格式: 纯字符串 "configId.fieldName"
    if isinstance(raw, str):
        return {"field": raw}
    if isinstance(raw, dict):
        field = raw.get("field")
        if not field:
            return None
        return {
            "field": field,
            "maxTags": int(raw["maxTags"]) if raw.get("maxTags") else 0,
            "hiddenIndices": [int(i) for i in raw["hiddenIndices"]] if raw.get("hiddenIndices") else [],
        }
    return None


def get_monitor_ext_fields() -> dict:
    """监控中心个股通知要展示的 ext 字段 (concept/industry)。

    返回 {"concept": {"field", "maxTags", "hiddenIndices"} | None, ...}。
    后端只需读 .field 构建 ext_columns; maxTags/hiddenIndices 供前端渲染裁剪。
    兼容旧字符串格式 ("id.field") 自动升级。
    """
    data = load()
    raw = data.get("monitor_ext_fields")
    if raw is None:
        return {
            "concept": {"field": _MONITOR_EXT_FIELDS_DEFAULT["concept"]},
            "industry": {"field": _MONITOR_EXT_FIELDS_DEFAULT["industry"]},
        }
    return {
        "concept": _normalize_ext_field(raw.get("concept")),
        "industry": _normalize_ext_field(raw.get("industry")),
    }


def get_minute_sync_days() -> int:
    return max(1, min(30, load().get("minute_sync_days", 5)))


def get_minute_sync_segment_days() -> int:
    """分钟 K 拉取的单段大小(交易日)。默认 20,范围 [5, 30]。

    每段拉完后立即落盘(流式),避免全量攒内存导致 OOM。
    段越小内存峰值越低但总耗时越长(限速 sleep 随段数线性增加);
    物理上限 ~41 交易日(TickFlow 单次 10000 根 / 一天 241 根 ≈ 41 天),max=30 留出余量。
    """
    return max(5, min(30, load().get("minute_sync_segment_days", 20)))

# ===== 盘中分钟增量刷新 (Expert 专有) =====

# 稳态轮为 intraday.universe 单请求增量, 无脉冲并发, 间隔可低至 3s;
# 全天修复轮 (intraday.batch 28 块爆发) 的 rpm 安全与间隔无关, 由轮次
# 调度 max(间隔, 单轮完成) 天然防重叠。
_MINUTE_REFRESH_INTERVAL_MIN = 3
_MINUTE_REFRESH_INTERVAL_MAX = 120


def get_minute_refresh_enabled() -> bool:
    """盘中分钟K增量落盘开关。默认关闭; 能力门控 (Expert) 在服务层判断。"""
    return bool(load().get("minute_refresh_enabled", False))


def get_minute_refresh_interval() -> int:
    """盘中分钟增量刷新间隔(秒)。默认 6,范围 [3, 120]。"""
    return max(
        _MINUTE_REFRESH_INTERVAL_MIN,
        min(_MINUTE_REFRESH_INTERVAL_MAX, int(load().get("minute_refresh_interval", 6))),
    )


# ===== 数据源选择 (默认 TickFlow；第一阶段仅日K切换入口) =====

_ALLOWED_DATA_PROVIDERS = {"tickflow"}
DATA_SOURCE_JOB_TIMEOUT_MIN_S = 60


def get_data_source_job_timeout_s() -> int:
    """返回普通数据后台任务的卡死判定时间(秒)。"""
    from app.services.pipeline_jobs import DEFAULT_JOB_TIMEOUT_S
    raw = load().get("data_source_job_timeout_s", DEFAULT_JOB_TIMEOUT_S)
    try:
        timeout_s = int(raw)
    except (TypeError, ValueError):
        timeout_s = DEFAULT_JOB_TIMEOUT_S
    return max(DATA_SOURCE_JOB_TIMEOUT_MIN_S, timeout_s)


def get_data_source_long_job_timeout_s() -> int:
    """返回分钟 K 全市场等长任务的卡死判定时间(秒)。"""
    from app.services.pipeline_jobs import LONG_JOB_TIMEOUT_S
    raw = load().get(
        "data_source_long_job_timeout_s",
        LONG_JOB_TIMEOUT_S,
    )
    try:
        timeout_s = int(raw)
    except (TypeError, ValueError):
        timeout_s = LONG_JOB_TIMEOUT_S
    return max(DATA_SOURCE_JOB_TIMEOUT_MIN_S, timeout_s)


def get_minute_batch_compress() -> bool:
    """分时详情与批量响应是否启用 gzip 传输压缩。默认开启 (公网部署传输是大头);
    本机/内网可关闭省服务端 CPU。每次请求即时读取, 开关保存后立即生效。
    """
    raw = load().get("minute_batch_compress", True)
    return bool(raw)


def get_daily_batch_compress() -> bool:
    """日K详情与批量响应是否启用 gzip 传输压缩 (与分时各自独立配置)。默认开启。"""
    raw = load().get("daily_batch_compress", True)
    return bool(raw)


# ===== 批量端点单请求标的数上限 (daily-batch / minute-batch) =====
# 这两个上限是「单请求成本」的闸门, 不是业务契约: 成本 ≈ 标的数 × 每只根数
# (日K 约 12 根, 分时约 240 根, 差 20 倍), 所以两档独立配置而非共用一个数。
# 上限同时也是前端的单批分块大小 —— 前端读同一偏好分块, 不会发出必然被拒的
# 请求 (此前 400/300/300 三处硬编码, 任一处不一致即全站 400)。
def get_daily_batch_symbols() -> int:
    """daily-batch 单请求标的数上限。默认 2000, 范围 [50, 5000]。"""
    raw = load().get("daily_batch_symbols", 400)
    try:
        size = int(raw)
    except (TypeError, ValueError):
        size = 400
    return max(50, min(5000, size))


def set_daily_batch_symbols(size: int) -> int:
    size = max(50, min(5000, int(size)))
    save({"daily_batch_symbols": size})
    return size


def get_minute_batch_symbols() -> int:
    """minute-batch 单请求标的数上限。默认 400, 范围 [50, 2000]。

    分时每只回 ~240 根 (日K ~12 根), 同样的标的数内存/传输量高一个量级,
    因此上限与推荐区间都比日K保守。
    """
    raw = load().get("minute_batch_symbols", 400)
    try:
        size = int(raw)
    except (TypeError, ValueError):
        size = 400
    return max(50, min(2000, size))


def set_minute_batch_symbols(size: int) -> int:
    size = max(50, min(2000, int(size)))
    save({"minute_batch_symbols": size})
    return size


# ===== 回测/优化 worker RSS 上限 (GiB) =====
# 环境变量 TICK_WORKER_RSS_LIMIT_BYTES 仍是更高优先级的部署级覆盖 (见
# app/backtest/worker.py 的解析顺序); 这里只承接设置页的界面化配置。
_BACKTEST_RSS_LIMIT_GIB_DEFAULT = 6
_BACKTEST_RSS_LIMIT_GIB_MAX = 64


def get_backtest_worker_rss_limit_gib() -> int:
    """回测/优化独立 worker 的 RSS 上限 (GiB)。默认 6, 范围 [0, 64], 0 = 不限制。

    单位是 GiB 而非字节: 界面与报错文案均以 GiB 呈现, 换算只发生在
    worker.py 的字节级解析处, 避免两套单位并存。
    """
    raw = load().get("backtest_worker_rss_limit_gib", _BACKTEST_RSS_LIMIT_GIB_DEFAULT)
    try:
        gib = int(raw)
    except (TypeError, ValueError):
        gib = _BACKTEST_RSS_LIMIT_GIB_DEFAULT
    return max(0, min(_BACKTEST_RSS_LIMIT_GIB_MAX, gib))


def set_backtest_worker_rss_limit_gib(gib: int) -> int:
    gib = max(0, min(_BACKTEST_RSS_LIMIT_GIB_MAX, int(gib)))
    save({"backtest_worker_rss_limit_gib": gib})
    return gib


def _allowed_data_providers() -> set[str]:
    try:
        from app.data_providers import custom as custom_sources
        return _ALLOWED_DATA_PROVIDERS | custom_sources.names()
    except Exception:  # noqa: BLE001
        return set(_ALLOWED_DATA_PROVIDERS)


def _validated_provider(raw: str, pref_key: str) -> str:
    """数据源偏好白名单校验。非法/已卸载的源回退 tickflow 并告警。

    静默回退曾让「配了 fuyao 却全程走免费档」无从排查 (fuyao 事件的
    定位难点之一): 回退必须留痕。
    """
    if raw in _allowed_data_providers():
        return raw
    logger.warning(
        "数据源偏好 %s=%r 不在可用列表 %s, 回退 tickflow",
        pref_key, raw, sorted(_allowed_data_providers()))
    return "tickflow"


def configured_daily_data_provider() -> str:
    """Return the explicit selection before the legacy availability fallback."""
    return str(load().get("daily_data_provider", "tickflow") or "tickflow").lower()


def get_daily_data_provider() -> str:
    return _validated_provider(configured_daily_data_provider(), "daily_data_provider")


def get_adj_factor_provider() -> str:
    # 「跟随日K」(same_as_daily) 特殊值已下线: 存量配置里的旧值按非法值回退 tickflow
    return _validated_provider(configured_adj_factor_provider(), "adj_factor_provider")


def configured_adj_factor_provider() -> str:
    return str(load().get("adj_factor_provider", "tickflow") or "tickflow").lower()


def configured_minute_data_provider() -> str:
    return str(load().get("minute_data_provider", "tickflow") or "tickflow").lower()


def get_minute_data_provider() -> str:
    return _validated_provider(configured_minute_data_provider(), "minute_data_provider")


def get_full_minute_data_provider() -> str:
    provider = str(load().get("full_minute_data_provider", "tickflow") or "tickflow").lower()
    return _validated_provider(provider, "full_minute_data_provider")


def configured_depth5_data_provider() -> str:
    return str(load().get("depth5_data_provider", "tickflow") or "tickflow").lower()


def get_depth5_data_provider() -> str:
    return _validated_provider(configured_depth5_data_provider(), "depth5_data_provider")


def get_realtime_data_provider() -> str:
    # 实时行情禁止跨源回退。已卸载的源保留原选择，能力检查和取数都按不可用处理。
    return str(load().get("realtime_data_provider") or "").strip().lower() or "tickflow"


def get_financial_provider() -> str:
    provider = str(load().get("financial_data_provider", "tickflow") or "tickflow").lower()
    return _validated_provider(provider, "financial_data_provider")


def get_auction_process_provider() -> str:
    """竞价过程数据集的生效源。TickFlow 不提供竞价, 未路由插件时回退 tickflow
    (API 层据此返回 503 明示无源, 不静默空数据)。"""
    provider = str(load().get("auction_process_data_provider", "tickflow") or "tickflow").lower()
    return _validated_provider(provider, "auction_process_data_provider")


def get_auction_match_provider() -> str:
    """竞价撮合终态数据集的生效源 (语义同 get_auction_process_provider)。"""
    provider = str(load().get("auction_match_data_provider", "tickflow") or "tickflow").lower()
    return _validated_provider(provider, "auction_match_data_provider")


def explicit_instruments_data_provider() -> str:
    """用户是否单独指定了维表数据源; 未指定返回空串(沿用日K源)。"""
    raw = load().get("instruments_data_provider")
    return str(raw).lower() if raw else ""


def configured_instruments_data_provider() -> str:
    """标的维表数据源。

    显式设置优先; 未设置时沿用旧行为「跟随日K源」—— 存量部署里日K走自定义源
    时维表也跟着走, 升级后不会突然退回 TickFlow。日K为 TickFlow 而另有维表源时,
    在设置页把本项单独指过去即可 (两个偏好互相独立)。
    """
    return explicit_instruments_data_provider() or configured_daily_data_provider()


def get_instruments_data_provider() -> str:
    return _validated_provider(configured_instruments_data_provider(), "instruments_data_provider")


# ===== 盘后管道拉取内容开关 (A股 / ETF / 指数 独立控制) =====

def get_pipeline_pull_a_share() -> bool:
    """是否拉取 A 股日K。默认 True。"""
    return load().get("pipeline_pull_a_share", True)


def get_pipeline_pull_etf() -> bool:
    """是否拉取 ETF 日K。默认 False(标的多,首次较慢)。"""
    return load().get("pipeline_pull_etf", False)


def get_pipeline_pull_index() -> bool:
    """是否拉取指数日K。默认 True。"""
    return load().get("pipeline_pull_index", True)


def get_pipeline_regime_enabled() -> bool:
    """盘后管道是否自动计算市场环境(regime)。默认 False。

    regime 是本地聚合计算(非拉取), 首次/regime 表为空时需全量回填多日,
    内存与耗时较高, 故默认关闭; 用户可在数据页「市场环境」卡片设置里开启,
    或直接在该页面点「重算」手动触发(不受此开关影响)。
    """
    return load().get("pipeline_regime_enabled", False)


# regime 全量回填分批参数范围:
# - batch_days: 每批目标交易日数。越小内存越省、批次越多越慢; ma20 需 20 交易日,
#   故下限 25(留 warmup 余量), 上限 500(约 2 年)。
# - warmup_days: 每批前缀预热天数(日历日), 必须 > ma20 的 20 交易日(≈28 日历日),
#   下限 35 留余量, 上限 90。
_REGIME_BATCH_DAYS_MIN = 25
_REGIME_BATCH_DAYS_MAX = 500
_REGIME_WARMUP_DAYS_MIN = 35
_REGIME_WARMUP_DAYS_MAX = 90


def get_regime_batch_days() -> int:
    """regime 全量回填每批目标交易日数。默认 60(约一季度)。

    超过此天数的范围会被切成多批, 每批独立算指标后拼接, 控制内存峰值。
    """
    v = load().get("regime_batch_days", 60)
    try:
        return max(_REGIME_BATCH_DAYS_MIN, min(_REGIME_BATCH_DAYS_MAX, int(v)))
    except (TypeError, ValueError):
        return 60


def get_regime_warmup_days() -> int:
    """regime 分批每批的 warmup 前缀日历天数。默认 40。

    用于预热 ma20 等滚动窗口指标, 使每批边界计算正确。必须 > 20 交易日。
    """
    v = load().get("regime_warmup_days", 40)
    try:
        return max(_REGIME_WARMUP_DAYS_MIN, min(_REGIME_WARMUP_DAYS_MAX, int(v)))
    except (TypeError, ValueError):
        return 40


# ── 市场主线(概念/行业涨停梯队)过滤 ──
# 宽基/风格标签(融资融券 ~7700 成分、深股通/沪股通 ~3300-3700、国企改革 ~2900)
# 会按"家数"霸占主线榜首, 但它们不是可操作的题材主线。默认按成分股数上限过滤。
# 标定(2026-08 THS 概念): 成员 >600 的 55 个概念几乎全是此类风格标签,
# 真实题材(华为概念 2006/人工智能 2166/固态电池等)均在 600 以下或可自行调整。
_MAINLINE_MAX_MEMBERS_MIN = 50
_MAINLINE_MAX_MEMBERS_MAX = 5000
_MAINLINE_MIN_MEMBERS_MIN = 1
_MAINLINE_MIN_MEMBERS_MAX = 200


def get_mainline_max_members() -> int:
    """主线维度成员数上限, 超过视为宽基/风格标签被过滤。默认 600。"""
    v = load().get("mainline_max_members", 600)
    try:
        return max(_MAINLINE_MAX_MEMBERS_MIN, min(_MAINLINE_MAX_MEMBERS_MAX, int(v)))
    except (TypeError, ValueError):
        return 600


def get_mainline_min_members() -> int:
    """主线维度成员数下限, 过滤微型标签。默认 4。"""
    v = load().get("mainline_min_members", 4)
    try:
        return max(_MAINLINE_MIN_MEMBERS_MIN, min(_MAINLINE_MIN_MEMBERS_MAX, int(v)))
    except (TypeError, ValueError):
        return 4


def get_mainline_blacklist() -> list[str]:
    """用户自定义屏蔽的维度成员名(不论成员数大小)。默认空。

    保存时接受 list 或逗号/顿号/分号/空白分隔的字符串。
    """
    v = load().get("mainline_blacklist", [])
    if isinstance(v, str):
        v = [part for part in re.split(r"[,，、;；\s]+", v) if part]  # noqa: RUF001
    if not isinstance(v, list):
        return []
    return [str(x).strip() for x in v if str(x).strip()]


def get_sentiment_exclude_st() -> bool:
    """市场环境/主线统计是否剔除风险警示(ST)股。默认 True。

    口径: 主板 ST 在 2026-07 前享 5% 涨跌幅(封板成本减半), 且 ST 是跨行业的
    状态桶而非投资题材, 混入会系统性抬高涨停宽度/高度(弱市尤甚)。剔除后
    涨跌家数等宽度占比几乎不受影响。修改后需重算 regime 与主线生效。
    """
    return bool(load().get("sentiment_exclude_st", True))


def set_sentiment_exclude_st(v: bool) -> bool:
    save({"sentiment_exclude_st": bool(v)})
    return get_sentiment_exclude_st()


def get_mainline_filter_config() -> dict:
    """主线过滤配置汇总(供 API 返回与计算读取)。"""
    return {
        "min_members": get_mainline_min_members(),
        "max_members": get_mainline_max_members(),
        "blacklist": get_mainline_blacklist(),
        "exclude_st": get_sentiment_exclude_st(),
    }


def get_emotion_score_config() -> dict | None:
    """情绪评分口径配置 (维度权重/子项权重与区间/档位阈值)。

    返回原始 dict 或 None (未自定义 = 用出厂口径)。**不在此处做结构校验与补全** ——
    合并与归一化统一由 emotion_score.merge_config 负责, 避免两处各写一套默认值而漂移。
    """
    v = load().get("emotion_score_config")
    return v if isinstance(v, dict) else None


def set_emotion_score_config(cfg: dict | None) -> dict | None:
    """保存情绪评分口径。传 None 或 {} = 恢复出厂口径 (清除该键)。

    只做形状校验, 值的合法性 (负数权重/区间倒置/阈值乱序) 由 emotion_score 层
    在每次计算时归一化 —— 存进去什么由用户负责, 算出来一定安全。
    """
    from app.services.emotion_score import merge_config

    if not cfg:
        with _SAVE_LOCK:
            current = load()
            current.pop("emotion_score_config", None)
            atomic_write_text(_path(), json.dumps(current, indent=2, ensure_ascii=False))
            _invalidate_cache()
        return None

    # 落盘前过一遍 merge_config: 校验形状并剔除未知字段, 避免脏配置长期驻留
    normalized = merge_config(cfg)
    save({"emotion_score_config": normalized})
    return normalized


def set_mainline_filter_config(cfg: dict) -> dict:
    """保存主线过滤配置(白名单字段, 部分更新)。修改后需重算主线生效。"""
    updates: dict = {}
    if "min_members" in cfg and cfg["min_members"] is not None:
        updates["mainline_min_members"] = cfg["min_members"]
    if "max_members" in cfg and cfg["max_members"] is not None:
        updates["mainline_max_members"] = cfg["max_members"]
    if "exclude_st" in cfg and cfg["exclude_st"] is not None:
        updates["sentiment_exclude_st"] = bool(cfg["exclude_st"])
    if "blacklist" in cfg and cfg["blacklist"] is not None:
        raw = cfg["blacklist"]
        if isinstance(raw, str):
            raw = [part for part in re.split(r"[,，、;；\s]+", raw) if part]  # noqa: RUF001
        updates["mainline_blacklist"] = [str(x).strip() for x in (raw or []) if str(x).strip()]
    if updates:
        save(updates)
    return get_mainline_filter_config()


_PIPELINE_PULL_KEYS = ("pipeline_pull_a_share", "pipeline_pull_etf", "pipeline_pull_index")


def get_pipeline_pull_types() -> dict:
    """返回三个拉取开关的当前值。"""
    return {
        "pipeline_pull_a_share": get_pipeline_pull_a_share(),
        "pipeline_pull_etf": get_pipeline_pull_etf(),
        "pipeline_pull_index": get_pipeline_pull_index(),
    }


def set_pipeline_pull_types(cfg: dict) -> dict:
    """批量保存拉取开关。只接受白名单内的布尔字段。"""
    updates = {
        k: bool(v) for k, v in cfg.items()
        if k in _PIPELINE_PULL_KEYS and v is not None
    }
    save(updates)
    return get_pipeline_pull_types()


def get_pipeline_index_symbols() -> str:
    """指数自定义拉取代码(逗号/换行/空格分隔)。空串表示全量。"""
    return str(load().get("pipeline_index_symbols", "") or "").strip()


def set_pipeline_index_symbols(symbols: str) -> str:
    """保存指数自定义代码,返回规范化后的字符串。"""
    save({"pipeline_index_symbols": symbols})
    return get_pipeline_index_symbols()


def get_pipeline_schedule() -> dict:
    """返回盘后管道调度时间 {"hour": 15, "minute": 35}。

    默认 15:35 而非 15:30 整: 盘后固定价交易 15:30 才彻底结束, 且供应商
    聚合含盘后量的官方日K需要时间 —— 整点即拉可能写入不含盘后成交的
    日线, 也与 quote 定版重试窗口终点 (15:30) 精确重合。留 5 分钟缓冲。
    """
    d = load().get("pipeline_schedule", {"hour": 15, "minute": 35})
    return {"hour": d.get("hour", 15), "minute": d.get("minute", 35)}


def set_pipeline_schedule(hour: int, minute: int) -> dict:
    h = max(0, min(23, hour))
    m = max(0, min(59, minute))
    # 盘后管道不早于 15:35: 15:30 盘后固定价才终止 (量/额此前仍会变),
    # 且供应商官方日线定稿需要缓冲 —— 更早启动可能固化不含盘后量的当日分区
    if h * 60 + m < 15 * 60 + 35:
        h, m = 15, 35
    save({"pipeline_schedule": {"hour": h, "minute": m}})
    return {"hour": h, "minute": m}


def get_instruments_schedule() -> dict:
    """返回盘前标的维表调度时间 {"hour": 9, "minute": 10}。"""
    d = load().get("instruments_schedule", {"hour": 9, "minute": 10})
    return {"hour": d.get("hour", 9), "minute": d.get("minute", 10)}


def set_instruments_schedule(hour: int, minute: int) -> dict:
    h = max(0, min(23, hour))
    m = max(0, min(59, minute))
    # 盘前不晚于 09:15
    if h * 60 + m > 9 * 60 + 15:
        h, m = 9, 15
    save({"instruments_schedule": {"hour": h, "minute": m}})
    return {"hour": h, "minute": m}


def get_enriched_batch_size() -> int:
    """返回 enriched 全量计算每批 symbol 数量。"""
    return max(1, min(10000, load().get("enriched_batch_size", 1000)))


def set_enriched_batch_size(size: int) -> int:
    """保存 enriched 全量计算批次大小。"""
    size = max(10, min(6000, size))
    save({"enriched_batch_size": size})
    return size


def get_index_daily_batch_size() -> int:
    """返回指数日 K 同步每批 symbol 数量。"""
    return max(1, min(10000, load().get("index_daily_batch_size", 100)))


def set_index_daily_batch_size(size: int) -> int:
    """保存指数日 K 同步批次大小。"""
    size = max(1, min(10000, size))
    save({"index_daily_batch_size": size})
    return size


# ── 五档盘口 sealed(真假涨停) 配置 ──────────────────────

def get_limit_ladder_monitor_enabled() -> bool:
    """连板梯队 5 档监控开关。关闭时 depth 不轮询(连板梯队降级显示)。"""
    return load().get("limit_ladder_monitor_enabled", False)


def get_depth_polling_interval() -> float:
    """depth 盘中轮询间隔(秒)。默认 10(Pro/Expert 都适用)。"""
    return float(load().get("depth_polling_interval", 10.0))


def set_depth_polling_interval(interval: float) -> float:
    """保存 depth 轮询间隔。套餐范围 clamp 由 depth_service 按档位做。"""
    interval = max(1.0, min(600.0, float(interval)))
    save({"depth_polling_interval": interval})
    return interval


def get_depth_finalize_time() -> dict:
    """盘后 sealed 定版时间 {"hour": 15, "minute": 2}。范围 15:01~18:00。"""
    d = load().get("depth_finalize_time", {"hour": 15, "minute": 2})
    return {"hour": d.get("hour", 15), "minute": d.get("minute", 2)}


def set_depth_finalize_time(hour: int, minute: int) -> dict:
    """保存盘后 sealed 定版时间,强制范围 15:01~18:00。"""
    h = max(0, min(23, hour))
    m = max(0, min(59, minute))
    # 下限 15:01, 上限 18:00
    if h * 60 + m < 15 * 60 + 1:
        h, m = 15, 1
    if h * 60 + m > 18 * 60:
        h, m = 18, 0
    save({"depth_finalize_time": {"hour": h, "minute": m}})
    return {"hour": h, "minute": m}


# 监控与复盘共用的外部推送渠道白名单。
# 多选: 不推送 = 空数组, 而非 'none'
# 支持在基础渠道外扩展多飞书目标: feishu:<slug> (第一条默认飞书仍保持 "feishu" 以向后兼容)。
PUSH_CHANNELS = {"feishu", "wecom", "custom", "email"}
FEISHU_CHANNEL_DEFAULT = "feishu"
FEISHU_CHANNEL_PREFIX = "feishu:"
MAX_FEISHU_WEBHOOKS = 10
FEISHU_NAME_MAX_LEN = 40
_FEISHU_EXTRA_ID_RE = re.compile(r"^feishu:[a-z0-9][a-z0-9_-]{0,31}$")
PAPER_WEBHOOK_DEFAULT_CHANNELS = ("feishu", "wecom", "custom")


def is_feishu_channel(channel: object) -> bool:
    """判断渠道标识是否为飞书通道 (默认 'feishu' 或额外 'feishu:<slug>')。"""
    return isinstance(channel, str) and (
        channel == FEISHU_CHANNEL_DEFAULT or bool(_FEISHU_EXTRA_ID_RE.match(channel))
    )


def is_valid_push_channel(channel: object) -> bool:
    """判断渠道标识是否属于合法推送渠道 (基础渠道或额外飞书通道 ID)。"""
    return isinstance(channel, str) and (
        channel in PUSH_CHANNELS or bool(_FEISHU_EXTRA_ID_RE.match(channel))
    )


def clean_push_channels(channels: Iterable[str] | None) -> list[str]:
    """过滤非法渠道、去重、保序。"""
    seen: set[str] = set()
    cleaned: list[str] = []
    for ch in channels or []:
        if is_valid_push_channel(ch) and ch not in seen:
            seen.add(ch)
            cleaned.append(ch)
    return cleaned


def get_review_schedule() -> dict:
    """定时复盘调度 {"enabled": False, "hour": 15, "minute": 40}。默认关闭。

    默认 15:40: 盘后管道默认 15:35 启动, 留 5 分钟缓冲, 复盘使用管道
    产出的最终口径数据 (含盘后量校正的日K/enriched)。强制下限 15:00 —
    偏好收盘后即时复盘 (走实时快照缓存, 不等管道) 的用户可自行调早。
    """
    d = load().get("review_schedule", {"enabled": False, "hour": 15, "minute": 40})
    return {
        "enabled": bool(d.get("enabled", False)),
        "hour": d.get("hour", 15),
        "minute": d.get("minute", 40),
    }


def set_review_schedule(enabled: bool, hour: int, minute: int) -> dict:
    """保存定时复盘调度。强制时间下限 15:00(A股收盘)。

    enabled=False 时时间仍保存(下次开启可沿用), 但调度器不会注册 job。
    """
    h = max(0, min(23, hour))
    m = max(0, min(59, minute))
    # 下限 15:00: A股 15:00 收盘, 收盘后才有当日完整数据复盘
    if h * 60 + m < 15 * 60:
        h, m = 15, 0
    save({"review_schedule": {"enabled": bool(enabled), "hour": h, "minute": m}})
    return {"enabled": bool(enabled), "hour": h, "minute": m}


# 复盘系统提示词长度上限: 默认模板约 2.4k 字符, 留足自定义余量同时防止误存超长文本
MARKET_RECAP_PROMPT_MAX_CHARS = 32_000


def get_market_recap_system_prompt() -> str:
    """用户自定义的复盘系统提示词。空串 = 未自定义 (market_recap 回退内置默认模板)。"""
    v = load().get("market_recap_system_prompt")
    return v.strip() if isinstance(v, str) else ""


def set_market_recap_system_prompt(text: str | None) -> str:
    """保存自定义复盘系统提示词。空串/None = 恢复默认模板 (删除该键)。

    超过 MARKET_RECAP_PROMPT_MAX_CHARS 字符时抛 ValueError, 由 API 层转 400。
    """
    cleaned = text.strip() if isinstance(text, str) else ""
    if not cleaned:
        with _SAVE_LOCK:
            current = load()
            current.pop("market_recap_system_prompt", None)
            atomic_write_text(_path(), json.dumps(current, indent=2, ensure_ascii=False))
            _invalidate_cache()
        return ""
    if len(cleaned) > MARKET_RECAP_PROMPT_MAX_CHARS:
        raise ValueError(
            f"复盘提示词过长 ({len(cleaned)} > {MARKET_RECAP_PROMPT_MAX_CHARS} 字符)"
        )
    save({"market_recap_system_prompt": cleaned})
    return cleaned


MINING_BUDGET_PROFILES = frozenset({"balanced", "strict"})


def get_mining_schedule() -> dict:
    """返回周度自动 mining 配置。历史配置缺字段时默认关闭。"""
    data = load()
    weekday = data.get("mining_schedule_weekday", 4)
    if isinstance(weekday, bool) or not isinstance(weekday, int) or not 0 <= weekday <= 4:
        weekday = 4
    profile = data.get("mining_budget_profile", "balanced")
    if not isinstance(profile, str) or profile not in MINING_BUDGET_PROFILES:
        profile = "balanced"
    enabled = data.get("mining_schedule_enabled", False)
    if not isinstance(enabled, bool):
        enabled = False
    return {
        "mining_schedule_enabled": enabled,
        "mining_schedule_weekday": weekday,
        "mining_budget_profile": profile,
    }


def set_mining_schedule(enabled: bool, weekday: int, profile: str) -> dict:
    """校验并一次写入周度自动 mining 的整组配置。"""
    if isinstance(weekday, bool) or not isinstance(weekday, int) or not 0 <= weekday <= 4:
        raise ValueError("mining schedule weekday must be between 0 and 4")
    if profile not in MINING_BUDGET_PROFILES:
        raise ValueError("mining budget profile must be balanced or strict")
    result = {
        "mining_schedule_enabled": bool(enabled),
        "mining_schedule_weekday": weekday,
        "mining_budget_profile": profile,
    }
    save(result)
    return result


def get_guardian_schedule() -> dict:
    """策略守护 (发布后持续复验) 配置。历史缺键时整体回退默认 (默认关闭)。"""
    data = load()
    enabled = data.get("guardian_schedule_enabled", False)
    if not isinstance(enabled, bool):
        enabled = False
    watch = _guardian_pct(data.get("guardian_watch_pct"), 0.2)
    retire = _guardian_pct(data.get("guardian_retire_pct"), 0.5)
    if not 0.0 < watch < retire <= 1.0:
        watch, retire = 0.2, 0.5
    k_max = data.get("guardian_k_max", 4)
    if isinstance(k_max, bool) or not isinstance(k_max, int) or not 2 <= k_max <= 4:
        k_max = 4
    slot_limit = data.get("lab_mined_slot_limit", 10)
    if (
        isinstance(slot_limit, bool)
        or not isinstance(slot_limit, int)
        or not 0 <= slot_limit <= 50
    ):
        slot_limit = 10
    return {
        "guardian_schedule_enabled": enabled,
        "guardian_watch_pct": watch,
        "guardian_retire_pct": retire,
        "guardian_k_max": k_max,
        "lab_mined_slot_limit": slot_limit,
    }


def set_guardian_schedule(
    enabled: bool,
    watch_pct: float,
    retire_pct: float,
    k_max: int,
    lab_mined_slot_limit: int = 10,
) -> dict:
    """校验并一次写入守护/实验室配置整组 (阈值语义与 backtest.guardian 一致)。"""
    from app.backtest.guardian import GuardianThresholds

    thresholds = GuardianThresholds(
        watch_pct=watch_pct, retire_pct=retire_pct, k_max=k_max
    )
    if (
        isinstance(lab_mined_slot_limit, bool)
        or not isinstance(lab_mined_slot_limit, int)
        or not 0 <= lab_mined_slot_limit <= 50
    ):
        raise ValueError("lab mined slot limit must be between 0 and 50 (0 = unlimited)")
    result = {
        "guardian_schedule_enabled": bool(enabled),
        "guardian_watch_pct": thresholds.watch_pct,
        "guardian_retire_pct": thresholds.retire_pct,
        "guardian_k_max": thresholds.k_max,
        "lab_mined_slot_limit": lab_mined_slot_limit,
    }
    save(result)
    return result


def _guardian_pct(value, default: float) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not 0.0 < float(value) <= 1.0
    ):
        return default
    return float(value)


def get_review_push_channels() -> list[str]:
    """复盘推送渠道(多选) — 选定的外部工具列表, 复盘归档后逐个推送。

    与 review_schedule / 实时行情完全独立, 常驻可单独设置。
    空列表 = 不推送; ['feishu'] = 推送到飞书(复用监控中心全局 feishu_webhook_url/secret)。

    向后兼容:
      - 老多版本单选 review_push_channel=='feishu' → ['feishu']
      - 更老布尔 review_push_enabled==True → ['feishu']
    """
    d = load()
    raw = d.get("review_push_channels")
    if isinstance(raw, list):
        return clean_push_channels(raw)
    # 兼容老单选字符串
    if d.get("review_push_channel") == "feishu":
        return ["feishu"]
    # 兼容更老布尔开关
    if d.get("review_push_enabled") is True:
        return ["feishu"]
    return []


def set_review_push_channels(channels: list[str]) -> list[str]:
    """保存复盘推送渠道(多选)。过滤白名单外的值、去重、保序。空列表 = 不推送。"""
    cleaned = clean_push_channels(channels)
    save({"review_push_channels": cleaned})
    return cleaned


REVIEW_PUSH_MODES = frozenset({"auto", "manual"})


def get_review_push_mode() -> str:
    """复盘推送触发方式: auto=归档后自动推; manual=仅显式 push。默认 manual。

    定时复盘与手动保存复盘共用此开关。manual 时定时路径只归档不推送,
    手动路径需 save_report 显式传 push=True 才推。
    """
    mode = load().get("review_push_mode", "manual")
    return mode if mode in REVIEW_PUSH_MODES else "manual"


def set_review_push_mode(mode: str) -> str:
    """保存复盘推送触发方式, 白名单外的值回退 manual。"""
    mode = mode if mode in REVIEW_PUSH_MODES else "manual"
    save({"review_push_mode": mode})
    return mode



# ===== 实时监控 =====

# 页面 SSE 刷新配置: { "watchlist": true, "monitor": true, ... }
# 可刷新的页面列表及其默认值
SSE_REFRESH_PAGES_DEFAULT = {
    "watchlist": True,
    "limit-ladder": False,
}


# ===== 盘中实时行情范围 (独立于盘后管道范围) =====
# 指数不在其中: 展示层固定核心四只 (app.services.index_const), 不开放配置。


def get_realtime_pull_stock() -> bool:
    return load().get("realtime_pull_stock", True)


def get_realtime_pull_etf() -> bool:
    # 老用户兼容: ETF 实时默认关闭，避免升级后请求量/写盘量突然增加。
    return load().get("realtime_pull_etf", False)


def set_realtime_quote_scope(cfg: dict) -> dict:
    updates = {}
    for key in ("realtime_pull_stock", "realtime_pull_etf"):
        if key in cfg and cfg[key] is not None:
            updates[key] = bool(cfg[key])
    if updates:
        save(updates)
    return get_realtime_quote_scope()


def get_realtime_quote_scope() -> dict:
    return {
        "realtime_pull_stock": get_realtime_pull_stock(),
        "realtime_pull_etf": get_realtime_pull_etf(),
    }


def get_sse_refresh_pages() -> dict[str, bool]:
    """返回每个页面的 SSE 刷新开关。"""
    stored = load().get("sse_refresh_pages", {})
    # 合并默认值 (新增页面自动出现)
    result = dict(SSE_REFRESH_PAGES_DEFAULT)
    result.update(stored)
    return result


def set_sse_refresh_pages(pages: dict[str, bool]) -> dict[str, bool]:
    """保存页面 SSE 刷新配置。"""
    save({"sse_refresh_pages": pages})
    return get_sse_refresh_pages()


def get_strategy_monitor_enabled() -> bool:
    """策略告警评估总开关。"""
    return load().get("strategy_monitor_enabled", False)


def get_system_notify_enabled() -> bool:
    """系统通知开关 — 开启后监控告警同时推送到操作系统通知中心。"""
    return load().get("system_notify_enabled", False)


def set_system_notify_enabled(enabled: bool) -> bool:
    """保存系统通知开关。"""
    save({"system_notify_enabled": bool(enabled)})
    return bool(enabled)


def get_paper_webhook_enabled() -> bool:
    """模拟盘成交推送开关 — 默认关闭, 需要时在设置页显式打开。

    模拟盘成交走独立通道 (不经监控规则的 webhook_channels 勾选)。默认关闭:
    配了 Webhook 地址是为了收策略告警, 自动跟单的成交/下单是高频事件, 默认就
    推会把告警刷没。偏好文件里没有这个键 (新装/重置) 时也按关闭处理, 避免
    换机器部署后模拟盘推送又回来。
    """
    return bool(load().get("paper_webhook_enabled", False))


def set_paper_webhook_enabled(enabled: bool) -> bool:
    """保存模拟盘成交推送开关。"""
    save({"paper_webhook_enabled": bool(enabled)})
    return bool(enabled)


def get_paper_webhook_channels() -> list[str]:
    """模拟盘成交推送渠道 (多选)。

    向后兼容: 老用户从未单独配置过该键时, 默认沿用历史行为 (['feishu', 'wecom', 'custom']),
    仅发给默认飞书/企业微信/第三方 Webhook, 不会意外发给新增的额外飞书群。
    用户显式保存后按所选列表投递 (允许空列表)。
    """
    raw = load().get("paper_webhook_channels")
    if isinstance(raw, list):
        return clean_push_channels(raw)
    return list(PAPER_WEBHOOK_DEFAULT_CHANNELS)


def set_paper_webhook_channels(channels: list[str]) -> list[str]:
    """保存模拟盘成交推送渠道 (多选)。"""
    cleaned = clean_push_channels(channels)
    save({"paper_webhook_channels": cleaned})
    return cleaned


def get_feishu_webhook_url() -> str:
    """默认飞书自定义机器人 Webhook 地址 (通道 id='feishu')。"""
    return str(load().get("feishu_webhook_url") or "")


def get_feishu_webhook_secret() -> str:
    """默认飞书自定义机器人签名密钥 (通道 id='feishu')。"""
    return str(load().get("feishu_webhook_secret") or "")


def _sync_default_feishu_item(d: dict, *, url: str | None = None, secret: str | None = None) -> dict:
    """更新旧单值字段时, 若已存在 feishu_webhooks 列表则同步默认项 (id='feishu')。"""
    updates: dict = {}
    if url is not None:
        updates["feishu_webhook_url"] = url
    if secret is not None:
        updates["feishu_webhook_secret"] = secret
    raw = d.get("feishu_webhooks")
    if isinstance(raw, list):
        updated_list: list[dict[str, str]] = []
        found_default = False
        for item in raw:
            if not isinstance(item, dict):
                continue
            copied = dict(item)
            if copied.get("id") == FEISHU_CHANNEL_DEFAULT:
                found_default = True
                if url is not None:
                    copied["url"] = url
                if secret is not None:
                    copied["secret"] = secret
            updated_list.append(copied)
        if not found_default:
            updated_list.insert(0, {
                "id": FEISHU_CHANNEL_DEFAULT,
                "name": "飞书",
                "url": url if url is not None else str(d.get("feishu_webhook_url") or ""),
                "secret": secret if secret is not None else str(d.get("feishu_webhook_secret") or ""),
            })
        updates["feishu_webhooks"] = updated_list
    return updates


def set_feishu_webhook_url(url: str) -> str:
    """保存默认飞书 Webhook 地址。传入空串表示清空配置。"""
    cleaned = str(url or "").strip()
    with _SAVE_LOCK:
        save(_sync_default_feishu_item(load(), url=cleaned))
    return get_feishu_webhook_url()


def set_feishu_webhook_secret(secret: str) -> str:
    """保存默认飞书签名密钥。传入空串表示不验签。"""
    cleaned = str(secret or "").strip()
    with _SAVE_LOCK:
        save(_sync_default_feishu_item(load(), secret=cleaned))
    return get_feishu_webhook_secret()


def _clean_feishu_name(name: object, fallback: str) -> str:
    text = str(name or "").strip()[:FEISHU_NAME_MAX_LEN]
    return text or fallback


def get_feishu_webhooks() -> list[dict[str, str]]:
    """返回全部飞书 Webhook 通道列表 (至少包含首位 id='feishu' 默认项)。

    默认项的 url/secret 经 get_feishu_webhook_url/secret 读取, 保持与历史单字段及测试
    monkeypatch 的单一事实源一致; 其展示名称允许用户自由修改而不影响渠道 ID 绑定。
    """
    d = load()
    raw = d.get("feishu_webhooks")
    default_url = str(get_feishu_webhook_url() or "").strip()
    default_secret = str(get_feishu_webhook_secret() or "").strip()
    default_name = "飞书"
    extras: list[dict[str, str]] = []
    seen: set[str] = {FEISHU_CHANNEL_DEFAULT}

    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("id") or "").strip()
            if cid == FEISHU_CHANNEL_DEFAULT:
                default_name = _clean_feishu_name(item.get("name"), "飞书")
                continue
            if not _FEISHU_EXTRA_ID_RE.match(cid) or cid in seen:
                continue
            seen.add(cid)
            fallback = f"飞书 {len(extras) + 2}"
            extras.append({
                "id": cid,
                "name": _clean_feishu_name(item.get("name"), fallback),
                "url": str(item.get("url") or "").strip(),
                "secret": str(item.get("secret") or "").strip(),
            })
            if len(extras) >= MAX_FEISHU_WEBHOOKS - 1:
                break

    return [
        {
            "id": FEISHU_CHANNEL_DEFAULT,
            "name": default_name,
            "url": default_url,
            "secret": default_secret,
        },
        *extras,
    ]


def get_feishu_webhook(channel_id: str) -> dict[str, str] | None:
    """按通道 ID ('feishu' 或 'feishu:<slug>') 获取对应飞书配置; 不存在返回 None。"""
    if not is_feishu_channel(channel_id):
        return None
    for item in get_feishu_webhooks():
        if item["id"] == channel_id:
            return item
    return None


def set_feishu_webhooks(items: list[dict]) -> list[dict[str, str]]:
    """保存全部飞书 Webhook 通道列表, 并同步默认项旧字段与失效通道引用。

    - 首位始终为 id='feishu' 默认项 (兼容历史单飞书配置与旧规则绑定);
    - 额外项使用稳定 id='feishu:<slug>' (缺省自动生成);
    - 每条的 name 允许随时修改, 不改变 id;
    - 删除额外飞书时自动从全局默认/复盘/模拟盘渠道列表移除失效 id。
    """
    if len(items) > MAX_FEISHU_WEBHOOKS:
        raise ValueError(f"飞书通道最多配置 {MAX_FEISHU_WEBHOOKS} 个")

    seen: set[str] = set()
    default_item: dict[str, str] | None = None
    extras: list[dict[str, str]] = []

    for idx, raw in enumerate(items):
        if not isinstance(raw, dict):
            raise ValueError("飞书通道格式无效")
        raw_id = str(raw.get("id") or "").strip()
        url = str(raw.get("url") or "").strip()
        secret = str(raw.get("secret") or "").strip()

        if raw_id == FEISHU_CHANNEL_DEFAULT or (idx == 0 and not raw_id and default_item is None):
            cid = FEISHU_CHANNEL_DEFAULT
        elif not raw_id:
            while True:
                candidate = f"{FEISHU_CHANNEL_PREFIX}{secrets.token_hex(4)}"
                if candidate not in seen:
                    cid = candidate
                    break
        elif _FEISHU_EXTRA_ID_RE.match(raw_id):
            cid = raw_id
        else:
            raise ValueError(f"非法的飞书通道 ID: {raw_id}")

        if cid in seen:
            raise ValueError(f"重复的飞书通道 ID: {cid}")
        seen.add(cid)

        fallback_name = "飞书" if cid == FEISHU_CHANNEL_DEFAULT else f"飞书 {len(extras) + 2}"
        normalized = {
            "id": cid,
            "name": _clean_feishu_name(raw.get("name"), fallback_name),
            "url": url,
            "secret": secret,
        }
        if cid == FEISHU_CHANNEL_DEFAULT:
            default_item = normalized
        else:
            extras.append(normalized)

    if default_item is None:
        default_item = {
            "id": FEISHU_CHANNEL_DEFAULT,
            "name": "飞书",
            "url": "",
            "secret": "",
        }

    saved_list = [default_item, *extras[: MAX_FEISHU_WEBHOOKS - 1]]
    valid_feishu_ids = {item["id"] for item in saved_list}

    def _prune_deleted(channels: list[str]) -> list[str]:
        return [
            ch for ch in clean_push_channels(channels)
            if not is_feishu_channel(ch) or ch in valid_feishu_ids
        ]

    with _SAVE_LOCK:
        cur = load()
        updates: dict = {
            "feishu_webhooks": saved_list,
            "feishu_webhook_url": default_item["url"],
            "feishu_webhook_secret": default_item["secret"],
        }
        if isinstance(cur.get("webhook_default_channels"), list):
            updates["webhook_default_channels"] = _prune_deleted(cur["webhook_default_channels"])
        if isinstance(cur.get("review_push_channels"), list):
            updates["review_push_channels"] = _prune_deleted(cur["review_push_channels"])
        if isinstance(cur.get("paper_webhook_channels"), list):
            updates["paper_webhook_channels"] = _prune_deleted(cur["paper_webhook_channels"])
        save(updates)

    return get_feishu_webhooks()


def get_wecom_webhook_url() -> str:
    """企业微信群推送 Webhook 地址 — 与飞书并列的第二推送通道。

    存储完整 URL (https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxx);
    用户也可只填 key, 由 webhook_adapter.normalize_wecom_url 自动补全。
    """
    return load().get("wecom_webhook_url", "")


def set_wecom_webhook_url(url: str) -> str:
    """保存企业微信 Webhook 地址。传入空串表示清空配置。

    存储时统一补全为完整 URL, 避免后续每次推送都要再判一次。
    """
    from app.services.webhook_adapter import normalize_wecom_url
    save({"wecom_webhook_url": normalize_wecom_url(url)})
    return get_wecom_webhook_url()


def get_custom_webhook_url() -> str:
    """Generic third-party JSON Webhook URL shared by enabled rules and reviews."""
    return str(load().get("custom_webhook_url") or "")


def set_custom_webhook_url(url: str) -> str:
    """Persist or clear the generic third-party JSON Webhook URL."""
    value = str(url or "").strip()
    save({"custom_webhook_url": value})
    return value


_EMAIL_SMTP_DEFAULTS = {
    "host": "",
    "port": 465,
    "security": "ssl",
    "username": "",
    "from_address": "",
    "to_addresses": [],
}


def get_email_smtp_config() -> dict:
    """Return non-secret SMTP settings for the email notification channel."""
    raw = load().get("email_smtp_config")
    if not isinstance(raw, dict):
        raw = {}
    security = raw.get("security", _EMAIL_SMTP_DEFAULTS["security"])
    if security not in {"ssl", "starttls", "none"}:
        security = _EMAIL_SMTP_DEFAULTS["security"]
    try:
        port = int(raw.get("port", _EMAIL_SMTP_DEFAULTS["port"]))
    except (TypeError, ValueError):
        port = _EMAIL_SMTP_DEFAULTS["port"]
    if not 1 <= port <= 65535:
        port = _EMAIL_SMTP_DEFAULTS["port"]
    recipients = raw.get("to_addresses")
    if not isinstance(recipients, list):
        recipients = []
    return {
        "host": str(raw.get("host") or "").strip(),
        "port": port,
        "security": security,
        "username": str(raw.get("username") or "").strip(),
        "from_address": str(raw.get("from_address") or "").strip(),
        "to_addresses": [str(item).strip() for item in recipients if str(item).strip()],
    }


def set_email_smtp_config(config: dict) -> dict:
    """Atomically persist the non-secret SMTP configuration group."""
    normalized = {
        "host": str(config.get("host") or "").strip(),
        "port": int(config.get("port", 465)),
        "security": str(config.get("security") or "ssl"),
        "username": str(config.get("username") or "").strip(),
        "from_address": str(config.get("from_address") or "").strip(),
        "to_addresses": [
            str(item).strip() for item in config.get("to_addresses", []) if str(item).strip()
        ],
    }
    save({"email_smtp_config": normalized})
    return get_email_smtp_config()


# ===== 企业微信智能机器人 (API 模式 / 长连接) =====


def get_wecom_bot_id() -> str:
    """企业微信智能机器人 BotID — 机器人的唯一标识。"""
    return load().get("wecom_bot_id", "")


def set_wecom_bot_id(bot_id: str) -> str:
    """保存智能机器人 BotID。传入空串表示清空。"""
    save({"wecom_bot_id": (bot_id or "").strip()})
    return get_wecom_bot_id()


def get_wecom_bot_secret() -> str:
    """企业微信智能机器人 Secret — 长连接专用密钥。"""
    return load().get("wecom_bot_secret", "")


def set_wecom_bot_secret(secret: str) -> str:
    """保存智能机器人 Secret。传入空串表示清空。"""
    save({"wecom_bot_secret": (secret or "").strip()})
    return get_wecom_bot_secret()


def get_wecom_bot_enabled() -> bool:
    """智能机器人长连接是否启用。默认 False(需用户配置凭证后手动开启)。"""
    return load().get("wecom_bot_enabled", False)


def set_wecom_bot_enabled(enabled: bool) -> bool:
    """保存智能机器人启用状态。"""
    save({"wecom_bot_enabled": bool(enabled)})
    return get_wecom_bot_enabled()



def get_webhook_enabled_default() -> bool:
    """新建监控规则时是否默认勾选推送 (老布尔, 已由 webhook_default_channels 取代)。

    保留向后兼容: 读取 webhook_default_channels 非空时返回 True。
    """
    return bool(get_webhook_default_channels())


def set_webhook_enabled_default(enabled: bool) -> bool:
    """保存推送默认勾选态 (老布尔兼容入口)。

    新数据模型为渠道数组; 此处把老布尔转译: True→['feishu','wecom'], False→[]。
    """
    set_webhook_default_channels(["feishu", "wecom"] if enabled else [])
    return get_webhook_enabled_default()


def get_webhook_default_channels() -> list[str]:
    """新建监控规则时默认勾选的推送渠道 (多选)。

    空列表 = 新建规则默认不推送; ['feishu'] = 默认推飞书。
    此默认值供规则编辑器新建规则时预填, 单条规则仍可独立修改。

    向后兼容: 老版本只有布尔 webhook_enabled_default (勾选即飞书+企业微信双推),
    这里把 True 迁移为 ['feishu','wecom'], 还原当时的实际行为。
    """
    d = load()
    raw = d.get("webhook_default_channels")
    if isinstance(raw, list):
        return clean_push_channels(raw)
    # 兼容老布尔开关 (勾选即双推)
    if d.get("webhook_enabled_default") is True:
        return ["feishu", "wecom"]
    return []


def set_webhook_default_channels(channels: list[str]) -> list[str]:
    """保存新建规则默认推送渠道 (多选)。过滤白名单外、去重、保序。空列表 = 不推送。"""
    cleaned = clean_push_channels(channels)
    save({"webhook_default_channels": cleaned})
    return cleaned


def get_screener_auto_run() -> bool:
    """策略页进入时是否自动运行所有策略 (获取命中数)。默认开。"""
    return load().get("screener_auto_run", True)


def get_assistant_auto_approve_actions() -> bool:
    """AI 助手的动作工具是否免确认直接执行。默认关。

    默认关是安全底线: 打开后 create_signal_strategy / run_backtest /
    add_to_watchlist / sync_data 会不经用户点按就执行 (写信号文件、改自选、
    触发数据补全)。存量用户不能因为升级而静默变成全自动。
    只影响动作确认, 不影响轮次检查点 (那是防跑飞的安全阀, 见 chat_service)。
    """
    return bool(load().get("assistant_auto_approve_actions", False))


def set_assistant_auto_approve_actions(enabled: bool) -> bool:
    """保存 AI 助手免确认开关。"""
    save({"assistant_auto_approve_actions": bool(enabled)})
    return bool(enabled)


def get_assistant_mask_enabled() -> bool:
    """AI 助手打开时是否在页面主体上盖毛玻璃遮罩 (点击遮罩关闭助手)。默认开。

    纯前端视觉/交互偏好, 后端只负责持久化; 关闭后恢复非模态体验
    (页面主体可正常交互, 边看行情边问)。
    """
    return bool(load().get("assistant_mask_enabled", True))


def set_assistant_mask_enabled(enabled: bool) -> bool:
    """保存 AI 助手毛玻璃遮罩开关。"""
    save({"assistant_mask_enabled": bool(enabled)})
    return get_assistant_mask_enabled()


def get_strategy_monitor_ids() -> list[str]:
    """返回监控池中的策略 ID。"""
    return load().get("strategy_monitor_ids", [])


def set_realtime_monitor_config(cfg: dict) -> dict:
    """批量更新实时监控配置。"""
    updates = {}
    if "sse_refresh_pages" in cfg:
        updates["sse_refresh_pages"] = cfg["sse_refresh_pages"]
    if "strategy_monitor_enabled" in cfg:
        updates["strategy_monitor_enabled"] = cfg["strategy_monitor_enabled"]
    if "strategy_monitor_ids" in cfg:
        updates["strategy_monitor_ids"] = cfg["strategy_monitor_ids"]
    if "screener_auto_run" in cfg:
        updates["screener_auto_run"] = bool(cfg["screener_auto_run"])
    if "minute_intraday_refresh" in cfg:
        updates["minute_intraday_refresh"] = bool(cfg["minute_intraday_refresh"])
    if "minute_intraday_refresh_interval" in cfg:
        # clamp 到 [5, 60], 与 getter 一致, 防前端传越界值
        updates["minute_intraday_refresh_interval"] = max(
            _INTRADAY_REFRESH_INTERVAL_MIN,
            min(_INTRADAY_REFRESH_INTERVAL_MAX, int(cfg["minute_intraday_refresh_interval"])))
    if "minute_refresh_enabled" in cfg:
        updates["minute_refresh_enabled"] = bool(cfg["minute_refresh_enabled"])
    if "minute_refresh_interval" in cfg:
        # clamp 到 [3, 120], 与 getter 一致, 防前端传越界值
        updates["minute_refresh_interval"] = max(
            _MINUTE_REFRESH_INTERVAL_MIN,
            min(_MINUTE_REFRESH_INTERVAL_MAX, int(cfg["minute_refresh_interval"])))
    if "monitor_ext_fields" in cfg:
        raw = cfg["monitor_ext_fields"] or {}
        updates["monitor_ext_fields"] = {
            "concept": _normalize_ext_field(raw.get("concept")),
            "industry": _normalize_ext_field(raw.get("industry")),
        }
    if updates:
        save(updates)
    return get_realtime_monitor_config()


def get_realtime_monitor_config() -> dict:
    """返回完整的实时监控配置。"""
    return {
        "sse_refresh_pages": get_sse_refresh_pages(),
        "strategy_monitor_enabled": get_strategy_monitor_enabled(),
        "strategy_monitor_ids": get_strategy_monitor_ids(),
        "screener_auto_run": get_screener_auto_run(),
        "minute_intraday_refresh": get_minute_intraday_refresh(),
        "minute_intraday_refresh_interval": get_minute_intraday_refresh_interval(),
        "minute_refresh_enabled": get_minute_refresh_enabled(),
        "minute_refresh_interval": get_minute_refresh_interval(),
        "monitor_ext_fields": get_monitor_ext_fields(),
    }


def get_nav_order() -> list[str]:
    """返回左侧菜单的自定义排序（内置页面 path + 扩展分析菜单 id）。"""
    return load().get("nav_order", [])


def get_nav_layout() -> dict | None:
    from app.services.nav_layout import validate_nav_layout

    raw = load().get("nav_layout")
    if raw is None:
        return None
    try:
        return validate_nav_layout(raw)
    except ValueError:
        return None


def set_nav_layout(value: dict | None, hidden: list[str] | None = None) -> dict | None:
    from app.services.nav_layout import flat_nav_order, validate_nav_layout

    cleaned = validate_nav_layout(value) if value is not None else None
    with mutation():
        raw = load().get("nav_layout")
        if isinstance(raw, dict) and raw.get("v", 1) != 1:
            raise ValueError("导航布局由更高版本创建，请升级后再修改")
        updates: dict = {"nav_layout": cleaned}
        if cleaned is not None:
            # 平铺副本供旧版本回退，归属和顺序始终在同一次原子写入中更新。
            updates["nav_order"] = flat_nav_order(cleaned)
        if hidden is not None:
            updates["nav_hidden"] = list(dict.fromkeys(x for x in hidden if x != "/"))
        save(updates)
    return cleaned


def set_nav_order(order: list[str]) -> list[str]:
    """保存左侧菜单排序。"""
    save({"nav_order": order})
    return get_nav_order()


def get_nav_hidden() -> list[str]:
    """返回左侧菜单中隐藏的项 id 列表。"""
    return load().get("nav_hidden", [])


def set_nav_hidden(hidden: list[str]) -> list[str]:
    """保存左侧菜单隐藏项。"""
    save({"nav_hidden": hidden})
    return get_nav_hidden()


def get_watchlist_columns() -> list[dict] | None:
    """返回自选列表列配置。"""
    return load().get("watchlist_columns")


def set_watchlist_columns(columns: list[dict]) -> list[dict]:
    """保存自选列表列配置。"""
    save({"watchlist_columns": columns})
    return columns


def get_screener_result_columns() -> list[dict] | None:
    """返回策略结果列表列配置。"""
    return load().get("screener_result_columns")


def set_screener_result_columns(columns: list[dict]) -> list[dict]:
    """保存策略结果列表列配置。"""
    save({"screener_result_columns": columns})
    return columns


# ===== 首次使用引导 =====

def get_onboarding_completed() -> bool:
    """是否已完成首次使用向导。默认 False（新用户）。"""
    return bool(load().get("onboarding_completed", False))


def set_onboarding_completed(done: bool = True) -> bool:
    """标记首次使用向导完成状态。"""
    save({"onboarding_completed": bool(done)})
    return bool(done)


# ===== 财务数据同步时间(持久化,重启不丢失) =====
# 结构: { "metrics": "2026-06-25T10:00:00+08:00", "income": ..., ... }

def get_financial_sync_times() -> dict[str, str]:
    """返回各财务表的最后同步时间(ISO 字符串)。未同步过的表不在返回值中。"""
    return load().get("financial_sync_times", {}) or {}


def set_financial_sync_time(table: str, iso_ts: str) -> None:
    """更新单张财务表的最后同步时间(合并写入,不清除其他表)。"""
    times = get_financial_sync_times()
    times[table] = iso_ts
    save({"financial_sync_times": times})


# ---------------------------------------------------------------- 看板自定义布局
# blob 形如 {"v": 1, "items": [{"i","t","x","y","w","h","p?"}, ...]}; None = 未自定义(前端用内置默认布局)。
_DASHBOARD_LAYOUT_MAX_ITEMS = 40
_DASHBOARD_LAYOUT_MAX_JSON = 64 * 1024


def get_dashboard_layout() -> dict | None:
    """看板自定义布局 blob; None = 未自定义。"""
    raw = load().get("dashboard_layout")
    return raw if isinstance(raw, dict) else None


def _clamp_int(v: object, lo: int, hi: int, fallback: int) -> int:
    try:
        n = int(v)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return fallback
    return max(lo, min(hi, n))


def set_dashboard_layout(value: dict | None) -> dict | None:
    """保存看板布局; None = 清除(回默认布局)。

    护栏: items 数量、字段类型/取值范围、整体 JSON 体积;
    前端渲染前还会再做一轮规范化(未知组件剔除等), 此处只防脏数据写盘。
    """
    if value is None:
        save({"dashboard_layout": None})
        return None
    items = value.get("items") if isinstance(value, dict) else None
    if not isinstance(items, list) or not items:
        raise ValueError("布局须为 {v:1, items:[...]}; 恢复默认请传 null")
    cleaned: list[dict] = []
    for it in items[:_DASHBOARD_LAYOUT_MAX_ITEMS]:
        if not isinstance(it, dict):
            continue
        row: dict = {
            "i": str(it.get("i") or "")[:64],
            "t": str(it.get("t") or "")[:32],
            "x": _clamp_int(it.get("x"), 0, 11, 0),
            "y": _clamp_int(it.get("y"), 0, 100_000, 0),
            "w": _clamp_int(it.get("w"), 1, 12, 4),
            "h": _clamp_int(it.get("h"), 1, 30, 8),
        }
        if not row["i"] or not row["t"]:
            continue
        if isinstance(it.get("p"), dict):
            row["p"] = {str(k)[:32]: str(v)[:500] for k, v in it["p"].items()}
        cleaned.append(row)
    if not cleaned:
        raise ValueError("布局 items 无有效项")
    blob = {"v": 1, "items": cleaned}
    if len(json.dumps(blob, ensure_ascii=False)) > _DASHBOARD_LAYOUT_MAX_JSON:
        raise ValueError("布局数据过大 (>64KB)")
    save({"dashboard_layout": blob})
    return blob


# ---------------------------------------------------------------------------
# 界面偏好 (UI prefs) — 原先只存浏览器 localStorage 的设置
# ---------------------------------------------------------------------------

# 这些键历史上只存 localStorage: 浏览器按 origin (协议+主机+端口) 隔离存储,
# 桌面版端口从 3018 起递增, 换端口后旧值全部读不到, 表现为「设置保存了重开又变回去」。
# 改存 preferences.json 并与 localStorage 双向同步: 后端是权威副本 (跨端口/多端一致),
# localStorage 保留为同步读取的本地缓存 (通知/语音/缩放等在非 React 路径即时读取)。
_UI_PREFS_KEYS = (
    "alert_toast_enabled",
    "alert_toast_max",
    "alert_sound_enabled",
    "alert_sound",
    "voice_broadcast_enabled",
    "voice_broadcast_voice",
    "voice_broadcast_rate",
    "stock_external_template",
    "page_zoom",
    # 界面局部状态的跨端副本 (随配置备份迁移): 监控徽标/设置页收起/回测列表高度/导航形态
    "monitor_badge_enabled",
    "settings_nav_collapsed",
    "bt_strategy_list_maxh",
    "nav_state",
    "nav_groups",
    # 侧栏左下角指数日内分时展开状态 (tf-sidebar-index-intraday 的后端副本)
    "sidebar_index_intraday",
    # AI 助手悬浮球显隐 (assistant.fab.enabled 的后端副本) — 同样受端口漂移影响
    "assistant_fab_enabled",
    # JSON 文本沿用标量契约，保存统一策略池的 ID 顺序与显式空选择。
    "strategy_pool",
    "theme",
)
_UI_PREFS_MAX_JSON = 16 * 1024


def get_ui_prefs() -> dict:
    """返回界面偏好 (只含用户显式设置过的键; 未涉及的键不出现, 前端用自身默认值)。"""
    raw = load().get("ui_prefs")
    if not isinstance(raw, dict):
        return {}
    return {k: raw[k] for k in _UI_PREFS_KEYS if k in raw}


def set_ui_prefs(updates: dict) -> dict:
    """合并保存界面偏好; 未知键忽略, 只接受 JSON 标量。

    白名单 + 类型护栏: 该 blob 由前端自由读写, 不让它成为写任意结构的入口。
    值为 None 表示删除该项 (回前端默认)。
    """
    if not isinstance(updates, dict):
        raise ValueError("ui_prefs 需为对象")
    # 多项界面设置可同时写入，整个 blob 的读改写须与普通偏好保存共用锁。
    with mutation():
        current = get_ui_prefs()
        for key, value in updates.items():
            if key not in _UI_PREFS_KEYS:
                continue
            if key == "theme" and value not in ("light", "dark", None):
                raise ValueError("ui_prefs.theme 仅接受 light / dark")
            if key == "strategy_pool" and value is not None:
                try:
                    pool = json.loads(value)
                except (TypeError, ValueError) as exc:
                    raise ValueError("ui_prefs.strategy_pool 须为策略 ID 列表的 JSON 文本") from exc
                if not isinstance(pool, list) or any(not isinstance(item, str) for item in pool):
                    raise ValueError("ui_prefs.strategy_pool 须为策略 ID 列表的 JSON 文本")
            if value is None:
                current.pop(key, None)
            elif isinstance(value, (bool, int, float, str)):
                current[key] = value
            else:
                raise ValueError(f"ui_prefs.{key} 只接受标量")
        if len(json.dumps(current, ensure_ascii=False)) > _UI_PREFS_MAX_JSON:
            raise ValueError("ui_prefs 数据过大 (>16KB)")
        save({"ui_prefs": current})
    return current
