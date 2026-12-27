"""标的维表同步: provider 不提供股本时不覆盖已有值。

回归背景: 部分行情源的 get_instruments 只返回代码/名称/市场/类型, 没有
股本与交易规则字段。旧实现整表覆盖后 float_shares/total_shares 变 null,
enriched 的 turnover_rate 随之全空, 依赖换手率与流通市值的策略 (起爆/5连阳)
直接筛出 0 只 —— 同一个策略换数据源结果就不同。
"""
from __future__ import annotations

from pathlib import Path

import polars as pl
import pytest

from app.services import instrument_sync as isync


@pytest.fixture(autouse=True)
def _relax_coverage_gate(monkeypatch):
    """这些用例只关心字段补全, 用少量行构造; 完整性门禁在 test_instrument_sync_coverage 覆盖。

    只下调全市场唯一代码下限: 样本 (600000.SH / 000001.SZ / 301999.SZ / 920001.BJ)
    本身已覆盖三市与深市 00/30 两段, 结构校验照常生效。
    """
    monkeypatch.setattr(isync, "_MIN_VALID_ROWS", 0)


def _write_existing(data_dir: Path) -> None:
    out = data_dir / "instruments"
    out.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": ["600000.SH", "000001.SZ"],
        "name": ["浦发银行", "平安银行"],
        "code": ["600000", "000001"],
        "exchange": ["SH", "SZ"],
        "region": ["CN", "CN"],
        "type": ["stock", "stock"],
        "listing_date": ["1999-11-10", "1991-04-03"],
        "total_shares": [2.9e10, 1.9e10],
        "float_shares": [2.9e10, 1.9e10],
        "tick_size": [0.01, 0.01],
        "limit_up": [11.0, 12.0],
        "limit_down": [9.0, 10.0],
    }).write_parquet(out / "instruments.parquet")


def _provider_rows() -> list[dict]:
    """模拟只提供标识字段的行情源 (无股本/交易规则)。"""
    return [
        {
            "symbol": s, "name": s, "code": s.split(".")[0],
            "exchange": s.split(".")[1], "region": "CN", "type": "stock",
        }
        for s in ("600000.SH", "000001.SZ", "301999.SZ", "920001.BJ")
    ]


def _provide(monkeypatch, rows):
    """把维表候选源固定成给定行(插件/声明式源路径, 不请求 TickFlow)。"""
    monkeypatch.setattr(isync, "_fetch_instruments_via_provider", lambda: rows)


def test_share_fields_restored_from_existing_table(tmp_path, monkeypatch) -> None:
    _write_existing(tmp_path)
    _provide(monkeypatch, _provider_rows())

    assert isync.sync_instruments(tmp_path) == 4

    df = pl.read_parquet(tmp_path / "instruments" / "instruments.parquet")
    by_symbol = {r["symbol"]: r for r in df.to_dicts()}
    assert by_symbol["600000.SH"]["float_shares"] == pytest.approx(2.9e10)
    assert by_symbol["600000.SH"]["total_shares"] == pytest.approx(2.9e10)
    assert by_symbol["600000.SH"]["tick_size"] == pytest.approx(0.01)
    assert by_symbol["000001.SZ"]["float_shares"] == pytest.approx(1.9e10)


def test_new_symbol_keeps_null_shares_instead_of_faking(tmp_path, monkeypatch) -> None:
    """新上市标的没有历史值 → 保持 null, 不伪造股本。"""
    _write_existing(tmp_path)
    _provide(monkeypatch, _provider_rows())

    isync.sync_instruments(tmp_path)

    df = pl.read_parquet(tmp_path / "instruments" / "instruments.parquet")
    new = df.filter(pl.col("symbol") == "301999.SZ")
    assert new.height == 1
    assert new["float_shares"][0] is None
    assert new["total_shares"][0] is None


