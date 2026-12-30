"""Generic HTTP provider for custom market data sources."""
from __future__ import annotations

import logging
import math
import os
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import polars as pl
from tivelo_data._http_request import retry_after
from tivelo_data.http import config as research_config
from tivelo_data.http.client import DAILY_FIELDS, CheckedDailyClient

from app.config import settings
from app.data_providers.base import AssetType, ProviderRequestError
from app.data_providers.custom.config import CN_RAW_DAILY_PROFILE, CustomSourceConfig, DatasetConfig
from app.data_providers.custom.mapper import (
    apply_transforms,
    map_rows,
)
from app.data_providers.normalizer import normalize_adj_factors, normalize_daily
from app.data_providers.rate_limits import chunked, sleep_between_batches
from app.market_time import cn_now

logger = logging.getLogger(__name__)

# Keep saved declarations readable when the independent Data release is rolled back.
CN_EX_FACTOR_PROFILE = "cn.equity.ex-factor.events.v1"
RESEARCH_PROFILES = {
    "daily": (CN_RAW_DAILY_PROFILE,),
    "adj_factor": (CN_EX_FACTOR_PROFILE,),
    "minute": ("cn.equity.regular.1m.raw.lot100.start.v1", "cn.equity.regular.1m.raw.lot100.end.v1"),
}

_REQUIRED = {
    "daily": DAILY_FIELDS,
    "adj_factor": {"symbol", "trade_date", "ex_factor"},
    "realtime": {"symbol", "last_price", "prev_close", "open", "high", "low", "volume"},
    "minute": {"symbol", "datetime", "open", "high", "low", "close", "volume"},
    # full_minute (全量分钟) 与 minute 同形: 当日窗口批量拉取, 字段映射一致
    "full_minute": {"symbol", "datetime", "open", "high", "low", "close", "volume"},
    "depth5": {"symbol", "asks", "bids"},
    # minute/full_minute 的 amount(成交额)按契约可空 (docs/plugin-development.md:
    # 无法提供可靠成交额时应返回 null 不得伪造, 均价线降级显示 —), 不列为必填 —
    # 否则缺成交额的源整个被 validate 拒绝, 保存后源从列表消失
    # financial 字段由数据源决定, 只要求能映射出 symbol
    "financial": {"symbol"},
}

# 小数制下 change_pct 的物理上限: A股最大涨跌停 30% (+容差)。
# 中位数口径下小数制批次不可能超过该值, 百分制批次(典型中位数 0.5~3)必然超过。
# 仅对 change_pct 有效——amplitude/turnover_rate 的两种单位在数值区间上重叠
# (百分制 0.05 = 0.05% 与小数制 0.05 = 5%), 无物理依据可判。
_PCT_FRACTION_MAX = 0.31

_PCT_COLUMNS = ("change_pct", "amplitude", "turnover_rate")

# 429 限流退避: 上游(如 TdxSharp /api/adj_factor)过载时返回 429 + retry_after。
# 单批最多按 retry_after 退避重试 N 次, 累计等待封顶, 仍失败交给上层隔离/汇总。
_RATE_LIMIT_MAX_RETRIES = 4
_RATE_LIMIT_MAX_WAIT_S = 60.0
_RATE_LIMIT_DEFAULT_WAIT_S = 2.0
_RATE_LIMIT_MIN_WAIT_S = 0.2
_RATE_LIMIT_MAX_SINGLE_WAIT_S = 30.0
# 实时五档沿轮询周期刷新: 整轮(含所有分批)共享一个短等待预算, 避免每批重新累计
# 长退避把实时轮次拖到分钟级; 盘后日K/除权等批量任务仍用 _RATE_LIMIT_MAX_WAIT_S。
_DEPTH_ROUND_RATE_LIMIT_WAIT_S = 6.0


def _new_rate_limit_budget(max_wait_s: float = _RATE_LIMIT_MAX_WAIT_S) -> dict:
    """一次调用内的 429 等待预算(跨分批共享)。"""
    return {"max_wait": float(max_wait_s), "waited": 0.0}


def _rate_limit_wait(exc: Exception) -> float | None:
    """429 响应给出建议等待秒数; 非 429 返回 None。

    优先 Retry-After 头, 其次 JSON 响应体的 retry_after 字段(TdxSharp 只给 body),
    都没有时用默认值; 避免旧行为 1s 硬重发把已过载的上游再次打满。
    """
    response = getattr(exc, "response", None)
    if response is None or getattr(response, "status_code", None) != 429:
        return None
    wait: float | None = None
    headers = getattr(response, "headers", None)
    if headers is not None:
        raw_header = headers.get("Retry-After")
        if raw_header:
            wait = retry_after(raw_header)
    if wait is None:
        try:
            body = response.json()
        except Exception:  # noqa: BLE001 — 非 JSON 响应体
            body = None
        if isinstance(body, dict):
            raw = body.get("retry_after")
            if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw >= 0:
                wait = float(raw)
            elif isinstance(raw, str):
                wait = retry_after(raw)
    if wait is None:
        wait = _RATE_LIMIT_DEFAULT_WAIT_S
    return min(max(wait, _RATE_LIMIT_MIN_WAIT_S), _RATE_LIMIT_MAX_SINGLE_WAIT_S)


