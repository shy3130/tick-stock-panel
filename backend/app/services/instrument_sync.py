"""标的维表同步服务。

盘前 9:10 调用 tf.exchanges.get_instruments("SH"/"SZ"/"BJ", type="stock")
获取全量标的元数据，flatten ext 字段，写入 instruments.parquet。

Starter+ 盘后可用 quotes.get(universes) 顺便补充 name。

取数路径两条(互相独立, 由「标的维表数据源」偏好 ``instruments_data_provider`` 决定):
- 显式选择了声明 ``instruments`` 数据集的可用插件 / 声明式 YAML 源(或偏好沿用日 K 源):
  显式指定时只使用该源(兼容旧插件直接实现 ``get_instruments`` 的实际接口),
  超时/空响应/残缺名单均按整份快照重试 ``_RETRY_DELAYS`` 次, 仍失败抛错并保留原表,
  不切换其他数据源;
- 自动选择(未单独设置维表偏好, 跟随日 K 源或偏好源无维表能力):
  按候选顺序(实际实现 ``get_instruments`` 的跟随源优先, 其后是声明了 ``instruments``
  的可用插件/YAML 源)逐个尝试, 超时/空响应/残缺名单继续下一候选, 全部落空才回退
  TickFlow 直连(三市分别请求并各自重试); 显式选 TickFlow 时直接走 TickFlow。

两条路径最后都过同一道完整性门禁(唯一有效股票代码下限 + 三市覆盖 + 深市 00/30
分段校验), 不达标重试, 重试耗尽抛 ``InstrumentSyncError`` 且绝不覆盖既有维表。
"""
from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable
from functools import partial
from pathlib import Path
from time import sleep

import polars as pl

from app.market_time import cn_today
from app.services.fs_utils import atomic_write_parquet
from app.tickflow import client as tf_client
from app.tickflow.client import get_single_attempt_client as get_client

logger = logging.getLogger(__name__)

# 交易所 → 中文名: 覆盖校验、错误文案与日志共用同一份口径
_EXCHANGES = {"SH": "沪市", "SZ": "深市", "BJ": "北交所"}
# 完整性要求覆盖的交易所 (缺任一即视为上游部分失败)
_REQUIRED_EXCHANGES = tuple(_EXCHANGES)
# 深市必须同时覆盖的两个代码段: 只剩 00 段说明 30(创业板)整体丢了
_SZ_RANGES = {"00", "30"}
# 失败重试间隔(秒): 共 len(_RETRY_DELAYS) 次重试
_RETRY_DELAYS = (1, 2)
# 全市场唯一有效股票代码数下限: 上游部分失败时(如 2826/5584)拒绝写盘保护既有维表
_MIN_VALID_ROWS = 3000
# 涨跌停价的交易日字段: 只有带日期且等于目标交易日的限价才算当日权威价
_LIMIT_DATE_FIELDS = ("limit_date", "trade_date", "date")

# symbol 归一: 600000.SH / 600000sh / sh600000 / 600000 都认。
_SUFFIX_SYMBOL_RE = re.compile(r"^(\d{6})[-_.]?(SH|SZ|BJ)$")
_PREFIX_SYMBOL_RE = re.compile(r"^(SH|SZ|BJ)[-_.]?(\d{6})$")
_BARE_CODE_RE = re.compile(r"^\d{6}$")


class InstrumentSyncError(RuntimeError):
    """名单更新失败。只有原表仍覆盖三市时，盘后任务才能沿用原表。"""

    def __init__(self, reason: str, *, can_reuse: bool) -> None:
        self.can_reuse = can_reuse
        action = "已保留原名单" if can_reuse else "本次未写入，本地暂无完整名单"
        super().__init__(
            f"股票名单同步失败，{reason}。{action}。请在数据页点击「立即同步」重试。"
        )


