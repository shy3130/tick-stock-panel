"""财务因子: 基于本地财务快照的点时 (point-in-time) 无未来函数接入。

数据契约:
- 输入为 data/financials/metrics/part.parquet, 每行一份报告期指标;
- ``announce_date`` 是公告日。因子只在 **严格晚于公告日的交易日** 才有值
  (公告多在盘后发布, 保守取 T+1 生效), 此前保持 null;
- 财报历史按 (symbol, period_end) 累积 (见 services/financial_sync.py),
  同一期以最新公告为准;
- 无财务数据的标的/日期一律为 null, 绝不填 0 (填 0 会污染截面排名,
  例如资产负债率 0 会被当成最优杠杆)。下游 IC/分层/评分对 null 自动剔除。

分红因子 (dividend_yield_latest / payout_ratio_latest):
- 分子 ``_psd_ltm`` 为**截至该生效日往回 365 天的每股分红合计**, 由
  data/adj_factor/all.parquet 的除权除息事件滚动累计 (不是"相对今天"的静态
  快照, 否则回测历史区间会引入未来函数);
- 生效日取**除权除息日**: 该日开盘前方案已公开, 除权价也已反映, 与收盘价
  同口径。分红事件日会作为独立行插入快照, 使股息率在除权当天即更新, 而不必
  等到下一次财报公告;
- 分母 ``payout_ratio`` 用**截至该日已公告的最近年报每股收益** (metrics
  eps_basic, period_end 为 12 月), 与 income 表同口径的年报 EPS 一致;
- 分红或年报 EPS 缺失时为 null, 不做 0 填充 (无分红与数据源未覆盖无法区分)。

性能:
- 财务表约数千行, join_asof 按 symbol 分组回填, 对百万行面板的代价是
  毫秒级; 矩阵路径每个因子只物化一张 float32 TxN 矩阵 (T~900, N~5500
  约 20MB), 且仅在策略/挖掘请求该因子时才构建。
"""
from __future__ import annotations

import logging
from pathlib import Path
from types import MappingProxyType
from typing import Any

import numpy as np
import polars as pl

logger = logging.getLogger(__name__)

# 财务因子名 -> 取值口径
#   column:      快照列名; 以 "_" 开头的是载入期派生列, 不来自 metrics 表
#   price_ratio: 需要除以收盘价 (市净率的倒数关系)
#   percent_of:  以百分数表达的比率 ("quote" 为收盘价, 否则为同快照的另一个列)
FUNDAMENTAL_FACTORS: dict[str, dict[str, Any]] = {
    "pb_latest": {"column": "bps", "price_ratio": True},
    "roe_latest": {"column": "roe"},
    "gross_margin_latest": {"column": "gross_margin"},
    "net_margin_latest": {"column": "net_margin"},
    "revenue_yoy_latest": {"column": "revenue_yoy"},
    "net_income_yoy_latest": {"column": "net_income_yoy"},
    "debt_ratio_latest": {"column": "debt_to_asset_ratio"},
    # 分红: 近 12 个月每股分红 / 收盘价; 近 12 个月每股分红 / 最近年报 EPS
    "dividend_yield_latest": {"column": "_psd_ltm", "percent_of": "quote"},
    "payout_ratio_latest": {"column": "_psd_ltm", "percent_of": "_eps_annual"},
}

FUNDAMENTAL_FACTOR_NAMES = frozenset(FUNDAMENTAL_FACTORS)

# 载入期派生列: 由分红事件与年报 EPS 生成, 缺失时补 null 而非整表失效
_DIVIDEND_COLS = ("_psd_ltm", "_eps_annual")


def _spec_columns(spec: dict[str, Any]) -> tuple[str, ...]:
    """因子计算所需的快照列 (主列 + 百分数分母列)。"""
    columns = [str(spec["column"])]
    denominator = spec.get("percent_of")
    if denominator and denominator != "quote":
        columns.append(str(denominator))
    return tuple(columns)


def _metrics_columns(names: Any) -> set[str]:
    """names 里落在 metrics 表上的快照列 (排除派生列)。"""
    wanted: set[str] = set()
    for name in names:
        spec = FUNDAMENTAL_FACTORS.get(str(name))
        if spec is not None:
            wanted.update(c for c in _spec_columns(spec) if not c.startswith("_"))
    return wanted


