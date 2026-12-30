"""本地接口数据同步 (:3021 local_datasource → 平台库)。

数据链三段(全软件内调度, 全程零窗口, 不注册 OS 计划任务):
  1. 下载     tdx_down quotes --period day/5min --all --format vipdoc (无客户端直连 7727)
  2. 入库     local_datasource/sync.py --daily --minute --adj (subprocess → local.duckdb)
  3. 平台同步 本模块 sync_local_datasets: 源 DuckDB 只读短连接分块拉取 → KlineRepository 落盘

红线:
  - 源 DuckDB 一律 read_only=True 且按块短连接(用完即关, 与 :3021 服务共存不锁库),
    绝不写源文件, 绝不停 :3021;
  - 不改 local_datasource/ 任何文件;
  - 分钟K以原始价(事实层)落盘, 复权投影在读取时按 adj_factor 应用(见 services/minute_adjust):
    平台 kline_minute 为空库时直接切 .raw_basis 新基准; 存量旧基准(前复权口径)时拒绝导入,
    避免混合口径污染(先跑 migrate_minute_to_raw 再同步)。

幂等: 按 (symbol, date / bar_time) 已存在跳过; minute5 走 anti-join 只插缺失键, 复跑写 0 行。
源里没有的数据如实记 0 行并在结果里列明, 不造数。
"""
from __future__ import annotations

import copy
import glob
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path

import duckdb
import polars as pl

from app.data_providers.minute_normalizer import (
    CANONICAL_MINUTE_COLS as CANONICAL_MINUTE_COLS,
)
from app.data_providers.minute_normalizer import (
    _enforce_minute_beijing_wallclock,
)
from app.services.kline_sync import (
    _merge_adj_factor_store,
    _normalize_daily,
    _write_minute_partition,
)
from app.services.minute_adjust import mark_minute_basis_raw, minute_basis_is_raw

logger = logging.getLogger(__name__)

ProgressCb = Callable[..., None]

# 每 500 只打一条进度(带 ETA)
_CHUNK_SYMBOLS = 500
_SOURCE_DB_ENV = "LOCAL_SOURCE_DB"
_CREATE_NO_WINDOW = 0x08000000  # Windows: 子进程零窗口
_SUBPROCESS_TIMEOUT_S = 90 * 60

LOCAL_DATASETS = ("daily", "minute5", "adj_factor", "financial")
_CHAIN_STAGES = ("download", "ingest", "import")

# 状态接口每次要对源库跑 8 次 count(*)/max() (kline_daily 近两千万行, 单次 count 约
# 0.9s), 一次要 6s; 前端在任务进行中每 5s 轮询 → 请求首尾相接, 把源库读满。
# TTL 必须大于单次计算耗时, 否则每次都 miss (5s 时实测仍然每次 6s);
# 取 30s + 单飞 (同一时刻只有一次计算), 同步结束后显式 invalidate。
_STATUS_TTL_S = 30.0
_STATUS_LOCK = threading.Lock()
_STATUS_CACHE: tuple[float, dict] | None = None


def _noop(stage: str, pct: int, msg: str, stage_pct: int | None = None,
          **kwargs) -> None:
    return None


def project_root() -> Path:
    return Path(__file__).resolve().parents[3]


def source_db_path() -> Path:
    """:3021 的落盘库路径; 可用 LOCAL_SOURCE_DB 覆盖(打包部署等场景)。"""
    env = os.environ.get(_SOURCE_DB_ENV)
    if env:
        return Path(env)
    return project_root() / "local_datasource" / "data" / "local.duckdb"


def _open_source(db_path: Path, retries: int = 6) -> duckdb.DuckDBPyConnection:
    """只读打开源库; 与 :3021 的读/写短连接共存, 锁冲突按指数退避重试(对齐 dscore.connect_read)。"""
    last: Exception | None = None
    for i in range(max(1, retries)):
        try:
            return duckdb.connect(str(db_path), read_only=True)
        except Exception as e:  # noqa: BLE001 - 锁竞争是常态路径, 短退避后重试
            last = e
            time.sleep(0.2 * (2**i))
    raise RuntimeError(f"本地源库只读打开失败(可能被 :3021 长事务占用): {last}")


