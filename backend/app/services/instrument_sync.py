"""标的维表同步服务。

盘前 9:10 调用 tf.exchanges.get_instruments("SH"/"SZ"/"BJ", type="stock")
获取全量标的元数据，flatten ext 字段，写入 instruments.parquet。

Starter+ 盘后可用 quotes.get(universes) 顺便补充 name。
"""
from __future__ import annotations

import logging
import re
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
# 全市场唯一有效股票代码数下限: 上游部分失败时(如 2826/5584)拒绝写盘保护既有维表
_MIN_VALID_ROWS = 3000
# 涨跌停价的交易日字段: 只有带日期且等于目标交易日的限价才算当日权威价
_LIMIT_DATE_FIELDS = ("limit_date", "trade_date", "date")

# symbol 归一: 600000.SH / 600000sh / sh600000 / 600000 都认。
_SUFFIX_SYMBOL_RE = re.compile(r"^(\d{6})[-_.]?(SH|SZ|BJ)$")
_PREFIX_SYMBOL_RE = re.compile(r"^(SH|SZ|BJ)[-_.]?(\d{6})$")
_BARE_CODE_RE = re.compile(r"^\d{6}$")


def _normalize_symbol(raw: object, exchange: object = None) -> str:
    """把 symbol 的各种写法归一到 ``<code>.<EXCHANGE>`` 大写形态, 认不出返回空串。

    归一化是完整性统计的前提: 同一只股票在候选源里可能写成 ``600000.SH``、
    ``sh600000``、``600000sh``、带空格的 `` 600000.SH `` 甚至数值列的 600000.0。
    不归一则「同一代码」根本无从判断, 重复行会被当成不同标的计数, 从而绕过
    下限校验。仅带六位代码时用行内 ``exchange`` 补全交易所后缀。
    """
    if raw is None or isinstance(raw, bool):
        return ""
    if isinstance(raw, (int, float)):
        # 部分源把代码存成数值列 (600000 / 600000.0)
        if isinstance(raw, float) and not raw.is_integer():
            return ""
        text = str(int(raw))
    else:
        text = re.sub(r"\s+", "", str(raw)).upper()
    if not text:
        return ""
    suffix = _SUFFIX_SYMBOL_RE.match(text)
    if suffix:
        return f"{suffix.group(1)}.{suffix.group(2)}"
    prefix = _PREFIX_SYMBOL_RE.match(text)
    if prefix:
        return f"{prefix.group(2)}.{prefix.group(1)}"
    if _BARE_CODE_RE.match(text):
        ex = str(exchange or "").strip().upper()
        if ex in _REQUIRED_EXCHANGES:
            return f"{text}.{ex}"
    return ""


def _pick_value(item: dict, ext: dict, key: str):
    """取字段值: 平铺值优先(声明式源经 field_map 后字段在顶层), 缺省回落 ext。"""
    value = item.get(key)
    return ext.get(key) if value is None else value


def _filled_field_count(row: dict) -> int:
    """一行里非空字段的个数 —— 去重时用作「信息完整度」优先级。"""
    return sum(1 for value in row.values() if value is not None and value != "")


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
        ext = item.get("ext")
        if not isinstance(ext, dict):
            ext = {}
        row = {
            "symbol": _pick_value(item, ext, "symbol"),
            "name": _pick_value(item, ext, "name"),
            "code": _pick_value(item, ext, "code"),
            "exchange": _pick_value(item, ext, "exchange"),
            "region": _pick_value(item, ext, "region"),
            "type": _pick_value(item, ext, "type"),
            "listing_date": _pick_value(item, ext, "listing_date"),
            "total_shares": _pick_value(item, ext, "total_shares"),
            "float_shares": _pick_value(item, ext, "float_shares"),
            "tick_size": _pick_value(item, ext, "tick_size"),
            "limit_up": None,
            "limit_down": None,
        }
        if current_limits:
            row_date = next(
                (str(item[f])[:10] for f in _LIMIT_DATE_FIELDS if item.get(f)), None
            )
            if limit_date is None or row_date == limit_date:
                row["limit_up"] = _pick_value(item, ext, "limit_up")
                row["limit_down"] = _pick_value(item, ext, "limit_down")
        rows.append(row)
    return rows


