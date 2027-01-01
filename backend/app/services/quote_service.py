"""全局实时行情服务。

集中管理全市场行情拉取 + enriched 缓存，供盘中策略、自选等所有模块复用。

架构:
  - 后台线程轮询 TickFlow get_by_universes(["CN_Equity_A", "CN_ETF"]) + 核心指数按码拉取
    (自定义源走 provider.get_realtime() + 可选 get_realtime_indices() 指数补充)
  - 拉取行情 → 更新盘中缓存和指标 → 定时发布日 K 与 enriched 到磁盘
  - _enriched_cache 是唯一的盘中数据源 (OHLCV + 全套技术指标)
  - _live_agg_cache 是递推状态 (只加载一次, 盘中不变)

数据流 (每轮 ~15s):
  1. API 拉取 → raw_records (临时变量)
  2. raw_records → 保留待落盘的原始日 K
  3. 增量计算 enriched 指标并更新 _enriched_cache
  4. 到达写盘间隔或定版时发布待写分区，随后通知 SSE

生命周期:
  - 服务启动时读取 preferences，若 enabled 则自动启动线程
  - 运行中可通过 API 切换开关
  - 关闭时停止线程
"""
from __future__ import annotations

import asyncio
import logging
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from typing import TYPE_CHECKING

import polars as pl

from app.etf_rules import is_etf_symbol
from app.extensions.contracts import BACKEND_EXTENSION_API_VERSION, FeishuCardContext
from app.market_time import CN_TZ, cn_now, cn_today
from app.parquet import parquet_glob, scan_daily_parquet
from app.polars_guard import guarded_collect
from app.realtime_source import realtime_lock
from app.services.index_const import CORE_INDEX_SYMBOLS
from app.services.quote_freshness import QuoteFreshness
from app.strategy import auction, paper
from app.strategy.intraday_signals import IntradaySignalEvaluator
from app.strategy.monitor import format_alert_quote

if TYPE_CHECKING:
    from app.extensions.contracts import FeishuCardFormatter
    from app.extensions.registry import RegisteredImplementation

# 告警来源 → 中文标签 (webhook 标题 / 系统通知标题共用)
SOURCE_LABELS = {
    "strategy": "策略", "signal": "信号", "price": "价格",
    "market": "异动", "ladder": "连板梯队", "sector": "板块",
    "volume_delta": "放量", "abnormal": "异动", "date": "日期提醒",
    "paper": "模拟盘",
}

# final 定版确认容差: 快照时间戳允许早于边界 5s 内 (供应商时间戳精度不一)
_FINAL_CONFIRM_SLACK_MS = 5_000
_QUOTE_EXTRA_COLUMNS = ("symbol", "prev_close", "change_pct", "change_amount", "amplitude", "turnover_rate")

# final 定版边界与重试窗口终点 (北京时间)。收盘窗口终点 15:30, 恰与盘后管道
# 启动同时: 管道运行期间轮询本就被暂停, 此后未确认的定版不再写盘, 当日分区
# 由管道按官方日线值级校正 —— 避免定版重试与权威重建互相覆盖。
_FINAL_BOUNDARY = {"morning_final": dt_time(11, 30), "close_final": dt_time(15, 0)}
_FINAL_DEADLINE = {"morning_final": dt_time(12, 10), "close_final": dt_time(15, 30)}
_DISK_FLUSH_INTERVAL_S = 60.0
_ENRICHED_WARMUP_RETRY_S = 60.0


def _body_with_quote(body: str, ev: dict) -> str:
    """推送正文尾部补上触发时的现价/涨跌幅 (日期提醒无行情, 自然为空)。

    默认告警的 message 已由引擎拼过引语 (monitor._default_message), 这里仅在正文
    尚未带引语时追加, 避免「现价」出现两遍 (自定义 message 的规则则补上这一句)。
    """
    quote_tail = format_alert_quote(ev.get("price"), ev.get("change_pct"))
    if not quote_tail or body.endswith(quote_tail):
        return body
    return f"{body} · {quote_tail}"

logger = logging.getLogger(__name__)

# Webhook(飞书等)投递专用线程池 —— 与行情轮询线程隔离。
# send_feishu 内置重试(最坏 ~3×5s 超时 + 退避), 若在 _poll_loop 上同步投递,
# webhook 慢/宕机会逐条累加, 拖垮整条实时行情+告警轮询。这里 fire-and-forget,
# 失败由 webhook_adapter 记 WARNING(可见), 但绝不阻塞热路径。
_WEBHOOK_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="feishu-webhook")

# 系统通知投递专用单线程池 —— 同因隔离。notify_adapter 底层是 subprocess
# (osascript/notify-send, 每条最长 5s 超时), 在 _poll_loop 上同步逐条执行的话,
# 告警风暴会让一轮监控评估阻塞数十秒, 拖慢行情拉取与 SSE 推送。
# 单 worker 保序且限制并发, fire-and-forget。
_SYSNOTIFY_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sys-notify")


def shutdown_delivery_executors() -> None:
    """应用关闭时放弃仍在排队的投递并关闭投递线程池 (lifespan shutdown 调用)。

    不调用则 daemon 工作线程随进程退出, 排队中的 webhook/系统通知静默丢失。
    """
    _WEBHOOK_EXECUTOR.shutdown(wait=False, cancel_futures=True)
    _SYSNOTIFY_EXECUTOR.shutdown(wait=False, cancel_futures=True)


def _deliver_feishu_alert(
    url: str, title: str, body: str, secret: str, event: dict, context: FeishuCardContext,
    formatters: tuple[RegisteredImplementation[FeishuCardFormatter], ...],
) -> None:
    from copy import deepcopy

    from app.services import webhook_adapter

    for registered in formatters:
        try:
            card = registered.implementation.format_card(deepcopy(event), context)
            if card is None:
                continue
            if not isinstance(card, dict) or not card:
                raise TypeError("Feishu card formatter must return a non-empty dict or None")
        except Exception as exc:  # noqa: BLE001 — a failed extension must not block delivery
            logger.warning("Feishu card formatter failed %s: %s", registered.implementation_id, exc)
            continue
        webhook_adapter.send_feishu_interactive(url, card, secret)
        return
    webhook_adapter.send_feishu(url, title, body, secret)


def _deliver_system_notify(title: str, body: str) -> None:
    """在线程池里投递一条系统通知; 异常静默 (与同步路径的容错口径一致)。"""
    from app.services import notify_adapter

    try:
        notify_adapter.notify(title, body)
    except Exception:  # noqa: BLE001
        logger.debug("系统通知发送异常 (不影响告警主流程)")


class QuoteSubscriber:
    """一个 SSE 连接对应一个订阅者: 独立事件 + 独立队列。

    此前四个通道共用服务级 Event + pending 列表, pop 是「取走」语义:
    多客户端 (多标签页/多设备) 时告警只会被先醒来的连接消费, 其余永远
    收不到; 共享 Event 的 clear/wait 也存在互相吞信号的竞态。
    改为每连接独立订阅者后, 事件对所有客户端广播。
    """

    def __init__(self, max_alerts: int = 1000, max_reviews: int = 200) -> None:
        self._event = threading.Event()
        self._async_loop = None
        self._async_event = None
        self._lock = threading.Lock()
        self._max_alerts = max_alerts
        self._max_reviews = max_reviews
        self._quote_updated = False
        self._strategy_results_updated = False
        self._depth_updated = False
        self._daily_integrity_updated: bool | None = None
        self._data_updated: set[str] = set()
        self._alerts: list[dict] = []
        self._reviews: list[str] = []

    # ── 消费侧 (SSE generator 线程) ──────────────────────
    def wait(self, timeout: float = 5.0) -> bool:
        """阻塞等待任一通道有新信号。"""
        return self._event.wait(timeout=timeout)

    def _notify(self) -> None:
        self._event.set()
        if self._async_loop is not None and not self._async_loop.is_closed():
            with suppress(RuntimeError):  # The event loop may close during shutdown.
                self._async_loop.call_soon_threadsafe(self._async_event.set)

    async def wait_async(self, timeout: float = 5.0) -> bool:
        # One asyncio event per connection avoids occupying a thread for every
        # idle SSE client. The threading event preserves existing sync consumers.
        loop = asyncio.get_running_loop()
        with self._lock:
            if self._async_loop is not loop:
                self._async_loop, self._async_event = loop, asyncio.Event()
            self._async_event.clear()
            if self._event.is_set():
                return True
            event = self._async_event
        try:
            await asyncio.wait_for(event.wait(), timeout)
            return True
        except TimeoutError:
            return False

    def pop(self) -> dict:
        """原子取走全部待推送内容并复位事件。"""
        with self._lock:
            out = {
                "quote_updated": self._quote_updated,
                "strategy_results_updated": self._strategy_results_updated,
                "depth_updated": self._depth_updated,
                "alerts": self._alerts,
                "reviews": self._reviews,
            }
            if self._daily_integrity_updated is not None:
                out["daily_integrity_updated"] = self._daily_integrity_updated
            if self._data_updated:
                out["data_updated"] = sorted(self._data_updated)
            self._data_updated.clear()
            self._daily_integrity_updated = None
            self._quote_updated = False
            self._strategy_results_updated = False
            self._depth_updated = False
            self._alerts = []
            self._reviews = []
            self._event.clear()
            return out

    # ── 生产侧 (行情轮询 / depth / 复盘线程) ─────────────
    def push_alerts(self, alerts: list[dict]) -> None:
        with self._lock:
            self._alerts.extend(alerts)
            if len(self._alerts) > self._max_alerts:  # 背压: 丢弃最旧
                self._alerts = self._alerts[-self._max_alerts:]
            self._notify()

    def push_review(self, event_json: str) -> None:
        with self._lock:
            self._reviews.append(event_json)
            if len(self._reviews) > self._max_reviews:
                self._reviews = self._reviews[-self._max_reviews:]
            self._notify()

    def clear_alerts(self) -> None:
        with self._lock:
            self._alerts = []
            if (
                not self._quote_updated
                and not self._strategy_results_updated
                and not self._depth_updated
                and self._daily_integrity_updated is None
                and not self._data_updated
                and not self._reviews
            ):
                self._event.clear()

    def notify_quote(self) -> None:
        with self._lock:
            self._quote_updated = True
            self._notify()

    def notify_daily_integrity(self, data_changed: bool) -> None:
        with self._lock:
            self._daily_integrity_updated = bool(self._daily_integrity_updated or data_changed)
            self._notify()

    def notify_data(self, kind: str) -> None:
        with self._lock:
            self._data_updated.add(kind)
            self._notify()

    def notify_strategy_results(self) -> None:
        with self._lock:
            self._strategy_results_updated = True
            self._notify()

    def notify_depth(self) -> None:
        with self._lock:
            self._depth_updated = True
            self._notify()


# 落盘节流间隔: last_fetch_ms 仅在进程重启后用于显示"最后获取时间"(运行中读内存值),
# 每 30s 持久化一次足够, 避免 expert 档每秒一轮的全量 preferences 重写磁盘。
_LAST_FETCH_WRITE_INTERVAL_MS = 30_000.0
_last_fetch_written_at_ms: float = 0.0


def _persist_last_fetch(fetched_at_ms: float) -> None:
    """把"最后获取"时间戳持久化到 preferences, 使进程重启后仍可显示。

    放在锁外调用 (IO); 失败不影响主流程 (内存值已更新, 下次 fetch 再写)。
    距上次成功落盘不足 30s 时跳过 (节流只影响落盘频率, 内存值不受影响)。
    """
    global _last_fetch_written_at_ms
    if (fetched_at_ms - _last_fetch_written_at_ms) < _LAST_FETCH_WRITE_INTERVAL_MS:
        return
    try:
        from app.services import preferences
        preferences.save({"last_fetch_ms": round(fetched_at_ms, 0)})
        _last_fetch_written_at_ms = fetched_at_ms
    except Exception as e:  # noqa: BLE001
        logger.debug("last_fetch_ms 持久化失败 (不影响行情): %s", e)


def _monitor_name_map(repo) -> dict[str, str]:
    """监控回填用的 symbol → name 映射 (股票 + ETF + 指数, 股票优先)。

    走 repo.get_name_map() 的进程内 memo (三份 instruments 维表刷新时失效),
    避免每轮监控对 ~7000 行维表 iter_rows 重建。过滤空名称与旧行为一致。
    """
    return {s: n for s, n in repo.get_name_map().items() if n}


