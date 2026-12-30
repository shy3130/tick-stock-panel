"""概念归属读取侧统一入口 — THS 主源, 东财 slist 聚合兜底。

2026-11-15 主源切换 (用户拍板): 概念归属优先读 THS 快照
(scripts/fetch_concepts_ths.py 产物, ext_gn_ths/part.parquet);
THS 文件缺失/损坏或个别票缺失时回退东财 slist 聚合产物
(ext_gn_ths/part.parquet.bak_slist_1115, fetch 脚本覆盖写 THS 前备份的真源);
两者皆缺返回空表。只读本地快照, 不在线拉取 (东财 IP 风控, 避免触发)。

兜底文件随「THS 跑稳两周后代码级移除 slist 反扫」一并移除。
"""
from __future__ import annotations

from pathlib import Path

import polars as pl

GN_DIR = "ext_data/ext_gn_ths"
THS_PARQUET = "part.parquet"                       # THS 聚合快照 (主源)
EM_BACKUP_PARQUET = "part.parquet.bak_slist_1115"  # 东财 slist 聚合产物 (兜底)

PAIRS_SCHEMA = {"symbol": pl.String, "所属概念": pl.String}
NAMES_SCHEMA = {"symbol": pl.String, "股票简称": pl.String}


def _gn_file(data_dir: Path, name: str) -> Path:
    return Path(data_dir) / GN_DIR / name


def resolve_active_gn_parquet(data_dir: Path) -> Path | None:
    """读侧当前生效的概念 parquet: THS 优先, 东财兜底; 都缺返回 None。

    返回单文件路径 (snapshot 表直连), 调用方 (ext_data 读侧/视图注册) 据此
    避免 part.parquet 与兜底文件被 glob 双算。
    """
    ths = _gn_file(data_dir, THS_PARQUET)
    if ths.exists():
        return ths
    em = _gn_file(data_dir, EM_BACKUP_PARQUET)
    return em if em.exists() else None


def _read_columns(path: Path, schema: dict[str, pl.DataType]) -> pl.DataFrame:
    try:
        return pl.read_parquet(path, columns=list(schema))
    except Exception:  # noqa: BLE001 — 文件缺失/损坏按空表走兜底链
        return pl.DataFrame(schema=schema)


def load_concept_map(data_dir: Path) -> pl.DataFrame:
    """(symbol, 所属概念) 成分对: THS 优先, THS 缺票由东财补, 双缺返回空表。"""
    ths = _read_columns(_gn_file(data_dir, THS_PARQUET), PAIRS_SCHEMA)
    em = _read_columns(_gn_file(data_dir, EM_BACKUP_PARQUET), PAIRS_SCHEMA)
    if ths.is_empty():
        return em
    if em.is_empty():
        return ths
    missing = em.filter(~pl.col("symbol").is_in(ths["symbol"].unique().to_list()))
    return pl.concat([ths, missing], how="vertical").unique(
        subset=["symbol", "所属概念"], keep="first").sort("symbol")


def load_symbol_names(data_dir: Path) -> dict[str, str]:
    """symbol → 股票简称: THS 优先, THS 缺票由东财补; 双缺返回 {}。"""
    ths = _read_columns(_gn_file(data_dir, THS_PARQUET), NAMES_SCHEMA)
    em = _read_columns(_gn_file(data_dir, EM_BACKUP_PARQUET), NAMES_SCHEMA)
    names: dict[str, str] = {}
    for row in em.iter_rows(named=True):
        if row.get("股票简称"):
            names[row["symbol"]] = row["股票简称"]
    for row in ths.iter_rows(named=True):  # THS 覆盖同名票 (含空值跳过)
        if row.get("股票简称"):
            names[row["symbol"]] = row["股票简称"]
    return names