def _normalize_pct_units(
    df: pl.DataFrame,
    pct_unit: str | None = None,
    transformed_cols: frozenset[str] = frozenset(),
) -> pl.DataFrame:
    """比例字段单位归一为契约小数制 (change_pct/amplitude/turnover_rate,
    0.0366 = 3.66%, CONTRIBUTING §3.1)。单位只认显式声明, 不靠数值猜:

      - pct_unit="percent"  → 三列无条件 /100 (声明即契约, 即使数值看着像小数制);
      - pct_unit="decimal"  → 原样透传 (即使数值看着像百分制也不动);
      - 未声明 → change_pct 保留截面中位数判定(涨跌停 30% 上限使其物理可判:
        样本 >= 5 用 |值| 中位数, 小样本退用最大值, 整批同除 100);
        amplitude/turnover_rate 置 None 交下游重算(enriched 管道按
        high/low/prev_close 与股本口径重算), 除非该列已被 transforms 显式
        处理过(视为用户已接管单位, 原样透传)。
    """
    dropped_undeclared = False
    for col in _PCT_COLUMNS:
        if col not in df.columns:
            continue
        df = df.with_columns(pl.col(col).cast(pl.Float64, strict=False).alias(col))
        if pct_unit == "percent":
            df = df.with_columns((pl.col(col) / 100).alias(col))
        elif pct_unit == "decimal" or col in transformed_cols:
            continue
        elif col == "change_pct":
            vals = df[col].drop_nulls().abs()
            if vals.is_empty():
                continue
            stat = vals.median() if vals.len() >= 5 else vals.max()
            if stat > _PCT_FRACTION_MAX:
                df = df.with_columns((pl.col(col) / 100).alias(col))
        else:
            df = df.with_columns(pl.lit(None, dtype=pl.Float64).alias(col))
            dropped_undeclared = True
    if dropped_undeclared:
        logger.warning(
            "自定义源 realtime 未声明 pct_unit: amplitude/turnover_rate 的单位"
            "无法从数值判定, 已置 None 交由下游按股本/价格口径重算;"
            "请在 realtime 数据集配置中显式声明 pct_unit: percent 或 decimal"
        )
    return df


