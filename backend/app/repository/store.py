"""DataStore: 唯一的本地 Parquet / DuckDB 存储入口。"""
from __future__ import annotations

import logging
import threading
from pathlib import Path

import duckdb

from app.config import settings
from app.parquet import is_appledouble, parquet_glob
from app.repository.storage import _parquet_view_sql
from app.startup_diagnostics import startup_phase

logger = logging.getLogger(__name__)


class DataStore:
    """唯一的存储入口 — 进程启动时创建。"""

    def __init__(self, data_dir: Path | None = None, *, defer_database: bool = False) -> None:
        self.data_dir = Path(data_dir or settings.data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)

        # 一次性数据迁移: 旧桌面版把数据放在 exe 同级的兄弟目录 TickFlowStockPanel_Data/,
        # 新版改为 {app}/data/。老用户首次启动时自动把旧数据搬过来, 无感升级。
        with startup_phase(logger, "legacy data migration"):
            self._migrate_legacy_data_dir()

        # 关键子目录(§7.2)
        for sub in (
            "kline_daily",
            "kline_daily_enriched",
            "kline_index_daily",
            "kline_index_enriched",
            "kline_etf_daily",
            "kline_etf_enriched",
            "kline_etf_minute",
            "kline_minute",
            "adj_factor",
            "adj_factor_etf",
            "financials",
            "instruments",
            "instruments_index",
            "instruments_etf",
            "instruments_ext",
            "kline_ext",
            "pools",
            "backtest_results",
            "screener_results",
            "ai_cache",
            "user_data",
            "depth5",
        ):
            (self.data_dir / sub).mkdir(parents=True, exist_ok=True)

        # 财务数据子目录
        for sub in ("metrics", "income", "balance_sheet", "cash_flow", "shares"):
            (self.data_dir / "financials" / sub).mkdir(parents=True, exist_ok=True)

        self._db_lock = threading.Lock()
        self._db = None if defer_database else self._open_database()

    def _open_database(self) -> duckdb.DuckDBPyConnection:
        # DuckDB 内存模式 — 不建 .db 文件(§7.1)
        with startup_phase(logger, "DuckDB connection"):
            db = duckdb.connect(database=":memory:")
        try:
            with startup_phase(logger, "DuckDB view registration"):
                self._register_views(db)
        except BaseException:
            db.close()
            raise
        return db

    @property
    def db(self) -> duckdb.DuckDBPyConnection:
        if self._db is None:
            with self._db_lock:
                if self._db is None:
                    self._db = self._open_database()
        return self._db

    def close(self) -> None:
        with self._db_lock:
            if self._db is not None:
                self._db.close()

    def _migrate_legacy_data_dir(self) -> None:
        """Compatibility entry for frozen workers and callers outside desktop.main."""
        from app.services.data_dir_upgrade import recover_desktop_data

        recover_desktop_data(self.data_dir)

    def _register_views(self, db: duckdb.DuckDBPyConnection) -> None:
        """把 Parquet 目录挂载为 DuckDB 视图(§7.3)。"""
        views = {
            name: parquet_glob(self.data_dir / name)
            for name in (
                "kline_daily", "kline_index_daily", "kline_index_enriched", "kline_etf_daily",
                "kline_etf_enriched", "kline_etf_minute", "kline_minute", "adj_factor",
                "adj_factor_etf", "instruments", "instruments_index", "instruments_etf",
                "instruments_ext", "kline_ext", "depth5",
            )
        }
        views["kline_enriched"] = parquet_glob(self.data_dir / "kline_daily_enriched")
        views.update({
            f"financials_{table}": parquet_glob(self.data_dir / "financials" / table, "*.parquet")
            for table in ("metrics", "income", "balance_sheet", "cash_flow", "shares")
        })
        for name, glob in views.items():
            try:
                with startup_phase(logger, f"DuckDB view {name}"):
                    db.execute(_parquet_view_sql(name, glob))
            except Exception:  # noqa: BLE001
                # 空数据目录(首次启动)或权限问题时 DuckDB 会抛 IOException;
                # 跨版本/平台也可能抛 CatalogException 等。空目录缺视图不影响启动
                # (后续同步写入数据后会重新刷新视图),这里一律降级为 debug 日志。
                logger.debug("view registration skipped: %s", name)
        with startup_phase(logger, "unified DuckDB views"):
            self._register_unified_views(db)

    def _has_parquet(self, subdir: str) -> bool:
        return any(
            not is_appledouble(path)
            for path in (self.data_dir / subdir).rglob("*.parquet")
        )

    def _register_unified_views(self, con=None) -> None:
        """Register optional all-asset views when their backing parquet exists.

        Physical storage remains split for performance and compatibility. These
        views are convenience read models for new APIs/features. 运行期调用方
        传独立 cursor (rebuild_views/refresh_index_views), 初始化走根连接。
        """
        db = con if con is not None else self.db
        daily_parts: list[str] = []
        enriched_parts: list[str] = []
        minute_parts: list[str] = []
        inst_parts: list[str] = []

        if self._has_parquet("kline_daily"):
            daily_parts.append("""
                SELECT symbol, date, open, high, low, close, volume, amount,
                       'stock' AS asset_type, 'tickflow' AS source
                FROM kline_daily
            """)
        if self._has_parquet("kline_index_daily"):
            daily_parts.append("""
                SELECT symbol, date, open, high, low, close, volume, amount,
                       'index' AS asset_type, 'tickflow' AS source
                FROM kline_index_daily
            """)
        if self._has_parquet("kline_etf_daily"):
            daily_parts.append("""
                SELECT symbol, date, open, high, low, close, volume, amount,
                       'etf' AS asset_type, 'tickflow' AS source
                FROM kline_etf_daily
            """)

        if self._has_parquet("kline_daily_enriched"):
            enriched_parts.append("SELECT *, 'stock' AS asset_type, 'tickflow' AS source FROM kline_enriched")
        if self._has_parquet("kline_index_enriched"):
            enriched_parts.append("SELECT *, 'index' AS asset_type, 'tickflow' AS source FROM kline_index_enriched")
        if self._has_parquet("kline_etf_enriched"):
            enriched_parts.append("SELECT *, 'etf' AS asset_type, 'tickflow' AS source FROM kline_etf_enriched")

        if self._has_parquet("kline_minute"):
            minute_parts.append("""
                SELECT symbol, datetime, open, high, low, close, volume, amount,
                       'stock' AS asset_type, 'tickflow' AS source
                FROM kline_minute
            """)
        if self._has_parquet("kline_etf_minute"):
            minute_parts.append("""
                SELECT symbol, datetime, open, high, low, close, volume, amount,
                       'etf' AS asset_type, 'tickflow' AS source
                FROM kline_etf_minute
            """)

        if self._has_parquet("instruments"):
            inst_parts.append("""
                SELECT symbol, name, code, exchange, 'stock' AS asset_type, 'tickflow' AS source
                FROM instruments
            """)
        if self._has_parquet("instruments_index"):
            inst_parts.append("""
                SELECT symbol, name, code, NULL AS exchange, 'index' AS asset_type, 'tickflow' AS source
                FROM instruments_index
                WHERE coalesce(asset_type, 'index') != 'etf'
            """)
        if self._has_parquet("instruments_etf"):
            inst_parts.append("""
                SELECT symbol, name, code, NULL AS exchange, 'etf' AS asset_type, 'tickflow' AS source
                FROM instruments_etf
            """)

        unions = {
            "kline_daily_all": daily_parts,
            "kline_enriched_all": enriched_parts,
            "kline_minute_all": minute_parts,
            "instruments_all": inst_parts,
        }
        for name, parts in unions.items():
            if not parts:
                continue
            try:
                db.execute(f"CREATE OR REPLACE VIEW {name} AS " + " UNION ALL BY NAME ".join(parts))
            except Exception as e:  # noqa: BLE001
                logger.debug("unified view %s skipped: %s", name, e)
