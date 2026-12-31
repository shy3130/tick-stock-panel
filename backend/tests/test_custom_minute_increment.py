"""自定义源分钟增量能力判定 (#602 复核阻断项)。

背景: 给 GenericHTTPProvider 加 get_intraday_latest 后, 所有声明式源都被
判定为支持稳态增量 —— 只配 full_minute、无法枚举标的的旧源每轮取回 0 行却
按 6s 节奏空转。能力必须由源自己声明。
"""
from __future__ import annotations

import httpx
import pytest
from tivelo_data.http.config import CustomSourceConfig, DatasetConfig

from app.data_providers.custom import loader
from app.data_providers.custom.provider import GenericHTTPProvider
from app.services import kline_sync

MINUTE_FIELD_MAP = {
    "symbol": "symbol", "datetime": "datetime",
    "open": "open", "high": "high", "low": "low", "close": "close", "volume": "volume",
}
INSTRUMENT_FIELD_MAP = {"code": "symbol", "name": "name", "exchange": "exchange"}


def _config(*, with_instruments: bool) -> CustomSourceConfig:
    datasets = {
        "full_minute": DatasetConfig(
            url="https://quote.example/api/minute",
            response_path="data",
            batch=100,
            rpm=6000,
            field_map=dict(MINUTE_FIELD_MAP),
        ),
    }
    if with_instruments:
        datasets["instruments"] = DatasetConfig(
            url="https://quote.example/api/instruments",
            response_path="data",
            field_map={"code": "symbol", "name": "name", "exchange": "exchange"},
        )
    return CustomSourceConfig(name="tdxapi", display_name="自建行情", datasets=datasets)


def _config_payload(*, with_instruments: bool) -> dict:
    """保存前的前端提交体 (与设置页 save_config 收到的 dict 同形)。"""
    datasets: dict = {
        "full_minute": {
            "url": "https://quote.example/api/minute",
            "response_path": "data",
            "batch": 100,
            "rpm": 6000,
            "field_map": dict(MINUTE_FIELD_MAP),
        },
    }
    if with_instruments:
        datasets["instruments"] = {
            "url": "https://quote.example/api/instruments",
            "response_path": "data",
            "field_map": dict(INSTRUMENT_FIELD_MAP),
        }
    return {
        "name": "tdxapi",
        "display_name": "自建行情",
        "auth": {"type": "none"},
        "datasets": datasets,
    }


def _minute_rows(symbols: list[str], bars: int) -> list[dict]:
    rows = []
    for symbol in symbols:
        for i in range(bars):
            rows.append({
                "symbol": symbol, "datetime": f"2026-12-04 09:{30 + i // 60:02d}:{i % 60:02d}",
                "open": 10.0, "high": 10.1, "low": 9.9, "close": 10.05, "volume": 1000,
            })
    return rows


def _provider(*, with_instruments: bool, handler) -> GenericHTTPProvider:
    provider = GenericHTTPProvider(_config(with_instruments=with_instruments))
    provider._client = httpx.Client(transport=httpx.MockTransport(handler))
    return provider


def test_source_without_instruments_does_not_claim_increment():
    """只配 full_minute 的旧源: 不声称支持增量, 仍走全天修复轮。"""
    provider = _provider(with_instruments=False, handler=lambda r: httpx.Response(200, json={"data": []}))
    assert provider.supports_intraday_latest() is False


def test_source_with_instruments_claims_increment():
    provider = _provider(with_instruments=True, handler=lambda r: httpx.Response(200, json={"data": []}))
    assert provider.supports_intraday_latest() is True


def test_increment_requires_enumerable_universe():
    """无 instruments 数据集时不能静默返回空帧, 要抛错让调用方降级。"""
    provider = _provider(with_instruments=False, handler=lambda r: httpx.Response(200, json={"data": []}))
    with pytest.raises(LookupError):
        provider.get_intraday_latest(count=3)


def test_increment_returns_latest_n_bars_per_symbol():
    def handler(request: httpx.Request) -> httpx.Response:
        if "instruments" in str(request.url):
            return httpx.Response(200, json={"data": [
                {"code": "600000.SH", "name": "浦发", "exchange": "SH"},
                {"code": "000001.SZ", "name": "平安", "exchange": "SZ"},
            ]})
        # 上游接受 count: 每只只回 3 根
        return httpx.Response(200, json={"data": _minute_rows(["600000.SH", "000001.SZ"], 3)})

    provider = _provider(with_instruments=True, handler=handler)
    df = provider.get_intraday_latest(count=3)

    assert df.height == 6
    assert df.group_by("symbol").len()["len"].to_list() == [3, 3]
    assert provider.supports_intraday_latest() is True


