"""Parquet 日分区写入、乐观锁 upsert 与实时行情落盘。"""
from __future__ import annotations

import logging
import os
import threading
from datetime import date
from pathlib import Path

import polars as pl

from app.enriched_generation import EnrichedPublication
from app.repository.storage import enriched_dirname, replace_with_retry

logger = logging.getLogger(__name__)


# 分红因子 3 列: enriched 存储列的一部分 (schema 18 列), 值由 dividend_factors
# 盘后按变化回填，实时写入保留已补的值并按最新价格更新股息率。
DIVIDEND_FACTOR_COLS = ("dividend_yield", "dividend_count", "payout_ratio")

# 同数据目录共享写锁: 仓库实时/管道写入与分红因子回填共用同一把锁, 读-改-写
# 的分区指纹校验与发布在锁内完成。
_PARTITION_WRITE_LOCKS_GUARD = threading.Lock()
_PARTITION_WRITE_LOCKS: dict[str, threading.Lock] = {}


def partition_write_lock(data_dir: Path | str) -> threading.Lock:
    key = str(Path(data_dir).resolve())
    with _PARTITION_WRITE_LOCKS_GUARD:
        return _PARTITION_WRITE_LOCKS.setdefault(key, threading.Lock())


def partition_fingerprint(path: Path | int) -> tuple[int, ...] | None:
    """分区文件版本指纹 (设备/ino/mtime_ns/size); 不存在返回 None。"""
    try:
        st = os.fstat(path) if isinstance(path, int) else path.stat()
    except FileNotFoundError:
        return None
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)


def _dividend_price_expr(df: pl.DataFrame, alias: str) -> pl.Expr | None:
    """分红因子口径的价格列: 优先不复权 raw_close, 其次 close (均为正才有效)。"""
    parts: list[pl.Expr] = []
    for col in ("raw_close", "close"):
        if col in df.columns:
            parts.append(
                pl.when(pl.col(col).cast(pl.Float64, strict=False) > 0)
                .then(pl.col(col).cast(pl.Float64))
            )
    if not parts:
        return None
    return pl.coalesce(parts).alias(alias)


def _carry_forward_dividend_cols(
    incoming: pl.DataFrame, existing: pl.DataFrame, stock_dir: Path | None = None,
) -> pl.DataFrame:
    """Reprice carried yields from unrounded cash per share, never from a rounded percentage."""
    if incoming.is_empty() or existing.is_empty():
        return incoming
    if "symbol" not in incoming.columns or "symbol" not in existing.columns:
        return incoming
    for c in DIVIDEND_FACTOR_COLS:
        if c in existing.columns and c not in incoming.columns:
            incoming = incoming.with_columns(pl.lit(None, dtype=existing.schema[c]).alias(c))
    have = [c for c in DIVIDEND_FACTOR_COLS if c in incoming.columns and c in existing.columns]
    if not have:
        return incoming
    keys = ["symbol", "date"] if "date" in incoming.columns and "date" in existing.columns else ["symbol"]
    if not all(k in existing.columns for k in keys):
        keys = ["symbol"]
    old_price_expr = _dividend_price_expr(existing, "_div_old_price")
    base = (
        existing.with_columns(old_price_expr)
        if old_price_expr is not None
        else existing.with_columns(pl.lit(None, dtype=pl.Float64).alias("_div_old_price"))
    )
    right = base.select([*keys, "_div_old_price", *have]).unique(
        subset=keys, keep="last"
    ).rename({c: f"{c}__old" for c in have})
    new_price_expr = _dividend_price_expr(incoming, "_div_new_price")
    incoming = (
        incoming.with_columns(new_price_expr)
        if new_price_expr is not None
        else incoming.with_columns(pl.lit(None, dtype=pl.Float64).alias("_div_new_price"))
    )
    if (
        stock_dir is not None and "date" in keys and "dividend_yield" in have
        and existing["dividend_yield"].null_count() < existing.height
    ):
        from app.services.dividend_factors import live_cash_per_share

        day = date.fromisoformat(str(incoming["date"][0])[:10])
        cash = live_cash_per_share(stock_dir, day)
        if not cash.is_empty():
            right = right.join(cash.select("symbol", "_psd_ltm"), on="symbol", how="left")
    incoming = incoming.join(right, on=keys, how="left")
    for c in have:
        cur = pl.col(c)
        old = pl.col(f"{c}__old")
        if c == "dividend_yield":
            price = pl.col("_div_new_price")
            cash = pl.col("_psd_ltm") if "_psd_ltm" in incoming.columns else pl.lit(None, dtype=pl.Float64)
            expr = (
                pl.when(cur.is_not_null()).then(cur)
                .when((price > 0) & cash.is_not_null()).then((cash / price * 100).round(2))
                .when(price == pl.col("_div_old_price")).then(old)
                .otherwise(None).alias(c)
            )
        else:
            expr = pl.coalesce([cur, old]).alias(c)
        incoming = incoming.with_columns(expr).drop(f"{c}__old")
    return incoming.drop(["_div_old_price", "_div_new_price", "_psd_ltm"], strict=False)


