"""标的维表同步服务。

盘前 9:10 调用 tf.exchanges.get_instruments("SH"/"SZ"/"BJ", type="stock")
获取全量标的元数据，flatten ext 字段，写入 instruments.parquet。

Starter+ 盘后可用 quotes.get(universes) 顺便补充 name。
"""
from __future__ import annotations

import logging
from pathlib import Path

import polars as pl

from app.market_time import cn_today
from app.services.fs_utils import atomic_write_parquet
from app.tickflow import client as tf_client
from app.tickflow.client import get_client

logger = logging.getLogger(__name__)

_EXCHANGES = ["SH", "SZ", "BJ"]
# 完整性要求覆盖的交易所 (缺任一即视为上游部分失败)
_REQUIRED_EXCHANGES = ("SH", "SZ", "BJ")
# 全市场有效股票行数下限: 上游部分失败时(如 2826/5584)拒绝写盘保护既有维表
_MIN_VALID_ROWS = 3000
# 涨跌停价的交易日字段: 只有带日期且等于目标交易日的限价才算当日权威价
_LIMIT_DATE_FIELDS = ("limit_date", "trade_date", "date")


def _flatten_instruments(
    items: list[dict], *, current_limits: bool = True, limit_date: str | None = None
) -> list[dict]:
    """把标的维表行 flatten 成扁平行。

    兼容两种输入: TickFlow SDK 的 ``ext`` 嵌套形态, 以及声明式数据源经 field_map
    映射后的平铺形态 (字段直接落在顶层)。平铺值优先, 缺省再取 ext。

    ``current_limits`` 为 False 或行内限价日期不等于 ``limit_date`` 时, 限价置空:
    上游可能返回上一交易日(甚至更早)的限价, 直接当当日权威价会让涨跌停判断失真,
    置空后由既有涨跌停计算规则重算。
    """
    rows = []
    for item in items:
        ext = item.get("ext") or {}

        def pick(key: str):
            value = item.get(key)
            return ext.get(key) if value is None else value

        row = {
            "symbol": pick("symbol"),
            "name": pick("name"),
            "code": pick("code"),
            "exchange": pick("exchange"),
            "region": pick("region"),
            "type": pick("type"),
            "listing_date": pick("listing_date"),
            "total_shares": pick("total_shares"),
            "float_shares": pick("float_shares"),
            "tick_size": pick("tick_size"),
            "limit_up": None,
            "limit_down": None,
        }
        if current_limits:
            row_date = next(
                (str(item[f])[:10] for f in _LIMIT_DATE_FIELDS if item.get(f)), None
            )
            if limit_date is None or row_date == limit_date:
                row["limit_up"] = pick("limit_up")
                row["limit_down"] = pick("limit_down")
        rows.append(row)
    return rows


def _instrument_source_candidates() -> list[str]:
    """维表取数候选源: 偏好源优先, 其后是其他声明了 instruments 数据集的自定义源。

    维表与行情源解耦: 日K用插件源(fuyao 等, 无维表能力)时, 由声明式源补位;
    日K选 TickFlow 也能把维表单指到某个自定义源。
    """
    from app.data_providers import custom as custom_sources
    from app.services import preferences

    preferred = preferences.get_instruments_data_provider()
    candidates: list[str] = []
    if preferred != "tickflow" and custom_sources.is_custom_provider(preferred):
        candidates.append(preferred)
    for src in custom_sources.list_sources():
        name = src.get("name")
        if name in candidates:
            continue
        if not custom_sources.is_custom_provider(name):
            continue
        if "instruments" in (src.get("datasets") or []):
            candidates.append(name)
    return candidates


