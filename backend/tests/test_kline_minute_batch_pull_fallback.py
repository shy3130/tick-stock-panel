"""minute-batch 补拉落空兜底: 本地已有部分K + 本轮补拉失败/为空时回退返回本地行。

2026-10-23 实测事故: 上游断网 40 分钟, 全量分钟服务停写, 所有标的尾部落后,
实时补拉全空 → 未修复代码把这些标的整只从结果丢弃, 前端分时列全部退化为
只剩竞价栏。修复后: 回退返回本地已落盘的行 (图冻结在最后落盘时刻), 并以
truncated 字段标记残缺 symbol, 供前端提示。
"""
import datetime as _dt
import json
from types import SimpleNamespace

import polars as pl
import pytest

from app.tickflow.capabilities import Cap, CapabilitySet
from app.tickflow.repository import DataStore, KlineRepository

_BJ_DATE = _dt.date(2026, 10, 23)  # 周五交易日, 钉死不随跑测试当天漂移
_BJ_NOW = _dt.datetime(2026, 10, 23, 11, 0)  # 盘中 11:00 → expected=90 根
_SYM = "600000.SH"
_COLS = ["symbol", "datetime", "open", "high", "low", "close", "volume", "amount"]


def _bars(symbol: str, start_hm: _dt.datetime, n: int) -> pl.DataFrame:
    """n 根连续 1 分钟 bar (datetime 为 Datetime 类型, 供 sort/diff 用)。"""
    ts = pl.datetime_range(start_hm, start_hm + _dt.timedelta(minutes=n - 1), "1m", eager=True)
    return pl.DataFrame({
        "symbol": pl.Series([symbol] * n, dtype=pl.String),
        "datetime": ts,
        "open": [10.0] * n, "high": [10.1] * n, "low": [9.9] * n, "close": [10.0] * n,
        "volume": [100.0] * n, "amount": [1000.0] * n,
    })


@pytest.fixture()
def repo(tmp_path):
    return KlineRepository(DataStore(tmp_path))


def _fake_req(repo):
    capset = CapabilitySet()
    capset.grant(Cap.KLINE_MINUTE_BATCH)
    state = type("S", (), {"repo": repo, "capabilities": capset})()
    return type("R", (), {"app": type("A", (), {"state": state})()})()


def _pin_clock(repo, monkeypatch, local_df_by_symbol: dict[str, pl.DataFrame], pull_df: pl.DataFrame, calls: list):
    """钉死北京时钟 + 本地分区 + 补拉结果。pull_df 为空帧即模拟补拉失败/断网。"""
    from app.api import kline as kline_api

    monkeypatch.setattr(kline_api, "cn_today", lambda: _BJ_DATE)
    monkeypatch.setattr(kline_api, "cn_now", lambda: _BJ_NOW)
    monkeypatch.setattr(kline_api.trading_day, "is_trading_day", lambda: True)

    def fake_get_minute_batch(symbols, d, asset_type="stock"):
        frames = [local_df_by_symbol[s] for s in symbols if s in local_df_by_symbol]
        return pl.concat(frames) if frames else pl.DataFrame()

    def fake_sync(symbols, *args, **kwargs):
        calls.append(list(symbols))
        return pull_df

    monkeypatch.setattr(repo, "get_etf_symbol_set", lambda: set())
    monkeypatch.setattr(repo, "get_minute_batch", fake_get_minute_batch)
    monkeypatch.setattr(kline_api.kline_sync, "sync_minute_batch", fake_sync)


def _custom_backfill(repo, monkeypatch, symbol, table, fields, payload):
    from app.api import kline
    from app.data_providers.custom.config import CustomSourceConfig, DatasetConfig
    from app.data_providers.custom.provider import GenericHTTPProvider

    sync = kline.kline_sync
    monkeypatch.setattr(kline, "cn_today", lambda: _BJ_DATE)
    monkeypatch.setattr(kline, "cn_now", lambda: _BJ_NOW)
    monkeypatch.setattr(kline.trading_day, "is_trading_day", lambda: True)
    monkeypatch.setattr(repo, "get_etf_symbol_set", lambda: {"510300.SH"})
    old = _bars(symbol, _BJ_NOW.replace(hour=9, minute=30), 2)
    minute_dir = repo.store.data_dir / table
    sync._write_minute_partition(old, minute_dir)
    part = minute_dir / f"date={_BJ_DATE}" / "part.parquet"

    provider = GenericHTTPProvider(CustomSourceConfig(
        name="fixture", display_name="Fixture",
        datasets={"minute": DatasetConfig(url="https://example.invalid", field_map=fields)},
    ))
    monkeypatch.setattr(provider, "_request_rows", lambda *args, **kwargs: [record.copy() for record in payload])
    monkeypatch.setattr(provider._minute_pacer, "wait", lambda *args: None)
    monkeypatch.setattr(sync, "_selected_minute_provider_name", lambda: "fixture")
    monkeypatch.setattr(sync, "_resolve_minute_provider", lambda _: (provider, False, None))

    request = _fake_req(repo)
    events = []
    request.app.state.quote_service = SimpleNamespace(notify_data_updated=events.append)
    body = {"symbols": [symbol], "date": str(_BJ_DATE)}
    return provider, request, body, events, old, part


