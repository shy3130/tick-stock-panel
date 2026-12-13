"""扩展数据 Parquet 上传、多日按日期列拆分区与 symbol 校验回归测试。"""
from __future__ import annotations

import io
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest
from app.api import ext_data as ext_api
from app.services.ext_data import ExtConfig, ExtConfigStore, ExtField
from fastapi import HTTPException, UploadFile


def _request(data_dir: Path) -> SimpleNamespace:
    state = SimpleNamespace(repo=SimpleNamespace(store=SimpleNamespace(data_dir=data_dir)))
    return SimpleNamespace(app=SimpleNamespace(state=state))


def _parquet_bytes(df: pl.DataFrame) -> bytes:
    buf = io.BytesIO()
    df.write_parquet(buf)
    return buf.getvalue()


def _parquet_upload(df: pl.DataFrame, filename: str = "data.parquet") -> UploadFile:
    return UploadFile(file=io.BytesIO(_parquet_bytes(df)), filename=filename)


def _csv_upload(text: str, filename: str = "data.csv") -> UploadFile:
    return UploadFile(file=io.BytesIO(text.encode("utf-8")), filename=filename)


def _partitions(data_dir: Path, config_id: str) -> list[str]:
    base = data_dir / "ext_data" / config_id / "timeseries"
    return sorted(p.name for p in base.iterdir()) if base.exists() else []


@pytest.fixture
def patched_views(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ext_api, "_refresh_views", lambda request: None)


async def test_detect_fields_supports_parquet() -> None:
    df = pl.DataFrame({
        "symbol": ["000001.SZ", "600519.SH"],
        "score": [1.5, 2.5],
        "rank": [1, 2],
    })
    res = await ext_api.detect_fields(_request(Path("/tmp")), _parquet_upload(df))

    assert res["rows"] == 2
    assert res["symbol_candidates"] == ["symbol"]
    assert {f["name"]: f["dtype"] for f in res["fields"]} == {
        "symbol": "string",
        "score": "float",
        "rank": "int",
    }


async def test_upload_parquet_single_day_stock_and_market_level(
    tmp_path: Path, patched_views: None,
) -> None:
    store = ExtConfigStore(tmp_path)
    store.upsert(ExtConfig(
        id="stock_snap",
        label="个股快照",
        mode="snapshot",
        # Deliberately omit `symbol` from config.fields to verify it is still kept and normalized.
        fields=[ExtField("heat", "float")],
    ))
    store.upsert(ExtConfig(
        id="market_snap",
        label="市场快照",
        mode="snapshot",
        fields=[ExtField("breadth", "float")],
        market_level=True,
    ))

    stock_df = pl.DataFrame({"symbol": ["600519", "000001.SZ"], "heat": [9.5, 8.0]})
    resp = await ext_api.upload_data(
        _request(tmp_path), "stock_snap", _parquet_upload(stock_df), snapshot_date="2026-12-08",
    )
    assert resp == {"status": "ok", "rows": 2, "date": "2026-12-08"}
    saved_stock = pl.read_parquet(tmp_path / "ext_data" / "stock_snap" / "part.parquet")
    assert saved_stock["symbol"].to_list() == ["600519.SH", "000001.SZ"]
    assert saved_stock["heat"].to_list() == [9.5, 8.0]

    market_df = pl.DataFrame({"breadth": [0.68]})
    mresp = await ext_api.upload_data(
        _request(tmp_path), "market_snap", _parquet_upload(market_df), snapshot_date="2026-12-08",
    )
    assert mresp == {"status": "ok", "rows": 1, "date": "2026-12-08"}
    saved_market = pl.read_parquet(tmp_path / "ext_data" / "market_snap" / "part.parquet")
    assert saved_market.columns == ["breadth"]
    assert saved_market["breadth"].to_list() == [0.68]


async def test_stock_table_upload_requires_symbol_when_not_market_level(
    tmp_path: Path, patched_views: None,
) -> None:
    ExtConfigStore(tmp_path).upsert(ExtConfig(
        id="need_sym",
        label="需标的表",
        mode="snapshot",
        fields=[ExtField("heat", "float")],
        market_level=False,
    ))
    df = pl.DataFrame({"heat": [1.2]})
    with pytest.raises(HTTPException) as exc:
        await ext_api.upload_data(_request(tmp_path), "need_sym", _parquet_upload(df))

    assert exc.value.status_code == 400
    assert "symbol" in str(exc.value.detail)


