"""ETF 分红和份额折算。只有核实了成分的事件才能改变现金或份额。"""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import datetime, time
from decimal import Decimal
from itertools import pairwise

from tivelo_market_cn.etf_rules import tick_price

from app.market_time import CN_TZ
from app.services import etf_distributions as distributions
from app.services.etf_entitlements import build_actions as _make
from app.services.etf_entitlements import read_local, settled_units


def load_actions(root, days, symbols, quotes, *, public, explicit, evidence, cancel_event):
    """回放前固定事件版本。公开报表只用于补齐事件，不进入策略可见的行情。"""
    events, factors = read_local(root, days, symbols, evidence)
    sessions = defaultdict(list)
    changes = set()
    for d, s in quotes:
        sessions[s].append(d)
    for s, dates in sessions.items():
        dates.sort()
        for a, b in pairwise(dates):
            if days[0] < b <= days[-1] and not math.isclose(
                quotes[a, s][1], quotes[b, s][1], rel_tol=1e-5
            ):
                changes.add((b, s))
    boundaries = changes | {k for k, v in factors.items() if v.get("ex_factor") != 1}
    unresolved = set()
    required = set()
    if public:
        required = {s for d, s in changes | set(factors) if (d, s) not in events}
        if explicit and len(symbols) <= 20:
            required.update(symbols)
    for symbol in sorted(symbols):
        if cancel_event is not None and cancel_event.is_set():
            raise ValueError("cancelled")
        for row, source_name in distributions.history_for_run(
            root, symbol, symbol in required, days[-1]
        ):
            day = row.get("ex_date")
            if not day:
                # 公开表中的“折算日”可能是登记日，也可能是停牌折算日。
                # 必须用该标的真实因子/复权断点核对，不能一律顺延或倒推。
                stamp = row["record_date"]
                dates = sessions[symbol]
                if not dates or not days[0] <= stamp <= days[-1]:
                    continue
                pivot = bisect_right(dates, stamp)
                until = dates[pivot] if pivot < len(dates) else days[-1]
                if any(
                    s == symbol and stamp <= d <= until and source == "local.etf_actions"
                    for (d, s), (_, source) in events.items()
                ):
                    continue
                choices = sorted(d for d, s in boundaries if s == symbol and stamp <= d <= until)
                if not choices:
                    # 有折算线索但无法判断生效日。不允许跨过这段日期继续使用旧份额。
                    unresolved.update((d, symbol) for d in days if stamp <= d <= until)
                    continue
                day = choices[0]
                i = bisect_left(dates, day)
                if not i:
                    continue
                row = {**row, "record_date": dates[i - 1]}
            if not days[0] < day <= days[-1]:
                continue
            key = day, symbol
            if key not in events:
                events[key] = (row, source_name)
            elif events[key][1] != "local.etf_actions":
                existing = events[key][0]
                if existing["record_date"] != row["record_date"] or any(
                    k in existing and k not in {"record_date", "ex_date"} for k in row
                ):
                    raise ValueError(f"{symbol} {day} 分红送配数据冲突")
                existing.update(row)
    for key, row in factors.items():
        if row.get("bonus") or row.get("dividend") or row.get("quantity_ratio") or row.get("allot"):
            events.setdefault(key, (row, "local.etf_factors"))
    by_day = defaultdict(dict)
    for (day, symbol), (row, source) in sorted(events.items()):
        if day <= days[0]:
            continue
        dates = sessions[symbol]
        i = bisect_left(dates, day)
        if not i:
            continue
        # 停牌期间的权益按实际生效日入账，复牌时不得重复调整。
        observed = days[bisect_left(days, day)]
        if symbol in by_day[observed]:
            raise ValueError(f"{symbol} 缺少连续除权日期间的行情")
        by_day[observed][symbol] = (row, source, dates[i - 1], day)
        if i < len(dates) and dates[i] > day:
            boundaries.discard((dates[i], symbol))
    if evidence is not None:
        import hashlib
        import json

        evidence.runtime["etf_actions_sha256"] = hashlib.sha256(
            json.dumps(
                [(str(k), v) for k, v in sorted(events.items())], default=str, sort_keys=True
            ).encode()
        ).hexdigest()
    return by_day, boundaries | unresolved


