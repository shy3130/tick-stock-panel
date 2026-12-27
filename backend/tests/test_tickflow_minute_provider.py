"""TickFlow 历史分钟的请求分批/分段由数据源控制。"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from unittest.mock import Mock

import httpx
import polars as pl
import pytest
from tickflow.resources.klines import Klines

from app.data_providers import tickflow_provider as module
from app.data_providers.base import ProviderRequestError
from app.data_providers.capability_set import Cap, CapabilityLimits, CapabilitySet
from app.market_time import CN_TZ
from app.services import kline_sync
from app.tickflow import client as tickflow_client


@pytest.fixture(autouse=True)
def minute_clock(monkeypatch):
    monkeypatch.setattr(module, "cn_today", lambda: date(2026, 12, 15))
    pacer = Mock()
    monkeypatch.setattr(module, "_MINUTE_PACER", pacer)
    return pacer


class SDK:
    def __init__(self, fail_call=None):
        self.klines = self
        self.calls = []
        self.fail_call = fail_call

    def batch(self, symbols, **kwargs):
        self.calls.append((list(symbols), kwargs))
        if len(self.calls) == self.fail_call:
            raise TimeoutError("upstream failed")
        at = datetime(2026, 11, 6, 9, 31, tzinfo=CN_TZ)
        if kwargs.get("start_time"):
            first = datetime.fromtimestamp(kwargs["start_time"] / 1000, tz=CN_TZ)
            at = first.replace(hour=9, minute=31)
            if at < first:
                at += timedelta(days=1)
        return {symbol: {"timestamp": [int(at.timestamp() * 1000)], "open": [10.0],
                         "high": [10.2], "low": [9.9], "close": [10.1],
                         "volume": [123.0], "amount": [124230.0]} for symbol in symbols}


def provider(sdk, **kwargs):
    return module.TickFlowProvider(minute_client=sdk, minute_options=module.TickFlowMinuteOptions(**kwargs))


def test_expert_paces_each_real_sdk_request(minute_clock):
    transport = Mock()
    transport.get.return_value = {"data": {}}
    sdk = Mock(klines=Klines(transport))
    source = provider(sdk, batch_size=200, rpm=48)
    assert source.get_minute([str(i) for i in range(401)], None, None).is_empty()
    requests = transport.get.call_args_list
    assert [len(call.kwargs["params"]["symbols"].split(",")) for call in requests] == [200, 200, 1]
    assert [call.args[:2] for call in minute_clock.wait.call_args_list] == [("history", 48)] * len(requests)


def test_retry_is_paced_and_rate_limit_stops_remaining_batches(monkeypatch, minute_clock):
    monkeypatch.setattr(tickflow_client, "_single_attempt_client", None)
    monkeypatch.setattr(tickflow_client, "_should_use_free_server", lambda: False)
    monkeypatch.setattr(tickflow_client, "_base_url", lambda: "https://example.invalid")
    monkeypatch.setattr(tickflow_client.secrets_store, "get_tickflow_key", lambda: "test-key")
    monkeypatch.setattr(module, "time", Mock())
    send = Mock(side_effect=[httpx.Response(503, json={}), httpx.Response(429, json={})])
    monkeypatch.setattr(httpx.Client, "request", send)
    with pytest.raises(ProviderRequestError, match="限流"):
        provider(None, batch_size=1, rpm=24).get_minute(["a", "b"], None, None)
    assert send.call_count == minute_clock.wait.call_count == 2
    assert [call.kwargs["params"]["symbols"] for call in send.call_args_list] == ["a", "a"]
    module.time.sleep.assert_called_once_with(1)


def test_minute_history_clips_before_segmenting():
    sdk = SDK()
    end = datetime(2026, 12, 15, 15, tzinfo=CN_TZ)
    source = provider(sdk)
    source.get_minute(["a"], end - timedelta(days=521), end)
    assert sdk.calls[0][1]["start_time"] == int(datetime(2025, 12, 16, tzinfo=CN_TZ).timestamp() * 1000)
    assert sdk.calls[-1][1]["end_time"] == int(end.timestamp() * 1000)
    assert len(sdk.calls) == 14


def test_minute_history_rejects_expired_window_and_keeps_first_day():
    sdk = SDK()
    source = provider(sdk)
    first = datetime(2025, 12, 16, 9, 25)
    expired = first - timedelta(days=1)
    assert source.get_minute(["a"], expired, expired.replace(hour=15)).is_empty()
    assert not sdk.calls
    assert source.get_minute(["a"], first, first.replace(hour=15)).height == 1
    assert len(sdk.calls) == 1


def test_single_and_batch_share_history_limits(monkeypatch, minute_clock):
    sdk = SDK()
    monkeypatch.setattr(module, "get_minute_client", lambda: sdk)
    monkeypatch.setattr(kline_sync, "_try_custom_minute", lambda *a, **kw: (None, True))
    caps = CapabilitySet({
        Cap.KLINE_MINUTE_BY_SYMBOL: CapabilityLimits(rpm=120, batch=1),
        Cap.KLINE_MINUTE_BATCH: CapabilityLimits(rpm=60, batch=200),
    })
    fetch = kline_sync._fetch_minute_single
    assert fetch("a", date(2025, 12, 15), "stock", capset=caps, raw_basis=True).is_empty()
    assert not sdk.calls
    assert fetch("a", date(2025, 12, 16), "stock", capset=caps, raw_basis=True).height == 1
    assert sdk.calls[0][1]["adjust"] == "none"
    kline_sync.sync_minute_batch(["a", "b"], batch_size=200, rpm=48)
    assert [call.args[:2] for call in minute_clock.wait.call_args_list] == [("history", 48)] * 2


def test_tickflow_owns_request_batches_and_emits_bounded_frames():
    sdk = SDK()
    source = provider(sdk, batch_size=200, raw_basis=True)
    symbols = [str(i) for i in range(400)]
    iterator = source.iter_minute(symbols, datetime(2026, 11, 6), datetime(2026, 11, 6, 15))
    assert not sdk.calls
    first = next(iterator)
    assert first.height == 200 and len(sdk.calls) == 1
    rest = list(iterator)
    assert [len(call[0]) for call in sdk.calls] == [200, 200]
    df = pl.concat([first, *rest])
    assert df.height == 400
    assert df["datetime"][0] == datetime(2026, 11, 6, 9, 31)
    assert df["volume"][0] == 123.0 and df["amount"][0] == 124230.0
    assert all(call[1]["adjust"] == "none" for call in sdk.calls)


def test_tickflow_preserves_legacy_adjustment_and_time_segmentation():
    sdk = SDK()
    source = provider(sdk, batch_size=1, segment_trading_days=5, raw_basis=False)
    frames = list(source.iter_minute(["a"], datetime(2026, 10, 1), datetime(2026, 11, 6)))
    assert len(frames) == len(sdk.calls) > 1
    for _, kwargs in sdk.calls:
        assert kwargs["adjust"] == "forward" and kwargs["count"] == 10000
        assert kwargs["end_time"] - kwargs["start_time"] <= 7 * 86400000
    for (_, a), (_, b) in zip(sdk.calls, sdk.calls[1:], strict=False):
        assert a["end_time"] == b["start_time"]


def test_tickflow_failure_keeps_yielded_frames_and_marks_incomplete():
    sdk = SDK(fail_call=2)
    progress = []
    iterator = provider(sdk, batch_size=1).iter_minute(
        ["a", "b"], datetime(2026, 11, 6), datetime(2026, 11, 6, 15),
        on_chunk_done=lambda *args: progress.append(args),
    )
    assert next(iterator)["symbol"].to_list() == ["a"]
    with pytest.raises(ProviderRequestError, match="未完成"):
        list(iterator)
    assert progress[-1] == (2, 2)


def test_tickflow_progress_cancellation_stops_new_requests():
    sdk = SDK()

    def cancel(*_):
        raise RuntimeError("cancel")

    stream = provider(sdk, batch_size=1).iter_minute(["a", "b"], None, None, on_chunk_done=cancel)
    next(stream)
    with pytest.raises(RuntimeError, match="cancel"):
        next(stream)
    assert len(sdk.calls) == 1


def test_tickflow_collecting_api_reuses_stream(monkeypatch):
    source = provider(SDK())
    calls = []
    def stream(symbols, *args, **kwargs):
        calls.append(symbols)
        yield pl.DataFrame({"symbol": symbols})
    monkeypatch.setattr(source, "iter_minute", stream)
    assert source.get_minute(["a"], None, None)["symbol"].to_list() == ["a"]
    assert calls == [["a"]]
