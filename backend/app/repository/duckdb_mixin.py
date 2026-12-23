"""DuckDB 并发查询、视图刷新与冷路径元数据查询。"""
from __future__ import annotations

import logging
import os
from datetime import date
from pathlib import Path

import duckdb
import polars as pl

from app.enriched_generation import (
    EnrichedGenerationSnapshot,
    bump_enriched_generation,
    get_enriched_generation,
    get_enriched_generation_snapshot,
)
from app.parquet import parquet_glob
from app.polars_guard import guarded_collect
from app.repository.storage import _parquet_view_sql, enriched_dirname

logger = logging.getLogger(__name__)


class DuckDBMixin:
    @property
    def db(self) -> duckdb.DuckDBPyConnection:
        return self.store.db

    def _new_cursor(self):
        """从根连接复制一个独立连接 (共享同一库实例, 创建开销极低)。"""
        with self._cursor_lock:
            return self.db.cursor()

    def execute_all(self, sql: str, params: list | None = None) -> list[tuple]:
        """并发安全的 SELECT → fetchall。

        cursor 是同一库实例的独立连接: 读与读并发、读与视图重建并发 (MVCC,
        运行中的查询继续用旧定义) 均安全; _read_limiter 只限制同时扫描数。
        """
        with self._read_limiter:
            cursor = self._new_cursor()
            try:
                return cursor.execute(sql, params or []).fetchall()
            finally:
                cursor.close()

    def execute_one(self, sql: str, params: list | None = None) -> tuple | None:
        """并发安全的 SELECT → fetchone。"""
        with self._read_limiter:
            cursor = self._new_cursor()
            try:
                return cursor.execute(sql, params or []).fetchone()
            finally:
                cursor.close()

    def refresh_view(self, name: str, glob: str) -> bool:
        """重建指向 parquet glob 的视图 (创建时绑定文件结构, 不读取全部数据行)。

        运行期所有视图重建必须走此方法, 不得直连 db.execute:
        - 并发重建同名视图抛 Catalog write-write conflict (1.5.3 实测),
          _ddl_lock 内互斥, 也修复了旧代码两处同步路径同时刷视图的静默失败;
        - 与读不互斥 (MVCC), 换视图期间查询不中断。
        """
        if not name.isidentifier():
            logger.warning("refresh view rejected, invalid name: %r", name)
            return False
        with self._ddl_lock:
            cursor = self._new_cursor()
            try:
                cursor.execute(_parquet_view_sql(name, glob))
                return True
            except Exception as e:  # noqa: BLE001 — 空目录/权限问题降级为警告, 与既有刷新行为一致
                logger.warning("refresh view %s failed: %s", name, e)
                return False
            finally:
                cursor.close()

    @staticmethod
    def _scan_date_partition_dirs(directory: Path | None) -> list[tuple[date, str]] | None:
        """返回纯按日分区目录内所有 (date, dir_path) 列表(降序); 遇非 date= 旧布局返回 None。"""
        if directory is None or not directory.exists():
            return None
        days: list[tuple[date, str]] = []
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    name = entry.name
                    if name.startswith("."):
                        continue
                    if entry.is_dir():
                        if not name.startswith("date="):
                            return None
                        try:
                            day = date.fromisoformat(name[5:])
                        except ValueError:
                            return None
                        days.append((day, entry.path))
                    elif name.endswith(".parquet"):
                        return None
        except OSError:
            return None
        days.sort(key=lambda item: item[0], reverse=True)
        return days

    def latest_minute_date(self, symbol: str, asset_type: str = "stock") -> date | None:
        # 优先按最新日期目录倒序探查最近 5 个分区 (活跃股首分区即命中, ~2ms);
        # 长期停牌/旧 symbol= 布局回退 DuckDB 视图扫描。
        store = getattr(self, "store", None)
        if getattr(store, "data_dir", None) is not None:
            dirs = self._scan_date_partition_dirs(self._minute_dir_for(asset_type))
            if dirs is not None:
                if not dirs:
                    return None
                for day, part_dir in dirs[:5]:
                    try:
                        with os.scandir(part_dir) as sub:
                            parts = [f.path for f in sub if f.name.endswith(".parquet") and f.is_file()]
                        if not parts:
                            continue
                        hit = guarded_collect(
                            pl.scan_parquet(parts, glob=False)
                            .select("symbol")
                            .filter(pl.col("symbol") == symbol)
                            .limit(1)
                        )
                        if not hit.is_empty():
                            return day
                    except Exception:  # noqa: BLE001
                        break

        # 注意: 必须走 execute_one (cursor+close)。直连 self.db.execute(...).fetchone()
        # 的未消费结果集会把首个分区 parquet 的句柄钉在共享连接上, Windows 下阻塞
        # 同步写入的 os.replace → 个股分时"补齐数据"500。
        table = "kline_etf_minute" if asset_type == "etf" else "kline_minute"
        try:
            row = self.execute_one(
                f"SELECT max(CAST(datetime AS DATE)) FROM {table} WHERE symbol = ?",
                [symbol],
            )
            if row and row[0]:
                return row[0] if isinstance(row[0], date) else date.fromisoformat(str(row[0]))
        except duckdb.CatalogException:
            pass
        return None

    def latest_minute_date_global(self) -> date | None:
        """全市场最近分钟K日期 (不分 symbol)。用于非交易日回退到上一交易日。"""
        try:
            row = self.execute_one(
                "SELECT max(CAST(datetime AS DATE)) FROM kline_minute",
            )
            if row and row[0]:
                return row[0] if isinstance(row[0], date) else date.fromisoformat(str(row[0]))
        except Exception:  # noqa: BLE001
            return None

    def earliest_daily_date(self) -> date | None:
        """本地日K数据的最早日期。"""
        try:
            res = self.execute_one(
                "SELECT min(date) FROM kline_daily",
            )
            if res and res[0]:
                d = res[0]
                return d if isinstance(d, date) else date.fromisoformat(str(d))
        except Exception:  # noqa: BLE001
            return None
        return None

    def earliest_minute_date(self) -> date | None:
        """本地分钟K数据的最早日期。"""
        try:
            res = self.execute_one(
                "SELECT min(CAST(datetime AS DATE)) FROM kline_minute",
            )
            if res and res[0]:
                d = res[0]
                return d if isinstance(d, date) else date.fromisoformat(str(d))
        except Exception:  # noqa: BLE001
            return None
        return None

    def list_minute_dates(self, start: date, end: date, asset_type: str = "stock") -> list[date]:
        """枚举 [start, end] 内存在的分钟K分区日 (目录名直读, 零 parquet 扫描)。

        分钟回测按交易日精确对日: 缺分区的日子由调用方显式跳过,
        不做"回退最近分区" (那是实盘策略的语义, 回放会串日)。
        """
        dirname = "kline_minute" if asset_type == "stock" else f"kline_{asset_type}_minute"
        minute_dir = self.store.data_dir / dirname
        if not minute_dir.exists():
            return []
        out: list[date] = []
        for entry in minute_dir.iterdir():
            if not (entry.is_dir() and entry.name.startswith("date=")):
                continue
            try:
                day = date.fromisoformat(entry.name[5:])
            except ValueError:
                continue
            if start <= day <= end:
                out.append(day)
        out.sort()
        return out

    def latest_daily_date(self) -> date | None:
        """本地日K数据的最新日期。"""
        store = getattr(self, "store", None)
        data_dir = getattr(store, "data_dir", None)
        if data_dir is not None:
            dirs = self._scan_date_partition_dirs(data_dir / "kline_daily")
            if dirs is not None:
                import pyarrow.parquet as pq

                for day, part_dir in dirs:
                    try:
                        with os.scandir(part_dir) as sub:
                            part_paths = [f.path for f in sub if f.name.endswith(".parquet") and f.is_file()]
                        if any(pq.read_metadata(p).num_rows > 0 for p in part_paths):
                            return day
                    except Exception:  # noqa: BLE001
                        break
                return None
        try:
            res = self.execute_one(
                "SELECT max(date) FROM kline_daily",
            )
            if res and res[0]:
                d = res[0]
                return d if isinstance(d, date) else date.fromisoformat(str(d))
        except Exception:  # noqa: BLE001
            return None
        return None

    def latest_enriched_date(self, asset_type: str = "stock") -> date | None:
        """Return the newest partition available to matrix-native consumers."""
        dirname = enriched_dirname(asset_type)
        root = self.store.data_dir / dirname
        latest: date | None = None
        if not root.exists():
            return None
        for partition in root.glob("date=*"):
            try:
                value = date.fromisoformat(partition.name.removeprefix("date="))
            except ValueError:
                continue
            if latest is None or value > latest:
                latest = value
        return latest

    def get_matrix_data_generation(self, asset_type: str = "stock") -> str:
        """Return the stable generation for managed enriched readers."""
        return get_enriched_generation(self.store.data_dir, asset_type)

    def get_enriched_generation_snapshot(self, asset_type: str = "stock") -> EnrichedGenerationSnapshot:
        return get_enriched_generation_snapshot(self.store.data_dir, asset_type)

    def _bump_matrix_data_generation(self, asset_type: str) -> str:
        return bump_enriched_generation(self.store.data_dir, asset_type)

    def symbols_lagging(self, reference_date: date, min_gap_days: int = 3) -> list[str]:
        """返回日K覆盖落后的标的: 其最新 bar 早于 reference_date - min_gap_days。

        全局 max(date) 只要有一只票有今日数据就成立, 会掩盖停牌/复牌/一直拉失败而
        掉队的个股缺口。此方法按 symbol 聚合最新日期, 找出掉队者。只读, 不改数据。
        """
        from datetime import timedelta
        try:
            cutoff = reference_date - timedelta(days=min_gap_days)
            rows = self.execute_all(
                "SELECT symbol, max(date) AS mx FROM kline_daily "
                "GROUP BY symbol HAVING max(date) < ? ORDER BY mx",
                [cutoff],
            )
            return [r[0] for r in rows if r and r[0]]
        except Exception:  # noqa: BLE001 — 缺口检查失败时不自动触发补数
            logger.warning("查询日线缺口失败，跳过本轮自动补数", exc_info=True)
            return []

    def _latest_enriched_date_duckdb(self) -> date | None:
        try:
            res = self.execute_one(
                "SELECT max(date) FROM kline_enriched",
            )
            if res and res[0]:
                d = res[0]
                return d if isinstance(d, date) else date.fromisoformat(str(d))
        except Exception:  # noqa: BLE001
            return None
        return None

    def refresh_index_views(self, *, etf_only: bool = False) -> None:
        """刷新指数相关 DuckDB 视图。"""
        d = self.store.data_dir
        for name, path in {
            "kline_index_daily": parquet_glob(d / "kline_index_daily"),
            "kline_index_enriched": parquet_glob(d / "kline_index_enriched"),
            "kline_etf_daily": parquet_glob(d / "kline_etf_daily"),
            "kline_etf_enriched": parquet_glob(d / "kline_etf_enriched"),
            "instruments_index": parquet_glob(d / "instruments_index"),
            "instruments_etf": parquet_glob(d / "instruments_etf"),
        }.items():
            if (etf_only and "etf" not in name) or not self.store._has_parquet(name):
                continue
            self.refresh_view(name, path)
        with self._ddl_lock:
            cursor = self._new_cursor()
            try:
                self.store._register_unified_views(cursor)
            finally:
                cursor.close()

    def rebuild_views(self) -> None:
        """重建全部 13 张 parquet 视图并重挂 unified 视图 —— 唯一权威实现。

        原先 daily_pipeline._refresh_views(盘后管道) 与 /api/data/clear(清库) 各自
        内联了同一份视图重建 SQL, 清库那份还漏了几张视图导致漂移。此处收敛为单一入口:
        覆盖全部 13 张视图 (二者的超集), 空目录 (清库后) 也能安全重挂。
        """
        d = self.store.data_dir
        views = {
            "kline_daily": parquet_glob(d / "kline_daily"),
            "kline_enriched": parquet_glob(d / "kline_daily_enriched"),
            "kline_index_daily": parquet_glob(d / "kline_index_daily"),
            "kline_index_enriched": parquet_glob(d / "kline_index_enriched"),
            "kline_etf_daily": parquet_glob(d / "kline_etf_daily"),
            "kline_etf_enriched": parquet_glob(d / "kline_etf_enriched"),
            "kline_etf_minute": parquet_glob(d / "kline_etf_minute"),
            "kline_minute": parquet_glob(d / "kline_minute"),
            "adj_factor": parquet_glob(d / "adj_factor"),
            "adj_factor_etf": parquet_glob(d / "adj_factor_etf"),
            "instruments": parquet_glob(d / "instruments"),
            "instruments_index": parquet_glob(d / "instruments_index"),
            "instruments_etf": parquet_glob(d / "instruments_etf"),
        }
        for name, path in views.items():
            self.refresh_view(name, path)
        with self._ddl_lock:
            cursor = self._new_cursor()
            try:
                self.store._register_unified_views(cursor)
            finally:
                cursor.close()