def _fetch_pl(sql: str, params: list | None = None) -> pl.DataFrame:
    """短连接取一块数据: 开→查→关, 不长期持有源库锁。"""
    db_path = source_db_path()
    if not db_path.exists():
        raise FileNotFoundError(f"本地源库不存在: {db_path} (请确认 :3021 的 local_datasource 已落盘)")
    con = _open_source(db_path)
    try:
        try:
            return pl.from_arrow(con.execute(sql, params or []).arrow())
        except ValueError:
            # 空结果集(0 batch)无法推断 schema → 空帧; 调用方只读 height
            return pl.DataFrame()
    finally:
        con.close()


def _max_partition_date(base: Path) -> date | None:
    if not base.exists():
        return None
    latest: date | None = None
    for d in base.glob("date=*"):
        try:
            dt = date.fromisoformat(d.name.removeprefix("date="))
        except ValueError:
            continue
        if latest is None or dt > latest:
            latest = dt
    return latest


def _normalize_code(raw: str) -> str:
    """600519 → 600519.SH; 已带后缀原样透传。

    裸 8 开头二段式：88xxxx=上证板块指数段(88段) → .SH；其余 8 开头
    (83/87 等北交所股票) → .BJ。此前一律补 .BJ 把 880008 判成股票，
    _is_index_symbol BJ 分支只认 899 → IN 子句不命中 → 静默 0 行。
    裸 9 开头二段式（四轮 finding-4）：920xxx=北交所新代码段 → .BJ；其余 9 开头
    (900xxx 等 B 股) → 维持 .SH。只影响裸码入口，带后缀一律透传。
    """
    s = raw.strip().upper()
    if "." in s or len(s) != 6 or not s.isdigit():
        return s
    if s[0] == "8":
        suffix = "SH" if s.startswith("88") else "BJ"
    elif s[0] == "9":
        # 四轮 finding-4：北交所新代码段 920xxx 归 .BJ；其余 9 开头维持 .SH（B股）
        suffix = "BJ" if s.startswith("920") else "SH"
    else:
        suffix = {0: "SZ", 3: "SZ", 6: "SH", 4: "BJ"}.get(int(s[0]), "SZ")
    return f"{s}.{suffix}"


def _selfcheck() -> None:
    """三轮 finding-3 / 四轮 finding-4 回归锚：裸 88 段落 .SH 指数段、北交所仍 .BJ、
    裸 920xxx 落 .BJ、其余 9 开头维持 .SH。"""
    assert _normalize_code("880008") == "880008.SH", _normalize_code("880008")
    assert _normalize_code("833171") == "833171.BJ", _normalize_code("833171")
    assert _normalize_code("000001") == "000001.SZ", _normalize_code("000001")
    assert _normalize_code("000001.SH") == "000001.SH"
    assert _normalize_code("920002") == "920002.BJ", _normalize_code("920002")
    assert _normalize_code("900901") == "900901.SH", _normalize_code("900901")
    assert _is_index_symbol(_normalize_code("880008")), "880008.SH 应判为指数"
    print("selfcheck _normalize_code: 6/6 PASS (880008.SH / 833171.BJ / "
          "000001.SZ / 000001.SH 原样 / 920002.BJ / 900901.SH)")


# 指数类代码前缀（按交易所后缀）。backend 进程不引入 local_datasource 依赖链，
# 这里是独立副本 —— 与 tdx_down.index_bars.is_index_symbol /
# local_datasource.sources.is_index_symbol 三处保持同步（任一改动必须同步其余）。
_INDEX_PREFIX_BY_SUFFIX = {"SH": ("000", "880", "881", "999"), "SZ": ("399",), "BJ": ("899",)}


def _is_index_symbol(symbol: str) -> bool:
    """统一指数判定（000xxx.SH=指数、000xxx.SZ=股票，按后缀区分）。
    无后缀时只按前缀可唯一判定的段（88/999/399/899）判定；000 歧义按股票处理。"""
    s = (symbol or "").strip().upper()
    code, _, ex = s.partition(".")
    prefixes = _INDEX_PREFIX_BY_SUFFIX.get(ex)
    if prefixes:
        return code.startswith(prefixes)
    return code.startswith(("880", "881", "999", "399", "899"))


def _source_symbols(con_sql_table: str, codes: list[str] | None, where_extra: str = "") -> list[str]:
    params: list = []
    where = [w for w in (where_extra,) if w]
    if codes:
        normalized = [_normalize_code(c) for c in codes]
        where.append("symbol IN (" + ", ".join("?" * len(normalized)) + ")")
        params.extend(normalized)
    sql = f"SELECT DISTINCT symbol FROM {con_sql_table}"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY symbol"
    df = _fetch_pl(sql, params)
    return [] if df.is_empty() else df["symbol"].to_list()