def _instrument_declaring_sources() -> list[str]:
    """可用作维表的声明源: 可用插件 + YAML 源里声明了 instruments 数据集的那些。

    与设置页能力表 (``capabilities._declared_sources``) 同一口径: 只扫
    ``list_sources()`` 会漏掉插件 (``builtin=True`` 被 list_sources 过滤) ——
    外部/内置插件声明了 instruments 且被显式选为维表源时, 候选列表为空会让
    同步静默回退去请求 TickFlow (评审 2026-12-23 复现)。不可用插件
    (``available=False``) 不得进候选。
    """
    from app.data_providers import custom as custom_sources

    names: list[str] = []

    def _append(name: str) -> None:
        if not name or name in names:
            return
        if not custom_sources.is_custom_provider(name):
            return
        names.append(name)

    for plugin in custom_sources.list_plugins():
        name = plugin.get("name")
        if not name or not plugin.get("available"):
            continue
        if "instruments" not in (plugin.get("datasets") or []):
            continue
        _append(name)
    for src in custom_sources.list_sources():
        name = src.get("name")
        if not name:
            continue
        if "instruments" not in (src.get("datasets") or []):
            continue
        _append(name)
    return names


def _instrument_source_candidates() -> list[str]:
    """维表取数候选源(按优先级), 严格区分「显式选择」与「自动回退」。

    - 显式选 tickflow → 返回空: 直接走 TickFlow 直连。旧实现仍会扫描声明了
      instruments 的 YAML 源并把它们排在 tickflow 之前, 用户选的 tickflow 并
      没有生效(评审 2026-12-22 P2);
    - 显式选某个具备维表能力的源 (YAML 源或可用插件) → 它排第一并被直接调用,
      其后才是其他声明了 instruments 的源(空响应/报错时按空源回退继续试下一个);
    - 选中的源没有维表能力(日K走插件源 fuyao 等, 或偏好落在一个未声明
      instruments 的 YAML 源/不可用插件上) → 只能自动回退到其他声明了
      instruments 的源。

    候选逐个尝试, 空行/抛错/无有效股票都继续下一个; 全部落空才回退 TickFlow。
    """
    from app.services import preferences

    preferred = str(preferences.get_instruments_data_provider() or "tickflow").lower()
    if preferred == "tickflow":
        return []
    declaring = _instrument_declaring_sources()
    if preferred in declaring:
        return [preferred, *(name for name in declaring if name != preferred)]
    logger.info(
        "维表偏好源 %s 不可提供维表能力(未声明 instruments 或不可用), 自动回退到 %s",
        preferred, "/".join(declaring) or "TickFlow",
    )
    return declaring


def _fetch_instruments_via_provider() -> list[dict] | None:
    """按候选顺序拉标的维表, 返回 flatten 行列表; 全部未命中返回 None(走 tickflow)。

    首个候选抛错、返回空行、或没有任何有效股票时继续下一个 —— 空响应不能被当成
    「这个源就是空的」而提前终止。插件路径同样经 ``get_provider`` (ManagedProvider
    代理): 代理属性抛错 / 不可用插件的 ``_UnavailableProvider`` 抛
    ``ProviderRequestError`` 都会被下面的 try/except 捕获并回退到下一候选。
    """
    from app.data_providers import custom as custom_sources

    for name in _instrument_source_candidates():
        try:
            provider = custom_sources.get_provider(name)
        except Exception as e:  # noqa: BLE001
            logger.warning("维表候选源 %s 取 provider 失败: %s", name, e)
            continue
        if not hasattr(provider, "get_instruments"):
            continue
        try:
            items = provider.get_instruments("stock") or []
        except Exception as e:  # noqa: BLE001
            logger.warning("provider %s get_instruments 失败: %s", name, e)
            continue
        rows = _flatten_instruments(items, limit_date=cn_today().isoformat())
        # 只有 ETF/指数的源不算命中: 与完整性校验同一「有效股票」口径;
        # 顺手归一 symbol 并合并重复行, 让日志里的股票数与最终落库量一致。
        valid = _unique_instrument_rows(rows)
        if not valid:
            logger.warning("provider %s 维表为空或无有效股票, 尝试下一个源", name)
            continue
        logger.info("instruments via %s: %d unique stocks", name, len(valid))
        return valid
    return None