@pytest.mark.parametrize(("asset", "symbol", "table"), [
    ("stock", "000001.SZ", "kline_minute"),
    ("etf", "510300.SH", "kline_etf_minute"),
])
@pytest.mark.parametrize("missing_field", ["volume", "open", None], ids=["no-volume", "no-open", "alias"])
def test_custom_backfill_rejects_incomplete_or_boolean_ohlcv(repo, monkeypatch, asset, symbol, table, missing_field):
    from app.api import kline
    from app.services import shared_work

    sync = kline.kline_sync
    cache_clock = 0.0
    monkeypatch.setattr(shared_work, "time", SimpleNamespace(
        monotonic=lambda: cache_clock, perf_counter=lambda: cache_clock,
    ))

    def row(minute, close, volume):
        return dict(symbol=symbol, datetime=f"{_BJ_DATE} 09:{minute}:00",
                    open=10.0, high=11.0, low=9.0, close=close, volume=volume)

    fields = {field: field for field in _COLS}
    invalid_volume = 100.0 if missing_field else True
    payload = [row(31, 10.9, invalid_volume), row(32, 10.0, 0.0)]
    if missing_field:
        for record in payload:
            del record[missing_field]
    else:
        fields["vol"] = fields.pop("volume")
    provider, request, body, events, old, part = _custom_backfill(repo, monkeypatch, symbol, table, fields, payload)
    try:
        single = sync.fetch_minute_single(symbol, _BJ_DATE, asset, capset=request.app.state.capabilities)
        result = json.loads(kline.get_minute_batch(request, body).body)
        stored = pl.read_parquet(part).sort("datetime")
        assert stored.head(2).equals(old)
        assert result["data"][symbol][1]["close"] == 10.0
        assert result["data"][symbol][1]["volume"] == 100.0
        if missing_field:
            assert single.is_empty()
            assert stored.height == len(result["data"][symbol]) == 2
            assert events == []
        else:
            assert single.height == 1 and single["volume"][0] == 0.0
            assert "amount" not in single.columns
            assert stored.height == len(result["data"][symbol]) == 3
            assert stored["volume"][-1] == 0.0
            assert events == ["minute"]

        payload[:] = [row(32, 10.4, 0.0), row(33, 10.5, 100.0)]
        if not missing_field:
            for record in payload:
                record["vol"] = record.pop("volume")
        # An empty pull has a short cooldown even when the partition has not changed.
        cache_clock += 3.0
        result = json.loads(kline.get_minute_batch(request, body).body)
        stored = pl.read_parquet(part).sort("datetime")
        assert stored.head(2).equals(old)
        assert stored["close"].to_list() == [bar["close"] for bar in result["data"][symbol]] == [
            10.0, 10.0, 10.4, 10.5,
        ]
        assert stored["volume"].to_list() == [100.0, 100.0, 0.0, 100.0]
        assert events == ["minute"] * (1 if missing_field else 2)
    finally:
        provider.close()


@pytest.mark.parametrize(("asset", "symbol", "table"), [
    ("stock", "000001.SZ", "kline_minute"),
    ("etf", "510300.SH", "kline_etf_minute"),
])
@pytest.mark.parametrize(("field", "value"), [
    ("volume", -1.0), ("close", -1.0), ("amount", -1.0), ("high", 8.0),
])
def test_custom_backfill_validates_prices_and_volume(repo, monkeypatch, asset, symbol, table, field, value):
    from app.api import kline

    bar = dict(symbol=symbol, datetime=f"{_BJ_DATE} 09:31:00", open=10.0, high=11.0, low=9.0,
               close=10.9, volume=101.0, amount=1000.0)
    zero = dict(bar, datetime=f"{_BJ_DATE} 09:32:00", close=10.0, volume=0.0, amount=0.0)
    payload = [bar | {field: value}, zero]
    provider, request, body, events, old, part = _custom_backfill(
        repo, monkeypatch, symbol, table, {key: key for key in _COLS}, payload,
    )
    try:
        single = kline.kline_sync.fetch_minute_single(symbol, _BJ_DATE, asset, capset=request.app.state.capabilities)
        batch = json.loads(kline.get_minute_batch(request, body).body)["data"][symbol]
        stored = pl.read_parquet(part).sort("datetime")
    finally:
        provider.close()

    def rows(frame):
        return frame.select(_COLS).with_columns(pl.col("datetime").dt.strftime("%Y-%m-%d %H:%M:%S")).to_dicts()

    live = [dict(bar, amount=None), zero] if field == "amount" else [zero]
    expected = rows(old.head(1)) + live if field == "amount" else rows(old) + live
    assert rows(single) == live
    assert rows(stored) == expected
    assert batch == [dict(row, datetime=row["datetime"].replace(" ", "T")) for row in expected]
    assert events == ["minute"]