def _chunks(items: list, size: int) -> list[list]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _fmt_eta(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds >= 3600:
        return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"
    if seconds >= 60:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds}s"


class _Pct:
    """把阶段内 0-100 的进度映射到整体区间的 emit 适配器。"""

    def __init__(self, emit: ProgressCb, stage: str, base: int, span: int) -> None:
        self._emit = emit
        self.stage = stage
        self._base = base
        self._span = max(1, span)

    def __call__(self, pct: int, msg: str, stage_pct: int | None = None,
                 skip_log: bool = False) -> None:
        overall = self._base + int(self._span * max(0, min(100, pct)) / 100)
        self._emit(self.stage, overall, msg, stage_pct=stage_pct, skip_log=skip_log)


# ================================================================
# 数据集导入
# ================================================================

_DAILY_SELECT = "symbol, trade_date AS date, open, high, low, close, volume, amount"
_MINUTE_SELECT = "symbol, bar_time AS datetime, open, high, low, close, volume, amount"


def _import_daily(repo, pct: _Pct, codes: list[str] | None, mode: str) -> dict:
    """日K: 增量=平台最新分区之后的新交易日; full=全历史(按 500 只分块 upsert)。"""
    data_dir = repo.store.data_dir
    platform_last = _max_partition_date(data_dir / "kline_daily")
    full = mode == "full" or platform_last is None
    symbols = _source_symbols("kline_daily", codes)
    result: dict = {
        "source_symbols": len(symbols),
        "platform_last_date": platform_last.isoformat() if platform_last else None,
        "mode": "full" if full else "incremental",
        "source_rows": 0,
        "written_rows": 0,
        "chunks": 0,
    }
    if not symbols:
        pct(100, "[daily] 源库无符合条件的标的, 0 行", 100)
        return result
    if not full and platform_last is not None:
        result["since_date"] = (platform_last + timedelta(days=1)).isoformat()

    chunks = _chunks(symbols, _CHUNK_SYMBOLS)
    started = time.time()
    for i, chunk in enumerate(chunks):
        sql = f"SELECT {_DAILY_SELECT} FROM kline_daily WHERE symbol IN ({', '.join('?' * len(chunk))})"
        params: list = list(chunk)
        if not full and platform_last is not None:
            sql += " AND trade_date > ?"
            params.append(platform_last)
        df = _fetch_pl(sql, params)
        result["source_rows"] += df.height
        if df.is_empty():
            pct(int((i + 1) / len(chunks) * 100),
                f"[daily] 分块 {i + 1}/{len(chunks)} 本块 0 行", int((i + 1) / len(chunks) * 100))
            continue
        norm = _normalize_daily(df)
        if norm.is_empty():
            continue
        # 指数段（880/881 及 SH 000/999、SZ 399、BJ 899）= 指数, 归 kline_index_daily,
        # 防止混回股票表; 判定走统一 _is_index_symbol（与 tdx_down/sources.py 同步）,
        # 000xxx.SZ 是股票不会误分流 (2026-11-15 88段解码修复后源库已按指数存, 平台侧同步分流)
        is_sector = norm["symbol"].map_elements(_is_index_symbol, return_dtype=pl.Boolean)
        sector_df = norm.filter(is_sector)
        stock_df = norm.filter(~is_sector)
        if not sector_df.is_empty():
            repo.append_daily_asset("index", sector_df)
            result.setdefault("sector_index_rows", 0)
            result["sector_index_rows"] += sector_df.height
        if not stock_df.is_empty():
            repo.append_daily(stock_df)
        result["written_rows"] += norm.height
        result["chunks"] += 1
        elapsed = time.time() - started
        done_pct = (i + 1) / len(chunks) * 100
        eta = elapsed / (i + 1) * (len(chunks) - i - 1) if elapsed > 0 else 0.0
        pct(int(done_pct),
            f"[daily] 分块 {i + 1}/{len(chunks)} 已写 {result['written_rows']} 行, "
            f"预计剩余 {_fmt_eta(eta)}", int(done_pct))
    repo.refresh_view("kline_daily", f"{data_dir.as_posix()}/kline_daily/**/*.parquet")
    repo.refresh_view("kline_index_daily", f"{data_dir.as_posix()}/kline_index_daily/**/*.parquet")
    pct(100, f"[daily] 完成: 源 {result['source_rows']} 行 → 写 {result['written_rows']} 行", 100)
    return result


