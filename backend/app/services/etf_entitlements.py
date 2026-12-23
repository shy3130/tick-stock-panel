"""模拟盘和分钟回测共用的本地权益明细、日期校验及持有人份额取整。"""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal, InvalidOperation

import polars as pl
from tivelo_contracts.data import CorporateAction

from app.market_time import CN_TZ


def _date(v):
    return date.fromisoformat(str(v)[:10])


def _stamp(day, hour):
    return datetime.combine(day, time(hour), CN_TZ).astimezone(UTC)


def build_actions(symbol, day, prior, row, source):
    if row.get("unconfirmed") and row.get("quantity_ratio"):
        raise ValueError(f"{symbol} {day} 缺少精确折算比例或零碎份额处置公告，请提供 etf_actions")
    if row.get("unconfirmed"):
        raise ValueError(f"{symbol} {day} 缺少场内分红登记和发放日期，请提供 etf_actions")
    record = _date(row["record_date"]) if row.get("record_date") else prior
    # 部分深市历史公告以登记日开盘前份额为准。当天卖出仍享有权益。
    if record != prior and not (record == day and row.get("notice")):
        raise ValueError(f"{symbol} {day} 缺少登记日行情或登记日与除权日不相邻")
    common = dict(
        instrument_id=symbol,
        record_at=_stamp(prior, 15),
        effective_at=_stamp(day, 9),
        available_at=_stamp(prior, 15),
        revision_id="1",
        source_id=source,
    )
    try:
        cash = Decimal(str(row.get("dividend") or 0))
        ratio = (
            Decimal(str(row["quantity_ratio"]))
            if row.get("quantity_ratio") is not None
            else 1 + Decimal(str(row.get("bonus") or 0))
        )
        if (
            not cash.is_finite()
            or cash < 0
            or not ratio.is_finite()
            or ratio <= 0
            or row.get("allot")
        ):
            raise ValueError("无效的分红或折算比例，配售须单独处理")
    except InvalidOperation as exc:
        raise ValueError(f"{symbol} {day} 分红或份额比例格式错误") from exc
    result = []
    if cash:
        if not row.get("record_date") or not row.get("payment_date"):
            raise ValueError(
                f"{symbol} {day} 分红缺登记日或发放日，请补充 etf_actions 或启用公开分红查询"
            )
        payment = _date(row["payment_date"])
        if payment < day:
            raise ValueError("红利发放日不能早于除息日")
        result.append(
            CorporateAction(
                **common,
                action_id=f"cash.{day}",
                action_type="cash_dividend",
                currency="CNY",
                payment_at=_stamp(payment, 15),
                cash_per_unit=cash,
            )
        )
    if ratio != 1:
        result.append(
            CorporateAction(
                **common, action_id=f"split.{day}", action_type="split", quantity_ratio=ratio
            )
        )
    if not result:
        raise ValueError(f"{symbol} {day} 无法确定除权内容，请提供 etf_actions 明细")
    return result


def read_local(root, days, symbols, evidence):
    events = {}
    factors = {}
    if root is None:
        return events, factors
    path = root / "adj_factor_etf" / "all.parquet"
    if path.is_file():
        df = (
            pl.scan_parquet(path, glob=False)
            .filter(
                pl.col("symbol").is_in(sorted(symbols)),
                pl.col("trade_date").cast(pl.Date).is_between(days[0], days[-1]),
            )
            .collect()
        )
        if evidence is not None and not df.is_empty():
            evidence.record_frame("etf_adjustment_events", df)
        for row in df.iter_rows(named=True):
            key = _date(row["trade_date"]), row["symbol"]
            if key in factors:
                raise ValueError(f"{key} ETF 除权事件重复")
            factors[key] = row
    folder = root / "ext_data" / "etf_actions"
    paths = [(folder / "part.parquet", None)]
    if (folder / "timeseries").is_dir():
        paths.extend((folder / "timeseries" / f"date={day}" / "part.parquet", day) for day in days)
    for path, partition in paths:
        if not path.is_file():
            continue
        frame = (
            pl.scan_parquet(path, glob=False)
            .filter(pl.col("symbol").is_in(sorted(symbols)))
            .collect()
        )
        for row in frame.iter_rows(named=True):
            day = _date(row.get("ex_date") or partition)
            if partition and partition != day:
                raise ValueError("etf_actions 分区与除权日不一致")
            if not days[0] <= day <= days[-1]:
                continue
            key = day, row["symbol"]
            if key in events:
                raise ValueError(f"{key} etf_actions 除权事件重复")
            events[key] = (row, "local.etf_actions")
    return events, factors


_ROUNDINGS = {"floor": ROUND_FLOOR, "ceil": ROUND_CEILING, "half_up": ROUND_HALF_UP}


def settled_units(units, ratio, policy):
    exact = Decimal(units) * ratio
    if policy is not None and policy not in _ROUNDINGS:
        raise ValueError(f"未知零碎份额规则 {policy}")
    if exact == exact.to_integral_value():
        return int(exact)
    if not policy:
        raise ValueError("折算产生非整数份额，缺少实际零碎份额处置规则")
    settled = int(exact.to_integral_value(rounding=_ROUNDINGS[policy]))
    if not settled:
        raise ValueError("折算后无可卖份额，需要核实注销或现金结算记录")
    return settled