def fundamental_snapshot_available(data_dir: Path | None) -> bool:
    """轻量可用性判断: 只读 parquet schema, 不加载数据。

    上层门控 (是否报"无财务数据") 每次评估都会问一次, 走 load_fundamental_snapshot
    的完整加载 (数十万行 + 分红滚动) 会白白付出几百毫秒。
    """
    if data_dir is None:
        return False
    path = data_dir / "financials" / "metrics" / "part.parquet"
    if not path.exists():
        return False
    try:
        schema = pl.read_parquet_schema(path)
    except Exception:  # noqa: BLE001 — 无法读 schema 视为不可用
        return False
    needed = {"symbol", "announce_date"} | _metrics_columns(FUNDAMENTAL_FACTORS)
    return needed.issubset(set(schema))


def load_fundamental_snapshot(data_dir: Path | None) -> pl.DataFrame | None:
    """读取财务指标快照; 文件缺失或无有效行时返回 None。

    返回列: symbol, _announce (Date), 各因子对应的 metrics 列, 以及分红派生列
    (_psd_ltm / _eps_annual)。分红数据缺失时派生列补 null, 不影响 metrics 因子。
    """
    if data_dir is None:
        return None
    path = data_dir / "financials" / "metrics" / "part.parquet"
    if not path.exists():
        return None
    try:
        frame = pl.read_parquet(path, glob=False)
    except Exception as exc:
        logger.warning("读取财务指标快照失败: %s", exc)
        return None
    needed = {"symbol", "announce_date"} | _metrics_columns(FUNDAMENTAL_FACTORS)
    if not needed.issubset(frame.columns):
        logger.warning("财务指标快照缺少列: %s", sorted(needed - set(frame.columns)))
        return None
    snapshot = (
        frame.select(sorted(needed))
        .filter(
            pl.col("symbol").is_not_null()
            & pl.col("announce_date").is_not_null()
        )
        .with_columns(
            pl.col("announce_date").cast(pl.Utf8).str.slice(0, 10).str.to_date().alias("_announce")
        )
        .sort(["symbol", "_announce"])
    )
    if snapshot.is_empty():
        return None
    return _with_dividend_columns(snapshot, frame, data_dir)


def _annual_eps_frame(metrics: pl.DataFrame) -> pl.DataFrame | None:
    """metrics → 各标的年报 (period_end 落在 12 月) 的每股收益与公告日。"""
    if not {"period_end", "announce_date", "eps_basic"}.issubset(metrics.columns):
        return None
    annual = (
        metrics.select(["symbol", "period_end", "announce_date", "eps_basic"])
        .filter(
            pl.col("symbol").is_not_null()
            & pl.col("announce_date").is_not_null()
            & pl.col("eps_basic").is_not_null()
            & (pl.col("period_end").cast(pl.Utf8).str.slice(5, 2) == "12")
        )
        .with_columns(
            pl.col("announce_date").cast(pl.Utf8).str.slice(0, 10).str.to_date().alias("_announce_eps"),
            pl.col("eps_basic").cast(pl.Float64, strict=False).alias("_eps_annual"),
        )
        .drop_nulls("_announce_eps")
        .select(["symbol", "_announce_eps", "_eps_annual"])
        .sort(["symbol", "_announce_eps"])
    )
    return annual if not annual.is_empty() else None


