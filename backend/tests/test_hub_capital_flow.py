"""资金流按真实盘次增量拉取，日 K 显示当日最新累计值。"""
from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

import httpx
import polars as pl
import pytest

from app.custom import hub_capital_flow as flow
from app.extensions import BACKEND_EXTENSION_API_VERSION
from app.extensions.registry import BackendExtensionRegistrar, BackendExtensionRegistry
from app.services import chart_indicators, ext_pull
from app.services.ext_data import ExtConfig, ExtConfigStore, ExtField, PullConfig

DAY = date(2026, 12, 21)
SYMBOL = "000001.SZ"


@pytest.fixture
def source(tmp_path, monkeypatch):
    registry = BackendExtensionRegistry()
    registrar = BackendExtensionRegistrar(flow.EXTENSION_ID, api_version=BACKEND_EXTENSION_API_VERSION)
    flow.setup(registrar)
    registry.register(registrar)
    registry.freeze()
    config = ExtConfig(
        id="flow", label="资金流", mode="timeseries",
        fields=[ExtField("主力净流入", "float"), ExtField("日期"), ExtField("采集时间")],
        pull=PullConfig(
            url="", collector=flow.COLLECTOR_ID,
            collector_params={"base_url": "https://hub.example.test"},
            time_field="采集时间", granularity="intraday",
            field_map={"date": "日期", "net": "主力净流入"},
            schedule_minutes=5, schedule_trading_only=True,
        ),
    )
    ExtConfigStore(tmp_path).create(config)
    state = SimpleNamespace(extension_registry=registry)
    payload = {"date": "20261221", "slots": []}
    calls, latest, archive = [], {}, {}
    monkeypatch.setattr(flow, "cn_now", lambda: datetime.fromisoformat("2026-12-21T10:00:00+08:00"))

    async def request(pull, config_id, **kwargs):
        assert config_id == "flow"
        calls.append(kwargs)
        url = kwargs["url_override"]
        response = latest if url.endswith("/records") else archive if "/history/" in url else payload
        if not response:
            httpx.Response(404, request=httpx.Request("GET", url)).raise_for_status()
        return response

    monkeypatch.setattr(ext_pull, "_request_json", request)

    async def run():
        return await ext_pull.fetch_and_ingest(config, tmp_path, DAY, app_state=state)

    return SimpleNamespace(
        run=run, config=config, state=state, calls=calls, payload=payload, latest=latest, archive=archive,
        part=ext_pull._day_partition(tmp_path, config.id, DAY),
    )


def _slot(slot="09:30", net=30000):
    return {
        "date": "20261221", "slot": slot, "captured_at": f"2026-12-21T{slot}:40+08:00",
        "count": 1, "failed_batches": 0,
        "records": [{"date": DAY.isoformat(), "symbol": SYMBOL, "net": net}],
    }


async def test_collect_incremental_and_chart(source, tmp_path):
    source.payload["slots"] = [_slot()]
    assert (await source.run()).status == "success"
    assert source.calls[-1]["url_override"] == (
        "https://hub.example.test/api/v1/capital-flow/intraday/day/2026-12-21"
    )
    value = _chart_value(tmp_path)
    assert value() == [3.0]
    source.payload["slots"] = [_slot("09:35", -15000), _slot("09:40", 0)]
    assert (await source.run())[0] == 3
    assert source.calls[-1]["extra_params"] == {"since": "09:30"}
    assert value() == [0.0]
    rows = pl.read_parquet(source.part, hive_partitioning=False)
    assert rows["主力净流入"].to_list() == [30000, -15000, 0]
    assert rows["采集时间"][1] == "2026-12-21T09:35:40+08:00"
    before = source.part.stat().st_mtime_ns
    source.payload["slots"] = []
    assert (await source.run()).status == "skipped"
    assert source.calls[-1]["extra_params"] == {"since": "09:40"}
    assert source.part.stat().st_mtime_ns == before


def _chart_value(tmp_path):
    req = chart_indicators.EvaluateRequest.model_validate({
        "symbol": SYMBOL, "timeframe": "daily", "period_code": 5,
        "rows": [{"time": DAY.isoformat(), "close": 10}],
        "definitions": [{
            "id": "flow", "name": "净额",
            "external_fields": [{"alias": "FLOW", "config_id": "flow", "field": "主力净流入"}],
            "outputs": [{"key": "NET", "label": "净额", "formula": "FLOW/10000", "style": "histogram"}],
        }],
    })
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))

    def value():
        return chart_indicators.evaluate(req, repo)["results"][0]["outputs"][0]["values"]

    return value


