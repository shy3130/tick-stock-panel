"""五档盘口字段映射与落盘精度 (#602 复核阻断项)。

背景:
- depth5 特化构造绕过了 field_map, 源用 code 命名时取不到 symbol, 整只股票盘口丢失
- 落盘用 int(x or 0): 缺失量写成 0、小数挂单量 125.5 被截成 125
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import polars as pl
import pytest
from tivelo_data.http.config import CustomSourceConfig, DatasetConfig

from app.data_providers.custom.provider import GenericHTTPProvider
from app.market_time import CN_TZ
from app.services.depth_service import DepthService


def _config(field_map: dict[str, str], transforms: dict[str, str] | None = None) -> CustomSourceConfig:
    return CustomSourceConfig(
        name="tdxapi",
        display_name="自建行情",
        datasets={
            "depth5": DatasetConfig(
                url="https://quote.example/api/depth",
                response_path="data",
                batch=100,
                rpm=6000,
                field_map=field_map,
                transforms=dict(transforms or {}),
            ),
        },
    )


def _book(code: str, ask_vol: float, bid_vol: float) -> dict:
    return {
        "code": code,
        "asks": [[10.01, ask_vol]],
        "bids": [[9.99, bid_vol]],
        "timestamp": 1764820800000,
    }


def _provider(
    field_map: dict[str, str],
    payload: list[dict],
    transforms: dict[str, str] | None = None,
) -> GenericHTTPProvider:
    provider = GenericHTTPProvider(_config(field_map, transforms))
    provider._client = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"data": payload}))
    )
    return provider


# ---------- 字段映射 ----------

def test_depth_alias_code_maps_to_symbol():
    """源用 code 命名: 映射后每只都要有盘口, 不能整只丢掉。"""
    provider = _provider({"code": "symbol"}, [_book("600000.SH", 100, 200), _book("000001.SZ", 300, 400)])
    books = provider.get_depth_batch(["600000.SH", "000001.SZ"])

    assert set(books) == {"600000.SH", "000001.SZ"}
    assert books["600000.SH"]["ask_volumes"] == [100.0]
    assert books["000001.SZ"]["bid_volumes"] == [400.0]


def test_depth_standard_symbol_field_still_works():
    """源本身就用标准字段名: 无需 field_map。"""
    payload = [{"symbol": "600000.SH", "asks": [[10.01, 100]], "bids": [[9.99, 200]],
                "timestamp": 1764820800000}]
    provider = _provider({}, payload)
    books = provider.get_depth_batch(["600000.SH"])
    assert books["600000.SH"]["ask_volumes"] == [100.0]


def test_depth_keeps_fractional_volume():
    """小数挂单量不能被截断。"""
    provider = _provider({"code": "symbol"}, [_book("600000.SH", 125.5, 88.25)])
    books = provider.get_depth_batch(["600000.SH"])
    assert books["600000.SH"]["ask_volumes"] == [125.5]
    assert books["600000.SH"]["bid_volumes"] == [88.25]


# ---------- 落盘精度 ----------

def _service(tmp_path: Path) -> DepthService:
    service = DepthService()
    service._repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    return service


def _persisted(tmp_path: Path, day=None) -> dict[str, dict]:
    path = tmp_path / "depth5" / f"date={day or _today()}" / "part.parquet"
    df = pl.read_parquet(path)
    return {r["symbol"]: r for r in df.to_dicts()}


def _today():
    from app.market_time import cn_today

    return cn_today().isoformat()


def test_persist_distinguishes_missing_from_zero(tmp_path):
    service = _service(tmp_path)
    service._sealed_cache = {
        "600000.SH": {"ask1_vol": 0, "bid1_vol": None, "sealed_up": True, "sealed_down": None,
                      "status": "limit_up", "fetched_ts": 1.0},
    }
    service._persist(_cn_today())

    row = _persisted(tmp_path)["600000.SH"]
    assert row["ask1_vol"] == 0.0      # 真实零值保留
    assert row["bid1_vol"] is None     # 缺失不写成 0
    assert row["sealed_up"] is True


def test_persist_keeps_fractional_volume(tmp_path):
    service = _service(tmp_path)
    service._sealed_cache = {
        "600000.SH": {"ask1_vol": 125.5, "bid1_vol": 88.25, "sealed_up": False,
                      "sealed_down": False, "status": "limit_up", "fetched_ts": 1.0},
    }
    service._persist(_cn_today())

    row = _persisted(tmp_path)["600000.SH"]
    assert row["ask1_vol"] == 125.5
    assert row["bid1_vol"] == 88.25


def _cn_today():
    from app.market_time import cn_today

    return cn_today()


def _cn_today():
    from app.market_time import cn_today

    return cn_today()


# ---------- 缺失/非法档位 (评审 2026-12-22 P2) ----------

def test_null_ask_volume_keeps_level_and_whole_batch():
    """评审原样本: 一只股票卖一量为 null, 不得整批丢失, 也不得把卖二顶到卖一。"""
    payload = [
        {"code": "600000.SH", "asks": [[10.01, None]], "bids": [[9.98, 300]],
         "timestamp": 1764820800000},
        {"code": "000001.SZ", "asks": [[10.01, 100]], "bids": [[9.99, 200]],
         "timestamp": 1764820800000},
    ]
    provider = _provider({"code": "symbol", "asks": "asks", "bids": "bids",
                          "timestamp": "timestamp"}, payload)
    books = provider.get_depth_batch(["600000.SH", "000001.SZ"])

    assert set(books) == {"600000.SH", "000001.SZ"}
    assert books["600000.SH"]["asks"] == [[10.01, None]]
    assert books["600000.SH"]["ask_volumes"] == [None]   # 量未知, 不写成 0
    assert books["600000.SH"]["bid_volumes"] == [300.0]
    assert books["000001.SZ"]["ask_volumes"] == [100.0]  # 同批正常股不受影响


def test_missing_price_keeps_placeholder_and_level_order():
    """价缺失保留该档位占位: 卖二不得顶到卖一, 真实 0 也不丢档。"""
    payload = [{
        "code": "600000.SH", "asks": [[None, 300], [10.02, 400]],
        "bids": [[9.98, 0], [9.97, 250]], "timestamp": 1764820800000,
    }]
    provider = _provider({"code": "symbol"}, payload)
    asks = provider.get_depth_batch(["600000.SH"])["600000.SH"]

    assert asks["asks"] == [[None, 300.0], [10.02, 400.0]]
    assert asks["ask_volumes"] == [300.0, 400.0]
    assert asks["bid_volumes"] == [0.0, 250.0]


def test_invalid_level_value_is_unknown_not_zero():
    """非法值(非数值字符串/空串)按未知处理, 数值字符串照常识别。"""
    payload = [{
        "code": "600000.SH", "asks": [["abc", 300], [10.02, ""]],
        "bids": [[9.98, "125.5"]], "timestamp": 1764820800000,
    }]
    provider = _provider({"code": "symbol"}, payload)
    book = provider.get_depth_batch(["600000.SH"])["600000.SH"]

    assert book["asks"] == [[None, 300.0], [10.02, None]]
    assert book["ask_volumes"] == [300.0, None]
    assert book["bid_volumes"] == [125.5]


# ---------- datetime 透传 (评审 2026-12-22 P2) ----------

def test_datetime_survives_field_mapping():
    """映射后 timestamp 与 datetime 都要透传, 不能只保留 timestamp。"""
    payload = [{
        "code": "600000.SH", "asks": [[10.01, 100]], "bids": [[9.99, 200]],
        "timestamp": 1764820800000, "datetime": "2026-11-12 14:32:11",
    }]
    provider = _provider({"code": "symbol", "asks": "asks", "bids": "bids",
                          "timestamp": "timestamp", "datetime": "datetime"}, payload)
    book = provider.get_depth_batch(["600000.SH"])["600000.SH"]

    assert book["datetime"] == "2026-11-12 14:32:11"
    assert book["timestamp"] == 1764820800000.0


def test_string_timestamp_does_not_break_batch():
    """timestamp 是数值字符串时也不能报废整批 (逐列 dtype, 不共用一个推断)。"""
    payload = [{
        "code": "600000.SH", "asks": [[10.01, 100]], "bids": [[9.99, 200]],
        "timestamp": "1764820800000", "datetime": "2026-11-12 14:32:11",
    }]
    provider = _provider({"code": "symbol", "timestamp": "timestamp",
                          "datetime": "datetime"}, payload)
    book = provider.get_depth_batch(["600000.SH"])["600000.SH"]

    assert book["timestamp"] == 1764820800000.0
    assert book["datetime"] == "2026-11-12 14:32:11"


# ---------- 全链路: 模拟 HTTP → get_depth_batch → DepthService → parquet ----------

def test_depth_http_to_service_and_parquet_keeps_null_zero_and_fraction(tmp_path):
    stamp = datetime(2026, 11, 12, 14, 32, 11, tzinfo=CN_TZ)
    payload = [
        {"code": "600000.SH", "asks": [[10.01, None], [10.02, 500]],
         "bids": [[9.98, 0], [9.97, 300]], "timestamp": stamp.timestamp() * 1000,
         "datetime": "2026-11-12 14:32:11"},
        {"code": "000001.SZ", "asks": [[10.01, 100]], "bids": [[9.99, 125.5]],
         "timestamp": stamp.timestamp() * 1000, "datetime": "2026-11-12 14:32:11"},
    ]
    provider = _provider({"code": "symbol", "asks": "asks", "bids": "bids",
                          "timestamp": "timestamp", "datetime": "datetime"}, payload)

    depth_data = provider.get_depth_batch(["600000.SH", "000001.SZ"])
    assert set(depth_data) == {"600000.SH", "000001.SZ"}
    assert depth_data["600000.SH"]["datetime"] == "2026-11-12 14:32:11"

    service = _service(tmp_path)
    service._seal_locked(depth_data, ["600000.SH"], ["000001.SZ"], stamp.date(), persist=True)

    persisted = _persisted(tmp_path, stamp.date())
    assert set(persisted) == {"600000.SH", "000001.SZ"}
    assert persisted["600000.SH"]["ask1_vol"] is None   # 缺失量落盘为 null
    assert persisted["600000.SH"]["bid1_vol"] == 0.0    # 真实 0 保持 0
    assert persisted["000001.SZ"]["ask1_vol"] == 100.0
    assert persisted["000001.SZ"]["bid1_vol"] == 125.5  # 小数不截断
    # 卖一量未知 → 封单状态待确认(None), 不能误判成「未封」(False)
    assert service._sealed_cache["600000.SH"]["sealed_up"] is None


# ---------- realtime 附带盘口不得被误当五档 (评审 2026-12-23 P1) ----------

_REALTIME_FIELD_MAP = {
    "symbol": "symbol",
    "last_price": "last_price",
    "prev_close": "prev_close",
    "open": "open",
    "high": "high",
    "low": "low",
    "volume": "volume",
    "asks": "asks",
    "bids": "bids",
}


def _realtime_provider(payload: list[dict]) -> GenericHTTPProvider:
    cfg = CustomSourceConfig(
        name="tdxapi",
        display_name="自建行情",
        datasets={
            "realtime": DatasetConfig(
                url="https://quote.example/api/realtime",
                response_path="data",
                batch=100,
                rpm=6000,
                field_map=dict(_REALTIME_FIELD_MAP),
            ),
        },
    )
    provider = GenericHTTPProvider(cfg)
    provider._client = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"data": payload}))
    )
    return provider


def _quote_row(**extra) -> dict:
    row = {
        "symbol": "600000.SH",
        "last_price": 10.25,
        "prev_close": 10.0,
        "open": 10.1,
        "high": 10.3,
        "low": 10.05,
        "volume": 1234567,
    }
    row.update(extra)
    return row


def _assert_quote_fields(row: dict) -> None:
    assert row["symbol"] == "600000.SH"
    assert row["last_price"] == pytest.approx(10.25)
    assert row["prev_close"] == pytest.approx(10.0)
    assert row["open"] == pytest.approx(10.1)
    assert row["high"] == pytest.approx(10.3)
    assert row["low"] == pytest.approx(10.05)
    assert row["volume"] == pytest.approx(1234567.0)


def test_realtime_with_order_book_keeps_all_quote_fields():
    """评审原样本: realtime 响应里附带 asks/bids, 7 个报价字段不能被五档白名单裁掉。"""
    provider = _realtime_provider([
        _quote_row(asks=[[10.26, 100]], bids=[[10.25, 125.5]]),
    ])
    rows = provider.get_realtime()

    assert len(rows) == 1
    row = rows[0]
    _assert_quote_fields(row)
    assert row["asks"] == [[10.26, 100.0]]
    assert row["bids"] == [[10.25, 125.5]]


def test_realtime_without_order_book_keeps_all_quote_fields():
    """不带盘口的响应同样保留全部映射字段(与 main 口径一致)。"""
    provider = _realtime_provider([_quote_row()])
    rows = provider.get_realtime()

    assert len(rows) == 1
    row = rows[0]
    _assert_quote_fields(row)
    assert "asks" not in row
    assert "bids" not in row


def test_test_dataset_realtime_with_order_book_keeps_fields():
    """试拉走同一个 _mapped_frame: realtime 带 asks 也不能退化成五档列。"""
    provider = _realtime_provider([
        _quote_row(asks=[[10.26, 100]], bids=[[10.25, 125.5]]),
    ])
    preview = provider.test_dataset("realtime")

    assert "last_price" in preview["columns"]
    assert "volume" in preview["columns"]
    assert preview["preview"][0]["last_price"] == pytest.approx(10.25)


def test_test_dataset_depth5_still_uses_depth_columns():
    """depth5 试拉仍走五档特化(只输出实际存在的列)。"""
    provider = _provider({"code": "symbol"}, [_book("600000.SH", 100, 200)])
    preview = provider.test_dataset("depth5")

    assert preview["columns"] == ["symbol", "asks", "bids", "timestamp"]
    assert preview["preview"][0]["asks"] == [[10.01, 100.0]]


# ---------- 整档缺失按位置占位 (评审 2026-12-23 P2) ----------

def test_missing_whole_level_keeps_placeholder_through_to_parquet(tmp_path):
    """卖一整档缺失 (None / [] / 只有价格) 时卖二不得顶到卖一, 不能误判真封。"""
    stamp = datetime(2026, 11, 12, 14, 32, 11, tzinfo=CN_TZ)
    payload = [
        {"code": "600000.SH", "asks": [None, [11.1, 0]], "bids": [[10.0, 100]],
         "timestamp": stamp.timestamp() * 1000, "datetime": "2026-11-12 14:32:11"},
        {"code": "000002.SZ", "asks": [], "bids": [[9.0, 50]],
         "timestamp": stamp.timestamp() * 1000, "datetime": "2026-11-12 14:32:11"},
        {"code": "000003.SZ", "asks": [[11.0]], "bids": [[9.5, 10]],
         "timestamp": stamp.timestamp() * 1000, "datetime": "2026-11-12 14:32:11"},
        {"code": "000001.SZ", "asks": [[10.01, 100]], "bids": [[9.99, 200]],
         "timestamp": stamp.timestamp() * 1000, "datetime": "2026-11-12 14:32:11"},
    ]
    provider = _provider({"code": "symbol", "asks": "asks", "bids": "bids",
                          "timestamp": "timestamp", "datetime": "datetime"}, payload)
    depth_data = provider.get_depth_batch(["600000.SH", "000002.SZ", "000003.SZ", "000001.SZ"])

    assert set(depth_data) == {"600000.SH", "000002.SZ", "000003.SZ", "000001.SZ"}
    # 卖一整档缺失占位, 卖二仍停在第二档(价 11.1 / 量 0)
    assert depth_data["600000.SH"]["asks"] == [[None, None], [11.1, 0.0]]
    assert depth_data["600000.SH"]["ask_volumes"] == [None, 0.0]
    # 整档为空 → 无档位; 只有价格 → 量占位 None
    assert depth_data["000002.SZ"]["asks"] == []
    assert depth_data["000002.SZ"]["ask_volumes"] == []
    assert depth_data["000003.SZ"]["asks"] == [[11.0, None]]
    assert depth_data["000003.SZ"]["ask_volumes"] == [None]

    service = _service(tmp_path)
    service._seal_locked(
        depth_data,
        ["600000.SH", "000002.SZ", "000003.SZ"],
        ["000001.SZ"],
        stamp.date(),
        persist=True,
    )

    persisted = _persisted(tmp_path, stamp.date())
    for sym in ("600000.SH", "000002.SZ", "000003.SZ"):
        # 卖一量未知 → 落盘 null, 不能写成 0; 涨停候选不能误判真封 True
        assert persisted[sym]["ask1_vol"] is None
        assert persisted[sym]["sealed_up"] is None
    # 同批正常股票不受影响
    assert persisted["000001.SZ"]["ask1_vol"] == 100.0
    assert persisted["000001.SZ"]["bid1_vol"] == 200.0
    assert service._sealed_cache["000001.SZ"]["sealed_down"] is False


# ---------- 显式映射优先, 与 JSON 键顺序无关 (评审 2026-12-27 P1) ----------

# 显式把 sells→asks / buys→bids, 源响应里同时还带原始 asks/bids。
_ALIAS_WITH_RAW_FIELD_MAP = {"code": "symbol", "sells": "asks", "buys": "bids"}

# 同一份盘口的两种键顺序: 显式映射的源字段 (sells/buys) 与原始同名键 (asks/bids)
# 同时出现, 原始 asks 的 [[10, 0]] 绝不能覆盖显式 sells 的 [[10, 110]]。
_SELLS_AFTER_ASKS = {
    "code": "600000.SH", "sells": [[10, 110]], "buys": [[9.99, 55]], "asks": [[10, 0]],
}
_ASKS_BEFORE_SELLS = {
    "asks": [[10, 0]], "buys": [[9.99, 55]], "sells": [[10, 110]], "code": "600000.SH",
}


@pytest.mark.parametrize(
    ("label", "row"),
    [("sells_after_asks", _SELLS_AFTER_ASKS), ("asks_before_sells", _ASKS_BEFORE_SELLS)],
)
def test_explicit_depth_mapping_wins_regardless_of_key_order(tmp_path, label, row):
    """显式映射目标字段优先: 两种键顺序都读到 sells=[[10,110]] → ask1_vol=110、未封板。"""
    provider = _provider(dict(_ALIAS_WITH_RAW_FIELD_MAP), [row])
    depth_data = provider.get_depth_batch(["600000.SH"])

    book = depth_data["600000.SH"]
    assert book["asks"] == [[10.0, 110.0]]      # 显式 sells 胜出, 原始 asks 不覆盖
    assert book["bids"] == [[9.99, 55.0]]       # 买一同样按显式 buys 取值
    assert book["ask_volumes"] == [110.0]
    assert book["bid_volumes"] == [55.0]

    service = _service(tmp_path / label)
    service._seal_locked(depth_data, ["600000.SH"], ["600000.SH"], _cn_today(), persist=True)
    persisted = _persisted(tmp_path / label)["600000.SH"]
    assert persisted["ask1_vol"] == 110.0
    assert persisted["sealed_up"] is False      # 卖一仍有 110 手 → 未封板
    assert persisted["bid1_vol"] == 55.0
    assert persisted["sealed_down"] is False


def test_ambiguous_depth_mapping_rejects_row_instead_of_picking_by_order(caplog):
    """两个显式源指向同一目标列且同时出现 → 无法消歧, 拒绝该条而不是按键顺序取值。"""
    field_map = {"code": "symbol", "sells": "asks", "ask_alt": "asks", "buys": "bids"}
    ambiguous = {
        "code": "600000.SH", "sells": [[10, 110]], "ask_alt": [[10, 0]],
        "buys": [[9.99, 55]],
    }
    clean = {"code": "000001.SZ", "sells": [[11, 7]], "buys": [[10.9, 3]]}
    provider = _provider(field_map, [ambiguous, clean])

    with caplog.at_level("WARNING", logger="app.data_providers.custom.provider"):
        books = provider.get_depth_batch(["600000.SH", "000001.SZ"])

    assert set(books) == {"000001.SZ"}          # 歧义行被拒绝, 不猜值
    assert books["000001.SZ"]["asks"] == [[11.0, 7.0]]
    assert any("无法消歧" in record.getMessage() for record in caplog.records)


# ---------- 五档特化必须保留 apply_transforms 与显式字段筛选 (评审 2026-12-27 P2) ----------

def _live_books_for(provider, monkeypatch, symbols: list[str]) -> list[dict]:
    """经 get_depth_batch → etf_books.live_books 取盘口行。"""
    from app.data_providers import custom as custom_pkg
    from app.data_providers import etf_books
    from app.services import preferences

    monkeypatch.setattr(preferences, "configured_depth5_data_provider", lambda: "tdxapi")
    monkeypatch.setattr(custom_pkg, "provider_has_dataset", lambda name, dataset: True)
    monkeypatch.setattr(custom_pkg, "get_provider", lambda name: provider)
    return etf_books.live_books("route", symbols, approved_provider="tdxapi")


def test_depth5_applies_parse_datetime_transform(monkeypatch):
    """time→datetime + parse_datetime('%Y/%m/%d %H:%M:%S') 的五档配置必须被解析。"""
    from app.services import etf_depth

    field_map = {"code": "symbol", "asks": "asks", "bids": "bids", "time": "datetime"}
    provider = _provider(
        field_map,
        [{
            "code": "510300.SH", "asks": [[4.101, 100]], "bids": [[4.099, 200]],
            "time": "2026/12/21 10:00:00",
        }],
        transforms={"datetime": "parse_datetime('%Y/%m/%d %H:%M:%S')"},
    )

    book = provider.get_depth_batch(["510300.SH"])["510300.SH"]
    assert book["datetime"] == datetime(2026, 12, 21, 10, 0)   # 已解析, 不是原始字符串

    rows = _live_books_for(provider, monkeypatch, ["510300.SH"])
    assert len(rows) == 1
    stamp = rows[0]["datetime"]
    assert stamp == datetime(2026, 12, 21, 10, 0)
    assert etf_depth.local_time(stamp) == datetime(2026, 12, 21, 10, 0)


def test_depth5_ignores_unmapped_datetime_when_only_ts_is_mapped(monkeypatch):
    """时间只映射 ts→timestamp 时, 响应里未映射的 datetime 不得被读到。"""
    from app.services import etf_depth

    field_map = {"code": "symbol", "asks": "asks", "bids": "bids", "ts": "timestamp"}
    provider = _provider(
        field_map,
        [{
            "code": "510300.SH", "asks": [[4.101, 100]], "bids": [[4.099, 200]],
            "ts": 1797818400000,                     # 北京时间 2026-12-21 10:00
            "datetime": "2026-12-18 14:55:00",       # 未映射, 不能进结果
        }],
    )

    book = provider.get_depth_batch(["510300.SH"])["510300.SH"]
    assert "datetime" not in book
    assert book["timestamp"] == 1797818400000.0

    rows = _live_books_for(provider, monkeypatch, ["510300.SH"])
    assert rows[0]["datetime"] == datetime(2026, 12, 21, 10, 0)
    assert etf_depth.local_time(rows[0]["datetime"]) == datetime(2026, 12, 21, 10, 0)


def test_depth5_drops_unmapped_extra_fields_and_keeps_legacy_configs():
    """额外未映射字段被丢弃 (显式筛选); 旧配置 (无 field_map / 只映射 symbol) 照常透传。"""
    extra_payload = [{
        "code": "600000.SH", "asks": [[10.01, 100]], "bids": [[9.99, 200]],
        "timestamp": 1764820800000, "name": "浦发银行", "seq": 7,
    }]
    mapped = _provider({"code": "symbol", "asks": "asks", "bids": "bids", "timestamp": "timestamp"},
                       extra_payload)
    assert mapped.test_dataset("depth5")["columns"] == ["symbol", "asks", "bids", "timestamp"]
    assert "seq" not in mapped.get_depth_batch(["600000.SH"])["600000.SH"]

    legacy_payload = [{
        "symbol": "600000.SH", "asks": [[10.01, 100]], "bids": [[9.99, 200]],
        "timestamp": 1764820800000, "datetime": "2026-11-12 14:32:11",
    }]
    legacy = _provider({}, legacy_payload)
    book = legacy.get_depth_batch(["600000.SH"])["600000.SH"]
    assert book["ask_volumes"] == [100.0]
    assert book["timestamp"] == 1764820800000.0
    assert book["datetime"] == "2026-11-12 14:32:11"   # 旧配置没声明时间映射 → 两者都透传


# ---------- 同一原始值不得赋给买卖两侧 / 同名 timestamp 显式选择 (评审 2026-12-30 P1) ----------


def test_explicit_source_missing_does_not_reuse_raw_key_assigned_to_other_side(tmp_path):
    """原始 asks 已显式映射到 bids: 卖一缺 sells 时保持未知, 不能拿原始 asks 兜底。"""
    field_map = {"code": "symbol", "sells": "asks", "asks": "bids"}
    raw_asks = [[10.0, 0.0]]
    provider = _provider(field_map, [{"code": "600000.SH", "asks": raw_asks}])

    books = provider.get_depth_batch(["600000.SH"])
    book = books["600000.SH"]
    assert book["asks"] == [] and book["ask_volumes"] == []
    assert book["bids"] == [[10.0, 0.0]] and book["bid_volumes"] == [0.0]

    service = _service(tmp_path)
    service._seal_locked(books, ["600000.SH"], [], _cn_today(), persist=True)
    row = _persisted(tmp_path)["600000.SH"]
    assert row["ask1_vol"] is None      # 缺失侧未知, 不写成原始 asks 的 0
    assert row["bid1_vol"] == 0.0       # 该原始值只赋给买盘一侧, 真实 0 保留
    assert row["sealed_up"] is None     # 卖一量未知不能误判封板


def test_explicit_source_missing_symmetric_buy_side_unknown(tmp_path):
    """对称场景: 原始 bids 已显式映射到 asks, 买一缺 buys 时保持未知。"""
    field_map = {"code": "symbol", "buys": "bids", "bids": "asks"}
    provider = _provider(field_map, [{"code": "000001.SZ", "bids": [[9.99, 0.0]]}])

    books = provider.get_depth_batch(["000001.SZ"])
    book = books["000001.SZ"]
    assert book["asks"] == [[9.99, 0.0]] and book["ask_volumes"] == [0.0]
    assert book["bids"] == [] and book["bid_volumes"] == []

    service = _service(tmp_path)
    service._seal_locked(books, [], ["000001.SZ"], _cn_today(), persist=True)
    row = _persisted(tmp_path)["000001.SZ"]
    assert row["bid1_vol"] is None      # 缺失侧未知
    assert row["ask1_vol"] == 0.0       # 真实 0 保留在正确一侧
    assert row["sealed_down"] is None


def test_real_zero_ask_volume_still_judged_sealed(tmp_path):
    """映射明确且卖一真实为 0 时仍判封板, 与缺失 (None) 区分。"""
    field_map = {"code": "symbol", "sells": "asks", "buys": "bids"}
    provider = _provider(
        field_map,
        [{"code": "600000.SH", "sells": [[10.0, 0.0]], "buys": [[9.9, 50.0]]}],
    )
    books = provider.get_depth_batch(["600000.SH"])
    service = _service(tmp_path)
    service._seal_locked(books, ["600000.SH"], [], _cn_today(), persist=True)
    row = _persisted(tmp_path)["600000.SH"]
    assert row["ask1_vol"] == 0.0
    assert row["bid1_vol"] == 50.0
    assert row["sealed_up"] is True


def test_same_name_timestamp_mapping_counts_as_explicit_selection(monkeypatch):
    """显式同名 timestamp 映射视作用户选择时间字段, 未选中的旧 datetime 不读。"""
    from app.services import etf_depth

    payload = [{
        "code": "510300.SH", "asks": [[4.101, 100.0]], "bids": [[4.099, 200.0]],
        "timestamp": 1797818400000,               # 北京时间 2026-12-21 10:00
        "datetime": "2026-12-18 14:55:00",        # 未选中, 不能进结果
    }]
    field_map = {"code": "symbol", "asks": "asks", "bids": "bids", "timestamp": "timestamp"}
    provider = _provider(field_map, payload)
    book = provider.get_depth_batch(["510300.SH"])["510300.SH"]
    assert "datetime" not in book
    assert book["timestamp"] == 1797818400000.0
    rows = _live_books_for(provider, monkeypatch, ["510300.SH"])
    assert rows[0]["datetime"] == datetime(2026, 12, 21, 10, 0)
    assert etf_depth.local_time(rows[0]["datetime"]) == datetime(2026, 12, 21, 10, 0)

    # 对照组: 改名 ts→timestamp 同样读取 timestamp
    control = _provider(
        {"code": "symbol", "asks": "asks", "bids": "bids", "ts": "timestamp"},
        [{
            "code": "510300.SH", "asks": [[4.101, 100.0]], "bids": [[4.099, 200.0]],
            "ts": 1797818400000, "datetime": "2026-12-18 14:55:00",
        }],
    )
    control_rows = _live_books_for(control, monkeypatch, ["510300.SH"])
    assert control_rows[0]["datetime"] == datetime(2026, 12, 21, 10, 0)

    # 兼容旧配置: 只映射代码时两个时间字段仍原样透传
    legacy = _provider(
        {"code": "symbol"},
        [{
            "code": "510300.SH", "asks": [[4.101, 100.0]], "bids": [[4.099, 200.0]],
            "timestamp": 1797818400000, "datetime": "2026-12-18 14:55:00",
        }],
    )
    legacy_book = legacy.get_depth_batch(["510300.SH"])["510300.SH"]
    assert legacy_book["timestamp"] == 1797818400000.0
    assert legacy_book["datetime"] == "2026-12-18 14:55:00"


@pytest.mark.parametrize("bad_time", [{"ts": "bad"}, {"ts": None}, {}])
def test_missing_or_invalid_mapped_time_cannot_use_the_receipt_clock(tmp_path, bad_time):
    provider = _provider(
        {"code": "symbol", "asks": "asks", "bids": "bids", "ts": "timestamp"},
        [{"code": "600000.SH", "asks": [[10, 0]], "bids": [[9.99, 100]], **bad_time}],
    )
    books = provider.get_depth_batch(["600000.SH"])
    service = _service(tmp_path)
    service._seal_locked(books, ["600000.SH"], [], _cn_today(), persist=True)
    assert not service.is_sealed_ready(_cn_today())
    assert not (tmp_path / "depth5").exists()


def test_depth5_negative_volume_keeps_its_level_and_other_side(tmp_path):
    payload = [{
        "code": "600000.SH", "asks": [[10.0, "-1"], [10.01, 0]], "bids": [[9.99, 2.5], [9.98, -3]],
    }, {
        "code": "000001.SZ", "asks": [[11, 0]], "bids": [[10.99, -1]],
    }]
    provider = _provider({"code": "symbol", "asks": "asks", "bids": "bids"}, payload)
    books = provider.get_depth_batch(["600000.SH", "000001.SZ"])
    assert books["600000.SH"]["asks"] == [[10.0, None], [10.01, 0.0]]
    assert books["600000.SH"]["ask_volumes"] == [None, 0.0]
    assert books["600000.SH"]["bid_volumes"] == [2.5, None]
    assert books["000001.SZ"]["bid_volumes"] == [None]
    assert provider.test_dataset("depth5")["preview"][0]["asks"] == [[10.0, None], [10.01, 0.0]]

    service = _service(tmp_path)
    service._seal_locked(books, list(books), [], _cn_today(), persist=True)
    rows = _persisted(tmp_path)
    assert rows["600000.SH"]["sealed_up"] is None
    assert rows["600000.SH"]["ask1_vol"] is None
    assert rows["000001.SZ"]["sealed_up"] is True
    assert rows["000001.SZ"]["bid1_vol"] is None


@pytest.mark.parametrize("bad", [-1, "-1.5", float("nan"), float("inf"), False, "bad"])
def test_plugin_invalid_volume_cannot_confirm_or_reject_a_seal(tmp_path, bad):
    service = _service(tmp_path)
    books = {
        "UP": {"ask_volumes": [bad, 0], "bid_volumes": ["12.5"]},
        "DOWN": {"ask_volumes": [0], "bid_volumes": [bad, 0]},
    }
    day = _cn_today()
    service._seal_locked(books, ["UP"], ["DOWN"], day, persist=True)
    for reader in (service, _service(tmp_path)):
        up = reader.get_sealed_map(day, False)["UP"]
        down = reader.get_sealed_map(day, True)["DOWN"]
        assert up["sealed"] is None and up["vol"] == 12.5
        assert down["sealed"] is None and down["vol"] == 0.0
    rows = _persisted(tmp_path)
    assert rows["UP"]["ask1_vol"] is rows["DOWN"]["bid1_vol"] is None


def test_old_negative_volume_is_unknown_in_history_and_after_restart(tmp_path):
    day = _cn_today()
    path = tmp_path / "depth5" / f"date={day}" / "part.parquet"
    path.parent.mkdir(parents=True)
    pl.DataFrame({
        "symbol": ["UP", "DOWN"], "sealed_up": [False, None], "sealed_down": [None, True],
        "ask1_vol": [-1.0, -2.0], "bid1_vol": [12.5, 0.0],
        "fetched_at": [datetime.now(CN_TZ).timestamp()] * 2,
    }).write_parquet(path)
    service = _service(tmp_path)
    for restore in (False, True):
        if restore:
            service._restore_from_parquet(day)
        up = service.get_sealed_map(day, False)["UP"]
        down = service.get_sealed_map(day, True)["DOWN"]
        assert up["sealed"] is None and up["vol"] == 12.5
        assert down["sealed"] is True and down["vol"] is None
