"""分钟限价策略采用的 A 股报价单位、距板空间和成交量约束。"""
from datetime import datetime

import polars as pl


def next_minute_limit(row: dict, history: pl.DataFrame) -> tuple[datetime, float] | None:
    from tivelo_backtest.legacy.minute_limit import next_minute_limit as resolve

    # 成交量以手记，买单最多占该分钟成交股数的 10%。
    return resolve(row, history, tick_size=0.01, minimum_room=0.05, shares_per_volume_unit=10)
