""":3018 /api/hub/lhb 薄壳单测 — 参数、交易日回退、透传与降级。"""
from __future__ import annotations

from datetime import date

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import hub as hub_api
from app.services import trading_calendar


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
        self.payload = payload or {"data": [], "error": None, "meta": {}}
        self.exc = exc

    def get(self, url: str, params: dict | None = None):
        self.calls.append((url, params))
        if self.exc:
            raise self.exc
        return FakeResponse(self.payload)


OK_PAYLOAD = {
    "data": {"date": "2026-11-13", "total_records": 1, "stocks": [
        {"code": "600519", "name": "贵州茅台", "reason": "日涨幅偏离值达7%"}
    ]},
    "error": None,
    "meta": {"source": "em"},
}


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(hub_api.router)
    return TestClient(app)


def test_lhb_passthrough(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    """缺省不传日期, 由 data-hub 保留其近12日回退语义。"""
    fake = FakeClient(OK_PAYLOAD)
    monkeypatch.setattr(hub_api, "_client", fake)
    resp = client.get("/api/hub/lhb")
    assert resp.status_code == 200
    assert resp.json() == OK_PAYLOAD
    assert fake.calls[0][0].endswith("/lhb")
    assert fake.calls[0][1] is None


def test_lhb_date_uses_local_calendar(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    """本地日历覆盖范围内, 周六/节假日显式日期回退上一交易日。"""
    fake = FakeClient(OK_PAYLOAD)
    monkeypatch.setattr(hub_api, "_client", fake)
    monkeypatch.setattr(
        trading_calendar,
        "known_trading_day_on_or_before",
        lambda day: date(2026, 11, 13) if day == date(2026, 11, 14) else None,
    )
    resp = client.get("/api/hub/lhb", params={"date": "2026-11-14"})
    assert resp.status_code == 200
    assert fake.calls[0][1] == {"date": "2026-11-13"}
    assert resp.json()["data"]["stocks"][0]["code"] == "600519"


def test_lhb_weekend_falls_back_to_friday_when_calendar_unavailable(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
):
    """日历不可用只做周末近似; 工作日未知节假日不改写日期, 交给上游 note。"""
    fake = FakeClient({"data": [], "error": None, "meta": {}})
    monkeypatch.setattr(hub_api, "_client", fake)
    monkeypatch.setattr(trading_calendar, "known_trading_day_on_or_before", lambda day: None)

    assert fake.calls == []
    client.get("/api/hub/lhb", params={"date": "2026-11-15"})
    assert fake.calls[-1][1] == {"date": "2026-11-13"}
    client.get("/api/hub/lhb", params={"date": "2026-11-16"})
    assert fake.calls[-1][1] == {"date": "2026-11-16"}


def test_lhb_unreachable_folds_to_degraded(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    """上游异常保持既有 HTTP 200 + 空数据 + error 降级契约。"""
    fake = FakeClient(exc=httpx.ConnectError("connection refused"))
    monkeypatch.setattr(hub_api, "_client", fake)
    resp = client.get("/api/hub/lhb", params={"date": "2026-11-14"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["data"] == []
    assert "data-hub 不可达: ConnectError" in body["error"]