def _import_minute5(repo, pct: _Pct, codes: list[str] | None, mode: str) -> dict:
    """5分钟线: 原始价落盘(事实层), 已存在 (symbol, bar_time) 跳过(anti-join), 复跑写 0 行。"""
    data_dir = repo.store.data_dir
    minute_dir = data_dir / "kline_minute"
    platform_last = _max_partition_date(minute_dir)
    has_store_data = platform_last is not None
    if has_store_data and not minute_basis_is_raw(data_dir):
        raise ValueError(
            "平台 kline_minute 存量数据为旧前复权基准, 与本地 5m 原始价口径不一致; "
            "请先迁移为原始基准(migrate_minute_to_raw)后再执行本地同步")
    if not has_store_data and not minute_basis_is_raw(data_dir):
        # 空库直接切新基准: 事实层存原始价, 读取时按 adj_factor 做前复权投影(架构既定方向)
        mark_minute_basis_raw(data_dir)
        logger.info("kline_minute 空库, 已创建 .raw_basis 标记(原始价基准)")

    full = mode == "full" or platform_last is None
    symbols = _source_symbols("kline_minute", codes, where_extra="period='5m'")
    requested = {_normalize_code(c) for c in codes} if codes else set()
    result: dict = {
        "source_symbols": len(symbols),
        "platform_last_date": platform_last.isoformat() if platform_last else None,
        "mode": "full" if full else "incremental",
        "source_rows": 0,
        "written_rows": 0,
        "chunks": 0,
        "source_symbols_seen": [],
    }
    if not symbols:
        pct(100, "[minute5] 源库无符合条件的标的, 0 行", 100)
        return result

    chunks = _chunks(symbols, _CHUNK_SYMBOLS)
    started = time.time()
    for i, chunk in enumerate(chunks):
        sql = (f"SELECT {_MINUTE_SELECT} FROM kline_minute "
               f"WHERE period='5m' AND symbol IN ({', '.join('?' * len(chunk))})")
        params: list = list(chunk)
        if not full and platform_last is not None:
            sql += " AND bar_time > ?"
            params.append(datetime.combine(platform_last, datetime.min.time()))
        df = _fetch_pl(sql, params)
        result["source_rows"] += df.height
        if not df.is_empty():
            seen = set(df["symbol"].unique().to_list())
            result["source_symbols_seen"].extend(seen)
        if df.is_empty():
            continue
        norm = _enforce_minute_beijing_wallclock(df, source="local.duckdb")
        casts = [pl.col(c).cast(pl.Float64, strict=False) for c in CANONICAL_MINUTE_COLS[2:]]
        casts.append(pl.col("datetime").cast(pl.Datetime("us")))
        norm = norm.select(
            [pl.col(c).cast(pl.Utf8) if c == "symbol" else pl.col(c) for c in CANONICAL_MINUTE_COLS],
        ).with_columns(casts).drop_nulls(subset=["symbol", "datetime"])
        if norm.is_empty():
            continue
        written = _write_minute_partition(norm, minute_dir, missing_only=True)
        if written:
            result["chunks"] += 1
        result["written_rows"] += written
        done_pct = (i + 1) / len(chunks) * 100
        elapsed = time.time() - started
        eta = elapsed / (i + 1) * (len(chunks) - i - 1) if elapsed > 0 else 0.0
        pct(int(done_pct),
            f"[minute5] 分块 {i + 1}/{len(chunks)} 已写 {result['written_rows']} 行, "
            f"预计剩余 {_fmt_eta(eta)}", int(done_pct))
    repo.refresh_view("kline_minute", f"{data_dir.as_posix()}/kline_minute/**/*.parquet")
    if codes:
        missing = sorted(requested - set(result["source_symbols_seen"]))
        result["symbols_no_data"] = missing
        if missing:
            pct(100, f"[minute5] 源库无 5m 数据的标的 {len(missing)} 只(如实记 0 行): "
                     f"{', '.join(missing[:20])}", 100)
    pct(100,
        f"[minute5] 完成: 源 {result['source_rows']} 行 → 写 {result['written_rows']} 行"
        f"(覆盖 {len(set(result['source_symbols_seen']))} 只)", 100)
    return result


