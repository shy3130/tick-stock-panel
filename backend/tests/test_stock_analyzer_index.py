"""AI 分析 prompt 指数 / ETF 文案测试。"""
import json
from types import SimpleNamespace

import polars as pl
import pytest

from app.services import ai_provider, stock_analyzer
from app.services.stock_analyzer import _build_user_prompt


def test_user_prompt_index_no_financials():
    prompt = _build_user_prompt(
        kline_tail=[{"date": "2026-07-24", "close": 3000.0}],
        fins={"metrics": [], "income": []},
        levels={}, close=3000.0, symbol="000001.SH", focus="",
        asset_type="index",
    )
    assert "指数" in prompt
    assert "Free 模式" not in prompt  # 指数无财务是常态, 不走 Free 文案


def test_user_prompt_etf_no_financials():
    """ETF 无上市公司财务是常态, 不得走股票 Free/未同步文案。

    指数分支已单独处理, ETF 若落入 else, 提示词会写成「Free 模式或尚未
    同步财务报表」, 模型按系统提示词第 4 节输出「财务接入中」, 用户会以为
    是套餐或同步问题, 而不是场内基金本来就没有公司报表。
    """
    prompt = _build_user_prompt(
        kline_tail=[{"date": "2026-07-24", "close": 4.12}],
        fins={"metrics": [], "income": []},
        levels={}, close=4.12, symbol="510300.SH", focus="",
        asset_type="etf",
    )
    assert "ETF" in prompt
    assert "Free 模式" not in prompt
    assert "尚未同步财务报表" not in prompt



@pytest.mark.parametrize("asset", ["stock", "etf", "index"])
async def test_report_never_reads_or_sends_simulated_positions(tmp_path, monkeypatch, asset):
    from app.strategy import paper

    monkeypatch.setattr(paper, "list_account_ids", lambda *_: pytest.fail("不应访问模拟账户"))
    monkeypatch.setattr(stock_analyzer, "_load_kline", lambda *_: pl.DataFrame({"close": [9.1]}))
    monkeypatch.setattr(stock_analyzer, "compute_levels", lambda *_: {})
    monkeypatch.setattr(stock_analyzer, "_load_financials", lambda *_: {})
    sent = []

    async def stream(messages, **kwargs):
        sent.extend(messages)
        yield "结果"

    monkeypatch.setattr(ai_provider, "stream_ai_text", stream)
    repo = SimpleNamespace(resolve_asset_type=lambda _: asset)
    events = [json.loads(x) async for x in stock_analyzer.analyze_stock_stream(repo, tmp_path, "518880.SH")]
    assert events[-1]["type"] == "done"
    assert "518880.SH" in sent[1]["content"]
    assert "模拟盘" not in sent[1]["content"]
    assert "持有/减仓/加仓" not in str(sent)


async def test_report_error_never_exposes_upstream_payload(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(stock_analyzer, "_load_kline", lambda *_: pl.DataFrame({"close": [9.1]}))
    monkeypatch.setattr(stock_analyzer, "compute_levels", lambda *_: {})

    async def stream(*args, **kwargs):
        raise ValueError("token=private-test-data")
        yield  # pragma: no cover

    monkeypatch.setattr(ai_provider, "stream_ai_text", stream)
    repo = SimpleNamespace(resolve_asset_type=lambda _: "etf")
    events = [json.loads(x) async for x in stock_analyzer.analyze_stock_stream(repo, tmp_path, "518880.SH")]
    assert events[-1]["type"] == "error"
    assert "private-test-data" not in str(events) + caplog.text