def test_increment_trims_when_upstream_ignores_count():
    """上游忽略 count: 本地 tail 仍给出每只 N 根, 同时降级避免每轮拉全天。"""
    def handler(request: httpx.Request) -> httpx.Response:
        if "instruments" in str(request.url):
            return httpx.Response(200, json={"data": [{"code": "600000.SH", "name": "浦发", "exchange": "SH"}]})
        return httpx.Response(200, json={"data": _minute_rows(["600000.SH"], 240)})

    provider = _provider(with_instruments=True, handler=handler)
    df = provider.get_intraday_latest(count=3)

    assert df.height == 3
    # 标记降级后不再声称支持增量 → 下一轮按修复轮节奏跑
    assert provider.supports_intraday_latest() is False


def test_kline_sync_skips_latest_when_source_declines():
    provider = _provider(with_instruments=False, handler=lambda r: httpx.Response(200, json={"data": []}))
    assert kline_sync.fetch_intraday_custom_latest(provider, "tdxapi", count=3) is None


def test_kline_sync_uses_latest_when_supported():
    def handler(request: httpx.Request) -> httpx.Response:
        if "instruments" in str(request.url):
            return httpx.Response(200, json={"data": [{"code": "600000.SH", "name": "浦发", "exchange": "SH"}]})
        return httpx.Response(200, json={"data": _minute_rows(["600000.SH"], 3)})

    provider = _provider(with_instruments=True, handler=handler)
    result = kline_sync.fetch_intraday_custom_latest(provider, "tdxapi", count=3)
    assert result is not None
    df, requests = result
    assert df.height == 3 and requests == 1


def _increment_handler(request: httpx.Request) -> httpx.Response:
    """instruments 回 1 只股票, full_minute 按 count 回 3 根。"""
    if "instruments" in str(request.url):
        return httpx.Response(200, json={"data": [
            {"code": "600000.SH", "name": "浦发", "exchange": "SH"},
        ]})
    return httpx.Response(200, json={"data": _minute_rows(["600000.SH"], 3)})


def test_saved_config_keeps_instruments_and_increment_returns_three_bars(tmp_path, monkeypatch):
    """上游 2026-12-22 [P1]: 配置读写不得丢 instruments 数据集。

    走真实保存/重载链路 (save_config → YAML → load_config): 重载后 instruments
    仍在、源声称支持稳态增量, 增量轮按 count=3 取回 3 根。
    """
    monkeypatch.setattr(loader, "data_sources_dir", lambda: tmp_path)

    path = loader.save_config("tdxapi", _config_payload(with_instruments=True))
    reloaded = loader.load_config(path)

    assert "full_minute" in reloaded.datasets
    assert "instruments" in reloaded.datasets
    provider = GenericHTTPProvider(reloaded)
    provider._client = httpx.Client(transport=httpx.MockTransport(_increment_handler))
    assert provider.supports_intraday_latest() is True

    result = kline_sync.fetch_intraday_custom_latest(provider, "tdxapi", count=3)
    assert result is not None
    df, requests = result
    assert df.height == 3 and requests == 1
    assert df["symbol"].to_list() == ["600000.SH"] * 3


def test_saved_config_without_instruments_stays_on_repair_round(tmp_path, monkeypatch):
    """只配 full_minute 的旧源: 保存/重载后仍不声称增量, 调用方走修复轮。"""
    monkeypatch.setattr(loader, "data_sources_dir", lambda: tmp_path)

    path = loader.save_config("tdxapi", _config_payload(with_instruments=False))
    reloaded = loader.load_config(path)

    assert "full_minute" in reloaded.datasets
    assert "instruments" not in reloaded.datasets
    provider = GenericHTTPProvider(reloaded)
    provider._client = httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"data": []})),
    )
    assert provider.supports_intraday_latest() is False
    assert kline_sync.fetch_intraday_custom_latest(provider, "tdxapi", count=3) is None