def _ltm_dividend_events(data_dir: Path | None) -> pl.DataFrame | None:
    """除权除息事件 → 截至该日往回 365 天的每股分红合计 (滚动, 非静态快照)。

    除每个除权日本身, 还以「事件到期日」(除权日 + 365 天) 为变化点: 滚动值到期
    必须回落到不含该事件的水平。少了到期点, 多年前的一次分红会被无限期前向
    填充 —— 例如最后分红在 2020 年的标的, 到 2026 年仍被算成"近 12 个月有分红"。
    """
    if data_dir is None:
        return None
    path = data_dir / "adj_factor" / "all.parquet"
    if not path.exists():
        return None
    try:
        frame = pl.read_parquet(path, glob=False)
    except Exception as exc:  # noqa: BLE001 — 分红数据不可用不应拖累 metrics 因子
        logger.warning("读取除权因子失败, 股息率因子跳过: %s", exc)
        return None
    if not {"symbol", "trade_date", "dividend"}.issubset(frame.columns):
        return None
    events = (
        frame.select(["symbol", "trade_date", "dividend"])
        .filter(
            pl.col("symbol").is_not_null()
            & pl.col("dividend").is_not_null()
            & (pl.col("dividend") > 0)
        )
        .with_columns(
            pl.col("trade_date").cast(pl.Utf8).str.slice(0, 10).str.to_date().alias("_exdate"),
            pl.col("dividend").cast(pl.Float64, strict=False),
        )
        .drop_nulls("_exdate")
        .sort(["symbol", "_exdate"])
    )
    if events.is_empty():
        return None

    # 累计和 + 两次 asof 求窗口和: sum(ex_date in (p-365d, p]) = cum(p) - cum(p-365d)
    cumulative = events.with_columns(
        pl.col("dividend").cum_sum().over("symbol").alias("_cum")
    )
    points = (
        pl.concat([
            events.select(["symbol", pl.col("_exdate").alias("_point")]),
            events.select([
                "symbol",
                (pl.col("_exdate") + pl.duration(days=365)).alias("_point"),
            ]),
        ])
        .unique()
        .sort(["symbol", "_point"])
    )
    window_start = points.with_columns(
        (pl.col("_point") - pl.duration(days=365)).alias("_window_start")
    )
    hi = window_start.join_asof(
        cumulative.select(["symbol", "_exdate", pl.col("_cum").alias("_cum_hi")]),
        left_on="_point",
        right_on="_exdate",
        by="symbol",
        strategy="backward",
        check_sortedness=False,
    )
    both = hi.join_asof(
        cumulative.select(["symbol", "_exdate", pl.col("_cum").alias("_cum_lo")]),
        left_on="_window_start",
        right_on="_exdate",
        by="symbol",
        strategy="backward",
        check_sortedness=False,
    )
    return (
        both.with_columns(
            (pl.col("_cum_hi").fill_null(0.0) - pl.col("_cum_lo").fill_null(0.0))
            .round(6)
            .alias("_psd_ltm")
        )
        .select(["symbol", pl.col("_point").alias("_exdate"), "_psd_ltm"])
        .sort(["symbol", "_exdate"])
    )


def _with_dividend_columns(
    snapshot: pl.DataFrame,
    metrics: pl.DataFrame,
    data_dir: Path | None,
) -> pl.DataFrame:
    """把分红派生列并入快照, 并把除权日作为独立行插入。

    财报与分红是两条独立时间轴 (公告日 / 除权日)。只做 join_asof 会把股息率
    迟滞到下一次财报公告才更新, 而除权日当天股价已按除权价交易; 故把每个
    除权日也插成一行, 该行的财报列取"截至除权日已公告的最新一期"。
    """
    annual_eps = _annual_eps_frame(metrics)
    if annual_eps is None:
        snapshot = snapshot.with_columns(pl.lit(None, dtype=pl.Float64).alias("_eps_annual"))
    else:
        snapshot = snapshot.join_asof(
            annual_eps,
            left_on="_announce",
            right_on="_announce_eps",
            by="symbol",
            strategy="backward",
            check_sortedness=False,
        )

    events = _ltm_dividend_events(data_dir)
    if events is None:
        return snapshot.with_columns(pl.lit(None, dtype=pl.Float64).alias("_psd_ltm"))

    snapshot = snapshot.join_asof(
        events,
        left_on="_announce",
        right_on="_exdate",
        by="symbol",
        strategy="backward",
        check_sortedness=False,
    )
    fin_columns = [c for c in snapshot.columns if c not in ("symbol", "_announce", "_psd_ltm")]
    event_rows = events.rename({"_exdate": "_announce"}).join_asof(
        snapshot.select(["symbol", "_announce", *fin_columns]),
        on="_announce",
        by="symbol",
        strategy="backward",
        check_sortedness=False,
    )
    # 两条路径的生效日都以 _announce 为准; 矩阵路径另外读 announce_date,
    # 若让它继承 asof 得到的财报公告日, 除权日的新分红会在财报日就提前生效。
    if "announce_date" in event_rows.columns:
        event_rows = event_rows.with_columns(
            pl.col("_announce").cast(pl.Utf8).alias("announce_date")
        )
    merged = pl.concat([snapshot, event_rows.select(snapshot.columns)], how="vertical_relaxed")
    return (
        merged.sort(["symbol", "_announce"])
        .unique(subset=["symbol", "_announce"], keep="last", maintain_order=True)
        .sort(["symbol", "_announce"])
    )


