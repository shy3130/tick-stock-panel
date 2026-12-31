"""通用功能缺少数据能力时，只提示所需数据和配置入口。"""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import backtest, financials, kline, monitor_rules, settings
from app.bootstrap.errors import register_exception_handlers
from app.data_providers.capability_set import CapabilitySet
from app.services import etf_sync
from app.services.depth_service import DepthService


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(kline.kline_sync, "_selected_minute_provider_name", lambda: "tickflow")
    monkeypatch.setattr("app.services.financial_sync._financial_is_custom", lambda: False)
    monkeypatch.setattr(backtest, "_running_jobs", {})
    monkeypatch.setattr(backtest, "_daily_data_revisions", lambda: {})
    app = FastAPI()
    register_exception_handlers(app)
    for module in (kline, backtest, monitor_rules, financials, settings):
        app.include_router(module.router)
    app.state.capabilities = CapabilitySet()
    app.state.repo = SimpleNamespace(resolve_asset_type=lambda symbol: "stock")
    return TestClient(app)


@pytest.mark.parametrize(("path", "body", "required"), [
    ("/kline/sync_minute_single", {"symbol": "600000.SH", "days": 10}, "分钟 K"),
    ("/kline/sync_minute", {"days": 10}, "分钟 K"),
    ("/kline/repair_minute_gaps", {"symbols": ["600000.SH"]}, "分钟 K"),
    ("/kline/minute-batch", {"symbols": ["600000.SH"]}, "分钟 K 或全量分钟"),
    ("/kline/repair_daily", {"start_date": "2024-01-02"}, "批量日 K"),
    ("/monitor-rules", {"id": "test", "name": "测试", "type": "ladder", "direction": "up"}, "批量五档盘口"),
    ("/settings/preferences/limit-ladder-monitor/run", {}, "批量五档盘口"),
    ("/financials/metrics", None, "财务数据"),
])
def test_missing_data_source_capability(client, path, body, required):
    response = client.get(f"/api{path}") if body is None else client.post(f"/api{path}", json=body)
    assert response.status_code == 403
    assert f"需要数据源支持{required}，请在「设置 → 数据源」中配置" in response.json()["detail"]
    assert not any(word in response.text for word in ("TickFlow", "Pro", "Expert", "套餐", "档位", "加购"))


def test_minute_fill_error_event_names_required_data(client):
    response = client.get("/api/backtest/strategy/stream", params={
        "strategy_id": "test", "start": "2024-01-02", "end": "2024-01-03", "minute_fill": True,
    })
    assert "event: error" in response.text
    assert "精确回测需要数据源支持分钟 K，请在「设置 → 数据源」中配置" in response.text
    assert not backtest._running_jobs


def test_depth_results_do_not_show_diagnostic_label(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "app.data_providers.capabilities.capability_gate",
        lambda _: (False, "五档盘口 ← TickFlow(档位不足)"),
    )
    message = "需要数据源支持批量五档盘口，请在「设置 → 数据源」中配置"
    assert DepthService().run_once() == {"ok": False, "count": 0, "msg": message}
    with pytest.raises(etf_sync.EtfDataError) as exc:
        etf_sync._live(tmp_path, etf_sync.Config(), ["518880.SH"], {}, lambda *_: None)
    assert str(exc.value) == message