def _market_names(markets: Iterable[str]) -> str:
    """把交易所代码翻成「沪市（SH）」这种带代码的文案, 便于用户与日志对照。"""
    return "、".join(f"{_EXCHANGES[ex]}（{ex}）" for ex in markets)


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


def _provider_has_instruments_interface(name: str) -> bool:
    """该自定义源实际是否实现了 ``get_instruments``(兼容未声明 datasets 的旧插件)。"""
    from app.data_providers import custom as custom_sources

    if not custom_sources.is_custom_provider(name):
        return False
    for plugin in custom_sources.list_plugins():
        if plugin.get("name") == name and not plugin.get("available"):
            return False
    try:
        provider = custom_sources.get_provider(name)
    except Exception as exc:  # noqa: BLE001 — 只记录异常类型, 不格式化异常文本
        logger.warning(
            "维表源 %s 取 provider 失败(阶段=get_provider, 异常类型=%s)",
            name, type(exc).__name__,
        )
        return False
    return callable(getattr(provider, "get_instruments", None))


def _instrument_source_candidates() -> list[str]:
    """维表取数候选源(按优先级), 严格区分「显式选择」与「自动回退」。

    - 显式选 tickflow → 返回空: 直接走 TickFlow 直连, 不扫描其他声明了 instruments 的源;
    - 显式选某个具备维表能力的源 (YAML 源/可用插件, 含只声明 daily 但实际实现了
      ``get_instruments`` 的旧插件) → 只返回它: 由调用方按文档重试同一源, 失败保留
      旧表不切换数据源;
    - 显式选的源没有名单接口(或不可用) → 回退 TickFlow;
    - 未单独设置维表偏好(跟随日 K 源/默认偏好) → 实际实现 ``get_instruments`` 的跟随源
      排第一 (升级兼容旧插件), 其余声明了 ``instruments`` 的可用源依次排在后面,
      自动选择时逐个尝试; 跟随源没有名单接口则只列声明了 instruments 的源。
    """
    from app.services import preferences

    explicit = bool(preferences.explicit_instruments_data_provider())
    preferred = str(preferences.get_instruments_data_provider() or "tickflow").lower()
    if preferred == "tickflow":
        return []
    declaring = _instrument_declaring_sources()
    if explicit:
        if preferred in declaring or _provider_has_instruments_interface(preferred):
            return [preferred]
        logger.warning("显式维表源 %s 未实现 get_instruments, 回退 TickFlow", preferred)
        return []
    if preferred in declaring:
        return [preferred, *(name for name in declaring if name != preferred)]
    if _provider_has_instruments_interface(preferred):
        logger.info("维表跟随源 %s 未声明 instruments 但实现了 get_instruments, 作为候选", preferred)
        return [preferred, *(name for name in declaring if name != preferred)]
    logger.info(
        "维表偏好源 %s 不可提供维表能力(未声明 instruments 或不可用), 自动回退到 %s",
        preferred, "/".join(declaring) or "TickFlow",
    )
    return declaring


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


def _fetch_instruments_from_source(name: str) -> list[dict] | None:
    """从单个自定义源拉一次维表并归一/去重; 失败、无接口、空/无有效股票返回 None。

    日志只记录「源名 + 失败阶段 + 异常类型」: 第三方异常文本可能带请求 URL 与
    凭据 (评审 2026-12-27 P0), 绝不格式化异常对象。
    """
    from app.data_providers import custom as custom_sources

    try:
        provider = custom_sources.get_provider(name)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "维表候选源 %s 取 provider 失败(阶段=get_provider, 异常类型=%s)",
            name, type(exc).__name__,
        )
        return None
    if not callable(getattr(provider, "get_instruments", None)):
        return None
    try:
        items = provider.get_instruments("stock") or []
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "维表候选源 %s 获取失败(阶段=get_instruments, 异常类型=%s)",
            name, type(exc).__name__,
        )
        return None
    rows = _flatten_instruments(items, limit_date=cn_today().isoformat())
    # 只有 ETF/指数的源不算命中: 与完整性校验同一「有效股票」口径;
    # 顺手归一 symbol 并合并重复行, 让日志里的股票数与最终落库量一致。
    valid = _unique_instrument_rows(rows)
    if not valid:
        logger.warning(
            "维表候选源 %s 返回空或无有效股票(阶段=get_instruments, 样本行数=%d)",
            name, len(items),
        )
        return None
    return valid