def _import_adj_factor(repo, pct: _Pct, codes: list[str] | None, mode: str) -> dict:
    """除权因子: 全量合并进 adj_factor/all.parquet, 新键或因子变化才落盘(幂等)。"""
    params: list = []
    where = ""
    if codes:
        normalized = [_normalize_code(c) for c in codes]
        where = " WHERE symbol IN (" + ", ".join("?" * len(normalized)) + ")"
        params = normalized
    df = _fetch_pl(f"SELECT symbol, trade_date, ex_factor FROM adj_factor{where}", params)
    result: dict = {"source_rows": df.height, "written_rows": 0, "changed_symbols": 0}
    if df.is_empty():
        pct(100, "[adj_factor] 源库 0 行", 100)
        return result
    norm = df.with_columns(
        pl.col("trade_date").cast(pl.Date, strict=False),
        pl.col("ex_factor").cast(pl.Float64, strict=False),
    ).drop_nulls(subset=["symbol", "trade_date", "ex_factor"])
    out = repo.store.data_dir / "adj_factor" / "all.parquet"
    added, changed = _merge_adj_factor_store(out, norm)
    repo.refresh_view("adj_factor", f"{repo.store.data_dir.as_posix()}/adj_factor/**/*.parquet")
    result["written_rows"] = added
    result["changed_symbols"] = len(changed)
    pct(100, f"[adj_factor] 完成: 源 {df.height} 行 → 新增 {added} 行"
             f"(因子变化 {len(changed)} 只)", 100)
    return result


def _import_financial(repo, pct: _Pct, codes: list[str] | None, mode: str) -> dict:
    """财务: :3021 financial_report → 平台 metrics, share_capital → shares (键: symbol, period_end)。"""
    from app.services.financial_sync import _merge_report_history, _write_table, get_financial_df

    params: list = []
    where = ""
    if codes:
        normalized = [_normalize_code(c) for c in codes]
        where = " WHERE symbol IN (" + ", ".join("?" * len(normalized)) + ")"
        params = normalized

    metrics = _fetch_pl(
        "SELECT symbol, report_date AS period_end, eps, eps_deducted, retained_per_share, "
        "bvps, cap_reserve_per_share, roe, ocf_per_share, revenue, operating_cost, "
        "net_profit, net_profit_attrib, total_assets, total_liab, equity, cash, "
        "ocf_net, icf_net, fcf_net "
        f"FROM financial_report{where}", params)
    if not metrics.is_empty():
        metrics = metrics.with_columns(pl.col("period_end").cast(pl.Date, strict=False))

    shares = _fetch_pl(
        "SELECT symbol, report_date AS period_end, total_share, float_share AS float_shares "
        f"FROM share_capital{where}", params)
    if not shares.is_empty():
        shares = shares.with_columns(pl.col("period_end").cast(pl.Date, strict=False))

    # :3021 财报无公告日, announce_date 不提供(置空) → 财务因子点时化不激活, 仅财务分析可用
    written: dict[str, int] = {}
    for table, new in (("metrics", metrics), ("shares", shares)):
        pct(50 if table == "metrics" else 75, f"[financial] 合并 {table} 表…",
            50 if table == "metrics" else 75)
        existing = get_financial_df(repo.store.data_dir, table)
        merged = _merge_report_history(existing, new)
        added = merged.height - existing.height
        _write_table(table, merged, repo.store.data_dir)
        written[table] = added
    pct(100,
        f"[financial] 完成: metrics 新增 {written.get('metrics', 0)} 行, "
        f"shares 新增 {written.get('shares', 0)} 行", 100)
    return {
        "source_rows": metrics.height + shares.height,
        "written_rows": sum(written.values()),
        "tables": written,
    }


def sync_local_datasets(
    repo,
    datasets: list[str],
    codes: list[str] | None = None,
    mode: str = "incremental",
    on_progress: ProgressCb | None = None,
) -> dict:
    """把 :3021 的 local.duckdb 数据同步进平台库(只读源, 幂等, 进度上报)。"""
    unknown = [d for d in datasets if d not in LOCAL_DATASETS]
    if unknown:
        raise ValueError(f"未知数据集: {unknown}; 可选 {list(LOCAL_DATASETS)}")
    if mode not in ("incremental", "full"):
        raise ValueError(f"mode 仅支持 incremental/full, 收到 {mode!r}")
    if not datasets:
        raise ValueError("datasets 为空")
    emit = on_progress or _noop

    started = time.time()
    emit("local_import", 2, f"开始本地同步: {datasets} ({mode})…")
    span = 96 // len(datasets)
    results: dict[str, dict] = {}
    importers = {
        "daily": _import_daily,
        "minute5": _import_minute5,
        "adj_factor": _import_adj_factor,
        "financial": _import_financial,
    }
    for i, ds in enumerate(datasets):
        pct = _Pct(emit, f"local_{ds}", 2 + i * span, span)
        results[ds] = importers[ds](repo, pct, codes, mode)
    emit("local_import", 100, f"本地同步完成, 用时 {_fmt_eta(time.time() - started)}", 100)
    invalidate_status_cache()
    return {"mode": mode, "datasets": results, "duration_s": round(time.time() - started, 1)}


