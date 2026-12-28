"""日 K 与指标热路径查询（股票 / ETF / 指数 / 回测原始日 K）。"""
from __future__ import annotations

import logging
import os
from datetime import date, timedelta
from pathlib import Path

import polars as pl

from app.parquet import ENRICHED_STORAGE_SCHEMA, partition_parquet_files, scan_enriched_parquet
from app.polars_guard import guarded_collect
from app.repository.storage import daily_dirname

logger = logging.getLogger(__name__)


class DailyQueryMixin:
    def get_daily_quote_stamps(self, asset_type: str, day: date) -> dict[str, int | None]:
        """只读取指定日期的原始分区，冷启动保护已归档证券及其最近时点。"""
        directory = self.store.data_dir / daily_dirname(asset_type) / f"date={day}"
        result: dict[str, int | None] = {}
        for path in partition_parquet_files(directory):
            scan = pl.scan_parquet(path, glob=False)
            schema = scan.collect_schema()
            if "symbol" not in schema:
                continue
            stamp = (pl.col("quote_ts").cast(pl.Int64, strict=False)
                     if "quote_ts" in schema and schema["quote_ts"] != pl.Boolean
                     else pl.lit(None, dtype=pl.Int64))
            rows = guarded_collect(scan.select("symbol", stamp.alias("quote_ts")), priority="background")
            for symbol, seen in rows.iter_rows():
                previous = result.get(symbol)
                if previous is None or (seen is not None and seen > previous):
                    result[symbol] = seen
        return result

    def get_daily(
        self,
        symbol: str,
        start: date,
        end: date,
        columns: list[str] | None = None,
        *,
        refresh_latest: bool = True,
    ) -> pl.DataFrame:
        """单股日K查询。refresh_latest=False 时只叠加已就绪的最新日快照。"""
        from datetime import timedelta
        self._assert_daily_usable(symbols=[symbol], end=end)

        # 优先复用预计算 enriched 历史缓存 (300 天全指标, 与回测引擎同源):
        # 个股对话框打开时本接口每个行情 tick 被调一次, 且 /minute 昨收与指标预热也带
        # columns 投影查询; 只要请求区间与列都在内存缓存覆盖内, 优先内存裁剪免整树扫描。
        df = pl.DataFrame()
        hist = self._enriched_history_cache
        if hist is not None and not hist.is_empty() and "date" in hist.columns:
            hist_min = self._enriched_history_start
            hist_max = hist["date"].max()
            if (
                hist_min is not None
                and hist_min <= start
                and hist_max >= start
                and (not columns or all(c in hist.columns for c in columns))
            ):
                df = hist.filter(
                    (pl.col("symbol") == symbol)
                    & (pl.col("date") >= start)
                    & (pl.col("date") <= end)
                )

        # 缓存未覆盖时的列投影快路径: 请求的列全是 parquet 直接存储的列 (如迷你蜡烛图/
        # 昨收/指标预热只要 OHLCV) → 分区裁剪 scan + 列下推直接返回, 跳过 warmup(150天)
        # 与 _compute_enriched_range 全套指标计算; 缺列时回退到下方完整计算路径。
        if df.is_empty() and columns and all(c in ENRICHED_STORAGE_SCHEMA for c in columns):
            scan_cols = list(columns) if "date" in columns else ["date", *columns]
            df = self._scan_daily_symbol(symbol, start, end, scan_cols)
            if not df.is_empty() and all(c in df.columns for c in scan_cols):
                cached, cache_date = self.get_enriched_latest(symbols=[symbol], end=end, refresh=refresh_latest)
                df = self._overlay_latest_daily(df, cached, cache_date, symbol, start, end, scan_cols)
                return df.select(list(columns))
            df = pl.DataFrame()

        # 扩展范围用于指标预热 (MA60 需要 ~60 交易日 ≈ 120 日历日)
        warmup_start = start - timedelta(days=150)

        if df.is_empty():
            # 扫描14列 parquet
            df = self._scan_daily_symbol(symbol, warmup_start, end, None)
            if not df.is_empty():
                df = self._compute_enriched_range(df)
        # 尝试用缓存数据覆盖最新日 (盘中更准确)
        cached, cache_date = self.get_enriched_latest(symbols=[symbol], end=end, refresh=refresh_latest)
        df = self._overlay_latest_daily(df, cached, cache_date, symbol, start, end)
        if df.is_empty():
            return df

        # 裁剪到请求范围
        df = df.filter((pl.col("date") >= start) & (pl.col("date") <= end))

        if columns and not df.is_empty():
            existing = [c for c in columns if c in df.columns]
            df = df.select(existing)

        return df

    def get_daily_batch(
        self,
        symbols: list[str],
        start: date,
        end: date,
        columns: list[str] | None = None,
    ) -> pl.DataFrame:
        """批量日K查询。"""
        self._assert_daily_usable(symbols=symbols, end=end)
        cached, cache_date = self.get_enriched_latest(symbols=symbols, end=end)
        if cached is not None and not cached.is_empty() and cache_date and start >= cache_date:
            return self._filter_cached_batch(cached, symbols, columns)

        # 复用 300 天预计算 enriched 历史缓存 (与单股 get_daily 同源同判据):
        # 自选迷你蜡烛窗口 (days≤60) 完全落在缓存内, 免整树 glob 扫描;
        # 覆盖不足 (窗口早于缓存起点 / symbol 不在缓存) 时回退扫描路径。
        df = pl.DataFrame()
        runtime_cols = set(columns or ()) - ENRICHED_STORAGE_SCHEMA.keys()
        hist = self._enriched_history_cache
        if (hist is not None and not hist.is_empty() and "date" in hist.columns
                and (not runtime_cols or not runtime_cols.isdisjoint(hist.columns))):
            hist_min = self._enriched_history_start
            hist_max = hist["date"].max()
            if hist_min is not None and hist_min <= start and hist_max >= start:
                df = hist.filter(
                    pl.col("symbol").is_in(symbols)
                    & (pl.col("date") >= start)
                    & (pl.col("date") <= end)
                )

        if df.is_empty():
            if not runtime_cols:
                scan_cols = list(dict.fromkeys(["symbol", "date", *columns])) if columns else None
                df = self._scan_daily_batch(symbols, start, end, scan_cols)
            else:
                # 窄表不存异动信号。冷缓存按个股详情的预热窗口批量计算，保留用户信号定义。
                raw = self._scan_daily_batch(symbols, start - timedelta(days=150), end, None)
                df = self._compute_enriched_range(raw)
                if not df.is_empty():
                    df = df.filter(pl.col("date").is_between(start, end))

        if cached is not None and not cached.is_empty() and cache_date and start <= cache_date <= end:
            latest = self._filter_cached_batch(cached, symbols, None)
            if not latest.is_empty():
                # 只替换有报价的标的。盘中快照缺某个异动字段时仅当日留空。
                if df.is_empty():
                    df = latest
                else:
                    covered = (pl.col("date") == cache_date) & pl.col("symbol").is_in(latest["symbol"].to_list())
                    df = pl.concat([df.filter(~covered), latest], how="diagonal_relaxed")
        if df.is_empty():
            return df
        df = df.sort(["symbol", "date"])
        return df.select(c for c in columns if c in df.columns) if columns else df

    def get_backtest_raw_daily(self, symbols, start: date, end: date) -> pl.DataFrame:
        """Read original OHLC from the date partitions, never from enriched prices."""
        from tivelo_contracts.errors import TiveloError
        from tivelo_data.legacy.repository_files import date_partition_files

        table = self.store.data_dir / daily_dirname("stock")
        try:
            files = date_partition_files(table, start, end)
            if not files:
                raise ValueError("回测区间没有本地原始日 K，请先同步行情")
            query = pl.scan_parquet(
                sorted(files), glob=False, hive_partitioning=True, extra_columns="ignore",
                schema={"symbol": pl.String, "date": pl.Date,
                        **dict.fromkeys(("open", "high", "low", "close"), pl.Float64)},
                cast_options=pl.ScanCastOptions(float_cast="upcast", integer_cast="allow-float"),
            )
            if symbols:
                query = query.filter(pl.col("symbol").is_in(symbols))
            prices = guarded_collect(query.select(
                "symbol", pl.col("date").cast(pl.Date),
                *(pl.col(name).cast(pl.Float64).alias(f"raw_{name}")
                  for name in ("open", "high", "low", "close")),
            ))
            if files != date_partition_files(table, start, end):
                raise ValueError("回测期间原始日 K 已更新，请重新运行")
        except (TiveloError, OSError, pl.exceptions.PolarsError) as exc:
            raise ValueError("无法读取完整的原始日 K，请检查行情同步状态") from exc
        if prices.is_empty():
            raise ValueError("所选标的没有本地原始日 K，请先同步行情")
        return prices

    def get_index_daily(
        self,
        symbol: str,
        start: date,
        end: date,
        columns: list[str] | None = None,
        *,
        include_live: bool = True,
    ) -> pl.DataFrame:
        """指数日K查询 — 从独立指数 enriched parquet 读取后即时计算通用指标。"""
        from datetime import timedelta
        self._assert_daily_usable("index", symbols=[symbol], end=end)
        cached = self._index_enriched_cache if include_live else None
        cache_date = self._index_enriched_cache_date

        # 快路径: 若请求的列全部是 parquet 直接存储的列 (如迷你蜡烛图只要 OHLCV),
        # 直接 scan + 列下推返回, 跳过 warmup(150天) 与 _compute_index_enriched_range 全套指标计算。
        # 试探 scan 仅读请求的列, 缺列时回退到下方完整计算路径 (代价仅一次轻量 scan)。
        if columns:
            scan_cols = list(dict.fromkeys(["date", *columns]))
            df = self._scan_index_daily_symbol(symbol, start, end, scan_cols)
            if not df.is_empty() and all(c in df.columns for c in scan_cols):
                df = self._overlay_latest_daily(
                    df, cached, cache_date, symbol, start, end, scan_cols,
                )
                return df.select(columns)

        warmup_start = start - timedelta(days=150)
        df = self._scan_index_daily_symbol(symbol, warmup_start, end, None)
        if not df.is_empty():
            df = self._compute_index_enriched_range(df)
            df = df.filter((pl.col("date") >= start) & (pl.col("date") <= end))
        df = self._overlay_latest_daily(df, cached, cache_date, symbol, start, end)
        if columns and not df.is_empty():
            existing = [c for c in columns if c in df.columns]
            df = df.select(existing)
        return df

    def get_etf_daily(
        self,
        symbol: str,
        start: date,
        end: date,
        columns: list[str] | None = None,
    ) -> pl.DataFrame:
        """ETF 日K查询 — 优先读独立 ETF enriched，兼容旧版 index enriched 中的 ETF。"""
        from datetime import timedelta
        self._assert_daily_usable("etf", symbols=[symbol], end=end)

        # 快路径: 独立 ETF 数据 + 请求列全是 parquet 存储列 → 直接 scan 列下推, 跳过 warmup + compute。
        # 无独立 ETF 数据 (旧版存入 index enriched) 时 df 为空, 自然回退到下方完整路径。
        if columns:
            scan_cols = list(dict.fromkeys(["date", *columns]))
            df = self._scan_etf_daily_symbol(symbol, start, end, scan_cols)
            if not df.is_empty() and all(c in df.columns for c in scan_cols):
                df = self._overlay_latest_daily(
                    df, self._etf_enriched_cache, self._etf_enriched_cache_date, symbol, start, end, scan_cols,
                )
                return df.select(columns)

        warmup_start = start - timedelta(days=150)
        df = self._scan_etf_daily_symbol(symbol, warmup_start, end, None)
        if df.is_empty():
            # 旧版 ETF 曾存入 kline_index_enriched；没有独立数据时回退读取。
            df = self._scan_index_daily_symbol(symbol, warmup_start, end, None)
        if not df.is_empty():
            if "raw_close" in df.columns and df.height >= 2:
                from app.indicators.pipeline import compute_all

                instruments = self.get_etf_instruments()
                if not instruments.is_empty():
                    instruments = instruments.filter(pl.col("symbol") == symbol)
                df = compute_all(df, instruments=instruments)
            else:
                df = self._compute_index_enriched_range(df)
            df = df.filter((pl.col("date") >= start) & (pl.col("date") <= end))
        df = self._overlay_latest_daily(
            df, self._etf_enriched_cache, self._etf_enriched_cache_date, symbol, start, end,
        )
        if columns and not df.is_empty():
            existing = [c for c in columns if c in df.columns]
            df = df.select(existing)
        return df

    def get_daily_asset(
        self,
        asset_type: str,
        symbol: str,
        start: date,
        end: date,
        columns: list[str] | None = None,
        *,
        refresh_latest: bool = True,
    ) -> pl.DataFrame:
        if asset_type == "stock":
            return self.get_daily(symbol, start, end, columns, refresh_latest=refresh_latest)
        if asset_type == "index":
            return self.get_index_daily(symbol, start, end, columns)
        if asset_type == "etf":
            return self.get_etf_daily(symbol, start, end, columns)
        return pl.DataFrame()

    def _compute_enriched_range(self, df: pl.DataFrame) -> pl.DataFrame:
        """对14列enriched数据即时计算完整指标+信号。输入应含足够预热行数。"""
        from app.indicators.pipeline import (
            compute_indicators,
            compute_limit_signals,
            compute_signals,
            filter_halt_days,
        )
        if df.is_empty() or df.height < 2:
            return df
        # 兜底过滤历史脏数据中的停牌日 (close 可能被填充为前收盘价)
        df = filter_halt_days(df)
        if df.is_empty() or df.height < 2:
            return df
        try:
            df = compute_indicators(df)
            df = compute_signals(df)
            instruments = self.get_instruments()
            df = compute_limit_signals(
                df,
                instruments,
                historical_shares=self.get_historical_shares(),
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("on-demand compute failed: %s", e)
        return df

    def _compute_index_enriched_range(self, df: pl.DataFrame) -> pl.DataFrame:
        """指数只计算通用技术指标和通用信号，跳过涨跌停/股本/市值逻辑。"""
        from app.indicators.pipeline import compute_indicators, compute_signals
        if df.is_empty() or df.height < 2:
            return df
        try:
            df = compute_indicators(df)
            df = compute_signals(df)
        except Exception as e:  # noqa: BLE001
            logger.warning("index on-demand compute failed: %s", e)
        return df

    def _filter_cached(self, cached: pl.DataFrame, symbol: str, columns: list[str] | None) -> pl.DataFrame:
        df = cached.filter(pl.col("symbol") == symbol)
        if columns and not df.is_empty():
            existing = [c for c in columns if c in df.columns]
            df = df.select(existing)
        return df

    def _overlay_latest_daily(
        self, df: pl.DataFrame, cached: pl.DataFrame | None, cache_date: date | None,
        symbol: str, start: date, end: date, columns: list[str] | None = None,
    ) -> pl.DataFrame:
        if cached is None or cached.is_empty() or cache_date is None or not start <= cache_date <= end:
            return df
        latest = self._filter_cached(cached, symbol, columns)
        if latest.is_empty():
            return df
        if df.is_empty():
            return latest
        return pl.concat([df.filter(pl.col("date") != cache_date), latest], how="diagonal_relaxed").sort("date")

    def _filter_cached_batch(self, cached: pl.DataFrame, symbols: list[str], columns: list[str] | None) -> pl.DataFrame:
        df = cached.filter(pl.col("symbol").is_in(symbols))
        if columns and not df.is_empty():
            existing = [c for c in columns if c in df.columns]
            df = df.select(existing)
        return df.sort(["symbol", "date"])

    @staticmethod
    def _date_partition_files(directory: Path | None, start: date, end: date) -> list[str] | None:
        """列出目录内落在 [start, end] 的 date=YYYY-MM-DD 分区 parquet 文件。

        返回 None 表示目录不存在或含非 date= 旧布局 (如 symbol= 分区/根平铺 parquet)，
        调用方回退到全树 glob 扫描。返回空列表表示纯按日分区目录在该区间内无文件。
        """
        if directory is None or not directory.exists():
            return None
        start_s = start.isoformat()
        end_s = end.isoformat()
        matched_dirs: list[tuple[str, str]] = []
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    name = entry.name
                    if name.startswith("."):
                        continue
                    if entry.is_dir():
                        if not name.startswith("date="):
                            return None
                        day_str = name[5:]
                        if len(day_str) != 10 or day_str[4] != "-" or day_str[7] != "-":
                            return None
                        if start_s <= day_str <= end_s:
                            matched_dirs.append((day_str, entry.path))
                    elif name.endswith(".parquet"):
                        return None
        except OSError:
            return None
        matched_dirs.sort(key=lambda item: item[0])
        files: list[str] = []
        for _, part_dir in matched_dirs:
            try:
                with os.scandir(part_dir) as sub:
                    part_files = [
                        f.path for f in sub
                        if f.name.endswith(".parquet") and f.is_file()
                    ]
                part_files.sort()
                files.extend(part_files)
            except OSError:
                return None
        return files

    def _enriched_source_for_range(self, dirname: str, fallback_glob: str, start: date, end: date) -> tuple[str | list[str], bool] | None:
        """为按日分区 enriched 表解析 [start, end] 的扫描源 (source, use_glob)。

        返回 None 表示区间内无分区文件，调用方直接返回空表。
        """
        store = getattr(self, "store", None)
        data_dir = getattr(store, "data_dir", None)
        if data_dir is not None:
            files = self._date_partition_files(data_dir / dirname, start, end)
            if files is not None:
                if not files:
                    return None
                return files, False
        return fallback_glob, True

    def _scan_daily_symbol(self, symbol: str, start: date, end: date, columns: list[str] | None) -> pl.DataFrame:
        try:
            existing: list[str] | None = None
            if columns:
                existing = [c for c in columns if c in ENRICHED_STORAGE_SCHEMA]
                if not existing:
                    return pl.DataFrame()
            resolved = self._enriched_source_for_range("kline_daily_enriched", self._enriched_glob, start, end)
            if resolved is None:
                return pl.DataFrame()
            source, use_glob = resolved
            lf = scan_enriched_parquet(
                source,
                glob=use_glob,
                hive_partitioning=True,
                cast_options=pl.ScanCastOptions(integer_cast="allow-float"),
            ).filter(
                (pl.col("symbol") == symbol)
                & (pl.col("date") >= start)
                & (pl.col("date") <= end)
            ).sort("date")
            if existing:
                lf = lf.select(existing)
            return guarded_collect(lf)
        except Exception as e:  # noqa: BLE001
            logger.warning("日K查询失败: %s", e)
            return pl.DataFrame()

    def _scan_daily_batch(self, symbols: list[str], start: date, end: date, columns: list[str] | None) -> pl.DataFrame:
        try:
            existing: list[str] | None = None
            if columns:
                existing = [c for c in columns if c in ENRICHED_STORAGE_SCHEMA]
                if not existing:
                    return pl.DataFrame()
            resolved = self._enriched_source_for_range("kline_daily_enriched", self._enriched_glob, start, end)
            if resolved is None:
                return pl.DataFrame()
            source, use_glob = resolved
            lf = scan_enriched_parquet(
                source,
                glob=use_glob,
                hive_partitioning=True,
                cast_options=pl.ScanCastOptions(integer_cast="allow-float"),
            ).filter(
                (pl.col("symbol").is_in(symbols))
                & (pl.col("date") >= start)
                & (pl.col("date") <= end)
            ).sort(["symbol", "date"])
            if existing:
                lf = lf.select(existing)
            return guarded_collect(lf)
        except Exception as e:  # noqa: BLE001
            logger.warning("日K批量查询失败: %s", e)
            return pl.DataFrame()

    def _scan_index_daily_symbol(self, symbol: str, start: date, end: date, columns: list[str] | None) -> pl.DataFrame:
        try:
            existing: list[str] | None = None
            if columns:
                existing = [c for c in columns if c in ENRICHED_STORAGE_SCHEMA]
                if not existing:
                    return pl.DataFrame()
            resolved = self._enriched_source_for_range("kline_index_enriched", self._index_enriched_glob, start, end)
            if resolved is None:
                return pl.DataFrame()
            source, use_glob = resolved
            lf = scan_enriched_parquet(
                source,
                glob=use_glob,
                hive_partitioning=True,
                cast_options=pl.ScanCastOptions(integer_cast="allow-float"),
            ).filter(
                (pl.col("symbol") == symbol)
                & (pl.col("date") >= start)
                & (pl.col("date") <= end)
            ).sort("date")
            if existing:
                lf = lf.select(existing)
            return guarded_collect(lf)
        except Exception as e:  # noqa: BLE001
            logger.warning("指数日K查询失败: %s", e)
            return pl.DataFrame()

    def _scan_etf_daily_symbol(self, symbol: str, start: date, end: date, columns: list[str] | None) -> pl.DataFrame:
        try:
            existing: list[str] | None = None
            if columns:
                existing = [c for c in columns if c in ENRICHED_STORAGE_SCHEMA]
                if not existing:
                    return pl.DataFrame()
            resolved = self._enriched_source_for_range("kline_etf_enriched", self._etf_enriched_glob, start, end)
            if resolved is None:
                return pl.DataFrame()
            source, use_glob = resolved
            lf = scan_enriched_parquet(
                source,
                glob=use_glob,
                hive_partitioning=True,
                cast_options=pl.ScanCastOptions(integer_cast="allow-float"),
            ).filter(
                (pl.col("symbol") == symbol)
                & (pl.col("date") >= start)
                & (pl.col("date") <= end)
            ).sort("date")
            if existing:
                lf = lf.select(existing)
            return guarded_collect(lf)
        except Exception as e:  # noqa: BLE001
            logger.debug("ETF 日K查询跳过: %s", e)
            return pl.DataFrame()

    def _merge_cached_and_scan(
        self,
        cached: pl.DataFrame,
        cache_date: date,
        symbol: str,
        start: date,
        end: date,
        columns: list[str] | None,
    ) -> pl.DataFrame:
        """合并缓存部分 + scan 历史部分。

        历史部分用 strict < cache_date, 避免与缓存重复。
        两部分 schema 可能不一致 (增量 vs 全量), concat 前对齐列。
        """
        hist = self._scan_daily_symbol(symbol, start, cache_date, columns)
        cached_part = self._filter_cached(cached, symbol, columns)
        if hist.is_empty():
            return cached_part
        if cached_part.is_empty():
            return hist
        # 去重: 历史部分可能包含 cache_date, 去掉后再合并
        hist = hist.filter(pl.col("date") < cache_date)
        # 对齐列: 取交集, 统一类型
        common_cols = [c for c in hist.columns if c in cached_part.columns]
        hist = hist.select(common_cols)
        cached_part = cached_part.select(common_cols)
        # 统一类型: 历史可能是 Float64, 缓存可能是 Int64, 统一为 cast
        for c in common_cols:
            if hist[c].dtype != cached_part[c].dtype:
                # 统一到更宽的类型
                target = hist[c].dtype if hist.height > cached_part.height else cached_part[c].dtype
                hist = hist.with_columns(pl.col(c).cast(target))
                cached_part = cached_part.with_columns(pl.col(c).cast(target))
        return pl.concat([hist, cached_part])
