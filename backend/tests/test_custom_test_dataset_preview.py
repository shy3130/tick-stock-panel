"""test_dataset 对无 field_map 数据集(instruments)的预览行为。

instruments 数据集按设计不声明 field_map(行结构原样透传): map_rows 对空
field_map 返回空表, 若 test_dataset 一律走 _mapped_frame, 试拉面板会显示
0 列 0 行, 看起来像没拉到数据 — 实际 rows 已取回。
"""

from __future__ import annotations

from app.data_providers.custom.config import config_from_dict
from app.data_providers.custom.provider import GenericHTTPProvider


def _provider() -> GenericHTTPProvider:
    return GenericHTTPProvider(config_from_dict({
        "name": "tdxsharp",
        "datasets": {
            "instruments": {
                "url": "http://example.test/instruments",
                "response_path": "data",
                "params": {"asset_type": "stock"},
            },
        },
    }))


def test_test_dataset_shows_raw_rows_without_field_map(monkeypatch):
    provider = _provider()
    rows = [
        {
            "symbol": "600000.SH", "name": "浦发银行", "type": "stock",
            "ext": {"total_shares": 33305837500.0},
        },
        {"symbol": "600004.SH", "name": "白云机场", "type": "stock"},
    ]
    monkeypatch.setattr(provider, "_request_rows", lambda cfg, **kwargs: rows)

    out = provider.test_dataset("instruments", None)
    assert out["rows"] == 2
    assert out["columns"] == ["symbol", "name", "type", "ext"]
    assert out["preview"][0]["symbol"] == "600000.SH"
    assert out["preview"][0]["ext"]["total_shares"] == 33305837500.0


def test_test_dataset_empty_rows_without_field_map(monkeypatch):
    provider = _provider()
    monkeypatch.setattr(provider, "_request_rows", lambda cfg, **kwargs: [])

    out = provider.test_dataset("instruments", None)
    assert out["rows"] == 0
    assert out["columns"] == []
    assert out["preview"] == []
