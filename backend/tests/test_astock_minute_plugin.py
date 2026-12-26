from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from zipfile import ZipFile

import httpx
import polars as pl
import pytest
from test_source_packages import cold_restart, isolated  # noqa: F401

from app.data_providers.base import ProviderRequestError
from app.data_providers.custom import loader, packages

PLUGIN_DIR = Path(__file__).resolve().parents[2] / "examples" / "astock-minute-plugin"


def _bundle() -> bytes:
    from io import BytesIO

    output = BytesIO()
    with ZipFile(output, "w") as archive:
        for path in sorted(PLUGIN_DIR.iterdir()):
            if path.is_file():
                archive.write(path, path.name)
    return output.getvalue()


@pytest.fixture
def plugin_modules(isolated):  # noqa: F811 — shared isolated workbench fixture
    data = _bundle()
    preview, _ = packages.inspect_archive(data)
    packages.install(data, preview["digest"], preview["revision"])
    manifest = preview["manifest"]
    return (
        packages.import_module(manifest, "provider"),
        packages.import_module(manifest, "client"),
    )


def _ms(client, value: str) -> int:
    return int(datetime.strptime(value, "%Y-%m-%d %H:%M").replace(tzinfo=client.BEIJING).timestamp() * 1000)


def _payload(client, symbol: str, bars: list[list], *, code=None, market=None, fields=None):
    expected_code, expected_market = client.ths_symbol(symbol)
    return {
        "status_code": 0,
        "data": {
            "quote_data": [{
                "code": expected_code if code is None else code,
                "market": expected_market if market is None else market,
                "data_fields": list(client.DATA_FIELDS if fields is None else fields),
                "value": bars,
            }],
        },
    }


def _provider(plugin_modules, handler, *, retries=0):
    provider_module, client_module = plugin_modules
    transport = httpx.MockTransport(handler)
    client = client_module.ThsMinuteClient(transport=transport, retries=retries, backoff_s=0)
    return provider_module.Provider(client=client, request_interval_s=0)


def test_manifest_declares_only_minute_and_survives_cold_reload(plugin_modules):
    provider_module, _ = plugin_modules
    assert provider_module.Provider.minute_history_days == 40
    assert loader.provider_has_dataset("astock_minute", "minute")
    assert not loader.provider_has_dataset("astock_minute", "full_minute")
    assert not loader.provider_has_dataset("astock_minute", "daily")
    cold_restart()
    assert loader.provider_has_dataset("astock_minute", "minute")
    assert not loader.provider_has_dataset("astock_minute", "full_minute")


@pytest.mark.parametrize(
    ("symbol", "expected"),
    [
        ("600519.SH", ("600519", "17")),
        ("000001.SZ", ("000001", "33")),
        ("920982.BJ", ("920982", "151")),
        ("510300.SH", ("510300", "20")),
        ("159915.SZ", ("159915", "36")),
        ("000001.SH", ("1A0001", "16")),
        ("000300.SH", ("1B0300", "16")),
        ("399006.SZ", ("399006", "32")),
    ],
)
def test_standard_symbol_mapping(plugin_modules, symbol, expected):
    _, client = plugin_modules
    assert client.ths_symbol(symbol) == expected


def test_raw_prices_units_clock_and_request_body(plugin_modules):
    _, client = plugin_modules
    requests = []
    bars = [
        [_ms(client, "2026-12-14 09:30"), 10, 10.2, 9.9, 10.1, 0, 0],
        [_ms(client, "2026-12-14 09:31"), 10.1, 10.3, 10, 10.2, 12345, 125889.5],
        [_ms(client, "2026-12-14 09:32"), 10.2, 10.4, 10.1, 10.3, 100, "--"],
    ]

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=_payload(client, "510300.SH", bars))

    provider = _provider(plugin_modules, handler)
    frame = provider.get_minute(
        ["510300.SH"],
        datetime(2026, 12, 14, 9, 30),
        datetime(2026, 12, 14, 9, 31),
        asset_type="etf",
    )

    assert len(requests) == 1
    body = requests[0]
    assert body["code_list"] == [{"codes": ["510300"], "market": "20"}]
    assert body["time_period"] == "min_1"
    assert body["adjust_type"] == "actual"
    assert body["begin_time"] == _ms(client, "2026-12-14 09:30")
    assert body["end_time"] == _ms(client, "2026-12-14 09:31")
    assert frame.columns == ["symbol", "datetime", "open", "high", "low", "close", "volume", "amount"]
    assert frame["symbol"].to_list() == ["510300.SH", "510300.SH"]
    assert frame["datetime"].to_list() == [datetime(2026, 12, 14, 9, 30), datetime(2026, 12, 14, 9, 31)]
    assert frame.schema["datetime"] == pl.Datetime("us")
    assert frame["open"].to_list() == [10.0, 10.1]
    assert frame["close"].to_list() == [10.1, 10.2]
    assert frame["volume"].to_list() == [0.0, 123.0]
    assert frame["amount"].to_list() == [0.0, 125889.5]
    provider.close()


