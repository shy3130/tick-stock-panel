"""标的维表取数与完整性校验 (#602 复核阻断项)。

覆盖:
- 声明式源的 field_map(code→symbol) 与股票筛选, 试拉/同步同口径
- 涨跌停价只接受能确认属于目标交易日的值
- 完整性按有效股票数 + 交易所覆盖判断, 不是简单总行数
- 维表源独立选路、首源空响应继续、全部为空回退 TickFlow
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest

from app.services import instrument_sync as isync

TODAY = "2026-12-04"


def _flat_rows(n_sh: int = 3200, n_sz: int = 2000, n_bj: int = 400, *, type_: str = "stock"):
    rows = []
    for i in range(n_sh):
        rows.append({"symbol": f"60{i:04d}.SH", "name": f"沪{i}", "code": f"60{i:04d}",
                     "exchange": "SH", "region": "CN", "type": type_})
    for i in range(n_sz):
        rows.append({"symbol": f"00{i:04d}.SZ", "name": f"深{i}", "code": f"00{i:04d}",
                     "exchange": "SZ", "region": "CN", "type": type_})
    for i in range(n_bj):
        rows.append({"symbol": f"83{i:04d}.BJ", "name": f"京{i}", "code": f"83{i:04d}",
                     "exchange": "BJ", "region": "CN", "type": type_})
    return rows


# ---------- flatten 形态兼容 ----------

def test_flatten_accepts_sdk_ext_shape():
    rows = isync._flatten_instruments([{
        "symbol": "600000.SH", "name": "浦发银行", "code": "600000",
        "exchange": "SH", "region": "CN", "type": "stock",
        "ext": {"total_shares": 2.9e10, "float_shares": 2.9e10, "tick_size": 0.01},
    }], current_limits=False)
    assert rows[0]["total_shares"] == 2.9e10
    assert rows[0]["tick_size"] == 0.01


def test_flatten_accepts_mapped_flat_shape():
    """声明式源经 field_map 后字段在顶层, 不再有 ext。"""
    rows = isync._flatten_instruments([{
        "symbol": "600000.SH", "name": "浦发银行", "code": "600000",
        "exchange": "SH", "region": "CN", "type": "stock",
        "total_shares": 2.9e10, "float_shares": 2.9e10,
    }], current_limits=False)
    assert rows[0]["symbol"] == "600000.SH"
    assert rows[0]["float_shares"] == 2.9e10


# ---------- 涨跌停交易日校验 ----------

@pytest.mark.parametrize("row_date,expected", [
    (TODAY, 11.0),          # 当日: 保留
    ("2026-12-03", None),   # 上一交易日: 置空, 回退既有计算规则
    (None, None),           # 缺日期: 无法确认, 置空
])
def test_limit_price_requires_target_trade_date(row_date, expected):
    item = {
        "symbol": "600000.SH", "exchange": "SH", "type": "stock",
        "ext": {"limit_up": 11.0, "limit_down": 9.0},
    }
    if row_date:
        item["limit_date"] = row_date
    row = isync._flatten_instruments([item], current_limits=True, limit_date=TODAY)[0]
    assert row["limit_up"] == expected
    assert row["limit_down"] == (9.0 if expected else None)


def test_flat_limit_price_with_date_field_is_kept():
    row = isync._flatten_instruments([{
        "symbol": "600000.SH", "exchange": "SH", "type": "stock",
        "limit_up": 11.0, "limit_down": 9.0, "trade_date": TODAY,
    }], current_limits=True, limit_date=TODAY)[0]
    assert row["limit_up"] == 11.0


# ---------- 完整性: 有效股票 + 交易所覆盖 ----------

def test_coverage_accepts_full_market():
    assert isync._coverage_error(_flat_rows()) is None


def test_coverage_rejects_partial_rows():
    reason = isync._coverage_error(_flat_rows(n_sh=2000, n_sz=826, n_bj=0))
    assert reason and "3000" in reason


def test_coverage_rejects_missing_exchange_despite_row_count():
    """行数超过 3000 但缺整个交易所 —— 旧实现会误判为完整。"""
    rows = _flat_rows(n_sh=4000, n_sz=3000, n_bj=0)
    assert len(rows) > 3000
    reason = isync._coverage_error(rows)
    assert reason and "BJ" in reason


def test_coverage_ignores_non_stock_rows():
    rows = _flat_rows(n_sh=100, n_sz=100, n_bj=0) + [
        {"symbol": f"51{i:04d}.SH", "exchange": "SH", "type": "etf"} for i in range(5000)
    ]
    reason = isync._coverage_error(rows)
    assert reason and "有效股票" in reason


# ---------- 选源与空响应回退 ----------

def _patch_sources(monkeypatch, *, preferred: str, providers: dict, declared: list[str]):
    from app.data_providers import custom as custom_sources

    monkeypatch.setattr(
        "app.services.preferences.get_instruments_data_provider", lambda: preferred
    )
    monkeypatch.setattr(custom_sources, "is_custom_provider", lambda n: n in providers)
    monkeypatch.setattr(
        custom_sources, "list_sources",
        lambda: [{"name": n, "datasets": ["instruments"]} for n in declared],
    )
    monkeypatch.setattr(custom_sources, "get_provider", lambda n: providers[n])


def _provider(items=None, error=None):
    def get_instruments(_asset_type="stock"):
        if error:
            raise error
        return items

    return SimpleNamespace(get_instruments=get_instruments)


def test_preferred_source_wins(monkeypatch):
    _patch_sources(
        monkeypatch, preferred="tdxapi",
        providers={"tdxapi": _provider(_flat_rows(n_sh=10, n_sz=10, n_bj=1)),
                   "other": _provider([{"symbol": "000001.SZ", "exchange": "SZ"}])},
        declared=["tdxapi", "other"],
    )
    rows = isync._fetch_instruments_via_provider()
    assert rows and rows[0]["exchange"] == "SH"


def test_empty_first_source_falls_through(monkeypatch):
    _patch_sources(
        monkeypatch, preferred="empty",
        providers={"empty": _provider([]), "tdxapi": _provider(_flat_rows(n_sh=2, n_sz=2, n_bj=1))},
        declared=["empty", "tdxapi"],
    )
    rows = isync._fetch_instruments_via_provider()
    assert rows and len(rows) == 5


def test_error_then_success(monkeypatch):
    _patch_sources(
        monkeypatch, preferred="broken",
        providers={"broken": _provider(error=RuntimeError("boom")),
                   "tdxapi": _provider(_flat_rows(n_sh=2, n_sz=2, n_bj=1))},
        declared=["broken", "tdxapi"],
    )
    assert isync._fetch_instruments_via_provider()


def test_all_sources_empty_returns_none(monkeypatch):
    _patch_sources(
        monkeypatch, preferred="empty",
        providers={"empty": _provider([]), "other": _provider(None)},
        declared=["empty", "other"],
    )
    assert isync._fetch_instruments_via_provider() is None


def test_non_stock_only_response_falls_through(monkeypatch):
    """只返回 ETF/指数的源视为无有效股票, 继续下一个。"""
    _patch_sources(
        monkeypatch, preferred="funds",
        providers={
            "funds": _provider([{"symbol": "510300.SH", "exchange": "SH", "type": "etf"}]),
            "tdxapi": _provider(_flat_rows(n_sh=2, n_sz=2, n_bj=1)),
        },
        declared=["funds", "tdxapi"],
    )
    rows = isync._fetch_instruments_via_provider()
    assert rows and all(r["type"] == "stock" for r in rows)


# ---------- 无效响应不覆盖旧表 ----------

def _seed(path: Path) -> None:
    out = path / "instruments"
    out.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"symbol": ["600000.SH"], "name": ["浦发银行"]}).write_parquet(
        out / "instruments.parquet"
    )


def test_incomplete_sync_keeps_existing_table(tmp_path, monkeypatch):
    _seed(tmp_path)
    before = (tmp_path / "instruments" / "instruments.parquet").read_bytes()
    monkeypatch.setattr(isync, "_fetch_instruments_via_provider", lambda: _flat_rows(n_sh=2000, n_sz=800, n_bj=0))
    assert isync.sync_instruments(tmp_path) == 0
    assert (tmp_path / "instruments" / "instruments.parquet").read_bytes() == before


def test_complete_sync_writes_table(tmp_path, monkeypatch):
    _seed(tmp_path)
    monkeypatch.setattr(isync, "_fetch_instruments_via_provider", lambda: _flat_rows())
    assert isync.sync_instruments(tmp_path) > 3000
    df = pl.read_parquet(tmp_path / "instruments" / "instruments.parquet")
    assert set(df["exchange"].unique()) == {"SH", "SZ", "BJ"}


# ---------- provider 取数: field_map 与股票筛选 (试拉/同步同口径) ----------

def test_provider_get_instruments_applies_field_map_and_stock_filter():
    import httpx
    from tivelo_data.http.config import CustomSourceConfig, DatasetConfig

    from app.data_providers.custom.provider import GenericHTTPProvider

    config = CustomSourceConfig(
        name="tdxapi",
        display_name="自建行情",
        datasets={
            "instruments": DatasetConfig(
                url="https://quote.example/api/instruments",
                response_path="data",
                # 源用 code/security_type 命名, 必须映射成 symbol/type 才能入库
                field_map={
                    "code": "symbol", "name": "name",
                    "exchange": "exchange", "security_type": "type",
                },
            ),
        },
    )
    provider = GenericHTTPProvider(config)
    payload = {"data": [
        {"code": "600000.SH", "name": "浦发银行", "exchange": "SH", "security_type": "stock"},
        {"code": "510300.SH", "name": "300ETF", "exchange": "SH", "security_type": "etf"},
    ]}
    provider._client = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    )

    rows = provider.get_instruments("stock")
    assert rows is not None and len(rows) == 1
    assert rows[0]["symbol"] == "600000.SH"
    assert rows[0]["type"] == "stock"
