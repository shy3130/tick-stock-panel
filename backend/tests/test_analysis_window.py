import json
from datetime import date, timedelta
from types import SimpleNamespace

import polars as pl

from app.api import stock_analysis
from app.custom.assistant import tools
from app.services import stock_analyzer


async def test_levels_chart_and_analysis_use_the_same_trading_dates(tmp_path, monkeypatch):
    today = date(2026, 12, 18)
    dates = [today - timedelta(days=i) for i in range(500) if (today - timedelta(days=i)).weekday() < 5]
    raw = pl.DataFrame({"date": dates, "close": [10 + i / 10 for i in range(len(dates))]}).with_columns(
        pl.col("close").alias("open"), (pl.col("close") + 1).alias("high"),
        (pl.col("close") - 1).alias("low"), pl.lit(5000).alias("volume"),
    )
    repo = SimpleNamespace(
        get_daily_asset=lambda a, s, start, end: raw.filter(pl.col("date").is_between(start, end)),
        get_name_map=lambda _: {}, resolve_asset_type=lambda _: "stock",
    )
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=repo)))
    for module in (stock_analyzer, tools, stock_analysis):
        monkeypatch.setattr(module, "cn_today", lambda: today)
    symbol = "600519.SH"
    page = stock_analysis.get_levels(req, symbol, 250)
    assert len(page["dates"]) == 250
    assert [r["date"] for r in page["rows"]] == page["dates"] == list(map(str, reversed(dates[:250])))
    assert stock_analysis.get_levels(req, symbol, 30)["level_days"] == 30
    stream = stock_analyzer.analyze_stock_stream(repo, tmp_path, symbol)
    meta = json.loads(await anext(stream))
    await stream.aclose()
    assistant = tools._get_stock_analysis({"symbol": symbol}, SimpleNamespace(repo=repo))
    assert meta["level_days"] == assistant["level_days"] == 250
    assert page["levels"] == meta["levels"] == assistant["levels"]
    assert page["close"] == meta["close"] == assistant["close"] == 10

    repo.resolve_asset_type = lambda _: "etf"
    raw = raw.with_columns(pl.col("open", "close", "high", "low") + 0.004)
    etf = stock_analysis.get_levels(req, "518880.SH", 250)
    assert etf["asset_type"] == "etf"
    assert etf["close"] == etf["rows"][-1]["close"] == 10.004
    assert etf["levels"]["pivot"][0]["value"] == 10.004