def attach_fundamental_factors(
    panel: pl.DataFrame,
    snapshot: pl.DataFrame | None,
    names: Any,
) -> pl.DataFrame:
    """把财务因子列按公告日门控地并入日频面板。

    - snapshot 为 None (本地无财务数据): 产出全 null 列, 保持面板形状,
      由上层决定是否报"无财务数据"错误;
    - 面板必须已按 (symbol, date) 排序 (存储与挖掘路径均满足)。
    """
    requested = [str(name) for name in names if str(name) in FUNDAMENTAL_FACTOR_NAMES]
    missing_columns = [name for name in requested if name not in panel.columns]
    if not missing_columns:
        return panel

    if snapshot is None:
        return panel.with_columns([
            pl.lit(None, dtype=pl.Float64).alias(name)
            for name in missing_columns
        ])

    columns = sorted({c for name in missing_columns for c in _spec_columns(FUNDAMENTAL_FACTORS[name])})
    # 旧快照可能不含分红派生列: 只取真实存在的列, 缺列因子退化为全 null
    available = [c for c in columns if c in snapshot.columns]
    # asof 键取生效日 (公告日次日) 而非公告日: 直接用公告日回看会在换报告期的
    # 公告当日取到「尚未生效」的新一期并被门控置 null, 打断上一期的前向填充,
    # 与矩阵路径 (searchsorted side="right") 不一致。
    right = (
        snapshot.select(["symbol", "_announce", *available])
        .with_columns(pl.col("_announce").dt.offset_by("1d").alias("_effective"))
        .sort(["symbol", "_effective"])
    )
    joined = panel.join_asof(
        right,
        left_on="date",
        right_on="_effective",
        by="symbol",
        strategy="backward",
        check_sortedness=False,  # 双侧均已按 (symbol, key) 排序, 免除逐组检查开销
    )
    announced = pl.col("_announce").is_not_null() & (pl.col("date") > pl.col("_announce"))
    # 价格口径统一用不复权价: 每股分红是当时的标称值, 用前复权价作分母会把
    # 长历史标的的股息率系统性放大 (601398 在 2017 年前复权价仅为原始价的 60%)。
    # 矩阵路径同样取 raw_close; dividend_yield_latest 已在 RAW_CLOSE_FACTORS 中
    # 声明, 两条路径都会加载该列。
    quote = pl.col("raw_close" if "raw_close" in panel.columns else "close")
    expressions = []
    for name in missing_columns:
        spec = FUNDAMENTAL_FACTORS[name]
        denominator = spec.get("percent_of")
        if str(spec["column"]) not in available or (
            denominator and denominator != "quote" and str(denominator) not in available
        ):
            expressions.append(pl.lit(None, dtype=pl.Float64).alias(name))
            continue
        source = pl.col(str(spec["column"]))
        if spec.get("price_ratio"):
            value = (
                pl.when(source > 0)
                .then(quote / source)
                .otherwise(None)
            )
        elif denominator == "quote":
            # 股息率: 每股分红 / 收盘价, 单位 %
            value = (
                pl.when(source.is_not_null() & (quote > 0))
                .then(source / quote * 100)
                .otherwise(None)
            )
        elif denominator:
            # 股利支付率: 每股分红 / 最近年报 EPS, 亏损标的 (>0 不成立) 为 null
            divisor = pl.col(str(denominator))
            value = (
                pl.when(source.is_not_null() & (divisor > 0))
                .then(source / divisor * 100)
                .otherwise(None)
            )
        else:
            value = source
        expressions.append(
            pl.when(announced).then(value).otherwise(None).alias(name)
        )
    return joined.with_columns(expressions).drop("_effective")


