"""四池构建测试 — 合成数据覆盖解析规则、评分、财务公式与容错路径。"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import polars as pl
import pytest

from app.services import pools_builder as pb


def _write_pool_codes(path: Path, data: dict) -> Path:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _write_entry_records(path: Path, data: dict) -> Path:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _make_enriched(data_dir: Path, symbols: dict[str, list[float]], streaks: dict[str, list[int]]):
    dates = [date(2026, 1, d) for d in range(4, 11)]  # 7 个交易日
    for sym, closes in symbols.items():
        for i, d in enumerate(dates):
            part = data_dir / "kline_daily_enriched" / f"date={d.isoformat()}" / "part.parquet"
            part.parent.mkdir(parents=True, exist_ok=True)
            df = pl.DataFrame({
                "symbol": [sym],
                "date": [d],
                "raw_close": [closes[i]],
                "consecutive_limit_ups": [streaks.get(sym, [0] * 7)[i]],
            })
            if part.exists():
                old = pl.read_parquet(part)
                df = pl.concat([old, df])
            df.write_parquet(part)


def _make_financials(data_dir: Path):
    fin = data_dir / "financials"
    for sub in ("balance_sheet", "income", "shares", "metrics"):
        (fin / sub).mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": ["600001.SH", "000001.SZ"],
        "report_date": [date(2026, 9, 30), date(2026, 9, 30)],
        "debt_ratio": [80.0, 30.0],
    }).write_parquet(fin / "balance_sheet" / "part.parquet")
    pl.DataFrame({
        "symbol": ["600001.SH"] * 3,
        "report_date": [date(2025, 6, 30), date(2025, 12, 31), date(2026, 6, 30)],
        "net_profit": [50.0, 100.0, 70.0],
        "net_profit_attrib": [50.0, 100.0, 70.0],
    }).write_parquet(fin / "income" / "part.parquet")
    pl.DataFrame({
        "symbol": ["600001.SH", "000001.SZ"],
        "as_of_date": [date(2026, 1, 1), date(2026, 1, 1)],
        "total_shares": [100_000_000, 200_000_000],
        "float_shares": [100_000_000, 200_000_000],
    }).write_parquet(fin / "shares" / "part.parquet")
    pl.DataFrame({"symbol": ["600001.SH"]}).write_parquet(fin / "metrics" / "part.parquet")


def _make_concepts(data_dir: Path):
    (data_dir / "ext_data" / "ext_gn_ths").mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": ["600001.SH", "600001.SH", "000001.SZ", "600999.SH", "600998.SH", "600997.SH"],
        "所属概念": ["概念X", "概念Z", "概念Z", "概念X", "概念X", "概念Z"],
        "股票简称": ["测试A", "测试A", "测试B", "场外甲", "场外乙", "场外丙"],
    }).write_parquet(data_dir / "ext_data" / "ext_gn_ths" / "part.parquet")


@pytest.fixture()
def workspace(tmp_path: Path) -> Path:
    _make_enriched(
        tmp_path,
        symbols={
            "600001.SH": [8.0, 8.5, 9.0, 9.5, 9.09, 10.0, 11.0],
            "000001.SZ": [10.0, 10.0, 10.0, 10.0, 10.0, 10.0, 10.5],
            "600999.SH": [5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0],
            "600998.SH": [3.0, 3.3, 3.3, 3.3, 3.3, 3.3, 3.63],
            "600997.SH": [7.0, 7.0, 7.0, 7.0, 7.0, 7.0, 7.0],
        },
        streaks={
            "600001.SH": [0, 0, 0, 0, 0, 1, 2],
            "600998.SH": [0, 1, 0, 0, 0, 0, 1],
        },
    )
    _make_financials(tmp_path)
    _make_concepts(tmp_path)
    _write_pool_codes(tmp_path / "pools.json", {
        "测试池": ["600001", "000001", "300001"],
        "_生成时间": "2026-01-10 16:00:00",
    })
    _write_entry_records(tmp_path / "entries.json", {
        "_说明": "x",
        "测试池": {
            "600001": {"name": "记录A", "in_date": "2026-01-04", "in_price": 10.0,
                       "out_date": None, "out_price": None},
        },
    })
    return tmp_path


def test_load_pools_parses_lists_and_metadata(tmp_path: Path):
    p = _write_pool_codes(tmp_path / "pools.json", {
        "持仓": ["000711"],
        "_融合池": ["000415", "002290"],
        "一池题材": ["000595", "000819"],
        "_生成时间": "2026-11-13 16:30:40",
    })
    result = pb.load_pools(pools_path=p, use_cache=False)
    assert result["generated_at"] == "2026-11-13 16:30:40"
    names = [x["name"] for x in result["pools"]]
    assert names == ["一池题材", "融合池", "持仓"]  # 展示顺序 + 去前导下划线
    assert result["pools"][1]["symbols"] == ["000415", "002290"]


def test_load_pools_missing_file_returns_empty(tmp_path: Path):
    result = pb.load_pools(pools_path=tmp_path / "nope.json", use_cache=False)
    assert result == {"pools": [], "generated_at": None}


def test_load_pools_empty_pool_skipped(tmp_path: Path):
    p = _write_pool_codes(tmp_path / "pools.json", {"空池": [], "有池": ["600001"]})
    result = pb.load_pools(pools_path=p, use_cache=False)
    assert [x["name"] for x in result["pools"]] == ["有池"]


def test_build_rows_fields_and_scoring(workspace: Path):
    res = pb.build_pool_rows(
        "测试池", workspace,
        pools_path=workspace / "pools.json",
        entry_path=workspace / "entries.json",
        use_cache=False,
    )
    assert res["generated_at"] == "2026-01-10 16:00:00"
    assert res["latest_trade_date"] == "2026-01-10"
    rows = {r["symbol"]: r for r in res["rows"]}
    assert set(rows) == {"600001", "000001", "300001"}

    a = rows["600001"]
    assert a["full_symbol"] == "600001.SH"
    assert a["entry_price"] == 10.0
    assert a["pct_from_entry"] == pytest.approx(10.0)  # 11.0 / 10.0 - 1
    assert a["change_pct"] == pytest.approx(10.0, rel=1e-6)
    assert a["consecutive_limit_ups"] == 2
    assert a["name"] == "记录A"  # 入池记录名优先
    assert a["has_fin"] is True
    assert a["concepts"][0] == "概念X"  # 热度 2/3 排最前
    assert "概念Z" in a["concepts"]

    b = rows["000001"]
    assert b["entry_price"] is None  # 缺记录禁造数
    assert b["pct_from_entry"] is None
    assert b["name"] == "测试B"
    assert b["has_fin"] is True

    c = rows["300001"]
    assert c["full_symbol"] == "300001.SZ"
    assert c["has_fin"] is False  # 无任何财务行
    assert c["latest_close"] is None

    scores = [r["score"] for r in res["rows"]]
    assert all(0 <= s <= 100 for s in scores)
    assert len(set(scores)) > 1  # 分布非单值
    assert a["score"] > b["score"]  # 涨停+连板+热概念 > 平稳票


def test_build_rows_empty_enriched_tolerant(tmp_path: Path):
    _write_pool_codes(tmp_path / "pools.json", {"测试池": ["600001"]})
    res = pb.build_pool_rows(
        "测试池", tmp_path,
        pools_path=tmp_path / "pools.json",
        entry_path=tmp_path / "nope.json",
        use_cache=False,
    )
    assert res["rows"] == [{
        "symbol": "600001",
        "full_symbol": "600001.SH",
        "name": None,
        "entry_price": None,
        "latest_close": None,
        "pct_from_entry": None,
        "change_pct": None,
        "consecutive_limit_ups": None,
        "has_fin": False,
        "concepts": [],
        "score": 0.0,
    }]
    assert res["latest_trade_date"] is None


def test_unknown_pool_raises_keyerror(workspace: Path):
    with pytest.raises(KeyError):
        pb.build_pool_rows("不存在", workspace, use_cache=False)


def test_financial_ttm_and_yoy(workspace: Path):
    metrics, has_fin = pb._financial_metrics(
        workspace, {"600001.SH": 11.0}, use_cache=False,
    )
    assert "600001.SH" in has_fin and "000001.SZ" in has_fin
    m = metrics["600001.SH"]
    # TTM = 年报100 + 最新YTD70 - 去年同期50 = 120; PE = 11*1e8/120
    assert m["pe_ttm"] == pytest.approx(11.0 * 100_000_000 / 120)
    assert m["profit_yoy"] == pytest.approx(40.0)  # (70-50)/50
    assert m["debt_ratio"] == pytest.approx(80.0)


def test_weighted_renormalization():
    weights = {"a": 0.6, "b": 0.4}
    # 缺 a → 在 b 上重新归一
    assert pb._weighted({"a": None, "b": 0.5}, weights) == pytest.approx(0.5)
    # 全缺 → 0, 不造数
    assert pb._weighted({"a": None, "b": None}, weights) == 0.0
    # 正常加权
    assert pb._weighted({"a": 1.0, "b": 0.0}, weights) == pytest.approx(0.6)


def test_to_full_symbol():
    assert pb._to_full_symbol("600001") == "600001.SH"
    assert pb._to_full_symbol("000001") == "000001.SZ"
    assert pb._to_full_symbol("300001") == "300001.SZ"
    assert pb._to_full_symbol("830001") == "830001.BJ"
    assert pb._to_full_symbol("510300") == "510300.SH"
    assert pb._to_full_symbol("159915") == "159915.SZ"