def _unique_instrument_rows(rows: list[dict], *, log: bool = True) -> list[dict]:
    """筛出有效股票行 → 归一化 symbol → 同一代码只保留一条(确定性)。

    优先级: 非空字段更多的行胜出(信息更完整); 一样多则保留先出现的那条。
    上游把同一只股票重复返回、或用不同写法(600000.SH / sh600000)打散时, 既不
    会往维表写重复 key(symbol 是关联键, 重复会让后续 join 翻倍), 也不会让信息
    更少的副本顶掉更完整的那条。输出只由输入决定, 同一输入必得同一结果, 且
    幂等(归一后的行再跑一遍不变)。
    """
    best: dict[str, dict] = {}
    filled_count: dict[str, int] = {}
    duplicates = 0
    dropped = 0
    for row in rows:
        if (row.get("type") or "stock") != "stock":
            continue
        symbol = _normalize_symbol(row.get("symbol"), row.get("exchange"))
        if not symbol:
            dropped += 1
            continue
        candidate = {**row, "symbol": symbol}
        filled = _filled_field_count(candidate)
        if symbol not in best:
            best[symbol] = candidate
            filled_count[symbol] = filled
            continue
        duplicates += 1
        if filled > filled_count[symbol]:
            best[symbol] = candidate
            filled_count[symbol] = filled
    if log and (duplicates or dropped):
        logger.warning(
            "instruments 候选源存在重复/无效行: 合并重复 %d 条, 丢弃无法识别的 symbol "
            "%d 条, 保留唯一代码 %d 个",
            duplicates, dropped, len(best),
        )
    return list(best.values())


def _coverage_error(rows: list[dict], *, log: bool = True) -> str | None:
    """完整性校验: 唯一有效股票代码数 + 交易所覆盖。返回拒绝原因, 通过则 None。

    必须按「归一化后的唯一代码」统计: 旧实现只数行数, 候选源返回 3 只股票重复
    1000 遍(3000 行)就能通过 3000 行下限, 写完的维表只剩 3 个代码。去重后仍要求
    SH/SZ/BJ 全覆盖 —— 行数够但整个交易所缺失的残缺响应同样视为上游部分失败。
    """
    valid = _unique_instrument_rows(rows, log=log)
    if len(valid) < _MIN_VALID_ROWS:
        return f"唯一有效股票代码 {len(valid)} 个 < {_MIN_VALID_ROWS}"
    # 交易所取归一后 symbol 的后缀: symbol 与 exchange 字段不一致时以符号为准。
    present = {r["symbol"].rpartition(".")[2] for r in valid}
    missing = [ex for ex in _REQUIRED_EXCHANGES if ex not in present]
    if missing:
        return f"缺少整个交易所: {'/'.join(missing)} (共 {len(valid)} 个唯一代码)"
    return None


def sync_instruments(data_dir: Path) -> int:
    """全量同步标的维表 → data/instruments/instruments.parquet。

    返回写入的行数(唯一有效股票代码数); 完整性校验不通过时返回 0 且不动原文件。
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
    # 归一 + 去重后才拿去做完整性校验与写盘: 重复行不能凑数通过下限, 写出的
    # symbol 也保证唯一(维表是 symbol 关联键)。
    rows = _unique_instrument_rows(all_rows)
    # 完整性校验(fail-closed): 上游部分失败时残缺维表会污染全库
    # (2026-12-01 实测 2826/5584 行写盘)。按唯一有效股票代码数与交易所覆盖判断 ——
    # 只看总行数会放过「重复行凑数」与「行数够但整个交易所缺失」两类残缺响应。
    coverage_error = _coverage_error(rows, log=False)
    if coverage_error:
        logger.error(
            "instruments 同步结果异常(%s), 疑似上游部分失败 —— "
            "拒绝写盘以保护既有维表, 请排查数据源后重试", coverage_error)
        return 0

    df = pl.DataFrame(rows)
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