async def test_upload_timeseries_parquet_splits_partitions_by_date_col(
    tmp_path: Path, patched_views: None,
) -> None:
    ExtConfigStore(tmp_path).upsert(ExtConfig(
        id="multi_pq",
        label="多日时序Parquet",
        mode="timeseries",
        fields=[ExtField("symbol", "string"), ExtField("val", "float")],
    ))
    df = pl.DataFrame({
        "trade_date": [date(2026, 12, 2), date(2026, 12, 1), date(2026, 12, 2)],
        "symbol": ["000001.SZ", "600000.SH", "300750.SZ"],
        "val": [1.1, 2.2, 3.3],
    })
    resp = await ext_api.upload_data(
        _request(tmp_path), "multi_pq", _parquet_upload(df), date_col="trade_date",
    )
    assert resp == {
        "status": "ok",
        "rows": 3,
        "date": "2026-12-02",
        "dates": ["2026-12-01", "2026-12-02"],
        "partitions": 2,
    }
    assert _partitions(tmp_path, "multi_pq") == ["date=2026-12-01", "date=2026-12-02"]
    d1 = pl.read_parquet(tmp_path / "ext_data" / "multi_pq" / "timeseries" / "date=2026-12-01" / "part.parquet")
    d2 = pl.read_parquet(tmp_path / "ext_data" / "multi_pq" / "timeseries" / "date=2026-12-02" / "part.parquet")
    assert d1["symbol"].to_list() == ["600000.SH"]
    assert d2["symbol"].to_list() == ["000001.SZ", "300750.SZ"]


async def test_upload_timeseries_csv_supports_compact_and_iso_dates(
    tmp_path: Path, patched_views: None,
) -> None:
    ExtConfigStore(tmp_path).upsert(ExtConfig(
        id="multi_csv",
        label="多日时序CSV",
        mode="timeseries",
        fields=[ExtField("symbol", "string"), ExtField("val", "float")],
    ))
    csv_body = "dt,symbol,val\n20261201,000001.SZ,1.0\n2026-12-02,600000.SH,2.0\n2026/12/03 09:30:00,300750.SZ,3.0\n"
    resp = await ext_api.upload_data(
        _request(tmp_path), "multi_csv", _csv_upload(csv_body), date_col="dt",
    )
    assert resp["partitions"] == 3
    assert resp["dates"] == ["2026-12-01", "2026-12-02", "2026-12-03"]
    assert resp["date"] == "2026-12-03"
    assert _partitions(tmp_path, "multi_csv") == [
        "date=2026-12-01", "date=2026-12-02", "date=2026-12-03",
    ]


async def test_date_col_fail_closed_validation(tmp_path: Path, patched_views: None) -> None:
    store = ExtConfigStore(tmp_path)
    store.upsert(ExtConfig(
        id="snap_cfg",
        label="快照表",
        mode="snapshot",
        fields=[ExtField("symbol", "string"), ExtField("val", "float")],
    ))
    store.upsert(ExtConfig(
        id="ts_cfg",
        label="时序表",
        mode="timeseries",
        fields=[ExtField("symbol", "string"), ExtField("val", "float")],
    ))

    valid_df = pl.DataFrame({"date": ["2026-12-01"], "symbol": ["000001.SZ"], "val": [1.0]})

    # Snapshot mode rejects date_col
    with pytest.raises(HTTPException) as exc1:
        await ext_api.upload_data(_request(tmp_path), "snap_cfg", _parquet_upload(valid_df), date_col="date")
    assert exc1.value.status_code == 400

    # Cannot supply both snapshot_date and date_col
    with pytest.raises(HTTPException) as exc2:
        await ext_api.upload_data(
            _request(tmp_path), "ts_cfg", _parquet_upload(valid_df), snapshot_date="2026-12-01", date_col="date",
        )
    assert exc2.value.status_code == 400

    # Missing date_col in file
    with pytest.raises(HTTPException) as exc3:
        await ext_api.upload_data(_request(tmp_path), "ts_cfg", _parquet_upload(valid_df), date_col="missing_col")
    assert exc3.value.status_code == 400

    # Invalid date on second row -> fail-closed: 0 partitions written
    bad_df = pl.DataFrame({
        "date": ["2026-12-01", "bad-date"],
        "symbol": ["000001.SZ", "600000.SH"],
        "val": [1.0, 2.0],
    })
    with pytest.raises(HTTPException) as exc4:
        await ext_api.upload_data(_request(tmp_path), "ts_cfg", _parquet_upload(bad_df), date_col="date")
    assert exc4.value.status_code == 400
    assert _partitions(tmp_path, "ts_cfg") == []

    # Null date -> fail-closed: 0 partitions written
    null_df = pl.DataFrame({
        "date": ["2026-12-01", None],
        "symbol": ["000001.SZ", "600000.SH"],
        "val": [1.0, 2.0],
    })
    with pytest.raises(HTTPException) as exc5:
        await ext_api.upload_data(_request(tmp_path), "ts_cfg", _parquet_upload(null_df), date_col="date")
    assert exc5.value.status_code == 400
    assert _partitions(tmp_path, "ts_cfg") == []

    # Empty parquet with date_col -> 400
    empty_df = pl.DataFrame(schema={"date": pl.Date, "symbol": pl.Utf8, "val": pl.Float64})
    with pytest.raises(HTTPException) as exc6:
        await ext_api.upload_data(_request(tmp_path), "ts_cfg", _parquet_upload(empty_df), date_col="date")
    assert exc6.value.status_code == 400
    assert _partitions(tmp_path, "ts_cfg") == []
