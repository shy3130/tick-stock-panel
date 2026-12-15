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

import pytest

from app.kronos import service


@pytest.mark.skipif(
    os.environ.get("TSP_RUN_KRONOS_INTEGRATION") != "1",
    reason="真实 Kronos 推理耗时且首次需要下载模型; 设置 TSP_RUN_KRONOS_INTEGRATION=1 后运行",
)
def test_real_model_predicts_valid_ohlcv():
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
    timestamps = service.future_timestamps("1d", bars[-1]["t"], 2)
    forecast = service._run_inference(bars, timestamps, 2, 1.0, 0.9, 1)

    assert [row["t"] for row in forecast] == timestamps
    for row in forecast:
        assert row["low"] <= row["open"] <= row["high"]
        assert row["low"] <= row["close"] <= row["high"]
        assert row["low"] > 0
        assert row["volume"] >= 0