def test_provider_fields_win_when_present(tmp_path, monkeypatch) -> None:
    """provider 自带股本时以 provider 为准 (不复用旧值)。"""
    _write_existing(tmp_path)
    rows = _provider_rows()
    rows[0]["ext"] = {"float_shares": 1.0e9, "total_shares": 2.0e9}
    _provide(monkeypatch, rows)

    isync.sync_instruments(tmp_path)

    df = pl.read_parquet(tmp_path / "instruments" / "instruments.parquet")
    assert df["float_shares"][0] == pytest.approx(1.0e9)
    assert df["total_shares"][0] == pytest.approx(2.0e9)


def test_no_existing_table_is_tolerated(tmp_path, monkeypatch) -> None:
    """首次同步且无历史维表: 不报错, 字段保持 null。"""
    _provide(monkeypatch, _provider_rows())

    assert isync.sync_instruments(tmp_path) == 4

    df = pl.read_parquet(tmp_path / "instruments" / "instruments.parquet")
    assert df["float_shares"][0] is None


def test_partial_provider_fields_filled_per_row(tmp_path, monkeypatch) -> None:
    """provider 只给部分标的股本时, 也要逐行补全 (不能整列跳过)。"""
    _write_existing(tmp_path)
    rows = _provider_rows()
    rows[0]["ext"] = {"float_shares": 5.0e8, "total_shares": 6.0e8}
    _provide(monkeypatch, rows)

    isync.sync_instruments(tmp_path)

    df = pl.read_parquet(tmp_path / "instruments" / "instruments.parquet")
    by_symbol = {r["symbol"]: r for r in df.to_dicts()}
    assert by_symbol["600000.SH"]["float_shares"] == pytest.approx(5.0e8)
    assert by_symbol["000001.SZ"]["float_shares"] == pytest.approx(1.9e10)


@pytest.mark.parametrize("missing_name", [None, "", "   "])
def test_sync_preserves_known_names_when_provider_has_blanks(tmp_path, monkeypatch, missing_name):
    _write_existing(tmp_path)
    rows = _provider_rows()
    rows[0]["name"] = missing_name
    rows[1]["name"] = "更新后的名称"
    _provide(monkeypatch, rows)

    isync.sync_instruments(tmp_path)

    result = pl.read_parquet(tmp_path / "instruments/instruments.parquet")
    assert result["name"].to_list() == ["浦发银行", "更新后的名称", "301999.SZ", "920001.BJ"]


def test_daily_price_limits_are_not_inherited_from_old_metadata(tmp_path, monkeypatch):
    _write_existing(tmp_path)
    _provide(monkeypatch, _provider_rows())

    isync.sync_instruments(tmp_path)
    row = pl.read_parquet(tmp_path / "instruments/instruments.parquet").row(0, named=True)
    assert row["float_shares"] == pytest.approx(2.9e10)
    assert row["limit_up"] is None
    assert row["limit_down"] is None


@pytest.mark.parametrize(("mode", "current_limits"), [("none", False), ("free", False), ("api_key", True)])
def test_only_paid_metadata_can_supply_todays_price_limits(tmp_path, monkeypatch, mode, current_limits):
    from types import SimpleNamespace

    from app.tickflow import client

    item = {"symbol": "002172.SZ", "name": "澳洋健康", "limit_date": isync.cn_today().isoformat(),
            "ext": {
        "limit_up": 6.50, "limit_down": 5.32, "float_shares": 765140730.0,
    }}
    markets = {"SH": [{"symbol": "600000.SH"}], "SZ": [item, {"symbol": "300750.SZ"}], "BJ": [{"symbol": "920001.BJ"}]}
    monkeypatch.setattr(isync, "_fetch_instruments_via_provider", lambda: None)
    monkeypatch.setattr(isync, "get_client", lambda: SimpleNamespace(
        exchanges=SimpleNamespace(get_instruments=lambda ex, **kwargs: markets[ex]),
    ))
    monkeypatch.setattr(client, "current_mode", lambda: mode)
    isync.sync_instruments(tmp_path)
    df = pl.read_parquet(tmp_path / "instruments/instruments.parquet")
    row = df.filter(pl.col("symbol") == "002172.SZ").row(0, named=True)
    assert row["limit_up"] == (6.50 if current_limits else None)
    assert row["limit_down"] == (5.32 if current_limits else None)
    assert row["float_shares"] == 765140730.0
