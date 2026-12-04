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