def _fetch_instruments_via_provider() -> list[dict] | None:
    """按候选顺序单轮尝试自定义源, 返回首个非空有效名单; 全部未命中返回 None。

    只做单轮尝试(不做整份重试): 供直接查询用, 快照重试策略见
    ``_fetch_explicit_provider_snapshot`` / ``_fetch_auto_provider_snapshot``。
    """
    for name in _instrument_source_candidates():
        valid = _fetch_instruments_from_source(name)
        if valid is not None:
            logger.info("instruments via %s: %d unique stocks", name, len(valid))
            return valid
    return None


def _symbol_coverage_error(
    symbols: Iterable[str | None], expected: tuple[str, ...] = _REQUIRED_EXCHANGES
) -> str | None:
    """逐代码校验: 代码/市场合法、无重复、覆盖 ``expected`` 各市场及深市 00/30 分段。

    返回拒绝原因, 通过则 None。主线口径的「名单完整性」检查 —— 空响应、部分失败、
    只覆盖深市一个代码段的残缺名单都在这里被拦下。
    """
    markets: set[str] = set()
    sz_ranges: set[str] = set()
    seen: set[str] = set()
    for symbol in symbols:
        code, _, market = (symbol or "").rpartition(".")
        if market not in expected or len(code) != 6 or not code.isascii() or not code.isdigit():
            return f"{_market_names(expected)}股票代码或市场异常"
        if symbol in seen:
            return f"{_market_names([market])}股票代码重复"
        seen.add(symbol)
        markets.add(market)
        if market == "SZ":
            sz_ranges.add(code[:2])
    missing = [ex for ex in expected if ex not in markets]
    if missing:
        return f"缺少{_market_names(missing)}数据"
    if "SZ" in expected and (missing_ranges := _SZ_RANGES - sz_ranges):
        return f"缺少深市（SZ）{'、'.join(sorted(missing_ranges))}代码段"
    return None


def _coverage_error(
    rows: list[dict], expected: tuple[str, ...] | None = None, *, log: bool = True
) -> str | None:
    """整表完整性校验: 归一化唯一有效股票代码数下限 + 三市覆盖 + 深市分段校验。

    必须按「归一化后的唯一代码」统计: 旧实现只数行数, 候选源返回 3 只股票重复
    1000 遍(3000 行)就能通过下限, 写完的维表只剩 3 个代码。去重后再叠主线口径的
    结构校验 —— 行数够但整个交易所缺失、或深市只剩 00 段的残缺响应同样视为
    上游部分失败 (评审 2026-12-27 P1)。
    """
    scope = _REQUIRED_EXCHANGES if expected is None else expected
    valid = _unique_instrument_rows(rows, log=log)
    if len(valid) < _MIN_VALID_ROWS:
        return f"唯一有效股票代码 {len(valid)} 个 < {_MIN_VALID_ROWS}"
    return _symbol_coverage_error((row["symbol"] for row in valid), scope)


def _can_reuse(path: Path) -> bool:
    """原表是否覆盖三市且含深市 00/30 两段 —— 只有这种旧名单才允许沿用。

    只走主线结构口径(不套全市场行数下限): 已在本地、此前被接受过的名单, 只要三市
    与深市两段齐全就能继续用于全市场任务。
    """
    if not path.is_file():
        return False
    try:
        symbols = pl.read_parquet(path, columns=["symbol"], glob=False)["symbol"].to_list()
    except Exception as exc:  # noqa: BLE001
        logger.warning("原股票名单无法读取: %s", type(exc).__name__)
        return False
    return _symbol_coverage_error(
        (str(symbol) if symbol is not None else None for symbol in symbols),
        _REQUIRED_EXCHANGES,
    ) is None