@pytest.mark.parametrize("error", [
    "date", "slot_date", "row_date", "capture", "early", "empty", "missing_net", "count", "nan", "out_of_order",
])
async def test_rejects_bad_slot_without_touching_partition(source, error):
    source.payload["slots"] = [_slot()]
    await source.run()
    original = source.part.read_bytes()
    slot = _slot("09:35")
    source.payload["slots"] = [slot]
    if error == "date":
        source.payload["date"] = "20261215"
    elif error == "slot_date":
        slot["date"] = "20261215"
    elif error == "row_date":
        slot["records"][0]["date"] = "2026-12-15"
    elif error == "capture":
        slot["captured_at"] = "2026-12-15T09:36:09+08:00"
    elif error == "early":
        slot["captured_at"] = "2026-12-21T09:31:09+08:00"
    elif error == "count":
        slot["count"] = 2
    elif error == "nan":
        slot["records"][0]["net"] = float("nan")
    elif error == "out_of_order":
        source.payload["slots"].append(_slot("09:30"))
    elif error == "empty":
        slot["records"] = []
    else:
        del slot["records"][0]["net"]
    with pytest.raises(ValueError):
        await source.run()
    assert source.part.read_bytes() == original


async def test_old_pull_time_is_not_used_as_cursor_and_lunch_waits_for_morning_close(source, monkeypatch):
    source.part.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame([{
        "symbol": SYMBOL, "日期": "2026-12-15", "主力净流入": 123.0,
        "__pull_ts__": "2026-12-21T11:59:00+08:00",
    }]).write_parquet(source.part)
    noon = datetime.fromisoformat("2026-12-21T12:00:00+08:00")
    monkeypatch.setattr(flow, "cn_now", lambda: noon)
    source.payload["slots"] = [_slot("11:25")]
    assert (await source.run()).status == "success"
    assert source.calls[-1]["extra_params"] == {}
    source.payload["slots"] = [_slot("11:30")]
    assert (await source.run()).status == "success"
    assert source.calls[-1]["extra_params"] == {"since": "11:25"}
    assert (await source.run()).status == "skipped"
    assert len(source.calls) == 2
    monkeypatch.setattr(flow, "cn_now", lambda: noon.replace(hour=13))
    source.payload["slots"] = [_slot("13:00")]
    assert (await source.run()).status == "success"
    assert source.calls[-1]["extra_params"] == {"since": "11:30"}


@pytest.mark.parametrize("url", ["http://hub.example.test", "https://user@hub.example.test", "https://host/path"])
async def test_invalid_hub_origin_is_rejected_before_request(source, url):
    source.config.pull.collector_params["base_url"] = url
    with pytest.raises(ValueError, match="HTTPS"):
        await source.run()
    assert not source.calls


async def test_partial_slot_retries_before_later_successes_without_losing_data(source):
    source.payload["slots"] = [_slot(), dict(_slot("09:35"), failed_batches=1), _slot("09:40")]
    assert (await source.run()).status == "partial"
    assert pl.read_parquet(source.part, hive_partitioning=False).height == 3
    source.payload["slots"] = [_slot("09:35", 40000), _slot("09:40")]
    assert (await source.run()).status == "success"
    assert source.calls[-1]["extra_params"] == {"since": "09:30"}
    rows = pl.read_parquet(source.part, hive_partitioning=False)
    assert rows["主力净流入"].to_list() == [30000, 40000, 30000]
    source.payload["slots"] = []
    assert (await source.run()).status == "skipped"
    assert source.calls[-1]["extra_params"] == {"since": "09:40"}


async def test_close_does_not_hide_failed_final_slot(source, monkeypatch):
    monkeypatch.setattr(flow, "cn_now", lambda: datetime.fromisoformat("2026-12-21T15:15:00+08:00"))
    _publish(source)
    source.payload["slots"] = [dict(_slot("15:00"), failed_batches=1)]
    assert (await source.run()).status == "partial"
    source.payload["slots"] = [_slot("15:00", 50000)]
    assert (await source.run()).status == "success"
    assert source.calls[-1]["extra_params"] == {}
    rows = pl.read_parquet(source.part, hive_partitioning=False)
    assert rows["盘次"].to_list() == ["15:00", "收盘"]
    assert rows["主力净流入"].to_list() == [50000, -15000]
    assert (await source.run()).status == "skipped"