class _SettledInventory:
    """仅在处理零碎份额时向原生账户提供已核定的持仓差额。仍由账户登记 split 台账。

    0.1.0a8 的 prepare_split 仅支持每个批次都恰为整数。登记结算按持有人
    汇总取整，不能给每笔成交各进一份，也不能把有理数近似成有限小数比例。
    """

    def __init__(self, inventory, symbol, delta, opening):
        self.inner = inventory
        self.symbol = symbol
        self.delta = delta
        self.opening = opening

    def __getattr__(self, key):
        return getattr(self.inner, key)

    def prepare_split(self, key, ratio):
        if key != self.symbol:
            raise ValueError("折算份额的证券代码不匹配")
        if self.delta == 0:
            return self.inner.prepare_split(key, "1")
        # 只在库存层调整数目，零资金变动，不生成委托、交易费用或虚假成交。
        # 登记日全部份额最早于下一交易日开盘可卖。实际总投入保存在 lot.cost。
        update = self.inner.prepare_fill(
            key,
            "0",
            str(abs(self.delta)),
            "0",
            self.opening,
            self.opening if self.delta > 0 else None,
        )
        if (
            update is None
            or Decimal(update.quantity_delta) != self.delta
            or Decimal(update.cash_delta)
        ):
            raise ValueError("原生账户无法核对折算后的份额和现金")
        return update


def apply_split(lot, action, units, day):
    account = lot.account
    ratio = action.quantity_ratio
    exact = Decimal(lot.units) * ratio
    if exact == units and all((f["shares"] * ratio) % 1 == 0 for f in lot.entries + lot.exits):
        account.apply_action(action, at=action.effective_at)
    else:
        inventory = account._inventory
        opening = int(datetime.combine(day, time(9, 30), CN_TZ).timestamp()) * 1_000_000
        account._inventory = _SettledInventory(
            inventory, action.instrument_id, units - lot.units, opening
        )
        try:
            account.apply_action(action, at=action.effective_at)
        finally:
            account._inventory = inventory
    if lot.units + int(account.ledger[-1].quantity_delta) != units:
        raise ValueError("原生账户折算数量不符")
    lot.units = units


class Entitlements:
    def __init__(self):
        self.pending = defaultdict(list)
        self.receivable = Decimal(0)
        self.paid = Decimal(0)
        self.history = []

    def apply(self, day, symbol, event, quotes, lots, marks):
        row, source, prior, effective = event
        actions = _make(symbol, effective, prior, row, source)
        last = quotes.get((prior, symbol))
        if not last:
            raise ValueError(f"{symbol} 缺少登记日收盘价")
        previous = Decimal(str(last[2]))
        cash = sum((a.cash_per_unit or 0) for a in actions)
        ratio = next((a.quantity_ratio for a in actions if a.quantity_ratio), Decimal(1))
        reference = tick_price((previous - cash) / ratio)
        current = quotes.get((day, symbol))
        if (
            current
            and current[0] is not None
            and not math.isclose(last[1], current[1], rel_tol=1e-5)
            and abs(reference - current[0]) > 0.00101
        ):
            raise ValueError(f"{symbol} {day} 分红或折算与日线复权因子冲突")
        # 停牌没有成交价，保持除权前的经济价值；仅交易所参考价取整到厘。
        marks[symbol] = float((previous - cash) / ratio)
        before = sum(lot.units for lot in lots)
        policy = row.get("fraction_policy")
        for lot in lots:
            old_units = lot.units
            new_units = settled_units(old_units, ratio, policy)
            for action in actions:
                lot.account.capture_entitlement(action, at=action.record_at)
            for action in actions:
                lot.last_event = action.effective_at
                if action.cash_per_unit:
                    lot.account.apply_action(action, at=action.effective_at)
                    amount = lot.account.ledger[-1].receivable_delta
                    lot.dividends += amount
                    lot.daily_proceeds += amount
                    self.receivable += amount
                    self.pending[action.payment_at.astimezone(CN_TZ).date()].append(
                        (lot.account, action)
                    )
                else:
                    apply_split(lot, action, new_units, day)
            # 持仓成本按实际登记份额摊回，最高价和涨跌停参考价仍按公告比例换算。
            lot.basis = (lot.basis - float(cash)) * old_units / new_units
            lot.peak = (lot.peak - float(cash)) / float(ratio)
            lot.split *= ratio
        self.history.append(
            dict(
                symbol=symbol,
                record_date=str(row.get("record_date") or prior),
                ex_date=str(effective),
                payment_date=str(row.get("payment_date") or ""),
                dividend=float(cash),
                quantity_ratio=float(ratio),
                source=source,
                reference_price=reference,
                fraction_policy=policy,
                notice=row.get("notice"),
                before_shares=before,
                after_shares=sum(lot.units for lot in lots),
            )
        )
        return reference

    def pay(self, day):
        amount = Decimal(0)
        for due in sorted(list(self.pending)):
            if due > day:
                break
            for account, action in self.pending.pop(due):
                account.pay_dividend(action, at=action.payment_at)
                amount += account.ledger[-1].cash_delta
        self.receivable -= amount
        self.paid += amount
        return amount
