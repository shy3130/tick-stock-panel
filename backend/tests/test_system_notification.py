"""本机通知自检只调用通知适配器，不得改变用户设置或产生交易事件。"""
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import auth, settings
from app.services import notify_adapter, preferences

URL = "/api/settings/preferences/system-notify"


@pytest.fixture()
def panel(tmp_path, monkeypatch):
    monkeypatch.setattr(preferences, "_path", lambda: tmp_path / "preferences.json")
    preferences._invalidate_cache()
    monkeypatch.setattr(auth.auth, "is_configured", lambda: True)
    monkeypatch.setattr(auth.auth, "is_valid_session", lambda cookie: cookie == "local-test")
    send = Mock(return_value=True)
    monkeypatch.setattr(notify_adapter, "notify", send)
    app = FastAPI()
    app.include_router(settings.router)
    with TestClient(app) as client:
        client.cookies.set(auth.COOKIE_NAME, "local-test")
        yield client, send
    preferences._invalidate_cache()


def test_system_notification_requires_opt_in_and_preserves_other_preferences(panel):
    client, send = panel
    preferences.save({"ui_prefs": {"alert_toast_enabled": False}, "paper_webhook_enabled": False})
    before = preferences.load()
    assert client.post(URL + "/test").status_code == 409
    assert preferences.load() == before
    assert client.put(URL, json={"enabled": True}).json() == {"system_notify_enabled": True}
    send.assert_not_called()
    preferences._invalidate_cache()
    assert preferences.load() == {**before, "system_notify_enabled": True}
    assert client.post(URL + "/test", json={"message": "忽略自定义内容"}).json() == {"accepted": True}
    send.assert_called_once_with(
        "行情面板 · 系统通知测试",
        "这是买入、卖出和风险提醒的通道自检。没有交易信号，未下单。",
    )
    assert client.put(URL, json={"enabled": False}).json() == {"system_notify_enabled": False}
    assert client.post(URL + "/test").status_code == 409
    assert send.call_count == 1
    assert preferences.load() == {**before, "system_notify_enabled": False}


def test_system_notification_cannot_report_success_on_failure(panel):
    client, send = panel
    preferences.set_system_notify_enabled(True)
    send.return_value = False
    response = client.post(URL + "/test")
    assert response.status_code == 503
    assert "提交失败" in response.json()["detail"]
    assert preferences.get_system_notify_enabled()
    send.assert_called_once()


def test_system_notification_requires_same_origin_management_session(panel):
    client, send = panel
    preferences.set_system_notify_enabled(True)
    for headers in ({"Origin": "https://other.invalid"}, {"Authorization": "Bearer dummy"}):
        assert client.post(URL + "/test", headers=headers).status_code == 403
    client.cookies.clear()
    assert client.post(URL + "/test").status_code == 401
    send.assert_not_called()
