"""Kronos 真实模型冒烟测试 (默认跳过)。

运行方式:
    uv sync --extra dev --extra kronos
    TSP_RUN_KRONOS_INTEGRATION=1 uv run --extra dev --extra kronos pytest tests/test_kronos_integration.py -q

需要已安装 kronos 可选依赖 (`uv sync --extra kronos` 或 `uv sync --extra dev --extra kronos`),
且首次运行允许下载模型权重。
"""
from __future__ import annotations

import math
import os
from datetime import date, timedelta

import polars as pl
import pytest

from app.config import settings
from app.kronos import service

pytestmark = pytest.mark.integration

_INTEGRATION_SEED = 42


class _IntegrationRepo:
    """把固定日 K 提供给公开 predict 入口，避免测试触发真实仓库/数据目录。"""

    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows

    def resolve_asset_type(self, symbol: str) -> str:
        return "stock"

    def latest_daily_date(self):
        return date.fromisoformat(self.rows[-1]["t"])

    def get_instruments_asset(self, asset_type: str):
        return pl.DataFrame({"symbol": ["600000.SH"], "name": ["集成测试股份"]})

    def get_name_map(self, symbols: list[str]) -> dict[str, str]:
        return {symbols[0]: "集成测试股份"}

    def get_daily_asset(self, asset_type, symbol, start, end, columns=None):
        return pl.DataFrame({
            "date": [date.fromisoformat(row["t"]) for row in self.rows],
            "open": [row["open"] for row in self.rows],
            "high": [row["high"] for row in self.rows],
            "low": [row["low"] for row in self.rows],
            "close": [row["close"] for row in self.rows],
            "volume": [row["volume"] for row in self.rows],
            "amount": [row["amount"] for row in self.rows],
        })


@pytest.mark.skipif(
    os.environ.get("TSP_RUN_KRONOS_INTEGRATION") != "1",
    reason="真实 Kronos 推理耗时且首次需要下载模型; 设置 TSP_RUN_KRONOS_INTEGRATION=1 后运行",
)
def test_real_model_predicts_valid_ohlcv(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(service, "cn_today", lambda: date(2026, 10, 10))
    bars = []
    for index in range(40):
        close = 100.0 + math.sin(index / 4) * 2
        bars.append({
            "t": (date(2026, 9, 1) + timedelta(days=index)).isoformat(),
            "open": close - 0.2,
            "high": close + 0.4,
            "low": close - 0.5,
            "close": close,
            "volume": 1000.0 + index,
            "amount": (1000.0 + index) * close,
        })

    # predict 公有入口当前不接受 seed；在测试侧包装推理调用以显式传入固定 seed，
    # 不修改生产签名，同时仍走真实 predict 与真实模型。
    original_run_inference = service._run_inference
    seeds: list[int | None] = []

    def seeded_run_inference(
        context, timestamps, pred_len, temperature, top_p, sample_count, seed=None,
    ):
        seeds.append(_INTEGRATION_SEED)
        return original_run_inference(
            context, timestamps, pred_len, temperature, top_p, sample_count,
            seed=_INTEGRATION_SEED,
        )

    monkeypatch.setattr(service, "_run_inference", seeded_run_inference)
    service.reset_engine()
    try:
        payload = service.predict(
            _IntegrationRepo(bars),
            "600000.SH",
            timeframe="1d",
            lookback=40,
            pred_len=2,
            sample_count=1,
        )
    finally:
        service.reset_engine()

    assert seeds == [_INTEGRATION_SEED]
    assert payload["symbol"] == "600000.SH"
    assert len(payload["history"]) == 40
    assert len(payload["forecast"]) == 2
    assert len({row["t"] for row in payload["forecast"]}) == 2
    for row in payload["forecast"]:
        assert row["low"] <= row["open"] <= row["high"]
        assert row["low"] <= row["close"] <= row["high"]
        assert row["low"] > 0
        assert row["volume"] >= 0