def test_pull_failure_falls_back_to_local_rows(repo, monkeypatch):
    """本地 30 根 (尾部落后) + 补拉为空 → 回退返回本地行并标记 truncated。"""
    from app.api import kline as kline_api

    calls: list = []
    _pin_clock(repo, monkeypatch, {_SYM: _bars(_SYM, _dt.datetime(2026, 10, 23, 9, 30), 30)},
               pl.DataFrame(), calls)

    out = json.loads(kline_api.get_minute_batch(_fake_req(repo), {"symbols": [_SYM]}).body)
    rows = out["data"].get(_SYM)
    assert rows, "补拉失败时本地已有K必须回退返回, 不得整只消失"
    assert len(rows) == 30
    assert rows[-1]["datetime"] == _dt.datetime(2026, 10, 23, 9, 59).isoformat()
    assert out.get("truncated") == [_SYM], "残缺快照必须带 truncated 标记"


def test_pull_success_merges_without_truncated(repo, monkeypatch):
    """补拉成功 → 本地+拉取 upsert 合并, 无 truncated 标记 (正常路径不变)。"""
    from app.api import kline as kline_api

    calls: list = []
    _pin_clock(repo, monkeypatch, {_SYM: _bars(_SYM, _dt.datetime(2026, 10, 23, 9, 30), 30)},
               _bars(_SYM, _dt.datetime(2026, 10, 23, 10, 0), 30), calls)

    out = json.loads(kline_api.get_minute_batch(_fake_req(repo), {"symbols": [_SYM]}).body)
    rows = out["data"][_SYM]
    assert len(rows) == 60
    assert rows[0]["datetime"] == _dt.datetime(2026, 10, 23, 9, 30).isoformat()
    assert rows[-1]["datetime"] == _dt.datetime(2026, 10, 23, 10, 29).isoformat()
    assert "truncated" not in out


def test_pull_merges_legacy_column_order_and_overwrites_the_live_bar(repo, monkeypatch):
    from app.api import kline as kline_api

    local = _bars(_SYM, _dt.datetime(2026, 10, 23, 9, 30), 30)
    live = _bars(_SYM, _dt.datetime(2026, 10, 23, 9, 59), 3).with_columns(
        pl.lit(10.5).alias("high"),
        pl.lit(10.5).alias("close"),
    ).select("symbol", "open", "high", "low", "close", "volume", "amount", "datetime")
    calls = []
    _pin_clock(repo, monkeypatch, {_SYM: local}, live, calls)

    out = json.loads(kline_api.get_minute_batch(_fake_req(repo), {"symbols": [_SYM]}).body)
    rows = out["data"][_SYM]
    assert len(rows) == 32
    assert rows[29]["close"] == 10.5
    assert rows[-1]["datetime"] == "2026-10-23T10:01:00"
    assert "truncated" not in out


def test_fresh_local_skips_pull_and_truncated(repo, monkeypatch):
    """本地已够新鲜 (90 根 ≥ expected-2) → 不补拉、直接本地, 不进兜底。"""
    from app.api import kline as kline_api

    calls: list = []
    _pin_clock(repo, monkeypatch, {_SYM: _bars(_SYM, _dt.datetime(2026, 10, 23, 9, 30), 90)},
               pl.DataFrame(), calls)

    out = json.loads(kline_api.get_minute_batch(_fake_req(repo), {"symbols": [_SYM]}).body)
    assert len(out["data"][_SYM]) == 90
    assert calls == [], "新鲜路径不应触发补拉"
    assert "truncated" not in out


def test_no_local_rows_stays_absent(repo, monkeypatch):
    """无本地行 + 补拉为空 → 结果中不出现 (无可回退, 不虚构数据)。"""
    from app.api import kline as kline_api

    calls: list = []
    _pin_clock(repo, monkeypatch, {}, pl.DataFrame(), calls)

    out = json.loads(kline_api.get_minute_batch(_fake_req(repo), {"symbols": [_SYM]}).body)
    assert _SYM not in out["data"]
    assert "truncated" not in out


