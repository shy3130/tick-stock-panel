""":3018 /api/hub/limit_up 薄壳单测 — 参数透传与降级契约 (data-hub limit_up 域代理)。"""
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


class FakeClient:
    def __init__(self, payload: dict | None = None, exc: Exception | None = None):
        self.calls: list[tuple[str, dict | None]] = []
        self.payload = payload or {"data": {}, "error": None, "meta": {}}
        self.exc = exc

    def get(self, url: str, params: dict | None = None):
        self.calls.append((url, params))
        if self.exc:
            raise self.exc
        return FakeResponse(self.payload)


OK_PAYLOAD = {
    "data": {
        "zt": [{"code": "600135", "name": "乐凯胶片", "limit_days": 1, "reason": "影像材料"}],
        "zb": [], "dt": [], "yzt": [],
        "sentiment": {"zt_count": 1, "zb_count": 0, "dt_count": 0, "break_rate": 0,
                      "max_height": 1, "ladder": {"1": 1}},
    },
    "error": None,
    "meta": {"source": "em"},
}


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(hub_api.router)
    return TestClient(app)


def test_limit_up_passthrough_no_params(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    """缺省不传 date (data-hub 取当日), with_ths 缺省 1 由上游默认开启。"""
    fake = FakeClient(OK_PAYLOAD)
    monkeypatch.setattr(hub_api, "_client", fake)
    resp = client.get("/api/hub/limit_up")
    assert resp.status_code == 200
    assert resp.json() == OK_PAYLOAD
    assert fake.calls[-1][0].endswith("/limit_up")
    assert fake.calls[-1][1] == {}


def test_limit_up_forwards_date_and_with_ths(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    """date 原样透传 (data-hub 兼容 YYYYMMDD / YYYY-MM-DD); with_ths=0 才显式传。"""
    fake = FakeClient(OK_PAYLOAD)
    monkeypatch.setattr(hub_api, "_client", fake)
    client.get("/api/hub/limit_up", params={"date": "20261228", "with_ths": 0})
    assert fake.calls[-1][1] == {"date": "20261228", "with_ths": "0"}

    client.get("/api/hub/limit_up", params={"date": "2026-12-28", "with_ths": 1})
    assert fake.calls[-1][1] == {"date": "2026-12-28"}


def test_limit_up_with_ths_out_of_range_rejected(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    fake = FakeClient(OK_PAYLOAD)
    monkeypatch.setattr(hub_api, "_client", fake)
    resp = client.get("/api/hub/limit_up", params={"with_ths": 3})
    assert resp.status_code == 422
    assert fake.calls == []


def test_limit_up_unreachable_folds_to_degraded(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    """上游异常保持既有 HTTP 200 + 空数据 + error 降级契约。"""
    fake = FakeClient(exc=httpx.ConnectError("connection refused"))
    monkeypatch.setattr(hub_api, "_client", fake)
    resp = client.get("/api/hub/limit_up", params={"date": "20261228"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["data"] == []
    assert "data-hub 不可达: ConnectError" in body["error"]


def test_limit_up_prefers_local_hub(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    """data-hub 源码可进程内加载时优先直调, 不走 HTTP。"""
    local_payload = {"data": {"zt": [], "zb": [], "dt": [], "yzt": [], "sentiment": {}},
                     "error": None, "meta": {"source": "local"}}
    seen: list[tuple[str, dict | None]] = []

    def fake_local(path: str, params: dict | None = None):
        seen.append((path, params))
        return local_payload

    monkeypatch.setattr(hub_api.data_hub_local, "call", fake_local)
    fake = FakeClient(OK_PAYLOAD)
    monkeypatch.setattr(hub_api, "_client", fake)

    resp = client.get("/api/hub/limit_up", params={"date": "20261228"})
    assert resp.json() == local_payload
    assert seen == [("/limit_up", {"date": "20261228"})]
    assert fake.calls == []