class GenericHTTPProvider(CheckedDailyClient):
    """HTTP-backed custom source. It only handles fetching and schema mapping."""

    def __init__(self, config: CustomSourceConfig) -> None:
        super().__init__(config, lambda name: _token_from_env(name))


    def validate(self) -> list[str]:
        errors: list[str] = []
        for dataset, cfg in self.config.datasets.items():
            if cfg.research_profile is not None and cfg.research_profile not in RESEARCH_PROFILES.get(dataset, ()):
                errors.append(f"{dataset}: unknown research profile")
            if dataset == "minute" and cfg.research_profile in RESEARCH_PROFILES["minute"]:
                check = getattr(research_config, "minute_mapping_error", None)
                if check and (error := check(cfg, self.config.auth)):
                    errors.append(f"{dataset}: {error}")
            if cfg.research_profile == CN_EX_FACTOR_PROFILE and cfg.transforms:
                errors.append(f"{dataset}: the research profile requires ISO ex-dates and untransformed event ratios")
            if not cfg.url:
                errors.append(f"{dataset}: url is required")
            required = _REQUIRED.get(dataset)
            if required:
                mapped = set(cfg.field_map.values())
                missing = sorted(required - mapped)
                if missing:
                    errors.append(f"{dataset}: missing mapped fields: {', '.join(missing)}")
            # 两个外部字段映射同一内部列: rename 阶段 DuplicateError → 整表拉空,
            # 保存时拦截给明确提示 (前端映射行允许选重, 不拦会静默失败难排查)。
            targets = list(cfg.field_map.values())
            dup_targets = sorted({t for t in targets if targets.count(t) > 1})
            if dup_targets:
                errors.append(f"{dataset}: duplicate mapped target fields: {', '.join(dup_targets)}")
            if cfg.pct_unit is not None:
                if dataset != "realtime":
                    errors.append(f"{dataset}: pct_unit 仅用于 realtime 数据集")
                elif cfg.pct_unit not in ("percent", "decimal"):
                    errors.append(f"{dataset}: pct_unit 必须是 percent 或 decimal")
            # depth5/financial 逐批只注入代码参数, 起止时间不参与请求, 不纳入重名检查
            if dataset not in {"realtime", "depth5", "financial"}:
                request_params = [cfg.symbols_param, cfg.start_param, cfg.end_param]
                if cfg.asset_type_param:
                    request_params.append(cfg.asset_type_param)
                if dataset in {"minute", "full_minute"} and cfg.freq_param:
                    request_params.append(cfg.freq_param)
                duplicates = sorted({
                    name for name in request_params if request_params.count(name) > 1
                })
                if duplicates:
                    errors.append(
                        f"{dataset}: duplicate request parameter names: "
                        f"{', '.join(duplicates)}"
                    )
        return errors

    def _request_rows_retry(
        self, cfg, symbols: list[str], *, start_time=None, end_time=None, retries: int = 1,
        asset_type: str = "stock", rate_limit_budget: dict | None = None,
    ) -> list[dict]:
        """单批请求 + 退避重试。仍失败抛出, 由调用方决定隔离粒度 (#226)。

        普通异常短退避(1s 起)最多重试 retries 次; 429 限流按 retry_after(响应头或
        JSON body)退避, 独立配额: 单批最多重试 _RATE_LIMIT_MAX_RETRIES 次, 累计等待
        不超过 budget(默认本次调用 _RATE_LIMIT_MAX_WAIT_S, 实时盘口整轮共享更短上限),
        耗尽后照常抛出由上层隔离。超出剩余预算时按剩余额度等待后重试一次。
        """
        scope = {cfg.asset_type_param: asset_type} if cfg.asset_type_param else None
        ordinary = 0
        rate_retries = 0
        budget = rate_limit_budget if rate_limit_budget is not None else _new_rate_limit_budget()
        while True:
            try:
                return self._request_rows(
                    cfg, symbols=symbols, start_time=start_time, end_time=end_time,
                    override_params=scope, override_body=scope,
                )
            except Exception as e:
                # 每条路径都 raise 或退避后重试, 不会吞掉异常 —— 无需 BLE001 豁免
                wait = _rate_limit_wait(e)
                if wait is not None:
                    remaining = max(0.0, budget["max_wait"] - budget["waited"])
                    if rate_retries >= _RATE_LIMIT_MAX_RETRIES or remaining <= 0:
                        raise
                    actual_wait = min(wait, remaining)
                    rate_retries += 1
                    budget["waited"] += actual_wait
                    logger.warning(
                        "custom %s: 429 限流, 按 retry_after 等待 %.1fs 后重试(%d/%d)",
                        self.name, actual_wait, rate_retries, _RATE_LIMIT_MAX_RETRIES,
                    )
                    time.sleep(actual_wait)
                    continue
                if ordinary >= retries:
                    raise
                ordinary += 1
                time.sleep(1.0 * ordinary)

    def get_daily(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: str = "stock",
        on_chunk_done=None,
    ) -> pl.DataFrame:
        frames = list(self.iter_daily(symbols, start_time, end_time, asset_type, on_chunk_done))
        return pl.concat(frames, how="diagonal_relaxed") if frames else pl.DataFrame()

    def iter_daily(
        self, symbols: list[str], start_time: datetime | None, end_time: datetime | None,
        asset_type: str = "stock", on_chunk_done=None,
    ) -> Iterator[pl.DataFrame]:
        """按上游批次交给同步任务暂存，避免全市场多年历史同时驻留内存。"""
        cfg = self._dataset("daily")
        chunks = chunked(symbols, cfg.batch)
        failed: list[str] = []
        for i, chunk in enumerate(chunks):
            sleep_between_batches(i, cfg.rpm)
            try:
                rows = self._request_rows_retry(
                    cfg, chunk, start_time=start_time, end_time=end_time, asset_type=asset_type,
                )
            except Exception as e:  # noqa: BLE001
                # 单批失败只隔离该批 (#226): 之前任一批 502 会让整个 stage
                # 抛异常, 已成功批次的结果留在内存里全部丢弃
                failed.extend(chunk)
                logger.warning(
                    "custom daily: batch %d/%d failed (%d symbols), skipped: %s",
                    i + 1, len(chunks), len(chunk), e,
                )
                if on_chunk_done:
                    on_chunk_done(i + 1, len(chunks))
                continue
            df = self._mapped_frame(cfg, rows, dataset="daily")
            df = normalize_daily(df, source=self.name)
            if not df.is_empty():
                yield df
            if on_chunk_done:
                on_chunk_done(i + 1, len(chunks))
        if failed:
            if asset_type in {"index", "etf"}:
                label = "ETF" if asset_type == "etf" else "指数"
                raise ProviderRequestError(f"{label} 日K获取失败，涉及 {len(failed)} 只标的")
            logger.warning(
                "custom daily: %d/%d symbols missing due to batch failures: %s",
                len(failed), len(symbols), ", ".join(failed[:20]),
            )

    def get_adj_factors(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: str = "stock",
        on_chunk_done=None,
    ) -> pl.DataFrame:
        cfg = self._dataset("adj_factor")
        frames: list[pl.DataFrame] = []
        chunks = chunked(symbols, cfg.batch)
        failed: list[str] = []
        for i, chunk in enumerate(chunks):
            sleep_between_batches(i, cfg.rpm)
            try:
                rows = self._request_rows_retry(
                    cfg, chunk, start_time=start_time, end_time=end_time, asset_type=asset_type,
                )
            except Exception as e:  # noqa: BLE001
                failed.extend(chunk)
                logger.warning(
                    "custom adj_factor: batch %d/%d failed (%d symbols), skipped: %s",
                    i + 1, len(chunks), len(chunk), e,
                )
                if on_chunk_done:
                    on_chunk_done(i + 1, len(chunks))
                continue
            df = self._mapped_frame(cfg, rows, dataset="adj_factor")
            df = normalize_adj_factors(df, source=self.name)
            if not df.is_empty():
                frames.append(df)
            if on_chunk_done:
                on_chunk_done(i + 1, len(chunks))
        if failed:
            logger.warning(
                "custom adj_factor: %d/%d symbols missing due to batch failures: %s",
                len(failed), len(symbols), ", ".join(failed[:20]),
            )
            if asset_type == "etf":
                raise ProviderRequestError(f"ETF 复权因子获取失败，涉及 {len(failed)} 只标的")
        return pl.concat(frames, how="diagonal_relaxed") if frames else pl.DataFrame()

    def get_realtime(self) -> list[dict]:
        cfg = self._dataset("realtime")
        rows = self._request_rows(cfg)
        df = self._mapped_frame(cfg, rows, dataset="realtime")
        # 单位归一: 显式 pct_unit 声明优先; 未声明时 amplitude/turnover_rate
        # fail-closed 置 None(交下游重算), change_pct 保留截面判定
        df = _normalize_pct_units(
            df,
            pct_unit=cfg.pct_unit,
            transformed_cols=frozenset(cfg.transforms) & set(_PCT_COLUMNS),
        )
        if df.is_empty():
            return []
        return df.to_dicts()

    def get_depth_batch(self, symbols: list[str]) -> dict[str, dict]:
        """Return normalized five-level order books keyed by symbol."""
        cfg = self._dataset("depth5")
        result: dict[str, dict] = {}
        chunks = chunked(symbols, cfg.batch)
        # 整轮所有分批共享一个短 429 等待预算, 避免每批各等 60s 拖垮实时轮询。
        budget = _new_rate_limit_budget(_DEPTH_ROUND_RATE_LIMIT_WAIT_S)
        for i, chunk in enumerate(chunks):
            sleep_between_batches(i, cfg.rpm)
            try:
                rows = self._request_rows_retry(cfg, chunk, rate_limit_budget=budget)
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    "custom depth5: batch %d/%d failed (%d symbols), skipped: %s",
                    i + 1, len(chunks), len(chunk), e,
                )
                continue
            df = self._mapped_frame(cfg, rows, dataset="depth5")
            for row in df.to_dicts():
                symbol = row.get("symbol")
                if not symbol:
                    continue
                asks = _normalize_depth_levels(row.get("asks"))
                bids = _normalize_depth_levels(row.get("bids"))
                result[str(symbol)] = {
                    "asks": asks,
                    "bids": bids,
                    **{k: row[k] for k in ("timestamp", "datetime") if row.get(k) is not None},
                    "ask_volumes": [level[1] for level in asks],
                    "bid_volumes": [level[1] for level in bids],
                }
        return result

    def get_minute(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: AssetType = "stock",
        freq: str = "1m",
        on_chunk_done: Callable[[int, int], None] | None = None,
    ) -> pl.DataFrame:
        """拉取分钟 K。

        asset_type / freq 默认不传上游 (minute dataset URL 应返回 1m 数据)。
        在 dataset 配置中设置 asset_type_param / freq_param 后, 这两个参数会以
        配置的参数名注入请求 (GET → params, POST → body), 用于上游需区分
        stock/ETF/index 或固定频率的场景。
        """
        frames = list(self.iter_minute(symbols, start_time, end_time, asset_type, freq, on_chunk_done))
        parts = [frame for frame in frames if not frame.is_empty()]
        return pl.concat(parts, how="diagonal_relaxed") if parts else pl.DataFrame()

    def _instrument_frame(self, asset_type: str = "stock") -> pl.DataFrame:
        """instruments 数据集的全表取数与规整: 请求 → 映射/透传 → 股票过滤。

        试拉 (``test_dataset``) 与正式同步 (``get_instruments``) 共用这一条路径:
        - 都不带 symbols 过滤参数(维表是全表接口, 带 symbols 会只拿到 1 行);
        - 都走同一 field_map: 声明了映射就映射成标准列名, 没声明则行结构原样
          透传(instruments 按设计不强制 field_map);
        - 都做同一个 asset_type 过滤(把 ETF/指数行挡在维表之外)。
        因此试拉看到的行数/列/内容就是同步落库的规模(评审 2026-12-22 P2)。
        """
        if "instruments" not in self.config.datasets:
            raise LookupError("数据源未声明 instruments 数据集")
        cfg = self._dataset("instruments")
        # symbols=[] → 请求不带代码过滤参数, 与生产同步的全表口径一致
        rows = self._request_rows_retry(cfg, symbols=[])
        if not rows:
            return pl.DataFrame()
        df = (
            self._mapped_frame(cfg, rows, dataset="instruments")
            if cfg.field_map
            else pl.DataFrame(rows, infer_schema_length=None)
        )
        if not asset_type or df.is_empty() or "type" not in df.columns:
            # 没有 type 列时全部按股票看待(与 _flatten_instruments 的缺省口径一致)
            return df
        kind = pl.col("type").cast(pl.Utf8)
        normalized = (
            pl.when(kind.is_null() | (kind.str.strip_chars() == ""))
            .then(pl.lit("stock"))
            .otherwise(kind.str.strip_chars())
        )
        return df.filter(normalized == asset_type)

    def get_instruments(self, asset_type: str = "stock") -> list[dict] | None:
        """声明式数据源的标的维表: 读 instruments 数据集, 返回扁平行。

        未声明 instruments 数据集时抛错, 调用方(instrument_sync)捕获后换下一个源;
        没有有效行时返回 None, 同样让调用方继续尝试下一个源。
        """
        df = self._instrument_frame(asset_type)
        return df.to_dicts() if not df.is_empty() else None

    def iter_minute(
        self, symbols: list[str], start_time: datetime | None, end_time: datetime | None,
        asset_type: AssetType = "stock", freq: str = "1m", on_chunk_done=None,
    ) -> Iterator[pl.DataFrame]:
        yield from self._iter_minute_dataset(
            "minute", symbols, start_time, end_time, asset_type, freq, on_chunk_done,
        )

    def get_intraday_batch(
        self,
        symbols: list[str],
        count: int = 300,  # noqa: ARG002 — 与插件契约对齐, YAML 源按时间窗口取全天
        asset_type: AssetType = "stock",
    ) -> pl.DataFrame:
        """全量分钟修复轮: 按当日窗口批量拉取 full_minute 数据集 (chunked + rpm 限速)。

        与 get_minute 同形 (字段映射/归一一致), 区别仅在数据集名与窗口由调用方
        传当日值。稳态增量 (get_intraday_latest) YAML 声明式源不提供 — 服务自动
        降级为仅修复轮模式并放慢节奏。
        """
        # 当日窗口按北京时间墙钟 (naive, 与分钟K契约及 kline_sync.fetch_intraday_custom_batch
        # 回退路径同口径): datetime.now() 取服务器本地时区, UTC 主机上窗口整体早 8 小时
        end = cn_now().replace(tzinfo=None)
        start = end.replace(hour=0, minute=0, second=0, microsecond=0)
        return self._fetch_minute_dataset(
            "full_minute", symbols, start, end, asset_type, "1m", None,
        )

    def _fetch_minute_dataset(
        self,
        ds_name: str,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: AssetType = "stock",
        freq: str = "1m",
        on_chunk_done: Callable[[int, int], None] | None = None,
    ) -> pl.DataFrame:
        parts = [df for df in self._iter_minute_dataset(
            ds_name, symbols, start_time, end_time, asset_type, freq, on_chunk_done,
        ) if not df.is_empty()]
        return pl.concat(parts, how="diagonal_relaxed") if parts else pl.DataFrame()

    def _iter_minute_dataset(
        self, ds_name: str, symbols: list[str], start_time: datetime | None,
        end_time: datetime | None, asset_type: AssetType, freq: str, on_chunk_done,
    ) -> Iterator[pl.DataFrame]:
        if not symbols:
            return
        cfg = self._dataset(ds_name)
        override: dict[str, Any] = {}
        if cfg.asset_type_param:
            override[cfg.asset_type_param] = asset_type
        if cfg.freq_param:
            override[cfg.freq_param] = freq
        chunks = chunked(symbols, cfg.batch)
        for i, chunk in enumerate(chunks):
            self._minute_pacer.wait(ds_name, cfg.rpm,
                                    (lambda cur=i: on_chunk_done(cur, len(chunks))) if on_chunk_done else None)
            try:
                rows = self._request_rows(
                    cfg, symbols=chunk, start_time=start_time, end_time=end_time,
                    override_params=override or None, override_body=override or None,
                )
            except Exception as exc:  # history failures must reach the task
                raise ProviderRequestError(f"自定义源 {self.name} 分钟请求失败: {type(exc).__name__}") from exc
            df = self._mapped_frame(cfg, rows, dataset=ds_name)
            df = self._normalize_minute(df)
            yield df
            if on_chunk_done:
                on_chunk_done(i + 1, len(chunks))

    def get_financials(
        self,
        table: str,
        symbols: list[str],
        latest_only: bool = True,
    ) -> pl.DataFrame:
        """拉取财务数据。table 包含四张财务报表及 shares 股本表。

        custom 源用一个 'financial' dataset 配置覆盖全部财务表; 请求时把 table 作为参数传给上游,
        上游根据 table 返回对应数据。字段由数据源决定, 这里只确保有 symbol 列。
        """
        cfg = self._dataset("financial")
        frames: list[pl.DataFrame] = []
        chunks = chunked(symbols, cfg.batch)
        for i, chunk in enumerate(chunks):
            sleep_between_batches(i, cfg.rpm)
            # 把 table 注入到请求参数 (上游据此区分财务表)
            extra_params = {**cfg.params, "table": table}
            extra_body = {**cfg.body, "table": table}
            if table == "shares":
                extra_params["latest"] = latest_only
                extra_body["latest"] = latest_only
            rows = self._request_rows(
                cfg, symbols=chunk,
                override_params=extra_params, override_body=extra_body,
            )
            df = self._mapped_frame(cfg, rows, dataset="financial")
            if not df.is_empty():
                frames.append(df)
        if not frames:
            return pl.DataFrame()
        return pl.concat(frames, how="diagonal_relaxed")

    @classmethod
    def _normalize_minute(cls, df: pl.DataFrame) -> pl.DataFrame:
        """把映射后的 df 规范成 minute canonical 列。"""
        if df.is_empty():
            return df
        if "datetime" in df.columns and df.schema["datetime"] != pl.Datetime("us"):
            if df.schema["datetime"] == pl.Utf8:
                # 字符串 datetime 直接 cast 会整体置 null (polars 不做字符串解析);
                # 先解析再对齐微秒精度 (#225, 参照
                # kline_sync._enforce_minute_beijing_wallclock 的处理)。
                # Series 级立即解析: 表达式错误要到 collect 才抛, 无法按格式回退
                df = df.with_columns(cls._parse_datetime_series(df["datetime"]))
            df = df.with_columns(pl.col("datetime").cast(pl.Datetime("us"), strict=False))
        for col in ("open", "high", "low", "close", "volume", "amount"):
            if col in df.columns:
                df = df.with_columns(pl.col(col).cast(pl.Float64, strict=False))
        keep = [c for c in ("symbol", "datetime", "open", "high", "low", "close", "volume", "amount") if c in df.columns]
        return df.select(keep) if keep else pl.DataFrame()

    _DATETIME_STR_FORMATS = (
        None,  # 自动推断
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
        "%Y/%m/%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
    )

    @classmethod
    def _parse_datetime_series(cls, s: pl.Series) -> pl.Series:
        """逐格式尝试解析字符串 datetime; 均失败返回全 null (宽松语义)。"""
        for fmt in cls._DATETIME_STR_FORMATS:
            try:
                return (
                    s.str.to_datetime(strict=False, format=fmt)
                    if fmt else s.str.to_datetime(strict=False)
                )
            except Exception:  # noqa: BLE001 — 该格式不适用, 换下一个
                continue
        return pl.Series("datetime", [None] * s.len(), dtype=pl.Datetime("us"))

    def test_dataset(self, dataset: str, symbols: list[str] | None = None) -> dict:
        cfg = self._dataset(dataset)
        if dataset == "instruments":
            # 维表是全表接口: 试拉走与正式同步完全相同的路径(不带 symbols 过滤
            # 参数、同一 field_map 与股票过滤), 保证试拉行数/内容 = 落库规模。
            df = self._instrument_frame()
            return {
                "provider": self.name,
                "dataset": dataset,
                "rows": df.height,
                "columns": df.columns,
                "preview": df.head(5).to_dicts() if not df.is_empty() else [],
            }
        test_symbols = symbols or ["000001.SZ"]
        end_time = datetime.now()
        start_time = end_time - timedelta(days=7)
        if dataset == "realtime":
            rows = self._request_rows(cfg)
        elif dataset == "depth5":
            rows = self._request_rows(cfg, symbols=test_symbols)
        elif dataset == "financial":
            # 财务测试取 metrics 表: 与生产 get_financials("metrics") 同口径
            override = {**cfg.params, "table": "metrics"}
            rows = self._request_rows(
                cfg,
                symbols=test_symbols,
                override_params=override,
                override_body={**cfg.body, "table": "metrics"},
            )
        elif dataset in {"daily", "adj_factor", "minute", "full_minute"}:
            override: dict[str, Any] = {}
            if cfg.asset_type_param:
                override[cfg.asset_type_param] = "stock"
            if dataset in {"minute", "full_minute"} and cfg.freq_param:
                override[cfg.freq_param] = "1m"
            rows = self._request_rows(
                cfg,
                symbols=test_symbols,
                start_time=start_time,
                end_time=end_time,
                override_params=override or None,
                override_body=override or None,
            )
        else:
            rows = self._request_rows(cfg, symbols=test_symbols)
        if not cfg.field_map:
            # 无 field_map 的数据集(instruments: 行结构原样透传, 无需映射)没有
            # 可过滤的目标列集, map_rows 对空 field_map 返回空表, 试拉面板会
            # 显示 0 列 0 行, 看起来像没拉到数据。这里直接展示原始行。
            df = pl.DataFrame(rows, infer_schema_length=None) if rows else pl.DataFrame()
        else:
            df = self._mapped_frame(cfg, rows, dataset=dataset)
        return {
            "provider": self.name,
            "dataset": dataset,
            "rows": len(rows),
            "columns": df.columns,
            "preview": df.head(5).to_dicts() if not df.is_empty() else [],
        }


    def _mapped_frame(
        self, cfg: DatasetConfig, rows: list[dict], dataset: str | None = None,
    ) -> pl.DataFrame:
        """按数据集类型构造映射后的帧。

        depth5 走显式 schema 特化 (tdxapi 嵌套挂单量是 JSON int 形态, 与价格
        float 同数组混合, 泛型推断的 List/Int64 builder 冲突), 且特化只按调用方
        显式传入的 ``dataset == "depth5"`` 判定 —— 不能猜原始行里有没有 ``asks``:
        realtime 附带盘口时 (评审 2026-12-23 P1) 会被误当五档, 按五档列白名单
        裁剪后价格/成交量等报价字段全部丢失。
        """
        if dataset == "depth5" and rows and isinstance(rows[0], dict):
            # 字段映射与筛选统一走 _depth_map_rows: 显式映射 (含 code→symbol,
            # 源用 code 命名时不映射整只股票会被丢弃) 优先于原始同名键, 元数据
            # 歧义的行直接拒绝, 不按键顺序选值 (评审 2026-12-27 P1)。
            mapped, rejected = _depth_map_rows(rows, cfg.field_map)
            if rejected:
                logger.warning(
                    "custom %s depth5: %d/%d 条盘口因字段映射无法消歧被拒绝 "
                    "(多个源字段同时映射到同一目标列: %s)",
                    self.name, rejected, len(rows), "、".join(_depth_ambiguous_targets(cfg.field_map)),
                )
            # 只输出上游实际给了的列 (不凭空补全 null 列): 试拉预览与正式返回的
            # 列集与响应一致; 未显式选用的同族字段不会混进来。
            present = [k for k in _DEPTH_COLUMNS if any(k in r for r in mapped)]
            selected: list[dict] = [{k: r.get(k) for k in present} for r in mapped]
            # 逐列显式 dtype: timestamp 浮点、datetime 字符串各自成列, 任一列
            # 类型不合规也不会报废整批 (评审 2026-12-22 P2)。
            df = pl.DataFrame(
                {k: _depth_column(k, selected) for k in present},
                schema={k: _DEPTH_COLUMN_SCHEMA[k] for k in present},
                strict=False,
            )
            # 显式配置的转换照常执行 (评审 2026-12-27 P2): 特化只负责把嵌套盘口
            # 规整成稳定 dtype, 不能绕开 transforms —— 否则 map(time→datetime) +
            # parse_datetime 的配置对五档失效, datetime 会原样返回字符串。
            return apply_transforms(df, cfg.transforms)
        df = map_rows(rows, cfg.field_map)
        return apply_transforms(df, cfg.transforms)


