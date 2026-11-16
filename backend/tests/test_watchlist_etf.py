"""ETF 进自选股 — asset_type 存储 / API 全链 / 日K资产隔离 / 评分跳过。

覆盖任务验收第 2/4 条: 自选 510300 增删查 + 四池/日K链路读到 etf 直接跳过。
"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import polars as pl
import pytest
from app.services import watchlist
from app.tickflow.repository import DataStore, KlineRepository
from fastapi import FastAPI
from fastapi.testclient import TestClient

ETF = "510300.SH"
STOCK = "600000.SH"


@pytest.fixture()
def repo(tmp_path, monkeypatch) -> KlineRepository:
    # settings.data_dir → tmp: API 层的 watchlist 服务读写必须与真实数据隔离
    from app import config as app_config
    from app.services import preferences

    monkeypatch.setattr(app_config.settings, "data_dir", tmp_path)
    preferences._invalidate_cache()
    r = KlineRepository(DataStore(tmp_path))
    r.save_etf_instruments(pl.DataFrame({"symbol": [ETF], "name": ["沪深300ETF华泰柏瑞"]}))
    return r


# ── 1. service: asset_type 存储与向后兼容 ──────────────────────────

def test_add_with_etf_asset_type_and_readd_keeps_type(tmp_path, monkeypatch):
    monkeypatch.setattr(watchlist, "_path", lambda: tmp_path / "watchlist.parquet")
    watchlist.add(ETF, asset_type="etf")
    rows = watchlist.list_symbols()
    assert [r["asset_type"] for r in rows] == ["etf"]
    # 重复添加不带 asset_type: 保留既有 etf 标记
    watchlist.add(ETF)
    assert watchlist.list_symbols()[0]["asset_type"] == "etf"
    # 显式覆盖回 stock
    watchlist.add(ETF, asset_type="stock")
    assert watchlist.list_symbols()[0]["asset_type"] == "stock"


def test_legacy_parquet_without_asset_type_reads_as_stock(tmp_path, monkeypatch):
    legacy = tmp_path / "watchlist.parquet"
    pl.DataFrame({
        "symbol": [STOCK],
        "added_at": ["2026-01-01T00:00:00"],
        "note": [""],
        "group_ids": [["g1"]],
    }).write_parquet(legacy)
    monkeypatch.setattr(watchlist, "_path", lambda: legacy)
    rows = watchlist.list_symbols()
    assert rows[0]["asset_type"] == "stock"
    # 旧 schema 文件照常可增删
    watchlist.add(ETF, asset_type="etf")
    watchlist.remove(STOCK)
    rest = watchlist.list_symbols()
    assert [r["symbol"] for r in rest] == [ETF]


def test_invalid_asset_type_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(watchlist, "_path", lambda: tmp_path / "watchlist.parquet")
    with pytest.raises(ValueError):
        watchlist.add(ETF, asset_type="index")


# ── 2. API 全链: 添加/查询/删除 510300 ─────────────────────────────

def _api_client(repo: KlineRepository) -> TestClient:
    from app.api import watchlist as watchlist_api

    app = FastAPI()
    app.include_router(watchlist_api.router)
    app.state.repo = repo
    return TestClient(app)


def test_api_watchlist_etf_add_list_remove(repo):
    client = _api_client(repo)
    resp = client.post("/api/watchlist", json={"symbol": ETF, "asset_type": "etf"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["symbols"][0]["asset_type"] == "etf"
    # 列表回读
    listed = client.get("/api/watchlist").json()["symbols"]
    assert any(r["symbol"] == ETF and r["asset_type"] == "etf" for r in listed)
    # 非法 asset_type → 400
    # pydantic Literal 校验拒绝非法值 (422), service 层兜底 400
    assert client.post("/api/watchlist", json={"symbol": ETF, "asset_type": "bond"}).status_code in (400, 422)
    # 删除
    resp = client.delete(f"/api/watchlist/{ETF}")
    assert resp.status_code == 200
    assert client.get("/api/watchlist").json()["symbols"] == []


# ── 3. 日K批量同步资产拆分: ETF 不落 kline_daily ───────────────────

def test_daily_batch_routes_etf_to_etf_storage(repo, monkeypatch):
    from app.services import kline_sync

    def fake_provider_factory(name: str):
        class _FakeProvider:
            def get_daily(self, symbols, start_time, end_time, on_chunk_done=None, **kwargs):
                day = date(2026, 11, 13)
                return pl.DataFrame({
                    "symbol": symbols,
                    "date": [day] * len(symbols),
                    "open": [1.0] * len(symbols),
                    "high": [1.1] * len(symbols),
                    "low": [0.9] * len(symbols),
                    "close": [1.05] * len(symbols),
                    "volume": [100.0] * len(symbols),
                    "amount": [105.0] * len(symbols),
                })

        # 类体不参与闭包, name 需在类外绑定
        _FakeProvider.name = name
        return _FakeProvider()

    from app.data_providers import custom as custom_sources

    monkeypatch.setattr(kline_sync.preferences, "get_daily_data_provider", lambda: "fake_src")
    monkeypatch.setattr(custom_sources, "provider_has_dataset", lambda name, ds: ds == "daily")
    monkeypatch.setattr(custom_sources, "get_provider", fake_provider_factory)

    written = kline_sync.sync_and_persist_daily_batch(
        [STOCK, ETF], repo, kline_sync.CapabilitySet(),
        start_date=None, end_date=None,
    )
    assert written == 2
    etf_rows = pl.read_parquet(repo.store.data_dir / "kline_etf_daily" / "date=2026-11-13")
    stock_rows = pl.read_parquet(repo.store.data_dir / "kline_daily" / "date=2026-11-13")
    assert etf_rows["symbol"].to_list() == [ETF]
    assert stock_rows["symbol"].to_list() == [STOCK]


# ── 4. 四池评分链路跳过 ETF ────────────────────────────────────────

def test_pool_rows_skip_etf_symbols(tmp_path: Path):
    from app.services import pools_builder as pb

    dates = [date(2026, 1, d) for d in range(4, 11)]
    for sym in (STOCK, ETF):
        for d in dates:
            part = tmp_path / "kline_daily_enriched" / f"date={d.isoformat()}" / "part.parquet"
            part.parent.mkdir(parents=True, exist_ok=True)
            df = pl.DataFrame({
                "symbol": [sym], "date": [d], "raw_close": [10.0],
                "consecutive_limit_ups": [0],
            })
            if part.exists():
                df = pl.concat([pl.read_parquet(part), df])
            df.write_parquet(part)
    (tmp_path / "pools.json").write_text(
        json.dumps({"测试池": ["600000", "510300"]}, ensure_ascii=False), encoding="utf-8")

    res = pb.build_pool_rows(
        "测试池", tmp_path,
        pools_path=tmp_path / "pools.json",
        entry_path=tmp_path / "nope.json",
        use_cache=False,
        etf_symbols={ETF},
    )
    # rows.symbol 是 SOT 池的裸码口径, full_symbol 是补全后缀
    symbols = [(r["symbol"], r["full_symbol"]) for r in res["rows"]]
    assert ("600000", STOCK) in symbols
    assert all(full != ETF for _, full in symbols) and "510300" not in {s for s, _ in symbols}


# ── 5. 兜底源字段映射 ──────────────────────────────────────────────

def test_etf_quote_hub_mapping_and_timestamp():
    from app.services import etf_quote_hub as hub

    rec = hub._map_quote({
        "name": "沪深300ETF华泰柏瑞", "price": "4.083", "prev_close": "4.114",
        "open": "4.124", "volume": "8510502", "amount": "3489035672",
        "change": "-0.031", "pct": "-0.75", "time": "20261113161447",
    }, ETF)
    assert rec["last_price"] == 4.083
    assert rec["prev_close"] == 4.114
    assert rec["change_pct"] == pytest.approx(-0.0075)
    # amount 真成交额口径 (元): 腾讯 field7 实为外盘手数, field35 第三段才是
    # 成交额 (2026-11-16 probe: data-hub tmp/probe_etf_amount_20261116.json);
    # :3021 /daily duckdb 2026-11-13 真值 3,489,035,776 元, 快照差 104 元 <0.5%
    assert rec["amount"] == pytest.approx(3_489_035_672.0)
    assert rec["timestamp"] is not None
    # 零价快照 fail-closed
    assert hub._map_quote({"price": "0", "prev_close": "1"}, ETF) is None
    assert hub._to_tencent_symbol("159915.SZ") == "sz159915"
    assert hub._to_tencent_symbol("510300") == "sh510300"


# ── 6. AI 分析对 ETF 给明确提示 ────────────────────────────────────

def test_stock_analysis_rejects_etf(repo):
    from app.api import stock_analysis as sa

    app = FastAPI()
    app.include_router(sa.router)
    app.state.repo = repo
    client = TestClient(app)
    resp = client.post("/api/stock-analysis/analyze", json={"symbol": ETF})
    assert resp.status_code == 400
    assert "ETF" in resp.json()["detail"]
    # 股票不拦 (进入流式前才可能因无数据报错; 这里只验证 400 未触发)
    assert client.post("/api/stock-analysis/analyze", json={"symbol": STOCK}).status_code != 400