class QuoteService:
    """全局实时行情服务 — 单例。"""

    # 档位 → 最小轮询间隔 (秒) — TickFlow 档位限速保护, 仅实时源为 tickflow 时适用
    TIER_MIN_INTERVAL = {
        "expert": 1.0,
        "pro": 3.0,
        "starter": 6.0,
        "free": 6.0,
    }
    # 插件/自定义源: 不受 TickFlow 档位保护约束, 通用下限 1s (默认间隔仍为 DEFAULT_INTERVAL)
    CUSTOM_PROVIDER_MIN_INTERVAL = 1.0
    DEFAULT_INTERVAL = 6.0
    MAX_INTERVAL = 60.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # 生命周期锁: 串行化 start/stop/enable 的 check-then-act。两个并发开关
        # (双标签页 PUT /preferences + boot_check) 无锁交错会各起一条轮询线程
        # (双倍拉取配额 + 重复 SSE 广播)。锁内不做 IO (join/偏好读写都在锁外)。
        self._lifecycle_lock = threading.Lock()
        # 串行化行情拉取: 手动 POST /refresh 与后台轮询线程可能并发调用
        # _fetch_quotes, 两者同时写同一批 parquet/缓存会互相覆盖
        self._fetch_lock = threading.Lock()
        # 监控评估专用锁: 评估已移出 _fetch_lock (评估链含告警落盘/模拟盘逐账户
        # IO/webhook 判定, 留在取数锁内会阻塞下一轮拉取与手动刷新), 此锁保证
        # 两轮评估不并发 (原先由取数锁隐式串行)。
        self._evaluate_lock = threading.Lock()
        self._running = False
        self._enabled = False      # 全局开关 (持久化到 preferences)
        # 暂停态: 盘后管道/数据修正运行期间临时暂停取数, 防止与管道写同一批 parquet 竞态。
        # 与 _enabled 不同 — pause 不改 preferences、不 stop 线程, 仅让轮询循环跳过取数;
        # 进程重启后 _paused 归零, 从 preferences 恢复真实开关态, 无"假关闭"副作用。
        self._paused = False
        self._pause_depth = 0
        self._pending_live_writes: dict[tuple[date, str, bool], tuple[pl.DataFrame, bool]] = {}
        self._last_disk_flush_at: float | None = None
        self._interval = self.DEFAULT_INTERVAL
        self._thread: threading.Thread | None = None
        self._repo = None          # 延迟注入, 避免循环导入
        # SSE 订阅者集合: 每个 /stream 连接一个 QuoteSubscriber, 事件广播到所有订阅者
        self._subscribers: set[QuoteSubscriber] = set()
        # A process identity prevents revision collisions after a server restart.
        self._stream_id = str(time.time_ns())
        self._quote_revision = 0
        self._strategy_revision = 0
        self._data_revisions = {"daily": 0, "minute": 0}
        self._strategy_monitor = None            # 延迟注入
        self._app_state = None                   # 延迟注入 (FastAPI app.state)
        # 异动边缘规则上次评估时间戳 (秒)。异动快照历史部分有 60s 缓存,
        # 但每次构建仍有全市场循环, 轮询线程里限频到 30s 一次。
        self._abnormal_last_eval = 0.0

        # 拉取元信息 (给 SSE / status 用)
        self._fetch_time: float = 0.0       # 最近有可用股票快照的拉取起点 (perf_counter)
        self._fetch_ms: float = 0.0         # 拉取耗时 (毫秒)
        # _fetched_at 持久化到 preferences: 进程重启后仍能显示"最后获取"时间,
        # 不因关闭开关/重启而归零 (数据页卡片常驻显示, 方便判断上次拉取时刻)。
        try:
            from app.services import preferences as _prefs
            self._fetched_at: float = float(_prefs.load().get("last_fetch_ms", 0.0))
        except Exception:  # noqa: BLE001
            self._fetched_at = 0.0      # 拉取完成的 Unix 时间戳 (毫秒)
        self._symbol_count: int = 0
        self._index_symbol_count: int = 0
        self._etf_symbol_count: int = 0
        self._index_quotes_cache: pl.DataFrame | None = None
        self._index_quote_scope: tuple[date, tuple[str, object | None]] | None = None
        self._index_live_stamps: dict[tuple[str, object | None], dict[str, int | None]] = {}
        self._quote_stamp_day: date | None = None
        self._quote_stamps: dict[str, dict[str, int | None]] = {}
        self._intraday_signal_evaluator = IntradaySignalEvaluator()
        self._intraday_signal_bucket: dict[str, str] = {}
        # 午休/收盘最终同步状态: 到边界后必须成功拉取一版行情, 再进入休盘态。
        self._final_sync_done: set[tuple[date, str]] = set()
        self._final_sync_failed: dict[tuple[date, str], str] = {}
        # 最近一次 final 定版拉取是否取得边界后快照 (None=非 final 拉取)
        self._last_final_confirmed: bool | None = None
        self._holiday_active = False  # 交易日探针当前是否判休市 (日志去重)
        # 轮询放量 (volume_delta 规则): 上一轮全市场股票快照的 (累计成交量[手], 累计成交额[元])。
        # 每轮全量快照后更新 (含非连续竞价时段, 保证 13:00 恢复时 prev 是 12:59
        # 而非 11:30); 跨交易日清空; cur < prev (数据源重置) 时丢弃该轮差值。
        self._prev_stock_volume: dict[str, tuple[float, float | None]] | None = None
        self._prev_volume_provider: str | None = None
        self._prev_volume_fetched_at: float | None = None   # epoch 毫秒
        self._prev_volume_date: date | None = None
        # 最近一轮的有效差值 (vol_delta[手], amt_delta[元]) - 仅连续竞价时段内、
        # prev 不早于本时段开盘时计算
        self._volume_delta: dict[str, tuple[float, float | None]] = {}
        self._volume_delta_span_s: float = 0.0
        self._etf_history_cache: tuple[tuple, pl.DataFrame] | None = None
        self._index_history_cache: tuple[tuple, pl.DataFrame] | None = None
        from app.services.quote_demand import QuoteDemand
        self._quote_demand = QuoteDemand()

    # ================================================================
    # 生命周期
    # ================================================================

    def start(self, interval: float = 0.0) -> None:
        """启动后台行情轮询线程。"""
        if interval <= 0:
            from app.services import preferences
            interval = preferences.get_realtime_quote_interval()
        clamped = self._clamp_interval(interval)
        with self._lifecycle_lock:
            if self._running:
                return
            self._interval = clamped
            self._running = True
            self._enabled = True
            self._thread = threading.Thread(target=self._poll_loop, daemon=True)
            self._thread.start()
        self._save_enabled(True)
        logger.info("行情服务已启动, 轮询间隔 %.1fs", self._interval)

    def stop(self) -> None:
        """停止后台行情轮询线程。"""
        with self._lifecycle_lock:
            self._running = False
            self._enabled = False
            thread = self._thread
            self._thread = None
        if thread:
            thread.join(timeout=10)
        if self._fetch_lock.acquire(timeout=10):
            try:
                self._prev_stock_volume = None
                self._flush_pending_to_disk(force=True)
            finally:
                self._fetch_lock.release()
        else:
            logger.warning("行情服务停止时取数仍在执行，等待该轮结束后落盘")
        self._etf_history_cache = None
        self._index_history_cache = None
        # 此处不持久化关闭: lifespan shutdown (容器停止/重启) 也调用 stop,
        # 持久化 False 会让每次重启后实时行情都变关闭、需手动再开。
        # 持久化语义归 disable() (用户主动关闭)。
        logger.info("行情服务已停止")

    def enable(self) -> bool:
        """仅在当前数据源可以提供实时行情时启动轮询。"""
        if not self.is_realtime_allowed():
            logger.warning("实时行情开启被拒，当前实时数据源不可用")
            return False
        self._enabled = True
        self._save_enabled(True)
        from app.services import preferences
        interval = self._clamp_interval(preferences.get_realtime_quote_interval())
        with self._lifecycle_lock:
            if not self._running:
                self._interval = interval
                self._running = True
                self._thread = threading.Thread(target=self._poll_loop, daemon=True)
                self._thread.start()
        logger.info("行情服务已启用, 轮询间隔 %.1fs", self._interval)
        return True

    def disable(self) -> None:
        """关闭自动行情。"""
        self.stop()
        self._save_enabled(False)
        logger.info("行情服务已关闭")

    # ================================================================
    # 临时暂停 (盘后管道/数据修正期间, 防止写盘竞态)
    # ================================================================

    def pause(self) -> None:
        """临时暂停行情轮询取数 (不关闭线程、不改 preferences)。

        用于盘后管道/数据修正运行期间, 防止实时行情覆写管道正在写的 parquet。
        与 stop() 的区别: 线程继续存活但跳过 _fetch_quotes; preferences 开关态不变,
        等当前取数完成并落盘后，管道才可以开始写同一分区。
        """
        with self._fetch_lock:
            if not self._flush_pending_to_disk(force=True):
                raise OSError("盘中日 K 尚未落盘，无法启动数据修复或盘后管道")
            # 恢复后从第一份新快照重新计量，避免把暂停期间的交易当成单轮放量。
            self._prev_stock_volume = None
            self._pause_depth += 1
            self._paused = True
        logger.info("行情轮询已临时暂停 (管道/修正运行中)")

    def resume(self) -> None:
        """恢复暂停的行情轮询取数 (对应 pause)。"""
        with self._fetch_lock:
            self._pause_depth = max(0, self._pause_depth - 1)
            self._paused = self._pause_depth > 0
        logger.info("行情轮询已恢复")

    def is_paused(self) -> bool:
        """是否处于临时暂停态 (管道运行期间)。"""
        return self._paused

    @contextmanager
    def paused(self):
        """上下文管理器: 进入时暂停轮询取数, 退出时(含异常)自动恢复。

        供盘后管道/数据修正复用:
            with quote_service.paused():
                run_pipeline(...)
        无论正常结束还是异常/crash, finally 都会 resume (除非进程直接被 kill)。
        """
        self.pause()
        try:
            yield
        finally:
            self.resume()

    def boot_check(self) -> None:
        """启动时检查 preferences，若 enabled 则自动启动。

        none 档无实时行情权限:即使 preferences 标记为 enabled,
        也不启动,并同步 preferences 为关闭(避免 UI 误显示已开启)。
        """
        from app.services import preferences
        if not self.is_realtime_allowed():
            if preferences.get_realtime_quotes_enabled():
                self._save_enabled(False)
            # 带生效源: 便于判断「该切哪个源」, 而不是只看到 TickFlow 档位
            from app.data_providers.capabilities import capability_gate
            _, label = capability_gate("realtime")
            logger.info("实时行情未启动: %s 不可用", label)
            return
        if preferences.get_realtime_quotes_enabled():
            self.start()
        else:
            logger.info("实时行情未启动，用户已关闭自动行情")

    def set_repo(self, repo) -> None:
        """注入 KlineRepository, 用于实时落盘。"""
        self._repo = repo
        self._quote_stamp_day = None
        self._etf_history_cache = None
        self._index_history_cache = None
        if getattr(repo, "store", None):
            paper.restore_etf_quote_orders(repo.store.data_dir)

    def set_app_state(self, app_state) -> None:
        """注入 FastAPI app.state, 用于获取 strategy_monitor 等单例。"""
        self._app_state = app_state

    def set_interval(self, interval: float) -> float:
        """运行时更新轮询间隔（立即生效）。"""
        clamped = self._clamp_interval(interval)
        self._interval = clamped
        from app.services import preferences
        preferences.set_realtime_quote_interval(clamped)
        logger.info("轮询间隔已更新为 %.1fs", clamped)
        return clamped

    def get_min_interval(self) -> float:
        """返回当前档位允许的最小间隔。"""
        return self._tier_min_interval()

    # ================================================================
    # SSE 订阅管理 — 每个 /stream 连接一个订阅者, 事件广播
    # ================================================================

    def subscribe(self) -> QuoteSubscriber:
        """注册一个 SSE 订阅者 (连接建立时调用)。"""
        sub = QuoteSubscriber()
        with self._lock:
            self._subscribers.add(sub)
        return sub

    def unsubscribe(self, sub: QuoteSubscriber) -> None:
        """注销订阅者 (连接断开时调用)。"""
        with self._lock:
            self._subscribers.discard(sub)

    def _snapshot_subscribers(self) -> list[QuoteSubscriber]:
        with self._lock:
            return list(self._subscribers)

    def stream_versions(self) -> dict:
        with self._lock:
            return {"quote": f"{self._stream_id}:{self._quote_revision}",
                    "strategy": f"{self._stream_id}:{self._strategy_revision}",
                    "subscribers": len(self._subscribers)}

    def _broadcast_quote_updated(self) -> None:
        # 实时行情刷新后清空总览聚合缓存, 使看板 (overview-market) 在 SSE 触发的
        # 重取中拿到最新指数/聚合值。与 _broadcast 同时进行, 与侧栏 /intraday/indices
        # (无缓存, 直读实时缓存) 行为对齐, 避免看板落后于侧栏。
        # 延迟导入规避 services <-> api 层循环依赖。
        from app.api.overview import invalidate_overview_cache

        invalidate_overview_cache()
        with self._lock:
            self._quote_revision += 1
        for sub in self._snapshot_subscribers():
            sub.notify_quote()

    def notify_strategy_results_updated(self) -> None:
        """策略监控完成实时结果更新后调用，仅刷新策略页结果缓存。"""
        with self._lock:
            self._strategy_revision += 1
        for sub in self._snapshot_subscribers():
            sub.notify_strategy_results()

    def data_versions(self) -> dict[str, str]:
        with self._lock:
            return {kind: f"{self._stream_id}:{version}" for kind, version in self._data_revisions.items()}

    def notify_data_updated(self, kind: str) -> None:
        if kind not in {"daily", "minute"}:
            raise ValueError("unknown data kind")
        with self._lock:
            self._data_revisions[kind] += 1
        for sub in self._snapshot_subscribers():
            sub.notify_data(kind)

    def notify_daily_integrity_updated(self, assets: list[str], *, data_changed: bool) -> None:
        if data_changed:
            engine = getattr(self._app_state, "monitor_engine", None) if self._app_state else None
            affected = set(assets)
            if "index" in affected:
                affected.update({"stock", "etf"})
            if engine is not None:
                for asset in affected:
                    engine.invalidate_daily_asset(asset)
            from app.api.overview import invalidate_overview_cache
            from app.api.regime import invalidate_regime_cache

            invalidate_overview_cache()
            invalidate_regime_cache()
        for sub in self._snapshot_subscribers():
            sub.notify_daily_integrity(data_changed)

    def notify_depth_updated(self) -> None:
        """五档盘口修正完成后调用: 通知 SSE 推送 depth_updated, 触发连板梯队刷新。

        与行情/告警通道独立 — 只刷新连板梯队, 不连带刷新 watchlist 等。
        """
        for sub in self._snapshot_subscribers():
            sub.notify_depth()

    def _broadcast_alerts(self, alerts: list[dict]) -> None:
        for sub in self._snapshot_subscribers():
            sub.push_alerts(alerts)

    def push_alerts(self, alerts: list[dict]) -> None:
        self._broadcast_alerts(alerts)

    def clear_pending_alerts(self) -> None:
        for sub in self._snapshot_subscribers():
            sub.clear_alerts()

    def push_review_event(self, event_json: str) -> None:
        """广播一条复盘进度事件(JSON 字符串), 唤醒所有 SSE generator。

        事件格式与 recap_market_stream 的产出一致(meta/delta/error/done),
        前端 reviewStore 直接消费。背压在订阅者队列内做 (丢弃最旧)。
        """
        for sub in self._snapshot_subscribers():
            sub.push_review(event_json)

    # ================================================================
    # 档位感知间隔限制
    # ================================================================

    @staticmethod
    def _current_tier() -> str:
        """获取当前档位名（小写）。"""
        from app.tickflow.policy import base_tier_name
        return base_tier_name()

    @classmethod
    def realtime_mode(cls) -> str:
        """按当前生效源判断，未配置完成的插件不能启动轮询。"""
        from app.data_providers.capabilities import capability_gate
        from app.services import preferences

        tier = cls._current_tier() if preferences.get_realtime_data_provider() == "tickflow" else "none"
        usable, _ = capability_gate("realtime", tier)
        return "full_market" if usable else "none"

    @classmethod
    def is_realtime_allowed(cls) -> bool:
        """当前档位是否允许使用实时行情。"""
        return cls.realtime_mode() != "none"

    @classmethod
    def _tier_min_interval(cls) -> float:
        # 实时源路由到插件/自定义源时, TickFlow 档位限速不适用 (中立能力原则):
        # 下限放宽到通用 1s, 默认/已保存间隔不变
        from app.services import preferences
        if preferences.get_realtime_data_provider() != "tickflow":
            return cls.CUSTOM_PROVIDER_MIN_INTERVAL
        tier = cls._current_tier()
        return cls.TIER_MIN_INTERVAL.get(tier, cls.DEFAULT_INTERVAL)

    def _clamp_interval(self, interval: float) -> float:
        return max(self._tier_min_interval(), min(self.MAX_INTERVAL, interval))

    # ================================================================
    # 行情数据访问
    # ================================================================

    def get_enriched_today(self) -> tuple[pl.DataFrame, date | None]:
        """返回今天 enriched 数据 + 日期 (线程安全)。

        所有页面统一通过此方法获取实时行情 + 技术指标。
        """
        if not self._repo:
            return pl.DataFrame(), None
        return self._repo.get_enriched_latest()

    def get_quotes_compat(self) -> pl.DataFrame:
        """兼容接口: 返回行情 DataFrame (用于盘中策略等需要 last_price/prev_close 的场景)。

        从 _enriched_cache 取 today 的数据, 只选行情基础列, 补上 last_price 别名。
        不返回指标列, 避免 JOIN live_agg 时列名冲突。
        """
        df, _ = self.get_enriched_today()
        if df.is_empty():
            return df

        # 只取盘中策略需要的行情基础列
        keep = [c for c in [
            "symbol", "close", "open", "high", "low", "volume", "amount",
            "prev_close", "change_pct", "change_amount", "amplitude", "turnover_rate",
        ] if c in df.columns]
        df = df.select(keep)

        # enriched 的 close 等价于 last_price
        if "close" in df.columns and "last_price" not in df.columns:
            df = df.with_columns(pl.col("close").alias("last_price"))
        return df

    def get_index_quotes(self, symbols: list[str] | None = None) -> pl.DataFrame:
        """返回实时指数行情缓存。不会触发 TickFlow 请求。"""
        scope = (cn_today(), self._current_quote_source())
        with self._lock:
            if self._index_quote_scope != scope or self._index_quotes_cache is None:
                return pl.DataFrame()
            df = self._index_quotes_cache.clone()
        if df.is_empty():
            return df
        if symbols:
            return df.filter(pl.col("symbol").is_in(symbols))
        return df

    def subscribe_quotes(self, client_id: str, symbols: list[str]) -> None:
        """Register demand only; HTTP readers never start their own market fetch."""
        self._quote_demand.subscribe(client_id, symbols)

    def unsubscribe_quotes(self, client_id: str) -> None:
        self._quote_demand.unsubscribe(client_id)

    def _wanted_quotes(self) -> dict[str, set[str]]:
        result: dict[str, set[str]] = {"stock": set(), "etf": set(), "index": set()}
        if not self._repo or not getattr(self._repo, "store", None):
            return result
        data_dir = self._repo.store.data_dir
        wanted = self._quote_demand.symbols(data_dir)
        indices = self._default_quote_indices() | self._repo.get_index_symbol_set()
        etf = self._repo.get_etf_instruments()
        etfs = set(etf["symbol"].to_list()) if not etf.is_empty() and "symbol" in etf.columns else set()
        # 沿用下单 API 的代码识别规则，覆盖标的表尚未同步的新 ETF。
        result["etf"] = {
            s for s in paper.pending_etf_symbols(data_dir)
            if s in etfs or (s not in indices and is_etf_symbol(s))
        }
        for symbol in wanted - result["etf"]:
            asset = "index" if symbol in indices else "etf" if symbol in etfs or is_etf_symbol(symbol) else "stock"
            result[asset].add(symbol)
        return result

    def status(self) -> dict:
        """quote_age_ms 是股票处理时钟，last_fetch_ms 是股票或 ETF 的最近处理时钟。"""
        age = (time.perf_counter() - self._fetch_time) * 1000 if self._fetch_time else -1
        mode = self.realtime_mode()
        phase = self._market_phase()
        final_key = self._final_sync_key(phase)
        final_done = bool(final_key and final_key in self._final_sync_done)
        final_failed = self._final_sync_failed.get(final_key) if final_key else None
        scope = (cn_today(), self._current_quote_source())
        with self._lock:
            index_count = self._index_symbol_count if self._index_quote_scope == scope else 0
        return {
            "enabled": self._enabled,
            "running": self._running,
            "paused": self._paused,
            "mode": mode,
            "realtime_allowed": mode != "none",
            "interval_s": self._interval,
            "symbol_count": self._symbol_count,
            "index_symbol_count": index_count,
            "etf_symbol_count": self._etf_symbol_count,
            "quote_age_ms": round(age, 0) if age >= 0 else None,
            # 交易时段 = 连续竞价; polling_window 另行返回,避免午休/收盘缓冲误显示为交易中。
            "is_trading_hours": self._is_continuous_trading(),
            "is_polling_window": self._should_poll_for_phase(phase),
            "market_phase": phase,
            "final_sync_done": final_done,
            "final_sync_failed": final_failed,
            "last_fetch_ms": round(self._fetched_at, 0) if self._fetched_at else None,
        }

    def refresh(self) -> dict:
        """手动触发一次行情拉取。

        午休/收盘定版阶段同样走边界确认: 避免盘后手动刷新把竞价前的陈旧收盘价
        重新写回当日分区, 覆盖盘后管道按官方日线重建的结果。
        """
        phase = self._market_phase()
        is_final = phase in {"morning_final", "close_final"}
        self._fetch_quotes(
            final=is_final,
            final_boundary_ms=self._final_boundary_ms(phase) if is_final else None,
        )
        with self._fetch_lock:
            if not self._paused:
                self._flush_pending_to_disk(force=True)
        return self.status()

    # ================================================================
    # 后台轮询
    # ================================================================

    def _poll_loop(self) -> None:
        # 线程身份检查: stop() 清标志 → 释放锁 → join 前, 另一线程 start() 可能把
        # _running 置回 True, 老线程只看共享标志会永不退出 (join 超时 + 双轮询)。
        # _thread 指向新线程/None 时, 老循环在下一轮检查点自行退出。
        while self._running and self._enabled and self._thread is threading.current_thread():
            try:
                # 管道/数据修正运行期间临时暂停取数, 防止与管道写同一批 parquet 竞态。
                # 线程继续存活 + 分片 sleep, resume() 后即时恢复, 无需重启线程。
                if not self._paused:
                    phase = self._market_phase()
                    if self._should_fetch_for_phase(phase):
                        is_final = phase in {"morning_final", "close_final"}
                        ok = self._fetch_quotes(
                            final=is_final,
                            final_boundary_ms=self._final_boundary_ms(phase),
                        )
                        if is_final:
                            key = self._final_sync_key(phase)
                            label = "午休" if phase == "morning_final" else "收盘"
                            if key and ok and self._last_final_confirmed and not self._pending_live_writes:
                                self._final_sync_done.add(key)
                                self._final_sync_failed.pop(key, None)
                                logger.info("%s 最终行情同步完成 (快照时间戳已达边界), 进入休盘态", label)
                            elif key and self._past_final_deadline(phase):
                                # 重试窗口结束仍未取得边界后快照: 接受现状停止轮询。
                                # 实测有实时源收盘后长期返回竞价前旧价 (快照时间戳可信但价格不更新),
                                # 此时盲目落盘只会固化旧价 —— 交由 15:30 盘后管道按官方日线校正。
                                self._final_sync_done.add(key)
                                self._final_sync_failed[key] = (
                                    "fetch_failed" if not ok else "unconfirmed_snapshot"
                                )
                                logger.warning(
                                    "%s 定版窗口结束仍未取得边界后快照 (%s), 停止轮询; "
                                    "当日分区由盘后管道按官方日线值级校正",
                                    label, "拉取失败" if not ok else "快照未确认",
                                )
                            elif key:
                                self._final_sync_failed[key] = (
                                    "fetch_failed" if not ok else "unconfirmed_snapshot"
                                )
                                if not ok:
                                    logger.warning("%s 最终行情同步失败, 将继续重试", label)
                    else:
                        logger.debug("非轮询阶段(%s), 跳过行情轮询", phase)
                    if self._pending_live_writes:
                        with self._fetch_lock:
                            if not self._paused:
                                self._flush_pending_to_disk()
            except Exception as e:  # noqa: BLE001
                logger.warning("行情轮询异常: %s", e)

            waited = 0.0
            while self._running and self._enabled and waited < self._interval:
                time.sleep(0.5)
                waited += 0.5

    def _cleanup_day_scoped_state(self) -> None:
        """按日清理 final 同步状态 (键为 (date, phase), 严格无界累积)。

        旧日期键不再被 _final_sync_key 命中, 新交易日首次拉取时清掉;
        放在 _fetch_quotes 入口而非 _update_volume_delta, 避免依赖最小实例
        (测试用 __new__ 构造) 不具备的属性。
        """
        today = cn_today()
        if self._final_sync_done and any(k[0] != today for k in self._final_sync_done):
            self._final_sync_done = {k for k in self._final_sync_done if k[0] == today}
        if self._final_sync_failed and any(k[0] != today for k in self._final_sync_failed):
            self._final_sync_failed = {k: v for k, v in self._final_sync_failed.items() if k[0] == today}

    def _fetch_quotes(self, *, final: bool = False, final_boundary_ms: int | None = None) -> bool:
        """拉取行情。加锁串行化 (后台轮询 vs 手动 refresh)。返回本轮是否成功更新。

        final_boundary_ms: final 定版的边界时间戳 (ms)。传入时快照时间戳未达边界
        的本轮不落盘 (见 _process_full_market_records)。
        """
        self._cleanup_day_scoped_state()
        with self._fetch_lock:
            if self._paused:
                return False
            from app.services import preferences

            demand = self._wanted_quotes()
            demand_key = tuple((asset, tuple(sorted(symbols))) for asset, symbols in demand.items())
            key = (final, final_boundary_ms, cn_today(), self._current_quote_source(),
                   preferences.data_source_stamp(), demand_key)
            completed = getattr(self, "_last_quote_completed", 0.)
            if (getattr(self, "_last_quote_key", None) == key
                    and time.perf_counter() - completed < min(2., self._interval)):
                return self._last_quote_outcome
            before = self._fetched_at
            if final:
                self._last_final_confirmed = None
                logger.info("最终行情同步开始")
            snapshot = self._fetch_full_market_quotes(final_boundary_ms=final_boundary_ms, demand=demand)
            if self._thread is None and not self._running:
                self._flush_pending_to_disk(force=True)
            updated = self._fetched_at > before or (final and self._last_final_confirmed is True)
            self._last_quote_key = key
            self._last_quote_outcome = updated
            self._last_quote_completed = time.perf_counter()
        # 监控评估移出取数锁执行: 评估输入是本轮快照 (daily_df/quote_extra),
        # 离锁执行结果不变; 时序不变式 (enriched 替换后才评估) 仍由调用顺序保证。
        if snapshot is not None:
            with self._evaluate_lock:
                self._evaluate_monitors(*snapshot)
        return updated

    def _fetch_full_market_quotes(
        self, final_boundary_ms: int | None = None, *, demand: dict[str, set[str]] | None = None,
    ) -> tuple[pl.DataFrame, pl.DataFrame | None, pl.DataFrame] | None:
        """拉取全市场行情 → 写 daily + 计算 enriched + 更新缓存。

        返回 (daily_df, quote_extra, etf_snapshot) 快照供调用方在锁外评估监控; 空/失败轮返回 None。
        """
        from app.services import preferences

        source_stamp = preferences.data_source_stamp()
        index_source = self._current_quote_source()
        provider_name = index_source[0]
        if provider_name != self._prev_volume_provider:
            # 切换源后累计量可能有延迟或口径差异，首轮只建立基线。
            self._prev_stock_volume = None
            self._prev_volume_provider = provider_name
        if demand is None:
            demand = self._wanted_quotes()
        if provider_name != "tickflow":
            from app.data_providers import custom as custom_sources
            if custom_sources.provider_has_dataset(provider_name, "realtime"):
                try:
                    t0 = time.perf_counter()
                    now_ts = time.perf_counter()
                    provider = custom_sources.get_provider(provider_name)
                    records = self._quote_rows(provider.get_realtime())
                    received = {r.get("symbol") for r in records}
                    partial_assets = set()
                    fetch_symbols = getattr(provider, "get_realtime_symbols", None)
                    for asset in ("stock", "etf"):
                        missing = demand[asset] - received
                        if not missing:
                            continue
                        # 发起补取后仍按码合并；定版另按主包来源与实际有效覆盖判断。
                        partial_assets.add(asset)
                        if callable(fetch_symbols):
                            try:
                                supplement = fetch_symbols(sorted(missing), asset_type=asset)
                                records = records + self._requested_quote_rows(supplement, missing)
                            except Exception as exc:  # noqa: BLE001 -- no cross-source fallback
                                logger.warning("自定义源订阅行情补拉失败，保留已有数据: %s", exc)
                    # 指数补充: A 股快照通常不含指数。插件可选实现
                    # get_realtime_indices(symbols) 用独立端点补拉 (如 fuyao 指数快照);
                    # 未实现的源指数缓存为空, 由日K兜底接管。
                    replace_index_cache = True
                    index_empty_confirmed = False
                    fetch_indices = getattr(provider, "get_realtime_indices", None)
                    if callable(fetch_indices):
                        # 偏离值基准指数 (科创50/创业板综指等) 一并拉取, 供盘中
                        # attach_deviation_columns_today 实时外推; 展示层仍按核心
                        # 四只过滤, 多拉的指数不进侧栏。
                        wanted = sorted(self._default_quote_indices() | demand["index"])
                        try:
                            fetched_indices = fetch_indices(wanted)
                            index_empty_confirmed = isinstance(fetched_indices, list) and not fetched_indices
                            matching = self._requested_quote_rows(fetched_indices, set(wanted))
                            replace_index_cache = index_empty_confirmed or bool(matching)
                            records = records + matching
                        except Exception as e:  # noqa: BLE001
                            logger.warning("自定义源指数行情拉取失败: %s", e)
                            replace_index_cache = False
                except Exception as e:  # noqa: BLE001
                    logger.warning("自定义实时行情拉取失败: %s", e)
                    return
                if preferences.data_source_stamp() != source_stamp or self._current_quote_source() != index_source:
                    logger.info("行情数据源配置已变化，跳过旧轮次发布")
                    return None
                return self._process_full_market_records(
                    records,
                    t0=t0,
                    now_ts=now_ts,
                    replace_index_cache=replace_index_cache,
                    final_boundary_ms=final_boundary_ms,
                    index_source=index_source, source_stamp=source_stamp,
                    **({"index_empty_confirmed": True} if index_empty_confirmed else {}),
                    **({"partial_assets": partial_assets} if partial_assets else {}),
                    **({"bulk_symbols": received}
                       if final_boundary_ms is not None and "stock" in partial_assets else {}),
                    **({"requested_assets": demand} if any(demand.values()) else {}),
                )
            logger.warning("所选实时数据源不可用或未声明 realtime，保留已有行情")
            return None

        from app.tickflow.client import get_paid_realtime_client

        tf = get_paid_realtime_client()
        if tf is None:
            logger.warning("实时行情拉取失败:未配置付费服务器 API Key")
            return
        t0 = time.perf_counter()
        now_ts = time.perf_counter()
        index_empty_confirmed = True

        try:
            from app.services import preferences
            all_etf_symbols = set()
            if self._repo:
                etf_inst = self._repo.get_etf_instruments()
                if not etf_inst.is_empty() and "symbol" in etf_inst.columns:
                    all_etf_symbols = set(etf_inst["symbol"].cast(pl.Utf8).to_list())

            universes: list[str] = []
            if preferences.get_realtime_pull_stock():
                universes.append("CN_Equity_A")
            if preferences.get_realtime_pull_etf() and all_etf_symbols:
                universes.append("CN_ETF")

            resp = []
            if universes:
                _u0 = time.perf_counter()
                logger.info("拉取全市场行情 (universes=%s, SDK超时=30s×重试3)", universes)
                try:
                    resp.extend(self._quote_rows(tf.quotes.get_by_universes(universes=universes)))
                except Exception as exc:  # noqa: BLE001 -- preserve targeted demand on universe failure
                    logger.warning("全市场行情获取失败，本轮尝试已订阅标的: %s", exc)
                logger.info("全市场行情拉取完成: %d 条 (%.2fs)", len(resp), time.perf_counter() - _u0)
            # 自选、详情页和模拟盘共用按码补拉，只请求全市场快照缺少的标的。
            base_indices = self._default_quote_indices()
            wanted_indices = base_indices | demand["index"]
            _core_syms = sorted(wanted_indices)
            stock_universe = "CN_Equity_A" in universes
            partial_assets = set() if stock_universe else {"stock"}
            bulk_symbols = {q["symbol"] for q in resp}
            for asset in ("stock", "etf"):
                missing = demand[asset] - bulk_symbols
                _core_syms.extend(sorted(missing))
                if missing:
                    partial_assets.add(asset)
            _core_syms = sorted(set(_core_syms))
            if _core_syms:
                from app.data_providers.capability_set import Cap, CapabilitySet
                from app.data_providers.rate_limits import (
                    chunked,
                    resolve_limit,
                    sleep_between_batches,
                )

                capset = getattr(self._app_state, "capabilities", None) if self._app_state else None
                limit = resolve_limit(capset or CapabilitySet(), Cap.QUOTE_BATCH, default_batch=200)
                _i0 = time.perf_counter()
                failed = False
                batches = chunked(_core_syms, limit.batch)
                for i, batch in enumerate(batches):
                    sleep_between_batches(i, limit.rpm)
                    requested = set(batch)
                    contains_indices = bool(wanted_indices & requested)
                    try:
                        batch_rows = tf.quotes.get(symbols=batch)
                        # 错码或未知回包不能经筛选后伪装成提供方明确返回的空列表。
                        if contains_indices and (not isinstance(batch_rows, list) or batch_rows):
                            index_empty_confirmed = False
                        resp.extend(self._requested_quote_rows(batch_rows, requested))
                    except Exception as exc:  # noqa: BLE001 -- isolate supplementary failures
                        logger.warning("订阅行情批次拉取失败，保留已有数据: %s", exc)
                        if contains_indices:
                            index_empty_confirmed = False
                        failed = True
                if failed:
                    received = {q.get("symbol") for q in resp}
                    missing_core = sorted(base_indices - received)
                    for i, batch in enumerate(chunked(missing_core, limit.batch), len(batches)):
                        sleep_between_batches(i, limit.rpm)
                        try:
                            batch_rows = tf.quotes.get(symbols=batch)
                            if not isinstance(batch_rows, list) or batch_rows:
                                index_empty_confirmed = False
                            resp.extend(self._requested_quote_rows(batch_rows, set(batch)))
                        except Exception as core_exc:  # noqa: BLE001
                            index_empty_confirmed = False
                            logger.warning("核心指数行情拉取失败，保留上一轮数据: %s", core_exc)
                logger.info("指数及订阅行情拉取完成: %d 只 (%.2fs)", len(_core_syms), time.perf_counter() - _i0)
        except Exception as e:  # noqa: BLE001
            logger.warning("行情拉取失败 (%.2fs): %s", time.perf_counter() - t0, e)
            return

        replace_index_cache = index_empty_confirmed or any(q["symbol"] in wanted_indices for q in resp)
        # ---- 解析 API 响应 (临时变量, 用完丢弃) ----
        records = []
        for q in resp:
            ext = q.get("ext")
            if not isinstance(ext, dict):
                ext = {}
            last_price = q.get("last_price")
            prev_close = q.get("prev_close")
            change_amount = ext.get("change_amount")
            change_pct = ext.get("change_pct")
            try:
                price = self._quote_number(last_price)
                prev = self._quote_number(prev_close)
                if change_amount is None and price is not None and price > 0 and prev is not None and prev > 0:
                    change_amount = price - prev
                if change_pct is None and change_amount is not None and prev is not None and prev > 0:
                    change_pct = self._quote_number(change_amount) / prev
            except (TypeError, ValueError, OverflowError):
                # 保留原始代码让通用校验记录失败，不能因单行脏值中断其他代码。
                pass
            records.append({
                "symbol": q.get("symbol"),
                "name": q.get("name") or ext.get("name"),
                "last_price": last_price,
                "prev_close": prev_close,
                "open": q.get("open"),
                "high": q.get("high"),
                "low": q.get("low"),
                "volume": q.get("volume"),
                "amount": q.get("amount"),
                "change_pct": change_pct,
                "change_amount": change_amount,
                "amplitude": ext.get("amplitude"),
                "turnover_rate": ext.get("turnover_rate"),
                "timestamp": q.get("timestamp"),
                "session": q.get("session"),
            })

        if preferences.data_source_stamp() != source_stamp or self._current_quote_source() != index_source:
            logger.info("行情数据源配置已变化，跳过旧轮次发布")
            return None
        return self._process_full_market_records(
            records, t0=t0, now_ts=now_ts, final_boundary_ms=final_boundary_ms,
            index_source=index_source, source_stamp=source_stamp,
            **({"bulk_symbols": bulk_symbols}
               if stock_universe and final_boundary_ms is not None and "stock" in partial_assets else {}),
            **({"partial_assets": partial_assets} if partial_assets else {}),
            **({"requested_assets": demand} if any(demand.values()) else {}),
            **({"replace_index_cache": False} if not replace_index_cache else {}),
            **({"index_empty_confirmed": True} if index_empty_confirmed else {}),
        )

    def _process_full_market_records(
        self,
        records: list[dict],
        *,
        t0: float,
        now_ts: float,
        replace_index_cache: bool = True,
        index_empty_confirmed: bool = False,
        final_boundary_ms: int | None = None,
        partial_assets: set[str] | None = None,
        bulk_symbols: set[str] | None = None,
        requested_assets: dict[str, set[str]] | None = None,
        index_source: tuple[str, object | None] | None = None,
        source_stamp: tuple | None = None,
    ) -> tuple[pl.DataFrame, pl.DataFrame | None, pl.DataFrame] | None:
        """按资产发布；定版边界校验逐行执行，不能用一只新票确认其他票。"""
        from app.services import preferences

        def obsolete():
            return source_stamp is not None and (
                preferences.data_source_stamp() != source_stamp or self._current_quote_source() != index_source
            )

        all_index_symbols = self._default_quote_indices()
        if self._repo:
            all_index_symbols.update(self._repo.get_index_symbol_set())
        all_index_symbols.update((requested_assets or {}).get("index", ()))
        all_etf_symbols = set()
        if self._repo:
            etf_inst = self._repo.get_etf_instruments()
            if not etf_inst.is_empty() and "symbol" in etf_inst.columns:
                all_etf_symbols = set(etf_inst["symbol"].cast(pl.Utf8).to_list())

        # 请求发出后可能撤单，仍按本轮请求的资产类型分流报价，避免混入股票缓存。
        all_etf_symbols.update((requested_assets or {}).get("etf", ()))

        today = cn_today()
        scope = (today, self._current_quote_source() if index_source is None else index_source)
        # _fetch_lock 串行化各轮。维表、原档读取和解析期间只准备本轮局部状态。
        old_scope = self._index_quote_scope
        index_updated = old_scope != scope and bool(self._index_symbol_count)
        live_stamps = self._index_live_stamps.copy()
        if old_scope is None or old_scope[0] != today:
            live_stamps.clear()
        elif old_scope != scope and scope[1] not in live_stamps:
            # 同日切源独立计时，同名重载淘汰旧代际。
            live_stamps = {key: value for key, value in live_stamps.items() if key[0] != scope[1][0]}
            live_stamps[scope[1]] = {}

        def commit_scope():
            if old_scope != scope:
                self._index_quotes_cache = None
                self._index_symbol_count = 0
                self._index_quote_scope = scope
            self._index_live_stamps = live_stamps

        records = self._quote_rows(records)
        if not records:
            logger.warning("行情数据为空")
            missing = (requested_assets or {}).get("stock", set())
            with preferences.mutation(), realtime_lock, self._lock:
                if obsolete():
                    return None
                commit_scope()
                if final_boundary_ms is not None and missing:
                    self._last_final_confirmed = False
                if replace_index_cache and index_empty_confirmed:
                    index_updated = index_updated or bool(self._index_symbol_count)
                    self._index_quotes_cache = pl.DataFrame()
                    self._index_symbol_count = 0
            if index_updated:
                self._broadcast_quote_updated()
            return None

        assets: dict[str, list[dict]] = {"stock": [], "etf": [], "index": []}
        for row in records:
            symbol = row["symbol"]
            if symbol in all_index_symbols:
                assets["index"].append(row)
            elif symbol in all_etf_symbols or is_etf_symbol(symbol):
                assets["etf"].append(row)
            elif (len(symbol) == 9 and symbol[6:] in {".SH", ".SZ", ".BJ"}
                  and symbol[:6].isascii() and symbol[:6].isdigit()):
                assets["stock"].append(row)

        fetch_ms = (time.perf_counter() - t0) * 1000
        fetched_at = time.time() * 1000
        freshness = QuoteFreshness(now=cn_now(), interval=self._interval)
        checked_at = freshness.now.timestamp() * 1000
        day_start = int(datetime.combine(today, dt_time(), tzinfo=CN_TZ).timestamp() * 1000)
        latest_ts = min(checked_at + 60_000, day_start + 86_400_000 - 1)
        earliest_ts = (final_boundary_ms - _FINAL_CONFIRM_SLACK_MS if final_boundary_ms is not None
                       else checked_at - freshness.max_age_ms)
        quote_stamps = self._quote_stamps.copy() if self._quote_stamp_day == today else {}
        requested_assets = requested_assets or {}
        expected = {
            asset: {row["symbol"] for row in rows} | requested_assets.get(asset, set())
            for asset, rows in assets.items()
        }
        selected = {}
        for asset, rows in assets.items():
            normalized = self._select_quote_rows(rows, asset, day_start, latest_ts)
            if rows and asset not in quote_stamps:
                try:
                    read_stamps = getattr(self._repo, "get_daily_quote_stamps", None)
                    archived = read_stamps(asset, today) if callable(read_stamps) else {}
                except (OSError, pl.exceptions.PolarsError):
                    logger.warning("%s 当日原始行情时戳读取失败，保留已有分区", asset, exc_info=True)
                    selected[asset] = []
                    continue
                quote_stamps[asset] = {
                    symbol: stamp if type(stamp) is int and day_start <= stamp <= latest_ts else None
                    for symbol, stamp in archived.items()
                } if isinstance(archived, dict) else {}
            stamps = quote_stamps.get(asset, {})
            if asset == "index" and asset in quote_stamps:
                if scope[1] not in live_stamps:
                    live_stamps[scope[1]] = dict(stamps)
                stamps = live_stamps[scope[1]]
            selected[asset] = [
                row for row in normalized
                if self._can_publish_quote(row, stamps)
            ]

        no_trade = set()
        snapshots = {}
        fresh_assets = set()
        accepted_stock = []
        volume_stock = []
        published_by_asset = {}
        for asset, rows in selected.items():
            try:
                if asset == "index":
                    # 指数展示按源计时，源无关的当日原档仍不得被更旧的戳覆盖。
                    archive_stamps = quote_stamps.get(asset, {})
                    rows = [row for row in rows if self._can_publish_quote(row, archive_stamps)]
                if asset == "stock" and final_boundary_ms is not None:
                    # 只有达到定版边界、有效价格且成交量额明确全零的同日记录才排除。
                    no_trade = {
                        row["symbol"] for row in rows
                        if row.get("volume") == row.get("amount") == 0
                        and row.get("timestamp") is not None
                        and max(day_start, earliest_ts) <= row["timestamp"] <= latest_ts
                        and self._has_quote_price(row)
                    }
                    rows = [row for row in rows if row["symbol"] not in no_trade]
                frame = pl.DataFrame(rows, infer_schema_length=None) if rows else pl.DataFrame()
                daily = self._build_daily(frame, day=today)
                if "quote_ts" in daily.columns:
                    ts = pl.col("quote_ts")
                    daily = daily.filter(ts.is_null() | (ts <= latest_ts))
                if final_boundary_ms is not None:
                    daily = (
                        daily.filter(pl.col("quote_ts").is_between(earliest_ts, latest_ts, closed="both"))
                        if "quote_ts" in daily.columns else daily.clear()
                    )
                    if asset == "stock":
                        # 缺量或仅知道零量不证明本轮有成交；明确双零已另列。
                        daily = daily.filter(pl.col("volume") > 0) if "volume" in daily.columns else daily.clear()
                if daily.height == len(rows):
                    accepted = rows
                    extra = self._build_quote_extra(frame)
                else:
                    published_symbols = set(daily["symbol"].to_list()) if not daily.is_empty() else set()
                    published_by_asset[asset] = published_symbols
                    accepted = [row for row in rows if row["symbol"] in published_symbols]
                    # 补充字段的类型仍由实际发布的行推断。
                    extra = self._build_quote_extra(pl.from_dicts(
                        accepted, schema=dict.fromkeys(_QUOTE_EXTRA_COLUMNS), infer_schema_length=None,
                    ))
                snapshots[asset] = (daily, extra)
                # 只有实际可发布且时戳合格的新行才能推进对应资产的处理时钟。
                if asset != "index" and accepted:
                    timely = accepted if final_boundary_ms is not None else [
                        row for row in accepted
                        if (stamp := row.get("timestamp")) is not None and earliest_ts <= stamp <= latest_ts
                    ]
                    stamps = quote_stamps[asset]
                    for row in timely:
                        previous = stamps.get(row["symbol"])
                        if previous is None or row["timestamp"] > previous:
                            fresh_assets.add(asset)
                            break
                    if asset == "stock":
                        accepted_stock = accepted
                        volume_stock = timely
            except (pl.exceptions.PolarsError, TypeError, ValueError, OverflowError):
                logger.warning("%s 行情解析失败，保留上轮快照", asset, exc_info=True)
                fresh_assets.discard(asset)
                snapshots[asset] = (pl.DataFrame(), pl.DataFrame())

        daily_df, quote_extra = snapshots["stock"]
        etf_daily_df, etf_extra = snapshots["etf"]
        confirmed_final = None
        if final_boundary_ms is not None:
            covered_stock = no_trade | {row["symbol"] for row in accepted_stock}
            missing_stock = expected["stock"] - covered_stock
            # 仅订阅回包不能定版。主包须有经同一边界校验的股票，补齐后的分母也须完整。
            has_stock_snapshot = ("stock" not in (partial_assets or ())
                                  or bool(bulk_symbols and covered_stock & bulk_symbols))
            confirmed_final = bool(accepted_stock and not missing_stock and has_stock_snapshot)

        index_quotes = None
        if replace_index_cache:
            try:
                index_quotes = self._build_index_quotes(selected["index"])
            except (pl.exceptions.PolarsError, TypeError, ValueError, OverflowError):
                logger.warning("指数展示行情解析失败，保留上轮快照", exc_info=True)

        merges = {}
        if self._repo is not None:
            for asset, (daily, _) in snapshots.items():
                if daily.is_empty():
                    continue
                # 无效或未达边界的行被剔除时，保留这些标的最近一次落盘记录。
                merge = asset == "index" or asset in (partial_assets or ())
                if not merge:
                    included = published_by_asset.get(asset)
                    if included is None:
                        included = set(daily["symbol"].to_list())
                    merge = (not expected[asset].issubset(included)
                             or not included.issuperset(quote_stamps[asset]))
                merges[asset] = merge

        securities_updated = bool(fresh_assets & {"stock", "etf"})
        # 提交点与设置保存、实例换代互斥。锁内只发布内存状态和待写分区；
        # 已提交批次的指标计算、磁盘 I/O 和通知在锁外完成。
        with preferences.mutation(), realtime_lock, self._lock:
            if obsolete():
                return None
            commit_scope()
            self._quote_stamp_day = today
            self._quote_stamps = quote_stamps
            if final_boundary_ms is not None:
                self._last_final_confirmed = confirmed_final
            for asset, merge in merges.items():
                self._stage_live_write(asset, snapshots[asset][0], merge=merge, enriched=False)
            for asset, (published_rows, _) in snapshots.items():
                if not published_rows.is_empty():
                    marks = (published_rows.select("symbol", "quote_ts").iter_rows()
                             if "quote_ts" in published_rows.columns
                             else ((symbol, None) for symbol in published_rows["symbol"]))
                    self._quote_stamps[asset].update(marks)

            if "stock" in fresh_assets:
                self._fetch_time = now_ts
                self._fetch_ms = fetch_ms
            if securities_updated:
                self._fetched_at = fetched_at
            self._symbol_count = daily_df.height
            self._etf_symbol_count = etf_daily_df.height
            prior_indices = self._index_quotes_cache
            if index_quotes is not None and (not index_quotes.is_empty()
                                            or (index_empty_confirmed and not assets["index"])):
                if "timestamp" in index_quotes.columns:
                    self._index_live_stamps[scope[1]].update(index_quotes.select("symbol", "timestamp").iter_rows())
                if not index_quotes.is_empty() and prior_indices is not None and not prior_indices.is_empty():
                    retained = prior_indices.filter(~pl.col("symbol").is_in(index_quotes["symbol"].to_list()))
                    index_quotes = pl.concat((index_quotes, retained), how="diagonal_relaxed")
                index_updated = index_updated or not index_quotes.is_empty() or (
                    prior_indices is not None and not prior_indices.is_empty()
                )
                self._index_quotes_cache = index_quotes
                self._index_symbol_count = index_quotes.height

        if securities_updated:
            _persist_last_fetch(fetched_at)
        logger.info("行情刷新: %d 只股票, %d 只ETF, %d 只指数, 耗时 %.0fms", daily_df.height, etf_daily_df.height, self._index_symbol_count, fetch_ms)
        if confirmed_final is False:
            logger.info("股票定版未确认 (边界=%s，未达标=%d，无成交=%d)，只合并逐码达标的数据",
                        final_boundary_ms, len(missing_stock), len(no_trade))

        # 放量基线只接收本轮股票，指数更新不能给股票累计量续时。
        if volume_stock:
            self._update_volume_delta(volume_stock, fetched_at)
        else:
            self._volume_delta = {}
            self._prev_stock_volume = None

        if self._repo is not None:
            for asset, merge in merges.items():
                daily, extra = snapshots[asset]
                self._flush_live_enriched(daily, extra, asset_type=asset, merge=merge, persist=False)
            self._flush_pending_to_disk(force=confirmed_final is True)

        published = index_updated or any(not daily.is_empty() for daily, _ in snapshots.values())
        if published or (confirmed_final is False and expected["stock"]):
            self._broadcast_quote_updated()
        if confirmed_final is False:
            return None

        etf_snapshot = etf_daily_df
        if not etf_daily_df.is_empty() and "prev_close" in etf_extra.columns:
            etf_snapshot = etf_daily_df.join(etf_extra.select("symbol", "prev_close"), on="symbol", how="left")
        return daily_df, quote_extra, etf_snapshot

    def _stage_live_write(self, asset: str, frame: pl.DataFrame, *, merge: bool, enriched: bool) -> None:
        key = (frame["date"][0], asset, enriched)
        previous = self._pending_live_writes.get(key)
        if merge and previous is not None:
            previous_frame, merge = previous
            frame = pl.concat([previous_frame, frame], how="diagonal_relaxed").unique(
                subset=["symbol", "date"], keep="last",
            )
        self._pending_live_writes[key] = (frame, merge)

    def _flush_pending_to_disk(self, *, force: bool = False) -> bool:
        """由取数锁串行化。失败的分区保留待写快照供下一次重试。"""
        if not self._pending_live_writes:
            return True
        now = time.monotonic()
        if not force and self._last_disk_flush_at is not None and now - self._last_disk_flush_at < _DISK_FLUSH_INTERVAL_S:
            return False
        self._last_disk_flush_at = now
        for key in sorted(self._pending_live_writes):
            day, asset, enriched = key
            if enriched and (day, asset, False) in self._pending_live_writes:
                continue  # 原始日 K 未发布成功，先保留其对应的 enriched。
            frame, merge = self._pending_live_writes[key]
            try:
                if enriched:
                    self._repo.persist_live_enriched_asset(asset, frame, merge=merge)
                elif merge:
                    self._repo.merge_live_daily_asset(asset, frame)
                elif asset == "stock":
                    self._repo.flush_live_daily(frame)
                else:
                    self._repo.flush_live_daily_asset(asset, frame)
            except Exception:
                logger.warning("盘中 %s %s %s 写盘失败，将重试", day, asset, "指标" if enriched else "日K", exc_info=True)
            else:
                del self._pending_live_writes[key]
        return not self._pending_live_writes

    # ================================================================
    # 工具
    # ================================================================

    @staticmethod
    def _current_quote_source() -> tuple[str, object | None]:
        """读取已选实时源和已装载实例的代际，不查询行情或创建客户端。"""
        from app.services import preferences

        name = preferences.get_realtime_data_provider()
        if name == "tickflow":
            from app.tickflow.client import paid_realtime_identity

            return name, paid_realtime_identity()

        from app.data_providers import custom
        from app.data_providers.custom.managed import ManagedProvider

        try:
            provider = custom.get_provider(name)
        except ValueError:
            return name, None
        return name, provider.realtime_identity if isinstance(provider, ManagedProvider) else None

    def _default_quote_indices(self) -> set[str]:
        from app.indicators.pipeline import BENCHMARK_INDEX_SYMBOLS

        return set(CORE_INDEX_SYMBOLS) | BENCHMARK_INDEX_SYMBOLS | self._collect_monitor_index_symbols()

    def _collect_monitor_index_symbols(self) -> set[str]:
        """启用中的指数监控规则标的 (asset_type=index & scope=symbols)。"""
        engine = getattr(self._app_state, "monitor_engine", None) if self._app_state else None
        if not engine:
            return set()
        out: set[str] = set()
        for _r in list(getattr(engine, "rules", {}).values()):
            if _r.get("enabled", True) and _r.get("asset_type") == "index" and _r.get("scope") == "symbols":
                out.update(s for s in _r.get("symbols", []) if s)
        return out

    @staticmethod
    def _quote_rows(rows: object) -> list[dict]:
        if not isinstance(rows, (list, tuple)):
            return []
        return [row for row in rows if isinstance(row, dict)
                and isinstance(row.get("symbol"), str) and row["symbol"]]

    @classmethod
    def _requested_quote_rows(cls, rows: object, symbols: set[str]) -> list[dict]:
        return [row for row in cls._quote_rows(rows) if row["symbol"] in symbols]

    @staticmethod
    def _quote_timestamp(raw: object, day_start: int, latest_ts: float) -> int | None:
        if raw is None:
            return None
        if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
            raise ValueError("行情时戳类型无效")
        stamp = int(raw)
        # 当日毫秒窗口也保证可无损转为 Int64；显式无效值不等同于缺戳。
        if (isinstance(raw, float) and raw != stamp) or not day_start <= stamp <= latest_ts:
            raise ValueError("行情时戳不在当日有效窗口内")
        return stamp

    @classmethod
    def _select_quote_rows(
        cls, rows: list[dict], asset: str, day_start: int, latest_ts: float,
    ) -> list[dict]:
        """先校验再按码定版；最新同戳的坏行或冲突令该码待核。"""
        # 只有坏行或冲突需要单独记住时间戳；有效行已含时间戳。
        latest: dict[str, dict | int] = {}
        invalid = 0
        for row in rows:
            symbol = row["symbol"]
            raw = row.get("timestamp")
            try:
                if type(raw) is int:
                    if not day_start <= raw <= latest_ts:
                        invalid += 1
                        continue
                    stamp = raw
                else:
                    stamp = cls._quote_timestamp(raw, day_start, latest_ts)
            except (TypeError, ValueError, OverflowError):
                invalid += 1
                continue
            try:
                normalized = cls._normalize_quote_numbers(row)
                if raw is not None and type(raw) is not int:
                    normalized = dict(normalized, timestamp=stamp)
            except (TypeError, ValueError, OverflowError):
                normalized = None
                invalid += 1
            rank = stamp or 0
            previous = latest.get(symbol)
            if previous is not None:
                previous_rank = (previous.get("timestamp") or 0) if isinstance(previous, dict) else previous
                if rank < previous_rank:
                    continue
                if rank == previous_rank:
                    if isinstance(previous, dict) and normalized != previous:
                        latest[symbol] = rank
                    continue
            latest[symbol] = rank if normalized is None else normalized
        if invalid:
            logger.warning("%s 行情解析失败 %d 条，保留对应标的旧值", asset, invalid)
        return [row for row in latest.values() if isinstance(row, dict)]

    @staticmethod
    def _can_publish_quote(row: dict, stamps: dict[str, int | None]) -> bool:
        stamp = row.get("timestamp")
        previous = stamps.get(row["symbol"])
        return previous is None or (stamp is not None and stamp >= previous)

    @staticmethod
    def _quote_number(raw: object) -> float | None:
        if raw is None:
            return None
        if isinstance(raw, bool):
            raise ValueError("行情数值不能为布尔值")
        number = raw if type(raw) in (int, float) else float(raw)
        if not math.isfinite(number):
            raise ValueError("行情数值必须有限")
        return number

    @classmethod
    def _normalize_quote_numbers(cls, row: dict) -> dict:
        if row.get("last_price") is None:
            raise ValueError("缺少最新价")
        changes = None
        for field in ("last_price", "open", "high", "low", "volume", "amount", "prev_close"):
            value = row.get(field)
            if value is None:
                continue
            value_type = type(value)
            if value_type is float or value_type is int:
                number = value
                if not math.isfinite(number):
                    raise ValueError("行情数值必须有限")
            else:
                number = cls._quote_number(value)
                if changes is None:
                    changes = {}
                changes[field] = number
            if number < 0 or (field == "last_price" and number == 0):
                raise ValueError("报价或成交量额超出有效范围")
        for field in ("change_pct", "change_amount", "amplitude", "turnover_rate"):
            value = row.get(field)
            if value is not None:
                try:
                    value_type = type(value)
                    if value_type is float or value_type is int:
                        if math.isfinite(value):
                            continue
                        number = None
                    else:
                        number = cls._quote_number(value)
                except (TypeError, ValueError, OverflowError):
                    number = None  # 可推导的附加指标缺失不拦有效价格。
                if changes is None:
                    changes = {}
                changes[field] = number
        return dict(row, **changes) if changes else row

    @staticmethod
    def _has_quote_price(row: dict) -> bool:
        price = row.get("last_price")
        return price is not None and math.isfinite(price) and price > 0

    @staticmethod
    def _build_daily(records: list[dict] | pl.DataFrame, *, day: date | None = None) -> pl.DataFrame:
        """将 API records 转为日K格式 DataFrame (OHLCV + quote_ts, 写 kline_daily 用)。"""
        # 部分插件的时间戳等字段可能在前 100 条之后才出现，不能漏掉旧日过滤。
        df = records if isinstance(records, pl.DataFrame) else pl.DataFrame(records, infer_schema_length=None)
        cols_map = {
            "symbol": "symbol",
            "last_price": "close",
            "open": "open",
            "high": "high",
            "low": "low",
            "volume": "volume",
            "amount": "amount",
            "timestamp": "quote_ts",
        }
        select_exprs = []
        for src, dst in cols_map.items():
            if src in df.columns:
                select_exprs.append(pl.col(src).cast(pl.Int64).alias(dst)
                                     if dst == "quote_ts" else pl.col(src).alias(dst))
        if "last_price" not in df.columns:
            return pl.DataFrame()
        day = day if day is not None else cn_today()
        result = df.select(select_exprs).with_columns(
            pl.lit(day).cast(pl.Date).alias("date"),
            pl.col("close").cast(pl.Float64, strict=False),
        ).filter(pl.col("close").is_finite() & (pl.col("close") > 0))
        # 停牌股回归: 实时源对停牌标的返回停牌前最后一份快照 — OHLCV 全为旧日
        # 真实值, 仅 timestamp 停在旧日。这类记录不属于当日, 不过滤会把旧日 K 线
        # 原样复制成当日假蜡烛 (如 301266.SZ 2026-09-04)。按 quote_ts 的北京
        # 日期归属过滤; 时间戳缺失/为空的源无法判断, 维持原行为保留。
        if "quote_ts" in result.columns:
            day_start_ms = int(
                datetime.combine(day, dt_time(0, 0), tzinfo=CN_TZ).timestamp() * 1000
            )
            result = result.filter(
                pl.col("quote_ts").is_null()
                | pl.col("quote_ts").is_between(day_start_ms, day_start_ms + 86_400_000, closed="left")
            )
        # 停牌/尚无集合竞价的记录 open/high 均为 0。必须在下方用 close 填充前
        # 过滤, 否则零成交行会被伪装成有效日K, 并在 batch 同步后作为实时残留
        # 反复触发历史完整性修复。
        from tivelo_data.legacy.frame import halted_day
        if {"open", "high"}.issubset(result.columns):
            result = result.filter(~halted_day(result).fill_null(False))
        # 修复: API 在非交易时段可能返回 open/high/low=0 或 null,
        # 导致蜡烛从 0 开始。用 close 填充这些异常值。
        return result.with_columns(
            pl.when((pl.col(col) == 0) | pl.col(col).is_null())
            .then(pl.col("close"))
            .otherwise(pl.col(col))
            .alias(col)
            for col in ("open", "high", "low")
            if col in result.columns
        )

    @staticmethod
    def _build_quote_extra(records: list[dict] | pl.DataFrame) -> pl.DataFrame:
        """构建 API 直接提供的补充字段 (不写 daily, 只传给 enriched 计算)。

        包含: prev_close, change_pct, change_amount, amplitude, turnover_rate。
        """
        df = records if isinstance(records, pl.DataFrame) else pl.DataFrame(records, infer_schema_length=None)
        if df.is_empty():
            return pl.DataFrame()
        keep = [c for c in _QUOTE_EXTRA_COLUMNS if c in df.columns]
        if not keep or "symbol" not in keep:
            return pl.DataFrame()
        # 整列 null 表示源未提供该字段，部分缺失由增量指标逐行补算。
        keep = [c for c in keep if c == "symbol" or df[c].null_count() < len(df)]
        out = df.select(keep)
        # 实时 API 的 turnover_rate 入口契约为小数制(0.05 = 5%).
        # enriched 内部统一存百分数值(5 = 5%), 后续页面/筛选直接展示和比较。
        if "turnover_rate" in out.columns:
            out = out.with_columns((pl.col("turnover_rate").cast(pl.Float64, strict=False) * 100).alias("turnover_rate"))
        return out

    @staticmethod
    def _build_index_quotes(records: list[dict]) -> pl.DataFrame:
        """构建指数实时行情缓存，不落股票 parquet。

        注意: API 返回的 change_pct/amplitude 是小数 (0.0366 = 3.66%),
        统一转成百分比输出, 与 _fallback_index_quotes_from_daily 口径一致
        (前端指数侧不×100, 直接 toFixed(2)% 展示)。
        """
        if not records:
            return pl.DataFrame()
        df = pl.DataFrame(records, infer_schema_length=None)
        keep = [c for c in [
            "symbol", "name", "last_price", "prev_close", "open", "high", "low",
            "volume", "amount", "change_pct", "change_amount", "amplitude", "timestamp", "session",
        ] if c in df.columns]
        if not keep or "symbol" not in keep:
            return pl.DataFrame()
        df = df.select(keep)
        # 同一批里可能只有部分指数缺字段，逐行补算并保留源提供的有效值。
        if "last_price" in df.columns and "prev_close" in df.columns:
            prev = pl.col("prev_close").cast(pl.Float64, strict=False)
            last = pl.col("last_price").cast(pl.Float64, strict=False)
            delta = pl.when(prev.is_finite() & (prev > 0) & last.is_finite() & (last > 0)).then(last - prev)
            for field, fallback in (("change_pct", delta / prev), ("change_amount", delta)):
                if field in df.columns:
                    value = pl.col(field).cast(pl.Float64, strict=False)
                    fallback = pl.when(value.is_finite()).then(value).otherwise(fallback)
                df = df.with_columns(fallback.alias(field))
        # change_pct / amplitude: 小数 → 百分比 (统一指数展示口径)
        for col in ("change_pct", "amplitude"):
            if col in df.columns:
                df = df.with_columns((pl.col(col).cast(pl.Float64) * 100).alias(col))
        if "last_price" in df.columns and "close" not in df.columns:
            df = df.with_columns(pl.col("last_price").alias("close"))
        return df

    @staticmethod
    def _market_phase() -> str:
        """A股行情轮询阶段(北京时间)。

        final 阶段用于午休/收盘定版: 需要至少成功拉取一版边界后的行情, 才算进入休盘。
        """
        now = cn_now()
        if now.weekday() >= 5:
            return "closed"
        t = now.time()
        if dt_time(9, 15) <= t < dt_time(9, 30):
            return "preopen"
        if dt_time(9, 30) <= t < dt_time(11, 30):
            return "morning"
        if dt_time(11, 30) <= t < dt_time(12, 55):
            return "morning_final"
        if dt_time(12, 55) <= t < dt_time(13, 0):
            return "pre_afternoon"
        if dt_time(13, 0) <= t < dt_time(15, 0):
            return "afternoon"
        if t >= dt_time(15, 0):
            return "close_final"
        return "closed"

    @staticmethod
    def _final_sync_key(phase: str) -> tuple[date, str] | None:
        if phase == "morning_final":
            return (cn_today(), "morning")
        if phase == "close_final":
            return (cn_today(), "close")
        return None

    @classmethod
    def _final_boundary_ms(cls, phase: str) -> int | None:
        """final 阶段定版边界的 epoch ms (按北京时间当日换算, 不依赖服务器时区)。"""
        b = _FINAL_BOUNDARY.get(phase)
        if b is None:
            return None
        return int(datetime.combine(cn_today(), b, tzinfo=CN_TZ).timestamp() * 1000)

    @classmethod
    def _past_final_deadline(cls, phase: str) -> bool:
        """是否已过 final 重试窗口终点 (用于放弃未确认的定版重试)。"""
        dl = _FINAL_DEADLINE.get(phase)
        return dl is not None and cn_now().time() >= dl

    def _holiday_gate(self) -> bool:
        """交易日探针门控: 确定休市 → False (停止轮询, 含 final 定版)。

        探针未知 (None, 未配置 fuyao 且 tickflow 不可用/开盘缓冲窗内) → True,
        维持周几近似现状行为。探针是纯读, 不落盘; 休市结论带 TTL 定期复探,
        误判自愈。首次判定变化打一条日志, 避免每拍刷屏。
        """
        from app.services import trading_day

        holiday = trading_day.is_trading_day() is False
        if holiday != self._holiday_active:
            self._holiday_active = holiday
            if holiday:
                logger.info("交易日探针判定休市, 行情轮询暂停 (30 分钟复探)")
        return not holiday

    def _should_poll_for_phase(self, phase: str) -> bool:
        """是否处于会主动拉行情的阶段。final 阶段成功后即停止。

        节假日 (工作日但休市) 由交易日探针剔除 — 周几门控覆盖不到的部分。
        """
        if not self._holiday_gate():
            return False
        if phase in {"preopen", "morning", "pre_afternoon", "afternoon"}:
            return True
        key = self._final_sync_key(phase)
        return bool(key and key not in self._final_sync_done)

    def _should_fetch_for_phase(self, phase: str) -> bool:
        return self._should_poll_for_phase(phase)

    def _is_trading_hours(self) -> bool:
        """行情轮询窗口(兼容旧调用): 包含盘前预热和未完成的午休/收盘定版。"""
        return self._should_poll_for_phase(self._market_phase())

    @staticmethod
    def _is_continuous_trading() -> bool:
        """A股连续竞价时段(北京时间): 9:30-11:30 / 13:00-15:00, 仅工作日。

        比 _is_trading_hours 严格: 排除 9:15-9:30 集合竞价(指示价, 非成交价)、
        午间与 15:00 后收盘缓冲。监控评估只在此窗口进行, 不对竞价/收盘后的陈旧价告警。
        (节假日由 _evaluate_monitors 里的「快照日期=当日」新鲜度判据兜底, 无需交易日历。)
        """
        now = cn_now()
        t = now.time()
        morning = dt_time(9, 30) <= t <= dt_time(11, 30)
        afternoon = dt_time(13, 0) <= t <= dt_time(15, 0)
        return now.weekday() < 5 and (morning or afternoon)

    @staticmethod
    def _is_auction_strategy_window() -> bool:
        """集合竞价策略评估窗口 (北京时间, 仅工作日)。

        竞价策略 (依赖集合竞价定型盘的 type=strategy 规则) 必须在开盘前出结果,
        留出决策时间。窗口默认 09:25:30~09:30:00, 可通过系统设置调整 (数据源
        定型时刻会变: 2026-11 之前 9:24 就有数据, 之后要到 9:25 撮合后才填充)。

        与 _is_continuous_trading 的区别: 那段窗口专供价格类告警, 竞价指示价不是
        成交价不能用来触发价格告警; 而竞价策略读的是 9:25 定型盘 (撮合结果), 口径正确。
        """
        return auction.in_window(cn_now())

    @staticmethod
    def _save_enabled(enabled: bool) -> None:
        from app.services import preferences
        preferences.save({"realtime_quotes_enabled": enabled})

    # ================================================================
    # 策略监控
    # ================================================================

    def _evaluate_monitors(
        self, daily_df: pl.DataFrame, quote_extra: pl.DataFrame | None, etf_snapshot: pl.DataFrame | None = None,
    ) -> None:
        """行情更新后评估统一监控规则引擎,并刷新策略结果缓存。"""
        try:
            # 连续竞价时段正常评估; 集合竞价窗口 (9:25:30~9:30) 额外允许「策略类规则」
            # 评估 —— 竞价策略读的是 9:25 定型盘 (撮合结果), 不是指示价, 9:26 出结果
            # 才能给开盘留出决策时间。价格类告警仍只走连续竞价时段, 避免用竞价指示价
            # 触发止损/突破这类价格事件。
            auction_strategy_window = self._is_auction_strategy_window()
            in_continuous = self._is_continuous_trading()
            if not (in_continuous or auction_strategy_window):
                return
            # 获取 enriched 数据 (刚算好的)
            enriched_today, enriched_date = self.get_enriched_today()
            # 股票快照就绪 = 非空 + 日期为当日。未就绪时仅跳过股票轮,
            # ETF/指数轮有各自的空表+日期守卫, 不受影响 (纯指数行情/自选场景可独立评估)。
            stock_ready = (not enriched_today.is_empty()) and (enriched_date == cn_today())
            if not stock_ready:
                logger.debug("股票快照未就绪(空=%s, 日期=%s), 跳过股票轮",
                             enriched_today.is_empty(), enriched_date)

            all_alerts: list[dict] = []
            rule_events: list[dict] = []
            paper_watch_events: list[dict] = []  # 模拟盘合成规则的沙盒信号 (只喂模拟盘)
            engine = None
            # 集合竞价窗口(9:25:30~9:30)只跑策略类规则: 策略读 9:25 定型盘口径正确,
            # 价格/信号/板块/异动轮依赖连续竞价行情, 盘前评估会拿指示价误触发。
            auction_only = auction_strategy_window and not in_continuous
            rule_types = frozenset({"strategy"}) if auction_only else None

            # 通用监控规则评估 (统一引擎: signal/price/market/strategy)
            if self._app_state:
                engine = getattr(self._app_state, "monitor_engine", None)
                if engine and engine.rule_count > 0:
                    # 预构建 symbol → name 映射 (enriched 已 drop name 列, 引擎触发时回填用)。
                    # 股票 + ETF + 指数三表合并走 _monitor_name_map -> repo.get_name_map()
                    # 的进程内 memo, 避免每轮监控对 ~7000 行维表 iter_rows 重建。
                    try:
                        name_map = _monitor_name_map(self._app_state.repo)
                        if name_map:
                            engine.set_name_map(name_map)
                    except Exception as e:  # noqa: BLE001
                        logger.debug("name_map 构建失败 (不影响监控): %s", e)
                    # 股票轮: 快照未就绪时跳过 (ladder 封单也依赖股票快照日期, 一并跳过)
                    if stock_ready:
                        eval_df = enriched_today
                        if engine.has_rule_type("ladder"):
                            eval_df = self._inject_sealed_vol(enriched_today, enriched_date)
                        if engine.has_rule_type("volume_delta"):
                            eval_df = self._inject_volume_delta(eval_df)
                        eval_df = self._inject_intraday_signals(eval_df, engine, "stock")
                        rule_events = engine.evaluate(eval_df, asset_type="stock", rule_types=rule_types)
                        if engine.consume_strategy_result_updates():
                            self.notify_strategy_results_updated()
                    # 集合竞价窗口只跑策略规则: 板块/异动/日期轮都依赖连续竞价行情,
                    # 盘前评估没有意义 (且会拿指示价算偏离)。连续竞价内部才走全量轮次。
                    if not auction_only and engine.has_rule_type("sector"):
                        rule_events += engine.evaluate_sectors(
                            enriched_today if stock_ready else pl.DataFrame(),
                            self.get_index_quotes(),
                        )
                    # 异动边缘规则轮: 快照 (enriched 偏离列 + 实时叠加) 由
                    # abnormal_moves.build_overview 统一构建, 引擎只做边缘触发判定。
                    # 30s 限频 —— 快照历史部分 60s 缓存, 无需跟行情轮询同频重算。
                    if not auction_only and engine.has_rule_type("abnormal") and self._repo is not None:
                        _now_ts = time.time()
                        if _now_ts - self._abnormal_last_eval >= 30.0:
                            self._abnormal_last_eval = _now_ts
                            try:
                                from app.services import abnormal_moves
                                _overview = abnormal_moves.build_overview(
                                    self._repo, self,
                                    min_closeness=engine.min_abnormal_closeness(),
                                    limit=1000,
                                )
                                rule_events += engine.evaluate_abnormal(_overview.get("rows") or [])
                            except Exception as e:  # noqa: BLE001
                                logger.warning("异动监控规则评估失败 (不影响其他告警): %s", e)
                    # 日期提醒轮: 纯日历、无行情, 已在盘中; 引擎内按天 cooldown 保证每天一次
                    if not auction_only and engine.has_rule_type("date"):
                        try:
                            rule_events = rule_events + engine.evaluate_date_rules()
                        except Exception as e:  # noqa: BLE001
                            logger.warning("日期提醒评估失败 (不影响其他告警): %s", e)
                    # ETF 规则轮: 股票快照不含 ETF, 用 ETF enriched 快照单独评估。
                    # 独立 try —— ETF 轮任何异常都不得丢弃本轮已算出的股票告警。
                    # refresh=False —— 不在轮询线程上触发 ETF 冷缓存的同步重算 (缓存由 ETF 实时
                    # flush 焐热; 未焐热说明无 ETF 实时数据, 跳过本轮 ETF 评估)。
                    # 日期守卫同指数轮: 自选/策略等页面会把磁盘上一交易日的 ETF 快照读进缓存,
                    # ETF 实时拉取关闭 (默认) 或休市时它不会被当日数据替换, 不得当作当日评估。
                    if engine.has_asset_rules("etf") and self._repo is not None:
                        try:
                            etf_enriched, etf_date = self._repo.get_enriched_latest_asset("etf", refresh=False)
                            if not etf_enriched.is_empty() and etf_date == cn_today():
                                etf_enriched = self._inject_intraday_signals(etf_enriched, engine, "etf")
                                rule_events = rule_events + engine.evaluate(
                                    etf_enriched, asset_type="etf", reset_strategy_results=False, rule_types=rule_types,
                                )
                        except Exception as e:  # noqa: BLE001
                            logger.warning("ETF 监控评估失败 (不影响股票告警): %s", e)
                    # 指数规则轮: 复刻 ETF 轮。快照由指数实时 flush 焐热;
                    # refresh=False 冷缓存不同步重算; 显式日期守卫防陈旧 parquet 误告警
                    # (与 ETF 轮同口径)。
                    if engine.has_asset_rules("index") and self._repo is not None:
                        try:
                            index_enriched, index_date = self._repo.get_enriched_latest_asset("index", refresh=False)
                            if not index_enriched.is_empty() and index_date == cn_today():
                                index_enriched = self._inject_intraday_signals(index_enriched, engine, "index")
                                rule_events = rule_events + engine.evaluate(
                                    index_enriched, asset_type="index", reset_strategy_results=False, rule_types=rule_types,
                                )
                        except Exception as e:  # noqa: BLE001
                            logger.warning("指数监控评估失败 (不影响股票/ETF 告警): %s", e)
                    # 模拟盘「绑定即评估」的合成规则事件是沙盒信号: 只喂下面的
                    # 模拟盘钩子, 不进告警流 (留痕/SSE/系统通知/webhook/扩展格式化)。
                    from app.strategy.paper_watch import is_paper_watch_event

                    # 同轮其他规则也可能耗时，送往留痕、前端、模拟盘和通知通道前再守一次边界。
                    if rule_events and auction_only and not auction.is_open():
                        strategies = getattr(self._app_state, "strategy_engine", None)
                        closed_ids = getattr(strategies, "auction_only_ids", ())
                        rule_events = [
                            ev for ev in rule_events
                            if ev.get("asset_type", "stock") != "stock" or ev.get("strategy_id") not in closed_ids
                        ]
                    paper_watch_events = [ev for ev in rule_events if is_paper_watch_event(ev)]
                    rule_events = [ev for ev in rule_events if not is_paper_watch_event(ev)]
                    if rule_events:
                        rule_events = self._format_extension_notifications(rule_events)
                        # 落盘到 alerts.jsonl
                        try:
                            from app.services import alert_store
                            alert_store.append_many(
                                self._app_state.repo.store.data_dir, rule_events,
                            )
                        except Exception as e:  # noqa: BLE001
                            logger.warning("告警落盘失败: %s", e)
                        # 转为 SSE 推送格式 (兼容旧 alert schema)
                        for ev in rule_events:
                            alert = {
                                "source": ev["source"],
                                "type": ev["type"],
                                "rule_id": ev.get("rule_id"),
                                "strategy_id": ev.get("strategy_id") if ev["source"] == "strategy" else None,
                                "symbol": ev["symbol"],
                                "name": ev["name"],
                                "message": ev["message"],
                                "price": ev["price"],
                                "change_pct": ev["change_pct"],
                                "signals": ev["signals"],
                                "severity": ev.get("severity", "info"),
                                "conditions": ev.get("conditions") or [],
                                "logic": ev.get("logic") or "and",
                            }
                            for key in (
                                "sector_kind", "sector_key", "sector_name",
                                "sector_source_field", "sector_value", "sector_level",
                                "window_change_pct", "coverage_ratio", "valid_count",
                                "total_count", "up_count", "down_count", "leader",
                                "abnormal_window", "abnormal_value", "abnormal_threshold",
                                "abnormal_closeness", "volume_delta", "volume_delta_span",
                                "volume_delta_amount",
                            ):
                                if key in ev:
                                    alert[key] = ev[key]
                            all_alerts.append(alert)

            # 策略页实时回显: 不写文件 (实时行情每轮更新 enriched, 写文件会被 read_cache
            # 的 mtime 校验判过期, 反复读不到)。监控引擎本轮已算出的结果存在内存
            # (latest_strategy_results), 由 /api/screener/cached 端点直接叠加读取。

            # 广播到所有 SSE 订阅者 (背压保护在订阅者队列内做)
            if all_alerts:
                # 按 symbol 富化行业/概念 ext 字段, 使 toast + 触发记录统一展示板块标签。
                self._enrich_alerts_ext(all_alerts)
                self._broadcast_alerts(all_alerts)
                logger.info("监控评估完成: %d 条通知", len(all_alerts))

                # 系统通知 (可选通道, 由 preferences 开关控制)。
                # cooldown 去重已在 MonitorRuleEngine 做过, 这里只负责转发。
                self._maybe_send_system_notifications(all_alerts)

            # Webhook 推送 (飞书等外部 IM, 由规则 webhook_channels 指定渠道)。
            # 紧随系统通知, 同样静默降级不阻断主流程。
            if rule_events:
                self._maybe_send_webhook(rule_events, engine)

            # 模拟盘钩子: 与监控评估同频 —— ① 用同一份实时快照撮合 pending 即时单;
            # ② rule_events 喂给自动跟单规则触发自动下单。逐账户执行 (账户间规则与订单隔离)。
            # ETF 可独立报价。集合竞价窗口仍可提交策略单，连续竞价才撮合即时单。
            etf_ready = etf_snapshot is not None and not etf_snapshot.is_empty()
            if self._app_state is not None and (stock_ready or etf_ready or paper_watch_events):
                try:
                    from app.strategy import paper_auto
                    data_dir = self._app_state.repo.store.data_dir
                    snapshot = dict(zip(
                        enriched_today["symbol"].to_list(),
                        enriched_today["raw_close"].to_list(),
                        strict=False,
                    )) if stock_ready else {}
                    refs, stamps = {}, {}
                    if stock_ready and "quote_ts" in enriched_today.columns:
                        stamps.update(zip(enriched_today["symbol"], enriched_today["quote_ts"], strict=True))
                    if etf_ready and {"symbol", "date", "close", "quote_ts"} <= set(etf_snapshot.columns):
                        from app.services.quote_freshness import QuoteFreshness

                        freshness = QuoteFreshness(now=cn_now(), interval=self._interval)
                        now_ms = int(freshness.now.timestamp() * 1000)
                        fresh = etf_snapshot.filter(
                            (pl.col("date") == freshness.now.date())
                            & pl.col("quote_ts").is_between(now_ms - freshness.max_age_ms, now_ms)
                        )
                        snapshot.update(zip(fresh["symbol"], fresh["close"], strict=True))
                        stamps.update(zip(fresh["symbol"], fresh["quote_ts"], strict=True))
                        if "prev_close" in fresh.columns:
                            refs = dict(zip(fresh["symbol"], fresh["prev_close"], strict=True))
                    paper_events: list[dict] = []
                    for acc_id in paper.list_account_ids(data_dir):
                        if in_continuous and snapshot:
                            paper_events.extend(paper.evaluate_intraday(
                                data_dir, snapshot, account_id=acc_id, reference_prices=refs, quote_times=stamps,
                                stock_bars=daily_df if stock_ready else None,
                            ))
                        feed = rule_events + paper_watch_events
                        if feed:
                            created = paper_auto.on_rule_events(data_dir, feed, account_id=acc_id)
                            paper_events.extend(paper_auto.auto_order_events(created, account_id=acc_id))
                    # 成交/自动跟单下单推送 (V3): 复用监控中心既有管道 —— SSE toast /
                    # 语音 (前端按 source 拼文案) / 系统通知 / alert_store 留痕 /
                    # Webhook。全部静默降级。
                    if paper_events:
                        self._broadcast_alerts(paper_events)
                        try:
                            from app.services import alert_store
                            alert_store.append_many(data_dir, paper_events)
                        except Exception as e:  # noqa: BLE001
                            logger.warning("模拟盘成交留痕失败: %s", e)
                        self._maybe_send_system_notifications(paper_events)
                        self._maybe_send_paper_webhook(
                            paper_events, enriched_today, quote_extra)
                except Exception as e:
                    logger.warning("模拟盘钩子失败 (不影响监控): %s", e)

        except Exception as e:  # noqa: BLE001
            logger.warning("监控评估失败: %s", e)

    def _format_extension_notifications(self, events: list[dict]) -> list[dict]:
        """Apply optional copy formatters after evaluation and before every output channel."""
        registry = (
            getattr(self._app_state, "extension_registry", None)
            if self._app_state is not None
            else None
        )
        if registry is None or not registry.has_notification_formatters:
            return events

        from app.extensions.contracts import (
            BACKEND_EXTENSION_API_VERSION,
            NotificationFormatContext,
        )

        formatted_events: list[dict] = []
        for event in events:
            formatted = dict(event)
            context = NotificationFormatContext(
                api_version=BACKEND_EXTENSION_API_VERSION,
            )
            for registered in registry.notification_formatters():
                try:
                    message = registered.implementation.format_message(dict(formatted), context)
                    if not isinstance(message, str):
                        raise TypeError("notification formatter must return str")
                    formatted["message"] = message
                except Exception as exc:
                    logger.warning(
                        "notification formatter failed %s: %s",
                        registered.implementation_id,
                        exc,
                    )
            formatted_events.append(formatted)
        return formatted_events

    def _enrich_alerts_ext(self, alerts: list[dict]) -> None:
        """就地给告警事件按 symbol 追加行业/概念 ext 字段。

        读 preferences.get_monitor_ext_fields() 取字段配置, 用 screener._load_ext_value_maps
        (带 parquet mtime 缓存) 富化。富化失败静默降级 (告警照常推送, 只是没标签)。
        每条事件新增 {configId}__{fieldName} 键 (与 watchlist/screener 输出约定一致)。
        """
        if not alerts or not self._app_state or self._repo is None:
            return
        try:
            from app.services import preferences
            fields = preferences.get_monitor_ext_fields()
            # 新结构 {field, maxTags, hiddenIndices}, 后端只需 .field
            parts = []
            for key in ("concept", "industry"):
                item = fields.get(key)
                if isinstance(item, dict) and item.get("field"):
                    parts.append(item["field"])
                elif isinstance(item, str) and item:
                    parts.append(item)  # 兼容旧格式
            if not parts:
                return
            ext_columns = ",".join(parts)
            from app.api.screener import _load_ext_value_maps
            value_maps = _load_ext_value_maps(self._repo, ext_columns)
            if not value_maps:
                return
            for ev in alerts:
                sym = ev.get("symbol")
                if not sym:
                    continue
                for out_col, vmap in value_maps.items():
                    ev[out_col] = vmap.get(str(sym))
        except Exception as e:  # noqa: BLE001
            logger.debug("告警 ext 富化失败 (不影响推送): %s", e)

    def _inject_intraday_signals(self, enriched: pl.DataFrame, engine, asset_type: str) -> pl.DataFrame:
        """每分钟为分时信号规则批量获取一次数据并注入临时布尔列。"""
        get_symbols = getattr(engine, "intraday_signal_symbols", None)
        if not callable(get_symbols):
            return enriched
        symbols = get_symbols(asset_type)
        if not symbols:
            return enriched

        now = cn_now()
        bucket = now.strftime("%Y%m%d%H%M")
        if self._intraday_signal_bucket.get(asset_type) == bucket:
            return self._intraday_signal_evaluator.inject(enriched, [])
        self._intraday_signal_bucket[asset_type] = bucket

        from app.services.kline_sync import (
            fetch_intraday_monitor_batch,
            intraday_monitor_support,
        )

        capset = getattr(self._app_state, "capabilities", None)

        # 全量分钟健康时股票读本地分区 (服务按间隔持续落盘, 与 API 同一列契约),
        # 免去每分钟 bucket 一次的全量 API 拉取; ETF 不在服务 universe 内,
        # 本地读空/异常回落原 API 路径 (含能力与上限检查)
        minute_df = pl.DataFrame()
        if asset_type == "stock":
            svc = getattr(self._app_state, "minute_refresh", None) if self._app_state else None
            if svc is not None and svc.is_healthy() and self._repo is not None:
                try:
                    minute_df = self._repo.get_minute_batch(sorted(symbols), cn_today())
                except Exception as e:  # 本地读异常回落 API
                    logger.warning("分时信号本地读失败, 回退 API 路径: %s", e)
                    minute_df = pl.DataFrame()
        if minute_df.is_empty():
            support = intraday_monitor_support(capset)
            if not support["available"] or len(symbols) > int(support["max_symbols"]):
                return self._intraday_signal_evaluator.inject(enriched, [])
            minute_df = fetch_intraday_monitor_batch(sorted(symbols), capset, now=now)
        prev_close: dict[str, float] = {}
        available_cols = set(enriched.columns)
        for row in enriched.filter(pl.col("symbol").is_in(sorted(symbols))).iter_rows(named=True):
            symbol = str(row.get("symbol") or "")
            reference = row.get("prev_close") if "prev_close" in available_cols else None
            if reference is None and "close" in available_cols and "change_pct" in available_cols:
                close = row.get("close")
                change_pct = row.get("change_pct")
                if close is not None and change_pct is not None and float(change_pct) > -1:
                    reference = float(close) / (1.0 + float(change_pct))
            if symbol and reference is not None:
                prev_close[symbol] = float(reference)

        signals = self._intraday_signal_evaluator.evaluate(
            minute_df,
            symbols=symbols,
            prev_close=prev_close,
            asset_type=asset_type,
            now=now,
            signals=self._load_intraday_signal_defs(),
        )
        return self._intraday_signal_evaluator.inject(enriched, signals)

    def _load_intraday_signal_defs(self) -> list[dict]:
        """加载自定义盘中信号定义(带指纹缓存); 失败时退化为仅内置 4 信号。"""
        try:
            from app.strategy import custom_signals

            return custom_signals.load_intraday_all(self._repo.store.data_dir)
        except Exception as e:
            logger.warning("load intraday signal defs failed: %s", e)
            return []

    @staticmethod
    def _continuous_session_start_ms() -> float:
        """当前连续竞价时段的起点 (北京时间 9:30 或 13:00) 的 epoch 毫秒。"""
        now = cn_now()
        start_time = dt_time(13, 0) if now.time() >= dt_time(13, 0) else dt_time(9, 30)
        return datetime.combine(now.date(), start_time, tzinfo=now.tzinfo).timestamp() * 1000.0

    def _update_volume_delta(self, stock_records: list[dict], fetched_at_ms: float) -> None:
        """全市场相邻两次快照的股票累计成交量差值 (手), 供 volume_delta 规则。

        - prev 每轮都更新 (含非连续竞价时段); 差值只在连续竞价时段内计算
        - 开盘保护: prev 早于本时段起点 (9:30/13:00) 时本轮差值无效 -- 避免
          9:25 集合竞价撮合量 / 午休缺口被当成"突然放量"
        - cur < prev (数据源重置/口径跳变) 的个股丢弃差值; 跨交易日清空
        """
        today = cn_today()
        if self._prev_volume_date != today:
            self._prev_stock_volume = None
            self._prev_volume_fetched_at = None
            self._prev_volume_date = today
            self._volume_delta = {}

        cur: dict[str, tuple[float, float | None]] = {}
        for r in stock_records:
            sym = r.get("symbol")
            vol = r.get("volume")
            amt = r.get("amount")
            if not sym or type(vol) not in (int, float) or not math.isfinite(vol) or vol < 0:
                continue
            # 缺成交额仍可比较成交量，但不能把缺失当成累计成交额为零。
            valid_amount = type(amt) in (int, float) and math.isfinite(amt) and amt >= 0
            cur[str(sym)] = (float(vol), float(amt) if valid_amount else None)

        prev = self._prev_stock_volume
        prev_ts = self._prev_volume_fetched_at
        if (
            prev is not None
            and prev_ts is not None
            and self._is_continuous_trading()
            and prev_ts >= self._continuous_session_start_ms()
        ):
            delta = {}
            for sym, (volume, amount) in cur.items():
                old = prev.get(sym)
                if old is None or volume <= old[0]:
                    continue
                change = None
                if amount is not None and old[1] is not None:
                    if amount < old[1]:
                        continue
                    change = amount - old[1]
                delta[sym] = (volume - old[0], change)
            self._volume_delta = delta
            self._volume_delta_span_s = max((fetched_at_ms - prev_ts) / 1000.0, 0.001)
        else:
            self._volume_delta = {}

        self._prev_stock_volume = cur
        self._prev_volume_fetched_at = fetched_at_ms

    def _inject_volume_delta(self, enriched_today: pl.DataFrame) -> pl.DataFrame:
        """把最近一轮快照差值作为临时列注入 enriched 副本。

        _volume_delta (手) / _volume_delta_amount (元) / _volume_delta_span (秒, 快照间隔)。
        无有效差值 (首轮/开盘保护/暂停后恢复) 时返回原 df, 规则安全降级不触发。
        """
        enriched_today = enriched_today.drop(
            "_volume_delta", "_volume_delta_amount", "_volume_delta_span", strict=False,
        )
        try:
            delta = self._volume_delta
            if not delta:
                return enriched_today
            span = self._volume_delta_span_s
            delta_df = pl.DataFrame({
                "symbol": list(delta.keys()),
                "_volume_delta": [v for v, _ in delta.values()],
                "_volume_delta_amount": [a for _, a in delta.values()],
                "_volume_delta_span": [span] * len(delta),
            })
            return enriched_today.join(delta_df, on="symbol", how="left")
        except Exception as e:  # noqa: BLE001
            logger.debug("快照差值注入失败 (volume_delta 规则将不触发): %s", e)
            return enriched_today

    def _inject_sealed_vol(self, enriched_today: pl.DataFrame, enriched_date) -> pl.DataFrame:
        """从 depth_service 取封单量, 作为临时列 _sealed_vol 注入 enriched 副本。

        涨停封单(买一量) + 跌停封单(卖一量)合并, 供 ladder 规则评估。
        depth 未就绪时返回原 df (不注入, ladder 规则安全降级不触发)。
        """
        columns = ["_sealed_vol", "_sealed_direction"]
        enriched_today = enriched_today.drop(columns, strict=False)
        try:
            depth_svc = getattr(self._app_state, "depth_service", None)
            if not depth_svc:
                return enriched_today
            # enriched_date 可能是 date 或字符串, 统一为 date
            from datetime import date as date_cls
            target_date = enriched_date if isinstance(enriched_date, date_cls) else date_cls.fromisoformat(str(enriched_date))
            # 两个方向的 map 都包含全部标的，普通买一/卖一有量不代表已经封板。
            sealed = []
            for direction in ("up", "down"):
                snapshot = depth_svc.get_sealed_map(target_date, is_down=direction == "down")
                for sym, info in snapshot.items():
                    if info and info.get("sealed") is True and (info.get("vol") or 0) > 0:
                        sealed.append((sym, info["vol"], direction))
            if not sealed:
                return enriched_today
            sealed_df = pl.DataFrame(sealed, schema=["symbol", *columns], orient="row")
            return enriched_today.join(sealed_df, on="symbol", how="left")
        except Exception as e:  # noqa: BLE001
            logger.debug("封单注入失败 (ladder 规则将不触发): %s", e)
            return enriched_today

    def _maybe_send_webhook(self, rule_events: list[dict], engine) -> None:
        """把告警通过 Webhook 推送到外部 IM (由规则 webhook_channels 指定渠道)。

        - 飞书 / 企业微信 / 第三方 Webhook / 邮件均按规则独立选择
        - 仅推送 webhook_channels 非空的规则触发的告警, 且只投递被勾选的渠道
        - 失败静默, 不阻断主流程
        - 去重: 复用 MonitorRuleEngine 的 cooldown, 此处不重复去重

        注意: 用 rule_events (含 rule_id) 而非重建后的 all_alerts,
        以便反查引擎规则判断是否启用推送。
        """
        try:
            from app import secrets_store
            from app.services import email_adapter, preferences, webhook_adapter

            feishu_map = {
                item["id"]: item
                for item in preferences.get_feishu_webhooks()
                if item.get("url")
            }
            wecom_url = preferences.get_wecom_webhook_url()
            custom_url = preferences.get_custom_webhook_url()
            custom_secret = secrets_store.get_custom_webhook_secret()
            email_config = preferences.get_email_smtp_config()
            email_password = secrets_store.get_email_smtp_password()
            if not any((feishu_map, wecom_url, custom_url, email_adapter.is_configured(email_config))):
                return

            registry = getattr(getattr(self, "_app_state", None), "extension_registry", None)
            repo = getattr(self, "_repo", None)
            card_formatters = (
                registry.feishu_card_formatters()
                if feishu_map and registry is not None and repo is not None else ()
            )

            # 反查规则, 过滤出启用推送的事件
            rules = engine.rules if engine is not None else {}
            enqueued = 0
            for ev in rule_events:
                rule = rules.get(ev.get("rule_id"))
                # webhook_channels 指定本规则需要投递的外部渠道。
                # 空列表 = 该规则不推送。仅推送「渠道已选 + 对应地址已配置」的组合。
                channels = rule.get("webhook_channels") if rule else None
                if not channels:
                    continue
                selected_channels = list(dict.fromkeys(channels))
                source = ev.get("source", "")
                source_label = SOURCE_LABELS.get(source, source or "通知")
                symbol = ev.get("symbol") or ""
                name = ev.get("name") or ""
                message = ev.get("message") or ""
                title = source_label
                body = f"{symbol} {name} {message}".strip() if symbol else (message or name)
                # 补上触发时的现价/涨跌幅, 让推送可执行 (止损到底触发在哪个价位)
                body = _body_with_quote(body, ev)
                # 提交到独立线程池, 不阻塞行情轮询线程 (webhook 慢/重试不拖累实时行情+告警)。
                # 按渠道独立投递: 只投递同时“已勾选 + 已配置”的渠道 (支持同规则多飞书群)。
                # 应用内 alerts.jsonl 记录与 SSE 已在前面完成, 不依赖 webhook 成败,
                # 失败由 webhook_adapter 记 WARNING(可见)。
                for ch in selected_channels:
                    if not preferences.is_feishu_channel(ch):
                        continue
                    target = feishu_map.get(ch)
                    if not target:
                        continue
                    f_url = target["url"]
                    f_secret = target.get("secret", "")
                    if card_formatters:
                        context = FeishuCardContext(BACKEND_EXTENSION_API_VERSION, repo.store.data_dir)
                        _WEBHOOK_EXECUTOR.submit(
                            _deliver_feishu_alert, f_url, title, body, f_secret, ev, context, card_formatters,
                        )
                    else:
                        _WEBHOOK_EXECUTOR.submit(webhook_adapter.send_feishu, f_url, title, body, f_secret)
                    enqueued += 1
                if wecom_url and "wecom" in selected_channels:
                    _WEBHOOK_EXECUTOR.submit(webhook_adapter.send_wecom, wecom_url, title, body)
                    enqueued += 1
                if custom_url and "custom" in selected_channels:
                    # 合批标的供飞书卡片使用，第三方 webhook 沿用既有事件字段。
                    custom_event = {key: value for key, value in ev.items() if key != "strategy_members"}
                    _WEBHOOK_EXECUTOR.submit(
                        webhook_adapter.send_custom,
                        custom_url,
                        title,
                        body,
                        "monitor_alert",
                        custom_event,
                        custom_secret,
                    )
                    enqueued += 1
                if email_adapter.is_configured(email_config) and "email" in selected_channels:
                    _WEBHOOK_EXECUTOR.submit(
                        email_adapter.send_email,
                        email_config,
                        email_password,
                        title,
                        body,
                    )
                    enqueued += 1
            if enqueued:
                logger.info("Webhook 已提交 %d 条 (异步投递, 按渠道独立投递, 失败记 WARNING)", enqueued)
        except Exception as e:  # noqa: BLE001
            logger.warning("Webhook 提交异常 (不影响告警主流程): %s", e)

    def _maybe_send_paper_webhook(
        self,
        events: list[dict],
        enriched_today: pl.DataFrame | None = None,
        quote_extra: pl.DataFrame | None = None,
    ) -> None:
        """模拟盘成交 → 已配置的飞书/企业微信/自定义 Webhook (异步投递, 失败静默)。

        与监控规则的按规则勾选不同: 成交事件无规则载体, 渠道地址已配置即投递。
        模拟盘成交低频 (手动 + cooldown 规则), 刷屏风险低。

        正文补全: 事件本身只有 symbol/message/rule_id, 推送里看不出「哪只票、
        什么策略触发、当时什么价位」。这里用本轮 enriched 快照补名称与涨跌幅、
        用监控规则补策略名, 让收到的人不用回应用里翻。
        """
        try:
            from app import secrets_store
            from app.services import email_adapter, preferences, webhook_adapter

            # 独立开关 + 多选渠道: 模拟盘成交不经规则的 webhook_channels 勾选,
            # 只受 paper_webhook_enabled 总开关与 paper_webhook_channels 勾选控制。
            if not preferences.get_paper_webhook_enabled():
                return

            paper_channels = preferences.get_paper_webhook_channels()
            if not paper_channels:
                return

            feishu_map = {
                item["id"]: item
                for item in preferences.get_feishu_webhooks()
                if item.get("url")
            }
            wecom_url = preferences.get_wecom_webhook_url()
            custom_url = preferences.get_custom_webhook_url()
            custom_secret = secrets_store.get_custom_webhook_secret()
            email_config = preferences.get_email_smtp_config()
            email_password = secrets_store.get_email_smtp_password()
            email_ready = email_adapter.is_configured(email_config)

            selected_feishu = [
                feishu_map[ch] for ch in paper_channels
                if preferences.is_feishu_channel(ch) and ch in feishu_map
            ]
            use_wecom = bool(wecom_url and "wecom" in paper_channels)
            use_custom = bool(custom_url and "custom" in paper_channels)
            use_email = bool(email_ready and "email" in paper_channels)
            if not any((selected_feishu, use_wecom, use_custom, use_email)):
                return

            # 名称: symbol → name (维表 memo, 不做 iter_rows 重建)
            name_map: dict[str, str] = {}
            if self._app_state is not None:
                try:
                    name_map = _monitor_name_map(self._app_state.repo)
                except Exception as e:  # noqa: BLE001
                    logger.debug("模拟盘推送取名称失败 (不影响推送): %s", e)

            # 涨跌幅: 优先用本轮实时补充字段, 缺失时用 enriched 的 close/raw_close 兜底
            pct_map: dict[str, float] = {}
            if quote_extra is not None and not quote_extra.is_empty() \
                    and "change_pct" in quote_extra.columns:
                pct_map = {
                    str(s): float(v) for s, v in zip(
                        quote_extra["symbol"].to_list(),
                        quote_extra["change_pct"].to_list(), strict=False,
                    ) if v is not None
                }
            price_map: dict[str, float] = {}
            if enriched_today is not None and not enriched_today.is_empty():
                cols = set(enriched_today.columns)
                if "close" in cols:
                    price_map = {
                        str(s): float(v) for s, v in zip(
                            enriched_today["symbol"].to_list(),
                            enriched_today["close"].to_list(), strict=False,
                        ) if v is not None
                    }

            # 策略名: rule_id → 监控规则名 (规则里同时有 strategy_id)
            rule_name_map: dict[str, str] = {}
            engine = getattr(self._app_state, "monitor_engine", None) if self._app_state else None
            if engine is not None:
                for rid, rule in list(getattr(engine, "rules", {}).items()):
                    label = str(rule.get("name") or "").strip()
                    if label:
                        rule_name_map[str(rid)] = label

            enqueued = 0
            for ev in events:
                symbol = str(ev.get("symbol") or "")
                # 优先用事件自带的展示字段 (paper_auto 在触发时已把名称/涨跌/规则名
                # 带出来, 异步投递时也不会过期); 老事件缺字段时回退到本轮行情快照。
                name = str(ev.get("name") or "").strip() or name_map.get(symbol, "")
                message = str(ev.get("message") or "")
                rule_name = str(ev.get("rule_name") or "").strip()
                if not rule_name:
                    rule_name = rule_name_map.get(str(ev.get("rule_id") or ""), "")

                parts = [f"{symbol} {name}".strip() if name else symbol, message]
                if rule_name:
                    parts.append(f"策略「{rule_name}」")
                body = " · ".join(p for p in parts if p)
                # 现价/涨跌幅 (沿用监控推送同一格式化, 避免两套口径)
                body = _body_with_quote(body, {
                    "price": ev.get("price") if ev.get("price") is not None else price_map.get(symbol),
                    "change_pct": (
                        ev.get("change_pct") if ev.get("change_pct") is not None
                        else pct_map.get(symbol)
                    ),
                })

                for target in selected_feishu:
                    _WEBHOOK_EXECUTOR.submit(
                        webhook_adapter.send_feishu,
                        target["url"],
                        "模拟盘成交",
                        body,
                        target.get("secret", ""),
                    )
                    enqueued += 1
                if use_wecom:
                    _WEBHOOK_EXECUTOR.submit(webhook_adapter.send_wecom, wecom_url, "模拟盘成交", body)
                    enqueued += 1
                if use_custom:
                    _WEBHOOK_EXECUTOR.submit(
                        webhook_adapter.send_custom, custom_url, "模拟盘成交", body, "paper_fill", ev, custom_secret)
                    enqueued += 1
                if use_email:
                    _WEBHOOK_EXECUTOR.submit(
                        email_adapter.send_email,
                        email_config,
                        email_password,
                        "模拟盘成交",
                        body,
                    )
                    enqueued += 1
            if enqueued:
                logger.info("模拟盘 Webhook 已提交 %d 条 (异步投递, 失败记 WARNING)", enqueued)
        except Exception as e:  # noqa: BLE001
            logger.warning("模拟盘 Webhook 提交异常 (不影响主流程): %s", e)

    def _maybe_send_system_notifications(self, all_alerts: list[dict]) -> None:
        """把告警转发到操作系统通知中心 (由 preferences 开关控制)。

        - 开关关闭: 直接返回
        - 开关开启: 逐条发系统通知; 失败静默, 不阻断主流程
        - 去重: 复用 MonitorRuleEngine 的 cooldown, 此处不重复去重
        - 批量策略事件 (symbol="") 聚合为一条通知, 避免刷屏
        - 投递在专用线程池执行 (subprocess 每条最长 5s), 不阻塞行情轮询线程
        """
        try:
            from app.services import preferences

            if not preferences.get_system_notify_enabled():
                return

            for ev in all_alerts:
                # 通知标题: 用 source 分类 (策略/信号/价格/异动)
                source = ev.get("source", "")
                source_label = SOURCE_LABELS.get(source, source or "通知")

                name = ev.get("name") or ""
                symbol = ev.get("symbol") or ""
                message = ev.get("message") or ""

                # 正文: 优先用现成 message, 拼上 symbol/name 让用户一眼定位
                if symbol:
                    body = f"{symbol} {name} {message}".strip()
                else:
                    body = message or name
                # 补上触发时的现价/涨跌幅 (日期提醒无行情, 自然为空)
                body = _body_with_quote(body, ev)

                title = f"TickFlow · {source_label}"
                _SYSNOTIFY_EXECUTOR.submit(_deliver_system_notify, title, body)
        except Exception as e:  # noqa: BLE001
            logger.debug("系统通知发送异常 (不影响告警主流程): %s", e)

    @staticmethod
    def _get_strategy_monitor():
        """获取 StrategyMonitorService — 不再使用, 改用 _app_state 注入。"""
        return None

    # ================================================================
    # enriched 增量计算
    # ================================================================

    @staticmethod
    def _live_history_files(root: Path, today: date) -> tuple:
        # Daily storage uses date partitions. Probe only the existing 150-day
        # warmup horizon, so old years and today's repeated writes cost no scan.
        files = []
        for offset in range(150, 0, -1):
            folder = root / f"date={today - timedelta(days=offset)}"
            for path in sorted(folder.glob("*.parquet")):
                try:
                    stat = path.stat()
                except FileNotFoundError:
                    continue
                files.append((str(path), stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino))
        return tuple(files)

    def _etf_live_history(self, today: date, columns: list[str]) -> pl.DataFrame | None:
        return self._cached_live_history("kline_etf_daily", "_etf_history_cache", today, columns)

    def _index_live_history(self, today: date, columns: list[str]) -> pl.DataFrame | None:
        # 指数没有递推状态, 每轮都走全量重算; 历史窗口盘中不变, 按文件指纹缓存避免每轮重扫 150 天磁盘。
        return self._cached_live_history("kline_index_daily", "_index_history_cache", today, columns)

    def _cached_live_history(
        self, table: str, cache_attr: str, today: date, columns: list[str],
    ) -> pl.DataFrame | None:
        root = self._repo.store.data_dir / table
        files = self._live_history_files(root, today)
        if not files:
            setattr(self, cache_attr, None)
            return None  # Preserve the original empty-history fallback.
        key = (str(root), today, tuple(columns), files)
        cached = getattr(self, cache_attr)
        if cached is not None and cached[0] == key:
            return cached[1]
        frame = guarded_collect(
            scan_daily_parquet([entry[0] for entry in files], glob=False)
            .select(columns)
            .filter((pl.col("date") >= today - timedelta(days=150)) & (pl.col("date") != today))
            .sort(["symbol", "date"]),
            priority="background",
        )
        # Cache only the immutable input. Prices and indicators still use the current snapshot.
        setattr(self, cache_attr, None)
        if frame.estimated_size() <= 64 * 1024**2 and files == self._live_history_files(root, today):
            setattr(self, cache_attr, (key, frame))
        return frame

    def _flush_live_enriched(
        self, daily_df: pl.DataFrame, quote_extra: pl.DataFrame | None = None,
        asset_type: str = "stock", merge: bool = False, *, persist: bool = True,
    ) -> None:
        """增量计算今天的 enriched: 用昨天的递推状态 + 今天 OHLCV → 只算今天 5500 行。

        quote_extra: API 直接提供的补充字段 (prev_close, change_pct 等),
                     不写 daily, 直接传给 compute_enriched_today 避免重复计算。
        """
        try:
            today = cn_today()
            t0 = time.perf_counter()

            # 历史预热会等待重任务资源位，行情线程只读缓存，未就绪时继续计算本轮报价。
            live_agg = pl.DataFrame()
            if asset_type == "stock":
                live_agg = self._repo.get_live_agg(refresh=False)
                prev_enriched, prev_date = self._repo.get_enriched_latest(refresh=False)
                if live_agg.is_empty() and self._running:
                    self._repo.start_enriched_warmup(retry_after=_ENRICHED_WARMUP_RETRY_S)
            else:
                prev_enriched, prev_date = self._repo.get_enriched_latest_asset(asset_type)

            use_incremental = (
                asset_type == "stock"
                and not live_agg.is_empty()
                and not prev_enriched.is_empty()
                and prev_date is not None
            )

            if use_incremental:
                from app.indicators.pipeline import compute_enriched_today
                from app.market_time import trading_minutes_elapsed, trading_minutes_elapsed_from_ts
                instruments = self._repo.get_instruments()
                # 将 API 直接提供的补充字段 JOIN 到 daily_df
                today_ohlcv = daily_df
                if quote_extra is not None and not quote_extra.is_empty():
                    today_ohlcv = daily_df.join(quote_extra, on="symbol", how="left")
                # 量比时间折算: 优先用行情 quote_ts (真实成交时间), 缺失则兜底服务端时间
                elapsed_minutes: float | None = None
                if "quote_ts" in daily_df.columns and not daily_df.is_empty():
                    valid_ts = daily_df["quote_ts"].drop_nulls()
                    if not valid_ts.is_empty():
                        elapsed_minutes = trading_minutes_elapsed_from_ts(valid_ts.median())
                if elapsed_minutes is None:
                    elapsed_minutes = trading_minutes_elapsed()
                enriched_today = compute_enriched_today(
                    live_agg=live_agg,
                    prev_enriched=prev_enriched,
                    today_ohlcv=today_ohlcv,
                    instruments=instruments,
                    elapsed_minutes=elapsed_minutes,
                )
                if enriched_today.is_empty():
                    logger.warning("增量计算结果为空, 回退到全量计算")
                    use_incremental = False

            # ---- 全量回退路径 ----
            if not use_incremental:
                from datetime import timedelta

                from app.indicators.pipeline import compute_enriched
                from app.repository import _live_agg_window_start

                logger.info("enriched 全量计算 (live_agg=%s, 上次日期=%s)",
                            "ok" if not live_agg.is_empty() else "空", prev_date)

                cutoff = today - timedelta(days=90)
                table = {"etf": "kline_etf_daily", "index": "kline_index_daily"}.get(asset_type, "kline_daily")
                daily_glob = parquet_glob(self._repo.store.data_dir / table)
                ohlcv_cols = ["symbol", "date", "open", "high", "low", "close", "volume", "amount", "quote_ts"]
                hist_df = (
                    self._etf_live_history(today, ohlcv_cols) if asset_type == "etf"
                    else self._index_live_history(today, ohlcv_cols) if asset_type == "index"
                    else None
                )
                if hist_df is None:
                    hist_df = guarded_collect(
                        scan_daily_parquet(daily_glob)
                        # 多读一段自然日, 再按交易日计数确定窗口起点 (长假前后 90 个自然日不足 60 个交易日)
                        .filter(pl.col("date") >= cutoff - timedelta(days=60))
                        .select(ohlcv_cols)
                        .sort(["symbol", "date"]),
                        priority="background",
                    )
                daily_ohlcv = daily_df.select([c for c in ohlcv_cols if c in daily_df.columns])
                full_df = daily_ohlcv
                if not hist_df.is_empty():
                    hist_cols = [c for c in ohlcv_cols if c in hist_df.columns]
                    hist_df = hist_df.select(hist_cols).filter(pl.col("date") != today)
                    # 与股票盘中递推窗口同口径: 至少覆盖 60 个交易日。
                    window_start = _live_agg_window_start(hist_df["date"], today, cutoff)
                    hist_df = hist_df.filter(pl.col("date") >= window_start)
                    full_df = pl.concat([hist_df, daily_ohlcv], how="diagonal_relaxed")
                full_df = full_df.sort(["symbol", "date"])

                factor_dir = {"stock": "adj_factor", "etf": "adj_factor_etf"}.get(asset_type)
                factor_path = self._repo.store.data_dir / factor_dir / "all.parquet" if factor_dir else None
                factors = pl.DataFrame()
                if factor_path and factor_path.exists():
                    try:
                        factors = pl.read_parquet(factor_path, glob=False)
                    except Exception as e:  # noqa: BLE001
                        # fail-visible: 复权因子读失败继续算会让本轮 enriched 以
                        # 不复权口径落盘并进缓存, 后续增量轮以此为基准 — 必须留痕
                        logger.warning(
                            "%s 复权因子读取失败, 本轮 enriched 退化为不复权口径: %s",
                            asset_type, e,
                        )
                instruments = self._repo.get_instruments() if asset_type == "stock" else None
                if asset_type == "etf":
                    # 盘中限价由当日标的与规则确定，不依赖整张股票维表或无日期的旧限价。
                    instruments = daily_ohlcv.select("symbol").unique()

                enriched_full = compute_enriched(
                    full_df,
                    factors=factors,
                    instruments=instruments,
                    historical_shares=(
                        self._repo.get_historical_shares()
                        if asset_type == "stock"
                        else None
                    ),
                )
                # momentum_3d 不在指标全集里, 但 deviate_3d 需要; 多日帧上 shift 补算
                enriched_full = enriched_full.sort(["symbol", "date"]).with_columns(
                    (pl.col("close") / pl.col("close").shift(3).over("symbol") - 1).alias("momentum_3d")
                )
                enriched_today = enriched_full.filter(pl.col("date") == today)

            if enriched_today.is_empty():
                return

            # 异动偏离列: 盘中路径不经过 _refresh_enriched 冷刷新,
            # 需在此附着 (基准 = 历史帧 + 指数实时外推), 否则盘中异动列表为空
            if asset_type == "stock":
                from app.indicators.pipeline import attach_deviation_columns_today
                try:
                    index_quotes = self.get_index_quotes()
                except Exception:  # noqa: BLE001 — 指数数据不可用时仍发布行情
                    logger.debug("指数行情暂不可用，跳过实时偏离值参照", exc_info=True)
                    index_quotes = None
                enriched_today = attach_deviation_columns_today(
                    enriched_today, self._repo.store.data_dir, index_quotes
                )

            write = self._repo.merge_live_enriched_asset if merge else self._repo.flush_live_enriched_asset
            if persist:
                write(asset_type, enriched_today)
            else:
                from app.indicators.pipeline import ENRICHED_STORAGE_COLS

                write(asset_type, enriched_today, persist=False)
                storage = enriched_today.select(c for c in ENRICHED_STORAGE_COLS if c in enriched_today.columns)
                self._stage_live_write(asset_type, storage, merge=merge, enriched=True)

            elapsed = time.perf_counter() - t0
            mode_label = "增量" if use_incremental else "全量"
            logger.info("enriched %s: %d 只, %s, 耗时 %.0fms",
                        mode_label, len(enriched_today), today, elapsed * 1000)
        except Exception as e:  # noqa: BLE001
            logger.warning("enriched 计算失败: %s", e)
