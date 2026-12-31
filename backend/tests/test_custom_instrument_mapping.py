"""设置页新增维表/除权字段映射后的试拉与正式同步回归 (#602 评审 2026-12-30 P2)。"""
from __future__ import annotations

import polars as pl
import pytest

from app.data_providers.custom.config import config_from_dict
from app.data_providers.custom.provider import GenericHTTPProvider
from app.services import instrument_sync as isync

INSTRUMENTS_FIELD_MAP = {
    "ts_code": "symbol",
    "name": "name",
    "raw_code": "code",
    "ex": "exchange",
    "region": "region",
    "kind": "type",
    "list_dt": "listing_date",
    "tshare": "total_shares",
    "fshare": "float_shares",
    "tick": "tick_size",
    "up": "limit_up",
    "down": "limit_down",
}

ADJ_FACTOR_FIELD_MAP = {
    "ts_code": "symbol",
    "trade_date": "trade_date",
    "factor": "ex_factor",
    "div": "dividend",
    "bonus": "bonus",
    "allot": "allot",
    "allot_price": "allot_price",
    "prev_close": "prev_close",
}


def _mapped_provider() -> GenericHTTPProvider:
    return GenericHTTPProvider(config_from_dict({
        "name": "mapped_source",
        "datasets": {
            "instruments": {
                "url": "http://example.test/instruments",
                "response_path": "data",
                "field_map": INSTRUMENTS_FIELD_MAP,
            },
            "adj_factor": {
                "url": "http://example.test/adj_factor",
                "response_path": "data",
                "field_map": ADJ_FACTOR_FIELD_MAP,
            },
        },
    }))


def _raw_instrument_rows(count: int = 5600) -> list[dict]:
    rows: list[dict] = []
    for i in range(3200):
        rows.append({
            "ts_code": f"60{i:04d}.SH", "name": f"沪{i}", "raw_code": f"60{i:04d}",
            "ex": "SH", "region": "CN", "kind": "stock", "list_dt": "2000-01-01",
            "tshare": 2_900_000_000, "fshare": 2_500_000_000,
            "tick": 0.01, "up": 11.0, "down": 9.0,
        })
    for i in range(2000):
        prefix = "30" if i >= 1333 else "00"
        rows.append({
            "ts_code": f"{prefix}{i:04d}.SZ", "name": f"深{i}", "raw_code": f"{prefix}{i:04d}",
            "ex": "SZ", "region": "CN", "kind": "stock", "list_dt": "2000-01-01",
            "tshare": 1_900_000_000, "fshare": 1_600_000_000,
            "tick": 0.01, "up": 11.0, "down": 9.0,
        })
    for i in range(count - 5200):
        rows.append({
            "ts_code": f"83{i:04d}.BJ", "name": f"京{i}", "raw_code": f"83{i:04d}",
            "ex": "BJ", "region": "CN", "kind": "stock", "list_dt": "2020-01-01",
            "tshare": 800_000_000, "fshare": 600_000_000,
            "tick": 0.01, "up": 11.0, "down": 9.0,
        })
    return rows


def test_preview_shows_extended_instrument_and_adj_factor_columns(monkeypatch):
    provider = _mapped_provider()
    instrument_row = _raw_instrument_rows(3)[0]
    adj_row = {
        "ts_code": "600000.SH", "trade_date": "2025-09-01", "factor": 1.05,
        "div": 0.3, "bonus": 0.5, "allot": 0.1, "allot_price": 4.5, "prev_close": 10.0,
    }

    def request_rows(cfg, symbols=None, **kwargs):
        if provider._dataset("instruments") is cfg:
            return [instrument_row]
        return [adj_row]

    monkeypatch.setattr(provider, "_request_rows", request_rows)

    inst_preview = provider.test_dataset("instruments", None)
    assert inst_preview["rows"] == 1
    assert {"total_shares", "float_shares", "listing_date", "tick_size", "limit_up", "limit_down"} <= set(
        inst_preview["columns"]
    )
    assert inst_preview["preview"][0]["total_shares"] == 2_900_000_000
    assert inst_preview["preview"][0]["float_shares"] == 2_500_000_000

    adj_preview = provider.test_dataset("adj_factor", ["600000.SH"])
    assert adj_preview["rows"] == 1
    assert {"dividend", "bonus", "allot", "allot_price", "prev_close"} <= set(adj_preview["columns"])
    assert adj_preview["preview"][0]["dividend"] == pytest.approx(0.3)
    assert adj_preview["preview"][0]["bonus"] == pytest.approx(0.5)


def test_formal_sync_persists_mapped_share_fields(tmp_path, monkeypatch):
    from app.config import settings
    from app.data_providers import custom as custom_sources
    from app.services import preferences

    provider = _mapped_provider()
    raw_rows = _raw_instrument_rows()
    monkeypatch.setattr(provider, "_request_rows", lambda cfg, symbols=None, **kwargs: raw_rows)
    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
    preferences._invalidate_cache()
    try:
        monkeypatch.setattr(custom_sources, "names", lambda: {"mapped_source"})
        monkeypatch.setattr(custom_sources, "is_custom_provider", lambda name: name == "mapped_source")
        monkeypatch.setattr(custom_sources, "list_plugins", lambda: [
            {"name": "mapped_source", "datasets": ["instruments"], "available": True},
        ])
        monkeypatch.setattr(custom_sources, "list_sources", lambda: [])
        monkeypatch.setattr(custom_sources, "get_provider", lambda name: provider)
        preferences.save({"instruments_data_provider": "mapped_source"})

        data_dir = tmp_path / "panel"
        written = isync.sync_instruments(data_dir)
    finally:
        preferences._invalidate_cache()

    assert written == 5600
    df = pl.read_parquet(data_dir / "instruments" / "instruments.parquet")
    row = df.filter(pl.col("symbol") == "600000.SH").row(0, named=True)
    assert row["name"] == "沪0"
    assert row["listing_date"] == "2000-01-01"
    assert row["total_shares"] == 2_900_000_000
    assert row["float_shares"] == 2_500_000_000
    assert row["tick_size"] == pytest.approx(0.01)