def test_aware_window_is_beijing_and_rows_outside_window_are_dropped(plugin_modules):
    _, client = plugin_modules
    bars = [
        [_ms(client, f"2026-12-14 09:{minute}"), 1, 2, 1, 2, 100, 200]
        for minute in (30, 31, 32)
    ]
    provider = _provider(plugin_modules, lambda _: httpx.Response(200, json=_payload(client, "600519.SH", bars)))
    start = datetime(2026, 12, 14, 9, 31, tzinfo=client.BEIJING)
    frame = provider.get_minute(["600519.SH"], start, start)
    assert frame.height == 1
    assert frame["datetime"][0] == datetime(2026, 12, 14, 9, 31)
    assert frame["datetime"][0].tzinfo is None


def test_legal_empty_result_still_finishes_progress(plugin_modules):
    periods = []

    def handler(request):
        body = json.loads(request.content)
        periods.append(body["time_period"])
        return httpx.Response(200, json={"status_code": 0, "data": {"quote_data": []}})

    provider = _provider(plugin_modules, handler)
    progress = []
    frames = list(provider.iter_minute(
        ["600519.SH"], datetime(2026, 12, 13), datetime(2026, 12, 13, 15),
        on_chunk_done=lambda cur, total: progress.append((cur, total)),
    ))
    assert len(frames) == 1 and frames[0].is_empty()
    assert periods == ["min_1", "day_1"]
    assert progress == [(1, 1)]


def test_history_truncation_is_an_error_not_empty_data(plugin_modules):
    _, client = plugin_modules

    def handler(request):
        body = json.loads(request.content)
        if body["time_period"] == "min_1":
            bars = [[_ms(client, "2026-10-08 09:30"), 1, 2, 1, 2, 100, 200]]
        else:
            bars = [[_ms(client, "2026-09-30 00:00"), 1, 2, 1, 2, 100, 200]]
        return httpx.Response(200, json=_payload(client, "600519.SH", bars))

    provider = _provider(plugin_modules, handler)
    with pytest.raises(ProviderRequestError, match="未覆盖请求起点"):
        provider.get_minute(["600519.SH"], datetime(2026, 9, 30), datetime(2026, 10, 8, 15))


def test_http_failure_is_not_disguised_as_empty(plugin_modules):
    provider = _provider(plugin_modules, lambda _: httpx.Response(503, text="upstream unavailable"))
    with pytest.raises(ProviderRequestError, match="分钟请求失败"):
        provider.get_minute(["600519.SH"], datetime(2026, 12, 14), datetime(2026, 12, 14, 15))


@pytest.mark.parametrize("mode", ["code", "fields", "row", "time", "boolean", "series"])
def test_changed_response_schema_is_rejected(plugin_modules, mode):
    _, client = plugin_modules
    stamp = _ms(client, "2026-12-14 09:30")
    bar = [stamp, 1, 2, 1, 2, 100, 200]
    payload = _payload(client, "600519.SH", [bar])
    if mode == "code":
        payload["data"]["quote_data"][0]["code"] = "600000"
    elif mode == "fields":
        payload["data"]["quote_data"][0]["data_fields"] = list(reversed(client.DATA_FIELDS))
    elif mode == "row":
        payload["data"]["quote_data"][0]["value"] = [bar[:6]]
    elif mode == "time":
        payload["data"]["quote_data"][0]["value"] = [bar, bar]
    elif mode == "boolean":
        payload["data"]["quote_data"][0]["value"] = [[stamp, True, 2, 1, 2, 100, 200]]
    else:
        payload["data"]["quote_data"].append(payload["data"]["quote_data"][0])

    provider = _provider(plugin_modules, lambda _: httpx.Response(200, json=payload))
    with pytest.raises(ProviderRequestError):
        provider.get_minute(["600519.SH"], datetime(2026, 12, 14), datetime(2026, 12, 14, 15))