async def test_preview_partial_and_endpoint_failure(source, tmp_path, monkeypatch):
    source.payload["slots"] = [dict(_slot(), failed_batches=1)]
    preview = await ext_pull.run_collector(
        source.config, DAY, tmp_path, app_state=source.state, is_test=True,
    )
    assert preview.rows[0]["主力净流入"] == 30000
    assert source.calls[0]["extra_params"] == {"tail": "1"}
    assert not source.part.exists()
    assert (await source.run()).status == "partial"
    before = source.part.read_bytes()

    async def denied(*a, **kw):
        raise ValueError("HTTP 403")

    monkeypatch.setattr(ext_pull, "_request_json", denied)
    with pytest.raises(ValueError, match="403"):
        await source.run()
    assert source.part.read_bytes() == before

    async def no_data(*a, **kw):
        r = httpx.Response(404, request=httpx.Request("GET", "https://hub.example.test"))
        r.raise_for_status()

    monkeypatch.setattr(ext_pull, "_request_json", no_data)
    assert (await source.run()).status == "skipped"
    assert source.part.read_bytes() == before


def _publish(source, net=-15000, timestamp="2026-12-21T07:12:51+00:00"):
    row = _slot("15:00", net)["records"][0]
    source.latest.update(date=DAY.isoformat(), updated_at=timestamp, count=1, records=[row])
    source.archive.update(date="20261221", records=[row.copy()])


async def test_close_waits_for_publication_then_appends_once_and_refreshes_chart(source, tmp_path, monkeypatch):
    source.payload["slots"] = [_slot("15:00")]
    assert (await source.run()).status == "success"
    original = pl.read_parquet(source.part, hive_partitioning=False)
    value = _chart_value(tmp_path)
    assert value() == [3.0]
    source.payload["slots"] = []
    source.calls.clear()
    _publish(source)
    before = datetime.fromisoformat("2026-12-21T15:09:59+08:00")
    monkeypatch.setattr(flow, "cn_now", lambda: before)
    assert (await source.run()).status == "skipped"
    assert not any(c["url_override"].endswith("/records") for c in source.calls)

    monkeypatch.setattr(flow, "cn_now", lambda: before.replace(minute=14))
    source.latest["date"] = "2026-12-18"
    assert (await source.run()).status == "skipped"
    assert "收盘" in (await source.run()).message
    _publish(source, timestamp="2026-12-21T15:09:30+08:00")
    assert (await source.run()).status == "skipped"
    assert original.equals(pl.read_parquet(source.part, hive_partitioning=False))

    _publish(source)
    source.calls.clear()
    outcome = await source.run()
    assert outcome.status == "success" and "收盘" in outcome.message
    assert [c["url_override"].split("capital-flow/")[1] for c in source.calls] == [
        "records", "history/20261221",
    ]
    assert source.calls[0]["extra_params"] == {"limit": "1"}
    after = pl.read_parquet(source.part, hive_partitioning=False)
    assert after.head(1).equals(original)
    assert after["盘次"].to_list() == ["15:00", "收盘"]
    assert after["采集时间"][-1] == "2026-12-21T15:12:51+08:00"
    assert value() == [-1.5]
    mtime = source.part.stat().st_mtime_ns
    source.calls.clear()
    assert (await source.run()).status == "skipped"
    assert not source.calls and source.part.stat().st_mtime_ns == mtime


@pytest.mark.parametrize("problem", [
    "count", "date", "row_date", "sample", "duplicate", "empty", "missing_net", "nan",
    "invalid_symbol", "naive", "wrong_time_day", "same_time", "active_missing_net",
])
async def test_broken_archive_cannot_replace_live_data(source, monkeypatch, problem):
    slot = _slot("15:00")
    if problem == "same_time":
        slot["captured_at"] = "2026-12-21T15:12:51+08:00"
    source.payload["slots"] = [slot]
    await source.run()
    original = source.part.read_bytes()
    source.payload["slots"] = []
    monkeypatch.setattr(flow, "cn_now", lambda: datetime.fromisoformat("2026-12-21T15:16:00+08:00"))
    _publish(source)
    if problem == "count":
        source.latest["count"] = 2
    elif problem == "date":
        source.archive["date"] = "20261218"
    elif problem == "sample":
        source.latest["records"][0]["net"] = 1
    elif problem == "empty":
        source.archive["records"] = []
    elif problem == "naive":
        source.latest["updated_at"] = "2026-12-21T15:11:00"
    elif problem == "wrong_time_day":
        source.latest["updated_at"] = "2026-12-18T15:11:00+08:00"
    elif problem != "same_time":
        source.latest["count"] = 2
        second = {**source.archive["records"][0], "symbol": "688012.SH"}
        source.archive["records"].append(second)
        if problem == "row_date":
            second["date"] = "2026-12-18"
        elif problem == "duplicate":
            second["symbol"] = SYMBOL
        elif problem == "missing_net":
            del second["net"]
        elif problem == "nan":
            second["net"] = float("nan")
        elif problem == "active_missing_net":
            second.update(net=None, total_amount=10000)
        elif problem == "invalid_symbol":
            second["symbol"] = "  "
    with pytest.raises(ValueError):
        await source.run()
    assert source.part.read_bytes() == original