def _attach_dividend_cols(target: pl.DataFrame, source: pl.DataFrame) -> pl.DataFrame:
    """把已落盘分区的分红因子 3 列按 symbol/date 同步到内存帧, 保持内存磁盘一致。"""
    if target.is_empty() or source.is_empty():
        return target
    keys = ["symbol", "date"] if "date" in target.columns and "date" in source.columns else ["symbol"]
    if not all(k in target.columns and k in source.columns for k in keys):
        keys = ["symbol"]
        if "symbol" not in target.columns or "symbol" not in source.columns:
            return target
    have = [c for c in DIVIDEND_FACTOR_COLS if c in source.columns]
    if not have:
        return target
    lookup = source.select([*keys, *have]).unique(subset=keys, keep="last")
    target = target.drop([c for c in have if c in target.columns])
    return target.join(lookup, on=keys, how="left")


class WriterMixin:
    def append_daily(self, df: pl.DataFrame) -> None:
        """按日分区写入日K数据 (merge-upsert)。"""
        if df.is_empty():
            return
        self._write_daily_partition(df, "kline_daily")

    def append_enriched(self, df: pl.DataFrame) -> None:
        """按日分区写入 enriched 数据 (merge-upsert)。磁盘仅写入 18 列存储列。"""
        if df.is_empty():
            return
        from app.indicators.pipeline import _select_storage_cols
        df_storage = _select_storage_cols(df)
        self._write_daily_partition(df_storage, "kline_daily_enriched")

    def append_index_daily(self, df: pl.DataFrame) -> None:
        """按日分区写入指数日K数据 (merge-upsert)。"""
        if df.is_empty():
            return
        self._write_daily_partition(df, "kline_index_daily")

    def append_index_enriched(self, df: pl.DataFrame) -> None:
        """按日分区写入指数 enriched 数据。磁盘仅写入通用基础行情窄表。"""
        if df.is_empty():
            return
        from app.indicators.pipeline import _select_storage_cols
        df_storage = _select_storage_cols(df)
        self._write_daily_partition(df_storage, "kline_index_enriched")

    def append_etf_daily(self, df: pl.DataFrame) -> None:
        """按日分区写入 ETF 日K数据 (merge-upsert)。"""
        if df.is_empty():
            return
        self._write_daily_partition(df, "kline_etf_daily")

    def append_etf_enriched(self, df: pl.DataFrame) -> None:
        """按日分区写入 ETF enriched 数据。磁盘仅写入基础行情窄表。"""
        if df.is_empty():
            return
        from app.indicators.pipeline import _select_storage_cols
        df_storage = _select_storage_cols(df)
        self._write_daily_partition(df_storage, "kline_etf_enriched")

    def append_daily_asset(self, asset_type: str, df: pl.DataFrame) -> None:
        """按资产类型写入日K；stock/index 保持旧目录兼容。"""
        if asset_type == "stock":
            self.append_daily(df)
        elif asset_type == "index":
            self.append_index_daily(df)
        elif asset_type == "etf":
            self.append_etf_daily(df)

    def append_enriched_asset(self, asset_type: str, df: pl.DataFrame) -> None:
        """按资产类型写入 enriched；stock/index 保持旧目录兼容。"""
        if asset_type == "stock":
            self.append_enriched(df)
        elif asset_type == "index":
            self.append_index_enriched(df)
        elif asset_type == "etf":
            self.append_etf_enriched(df)

    def save_index_instruments(self, df: pl.DataFrame) -> None:
        """保存指数标的维表。"""
        if df.is_empty() or "symbol" not in df.columns:
            return
        out = self.store.data_dir / "instruments_index" / "instruments_index.parquet"
        out.parent.mkdir(parents=True, exist_ok=True)
        # 老库把两种资产放在同一文件。刷新指数前先迁出 ETF，优先保留独立表的更新值。
        if out.exists() and "asset_type" in pl.read_parquet_schema(out):
            legacy = pl.read_parquet(out, glob=False).filter(pl.col("asset_type") == "etf")
            if not legacy.is_empty():
                current = self.store.data_dir / "instruments_etf" / "instruments_etf.parquet"
                if current.exists():
                    legacy = pl.concat([legacy, pl.read_parquet(current, glob=False)], how="diagonal_relaxed")
                self.save_etf_instruments(legacy)
        self._atomic_write_parquet(df.unique(subset=["symbol"], keep="last").sort("symbol"), out)
        self._index_instruments_cache = None
        self._etf_instruments_cache = None
        self._etf_symbol_set_cache = None
        self._name_map_cache = None
        self._refresh_index_instruments()

    def save_etf_instruments(self, df: pl.DataFrame) -> None:
        """保存 ETF 标的维表到独立目录。"""
        if df.is_empty() or "symbol" not in df.columns:
            return
        if "asset_type" not in df.columns:
            df = df.with_columns(pl.lit("etf").alias("asset_type"))
        out = self.store.data_dir / "instruments_etf" / "instruments_etf.parquet"
        out.parent.mkdir(parents=True, exist_ok=True)
        self._atomic_write_parquet(df.unique(subset=["symbol"], keep="last").sort("symbol"), out)
        self._etf_instruments_cache = None
        self._name_map_cache = None
        self._refresh_etf_instruments()

    @staticmethod
    def _atomic_write_parquet(df: pl.DataFrame, out: Path) -> None:
        """先写临时文件再原子替换, 避免进程中断留下损坏的 parquet。

        直接 write_parquet(out) 在进程被 kill (dev.sh 清端口用 kill -9)
        或断电时会留下半截文件, 之后 scan_parquet glob 整条链路报错。
        临时文件后缀 .tmp 不匹配 *.parquet glob, 不会被扫描误读。
        Windows 下目标正被并发读取时由 replace_with_retry 短退避穿过。
        """
        tmp = out.with_name(out.name + ".tmp")
        df.write_parquet(tmp)
        replace_with_retry(tmp, out)

    def _write_daily_partition(self, df: pl.DataFrame, table: str) -> None:
        """按 date 分区写入 parquet，每个日期一个文件，支持 merge-upsert。"""
        base = self.store.data_dir / table
        generation_asset = {
            "kline_daily_enriched": "stock",
            "kline_etf_enriched": "etf",
        }.get(table)
        # recover=True: 外部进程残留的僵死 publishing 标记不应阻塞实时/管道
        # enriched 落盘, 首次写入即接管自愈; 活进程的发布仍会抛错保护竞态。
        publication = (
            EnrichedPublication(self.store.data_dir, generation_asset, recover=True)
            if generation_asset is not None
            else None
        )
        for date_df in df.partition_by("date"):
            dt = date_df["date"][0]
            ds = dt.isoformat() if hasattr(dt, "isoformat") else str(dt)
            out = base / f"date={ds}" / "part.parquet"
            out.parent.mkdir(parents=True, exist_ok=True)
            self._optimistic_upsert_partition(out, date_df, publication)

    @staticmethod
    def _partition_fingerprint(path: Path | int) -> tuple[int, ...] | None:
        """修补按路径检查，合并读取时按已打开的文件描述符检查。"""
        # 文件身份可区分大小和修改时间均相同的原子替换。
        return partition_fingerprint(path)

    def _read_partition_snapshot(self, path: Path) -> tuple[pl.DataFrame, tuple[int, ...] | None]:
        """从同一个已打开的日分区读取版本和内容。文件缺失才视为空分区。"""
        try:
            source = path.open("rb")
        except FileNotFoundError:
            return pl.DataFrame(), None
        with source:
            version = self._partition_fingerprint(source.fileno())
            data = source.read()
        # 先释放文件句柄。解析期间即使路径被原子替换，页头和数据仍来自同一份文件。
        return pl.read_parquet(data, glob=False), version

    def _optimistic_upsert_partition(
        self,
        out: Path,
        incoming: pl.DataFrame,
        publication: EnrichedPublication | None,
        *,
        retries: int = 3,
        merge: bool = True,
    ) -> pl.DataFrame:
        """单分区 merge-upsert: polars 读/合并/排序在 _write_lock 外, 锁内只做
        指纹校验 + 原子替换 + commit。

        背景: polars 并发执行存在死锁风险 (见 app.polars_guard), 重活若在
        _write_lock 内悬死, 全局写锁被永久持有, 所有写路径排队冻结。乐观模式
        把读/算移出锁外; 锁内用指纹确认基底未被其他写入者改动, 失配则重试,
        重试耗尽退回锁内直读直写 (正确性优先, 牺牲隔离性)。
        """
        def _merge(existing: pl.DataFrame) -> pl.DataFrame:
            if existing.is_empty():
                return incoming.sort(["symbol", "date"])
            stock_dir = self.store.data_dir if publication and publication.asset_type == "stock" else None
            inc = _carry_forward_dividend_cols(incoming, existing, stock_dir)
            if not merge:
                return inc
            return pl.concat([existing, inc], how="diagonal_relaxed").unique(
                subset=["symbol", "date"], keep="last"
            ).sort(["symbol", "date"])

        for _ in range(retries):
            existing, base_fp = self._read_partition_snapshot(out)
            merged = _merge(existing)
            with self._write_lock:
                if self._partition_fingerprint(out) != base_fp:
                    continue  # 基底被并发写入者改过, 出锁重读重算
                self._write_partition_locked(out, merged, existing, publication)
            return merged
        # 乐观重试耗尽 (罕见: 高频并发写同一分区): 退回锁内全量模式保证正确性
        with self._write_lock:
            existing, _ = self._read_partition_snapshot(out)
            merged = _merge(existing)
            self._write_partition_locked(out, merged, existing, publication)
            return merged

    def _write_partition_locked(
        self,
        out: Path,
        merged: pl.DataFrame,
        existing: pl.DataFrame,
        publication: EnrichedPublication | None,
    ) -> None:
        """锁内的纯文件阶段: 无变化跳过; 否则原子替换 + 提交 generation。"""
        if not existing.is_empty() and existing.equals(merged):
            if publication is not None:
                publication.commit()  # 未写入时为无害空提交
            return
        if publication is None:
            self._atomic_write_parquet(merged, out)
        else:
            # 写/提交失败必须结束发布会话, 否则一次瞬时失败会把 publishing
            # 标记挂到心跳超时, 期间所有读写都报"正在发布"。abandon 按是否
            # 已有分区落盘决定: 未写入 → 恢复 ready; 已写入 → 保持 fail-closed
            # (磁盘可能已换新内容, 不能沿用旧 generation 放行缓存)。
            try:
                publication.write_parquet(merged, out)
                publication.commit()
            except BaseException:
                publication.abandon()
                raise

    def merge_live_daily_asset(self, asset_type: str, df: pl.DataFrame) -> None:
        """按 symbol 合并当天指定资产日K分区。用于少量自选实时，不覆盖全市场。"""
        if df.is_empty() or "date" not in df.columns:
            return
        table = {
            "stock": "kline_daily",
            "index": "kline_index_daily",
            "etf": "kline_etf_daily",
        }.get(asset_type)
        if not table:
            return
        base = self.store.data_dir / table
        dt = df["date"][0]
        ds = dt.isoformat() if hasattr(dt, "isoformat") else str(dt)
        out = base / f"date={ds}" / "part.parquet"
        out.parent.mkdir(parents=True, exist_ok=True)
        self._optimistic_upsert_partition(out, df, None)

    def _with_instrument_metadata(self, asset_type: str, df: pl.DataFrame) -> pl.DataFrame:
        """补齐实时内存缓存所需的维表字段；这些字段不会写入 enriched 分区。"""
        if asset_type not in {"stock", "etf"} or df.is_empty():
            return df
        instruments = self.get_instruments_asset(asset_type)
        if instruments.is_empty() or "symbol" not in instruments.columns:
            return df
        metadata_cols = [
            c for c in ("name", "total_shares", "float_shares")
            if c in instruments.columns and c not in df.columns
        ]
        if not metadata_cols:
            return df
        metadata = instruments.select(["symbol", *metadata_cols]).unique(
            subset=["symbol"], keep="last",
        )
        return df.join(metadata, on="symbol", how="left")

    def merge_live_enriched_asset(self, asset_type: str, df: pl.DataFrame, *, persist: bool = True) -> None:
        """按 symbol 合并当天 enriched 分区和内存缓存。用于少量自选实时。"""
        if df.is_empty() or "date" not in df.columns:
            return
        dt = df["date"][0]
        if asset_type == "stock":
            existing_cache = self._enriched_cache if self._enriched_cache_date == dt else pl.DataFrame()
        elif asset_type == "etf":
            existing_cache = self._etf_enriched_cache if self._etf_enriched_cache_date == dt else pl.DataFrame()
        elif asset_type == "index":
            existing_cache = self._index_enriched_cache if self._index_enriched_cache_date == dt else pl.DataFrame()
        else:
            return

        cache_df = self._with_instrument_metadata(asset_type, df)
        written = None
        if persist:
            written = self.persist_live_enriched_asset(asset_type, df, merge=True)
        if written is not None and not written.is_empty():
            cache_df = _attach_dividend_cols(cache_df, written)
        elif existing_cache is not None and not existing_cache.is_empty():
            cache_df = _carry_forward_dividend_cols(
                cache_df, existing_cache, self.store.data_dir if asset_type == "stock" else None,
            )
        merged_cache = cache_df
        if existing_cache is not None and not existing_cache.is_empty():
            merged_cache = pl.concat([existing_cache, cache_df], how="diagonal_relaxed").unique(
                subset=["symbol", "date"], keep="last"
            )
        merged_cache = merged_cache.sort(["symbol"])
        self._set_live_enriched_cache(asset_type, dt, merged_cache)

    def flush_live_daily(self, df: pl.DataFrame) -> None:
        """覆写当天 kline_daily 分区 (实时行情落盘, 非merge)。"""
        if df.is_empty() or "date" not in df.columns:
            return
        self.flush_live_daily_asset("stock", df)

    def flush_live_daily_asset(self, asset_type: str, df: pl.DataFrame) -> None:
        """覆写当天指定资产日K分区 (实时行情落盘, 非merge)。"""
        if df.is_empty() or "date" not in df.columns:
            return
        table = {
            "stock": "kline_daily",
            "index": "kline_index_daily",
            "etf": "kline_etf_daily",
        }.get(asset_type)
        if not table:
            return
        base = self.store.data_dir / table
        dt = df["date"][0]
        ds = dt.isoformat() if hasattr(dt, "isoformat") else str(dt)
        out = base / f"date={ds}" / "part.parquet"
        out.parent.mkdir(parents=True, exist_ok=True)
        # 覆写语义: 排序在锁外, 锁内只做原子替换。
        df_sorted = df.sort(["symbol", "date"])
        with self._write_lock:
            self._atomic_write_parquet(df_sorted, out)

    def flush_live_enriched(self, df: pl.DataFrame) -> None:
        """覆写当天 kline_daily_enriched 分区 (实时 enriched 落盘, 非merge)。

        内存缓存保留完整指标列供各服务使用，磁盘仅写入 18 列存储列。
        """
        self.flush_live_enriched_asset("stock", df)

    def flush_live_enriched_asset(self, asset_type: str, df: pl.DataFrame, *, persist: bool = True) -> None:
        """覆写当天指定资产 enriched 分区 (实时 enriched 落盘, 非merge)。

        内存缓存与磁盘落盘保持一致的分红因子列 (落盘时已按新价格重算/置空)。
        """
        if df.is_empty() or "date" not in df.columns or asset_type not in {"stock", "etf", "index"}:
            return
        dt = df["date"][0]
        cache_df = self._with_instrument_metadata(asset_type, df).sort(["symbol"])
        written = self.persist_live_enriched_asset(asset_type, df, merge=False) if persist else None
        if written is not None and not written.is_empty():
            cache_df = _attach_dividend_cols(cache_df, written)
        else:
            existing_cache = (
                self._enriched_cache if asset_type == "stock" and self._enriched_cache_date == dt
                else self._etf_enriched_cache if asset_type == "etf" and self._etf_enriched_cache_date == dt
                else self._index_enriched_cache if asset_type == "index" and self._index_enriched_cache_date == dt
                else None
            )
            if existing_cache is not None and not existing_cache.is_empty():
                cache_df = _carry_forward_dividend_cols(
                    cache_df, existing_cache, self.store.data_dir if asset_type == "stock" else None,
                )
        self._set_live_enriched_cache(asset_type, dt, cache_df)

    def _set_live_enriched_cache(self, asset_type: str, dt, df: pl.DataFrame) -> None:
        if asset_type == "stock":
            self._enriched_cache = df
            self._enriched_cache_date = dt
        elif asset_type == "etf":
            self._etf_enriched_cache = df
            self._etf_enriched_cache_date = dt
        elif asset_type == "index":
            self._index_enriched_cache = df
            self._index_enriched_cache_date = dt

    def persist_live_enriched_asset(
        self, asset_type: str, df: pl.DataFrame, *, merge: bool,
    ) -> pl.DataFrame | None:
        """发布盘中快照到磁盘，内存可能已有更新的行情，不能回写缓存。

        返回实际落盘的标准存储帧 (含重算后的分红因子列), 供调用方同步内存。
        """
        if df.is_empty() or "date" not in df.columns or asset_type not in {"stock", "etf", "index"}:
            return None

        from app.indicators.pipeline import _select_storage_cols
        df_storage = _select_storage_cols(df).sort(["symbol"])
        base = self.store.data_dir / enriched_dirname(asset_type)
        dt = df["date"][0]
        ds = dt.isoformat() if hasattr(dt, "isoformat") else str(dt)
        out = base / f"date={ds}" / "part.parquet"
        out.parent.mkdir(parents=True, exist_ok=True)
        publication = (
            EnrichedPublication(self.store.data_dir, asset_type, recover=True)
            if asset_type in {"stock", "etf"}
            else None
        )
        # 覆写也会读取旧的分红指标，同样需要在发布前复核分区版本。
        return self._optimistic_upsert_partition(out, df_storage, publication, merge=merge)