def _fetch_explicit_provider_snapshot(name: str, path: Path) -> list[dict]:
    """显式指定的维表源: 整份快照按 ``_RETRY_DELAYS`` 重试, 失败保留旧表不换源。

    超时/请求异常、空响应(无有效股票)、残缺名单(覆盖不足) 都视为该次尝试失败。
    """
    summary = f"数据源 {name} 未返回有效股票名单"
    for attempt, delay in enumerate((0, *_RETRY_DELAYS), start=1):
        if delay:
            sleep(delay)
        rows = _fetch_instruments_from_source(name)
        if rows is None:
            logger.warning("股票名单第 %d 次同步未完成: %s", attempt, summary)
            continue
        reason = _coverage_error(rows, log=False)
        if not reason:
            logger.info("instruments via %s: %d unique stocks", name, len(rows))
            return rows
        summary = reason
        logger.warning("股票名单第 %d 次同步未完成: %s", attempt, reason)
    raise InstrumentSyncError(
        f"{summary}，已重试 {len(_RETRY_DELAYS)} 次", can_reuse=_can_reuse(path),
    )


def _fetch_auto_provider_snapshot(candidates: list[str]) -> list[dict] | None:
    """自动选择的候选源: 每轮按顺序逐个尝试, 每个候选失败后继续下一个。

    超时/异常、空响应、残缺名单都只淘汰该候选的本次尝试; 下一轮(间隔
    ``_RETRY_DELAYS``)再试全部候选, 全部落空返回 None 由调用方回退 TickFlow。
    """
    summary = "无可用候选源"
    for attempt, delay in enumerate((0, *_RETRY_DELAYS), start=1):
        if delay:
            sleep(delay)
        for name in candidates:
            rows = _fetch_instruments_from_source(name)
            if rows is None:
                summary = f"数据源 {name} 获取失败或返回空名单"
                continue
            reason = _coverage_error(rows, log=False)
            if not reason:
                logger.info("instruments via %s: %d unique stocks", name, len(rows))
                return rows
            summary = reason
            logger.warning("维表候选源 %s 返回名单不完整: %s", name, reason)
        logger.warning("股票名单第 %d 次同步未完成: %s", attempt, summary)
    logger.warning("维表候选源均未返回完整名单, 回退 TickFlow")
    return None


def _fetch_provider_snapshot(path: Path) -> list[dict] | None:
    """插件/声明式候选源快照: 完整才返回, 否则按显式/自动语义处理。

    显式指定维表源时重试同一源, 重试耗尽抛 ``InstrumentSyncError`` 并保留旧表;
    自动选择时逐个候选尝试, 全部落空返回 None 由调用方回退 TickFlow。
    """
    from app.services import preferences

    candidates = _instrument_source_candidates()
    if not candidates:
        return None
    if preferences.explicit_instruments_data_provider():
        return _fetch_explicit_provider_snapshot(candidates[0], path)
    return _fetch_auto_provider_snapshot(candidates)


