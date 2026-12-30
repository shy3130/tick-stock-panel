"""data-hub 扩展域代理 (:3018 /api/hub/* 个股扩展 12 条) 转发层单测。

mock httpx 客户端, 校验三件事:
1. 参数透传 (含 600036.SH → 600036 裸码归一化, data-hub 域函数只收 6 位码);
2. data-hub payload 原样透传 (含 error/meta 字段, 不加工);
3. 上游任何异常折叠为 {"data": [], "error": ...} HTTP 200 降级, 不抛 5xx 不崩页。
真实链路 (data-hub 12 条路由非空) 由 selfcheck server_ext 项 + curl 验收覆盖。
"""
from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import hub as hub_api


@pytest.fixture(autouse=True)
def _force_http_path(monkeypatch: pytest.MonkeyPatch):
    """这些用例验证 HTTP 转发分支: 屏蔽进程内直调 (data_hub_local), 免得真打 data-hub。"""
    monkeypatch.setattr(hub_api.data_hub_local, "call", lambda *a, **k: None)


class FakeResponse:
    def __init__(self, payload: dict):
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


class FakeExtClient:
    """替换 hub_api._ext_client: 记录 (url, params) 并按配置返回 payload 或抛异常。"""

    def __init__(self, payload: dict | None = None, exc: Exception | None = None):
        self.calls: list[tuple[str, dict | None]] = []
        self.payload = payload if payload is not None else {"data": [], "error": None, "meta": {}}
        self.exc = exc

    def get(self, url: str, params: dict | None = None):
        self.calls.append((url, params))
        if self.exc is not None:
            raise self.exc
        return FakeResponse(self.payload)


OK_PAYLOAD = {"data": [{"date": "2026-11-14", "main_net": -12345.0}], "error": None, "meta": {"source": "em"}}


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(hub_api.router)
    return TestClient(app)


EXT_ROUTES = [
    "/api/hub/money_flow",
    "/api/hub/margin",
    "/api/hub/lhb_stock",
    "/api/hub/block_trade",
    "/api/hub/lockup",
    "/api/hub/reports",
    "/api/hub/announcements",
    "/api/hub/news",
    "/api/hub/eps",
    "/api/hub/hot_concept",
    "/api/hub/fund_etf_quote",
    "/api/hub/dividend_history",
]


def test_all_ext_routes_passthrough(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    """12 条路由全部存在且把 data-hub payload 原样透传 (HTTP 200)。"""
    fake = FakeExtClient(OK_PAYLOAD)
    monkeypatch.setattr(hub_api, "_ext_client", fake)
    for path in EXT_ROUTES:
        resp = client.get(path, params={"code": "600036", "symbol": "sh510300", "max_pages": 1})
        assert resp.status_code == 200, path
        body = resp.json()
        assert body["data"][0]["date"] == "2026-11-14", path
        assert body["meta"] == {"source": "em"}, path


def test_params_passthrough_and_code_normalized(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    """code 带交易所后缀必须归一化成 6 位裸码; mode/max_pages 原样透传。"""
    fake = FakeExtClient(OK_PAYLOAD)
    monkeypatch.setattr(hub_api, "_ext_client", fake)

    r1 = client.get("/api/hub/money_flow", params={"code": "600036.SH", "mode": "daily"})
    assert r1.status_code == 200
    assert fake.calls[-1][0].endswith("/api/hub/money_flow")
    assert fake.calls[-1][1] == {"code": "600036", "mode": "daily"}

    r2 = client.get("/api/hub/reports", params={"code": "000001.SZ", "max_pages": 2})
    assert r2.status_code == 200
    assert fake.calls[-1][1] == {"code": "000001", "max_pages": "2"}


def test_upstream_error_payload_untouched(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    """data-hub 返回 error 文案时原样透传 (前端按「取数失败: {error}」显示, 不造数)。"""
    payload = {"data": [], "error": "近12日无龙虎榜数据", "meta": {"source": "em"}}
    fake = FakeExtClient(payload)
    monkeypatch.setattr(hub_api, "_ext_client", fake)
    resp = client.get("/api/hub/lhb_stock", params={"code": "600036"})
    assert resp.status_code == 200
    body = resp.json()
    assert body == payload


def test_unreachable_folds_to_degraded(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    """上游连接失败折叠为空数据 + error, HTTP 200 (前端降级不白屏)。"""
    fake = FakeExtClient(exc=httpx.ConnectError("connection refused"))
    monkeypatch.setattr(hub_api, "_ext_client", fake)
    for path in EXT_ROUTES:
        params = {"symbol": "sh510300"} if path.endswith("fund_etf_quote") else {"code": "600036"}
        resp = client.get(path, params=params)
        assert resp.status_code == 200, path
        body = resp.json()
        assert body["data"] == [], path
        assert "data-hub 不可达: ConnectError" in body["error"], path


def test_malformed_payload_folds_to_degraded(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    """上游返回缺 data 字段的异常结构 → 折叠为「返回结构异常」。"""
    fake = FakeExtClient({"foo": 1})
    monkeypatch.setattr(hub_api, "_ext_client", fake)
    resp = client.get("/api/hub/margin", params={"code": "600036"})
    assert resp.status_code == 200
    assert resp.json() == {"data": [], "error": "data-hub 返回结构异常", "meta": None}


def test_reports_max_pages_bounds(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    """max_pages 出界 (ge=1 le=5) 由平台参数校验拒绝, 不打到上游。"""
    fake = FakeExtClient(OK_PAYLOAD)
    monkeypatch.setattr(hub_api, "_ext_client", fake)
    assert client.get("/api/hub/reports", params={"code": "600036", "max_pages": 0}).status_code == 422
    assert client.get("/api/hub/reports", params={"code": "600036", "max_pages": 6}).status_code == 422
    assert fake.calls == []  # 校验失败不应产生上游请求