def _fetch_instruments_via_provider() -> list[dict] | None:
    """按候选顺序拉标的维表, 返回 flatten 行列表; 全部未命中返回 None(走 tickflow)。

    首个候选抛错、返回空行、或没有任何有效股票时继续下一个 —— 空响应不能被当成
    「这个源就是空的」而提前终止。
    """
    from app.data_providers import custom as custom_sources

    for name in _instrument_source_candidates():
        provider = custom_sources.get_provider(name)
        if not hasattr(provider, "get_instruments"):
            continue
        try:
            items = provider.get_instruments("stock") or []
        except Exception as e:  # noqa: BLE001
            logger.warning("provider %s get_instruments 失败: %s", name, e)
            continue
        rows = _flatten_instruments(items, limit_date=cn_today().isoformat())
        # 只有 ETF/指数的源不算命中: 与完整性校验同一「有效股票」口径
        valid = [
            r for r in rows
            if r.get("symbol") and (r.get("type") or "stock") == "stock"
        ]
        if not valid:
            logger.warning("provider %s 维表为空或无有效股票, 尝试下一个源", name)
            continue
        logger.info("instruments via %s: %d stocks", name, len(valid))
        return valid
    return None


def _coverage_error(rows: list[dict]) -> str | None:
    """完整性校验: 有效股票行数 + 交易所覆盖。返回拒绝原因, 通过则 None。

    只按总行数判断会漏掉「行数够但整个交易所缺失」的残缺响应 (例如只剩沪市)。
    """
    valid = [r for r in rows if r.get("symbol") and (r.get("type") or "stock") == "stock"]
    if len(valid) < _MIN_VALID_ROWS:
        return f"有效股票 {len(valid)} 行 < {_MIN_VALID_ROWS}"
    present = {str(r.get("exchange") or "").upper() for r in valid}
    missing = [ex for ex in _REQUIRED_EXCHANGES if ex not in present]
    if missing:
        return f"缺少整个交易所: {'/'.join(missing)} (共 {len(valid)} 行)"
    return None


def sync_instruments(data_dir: Path) -> int:
    """全量同步标的维表 → data/instruments/instruments.parquet。

    返回写入的行数。
    """
    all_rows = _fetch_instruments_via_provider()
    if all_rows is None:
        # 未命中自定义源 → 走 tickflow 直连
        tf = get_client()
        # 免费接口的限价来自历史行情，不能盖上同步日期当作当日权威价。
        current_limits = tf_client.current_mode() == "api_key"
        limit_date = cn_today().isoformat()
        all_rows = []
        for ex in _EXCHANGES:
            try:
                items = tf.exchanges.get_instruments(ex, instrument_type="stock")
                if items:
                    all_rows.extend(
                        _flatten_instruments(
                            items, current_limits=current_limits, limit_date=limit_date
                        )
                    )
                    logger.info("instruments %s: %d stocks", ex, len(items))
            except Exception as e:
                logger.warning("get_instruments(%s) failed: %s", ex, e)

    if not all_rows:
        return 0
    # 完整性校验(fail-closed): 上游部分失败时残缺维表会污染全库
    # (2026-12-01 实测 2826/5584 行写盘)。按有效股票数与交易所覆盖判断 ——
    # 只看总行数会放过「行数够但整个交易所缺失」的残缺响应。
    coverage_error = _coverage_error(all_rows)
    if coverage_error:
        logger.error(
            "instruments 同步结果异常(%s), 疑似上游部分失败 —— "
            "拒绝写盘以保护既有维表, 请排查数据源后重试", coverage_error)
        return 0

    df = pl.DataFrame(all_rows)
    df = _preserve_instrument_fields(df, data_dir)
    df = df.with_columns(pl.lit(cn_today()).alias("as_of"))

    out = data_dir / "instruments" / "instruments.parquet"
    out.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_parquet(df, out)

    logger.info("instruments synced: %d rows → %s", df.height, out)
    return df.height


# 股本与静态交易规则字段: 部分行情源的标的维表只有代码/名称/市场/类型。
# 这些字段缺失会让 enriched 的 turnover_rate / 市值为空, 进而使
# 依赖换手率与流通市值的策略筛不出任何标的 —— 因此绝不能用 null 覆盖已有值。
# 涨跌停价随交易日变化，不从历史维表继承。
_SHARE_FIELDS = (
    "listing_date", "total_shares", "float_shares", "tick_size",
)


