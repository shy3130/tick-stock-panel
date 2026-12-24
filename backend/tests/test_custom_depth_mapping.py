"""五档盘口字段映射与落盘精度 (#602 复核阻断项)。

背景:
- depth5 特化构造绕过了 field_map, 源用 code 命名时取不到 symbol, 整只股票盘口丢失
- 落盘用 int(x or 0): 缺失量写成 0、小数挂单量 125.5 被截成 125
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import httpx
import polars as pl
import pytest
from tivelo_data.http.config import CustomSourceConfig, DatasetConfig

from app.data_providers.custom.provider import GenericHTTPProvider
from app.services.depth_service import DepthService


def _config(field_map: dict[str, str]) -> CustomSourceConfig:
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


def _provider(field_map: dict[str, str], payload: list[dict]) -> GenericHTTPProvider:
    provider = GenericHTTPProvider(_config(field_map))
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


def _persisted(tmp_path: Path) -> dict[str, dict]:
    path = tmp_path / "depth5" / f"date={_today()}" / "part.parquet"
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
    payload = [
        {"code": "600000.SH", "asks": [[10.01, None], [10.02, 500]],
         "bids": [[9.98, 0], [9.97, 300]], "timestamp": 1764820800000,
         "datetime": "2026-11-12 14:32:11"},
        {"code": "000001.SZ", "asks": [[10.01, 100]], "bids": [[9.99, 125.5]],
         "timestamp": 1764820800000, "datetime": "2026-11-12 14:32:11"},
    ]
    provider = _provider({"code": "symbol", "asks": "asks", "bids": "bids",
                          "timestamp": "timestamp", "datetime": "datetime"}, payload)

    depth_data = provider.get_depth_batch(["600000.SH", "000001.SZ"])
    assert set(depth_data) == {"600000.SH", "000001.SZ"}
    assert depth_data["600000.SH"]["datetime"] == "2026-11-12 14:32:11"

    service = _service(tmp_path)
    service._seal_locked(depth_data, ["600000.SH"], ["000001.SZ"], _cn_today(), persist=True)

    persisted = _persisted(tmp_path)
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
    payload = [
        {"code": "600000.SH", "asks": [None, [11.1, 0]], "bids": [[10.0, 100]],
         "timestamp": 1764820800000, "datetime": "2026-11-12 14:32:11"},
        {"code": "000002.SZ", "asks": [], "bids": [[9.0, 50]],
         "timestamp": 1764820800000, "datetime": "2026-11-12 14:32:11"},
        {"code": "000003.SZ", "asks": [[11.0]], "bids": [[9.5, 10]],
         "timestamp": 1764820800000, "datetime": "2026-11-12 14:32:11"},
        {"code": "000001.SZ", "asks": [[10.01, 100]], "bids": [[9.99, 200]],
         "timestamp": 1764820800000, "datetime": "2026-11-12 14:32:11"},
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
        _cn_today(),
        persist=True,
    )

    persisted = _persisted(tmp_path)
    for sym in ("600000.SH", "000002.SZ", "000003.SZ"):
        # 卖一量未知 → 落盘 null, 不能写成 0; 涨停候选不能误判真封 True
        assert persisted[sym]["ask1_vol"] is None
        assert persisted[sym]["sealed_up"] is None
    # 同批正常股票不受影响
    assert persisted["000001.SZ"]["ask1_vol"] == 100.0
    assert persisted["000001.SZ"]["bid1_vol"] == 200.0
    assert service._sealed_cache["000001.SZ"]["sealed_down"] is False