# ================================================================
# 下载链 (tdx_down → local_datasource sync.py → 平台同步)
# ================================================================

def _read_chain_config() -> dict:
    cfg_path = project_root() / "local_datasource" / "config.json"
    cfg: dict = {}
    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001 - 配置损坏不阻塞, 退回环境变量/默认
            logger.warning("读取 local_datasource/config.json 失败: %s", e)
    return {
        "source_db": str(source_db_path()),
        "local_datasource_root": str(project_root() / "local_datasource"),
        "tdx_down_root": os.environ.get("TDX_DOWN_ROOT") or cfg.get("tdx_down_path") or "",
        "vipdoc_dir": cfg.get("vipdoc_dir") or "",
    }


def resolve_tdx_down_python(tdx_down_root: str) -> str:
    """解析能跑 tdx_down 的解释器: TDX_DOWN_PYTHON > PATH 上的 python, 并实测 import pytdx。

    只试一个候选是不够的: PATH 上的 python 往往是别的 venv (实测本机 PATH 的 python 是
    hermes venv, 没有 pytdx), 于是 `chain.python_ok=false` → download 阶段直接失败。
    这里按顺序逐个探测, 用第一个能 import pytdx 的。
    """
    return _probe_pytdx(_pytdx_candidate_pythons())


def _pytdx_candidate_pythons() -> list[str]:
    cands: list[str] = []
    env = os.environ.get("TDX_DOWN_PYTHON")
    if env:
        cands.append(env)
    for name in ("python", "python3"):
        found = shutil.which(name)
        if found:
            cands.append(found)
    cands.append(sys.executable)          # 面板自己的 .venv 通常就带 pytdx
    cands += sorted(glob.glob(r"C:\Python3*\python.exe"), reverse=True)
    seen, uniq = set(), []
    for c in cands:
        key = os.path.normcase(os.path.abspath(c))
        if key not in seen:
            seen.add(key)
            uniq.append(c)
    return uniq