def test_since_filter_drops_symbol_and_truncated_marker(repo, monkeypatch):
    """since 晚于本地最后一根 → 增量语义下该标的无新行, 不回传也不标记 truncated。"""
    from app.api import kline as kline_api

    calls: list = []
    _pin_clock(repo, monkeypatch, {_SYM: _bars(_SYM, _dt.datetime(2026, 10, 23, 9, 30), 30)},
               pl.DataFrame(), calls)

    out = json.loads(kline_api.get_minute_batch(
        _fake_req(repo), {"symbols": [_SYM], "since": "2026-10-23T10:50:00"},
    ).body)
    assert _SYM not in out["data"]
    assert "truncated" not in out, "标记必须与 data 键一致, 不回传的标的不得标记"


def test_pull_provider_request_error_falls_back_to_local_rows(repo, monkeypatch):
    """补拉抛出 ProviderRequestError (如上游断连) → 不得 502, 回退返回本地快照并标 truncated。"""
    from app.api import kline as kline_api
    from app.data_providers.base import ProviderRequestError

    calls: list = []
    _pin_clock(repo, monkeypatch, {_SYM: _bars(_SYM, _dt.datetime(2026, 10, 23, 9, 30), 30)},
               pl.DataFrame(), calls)

    def boom(symbols, *args, **kwargs):
        calls.append(list(symbols))
        raise ProviderRequestError("TickFlow 分钟同步未完成: 1/1 批请求失败, 已保存的数据保留")

    monkeypatch.setattr(kline_api.kline_sync, "sync_minute_batch", boom)

    out = json.loads(kline_api.get_minute_batch(_fake_req(repo), {"symbols": [_SYM]}).body)
    assert calls == [[_SYM]]
    assert len(out["data"][_SYM]) == 30
    assert out.get("truncated") == [_SYM]


@pytest.mark.parametrize("healthy", [True, False])
def test_full_minute_only_reads_local_without_batch_pull(repo, monkeypatch, healthy):
    """只有全量分钟 (intraday.universe)、无 kline.minute.batch 时:
    无论全量分钟服务当前是否健康 (含午休/盘后/短暂断连), 均放行本地读且不越权调 sync_minute_batch。
    """
    from app.api import kline as kline_api

    calls: list = []
    _pin_clock(repo, monkeypatch, {_SYM: _bars(_SYM, _dt.datetime(2026, 10, 23, 9, 30), 30)},
               pl.DataFrame(), calls)

    capset = CapabilitySet()
    capset.grant(Cap.INTRADAY_UNIVERSE)
    svc = type("Svc", (), {"is_healthy": lambda self: healthy})()
    state = type("S", (), {"repo": repo, "capabilities": capset, "minute_refresh": svc})()
    req = type("R", (), {"app": type("A", (), {"state": state})(), "headers": {}})()

    out = json.loads(kline_api.get_minute_batch(req, {"symbols": [_SYM]}).body)
    assert calls == [], "无 kline.minute.batch 权限时不得发起实时批量补拉"
    assert len(out["data"][_SYM]) == 30
    assert out.get("truncated") == [_SYM]


@pytest.mark.parametrize("raise_err", [False, True])
def test_single_minute_intraday_falls_back_to_local_partial_when_live_unavailable(
    repo, monkeypatch, raise_err,
):
    """个股 /minute 当日盘中: 本地已有全量分钟落盘行, 单股补拉为空(无分钟权限)或抛 ProviderRequestError 时,
    回退返回 local_partial 而非清空为 source=none。
    """
    from app.api import kline as kline_api
    from app.data_providers.base import ProviderRequestError

    monkeypatch.setattr(kline_api, "cn_today", lambda: _BJ_DATE)
    monkeypatch.setattr(kline_api, "cn_now", lambda: _BJ_NOW)
    monkeypatch.setattr(kline_api, "in_continuous_session", lambda: True)
    monkeypatch.setattr(kline_api.trading_day, "is_trading_day", lambda: True)
    monkeypatch.setattr(repo, "resolve_asset_type", lambda _s: "stock")
    monkeypatch.setattr(repo, "get_minute", lambda _s, _d, asset_type="stock": _bars(_SYM, _dt.datetime(2026, 10, 23, 9, 30), 30).drop("symbol"))

    def fake_single(*args, **kwargs):
        if raise_err:
            raise ProviderRequestError("TickFlow 分钟同步未完成: 1/1 批请求失败, 已保存的数据保留")
        return pl.DataFrame()

    monkeypatch.setattr(kline_api.kline_sync, "fetch_minute_single", fake_single)

    capset = CapabilitySet()
    capset.grant(Cap.INTRADAY_UNIVERSE)
    state = type("S", (), {"repo": repo, "capabilities": capset})()
    req = type("R", (), {"app": type("A", (), {"state": state})(), "headers": {}})()

    out = kline_api.get_minute(req, symbol=_SYM, trade_date=_BJ_DATE, live=True)
    assert out["source"] == "local_partial"
    assert len(out["rows"]) == 30
    assert out["actual"] == 30
    assert out["expected"] == 90
