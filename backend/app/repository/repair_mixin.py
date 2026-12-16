"""精准日 K / 指标修补、非交易记录确认与路径安全校验。"""
from __future__ import annotations

import logging
from datetime import date, datetime
from datetime import time as dt_time
from pathlib import Path

import polars as pl

from app.enriched_generation import EnrichedPublication
from app.market_time import CN_TZ
from app.repository.storage import daily_dirname, enriched_dirname

logger = logging.getLogger(__name__)


class RepairMixin:
    def replace_daily_rows(
        self, asset_type: str, day: date, incoming: pl.DataFrame, *,
        symbols: list[str] | None, backup_dir: Path, remove_symbols: list[str] | None = None,
    ) -> None:
        """修正一个日期的指定股票; symbols=None 仅用于无法读取的整日分区。

        备份与写入在同一仓库写锁内, 失败保留备份。其他日期不参与改写。
        """
        import shutil

        part = self.store.data_dir / daily_dirname(asset_type) / f"date={day}"
        self._validate_repair_path(part)
        self._validate_repair_path(backup_dir)
        removals = set(remove_symbols or [])
        if ((incoming.is_empty() and not removals)
                or not {"symbol", "date"}.issubset(incoming.columns)
                or incoming.filter(pl.col("date") != day).height):
            raise ValueError("修补日K为空或日期与目标分区不符")
        received = set(incoming["symbol"].to_list())
        if symbols is not None and not (received | removals).issubset(symbols):
            raise ValueError("修补日K超出目标股票范围")
        if received & removals:
            raise ValueError("修补和清理的股票不能重叠")
        if symbols is not None and set(symbols) != received | removals:
            raise ValueError("修补日K不完整, 不能丢弃尚未获取的股票")
        paths = sorted(part.glob("*.parquet"))
        fingerprints = {p: self._partition_fingerprint(p) for p in paths}
        if removals - self.daily_repair_nontrading_symbols(asset_type, day, sorted(removals)):
            raise ValueError("无法确认待清理记录为非交易记录, 原数据保持不变")
        base = pl.DataFrame()
        if symbols is not None and paths:
            base = pl.concat([pl.read_parquet(p, glob=False) for p in paths], how="diagonal_relaxed")
            base = base.filter(~pl.col("symbol").is_in(symbols))
        merged = pl.concat([base, incoming], how="diagonal_relaxed").unique(
            subset=["symbol", "date"], keep="last",
        ).sort(["symbol", "date"])
        if merged.is_empty():
            raise ValueError("清理后整日日K为空, 需要完整日K数据, 原数据保持不变")
        with self._write_lock:
            if {p: self._partition_fingerprint(p) for p in part.glob("*.parquet")} != fingerprints:
                raise ValueError("日K在修补期间发生变化, 请重新自检")
            backup_dir.mkdir(parents=True, exist_ok=True)
            for path in paths:
                self._validate_repair_path(path)
                shutil.copy2(path, backup_dir / path.name)
            part.mkdir(parents=True, exist_ok=True)
            out = part / "part.parquet"
            self._atomic_write_parquet(merged, out)
            for path in paths:
                if path != out:
                    path.unlink()

    def validate_daily_repair_target(self, asset_type: str, day: date) -> None:
        self._validate_repair_path(self.store.data_dir / daily_dirname(asset_type) / f"date={day}")

    def daily_repair_nontrading_symbols(self, asset_type: str, day: date, symbols: list[str]) -> set[str]:
        """仅确认本地已有的上市前、零成交及旧日快照遗留, 不从源的空返回推断停牌。

        零成交判据沿用 filter_halt_days, 另允许「未定版快照 + 零成交」的停牌遗留;
        重复行必须全部有依据, 防止删掉同股真实成交。
        指数的零成交量可能是源缺字段, 不套用股票/ETF 的清理规则。
        """
        if not symbols or asset_type not in {"stock", "etf"}:
            return set()
        part = self.store.data_dir / daily_dirname(asset_type) / f"date={day}"
        self._validate_repair_path(part)
        frames = []
        for path in sorted(part.glob("*.parquet")):
            self._validate_repair_path(path)
            scan = pl.scan_parquet(path, glob=False)
            columns = set(scan.collect_schema().names())
            if "symbol" not in columns:
                return set()
            frames.append(scan.filter(pl.col("symbol").is_in(symbols)).select(
                [c for c in ("symbol", "volume", "amount", "quote_ts") if c in columns],
            ).collect())
        if not frames:
            return set()
        rows = pl.concat(frames, how="diagonal_relaxed")
        eligible = pl.lit(False)
        if {"volume", "amount"}.issubset(rows.columns):
            eligible = eligible | ((pl.col("volume").cast(pl.Float64, strict=False) == 0)
                                   & (pl.col("amount").cast(pl.Float64, strict=False) == 0))
        if "quote_ts" in rows.columns:
            start_ms = int(datetime.combine(day, dt_time.min, tzinfo=CN_TZ).timestamp() * 1000)
            ts = pl.col("quote_ts").cast(pl.Int64, strict=False)
            eligible = eligible | ((ts > 0) & (ts < start_ms))
            if "volume" in rows.columns:
                # 停牌日的实时快照会把前一日成交额一起带过来 (实测 volume=0 / amount=1.8亿),
                # 只按「成交量和成交额同时为零」判遗留就永远清不掉这类行, 而权威日K本就不含
                # 零成交行 (normalize_daily 已过滤), 于是修补只能报「源缺数据」。
                # 带 quote_ts 说明该行本就未定版; 权威停牌行 (quote_ts 为空) 不受影响,
                # 且只有数据源当日无返回时才会走到这条判据。
                eligible = eligible | ((ts > 0)
                                       & (pl.col("volume").cast(pl.Float64, strict=False) == 0))
        instruments = self.get_instruments_asset(asset_type)
        if {"symbol", "listing_date"}.issubset(instruments.columns):
            prelisting = instruments.filter(
                pl.col("listing_date").cast(pl.Date, strict=False) > day,
            )["symbol"].to_list()
            eligible = eligible | pl.col("symbol").is_in(prelisting)
        confirmed = rows.group_by("symbol").agg(eligible.fill_null(False).all().alias("nontrading"))
        return set(confirmed.filter(pl.col("nontrading"))["symbol"].to_list())

    def daily_repair_files(self, asset_type: str) -> list[Path]:
        """重算原始历史前验证全部输入路径, 不沿目录或文件链接读取。"""
        base = self.store.data_dir / daily_dirname(asset_type)
        self._validate_repair_path(base)
        paths = sorted(base.glob("date=*/*.parquet"))
        for path in paths:
            self._validate_repair_path(path)
        return paths

    def daily_repair_universe(self, asset_type: str, day: date) -> tuple[list[str], set[str]]:
        """整日回补清单含当前维表和最近前/后完整分区, 保留历史退市标的。

        另返回当日尚可读取的标的: 上游若遗漏这些行, 不能因替换损坏分片把它们丢掉。
        """
        base = self.store.data_dir / daily_dirname(asset_type)

        def read_symbols(part: Path) -> tuple[set[str], bool]:
            paths = list(part.glob("*.parquet"))
            symbols: set[str] = set()
            complete = bool(paths)
            for path in paths:
                self._validate_repair_path(path)
                try:
                    symbols.update(pl.read_parquet(path, glob=False, columns=["symbol"])["symbol"].drop_nulls().to_list())
                except (OSError, pl.exceptions.PolarsError):
                    complete = False
            return symbols, complete

        known, complete = read_symbols(base / f"date={day}")
        instruments = self.get_instruments_asset(asset_type)
        pool = set(instruments["symbol"].drop_nulls().to_list()) if not instruments.is_empty() and "symbol" in instruments.columns else set()
        parts = []
        for part in base.glob("date=*"):
            try:
                value = date.fromisoformat(part.name[5:])
                if value != day:
                    parts.append((value, part))
            except ValueError:
                continue
        for before in (True, False):
            ordered = sorted((p for p in parts if (p[0] < day) == before),
                             key=lambda item: abs((item[0] - day).days))
            for _, part in ordered:
                values, readable = read_symbols(part)
                if values and readable:
                    pool.update(values)
                    break
        if not (pool | known) or (not pool and not complete):
            raise ValueError("无法确定整日回补的标的清单, 请先同步对应资产的维表")
        return sorted(pool | known), known

    def _validate_repair_path(self, path: Path) -> None:
        root = self.store.data_dir.resolve()
        relative = path.relative_to(self.store.data_dir)
        candidate = self.store.data_dir
        for name in relative.parts:
            candidate /= name
            if candidate.is_symlink():
                raise ValueError("日K目录包含链接, 请手动检查目录后再修补")
        if not path.resolve().is_relative_to(root):
            raise ValueError("修补目标位于数据目录以外")

    def replace_enriched_rows(
        self, asset_type: str, frame: pl.DataFrame, *, start: date,
        symbols: list[str], publication: EnrichedPublication,
    ) -> int:
        """发布受影响股票从 start 起的基础指标, 保留同分区其他股票。

        同时处理停牌过滤后消失的旧行, 避免仅 upsert 留下旧的错误状态。
        调用方负责一次逻辑重算的 publication.commit()。
        """
        base = self.store.data_dir / enriched_dirname(asset_type)
        dates = {date.fromisoformat(p.name[5:]) for p in base.glob("date=*") if p.is_dir()}
        if not frame.is_empty():
            dates.update(frame["date"].to_list())
        written = 0
        for day in sorted(d for d in dates if d >= start):
            part = base / f"date={day}"
            self._validate_repair_path(part)
            paths = sorted(part.glob("*.parquet"))
            for path in paths:
                self._validate_repair_path(path)
            fingerprints = {p: self._partition_fingerprint(p) for p in paths}
            existing = (pl.concat([pl.read_parquet(p, glob=False) for p in paths], how="diagonal_relaxed")
                        if paths else pl.DataFrame())
            keep = existing.filter(~pl.col("symbol").is_in(symbols)) if not existing.is_empty() else existing
            incoming = frame.filter(pl.col("date") == day) if not frame.is_empty() else frame
            merged = pl.concat([keep, incoming], how="diagonal_relaxed").sort(["symbol", "date"])
            if merged.equals(existing) and len(paths) <= 1:
                continue
            with self._write_lock:
                if {p: self._partition_fingerprint(p) for p in part.glob("*.parquet")} != fingerprints:
                    raise ValueError("指标数据在修补期间发生变化, 请重新执行修补")
                publication.write_parquet(merged, part / "part.parquet")
                for path in paths:
                    if path.name != "part.parquet":
                        path.unlink()
            written += incoming.height
        return written