async def test_close_catches_up_missing_last_slot_and_preview_remains_intraday(source, tmp_path, monkeypatch):
    source.payload["slots"] = [_slot("14:55")]
    await source.run()
    monkeypatch.setattr(flow, "cn_now", lambda: datetime.fromisoformat("2026-12-21T15:22:00+08:00"))
    _publish(source, net=0)
    source.payload["slots"] = [_slot("15:00", -30000)]
    await source.run()
    assert source.calls[1]["extra_params"] == {"since": "14:55"}
    rows = pl.read_parquet(source.part, hive_partitioning=False)
    assert rows["盘次"].to_list() == ["14:55", "15:00", "收盘"]
    assert rows["主力净流入"].to_list() == [30000, -30000, 0]
    assert _chart_value(tmp_path)() == [0.0]
    preview = await ext_pull.run_collector(source.config, DAY, tmp_path, app_state=source.state, is_test=True)
    assert preview.rows[0]["盘次"] == "15:00"
    assert source.calls[-1]["extra_params"] == {"tail": "1"}


async def test_no_intraday_does_not_block_close_or_poison_cursor(source, monkeypatch):
    monkeypatch.setattr(flow, "cn_now", lambda: datetime.fromisoformat("2026-12-21T15:22:00+08:00"))
    _publish(source)
    source.payload.clear()
    assert (await source.run()).status == "success"
    source.payload.update(date="20261221", slots=[_slot("15:00")])
    source.calls.clear()
    assert (await source.run()).status == "success"
    assert len(source.calls) == 1 and source.calls[0]["extra_params"] == {}
    assert pl.read_parquet(source.part, hive_partitioning=False)["盘次"].to_list() == ["15:00", "收盘"]


async def test_unavailable_archive_retries_and_keeps_intraday(source, monkeypatch):
    monkeypatch.setattr(flow, "cn_now", lambda: datetime.fromisoformat("2026-12-21T15:25:00+08:00"))
    _publish(source)
    source.archive.clear()
    source.payload["slots"] = [_slot("15:00")]
    await source.run()
    original = source.part.read_bytes()
    assert (await source.run()).status == "skipped"
    assert original == source.part.read_bytes()
    _publish(source)
    assert (await source.run()).status == "success"
    assert pl.read_parquet(source.part, hive_partitioning=False)["盘次"].to_list() == ["15:00", "收盘"]


async def test_partition_keeps_both_sources_across_transient_errors(source, monkeypatch):
    monkeypatch.setattr(flow, "cn_now", lambda: datetime.fromisoformat("2026-12-21T15:17:00+08:00"))
    _publish(source)
    source.payload["slots"] = [_slot("15:00")]
    request = ext_pull._request_json

    async def broken_live(*args, **kwargs):
        if "/intraday/" in kwargs["url_override"]:
            raise httpx.ConnectError("connection failed")
        return await request(*args, **kwargs)

    monkeypatch.setattr(ext_pull, "_request_json", broken_live)
    assert (await source.run()).status == "partial"
    assert pl.read_parquet(source.part, hive_partitioning=False)["盘次"].to_list() == ["收盘"]
    monkeypatch.setattr(ext_pull, "_request_json", request)
    assert (await source.run()).status == "success"
    assert pl.read_parquet(source.part, hive_partitioning=False)["盘次"].to_list() == ["15:00", "收盘"]


async def test_archive_retries_after_partial_with_latest_intraday_preserved(source, monkeypatch):
    monkeypatch.setattr(flow, "cn_now", lambda: datetime.fromisoformat("2026-12-21T15:17:00+08:00"))
    _publish(source)
    source.payload["slots"] = [_slot("15:00")]
    source.latest["count"] = 20
    assert (await source.run()).status == "partial"
    assert pl.read_parquet(source.part, hive_partitioning=False)["盘次"].to_list() == ["15:00"]
    _publish(source)
    assert (await source.run()).status == "success"
    assert pl.read_parquet(source.part, hive_partitioning=False)["盘次"].to_list() == ["15:00", "收盘"]
