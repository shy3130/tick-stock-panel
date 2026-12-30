"""指数收盘价兜底查询 — 快路径。

背景: 实时指数缓存为空时 (自定义源未实现 get_realtime_indices), /api/intraday/indices
与总览的指数段都会回退到 kline_index_daily 取「每只指数最近两次收盘价」。
原实现每次请求都对全部 3231 个分区做窗口函数 (2.6~3.8s 单请求), 并发 8 路 12s、
16 路 22s —— 前端 30s 超时就是这么被撞穿的。

本模块把这条兜底查询改成三条约束, 语义不变 (每 symbol 末两根日线 close):
  1. 只读最近 N 个分区 (显式文件列表, DuckDB 不做目录 glob 全扫);
  2. 结果带 TTL 缓存 (数据每日只变一次, TTL 内直接复用);
  3. 同 key 单飞 —— 并发请求排队等第一个算完, 不重复扫描。
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import date
from pathlib import Path

logger = logging.getLogger(__name__)

# 读取分区窗口: 400 个交易日 ≈ 1.6 年, 足以取到任一在交易的指数的末两根日线。
_PARTITION_WINDOW_DEFAULT = 400
_CACHE_TTL_S = 20.0

_lock = threading.Lock()
_cache: dict[tuple, tuple[float, dict[str, tuple[date, float, float]]]] = {}
_compute_lock = threading.Lock()


def _partition_files(data_dir: Path, as_of: date | None, window: int) -> list[str]:
    """返回 kline_index_daily 最近 window 个分区的 part.parquet 绝对路径。"""
    root = Path(data_dir) / "kline_index_daily"
    if not root.is_dir():
        return []
    names = sorted(
        p.name for p in root.iterdir()
        if p.is_dir() and p.name.startswith("date=")
    )
    if as_of is not None:
        cutoff = as_of.isoformat()
        names = [n for n in names if n[5:] <= cutoff]
    files = []
    for name in names[-window:]:
        part = root / name / "part.parquet"
        if part.is_file():
            files.append(part.as_posix())
    return files


def _file_list_sql(files: list[str]) -> str:
    return "[" + ",".join("'" + f.replace("'", "''") + "'" for f in files) + "]"


def _query(repo, files: list[str], symbols: list[str] | None) -> dict[str, tuple[date, float, float]]:
    if not files:
        return {}
    where = ""
    params: list = []
    if symbols:
        where = f"WHERE symbol IN ({', '.join('?' for _ in symbols)})"
        params = list(symbols)
    sql = f"""
        WITH ranked AS (
            SELECT symbol, date, close,
                   row_number() OVER (PARTITION BY symbol ORDER BY date DESC) AS rn
            FROM read_parquet({_file_list_sql(files)})
            {where}
        )
        SELECT symbol,
               max(CASE WHEN rn = 1 THEN date END) AS date,
               max(CASE WHEN rn = 1 THEN close END) AS last_price,
               max(CASE WHEN rn = 2 THEN close END) AS prev_close
        FROM ranked
        WHERE rn <= 2
        GROUP BY symbol
    """
    rows = repo.execute_all(sql, params)
    out: dict[str, tuple[date, float, float]] = {}
    for symbol, dt, last_price, prev_close in rows:
        out[str(symbol)] = (dt, last_price, prev_close)
    return out


def latest_two_closes(
    repo,
    symbols: list[str] | None = None,
    as_of: date | None = None,
    window: int = _PARTITION_WINDOW_DEFAULT,
) -> dict[str, tuple[date, float, float]]:
    """{symbol: (最新日期, 末根 close, 前一根 close)}。

    symbols=None → 全量指数 (约 1721 只, 用于 /api/intraday/indices 无参调用)。
    单飞 + TTL: 并发请求只有一个真正扫盘, 其余等结果。
    """
    if repo is None or not getattr(repo, "store", None):
        return {}
    data_dir = repo.store.data_dir
    key = (
        str(data_dir),
        tuple(symbols) if symbols else None,
        as_of.isoformat() if as_of else None,
        window,
    )
    now = time.monotonic()
    with _lock:
        hit = _cache.get(key)
        if hit is not None and now - hit[0] < _CACHE_TTL_S:
            return hit[1]
        if symbols:
            # 已有全量结果(same dir/window/as_of) → 直接切子集, 不做第二次扫盘
            full = _cache.get((str(data_dir), None, key[2], window))
            if full is not None and now - full[0] < _CACHE_TTL_S:
                return {s: full[1][s] for s in symbols if s in full[1]}

    with _compute_lock:
        with _lock:
            hit = _cache.get(key)
            if hit is not None and time.monotonic() - hit[0] < _CACHE_TTL_S:
                return hit[1]
        files = _partition_files(data_dir, as_of, window)
        try:
            result = _query(repo, files, symbols)
        except Exception as exc:  # noqa: BLE001 - 兜底查询失败交由调用方降级
            logger.warning("指数日线兜底查询失败 (窗口 %d 分区): %s", len(files), exc)
            return {}
        with _lock:
            _cache[key] = (time.monotonic(), result)
    return result


def invalidate() -> None:
    """数据落盘后清缓存 (盘后管道写新分区时调用)。"""
    with _lock:
        _cache.clear()