# depth5 允许输出的列与逐列显式 dtype (顺序即列顺序)。asks/bids 是 [价, 量]
# 嵌套数组, 缺量时用 None 占位, 因此元素类型固定成 Float64; timestamp 浮点、
# datetime 字符串各自成列, 不共用一个推断, 避免某一列类型不合规报废整批。
_DEPTH_COLUMN_SCHEMA: dict[str, pl.DataType] = {
    "symbol": pl.Utf8,
    "asks": pl.List(pl.List(pl.Float64)),
    "bids": pl.List(pl.List(pl.Float64)),
    "ask_prices": pl.List(pl.Float64),
    "ask_volumes": pl.List(pl.Float64),
    "bid_prices": pl.List(pl.Float64),
    "bid_volumes": pl.List(pl.Float64),
    "timestamp": pl.Float64,
    "datetime": pl.Utf8,
}
_DEPTH_COLUMNS: tuple[str, ...] = tuple(_DEPTH_COLUMN_SCHEMA)

# 五档列的语义族: 同族列是同一信息的替代表示 (完整档位数组 / 拆开的价格量 /
# 两种时间表示)。显式映射命中族内任一列时, 该族其余「原始同名键」不再原样
# 透传 —— 否则未选用的字段会混进结果 (评审 2026-12-27 P2: 时间只映射
# ts→timestamp 时, 响应里额外的 datetime 会被 etf_books 优先读走)。
_DEPTH_FAMILY: dict[str, str] = {
    "symbol": "symbol",
    "asks": "asks",
    "ask_prices": "asks",
    "ask_volumes": "asks",
    "bids": "bids",
    "bid_prices": "bids",
    "bid_volumes": "bids",
    "timestamp": "time",
    "datetime": "time",
}


