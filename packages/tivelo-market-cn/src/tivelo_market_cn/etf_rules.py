"""沪深 ETF 二级市场交易参数。交易所名单按可确认的日期生效，禁止用简称猜例外。"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

# 仅用于缺少资产列的股/基/指数混合计算，判断价格单位，不推断 T+0 或 20% 资格。
ETF_PATTERN = r"^(?:5[123568][0-9]{4}\.SH|15[89][0-9]{3}\.SZ)$"
_TICK = Decimal("0.001")


def is_etf_symbol(symbol: str) -> bool:
    return re.fullmatch(ETF_PATTERN, symbol) is not None


def tick_price(value: Decimal | float) -> float:
    return float(Decimal(str(value)).quantize(_TICK, rounding=ROUND_HALF_UP))


@dataclass(frozen=True)
class ETFRule:
    sell_lag_sessions: int = 1
    limit_pct: float = 0.10

    def limits(self, previous: float) -> tuple[float, float]:
        base = Decimal(str(previous)).quantize(_TICK, rounding=ROUND_HALF_UP)
        change = base * Decimal(str(self.limit_pct))
        return tick_price(base + change), tick_price(base - change)


class _Override(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    symbol: str = Field(pattern=ETF_PATTERN)
    effective_from: date
    effective_to: date = date.max
    sell_lag_sessions: int | None = Field(default=None, ge=0, le=1)
    limit_pct: float | None = None

    @model_validator(mode="after")
    def check_terms(self):
        if self.effective_to < self.effective_from:
            raise ValueError("结束日期早于生效日期")
        if self.sell_lag_sessions is None and self.limit_pct is None:
            raise ValueError("缺少可卖等待期或涨跌幅")
        if self.limit_pct is not None and self.limit_pct not in (0.10, 0.20):
            raise ValueError("ETF 涨跌幅应填 0.10 或 0.20")
        return self


@dataclass(frozen=True)
class Window:
    symbols: frozenset[str]
    start: date
    end: date
    value: int | float
    since: Mapping[str, date] = field(default_factory=dict)

    def active(self, symbol: str, day: date) -> bool:
        return symbol in self.symbols and self.since.get(symbol, self.start) <= day <= self.end


@dataclass(frozen=True)
class ETFRules:
    lag: tuple[Window, ...]
    bands: tuple[Window, ...]
    fingerprint: str
    as_of: date
    listing_dates: Mapping[str, date]
    delisting_dates: Mapping[str, date]

    def members(self, *, same_day: bool) -> set[str]:
        result = set()
        for window in self.lag if same_day else self.bands:
            active = {s for s in window.symbols if window.active(s, self.as_of)}
            if window.value == (0 if same_day else 0.20):
                result.update(active)
            else:
                result.difference_update(active)
        return result

    def resolve(self, symbol: str, day: date) -> ETFRule:
        lag = next(
            (w.value for w in reversed(self.lag) if w.active(symbol, day)),
            1,
        )
        pct = next(
            (w.value for w in reversed(self.bands) if w.active(symbol, day)),
            0.10,
        )
        return ETFRule(int(lag), float(pct))


class ExchangeChange(_Override):
    observed_on: date
    basis: str = Field(pattern="^(listing|observed|announcement)$")

    @model_validator(mode="after")
    def validate_change(self):
        if self.effective_from > self.observed_on or self.effective_to != date.max:
            raise ValueError("交易所变更的生效时间无效")
        if self.basis == "listing" and (self.sell_lag_sessions == 1 or self.limit_pct == 0.10):
            raise ValueError("上市日期不能作为移出名单的依据")
        if self.basis == "observed" and self.effective_from != self.observed_on:
            raise ValueError("没有生效依据，不能追溯生效")
        return self


class ExchangeHistory(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    as_of: date
    changes: tuple[ExchangeChange, ...] = ()

    @model_validator(mode="after")
    def validate_order(self):
        seen = {}
        for record in self.changes:
            if record.observed_on > self.as_of:
                raise ValueError("交易所变更晚于快照日期")
            for key in ("sell_lag_sessions", "limit_pct"):
                if getattr(record, key) is not None:
                    pair = record.symbol, key
                    if seen.get(pair, date.min) >= record.effective_from:
                        raise ValueError("交易所规则日期重复或倒序")
                    seen[pair] = record.effective_from
        return self


@lru_cache(maxsize=1)
def _catalog():
    raw = Path(__file__).with_name("etf_presets").joinpath("exchange.json").read_bytes()
    data = json.loads(raw)
    listing = {s: date.fromisoformat(d) for s, d in data["listing_dates"].items()}
    start = {**listing, **{s: date.fromisoformat(d) for s, d in data["effective_from"].items()}}

    def group(key, value):
        symbols = frozenset(data[key])
        dates = MappingProxyType({s: start[s] for s in sorted(symbols)})
        return Window(symbols, min(dates.values()), date.max, value, dates)

    return (
        date.fromisoformat(data["as_of"]),
        group("same_day", 0),
        group("twenty_percent", 0.20),
        MappingProxyType(listing),
        MappingProxyType({s: date.fromisoformat(d) for s, d in data["delisting_dates"].items()}),
        TypeAdapter(list[_Override]).validate_json(json.dumps(data["history"])),
        hashlib.sha256(raw).digest(),
    )


def load_etf_rules(
    *, history: ExchangeHistory | None = None, overrides: bytes | None = None
) -> ETFRules:
    """Compile an immutable offline snapshot. Later observations never rewrite an earlier interval."""
    as_of, lag_base, band_base, listing, delisting, retired, signature = _catalog()
    lag, bands = [lag_base], [band_base]
    digest = hashlib.sha256(signature)

    def apply(row):
        for key, windows in (("sell_lag_sessions", lag), ("limit_pct", bands)):
            value = getattr(row, key)
            if value is not None:
                windows.append(
                    Window(frozenset([row.symbol]), row.effective_from, row.effective_to, value)
                )

    for record in retired:
        apply(record)
    if history is not None:
        as_of = max(as_of, history.as_of)
        extra = {}
        starts = [dict(lag_base.since), dict(band_base.since)]
        for record in history.changes:
            # 新上市基金合并到按代码映射的初始区间，避免每新增一只就嵌套一层 Polars 条件。
            if record.basis == "listing" and record.symbol not in listing:
                extra[record.symbol] = record.effective_from
                if record.sell_lag_sessions == 0:
                    starts[0][record.symbol] = record.effective_from
                if record.limit_pct == 0.20:
                    starts[1][record.symbol] = record.effective_from
            else:
                apply(record)
            digest.update(record.model_dump_json().encode())
        for windows, dates in zip((lag, bands), starts, strict=True):
            windows[0] = Window(
                frozenset(dates),
                min(dates.values()),
                date.max,
                windows[0].value,
                MappingProxyType(dates),
            )
        listing = MappingProxyType({**listing, **extra})
    if overrides is not None:
        seen = {}
        for row in TypeAdapter(list[_Override]).validate_json(overrides):
            for key in ("sell_lag_sessions", "limit_pct"):
                if getattr(row, key) is None:
                    continue
                entries = seen.setdefault((row.symbol, key), [])
                if any(
                    w.effective_from <= row.effective_to and row.effective_from <= w.effective_to
                    for w in entries
                ):
                    raise ValueError(f"{row.symbol} {key} 的配置日期重叠")
                entries.append(row)
            apply(row)
        digest.update(overrides)
    return ETFRules(tuple(lag), tuple(bands), digest.hexdigest(), as_of, listing, delisting)