def test_stream_is_bounded_per_symbol_and_callback_cancellation_propagates(plugin_modules):
    _, client = plugin_modules

    def handler(request):
        body = json.loads(request.content)
        code = body["code_list"][0]["codes"][0]
        symbol = {"600519": "600519.SH", "000001": "000001.SZ"}[code]
        bar = [_ms(client, "2026-12-14 09:30"), 1, 2, 1, 2, 100, 200]
        return httpx.Response(200, json=_payload(client, symbol, [bar]))

    provider = _provider(plugin_modules, handler)
    progress = []
    frames = list(provider.iter_minute(
        ["600519.SH", "000001.SZ"], datetime(2026, 12, 14), datetime(2026, 12, 14, 15),
        on_chunk_done=lambda cur, total: progress.append((cur, total)),
    ))
    assert [frame.height for frame in frames] == [1, 1]
    assert [frame["symbol"][0] for frame in frames] == ["600519.SH", "000001.SZ"]
    assert progress == [(1, 2), (1, 2), (2, 2)]

    class Cancelled(BaseException):
        pass

    def cancel(cur, total):
        raise Cancelled(cur, total)

    with pytest.raises(Cancelled):
        list(provider.iter_minute(
            ["600519.SH"], datetime(2026, 12, 14), datetime(2026, 12, 14, 15),
            on_chunk_done=cancel,
        ))


def test_unsupported_frequency_and_bad_symbols_fail_before_request(plugin_modules):
    calls = []
    provider = _provider(plugin_modules, lambda request: calls.append(request))
    with pytest.raises(ProviderRequestError, match="只支持"):
        provider.get_minute(["600519.SH"], None, None, freq="5m")
    with pytest.raises(ProviderRequestError, match=r"格式|不支持"):
        provider.get_minute(["600519"], None, None)
    assert not calls


def test_settings_probe_is_bounded_and_close_releases_client(plugin_modules):
    provider_module, client_module = plugin_modules

    class StubClient:
        def __init__(self):
            self.calls = []
            self.closed = False

        def fetch_minute(self, symbol, start, end):
            self.calls.append((symbol, start, end))
            return [{
                "symbol": symbol,
                "datetime": datetime(2026, 12, 14, 9, 30),
                "open": 1.0,
                "high": 2.0,
                "low": 1.0,
                "close": 2.0,
                "volume": 1.0,
                "amount": 200.0,
            }]

        def close(self):
            self.closed = True

    stub = StubClient()
    provider = provider_module.Provider(client=stub, request_interval_s=0)
    result = provider.test_dataset("minute", ["600519.SH", "000001.SZ", "920982.BJ", "510300.SH"])
    assert result["rows"] == 3
    assert len(stub.calls) == 3
    assert result["preview"][0]["datetime"] == "2026-12-14T09:30:00"
    assert provider.test_dataset("daily")["error"]
    assert len(stub.calls) == 3
    provider.close()
    assert stub.closed

    # Ensure the real client also has an idempotent cleanup path after a mocked transport.
    real = client_module.ThsMinuteClient(transport=httpx.MockTransport(lambda _: httpx.Response(200)))
    real.close()
    real.close()


def test_depth_allows_holidays_without_trades(plugin_modules):
    _, client = plugin_modules

    def handler(request):
        body = json.loads(request.content)
        if body["time_period"] == "min_1":
            bars = [[_ms(client, "2026-10-08 09:30"), 1, 2, 1, 2, 100, 200]]
        else:
            assert body["end_time"] == _ms(client, "2026-10-08 00:00") - 1
            bars = []
        return httpx.Response(200, json=_payload(client, "600519.SH", bars) if bars else {
            "status_code": 0, "data": {"quote_data": []},
        })

    provider = _provider(plugin_modules, handler)
    frame = provider.get_minute(["600519.SH"], datetime(2026, 10, 1), datetime(2026, 10, 8, 15))
    assert frame.height == 1
    assert frame["datetime"][0] == datetime(2026, 10, 8, 9, 30)


def test_no_symbols_and_null_amount_have_stable_schema(plugin_modules):
    provider_module, client = plugin_modules
    provider = provider_module.Provider(client=object(), request_interval_s=0)
    empty = provider.get_minute([], None, None)
    assert empty.is_empty() and empty.columns == ["symbol", "datetime", "open", "high", "low", "close", "volume", "amount"]

    bar = [[_ms(client, "2026-12-14 09:30"), 1, 2, 1, 2, 100, None]]
    live = _provider(plugin_modules, lambda _: httpx.Response(200, json=_payload(client, "600519.SH", bar)))
    frame = live.get_minute(["600519.SH"], datetime(2026, 12, 14), datetime(2026, 12, 14, 15))
    assert frame["amount"].to_list() == [None]
    assert frame["datetime"].dtype == pl.Datetime("us")
    assert frame["datetime"][0] + timedelta() == datetime(2026, 12, 14, 9, 30)
