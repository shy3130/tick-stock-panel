"""concepts_provider 测试 — THS 主源 + 东财兜底链路 (含改名回退语义)。"""
from __future__ import annotations

import polars as pl

from app.services import concepts_provider as cp


def _write_pairs(path, rows, names=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    df = pl.DataFrame(
        {
            "symbol": [r[0] for r in rows],
            "code": [r[1] for r in rows],
            "股票代码": [r[0][:6] for r in rows],
            "股票简称": [r[2] for r in rows],
            "所属概念": [r[3] for r in rows],
        }
        if not names
        else {
            "symbol": [r[0] for r in rows],
            "股票简称": [r[1] for r in rows],
        }
    )
    df.write_parquet(path)
    return path


def _ths_path(data_dir):
    return data_dir / "ext_data" / "ext_gn_ths" / "part.parquet"


def _em_path(data_dir):
    return data_dir / "ext_data" / "ext_gn_ths" / "part.parquet.bak_slist_1115"


def test_ths_primary_and_resolve(tmp_path):
    _write_pairs(_ths_path(tmp_path), [("600519.SH", "309001", "贵州茅台", "白酒")])
    assert cp.resolve_active_gn_parquet(tmp_path) == _ths_path(tmp_path)
    df = cp.load_concept_map(tmp_path)
    assert df.height == 1 and df["所属概念"][0] == "白酒"


def test_fallback_when_ths_missing(tmp_path):
    _write_pairs(_em_path(tmp_path), [("000711.SZ", "BK0500", "京基智农", "猪肉")])
    assert cp.resolve_active_gn_parquet(tmp_path) == _em_path(tmp_path)
    df = cp.load_concept_map(tmp_path)
    assert df.height == 1 and df["所属概念"][0] == "猪肉"


def test_per_symbol_gap_fill(tmp_path):
    # THS 有 A/B, 东财有 B(概念不同)/C → B 用 THS, C 由东财补
    _write_pairs(_ths_path(tmp_path), [
        ("600519.SH", "309001", "贵州茅台", "白酒"),
        ("000001.SZ", "309002", "平安银行", "银行"),
    ])
    _write_pairs(_em_path(tmp_path), [
        ("000001.SZ", "BK0549", "平安银行", "深圳特区"),
        ("300750.SZ", "BK0500", "宁德时代", "动力电池"),
    ])
    df = cp.load_concept_map(tmp_path).sort("symbol")
    got = {(r["symbol"], r["所属概念"]) for r in df.to_dicts()}
    assert got == {("600519.SH", "白酒"), ("000001.SZ", "银行"), ("300750.SZ", "动力电池")}


def test_both_missing_empty(tmp_path):
    assert cp.resolve_active_gn_parquet(tmp_path) is None
    assert cp.load_concept_map(tmp_path).is_empty()
    assert cp.load_symbol_names(tmp_path) == {}


def test_corrupt_ths_falls_back(tmp_path):
    _ths_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    _ths_path(tmp_path).write_bytes(b"not a parquet")
    _write_pairs(_em_path(tmp_path), [("000711.SZ", "BK0500", "京基智农", "猪肉")])
    assert cp.resolve_active_gn_parquet(tmp_path) == _ths_path(tmp_path)
    df = cp.load_concept_map(tmp_path)
    assert df.height == 1 and df["所属概念"][0] == "猪肉"


def test_symbol_names_ths_overrides(tmp_path):
    _ths_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"symbol": ["600519.SH"], "股票简称": ["贵州茅台"]}).write_parquet(_ths_path(tmp_path))
    _write_pairs(_em_path(tmp_path), [
        ("600519.SH", "BK0500", "茅台 A", "白酒"),
        ("000711.SZ", "BK0500", "京基智农", "猪肉"),
    ])
    names = cp.load_symbol_names(tmp_path)
    assert names == {"600519.SH": "贵州茅台", "000711.SZ": "京基智农"}
