"""竞价数据集 (auction_process / auction_match) 框架能力回归测试。

覆盖: Cap 枚举、数据集→能力映射增广、能力矩阵 (TickFlow 永不候选)、
API 路由 (有源 200 / 无源 503 / 源失败 502 / 参数 400)、插件清单 datasets 校验。
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import auction as auction_api
from app.data_providers.base import ProviderRequestError
from app.data_providers.capability_set import Cap, CapabilitySet
from app.data_providers.custom.packages import DATASETS, validate_manifest
from app.tickflow.policy import _augment_custom_sources


def _set_providers(monkeypatch, *, process="tickflow", match="tickflow") -> None:
    from app.services import preferences
    monkeypatch.setattr(preferences, "get_auction_process_provider", lambda: process)
    monkeypatch.setattr(preferences, "get_auction_match_provider", lambda: match)


def _set_datasets(monkeypatch, datasets: set[str]) -> None:
    monkeypatch.setattr(
        "app.data_providers.custom.provider_has_dataset",
        lambda name, ds: name != "tickflow" and ds in datasets,
    )
    monkeypatch.setattr(
        "app.data_providers.custom.list_plugins",
        lambda: [{"name": "eltdx_rpc", "datasets": datasets, "available": True}],
    )


# ── 能力枚举与映射 ──────────────────────────────────────────────

def test_cap_enum_has_auction_capabilities():
    assert Cap.AUCTION_PROCESS == "auction.process"
    assert Cap.AUCTION_MATCH == "auction.match"


def test_auction_dataset_routed_grants_capability(monkeypatch):
    _set_providers(monkeypatch, process="eltdx_rpc", match="eltdx_rpc")
    _set_datasets(monkeypatch, {"auction_process", "auction_match"})
    capset = CapabilitySet()
    _augment_custom_sources(capset)
    assert capset.has(Cap.AUCTION_PROCESS)
    assert capset.has(Cap.AUCTION_MATCH)
    # 未声明的相邻能力不误授
    assert not capset.has(Cap.KLINE_MINUTE_BATCH)


def test_auction_dataset_not_routed_not_granted(monkeypatch):
    _set_providers(monkeypatch)  # 默认 tickflow
    _set_datasets(monkeypatch, {"auction_process", "auction_match"})
    capset = CapabilitySet()
    _augment_custom_sources(capset)
    assert not capset.has(Cap.AUCTION_PROCESS)
    assert not capset.has(Cap.AUCTION_MATCH)


def test_capability_matrix_tickflow_never_candidate(monkeypatch):
    """tf_tier=never: TickFlow 任何档位都不进竞价候选; 插件声明即候选。"""
    from app.data_providers.capabilities import build_capability_matrix

    _set_providers(monkeypatch, process="eltdx_rpc", match="tickflow")
    monkeypatch.setattr(
        "app.data_providers.capabilities._declared_sources",
        lambda: [{
            "name": "eltdx_rpc", "display": "ELTDX RPC", "kind": "plugin",
            "datasets": {"auction_process", "auction_match", "minute"},
            "available": True, "status": "ok",
        }],
    )
    matrix = build_capability_matrix(
        {"auction_process_data_provider": "eltdx_rpc",
         "auction_match_data_provider": "tickflow"},
        tickflow_tier="expert",
    )
    caps = {c["id"]: c for c in matrix["capabilities"]}
    proc = caps["auction_process"]
    assert proc["tf_available"] is False
    assert [c["name"] for c in proc["candidates"]] == ["eltdx_rpc"]
    assert proc["usable"] is True
    mt = caps["auction_match"]
    assert mt["tf_available"] is False
    assert "tickflow" not in [c["name"] for c in mt["candidates"]]
    assert mt["usable"] is False       # 生效源 tickflow 不提供 → 不可用 (503 语义)


# ── 插件清单校验 ────────────────────────────────────────────────

def _manifest_doc(datasets: list[str]) -> dict:
    return {
        "name": "eltdx_rpc", "version": "0.1.0", "plugin_api_version": 1,
        "entry": "provider:Provider", "datasets": datasets,
    }


def test_manifest_accepts_auction_datasets():
    validate_manifest(_manifest_doc(["auction_process", "auction_match", "minute"]))


def test_manifest_rejects_unknown_dataset():
    with pytest.raises(ValueError, match="datasets"):
        validate_manifest(_manifest_doc(["auction_full"]))


def test_datasets_registry_includes_auction():
    assert {"auction_process", "auction_match"} <= DATASETS


# ── API 路由 ────────────────────────────────────────────────────

def _client() -> TestClient:
    app = FastAPI()
    app.include_router(auction_api.router)
    return TestClient(app)


def _mock_provider(rows, error=None):
    provider = SimpleNamespace()
    provider.get_auction_process = MagicMock(
        side_effect=error) if error else MagicMock(return_value=rows)
    provider.get_auction_match = MagicMock(side_effect=error, return_value=rows)
    return provider


def test_api_process_no_source_503(monkeypatch):
    _set_providers(monkeypatch)  # tickflow, 无插件
    monkeypatch.setattr(
        "app.data_providers.custom.provider_has_dataset", lambda name, ds: False)
    resp = _client().get("/api/auction/process", params={"symbol": "600519.SH"})
    assert resp.status_code == 503
    assert "无可用数据源" in resp.json()["detail"]


def test_api_process_with_provider(monkeypatch):
    rows = [{"symbol": "600519.SH", "time": "09:15:03", "kind": "process",
             "price": 1500.0, "matched_volume": 12.0, "unmatched_volume": 5.0,
             "unmatched_dir": 1.0, "order_count": None, "collected_at": "x"},
            {"symbol": "600519.SH", "time": "09:25:00", "kind": "match",
             "price": 1501.0, "matched_volume": 300.0, "unmatched_volume": None,
             "unmatched_dir": None, "order_count": 42.0, "collected_at": "x"}]
    _set_providers(monkeypatch, process="eltdx_rpc")
    _set_datasets(monkeypatch, {"auction_process"})
    provider = _mock_provider(rows=rows)
    monkeypatch.setattr("app.data_providers.custom.get_provider", lambda name: provider)

    resp = _client().get("/api/auction/process",
                         params={"symbol": "600519.sh", "date": "2026-12-10"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["provider"] == "eltdx_rpc"
    assert body["count"] == 2 and body["match_rows"] == 1
    assert body["rows"][0]["price"] == 1500.0
    provider.get_auction_process.assert_called_once_with("600519.SH", "2026-12-10")


def test_api_match_with_provider(monkeypatch):
    rows = [{"symbol": "600519.SH", "time": "09:25:00", "kind": "match",
             "price": 1501.0, "matched_volume": 300.0}]
    _set_providers(monkeypatch, match="eltdx_rpc")
    _set_datasets(monkeypatch, {"auction_match"})
    provider = _mock_provider(rows=rows)
    monkeypatch.setattr("app.data_providers.custom.get_provider", lambda name: provider)

    resp = _client().get("/api/auction/match",
                         params={"symbols": "600519.SH,000001.SZ"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 1 and body["rows"][0]["matched_volume"] == 300.0
    provider.get_auction_match.assert_called_once_with(["600519.SH", "000001.SZ"], None)


@pytest.mark.parametrize(("endpoint", "symbol_param"), [("process", "symbol"), ("match", "symbols")])
@pytest.mark.parametrize("error_type", [ProviderRequestError, RuntimeError])
def test_api_provider_error_502_is_safe(monkeypatch, caplog, endpoint, symbol_param, error_type):
    _set_providers(monkeypatch, process="eltdx_rpc", match="eltdx_rpc")
    dataset = f"auction_{endpoint}"
    _set_datasets(monkeypatch, {dataset})
    upstream_detail = (
        "https://example.invalid/sample?api_key=SYNTHETIC_QUERY "
        "Authorization: Bearer SYNTHETIC_HEADER"
    )
    provider = _mock_provider([], error=error_type(upstream_detail))
    monkeypatch.setattr("app.data_providers.custom.get_provider", lambda name: provider)

    response = _client().get(f"/api/auction/{endpoint}", params={symbol_param: "600519.SH"})
    assert response.status_code == 502
    assert response.json() == {"detail": "竞价数据源请求失败"}
    assert f"竞价数据集 {dataset} 请求失败" in caplog.text
    assert "SYNTHETIC_QUERY" not in caplog.text
    assert "SYNTHETIC_HEADER" not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


@pytest.mark.parametrize("bad_date", ["20261210", "2026-02-30", "2026-W09-1"])
def test_api_bad_date_400(monkeypatch, bad_date):
    _set_providers(monkeypatch, process="eltdx_rpc")
    _set_datasets(monkeypatch, {"auction_process"})
    get_provider = MagicMock(return_value=_mock_provider([]))
    monkeypatch.setattr("app.data_providers.custom.get_provider", get_provider)
    resp = _client().get("/api/auction/process",
                         params={"symbol": "600519.SH", "date": bad_date})
    assert resp.status_code == 400
    get_provider.assert_not_called()


@pytest.mark.parametrize(("rows", "status"), [
    ({"error": "missing rows"}, 502),
    ([{"symbol": "600519.SH"}, "bad row"], 502),
    (({"symbol": "600519.SH"},), 502),
    (None, 502),
    ([], 200),
])
def test_api_match_distinguishes_invalid_payload_from_empty_list(monkeypatch, rows, status):
    _set_providers(monkeypatch, match="eltdx_rpc")
    _set_datasets(monkeypatch, {"auction_match"})
    monkeypatch.setattr("app.data_providers.custom.get_provider", lambda name: _mock_provider(rows))
    response = _client().get("/api/auction/match", params={"symbols": "600519.SH"})
    assert response.status_code == status
    if status == 200:
        assert response.json()["count"] == 0
        assert response.json()["rows"] == []