def _probe_pytdx(candidates: list[str]) -> str:
    errs: list[str] = []
    for candidate in candidates:
        try:
            probe = subprocess.run(
                [candidate, "-c", "import pytdx"],
                capture_output=True, text=True, timeout=60,
                creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except Exception as e:                                    # noqa: BLE001
            errs.append(f"{candidate}: 无法执行 ({e})")
            continue
        if probe.returncode == 0:
            return candidate
        errs.append(f"{candidate}: {probe.stderr.strip()[-160:]}")
    raise RuntimeError(
        "找不到带 pytdx 的解释器; 试过:\n  " + "\n  ".join(errs) +
        "\n可用环境变量 TDX_DOWN_PYTHON 指定")


def _run_subprocess_stream(cmd: list[str], cwd: str, pct: _Pct,
                           label: str) -> dict:
    """跑子进程并流式把 stdout 收进 job 日志(零窗口); 返回 returncode 与日志尾。"""
    tail: list[str] = []
    started = time.time()
    logger.info("local chain %s: %s (cwd=%s)", label, " ".join(cmd), cwd)
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    assert proc.stdout is not None
    try:
        line_count = 0
        for line in proc.stdout:
            line = line.rstrip()
            if not line:
                continue
            tail.append(line)
            if len(tail) > 80:
                tail = tail[-80:]
            line_count += 1
            # 每行都心跳, 但同阶段日志压缩(只留最后一条), 取消经 progress 抛 JobCancelledError
            pct(min(95, line_count % 95), f"[{label}] {line[-200:]}", skip_log=True)
        proc.wait(timeout=_SUBPROCESS_TIMEOUT_S)
    finally:
        if proc.poll() is None:  # 取消/异常路径: 终止子进程, 不留后台残留
            proc.kill()
            proc.wait(timeout=10)
    pct(100, f"[{label}] 退出码 {proc.returncode}, 用时 {_fmt_eta(time.time() - started)}", 100)
    if proc.returncode != 0:
        raise RuntimeError(f"{label} 失败(退出码 {proc.returncode}): " + "\n".join(tail[-15:]))
    return {"returncode": proc.returncode, "tail": tail[-15:], "seconds": round(time.time() - started, 1)}


def run_download_chain(
    repo,
    stages: list[str] | None = None,
    on_progress: ProgressCb | None = None,
) -> dict:
    """三段链: 下载(tdx_down 日线+5分钟) → 入库(sync.py --daily --minute --adj) → 平台同步。"""
    unknown = [s for s in (stages or []) if s not in _CHAIN_STAGES]
    if unknown:
        raise ValueError(f"未知链路阶段: {unknown}; 可选 {list(_CHAIN_STAGES)}")
    run_stages = list(stages) if stages else list(_CHAIN_STAGES)
    emit = on_progress or _noop
    cfg = _read_chain_config()
    if not cfg["tdx_down_root"] or not Path(cfg["tdx_down_root"]).exists():
        raise FileNotFoundError(f"tdx_down 目录不存在: {cfg['tdx_down_root']!r} (检查 TDX_DOWN_ROOT 或 local_datasource/config.json)")
    span = 96 // len(run_stages)
    started = time.time()
    emit("local_chain", 2, f"开始本地数据链: {' → '.join(run_stages)}")

    out: dict = {"stages": {}, "config": cfg}
    for i, stage in enumerate(run_stages):
        pct = _Pct(emit, f"chain_{stage}", 2 + i * span, span)
        if stage == "download":
            py = resolve_tdx_down_python(cfg["tdx_down_root"])
            out["stages"]["tdx_down_python"] = py
            for period in ("day", "5min"):
                out["stages"][f"download_{period}"] = _run_subprocess_stream(
                    [py, "-m", "tdx_down", "quotes", "--period", period, "--all", "--format", "vipdoc"],
                    cfg["tdx_down_root"], pct, f"download_{period}")
        elif stage == "ingest":
            out["stages"]["ingest"] = _run_subprocess_stream(
                [sys.executable, "-I", "sync.py", "--daily", "--minute", "--adj"],
                cfg["local_datasource_root"], pct, "ingest")
        elif stage == "import":
            stage_index = i  # 绑定当前阶段序号, 避免闭包捕获循环变量
            out["stages"]["import"] = sync_local_datasets(
                repo, ["daily", "minute5", "adj_factor"], mode="incremental",
                on_progress=lambda s, p, m, _i=stage_index, **kw: emit(
                    s, min(98, 2 + _i * span + int(span * p / 100)), m, **kw))
    emit("local_chain", 100, f"本地数据链完成, 用时 {_fmt_eta(time.time() - started)}", 100)
    invalidate_status_cache()
    return {"stages_run": run_stages, "detail": out["stages"], "duration_s": round(time.time() - started, 1)}


# ================================================================
# 状态 (前端「本地接口同步」区块展示)
# ================================================================

def _safe_count(sql: str, params: list | None = None) -> int:
    try:
        return int(_fetch_pl(sql, params).item())
    except Exception as e:  # noqa: BLE001 - 源库缺失/表缺失时如实报 0
        logger.warning("本地源库统计失败 %s: %s", sql, e)
        return 0


def _parquet_rows_if_exists(path: Path) -> int | None:
    if not path.exists():
        return None
    try:
        return pl.scan_parquet(path).select(pl.len()).collect().item()
    except Exception as e:  # noqa: BLE001
        logger.warning("读取 parquet 行数失败 %s: %s", path, e)
        return None


def _latest_day_rows_short(repo, ds: str, day_iso: str) -> bool:
    """最新交易日平台行数是否少于源 (分区存在但只覆盖了部分标的)。"""
    try:
        if ds == "daily":
            plat = repo.execute_one(
                "SELECT count(*) FROM kline_daily WHERE date = ?", [day_iso])
            src = _safe_count("SELECT count(*) FROM kline_daily WHERE trade_date = ?", [day_iso])
        else:
            nxt = (date.fromisoformat(day_iso).toordinal() + 1)
            nxt_iso = date.fromordinal(nxt).isoformat()
            plat = repo.execute_one(
                "SELECT count(*) FROM kline_minute WHERE datetime >= ? AND datetime < ?",
                [day_iso, nxt_iso])
            src = _safe_count(
                "SELECT count(*) FROM kline_minute WHERE period='5m' "
                "AND bar_time >= ? AND bar_time < ?", [day_iso, nxt_iso])
        return bool(plat and src and src > (plat[0] or 0) * 1.05)
    except Exception as e:  # noqa: BLE001 - 统计失败不阻塞状态展示
        logger.warning("最新交易日行数比对失败 %s %s: %s", ds, day_iso, e)
        return False


def local_import_status(repo) -> dict:
    """源/平台两侧的数据集概况, 供前端卡片展示缺口 (30s TTL + 单飞, 见 _STATUS_TTL_S)。"""
    global _STATUS_CACHE
    with _STATUS_LOCK:
        cached = _STATUS_CACHE
        if cached is not None and time.monotonic() - cached[0] < _STATUS_TTL_S:
            return copy.deepcopy(cached[1])
        # 持锁计算: 并发轮询排队等同一次结果, 不会各算一遍把源库读满
        value = _build_local_import_status(repo)
        _STATUS_CACHE = (time.monotonic(), value)
    return copy.deepcopy(value)


def invalidate_status_cache() -> None:
    """清空状态缓存 (本地同步/下载链跑完后调用, 让下一次查询立刻看到新数据)。"""
    global _STATUS_CACHE
    with _STATUS_LOCK:
        _STATUS_CACHE = None


def _build_local_import_status(repo) -> dict:
    """源/平台两侧的数据集概况 (未缓存的实际计算, 每次约 5~6s)。"""
    db_path = source_db_path()
    exists = db_path.exists()
    cfg = _read_chain_config()
    tdx_py: str | None = None
    pytdx_ok = False
    if exists and cfg["tdx_down_root"]:
        try:
            tdx_py = resolve_tdx_down_python(cfg["tdx_down_root"])
            pytdx_ok = True
        except Exception as e:  # noqa: BLE001 - 状态接口如实呈现, 不抛
            tdx_py = os.environ.get("TDX_DOWN_PYTHON") or shutil.which("python")
            logger.warning("tdx_down 解释器探测失败: %s", e)

    datasets: dict[str, dict] = {}
    data_dir = repo.store.data_dir
    platform_last = {
        "daily": _max_partition_date(data_dir / "kline_daily"),
        "minute5": _max_partition_date(data_dir / "kline_minute"),
    }
    adj_out = data_dir / "adj_factor" / "all.parquet"
    fin_out = data_dir / "financials" / "metrics" / "part.parquet"
    source_latest_sql = {
        "daily": "SELECT max(trade_date) FROM kline_daily",
        "minute5": "SELECT max(bar_time) FROM kline_minute WHERE period='5m'",
        "adj_factor": "SELECT max(trade_date) FROM adj_factor",
        "financial": "SELECT max(report_date) FROM financial_report",
    }
    source_rows_sql = {
        "daily": "SELECT count(*) FROM kline_daily",
        "minute5": "SELECT count(*) FROM kline_minute WHERE period='5m'",
        "adj_factor": "SELECT count(*) FROM adj_factor",
        "financial": "SELECT count(*) FROM financial_report",
    }
    for ds in LOCAL_DATASETS:
        entry: dict = {}
        if exists:
            entry["source_rows"] = _safe_count(source_rows_sql[ds])
            try:
                val = _fetch_pl(source_latest_sql[ds]).item()
                entry["source_latest"] = str(val) if val is not None else None
            except Exception:  # noqa: BLE001
                entry["source_latest"] = None
        else:
            entry["source_rows"] = 0
            entry["source_latest"] = None
        if ds in platform_last:
            entry["platform_last_date"] = (
                platform_last[ds].isoformat() if platform_last[ds] else None)
            entry["pending"] = bool(exists and entry["source_latest"] and (
                entry["platform_last_date"] is None
                or entry["source_latest"][:10] > entry["platform_last_date"]
                # 最新交易日两侧都有分区时, 比对当日行数 (分区存在≠全市场齐)
                or _latest_day_rows_short(repo, ds, entry["source_latest"][:10])))
        elif ds == "adj_factor":
            entry["platform_rows"] = _parquet_rows_if_exists(adj_out)
            entry["pending"] = bool(exists and entry["source_rows"] > 0
                                    and (entry["platform_rows"] or 0) < entry["source_rows"])
        else:
            entry["platform_rows"] = _parquet_rows_if_exists(fin_out)
            entry["pending"] = bool(exists and entry["source_rows"] > 0
                                    and not (entry["platform_rows"] or 0))
        datasets[ds] = entry
    return {
        "source_db": str(db_path),
        "source_exists": exists,
        "datasets": datasets,
        "chain": {
            "tdx_down_root": cfg["tdx_down_root"],
            "vipdoc_dir": cfg["vipdoc_dir"],
            "python": tdx_py,
            "python_ok": pytdx_ok,
        },
    }


if __name__ == "__main__":
    # 最小自检入口: backend/.venv/Scripts/python.exe -m app.services.local_import
    _selfcheck()
