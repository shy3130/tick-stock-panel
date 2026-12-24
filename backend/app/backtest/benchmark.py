"""策略回测相对上证指数的表现。收益均为小数，缺失值不按零收益处理。"""

import math

import numpy as np

BENCHMARK_SYMBOL = "000001.SH"


def benchmark_stats(
    equity_curve: list[dict], benchmark_curve: list[dict], total_return: float | None,
) -> dict:
    """首尾收盘价算区间收益。日收益回归仅使用交易日完整对齐的两条曲线。"""
    stats = {
        "benchmark_symbol": BENCHMARK_SYMBOL, "benchmark_return": None,
        "excess_return": None, "excess": None, "alpha": None,
    }
    # 分钟回放同日有多个时点时，仅保留收盘时的权益。
    equity = {str(row["date"])[:10]: row["value"] for row in equity_curve}
    if len(equity) < 2:
        return stats
    dates = sorted(equity)
    closes = {row["date"]: row["close"] for row in benchmark_curve if dates[0] <= row["date"] <= dates[-1]}
    first, last = closes.get(dates[0]), closes.get(dates[-1])
    if not all(v is not None and math.isfinite(v) and v > 0 for v in (first, last)):
        return stats
    benchmark_return = last / first - 1
    stats["benchmark_return"] = round(benchmark_return, 8)
    if total_return is not None and math.isfinite(total_return):
        # excess 保留给使用旧版全量模式字段的调用方。
        stats["excess"] = stats["excess_return"] = round(total_return - benchmark_return, 8)

    # 至少两个日收益观测。缺日时不把跨日涨跌当成一天的收益。
    if len(dates) < 3 or equity.keys() != closes.keys():
        return stats
    values = np.asarray([[closes[d], equity[d]] for d in dates], dtype=float)
    if not np.isfinite(values).all() or (values[:, 0] <= 0).any() or (values[:-1, 1] <= 0).any():
        return stats
    market, strategy = (np.diff(values, axis=0) / values[:-1]).T
    centered = market - market.mean()
    variance_sum = centered @ centered
    if variance_sum > np.finfo(float).eps:
        beta = (centered @ (strategy - strategy.mean())) / variance_sum
        # 无风险利率为 0。回归截距是日 Alpha，按 252 个交易日线性年化。
        alpha = float((strategy.mean() - beta * market.mean()) * 252)
        if math.isfinite(alpha):
            stats["alpha"] = round(alpha, 8)
    return stats