def _depth_explicit_targets(field_map: dict[str, str]) -> dict[str, list[str]]:
    """field_map 显式选择的 目标列 → 源字段列表。

    同名映射 (src == dst) 也算用户显式选择了该列 (如 ``timestamp→timestamp``):
    同语义族其余原始键不得再透传, 避免未选用的旧 datetime 被读到; 空映射或只
    映射代码等旧配置不产生目标列, 保持原样透传兼容 (评审 2026-12-30 P1)。
    """
    targets: dict[str, list[str]] = {}
    for src, dst in field_map.items():
        targets.setdefault(str(dst), []).append(str(src))
    return targets


def _depth_ambiguous_targets(field_map: dict[str, str]) -> list[str]:
    """被多个显式源字段指向的目标列 (配置层面即无法消歧)。"""
    return sorted(
        dst for dst, sources in _depth_explicit_targets(field_map).items() if len(sources) > 1
    )


def _depth_map_rows(rows: list[dict], field_map: dict[str, str]) -> tuple[list[dict], int]:
    """五档行的字段映射: 显式映射优先, 原始同名键按键语义族透传。

    规则 (评审 2026-12-27 P1/P2, 2026-12-30 P1):
    - 显式映射 ``src→dst`` 的值优先; 源字段缺省时才退回原始同名键 ``dst``,
      且该同名键不得已被显式分配给其它目标列 —— 同一原始值绝不能同时赋给
      买卖两侧 (如 asks 已显式映射到 bids 时, asks 目标缺 sells 只能保持未知,
      不能拿原始 asks 兜底)。
      同一目标列被多个显式源映射时, 只有恰好一个源出现在该行才可采用, 两个都在
      即无法消歧 → 整条拒绝, 绝不按键顺序选值 (否则同一份盘口换个 JSON 键顺序
      读写结果就不同, 封板判断随之反转)。
    - 被显式改名消耗掉的源字段不再按原名保留; 同一语义族已有显式映射 (含同名
      映射, 如 timestamp→timestamp) 时该族其余原始键不透传 (未选用的字段不能
      混进结果)。
    - 没有显式映射的原始五档列 (旧配置如 ``field_map={}`` 或只映射 symbol) 仍
      按原名透传, 老配置照常工作。

    返回 ``(映射后的行, 被拒绝条数)``。
    """
    explicit = _depth_explicit_targets(field_map)
    consumed = {src for sources in explicit.values() for src in sources}
    mapped_families = {_DEPTH_FAMILY.get(dst, dst) for dst in explicit}
    mapped_rows: list[dict] = []
    rejected = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        values: dict[str, Any] = {}
        ambiguous = False
        for dst, sources in explicit.items():
            available = [src for src in sources if src in row]
            if len(sources) > 1 and len(available) > 1:
                ambiguous = True
                break
            if available:
                values[dst] = row[available[0]]
            elif dst in row and dst not in consumed:
                values[dst] = row[dst]
        if ambiguous:
            rejected += 1
            continue
        for key, value in row.items():
            if key in consumed or key in explicit or key not in _DEPTH_COLUMNS:
                continue
            if _DEPTH_FAMILY[key] in mapped_families:
                continue
            values[key] = value
        mapped_rows.append(values)
    return mapped_rows, rejected