def build_fundamental_matrices(
    market: Any,
    snapshot: pl.DataFrame | None,
    names: Any,
) -> dict[str, np.ndarray]:
    """为 MarketDataMatrix 构建财务因子 TxN float32 字段。

    与 attach_fundamental_factors 同一口径: 公告日 (分红为除权日) 次一交易日
    起前向填充, 无数据为 NaN。价格类口径使用原始收盘价, 兼容没有原价列的历史输入。
    """
    requested = [str(name) for name in names if str(name) in FUNDAMENTAL_FACTOR_NAMES]
    if not requested:
        return {}

    shape = market.shape
    result: dict[str, np.ndarray] = {}
    if snapshot is None:
        for name in requested:
            result[name] = np.full(shape, np.nan, dtype=np.float32)
        return result

    asset_index = {symbol: index for index, symbol in enumerate(market.symbols)}
    labels = market.timestamp_labels
    label_dates = np.array([label[:10] for label in labels], dtype="datetime64[D]")

    needed = sorted({
        column
        for name in requested
        for column in _spec_columns(FUNDAMENTAL_FACTORS[name])
    })
    # 旧快照可能没有分红派生列: 只用快照里真实存在的列物化, 其余按 NaN 输出
    raw_columns = {
        column: np.full(shape, np.nan, dtype=np.float32)
        for column in needed
        if column in snapshot.columns
    }
    # 生效日优先取 _announce (与 attach 路径同一列); 旧快照只有 announce_date 时回退
    key_column = "_announce" if "_announce" in snapshot.columns else "announce_date"
    announce_text = snapshot[key_column].cast(pl.Utf8).str.slice(0, 10)
    for row_index, symbol in enumerate(snapshot["symbol"].to_list()):
        column_index = asset_index.get(symbol)
        if column_index is None:
            continue
        announce = announce_text[row_index]
        if announce is None:
            continue
        # 公告日之后 (严格大于) 的首个时间行索引
        start = int(np.searchsorted(label_dates, np.datetime64(announce, "D"), side="right"))
        if start >= shape[0]:
            continue
        for column, target in raw_columns.items():
            value = snapshot[column][row_index]
            numeric = float("nan") if value is None else float(value)
            # 新一期该指标为空时必须覆盖旧值为 NaN: 跳过写入会让同一行混用两期
            # 报告 (bps 取新期、roe 停在上一期), 与 polars 侧 join_asof 只认
            # 最新一期整行的口径不一致。
            target[start:, column_index] = numeric if np.isfinite(numeric) else np.nan

    # 价格类口径一律用不复权价, 与面板路径同一契约 (raw_close 缺失时才回退)
    raw_quote = market.fields.get("raw_close", market.close)
    for name in requested:
        spec = FUNDAMENTAL_FACTORS[name]
        source = raw_columns.get(str(spec["column"]))
        denominator = spec.get("percent_of")
        if source is None:
            result[name] = np.full(shape, np.nan, dtype=np.float32)
        elif spec.get("price_ratio"):
            with np.errstate(divide="ignore", invalid="ignore"):
                matrix = (raw_quote / source).astype(np.float32)
            matrix[~(source > 0)] = np.nan
            matrix[np.isinf(matrix)] = np.nan
            result[name] = matrix
        elif denominator:
            divisor = raw_quote if denominator == "quote" else raw_columns.get(str(denominator))
            if divisor is None:
                result[name] = np.full(shape, np.nan, dtype=np.float32)
                continue
            with np.errstate(divide="ignore", invalid="ignore"):
                matrix = (source / divisor * 100).astype(np.float32)
            matrix[~(divisor > 0)] = np.nan
            matrix[np.isinf(matrix)] = np.nan
            result[name] = matrix
        else:
            result[name] = source
    return result


def attach_matrix_fundamental_fields(market: Any, data_dir: Path | None, names: Any, *, evidence=None) -> Any:
    """把财务因子作为 matrix fields 附加到 (frozen) MarketDataMatrix 副本。"""
    import dataclasses

    requested = [str(name) for name in names if str(name) in FUNDAMENTAL_FACTOR_NAMES]
    if not requested:
        return market
    snapshot = load_fundamental_snapshot(data_dir)
    if evidence is not None and snapshot is not None:
        evidence.record_frame("financial_announcements", snapshot)
    extra = build_fundamental_matrices(market, snapshot, requested)
    if not extra:
        return market
    merged = {**dict(market.fields), **extra}
    for array in extra.values():
        array.flags.writeable = False
    return dataclasses.replace(market, fields=MappingProxyType(merged))