def _preserve_instrument_fields(df: pl.DataFrame, data_dir: Path) -> pl.DataFrame:
    """用现有维表补全 provider 未提供的名称、股本和交易规则字段。

    新增标的仍保留 null (没有历史值可用, 不伪造); 只在同一 symbol 上把
    provider 的空值替换为既有值, 并在日志里给出补全规模。
    """
    if "name" in df.columns:
        df = df.with_columns(pl.col("name").cast(pl.Utf8).str.strip_chars().replace("", None))
    available = [c for c in ("name", *_SHARE_FIELDS) if c in df.columns]
    if not available:
        return df
    if all(df[c].null_count() == 0 for c in available):
        return df  # provider 已提供全部字段, 无需补全

    path = data_dir / "instruments" / "instruments.parquet"
    if not path.exists():
        logger.warning(
            "instruments provider 缺少标的信息且无历史维表可补全: %s",
            "/".join(c for c in available if df[c].null_count()),
        )
        return df
    try:
        existing = pl.read_parquet(path, glob=False)
    except Exception as e:  # noqa: BLE001
        logger.warning("instruments 历史维表读取失败, 无法补全股本字段: %s", e)
        return df
    if "symbol" not in existing.columns:
        return df

    keep = ["symbol", *[c for c in available if c in existing.columns]]
    if len(keep) <= 1:
        return df
    merged = df.join(existing.select(keep), on="symbol", how="left", suffix="_prev")
    filled: list[str] = []
    for col in keep[1:]:
        prev = f"{col}_prev"
        if prev not in merged.columns:
            continue
        # 逐行 coalesce: provider 有值用 provider, 为空才回落历史值。这样
        # 「部分标的缺字段」也能补齐, 而不只处理整列为空的源。
        if merged[col].null_count() and merged[prev].is_not_null().any():
            merged = merged.with_columns(
                pl.coalesce(pl.col(col), pl.col(prev)).alias(col)
            )
            filled.append(col)
    merged = merged.drop([f"{c}_prev" for c in keep[1:] if f"{c}_prev" in merged.columns])
    if filled:
        restored = int(merged.select(
            [pl.col(c).is_not_null().sum() for c in filled]
        ).row(0)[0])
        logger.info(
            "instruments provider 缺 %s, 已逐行从历史维表补全 (首列非空 %d/%d)",
            "/".join(filled), restored, merged.height,
        )
    return merged


def enrich_names_from_quotes(
    data_dir: Path,
    quotes_data: list[dict],
) -> int:
    """从 quotes 响应中提取 name，更新 instruments 维表（兜底补充）。

    盘后 quotes.get(universes) 返回的数据中包含 ext.name，
    用来补充 instruments 中可能缺失的 name。
    """
    if not quotes_data:
        return 0

    # 构建 symbol → name 映射
    name_map: dict[str, str] = {}
    for q in quotes_data:
        symbol = q.get("symbol", "")
        ext = q.get("ext") or {}
        name = ext.get("name") or q.get("name", "")
        if symbol and name:
            name_map[symbol] = name

    if not name_map:
        return 0

    inst_path = data_dir / "instruments" / "instruments.parquet"
    if not inst_path.exists():
        return 0

    df = pl.read_parquet(inst_path, glob=False)

    # 只更新空 name 的行
    updates = pl.DataFrame({
        "symbol": list(name_map.keys()),
        "_new_name": list(name_map.values()),
    })
    df = df.join(updates, on="symbol", how="left")
    df = df.with_columns(
        pl.when(pl.col("name").is_null() | (pl.col("name") == ""))
        .then(pl.col("_new_name"))
        .otherwise(pl.col("name"))
        .alias("name"),
    ).drop("_new_name")

    atomic_write_parquet(df, inst_path)
    logger.info("instruments name enriched from quotes: %d names", len(name_map))
    return len(name_map)
