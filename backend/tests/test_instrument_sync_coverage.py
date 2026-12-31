"""标的维表取数与完整性校验 (#602 复核阻断项)。

覆盖:
- 声明式源的 field_map(code→symbol) 与股票筛选, 试拉/同步同口径
- 涨跌停价只接受能确认属于目标交易日的值
- 完整性按「归一化后的唯一有效股票代码数」+ 交易所覆盖判断, 不是行数
- 重复/冲突行确定性合并, 重复行凑数不能绕过校验(拒绝写盘且旧表不变)
- 维表源独立选路: 显式选择与自动回退分开, 首源空响应继续, 全部为空回退 TickFlow
- 试拉与同步共用全表请求(不带 symbols 过滤)、映射与股票过滤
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
        # 深市样本必须同时覆盖 00(主板) 与 30(创业板) 两段, 否则完整性校验会判残缺
        prefix = "30" if i >= n_sz * 2 // 3 else "00"
        rows.append({"symbol": f"{prefix}{i:04d}.SZ", "name": f"深{i}",
                     "code": f"{prefix}{i:04d}", "exchange": "SZ", "region": "CN",
                     "type": type_})
    for i in range(n_bj):
        rows.append({"symbol": f"83{i:04d}.BJ", "name": f"京{i}", "code": f"83{i:04d}",
                     "exchange": "BJ", "region": "CN", "type": type_})
    return rows


def _stock(symbol: str, exchange: str, name: str = "", **extra) -> dict:
    return {"symbol": symbol, "name": name, "exchange": exchange, "type": "stock", **extra}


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


# ---------- P1 复核: 重复行不能凑数绕过完整性校验 ----------

@pytest.mark.parametrize("raw,exchange,expected", [
    ("600000.SH", None, "600000.SH"),
    (" 600000.sh ", None, "600000.SH"),
    ("sh600000", None, "600000.SH"),
    ("SH.600000", None, "600000.SH"),
    ("600000sh", None, "600000.SH"),
    (600000, "SH", "600000.SH"),        # 数值列形式的代码
    (600000.0, "SZ", "600000.SZ"),       # 浮点数值列形式的代码
    ("600000", "BJ", "600000.BJ"),       # 仅六位代码, 用行内 exchange 补后缀
    ("600000", None, ""),                # 没有交易所信息 → 认不出
    ("ABC", None, ""),
    (None, "SH", ""),
])
def test_normalize_symbol(raw, exchange, expected):
    assert isync._normalize_symbol(raw, exchange) == expected


def test_duplicate_rows_reported_by_unique_code_count():
    """3500 行重复同一只股票 → 唯一代码只有 1 个, 必须判为不达标。"""
    rows = [_stock("600000.SH", "SH", "浦发银行")] * 3500
    reason = isync._coverage_error(rows)
    assert reason and "1 个" in reason


def test_coverage_counts_unique_symbols_not_rows():
    """重复行不改变判定: 同一批唯一代码重复多遍仍算同一批。"""
    rows = _flat_rows()
    assert isync._coverage_error(rows) is None
    assert isync._coverage_error(rows * 3) is None


def test_alias_spellings_of_same_symbol_are_one_stock():
    """同一只股票的多种写法只算一只, 不会把 3 只凑成 3000 行。"""
    rows = []
    for _ in range(1000):
        rows.append({"symbol": "600000.SH", "exchange": "SH", "type": "stock"})
        rows.append({"symbol": "sh600000", "exchange": "SH", "type": "stock"})
        rows.append({"symbol": "600000sh", "exchange": "SH", "type": "stock"})
    assert len(isync._unique_instrument_rows(rows, log=False)) == 1
    reason = isync._coverage_error(rows)
    assert reason and "1 个" in reason


def test_duplicate_rows_keep_the_most_complete_record():
    """同代码多行(冲突行)按「信息更完整」的优先级保留一条, 结果可预期。"""
    rows = [
        {"symbol": "600000.SH", "name": None, "exchange": "SH", "type": "stock"},
        _stock("600000.SH", "SH", "浦发银行", total_shares=2.9e10, float_shares=2.9e10),
        _stock("sh600000", "SH", "浦发银行"),
    ]
    unique = isync._unique_instrument_rows(rows, log=False)
    assert len(unique) == 1
    assert unique[0]["symbol"] == "600000.SH"
    assert unique[0]["name"] == "浦发银行"
    assert unique[0]["total_shares"] == 2.9e10


def test_duplicate_rows_tie_keeps_first_occurrence():
    """信息量相同时保留先出现的那条 —— 同一输入的输出完全确定。"""
    rows = [
        _stock("600000.SH", "SH", "先出现的名称"),
        _stock("600000.SH", "SH", "后出现的名称"),
    ]
    unique = isync._unique_instrument_rows(rows, log=False)
    assert len(unique) == 1
    assert unique[0]["name"] == "先出现的名称"


def test_dedupe_is_idempotent():
    """归一+去重后自己再跑一遍结果不变(写盘与校验两次调用必须同结果)。"""
    once = isync._unique_instrument_rows(
        _flat_rows(n_sh=10, n_sz=10, n_bj=5) * 2, log=False
    )
    twice = isync._unique_instrument_rows(once, log=False)
    assert once == twice


# ---------- 选源与空响应回退 ----------

def _patch_sources(monkeypatch, *, preferred: str, providers: dict, declared: list[str]):
    from app.data_providers import custom as custom_sources

    monkeypatch.setattr(
        "app.services.preferences.get_instruments_data_provider", lambda: preferred
    )
    monkeypatch.setattr(
        "app.services.preferences.explicit_instruments_data_provider", lambda: ""
    )
    monkeypatch.setattr(custom_sources, "is_custom_provider", lambda n: n in providers)
    monkeypatch.setattr(custom_sources, "list_plugins", lambda: [])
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


# ---------- P2 复核: 显式选择与自动回退路由 ----------

def _recording_provider(calls: list, items=None):
    """记录被调用过的源, 用于断言「实际调用了哪个源」。"""

    def get_instruments(asset_type="stock"):
        calls.append(asset_type)
        return items

    return SimpleNamespace(get_instruments=get_instruments)


def test_explicit_tickflow_never_uses_yaml_source(monkeypatch):
    """显式选 TickFlow → 不得调用声明了 instruments 的 YAML 源。"""
    calls: list = []
    _patch_sources(
        monkeypatch, preferred="tickflow",
        providers={"tdxapi": _recording_provider(calls, _flat_rows(n_sh=2, n_sz=2, n_bj=1))},
        declared=["tdxapi"],
    )
    assert isync._instrument_source_candidates() == []
    # 无候选 → 返回 None, 调用方据此回退 TickFlow 直连
    assert isync._fetch_instruments_via_provider() is None
    assert calls == []


def test_explicit_yaml_source_is_used_directly(monkeypatch):
    """显式选某个声明式源 → 它排第一并被实际调用, 其他声明了 instruments 的源排在其后。"""
    calls: list = []
    _patch_sources(
        monkeypatch, preferred="tdxapi",
        providers={
            "first": _recording_provider([], _flat_rows(n_sh=1, n_sz=1, n_bj=1)),
            "tdxapi": _recording_provider(calls, [_stock("600000.SH", "SH", "浦发银行")]),
        },
        declared=["first", "tdxapi"],
    )
    assert isync._instrument_source_candidates() == ["tdxapi", "first"]
    rows = isync._fetch_instruments_via_provider()
    assert calls == ["stock"]
    assert [r["symbol"] for r in rows] == ["600000.SH"]


def test_source_without_instruments_falls_back_to_declaring_source(monkeypatch):
    """偏好源本身没有维表接口(日K插件源/未实现 get_instruments) → 自动回退到声明了 instruments 的源。"""
    calls: list = []
    _patch_sources(
        monkeypatch, preferred="fuyao",
        providers={
            "fuyao": SimpleNamespace(close=lambda: None),
            "tdxapi": _recording_provider(calls, _flat_rows(n_sh=2, n_sz=2, n_bj=1)),
        },
        declared=["tdxapi"],
    )
    assert isync._instrument_source_candidates() == ["tdxapi"]
    rows = isync._fetch_instruments_via_provider()
    assert calls == ["stock"]
    assert rows and len(rows) == 5


# ---------- 无效响应不覆盖旧表 ----------

def _seed(path: Path) -> None:
    out = path / "instruments"
    out.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"symbol": ["600000.SH"], "name": ["浦发银行"]}).write_parquet(
        out / "instruments.parquet"
    )


def _seed_rows(path: Path, rows: list[dict]) -> None:
    out = path / "instruments"
    out.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(rows).write_parquet(out / "instruments.parquet")


def test_incomplete_sync_keeps_existing_table(tmp_path, monkeypatch):
    _seed(tmp_path)
    before = (tmp_path / "instruments" / "instruments.parquet").read_bytes()
    monkeypatch.setattr(isync, "sleep", lambda *_: None)
    monkeypatch.setattr(
        isync, "_fetch_provider_snapshot",
        lambda _path: _flat_rows(n_sh=2000, n_sz=800, n_bj=0),
    )
    with pytest.raises(isync.InstrumentSyncError) as failure:
        isync.sync_instruments(tmp_path)
    assert failure.value.can_reuse is False  # 原表只有 600000.SH, 覆盖不全不可沿用
    assert (tmp_path / "instruments" / "instruments.parquet").read_bytes() == before


def test_complete_sync_writes_table(tmp_path, monkeypatch):
    _seed(tmp_path)
    monkeypatch.setattr(isync, "_fetch_provider_snapshot", lambda _path: _flat_rows())
    assert isync.sync_instruments(tmp_path) > 3000
    df = pl.read_parquet(tmp_path / "instruments" / "instruments.parquet")
    assert set(df["exchange"].unique()) == {"SH", "SZ", "BJ"}


def test_repeated_rows_cannot_overwrite_existing_table(tmp_path, monkeypatch):
    """评审 P1 样本: 旧表 3500 个代码, 候选源返回 3 只股票各重复 1000 遍(共 3000 行)。

    旧实现按行数判断覆盖 → 3000 行「通过」, 写出的维表只剩 3 个代码。要求: 按
    归一化后的唯一股票代码判定, 拒绝写盘且旧文件内容逐字节不变。
    """
    table = tmp_path / "instruments" / "instruments.parquet"
    _seed_rows(tmp_path, _flat_rows(n_sh=2000, n_sz=1000, n_bj=500))
    assert pl.read_parquet(table)["symbol"].n_unique() == 3500
    before = table.read_bytes()

    repeated = [
        _stock("600000.SH", "SH", "浦发银行"),
        _stock("000000.SZ", "SZ", "平安银行"),
        _stock("830000.BJ", "BJ", "北交所样本"),
    ] * 1000
    assert len(repeated) == 3000  # 行数已到下限, 唯一代码只有 3 个
    monkeypatch.setattr(isync, "sleep", lambda *_: None)
    monkeypatch.setattr(isync, "_fetch_provider_snapshot", lambda _path: repeated)

    with pytest.raises(isync.InstrumentSyncError) as failure:
        isync.sync_instruments(tmp_path)
    assert failure.value.can_reuse is True  # 旧表三市两段齐全, 可沿用
    assert table.read_bytes() == before


def test_sync_writes_unique_symbols_when_source_repeats(tmp_path, monkeypatch):
    """正向: 候选源有重复行, 但唯一代码仍覆盖 SH/SZ/BJ 且过下限 → 正常写盘且 key 唯一。"""
    rows = _flat_rows(n_sh=2100, n_sz=1000, n_bj=300)
    monkeypatch.setattr(
        isync, "_fetch_provider_snapshot", lambda _path: rows + rows[:2000]
    )
    written = isync.sync_instruments(tmp_path)
    df = pl.read_parquet(tmp_path / "instruments" / "instruments.parquet")
    assert written == 3400 == df.height
    assert df["symbol"].n_unique() == df.height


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


# ---------- P2 复核: 试拉与正式同步共用全表请求/映射/股票过滤 ----------

def _instrument_provider(seen: list):
    """声明 instruments 数据集的 provider, 记录每次实际发出的请求。"""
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
            ),
        },
    )
    provider = GenericHTTPProvider(config)
    payload = {"data": [
        {"symbol": "600000.SH", "name": "浦发银行", "exchange": "SH", "type": "stock"},
        {"symbol": "510300.SH", "name": "300ETF", "exchange": "SH", "type": "etf"},
    ]}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=payload)

    provider._client = httpx.Client(transport=httpx.MockTransport(handler))
    return provider


def test_probe_instruments_sends_full_table_request_like_sync():
    """试拉 instruments 不得带 symbols 过滤参数 —— 否则只显示 1 行, 与同步口径不一。"""
    seen: list = []
    provider = _instrument_provider(seen)

    probe = provider.test_dataset("instruments", ["000001.SZ"])
    items = provider.get_instruments("stock")

    assert len(seen) == 2
    assert "symbols" not in seen[0].url.params
    # 试拉与同步的请求参数完全一致(同一全表口径)
    assert dict(seen[0].url.params) == dict(seen[1].url.params)
    # 结果一致: 试拉行数/内容 == 同步拿到的股票行
    assert probe["rows"] == 1
    assert items is not None and len(items) == 1
    assert probe["preview"] == items
    assert items[0]["symbol"] == "600000.SH"


def test_probe_instruments_filters_etf_rows_like_sync():
    """试拉与同步都做同一股票过滤: ETF 行两边都不出现。"""
    provider = _instrument_provider([])
    probe = provider.test_dataset("instruments")
    assert probe["rows"] == 1
    assert [row["symbol"] for row in probe["preview"]] == ["600000.SH"]
