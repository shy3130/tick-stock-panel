"""模拟账户的 ETF 权益台账。只读本地公告和手工明细，不在撮合时联网。"""

from __future__ import annotations

from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from app.services.etf_calendar import HISTORICAL_CLOSURES
from app.services.etf_distributions import history_for_run
from app.services.etf_entitlements import build_actions, read_local, settled_units
from app.services.trading_day import announced_weekday_closures


def _prior(day):
    prior = day - timedelta(days=1)
    while (
        prior.weekday() >= 5
        or prior in HISTORICAL_CLOSURES
        or prior in announced_weekday_closures()
    ):
        prior -= timedelta(days=1)
    return prior


def opening_actions(root, day, held, fills):
    """按除权前持仓确定权益。已记账的旧版因子事件也不能自动重做。"""
    applied = {(f["date"], f["symbol"]) for f in fills if f.get("kind") == "corp_action"}
    symbols = {s for s in held if (str(day), s) not in applied}
    if not symbols:
        return []
    prior = _prior(day)
    events, factors = read_local(root, [day], symbols, None)
    entries = []
    for symbol in sorted(symbols):
        key = day, symbol
        factor = factors.get(key, {})
        changed = factor.get("ex_factor") not in (None, 1)
        if key in events:
            row, source = events[key]
        else:
            matches = []
            for item, source in history_for_run(root, symbol, False, day):
                if item.get("ex_date") == day:
                    matches.append((item, source))
                elif (
                    changed
                    and not item.get("ex_date")
                    and item.get("quantity_ratio")
                    and item["record_date"] in (day, prior)
                ):
                    matches.append(({**item, "record_date": prior}, source))
            if len(matches) > 1:
                raise ValueError(f"{symbol} {day} 有多项权益，请合并提供 etf_actions 明细")
            if matches:
                row, source = matches[0]
            elif any(factor.get(k) for k in ("dividend", "quantity_ratio", "bonus", "allot")):
                row, source = factor, "local.etf_factors"
            elif changed and (str(prior), symbol) not in applied:
                raise ValueError(f"{symbol} {day} 只有复权因子，请同步分红与折算或补充 etf_actions")
            else:
                continue
        actions = build_actions(symbol, day, prior, row, source)
        ratio = next((a.quantity_ratio for a in actions if a.quantity_ratio), Decimal(1))
        per_unit = sum((a.cash_per_unit or Decimal(0)) for a in actions)
        before = held[symbol]["qty"]
        if int(before) != before:
            raise ValueError(f"{symbol} 旧持仓含非整数份额，请先核对历史台账")
        before = int(before)
        after = settled_units(before, ratio, row.get("fraction_policy"))
        if ratio != 1 and any(
            f["symbol"] == symbol and f["date"] >= str(day) and f.get("kind", "fill") == "fill"
            for f in fills
        ):
            raise ValueError(f"{symbol} {day} 已有成交，无法在成交后补记份额折算，请核对台账")
        entry = dict(
            kind="corp_action",
            symbol=symbol,
            source=source,
            notice=row.get("notice"),
            record_date=str(row.get("record_date") or prior),
            factor=float(ratio),
            fraction_policy=row.get("fraction_policy"),
            qty_before=before,
            qty_after=after,
            cost_before=held[symbol]["avg_cost"],
            dividend_per_unit=str(per_unit),
        )
        if per_unit:
            entry["dividend"] = float(
                (before * per_unit).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            )
            entry["payment_date"] = str(row["payment_date"])[:10]
        entries.append(entry)
    return entries


def payments(fills, day):
    paid = {(f["symbol"], f["ex_date"]) for f in fills if f.get("kind") == "dividend_payment"}
    for f in fills:
        if (
            f.get("kind") == "corp_action"
            and f.get("dividend")
            and f["payment_date"] <= day
            and (f["symbol"], f["date"]) not in paid
        ):
            yield dict(
                kind="dividend_payment",
                symbol=f["symbol"],
                ex_date=f["date"],
                payment_date=f["payment_date"],
                cash_delta=f["dividend"],
            )


def receivable_delta(f):
    if f.get("kind") == "dividend_payment":
        return -f["cash_delta"]
    return f.get("dividend", 0) if f.get("kind") == "corp_action" else 0


def apportion(lots, entry):
    """按持有人实际到账数分摊批次。累计分配避免每笔进位，保留总成本与买入日期。"""
    before, after = entry["qty_before"], entry["qty_after"]
    if sum(lot["qty"] for lot in lots) != before:
        raise ValueError("ETF 折算前台账持仓与登记份额不符")
    cents = int(Decimal(str(entry.get("dividend", 0))) * 100)
    units = allocated = credited = 0
    cost = income = 0.0
    result = []
    for lot in lots:
        units += int(lot["qty"])
        target = units * after // before
        cost += lot.get("cost", 0)
        # 以分为单位累计分配，保证所有批次的红利之和等于账户实收。
        accrued = units * cents // before
        income += lot.get("income", 0) + (accrued - credited) / 100
        credited = accrued
        if target == allocated:
            continue
        lot["qty"] = target - allocated
        if "cost" in lot:
            lot.update(cost=cost, income=income)
        result.append(lot)
        allocated, cost, income = target, 0.0, 0.0
    lots[:] = result
