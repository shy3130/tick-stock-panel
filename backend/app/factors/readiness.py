"""因子列表的本地数据检查。只判断数据源是否有可用样本，不保证任意回测区间有值。"""
from __future__ import annotations

import logging
from datetime import date
from functools import lru_cache
from pathlib import Path

import polars as pl

from app.backtest.fundamentals import FUNDAMENTAL_FACTORS, load_fundamental_snapshot
from app.factors.ext_factors import ext_column_name
from app.factors.registry import FactorSpec, factor_dependencies, factor_warmup_bars
from app.repository.storage import enriched_partition_dates
from app.services.ext_data import ExtConfigStore

logger = logging.getLogger(__name__)


def _signature(path: Path) -> tuple[int, int]:
    stat = path.stat()
    return stat.st_mtime_ns, stat.st_size


@lru_cache(maxsize=8)
def _financial_fields(root: Path, signature: tuple[int, int], last_day: date) -> frozenset[str]:
    # 复用回测的公告版本校验。只缓存字段集合，文件更换或新增交易日后重新判断。
    snapshot = load_fundamental_snapshot(root)
    if snapshot is None:
        return frozenset()
    published = snapshot.filter(
        pl.col("_announce") < last_day,
        pl.col("symbol").cast(pl.String).str.strip_chars() != "",
    )
    ready = set()
    for fid, spec in FUNDAMENTAL_FACTORS.items():
        source = published[spec["column"]].cast(pl.Float64, strict=False)
        valid = source.is_finite()
        if spec["price_ratio"]:
            valid = valid & (source > 0)
        if valid.any():
            ready.add(fid)
    return frozenset(ready)


@lru_cache(maxsize=512)
def _partition_fields(path: Path, signature: tuple[int, int], fields: tuple[str, ...]) -> frozenset[str]:
    # 一份表只读一次，按回测的规则保留每个标的最后一条记录。零行、全空列均不可用。
    schema = pl.read_parquet_schema(path)
    columns = [name for name in fields if name in schema]
    if "symbol" not in schema or not columns:
        return frozenset()
    df = pl.read_parquet(path, columns=["symbol", *columns], glob=False)
    df = df.filter(pl.col("symbol").cast(pl.String).str.strip_chars() != "").unique("symbol", keep="last")
    return frozenset(name for name in columns if df[name].cast(pl.Float64, strict=False).is_finite().any())


def _extension_hints(root: Path, days: set[str], wanted: set[str]) -> dict[str, str | None]:
    hints: dict[str, str | None] = dict.fromkeys(wanted, "缺少扩展数据")
    for cfg in ExtConfigStore(root).load_all():
        fields = {f.name: ext_column_name(cfg.id, f.name) for f in cfg.fields if f.dtype in ("int", "float")}
        ids = wanted.intersection(fields.values())
        if not ids:
            continue
        if cfg.mode == "snapshot" or cfg.market_level:
            message = "仅有当日快照" if cfg.mode == "snapshot" else "仅支持市场过滤"
            hints.update(dict.fromkeys(ids, message))
            continue
        if "竞价" in cfg.label:
            hints.update(dict.fromkeys(ids, "缺少竞价数据"))
        if not days:
            continue
        directory = root / "ext_data" / cfg.id / "timeseries"
        # 从新到旧查找第一个有效样本。今日空扫描不应抹掉以前可检验的历史。
        for part in sorted(directory.glob("date=*"), reverse=True):
            if part.name[5:] not in days:
                continue
            path = part / "part.parquet"
            try:
                available = _partition_fields(path, _signature(path), tuple(fields))
            except (OSError, pl.exceptions.PolarsError):
                continue
            for name in available:
                hints[fields[name]] = None
            if all(hints[fid] is None for fid in ids):
                break
    return hints


def factor_readiness(
    specs: list[FactorSpec], data_dir: Path | None, asset_type: str | None = None,
) -> dict[str, dict]:
    if data_dir is None:
        return {s.id: {"data_ready": None, "data_hint": "数据目录不可用"} for s in specs}
    dates = enriched_partition_dates(data_dir, asset_type or "stock")
    dependencies = {s.id: factor_dependencies([s.id]) for s in specs}
    required = set().union(*dependencies.values())
    hints: dict[str, str | None] = {}
    financial = required.intersection(FUNDAMENTAL_FACTORS)
    if financial:
        ready = frozenset()
        path = data_dir / "financials" / "metrics" / "part.parquet"
        try:
            if dates and path.is_file():
                ready = _financial_fields(data_dir, _signature(path), dates[-1])
        except (OSError, ValueError, pl.exceptions.PolarsError) as exc:
            logger.warning("财务数据检查失败: %s", type(exc).__name__)
        hints.update(dict.fromkeys(financial - ready, "缺少财务数据"))
    extensions = {fid for fid in required if fid.startswith("ext_")}
    if extensions:
        try:
            hints.update(_extension_hints(data_dir, {d.isoformat() for d in dates}, extensions))
        except OSError as exc:
            logger.warning("扩展数据检查失败: %s", type(exc).__name__)
            hints.update(dict.fromkeys(extensions, "扩展数据不可读"))

    result = {}
    for spec in specs:
        missing = sorted({reason for name in dependencies[spec.id] if (reason := hints.get(name))})
        hint = "、".join(missing) or None
        if asset_type and asset_type not in spec.asset_types:
            hint = "不适用于当前资产"
        elif not hint and not dates:
            hint = "缺少日线数据"
        elif not hint and len(dates) < factor_warmup_bars([spec.id]):
            hint = "日线预热不足"
        result[spec.id] = {"data_ready": hint is None, "data_hint": hint}
    return result