def _fetch_tickflow_snapshot(path: Path) -> list[dict]:
    """TickFlow 直连: 三市分别拉取, 只重试失败的市场; 重试耗尽抛 InstrumentSyncError。

    免费接口的限价来自历史行情, 不能盖上同步日期当作当日权威价, 故只有 api_key 档
    才收取限价字段。
    """
    tf = get_client()
    current_limits = tf_client.current_mode() == "api_key"
    limit_date = cn_today().isoformat()
    requests: dict[tuple[str, ...], Callable[[], list[dict]]] = {
        (ex,): partial(tf.exchanges.get_instruments, ex, instrument_type="stock")
        for ex in _EXCHANGES
    }
    complete: dict[tuple[str, ...], list[dict]] = {}
    summary = ""
    for attempt, delay in enumerate((0, *_RETRY_DELAYS), start=1):
        if delay:
            sleep(delay)
        failures: list[str] = []
        for expected, fetch in requests.items():
            if expected in complete:
                continue
            try:
                rows = _flatten_instruments(
                    fetch() or [], current_limits=current_limits, limit_date=limit_date
                )
                reason = _symbol_coverage_error(
                    (_normalize_symbol(row.get("symbol"), row.get("exchange")) for row in rows),
                    expected,
                )
                if reason is None:
                    complete[expected] = rows
                    logger.info("instruments %s: %d stocks", "/".join(expected), len(rows))
                    continue
            except Exception as exc:  # noqa: BLE001
                reason = f"{_market_names(expected)}拉取失败"
                # 第三方异常可能包含 URL 和凭证，只记录异常类型。
                logger.warning("get_instruments(%s): %s", "/".join(expected), type(exc).__name__)
            failures.append(reason)
        if not failures:
            return [row for key in requests for row in complete[key]]
        summary = "，".join(failures)
        logger.warning("股票名单第 %d 次同步未完成: %s", attempt, summary)
    raise InstrumentSyncError(
        f"{summary}，已重试 {len(_RETRY_DELAYS)} 次", can_reuse=_can_reuse(path),
    )


def _fetch_complete_snapshot(path: Path) -> list[dict]:
    """一次完整名单快照: 自定义/插件候选源优先, 全部落空回退 TickFlow 直连。"""
    snapshot = _fetch_provider_snapshot(path)
    if snapshot is not None:
        return snapshot
    return _fetch_tickflow_snapshot(path)


def sync_instruments(data_dir: Path) -> int:
    """全量同步标的维表 → data/instruments/instruments.parquet。

    返回写入的行数(唯一有效股票代码数)。上游部分失败或完整性不达标时抛
    ``InstrumentSyncError`` 且不改原文件; ``can_reuse`` 标明既有名单能否沿用。
    """
    out = data_dir / "instruments" / "instruments.parquet"
    all_rows = _fetch_complete_snapshot(out)
    # 统一 flatten 一次: 插件/声明式源返回的行形态各异(平铺或 ext 嵌套), 落盘列必须
    # 固定 —— 股本列即使全空也要存在, 才能被 _preserve_instrument_fields 逐行补全。
    # 归一 + 去重后才拿去做完整性校验与写盘: 重复行不能凑数通过下限, 写出的
    # symbol 也保证唯一(维表是 symbol 关联键)。
    rows = _unique_instrument_rows(_flatten_instruments(all_rows), log=False)
    reason = _coverage_error(rows, log=False)
    if reason:
        raise InstrumentSyncError(reason, can_reuse=_can_reuse(out))

    # 完整行推断: 前若干行某列为空、后续行才出现数值(如 float_shares 前 3200 行为
    # null, 之后为整数)时, 默认只采样前 100 行会把列推断成 Null 再构造失败。
    df = pl.DataFrame(rows, infer_schema_length=None)
    df = _preserve_instrument_fields(df, data_dir)
    df = df.with_columns(pl.lit(cn_today()).alias("as_of"))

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
    except Exception as exc:  # noqa: BLE001
        logger.warning("instruments 历史维表读取失败, 无法补全股本字段: %s", type(exc).__name__)
        return df
    if "symbol" not in existing.columns:
        return df

    keep = ["symbol", *[c for c in available if c in existing.columns]]
    if len(keep) <= 1:
        return df
    # 手工补录可能与旧行重复，不能在补齐字段时把新名单扩成多行。
    previous = existing.select(keep).unique("symbol", keep="last")
    merged = df.join(previous, on="symbol", how="left", suffix="_prev")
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
