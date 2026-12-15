"""Run this same probe under both locked environments, using only synthetic data."""

import json
from dataclasses import asdict
from pathlib import Path

import polars as pl

from app.backtest.engine import BacktestEngine, MatcherConfig

FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "docs/engine-platform/evidence/legacy-numeric-baseline.json"
)


def replay(*, blocked: bool) -> dict:
    baseline = json.loads(FIXTURE.read_text(encoding="utf-8"))
    sample = baseline["fixture"]
    # A sell on the fourth bar cannot fill on a one-price limit-down day.
    if blocked:
        for row, price in zip(sample["rows"][3:], (9.0, 9.6, 9.6), strict=True):
            row.update(open=price, high=price, low=price, close=price)
        sample["rows"][3]["signal_limit_down"] = True

    config = baseline["config"]
    config.update(commission_pct=0.0003, stamp_tax_pct=0.0005, slippage_bps=5.0)
    result = BacktestEngine(None).simulate_portfolio(
        pl.DataFrame(sample["rows"]).with_columns(pl.col("date").str.to_date()),
        pl.Series(sample["entries"]),
        pl.Series(sample["exits"]),
        MatcherConfig(**config),
    )
    # Measure actual debits/credits, not a second implementation of the fee model.
    trades = [
        {
            **asdict(t),
            "buy_cost": round(t.entry_value - t.shares * t.entry_price, 2),
            "sell_cost": round(t.shares * t.exit_price - t.exit_value, 2),
        }
        for t in result.trades
    ]
    return {
        "trades": trades,
        "equity_curve": result.equity_curve,
        "drawdown_curve": result.drawdown_curve,
        "stats": {
            key: result.stats[key]
            for key in ("total_return", "max_drawdown", "final_equity", "execution")
        },
    }


def test_costs_and_delayed_sale():
    # 900 shares at 10, then a sale at 11 or 9.60. Keep independent expectations
    # even when both environments would exhibit the same accounting error.
    for blocked, sale, proceeds, cost, equity in (
        (False, "2025-01-07", 9887.13, 12.87, 10879.93),
        (True, "2025-01-08", 8628.77, 11.23, 9621.57),
    ):
        result = replay(blocked=blocked)
        (trade,) = result["trades"]
        assert trade["entry_signal_date"] == "2025-01-02"
        assert trade["entry_date"] == "2025-01-03"
        assert trade["exit_signal_date"] == "2025-01-06"
        assert trade["exit_date"] == sale
        assert trade["blocked_exit_days"] == int(blocked)
        assert (trade["shares"], trade["buy_cost"], trade["sell_cost"]) == (900, 7.20, cost)
        assert trade["exit_value"] == proceeds
        assert [day["positions"] for day in result["equity_curve"]] == [0, 1, 1, int(blocked), 0, 0]
        assert result["stats"]["final_equity"] == equity


if __name__ == "__main__":
    report = {"normal": replay(blocked=False), "limit_down": replay(blocked=True)}
    print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))
