"""四池池页数据构建 — 成员/入池价来自 Hermes trading_context SOT, 行情复用 enriched。

职责边界:
- 只读 D:/hermes/trading_context/pool_codes.json 与 pool_entry_records.json (SOT, 只读不回写);
  文件缺失/池空 → 空池 + warning, 不抛 500。
- 行情/信号复用 {data_dir}/kline_daily_enriched 最新分区 (与 /api/kline/daily 同源);
  enriched 列无 change_pct/signal_limit_up, 今日%/5日涨幅按 raw_close 环比自算,
  「今日涨停」= consecutive_limit_ups >= 1 (与 market_mainline 同口径)。
- 评分平台内自算: 动量 0.5 + 质地 0.3 + 题材热度 0.2; 子项缺数据跳过并在剩余子项上
  重新归一 (财务缺列禁造数)。enriched 日更, 结果 TTL 内存缓存即可。
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import polars as pl

from app.services import concepts_provider

logger = logging.getLogger(__name__)

# ---- Hermes SOT (只读) ----
POOL_CODES_PATH = Path(r"D:/hermes/trading_context/pool_codes.json")
POOL_ENTRY_RECORDS_PATH = Path(r"D:/hermes/trading_context/pool_entry_records.json")

# ---- 评分权重 (模块顶常量, 三项合计为 1) ----
SCORE_WEIGHT_MOMENTUM = 0.5
SCORE_WEIGHT_QUALITY = 0.3
SCORE_WEIGHT_THEME = 0.2
# 动量子项权重: 5日涨幅 / 连板强度 / 今日涨停
MOMENTUM_SUB_WEIGHTS = {"ret5d": 0.6, "streak": 0.25, "limit_today": 0.15}
# 质地子项权重: PE_TTM(分位,越低越好) / 负债率(分位,越低越好) / 净利同比(分位,越高越好)
QUALITY_SUB_WEIGHTS = {"pe_ttm": 0.4, "debt_ratio": 0.3, "profit_yoy": 0.3}

# 池展示顺序; 未列出的池按名称排在其后
POOL_DISPLAY_ORDER = ["一池题材", "二池质优价低", "三池定增预期差", "融合池", "持仓"]

CACHE_TTL_SECONDS = 300
# 读 enriched 的最近分区数: 覆盖 5 日涨幅窗口 (5 个交易日 + 余量)
_ENRICHED_LOOKBACK_PARTITIONS = 8
_CONCEPT_TOP_N = 3

_pools_cache: dict[str, tuple[float, dict]] = {}
_rows_cache: dict[tuple[str, str], tuple[float, dict]] = {}
_concept_cache: dict[str, tuple[float, pl.DataFrame]] = {}
_names_cache: dict[str, tuple[float, dict[str, str]]] = {}
_fin_cache: dict[str, tuple[float, object]] = {}


def _pool_sort_key(name: str) -> tuple[int, str]:
    try:
        return (POOL_DISPLAY_ORDER.index(name), name)
    except ValueError:
        return (len(POOL_DISPLAY_ORDER), name)


def _to_full_symbol(code: str) -> str:
    c = code.strip()
    # 5xxxxx = 沪市场内基金 (51/56/58 ETF 等), 与 6/9 同属 SH;
    # ETF 进 SOT 池时也走本映射 (评分链路随 etf_symbols 跳过)。
    if c.startswith(("5", "6", "9")):
        return f"{c}.SH"
    if c.startswith(("8", "4")):
        return f"{c}.BJ"
    return f"{c}.SZ"


def load_pools(*, pools_path: Path | None = None, use_cache: bool = True) -> dict:
    """读取池成员清单。返回 {"pools": [{name,count,symbols}], "generated_at": str|None}。

    解析规则 (以实际文件为准): value 为 list 的键是池 (名去前导下划线, `_融合池`→融合池);
    其余键 (`_生成时间` 等) 是元数据。文件缺失/解析失败/空池 → 空池 + warning, 不抛异常。
    """
    path = Path(pools_path) if pools_path else POOL_CODES_PATH
    now = time.monotonic()
    cached = _pools_cache.get(str(path))
    if use_cache and cached and now - cached[0] < CACHE_TTL_SECONDS:
        return cached[1]

    generated_at: str | None = None
    pools: list[dict] = []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        logger.warning("pool_codes.json 不存在: %s, 四池返回空池", path)
        raw = {}
    except Exception as e:  # noqa: BLE001
        logger.warning("pool_codes.json 读取失败: %s (%s), 四池返回空池", path, e)
        raw = {}

    if isinstance(raw, dict):
        for key, value in raw.items():
            if key == "_生成时间":
                generated_at = str(value) if value else None
                continue
            if not isinstance(value, list):
                continue
            symbols = [str(c).strip() for c in value if str(c).strip()]
            if not symbols:
                logger.warning("池 %s 成员为空, 跳过", key)
                continue
            pools.append({"name": key.lstrip("_"), "count": len(symbols), "symbols": symbols})
        pools.sort(key=lambda p: _pool_sort_key(p["name"]))
    else:
        logger.warning("pool_codes.json 顶层不是对象: %s", path)

    result = {"pools": pools, "generated_at": generated_at}
    _pools_cache[str(path)] = (now, result)
    return result


def _load_entry_prices(entry_path: Path | None) -> dict[str, dict[str, dict]]:
    """读取入池记录 → {池名: {6位代码: 记录}}。只取值为对象的键 (跳过 _说明 等)。"""
    path = Path(entry_path) if entry_path else POOL_ENTRY_RECORDS_PATH
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        logger.warning("pool_entry_records.json 不存在: %s, 入池价全部为空", path)
        return {}
    except Exception as e:  # noqa: BLE001
        logger.warning("pool_entry_records.json 读取失败: %s (%s)", path, e)
        return {}
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if isinstance(v, dict)}


def _read_recent_enriched(data_dir: Path, symbols: list[str]) -> pl.DataFrame:
    """读最近 N 个交易日分区的池内标的 enriched 行 (4 列足够, 按分区裁剪)。"""
    base = Path(data_dir) / "kline_daily_enriched"
    if not base.exists():
        logger.warning("enriched 目录不存在: %s", base)
        return pl.DataFrame()
    partitions = sorted(base.glob("date=*"))[-_ENRICHED_LOOKBACK_PARTITIONS:]
    dfs = []
    for part in partitions:
        f = part / "part.parquet"
        if not f.exists():
            continue
        try:
            dfs.append(pl.read_parquet(
                f,
                columns=["symbol", "date", "raw_close", "consecutive_limit_ups"],
            ))
        except Exception as e:  # noqa: BLE001
            logger.warning("enriched 分区读取失败 %s: %s", f, e)
    if not dfs:
        return pl.DataFrame()
    df = pl.concat(dfs).filter(pl.col("symbol").is_in(symbols)).sort(["symbol", "date"])
    return df.with_columns([
        pl.col("raw_close").shift(1).over("symbol").alias("_prev_raw_close"),
        pl.col("raw_close").shift(5).over("symbol").alias("_raw_close_5d"),
    ])


def _read_market_limit_symbols(data_dir: Path, use_cache: bool = True) -> set[str]:
    """最新交易日全市场涨停集合 (consecutive_limit_ups >= 1), 概念热度分母口径用。"""
    base = Path(data_dir) / "kline_daily_enriched"
    partitions = sorted(base.glob("date=*")) if base.exists() else []
    if not partitions:
        return set()
    latest = partitions[-1] / "part.parquet"
    now = time.monotonic()
    cache_key = f"limit|{latest}"
    cached = _concept_cache.get(cache_key)
    if use_cache and cached and now - cached[0] < CACHE_TTL_SECONDS:
        return cached[1]  # type: ignore[return-value]
    try:
        df = pl.read_parquet(latest, columns=["symbol", "consecutive_limit_ups"])
        syms = set(
            df.filter(pl.col("consecutive_limit_ups").fill_null(0) >= 1)["symbol"].to_list()
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("最新分区涨停集合读取失败 %s: %s", latest, e)
        syms = set()
    _concept_cache[cache_key] = (now, syms)
    return syms


def _load_concept_map(data_dir: Path, use_cache: bool = True) -> pl.DataFrame:
    """读概念成分表 (symbol, 所属概念), TTL 缓存。经 concepts_provider: THS 主源 + 东财兜底。"""
    now = time.monotonic()
    cached = _concept_cache.get("gn_map")
    if use_cache and cached and now - cached[0] < CACHE_TTL_SECONDS:
        return cached[1]
    df = concepts_provider.load_concept_map(data_dir)
    _concept_cache["gn_map"] = (now, df)
    return df


def _load_symbol_names(data_dir: Path, use_cache: bool = True) -> dict[str, str]:
    """symbol → 股票简称 (经 concepts_provider, 入池记录里的名字优先于它)。缺表返回空。"""
    now = time.monotonic()
    cached = _names_cache.get("gn_names")
    if use_cache and cached and now - cached[0] < CACHE_TTL_SECONDS:
        return cached[1]
    names = concepts_provider.load_symbol_names(data_dir)
    _names_cache["gn_names"] = (now, names)
    return names


def _financial_metrics(
    data_dir: Path,
    close_by_symbol: dict[str, float],
    use_cache: bool = True,
) -> tuple[dict[str, dict], set[str]]:
    """按票聚合财务子项 → ({full_symbol: {debt_ratio, profit_yoy, pe_ttm}}, has_fin 集合)。

    数据实锤: income/metrics 当前仅 2025Q3~2026Q2 四期, 净利同比/PE_TTM 多数票算不出
    (无去年同期 YTD) → 返回 None, 由评分侧跳过该子项重新归一, 不造数。
    """
    now = time.monotonic()
    fin_dir = Path(data_dir) / "financials"
    cached = _fin_cache.get(str(fin_dir))
    if use_cache and cached and now - cached[0] < CACHE_TTL_SECONDS:
        debt, profit_yoy, ttm_np, shares, has_fin = cached[1]
        return _finalize_financial_metrics(debt, profit_yoy, ttm_np, shares, has_fin, close_by_symbol)

    has_fin: set[str] = set()
    debt: dict[str, float] = {}
    profit_yoy: dict[str, float] = {}
    ttm_np_map: dict[str, float] = {}

    try:
        bs = pl.read_parquet(fin_dir / "balance_sheet" / "part.parquet",
                             columns=["symbol", "report_date", "debt_ratio"])
        has_fin.update(bs["symbol"].to_list())
        bs = bs.drop_nulls(["debt_ratio"]).sort("report_date")
        for row in bs.group_by("symbol", maintain_order=True).last().iter_rows(named=True):
            debt[row["symbol"]] = float(row["debt_ratio"])
    except Exception as e:  # noqa: BLE001
        logger.warning("balance_sheet 读取失败: %s", e)

    try:
        inc = pl.read_parquet(fin_dir / "income" / "part.parquet",
                              columns=["symbol", "report_date", "net_profit", "net_profit_attrib"])
        has_fin.update(inc["symbol"].to_list())
        inc = inc.with_columns(
            pl.coalesce(["net_profit_attrib", "net_profit"]).alias("_np"),
        ).drop_nulls(["_np"]).sort(["symbol", "report_date"])
    except Exception as e:  # noqa: BLE001
        logger.warning("income 读取失败: %s", e)
        inc = pl.DataFrame(schema={
            "symbol": pl.String, "report_date": pl.Date,
            "net_profit": pl.Float64, "net_profit_attrib": pl.Float64,
        })

    shares: dict[str, int] = {}
    try:
        sh = pl.read_parquet(fin_dir / "shares" / "part.parquet",
                             columns=["symbol", "total_shares"]).drop_nulls(["total_shares"])
        has_fin.update(sh["symbol"].to_list())
        shares = {r["symbol"]: int(r["total_shares"]) for r in sh.iter_rows(named=True)}
    except Exception as e:  # noqa: BLE001
        logger.warning("shares 读取失败: %s", e)

    try:
        m = pl.read_parquet(fin_dir / "metrics" / "part.parquet", columns=["symbol"])
        has_fin.update(m["symbol"].to_list())
    except Exception as e:  # noqa: BLE001
        logger.warning("metrics 读取失败: %s", e)

    for g in inc.partition_by("symbol", maintain_order=True):
        sym = g["symbol"][0]
        rows = g.to_dicts()
        latest = rows[-1]
        rd = latest["report_date"]
        cur_np = float(latest["_np"])
        # 净利同比: 最新报告期 vs 去年同期 (report_date 年份 -1)
        try:
            prev_rd = rd.replace(year=rd.year - 1)
        except ValueError:  # 2/29 闰日
            prev_rd = None
        prev_np = next((float(r["_np"]) for r in rows if r["report_date"] == prev_rd), None)
        if prev_rd is not None and prev_np is not None and prev_np != 0:
            profit_yoy[sym] = (cur_np - prev_np) / abs(prev_np) * 100

        # TTM 净利: 最新期是年报 → TTM=年报净利; 否则 = 最近年报 + 最新YTD - 去年同期YTD
        ttm: float | None = None
        if rd.month == 12 and rd.day == 31:
            ttm = cur_np
        else:
            annual_np = next(
                (float(r["_np"]) for r in reversed(rows)
                 if r["report_date"].month == 12 and r["report_date"].day == 31),
                None,
            )
            if prev_np is not None and annual_np is not None:
                ttm = annual_np + cur_np - prev_np
        if ttm is not None and ttm > 0:
            ttm_np_map[sym] = ttm

    result = (debt, profit_yoy, ttm_np_map, shares, has_fin)
    _fin_cache[str(fin_dir)] = (now, result)
    return _finalize_financial_metrics(debt, profit_yoy, ttm_np_map, shares, has_fin, close_by_symbol)


def _finalize_financial_metrics(
    debt: dict[str, float],
    profit_yoy: dict[str, float],
    ttm_np: dict[str, float],
    shares: dict[str, int],
    has_fin: set[str],
    close_by_symbol: dict[str, float],
) -> tuple[dict[str, dict], set[str]]:
    """用当日 close 现算 PE_TTM (close 不进缓存), 组装每票财务子项。"""
    metrics: dict[str, dict] = {}
    for sym in set(debt) | set(profit_yoy) | set(ttm_np):
        pe = None
        np_ttm = ttm_np.get(sym)
        close = close_by_symbol.get(sym)
        n_shares = shares.get(sym)
        if np_ttm is not None and np_ttm > 0 and close is not None and n_shares:
            pe = close * n_shares / np_ttm
        metrics[sym] = {
            "debt_ratio": debt.get(sym),
            "profit_yoy": profit_yoy.get(sym),
            "pe_ttm": pe,
        }
    return metrics, has_fin


def _rank(values: list[float], v: float) -> float:
    """池内分位 (平均秩), 0-1; 只有单值时 0.5。"""
    n = len(values)
    if n <= 1:
        return 0.5
    less = sum(1 for x in values if x < v)
    eq = sum(1 for x in values if x == v)
    return (less + (eq - 1) / 2) / (n - 1)


def _weighted(subs: dict[str, float | None], weights: dict[str, float]) -> float:
    """子项加权; None 子项跳过并在剩余子项上重新归一。全缺 → 0。"""
    avail = {k: v for k, v in subs.items() if v is not None and k in weights}
    total_w = sum(weights[k] for k in avail)
    if total_w <= 0:
        return 0.0
    return sum(weights[k] * v for k, v in avail.items()) / total_w


def build_pool_rows(
    pool_name: str,
    data_dir: Path | str,
    *,
    pools_path: Path | None = None,
    entry_path: Path | None = None,
    use_cache: bool = True,
    etf_symbols: frozenset[str] | set[str] | None = None,
) -> dict:
    """构建池内表格行; 未知池名抛 KeyError (API 层转 404)。"""
    data_dir = Path(data_dir)
    cache_key = (str(data_dir), pool_name)
    now = time.monotonic()
    cached = _rows_cache.get(cache_key)
    if use_cache and cached and now - cached[0] < CACHE_TTL_SECONDS:
        return cached[1]

    pools_data = load_pools(pools_path=pools_path, use_cache=use_cache)
    pool = next((p for p in pools_data["pools"] if p["name"] == pool_name), None)
    if pool is None:
        raise KeyError(pool_name)
    codes: list[str] = pool["symbols"]
    full_symbols = [_to_full_symbol(c) for c in codes]
    # 评分链路只认股票: SOT 池若混入场内基金 (etf 类型) 直接跳过, 不参与
    # 评分/热度/涨停统计, 防止 ETF 的日K口径污染池页 (用户拍板 2026-11)。
    if etf_symbols:
        skipped_etf = [s for s in full_symbols if s in etf_symbols]
        if skipped_etf:
            logger.info("四池 %s 跳过 ETF %d 只: %s", pool_name, len(skipped_etf), skipped_etf[:10])
        full_symbols = [s for s in full_symbols if s not in etf_symbols]

    entries = _load_entry_prices(entry_path).get(pool_name, {})

    df = _read_recent_enriched(data_dir, full_symbols)
    close_by_symbol: dict[str, float] = {}
    quote_by_symbol: dict[str, dict] = {}
    limit_symbols: set[str] = set()
    if not df.is_empty():
        latest = df.group_by("symbol", maintain_order=True).last()
        for row in latest.iter_rows(named=True):
            quote_by_symbol[row["symbol"]] = row
            if row["raw_close"] is not None:
                close_by_symbol[row["symbol"]] = float(row["raw_close"])
            if (row["consecutive_limit_ups"] or 0) >= 1:
                limit_symbols.add(row["symbol"])

    # 题材热度要全市场涨停集合 (概念块涨停家数是全市场口径, 不止池内);
    # 最新分区读不到时退回池内涨停集合 (尽力而为, 不造数)
    market_limit = _read_market_limit_symbols(data_dir, use_cache=use_cache) or limit_symbols

    fin, has_fin_set = _financial_metrics(data_dir, close_by_symbol, use_cache=use_cache)
    name_map = _load_symbol_names(data_dir, use_cache=use_cache)

    # 概念成分与热度: 概念内涨停家数按全市场最新分区计算
    cmap = _load_concept_map(data_dir, use_cache=use_cache)
    concept_by_symbol: dict[str, list[str]] = {}
    concept_stats: dict[str, tuple[int, int]] = {}
    if not cmap.is_empty():
        if market_limit:
            cmap = cmap.with_columns(
                pl.col("symbol").is_in(sorted(market_limit)).cast(pl.Int32).alias("_lu"),
            )
        else:
            cmap = cmap.with_columns(pl.lit(0, dtype=pl.Int32).alias("_lu"))
        for row in cmap.group_by("所属概念").agg(
            pl.len().alias("members"),
            pl.col("_lu").sum().alias("limit_ups"),
        ).iter_rows(named=True):
            concept_stats[row["所属概念"]] = (int(row["members"]), int(row["limit_ups"]))
        for row in cmap.iter_rows(named=True):
            concept_by_symbol.setdefault(row["symbol"], []).append(row["所属概念"])

    rows: list[dict] = []
    for code, fsym in zip(codes, full_symbols, strict=False):
        rec = entries.get(code, {})
        entry_price = rec.get("in_price")
        try:
            entry_price = float(entry_price) if entry_price is not None else None
        except (TypeError, ValueError):
            entry_price = None
        q = quote_by_symbol.get(fsym, {})
        latest_close = q.get("raw_close")
        prev_close = q.get("_prev_raw_close")
        close_5d = q.get("_raw_close_5d")
        streak = q.get("consecutive_limit_ups")
        streak = int(streak) if streak is not None else None
        change_pct = (
            (latest_close / prev_close - 1) * 100
            if latest_close is not None and prev_close not in (None, 0)
            else None
        )
        ret5d = (
            (latest_close / close_5d - 1) * 100
            if latest_close is not None and close_5d not in (None, 0)
            else None
        )
        pct_from_entry = (
            (latest_close / entry_price - 1) * 100
            if entry_price is not None and entry_price > 0 and latest_close is not None
            else None
        )
        fm = fin.get(fsym, {})
        rows.append({
            "_ret5d": ret5d,
            "_debt": fm.get("debt_ratio"),
            "_yoy": fm.get("profit_yoy"),
            "_pe": fm.get("pe_ttm"),
            "_streak": streak,
            "symbol": code,
            "full_symbol": fsym,
            "name": rec.get("name") or name_map.get(fsym),
            "entry_price": entry_price,
            "latest_close": latest_close,
            "pct_from_entry": pct_from_entry,
            "change_pct": change_pct,
            "consecutive_limit_ups": streak,
            "has_fin": fsym in has_fin_set,
            "_concepts": concept_by_symbol.get(fsym, []),
        })

    # ---- 池内分位需全量行, 先收集再统一评分 ----
    ret5_values = [r["_ret5d"] for r in rows if r["_ret5d"] is not None]
    debt_values = [r["_debt"] for r in rows if r["_debt"] is not None]
    yoy_values = [r["_yoy"] for r in rows if r["_yoy"] is not None]
    pe_values = [r["_pe"] for r in rows if r["_pe"] is not None]

    for r in rows:
        streak = r["_streak"]
        momentum = _weighted({
            "ret5d": _rank(ret5_values, r["_ret5d"]) if r["_ret5d"] is not None else None,
            "streak": min(streak, 5) / 5 if streak else (None if streak is None else 0.0),
            "limit_today": 1.0 if (streak or 0) >= 1 else (None if streak is None else 0.0),
        }, MOMENTUM_SUB_WEIGHTS)
        quality = _weighted({
            "pe_ttm": 1 - _rank(pe_values, r["_pe"]) if r["_pe"] is not None else None,
            "debt_ratio": 1 - _rank(debt_values, r["_debt"]) if r["_debt"] is not None else None,
            "profit_yoy": _rank(yoy_values, r["_yoy"]) if r["_yoy"] is not None else None,
        }, QUALITY_SUB_WEIGHTS)
        concepts = r.pop("_concepts")
        # 概念按热度降序 (成员数次序兜底) 展示前 3; 题材热度 = 个股概念最大涨停占比
        def concept_sort_key(c: str) -> tuple[float, int]:
            members, lups = concept_stats.get(c, (0, 0))
            heat = lups / members if members > 0 else 0.0
            return (-heat, -members)
        ranked = sorted(concepts, key=concept_sort_key)
        top_heat = 0.0
        for c in concepts:
            members, lups = concept_stats.get(c, (0, 0))
            if members > 0:
                top_heat = max(top_heat, lups / members)
        score = 100 * (
            SCORE_WEIGHT_MOMENTUM * momentum
            + SCORE_WEIGHT_QUALITY * quality
            + SCORE_WEIGHT_THEME * top_heat
        )
        r["score"] = round(max(0.0, min(100.0, score)), 1)
        r["concepts"] = ranked[:_CONCEPT_TOP_N]
        for k in ("_ret5d", "_debt", "_yoy", "_pe", "_streak"):
            r.pop(k, None)

    rows.sort(key=lambda r: r["score"], reverse=True)
    result = {
        "pool": pool_name,
        "generated_at": pools_data["generated_at"],
        "latest_trade_date": str(df["date"].max()) if not df.is_empty() else None,
        "rows": rows,
    }
    _rows_cache[cache_key] = (now, result)
    return result