def _depth_column(key: str, rows: list[dict]) -> list[Any]:
    """取 depth5 某一列的值: 每列走各自的规整函数, 保证 dtype 稳定。

    asks/bids 按档位规整 (价/量缺失或非法保留占位 None, 不丢档: 一只股票卖一量
    为 null 不得把卖二顶到卖一, 也不得让整批一起失败)。
    """
    if key == "symbol":
        return [_depth_symbol(r.get("symbol")) for r in rows]
    if key == "datetime":
        return [_depth_datetime(r.get("datetime")) for r in rows]
    if key == "timestamp":
        return [_depth_number(r.get("timestamp")) for r in rows]
    if key in ("asks", "bids"):
        return [_normalize_depth_levels(r.get(key)) for r in rows]
    return [_depth_numbers(r.get(key)) for r in rows]


def _depth_number(value: Any) -> float | None:
    """挂单价格/量: 缺失或非法返回 None, 数值原样保留 (含小数)。

    缺失量不得写成 0, 真实 0 保持 0.0; 空串、NaN/inf、非数值一律按未知处理。
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            return None
    return number if math.isfinite(number) else None


def _depth_numbers(value: Any) -> list[float | None] | None:
    """并列数值列 (ask_prices/ask_volumes): 缺失保持 None, 不塞 0 不截断。"""
    if value is None or isinstance(value, (str, bytes)):
        return None
    if not isinstance(value, (list, tuple)):
        return None
    return [_depth_number(item) for item in value]


def _depth_symbol(value: Any) -> str | None:
    """symbol 统一成字符串, 缺失保持 None (None 不能变 "None")。"""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _depth_datetime(value: Any) -> str | None:
    """datetime 作为字符串透传 (源给字符串或 epoch 都保留可读形式)。"""
    if value is None:
        return None
    if isinstance(value, str):
        return value.strip() or None
    return str(value)


def _normalize_depth_levels(value: Any) -> list[list[float | None]]:
    """把 [[价, 量], ...] 按原始位置规整为同序档位, 缺失档位/分量保留占位 None。

    档位顺序与个数严格保持: 卖一整档缺失 (``None`` / ``[]``) 占位 ``[None, None]``,
    卖二不得顶到卖一; 只有价格 (``[11.0]``) 占位 ``[11.0, None]``; 缺失量不写成 0
    (真实 0 保持 0.0, 小数 125.5 不截断); 多于 2 个元素只取前两个; 非 list/tuple
    的 value 仍返回 ``[]``。
    """
    if not isinstance(value, (list, tuple)):
        return []
    levels: list[list[float | None]] = []
    for item in value:
        if not isinstance(item, (list, tuple)):
            # 整档缺失 (如 null): 保留占位, 不能让后续档位往前挤
            levels.append([None, None])
            continue
        price = _depth_number(item[0]) if len(item) > 0 else None
        volume = _depth_number(item[1]) if len(item) > 1 else None
        levels.append([price, volume])
    return levels


def _token_from_env(name: str | None) -> str | None:
    if not name:
        return None
    token = os.getenv(name)
    if token:
        return token
    from app import config as _cfg

    raw_candidates = [
        _cfg._ENV_FILE,
        _cfg._PROJECT_ROOT / ".env",
        settings.data_dir.parent / ".env",
        Path.cwd() / ".env",
        Path.cwd().parent / ".env",
    ]
    candidates: list[Path] = []
    seen: set[Path] = set()
    for path in raw_candidates:
        resolved = path.expanduser()
        if resolved not in seen:
            seen.add(resolved)
            candidates.append(resolved)
    env_path = next((path for path in candidates if path.is_file()), None)
    if env_path is None:
        return None
    try:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            text = line.strip()
            if not text or text.startswith("#") or "=" not in text:
                continue
            key, value = text.split("=", 1)
            if key.strip() == name:
                return value.strip().strip('"').strip("'")
    except Exception:  # noqa: BLE001
        return None
    return None
