"""Repository 层(§7.4)。

数据分层:
  - DuckDB 视图: 冷查询(统计、元数据、用户自定义SQL)
  - Polars 缓存: 热路径(enriched 最新日 ~5500行 + instruments ~5500行)
  - Polars scan_parquet: 分钟K/历史日K (predicate pushdown)

模块划分:
  - storage: 底层路径映射、原子替换与窗口辅助函数
  - store: DataStore (目录初始化 + DuckDB 内存视图)
  - duckdb_mixin / cache_mixin / daily_mixin / minute_mixin / writer_mixin / repair_mixin
"""
from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable
from datetime import date

import polars as pl

from app.enriched_generation import EnrichedGenerationSnapshot
from app.parquet import parquet_glob
from app.repository.cache_mixin import CacheMixin
from app.repository.daily_mixin import DailyQueryMixin
from app.repository.duckdb_mixin import DuckDBMixin
from app.repository.minute_mixin import MinuteQueryMixin, PendingStockMinutes
from app.repository.repair_mixin import RepairMixin
from app.repository.storage import (
    _ENRICHED_WARMUP_MAX_ATTEMPTS,
    _ENRICHED_WARMUP_PUBLISH_WAIT_SECONDS,
    _LIVE_AGG_WINDOW_BARS,
    _last_available_rows,
    _live_agg_window_start,
    _parquet_view_sql,
    _read_concurrency_env,
    daily_dirname,
    enriched_dirname,
    enriched_partition_dates,
    replace_with_retry,
)
from app.repository.store import DataStore
from app.repository.writer_mixin import WriterMixin, partition_write_lock


class KlineRepository(
    DuckDBMixin,
    CacheMixin,
    DailyQueryMixin,
    MinuteQueryMixin,
    WriterMixin,
    RepairMixin,
):
    """日 K / 分钟 K 的读写入口。"""

    def __init__(self, store: DataStore) -> None:
        self.store = store
        # DuckDB 读并发: cursor() 即同一内存库实例的独立连接 (MVCC 快照隔离,
        # 1.5.3 实测并发读+换视图零异常)。用信号量限制同时进行的扫描数, 取代
        # 原全局互斥 —— 同步期的长查询 (全视图扫描) 不再把交互读堵到超时。
        self._read_limiter = threading.Semaphore(_read_concurrency_env())
        # DDL (视图重建) 互斥: 并发 CREATE OR REPLACE VIEW 同名视图会抛
        # Catalog write-write conflict (1.5.3 实测), 必须串行; 与读不互斥。
        self._ddl_lock = threading.RLock()
        # 根连接运行期只作连接工厂, 不直接执行 SQL (跨线程共用一个
        # Connection 对象没有契约保证, cursor 各自独立)
        self._cursor_lock = threading.Lock()
        # 序列化 parquet 分区的读-改-写: 实时轮询线程、手动 refresh、盘后管道
        # 以及分红因子回填可能并发 merge/flush 同一分区文件, 无锁会互相覆盖丢数据;
        # 按数据目录共享可重入锁, 使跨组件写入在同一把锁内做指纹校验。
        self._write_lock = partition_write_lock(store.data_dir)
        self._pending_stock_minutes: PendingStockMinutes | None = None
        self._minute_reset_version = 0
        # 自选/详情定向补齐的最新行。只供展示回退，不能混入全市场当日策略快照。
        self._prepared_daily_lock = threading.Lock()
        self._prepared_daily: OrderedDict = OrderedDict()

        # ---- Polars 缓存 ----
        self._enriched_cache: pl.DataFrame | None = None       # 最新一天 (~5500行)
        self._enriched_cache_date: date | None = None
        self._live_agg_cache: pl.DataFrame | None = None       # 预计算聚合表 (~5500行)
        self._live_agg_cache_date: date | None = None
        self._live_agg_check_date: date | None = None          # 上次跨日校验时的 today (快路径节流)
        self._instruments_cache: pl.DataFrame | None = None
        self._name_map_cache: dict[str, str] | None = None
        self._historical_shares_cache: pl.DataFrame | None = None
        self._historical_shares_mtime_ns: int | None = None
        # 完整 enriched 历史 (含所有指标, 供 filter_history 策略使用)
        self._enriched_history_cache: pl.DataFrame | None = None  # ~100万行
        self._enriched_history_start: date | None = None
        self._enriched_history_generation: str | None = None
        self._enriched_history_snapshot: tuple[pl.DataFrame, EnrichedGenerationSnapshot] | None = None
        self._index_instruments_cache: pl.DataFrame | None = None
        self._etf_enriched_cache: pl.DataFrame | None = None
        self._etf_enriched_cache_date: date | None = None
        self._etf_live_agg_cache: pl.DataFrame | None = None
        self._etf_live_agg_cache_date: date | None = None
        self._etf_instruments_cache: pl.DataFrame | None = None
        # symbol 集合 memo (随对应 instruments 缓存失效): 供每请求资产分流用
        self._index_symbol_set_cache: set[str] | None = None
        self._etf_symbol_set_cache: set[str] | None = None
        self._index_enriched_cache: pl.DataFrame | None = None
        self._index_enriched_cache_date: date | None = None

        # ---- enriched 后台预热 ----
        # 启动时 compute_indicators (107万行, 低配机 50s+) 移出 lifespan 关键路径,
        # 推到 daemon 线程异步完成。预热期间 get_enriched_latest / get_live_agg
        # 返回空表 (上层优雅降级), 不触发同步重算 (否则会抵消异步化收益)。
        self._enriched_warming: bool = False
        self._warmup_thread: threading.Thread | None = None
        self._warmup_lock = threading.Lock()
        self._warmup_started_at: float | None = None
        # 预热完成后的回调 (lifespan 注入, 用于设置 app.state.indicators_ready)
        self._on_warmup_done: Callable[[], None] | None = None
        # parquet/instruments 同步刷新完成后的轻量回调；用于调度派生缓存预热。
        self._on_refresh_done: Callable[[], None] | None = None

        # parquet glob 路径
        self._enriched_glob = parquet_glob(store.data_dir / "kline_daily_enriched")
        self._index_enriched_glob = parquet_glob(store.data_dir / "kline_index_enriched")
        self._etf_enriched_glob = parquet_glob(store.data_dir / "kline_etf_enriched")
        self._inst_glob = parquet_glob(store.data_dir / "instruments")
        self._index_inst_glob = parquet_glob(store.data_dir / "instruments_index")
        self._etf_inst_glob = parquet_glob(store.data_dir / "instruments_etf")


__all__ = [
    "_ENRICHED_WARMUP_MAX_ATTEMPTS",
    "_ENRICHED_WARMUP_PUBLISH_WAIT_SECONDS",
    "_LIVE_AGG_WINDOW_BARS",
    "DataStore",
    "KlineRepository",
    "_last_available_rows",
    "_live_agg_window_start",
    "_parquet_view_sql",
    "_read_concurrency_env",
    "daily_dirname",
    "enriched_dirname",
    "enriched_partition_dates",
    "replace_with_retry",
]
