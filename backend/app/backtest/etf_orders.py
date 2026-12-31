"""ETF 当日限价委托与分钟成交量模型。历史盘口只在委托时读取一次。"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from tivelo_contracts.execution import PriceScale, PriceValue
from tivelo_market_cn.etf_rules import tick_price

from app.services.etf_depth import levels as _levels
from app.services.etf_depth import read_books


class Limit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)
    signal: Literal[True] | None = None
    ticks: int | None = Field(default=None, ge=-10000, le=10000)
    price: float | None = Field(default=None, gt=0, le=100000)

    @model_validator(mode="after")
    def valid_price(self):
        if sum(v is not None for v in (self.price, self.ticks, self.signal)) != 1:
            raise ValueError("ETF 限价应指定固定价、相对档数或策略信号价中的一种")
        if self.price is not None and tick_price(self.price) != self.price:
            raise ValueError("ETF 限价最小单位为 0.001 元")
        return self

    def from_row(self, row, column):
        if not self.signal:
            return self
        if row.get(column) is None:
            raise ValueError(f"ETF 策略信号缺少 {column} 未复权限价")
        return Limit(price=row[column])

    def resolve(self, anchor, bounds):
        up, down = bounds
        if self.price is not None:
            return self.price if down <= self.price <= up else None
        return min(up, max(down, tick_price(anchor + self.ticks * 0.001)))


class OrderOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)
    buy: Limit | None = None
    sell: Limit | None = None
    queue: Literal["off", "estimate", "depth"] = "off"
    ahead_lots: int = Field(default=0, ge=0, le=100000000)
    participation_pct: float = Field(default=10, gt=0, le=100)
    public_actions: bool = False
    slippage_model: Literal["rounded", "bps", "ticks"] = "rounded"
    slippage_ticks: int = Field(default=1, ge=0, le=10000)
    t1_exit_time: str | None = Field(
        default=None,
        pattern=r"^(09:[3-5]\d|10:[0-5]\d|11:([0-2]\d|30)|13:[0-5]\d|14:([0-4]\d|5[0-5]))$",
    )

    @model_validator(mode="after")
    def check_limits(self):
        if self.queue != "off" and self.buy is None and self.sell is None:
            raise ValueError("盘口排队至少要启用一侧限价")
        return self


@dataclass(frozen=True)
class Bar:
    opening: float
    high: float
    low: float
    close: float
    volume: float  # 手


@dataclass(frozen=True)
class RawLimit:
    """本入口只签发交易所原价的委托，不接受策略传入的复权比例。"""

    scale: PriceScale

    @classmethod
    def at(cls, symbol, decision):
        return cls(
            PriceScale(
                provider_id="workbench.etf",
                mode="raw",
                anchor_at=None,
                instrument_id=symbol,
                decision_at=decision,
                currency="CNY",
                raw_multiplier="1",
            )
        )

    def to_raw(self, value: PriceValue, *, decision_at):
        if value.scale != self.scale or decision_at != self.scale.decision_at:
            raise ValueError("限价委托的标的或决策时间不匹配")
        return value.value


def read_depth(root, day, symbols, evidence):
    """仅使用盘中历史分区，不读取日终封单。"""
    if root is None:
        return {}
    books = read_books(root, day, symbols, evidence)
    return {(s, f"{m // 60:02}:{m % 60:02}"): value for (s, m), value in books.items()}


@dataclass
class LimitOrder:
    price: float
    buy: bool
    ahead: int
    initial_ahead: int
    participation: float | None
    snapshot: str | None = None
    immediate: int | None = None
    placed_at: str = ""

    @classmethod
    def place(cls, price, buy, options, books, symbol, hm, counts):
        if options.queue == "off":
            return cls(price, buy, 0, 0, None)
        ahead = options.ahead_lots * 100
        stamp = None
        immediate = None
        if options.queue == "depth":
            snapshot = books.get((symbol, hm))
            if snapshot is None:
                raise ValueError(f"{symbol} {hm} 缺少委托时可见的 etf_depth5 五档快照")
            stamp, row = snapshot
            bids, asks = _levels(row, "bid"), _levels(row, "ask")
            if not (bids or asks) or (bids and asks and max(bids) >= min(asks)):
                raise ValueError("etf_depth5 缺少有效双边价差或档位为空")
            same, opposite = (bids, asks) if buy else (asks, bids)
            if same and (price < min(same) if buy else price > max(same)):
                raise ValueError(f"{symbol} {hm} 委托价超出可见五档，无法判断前方排队量")
            ahead = same.get(price, 0)
            immediate = (
                sum(q for p, q in opposite.items() if (p <= price if buy else p >= price)) or None
            )
        counts[f"queue_{options.queue}_orders"] += 1
        counts["queue_initial_shares"] += ahead
        return cls(
            price,
            buy,
            ahead,
            ahead,
            options.participation_pct,
            stamp.isoformat() if stamp else None,
            immediate,
            hm,
        )

    def match(self, bar, remaining, counts):
        # 每分钟只使用一次可参与量。只触价时先消耗同价在先量，穿价表明该价队列已通过。
        through = bar.low < self.price if self.buy else bar.high > self.price
        touched = bar.low <= self.price if self.buy else bar.high >= self.price
        if not touched:
            return None
        qty = min(remaining, 1000000)
        if self.participation is not None:
            capacity = int(Decimal(str(bar.volume)) * Decimal(str(self.participation)))
            if through:
                self.ahead = 0
            consumed = min(self.ahead, capacity)
            self.ahead -= consumed
            capacity -= consumed
            if self.immediate is not None:
                capacity = min(capacity, self.immediate)
                self.immediate = None
            qty = min(qty, capacity)
            if self.buy or qty < remaining:
                qty = qty // 100 * 100
            if not qty:
                counts["queue_wait_minutes"] += 1
                return None
        price = min(bar.opening, self.price) if self.buy else max(bar.opening, self.price)
        return price, qty
