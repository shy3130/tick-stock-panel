"""多飞书 Webhook 通道配置、改名、路由分发、复盘、模拟盘与备份脱敏测试。"""
from __future__ import annotations

import io
import json
import zipfile
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api.settings import (
    FeishuWebhookItemIn,
    FeishuWebhooksPrefsIn,
    PaperWebhookPrefsIn,
    WebhookTestIn,
    update_feishu_webhooks,
    update_paper_webhook,
)
from app.api.settings import test_webhook as run_webhook_test
from app.jobs import daily_pipeline
from app.services import config_backup, preferences, quote_service
from app.services.quote_service import QuoteService
from app.strategy import monitor_rules

FEISHU_1 = "https://open.feishu.cn/open-apis/bot/v2/hook/group-1"
FEISHU_2 = "https://open.feishu.cn/open-apis/bot/v2/hook/group-2"
FEISHU_3 = "https://open.feishu.cn/open-apis/bot/v2/hook/group-3"


@pytest.fixture(autouse=True)
def _isolated_prefs(tmp_path, monkeypatch):
    path = tmp_path / "preferences.json"
    monkeypatch.setattr(preferences, "_path", lambda: path)
    preferences._invalidate_cache()
    yield path
    preferences._invalidate_cache()


# ── 存储、改名与旧字段兼容 ──────────────────────────────────────


def test_legacy_single_feishu_reads_as_default_slot():
    preferences.set_feishu_webhook_url(FEISHU_1)
    preferences.set_feishu_webhook_secret("sec-1")

    items = preferences.get_feishu_webhooks()
    assert items == [{
        "id": "feishu",
        "name": "飞书",
        "url": FEISHU_1,
        "secret": "sec-1",
    }]


def test_save_multiple_feishu_and_rename_keeps_stable_ids():
    saved = preferences.set_feishu_webhooks([
        {"id": "feishu", "name": "主控群", "url": FEISHU_1, "secret": "s1"},
        {"id": "", "name": "短线异动群", "url": FEISHU_2, "secret": "s2"},
    ])
    assert len(saved) == 2
    assert saved[0]["id"] == "feishu"
    assert saved[0]["name"] == "主控群"
    second_id = saved[1]["id"]
    assert second_id.startswith("feishu:")
    assert saved[1]["name"] == "短线异动群"
    # 旧单值字段实时同步默认项
    assert preferences.get_feishu_webhook_url() == FEISHU_1
    assert preferences.get_feishu_webhook_secret() == "s1"

    # 改名后 ID 保持完全不变，不破坏已有绑定
    renamed = preferences.set_feishu_webhooks([
        {"id": "feishu", "name": "总览主群", "url": FEISHU_1, "secret": "s1"},
        {"id": second_id, "name": "连板策略群", "url": FEISHU_2, "secret": "s2"},
    ])
    assert [i["id"] for i in renamed] == ["feishu", second_id]
    assert [i["name"] for i in renamed] == ["总览主群", "连板策略群"]


def test_deleting_extra_feishu_prunes_global_channel_lists():
    saved = preferences.set_feishu_webhooks([
        {"id": "feishu", "name": "主群", "url": FEISHU_1, "secret": ""},
        {"id": "feishu:short", "name": "短线群", "url": FEISHU_2, "secret": ""},
    ])
    assert len(saved) == 2
    preferences.set_webhook_default_channels(["feishu", "feishu:short", "wecom"])
    preferences.set_review_push_channels(["feishu:short", "email"])
    preferences.set_paper_webhook_channels(["feishu:short", "custom"])

    preferences.set_feishu_webhooks([
        {"id": "feishu", "name": "主群", "url": FEISHU_1, "secret": ""},
    ])
    assert preferences.get_webhook_default_channels() == ["feishu", "wecom"]
    assert preferences.get_review_push_channels() == ["email"]
    assert preferences.get_paper_webhook_channels() == ["custom"]


def test_api_rejects_invalid_url_id_and_over_limit():
    with pytest.raises(HTTPException) as exc:
        update_feishu_webhooks(FeishuWebhooksPrefsIn(items=[
            FeishuWebhookItemIn(id="feishu", name="主群", url="https://evil.example/hook/x"),
        ]))
    assert exc.value.status_code == 400

    with pytest.raises(HTTPException) as exc2:
        update_feishu_webhooks(FeishuWebhooksPrefsIn(items=[
            FeishuWebhookItemIn(id="feishu", name="主群", url=FEISHU_1),
            FeishuWebhookItemIn(id="bad:id", name="非法", url=FEISHU_2),
        ]))
    assert exc2.value.status_code == 400

    too_many = [
        FeishuWebhookItemIn(id="feishu" if i == 0 else f"feishu:g{i}", name=f"群{i}", url=FEISHU_1)
        for i in range(preferences.MAX_FEISHU_WEBHOOKS + 1)
    ]
    with pytest.raises(HTTPException) as exc3:
        update_feishu_webhooks(FeishuWebhooksPrefsIn(items=too_many))
    assert exc3.value.status_code == 400


# ── 规则归一化 + 不同策略路由到不同飞书群 ─────────────────────────


def test_monitor_rule_normalize_preserves_multi_feishu_and_drops_invalid():
    rule = monitor_rules.normalize({
        "id": "mr_multi",
        "name": "策略监控 · 测试",
        "type": "strategy",
        "webhook_channels": ["feishu", "feishu:short_1", "feishu:short_1", "bad_ch", "wecom"],
    })
    assert rule["webhook_channels"] == ["feishu", "feishu:short_1", "wecom"]


def test_monitor_alerts_route_different_strategies_to_different_feishu_groups(monkeypatch):
    preferences.set_feishu_webhooks([
        {"id": "feishu", "name": "默认群", "url": FEISHU_1, "secret": "s1"},
        {"id": "feishu:short", "name": "短线群", "url": FEISHU_2, "secret": "s2"},
        {"id": "feishu:etf", "name": "ETF群", "url": FEISHU_3, "secret": "s3"},
    ])
    calls: list[tuple] = []

    class CaptureExecutor:
        def submit(self, fn, *args):
            calls.append((fn.__name__, args))

    monkeypatch.setattr(quote_service, "_WEBHOOK_EXECUTOR", CaptureExecutor())
    monkeypatch.setattr("app.services.preferences.get_wecom_webhook_url", lambda: "")
    monkeypatch.setattr("app.services.preferences.get_custom_webhook_url", lambda: "")
    monkeypatch.setattr("app.services.email_adapter.is_configured", lambda cfg: False)

    engine = type("Engine", (), {
        "rules": {
            # 策略 A 推默认群 + 短线群 + 一个已删除的僵尸 ID (静默忽略)
            "r_a": {"webhook_channels": ["feishu", "feishu:short", "feishu:deleted_old"]},
            # 策略 B 只推 ETF 群
            "r_b": {"webhook_channels": ["feishu:etf"]},
        },
    })()

    QuoteService._maybe_send_webhook(
        object.__new__(QuoteService),
        [
            {"rule_id": "r_a", "source": "strategy", "symbol": "600519.SH", "name": "贵州茅台", "message": "命中A"},
            {"rule_id": "r_b", "source": "strategy", "symbol": "510300.SH", "name": "沪深300ETF", "message": "命中B"},
        ],
        engine,
    )

    assert len(calls) == 3
    assert [(args[0], args[3], "贵州茅台" in args[2]) for _, args in calls[:2]] == [
        (FEISHU_1, "s1", True),
        (FEISHU_2, "s2", True),
    ]
    assert (calls[2][1][0], calls[2][1][3], "沪深300ETF" in calls[2][1][2]) == (FEISHU_3, "s3", True)


# ── 模拟盘成交按所选多飞书渠道投递 ───────────────────────────────


def test_paper_webhook_routes_to_selected_feishu_channels(monkeypatch):
    preferences.set_feishu_webhooks([
        {"id": "feishu", "name": "默认群", "url": FEISHU_1, "secret": "s1"},
        {"id": "feishu:paper", "name": "模拟盘专用群", "url": FEISHU_2, "secret": "s2"},
    ])
    resp = update_paper_webhook(PaperWebhookPrefsIn(enabled=True, channels=["feishu:paper"]))
    assert resp == {
        "paper_webhook_enabled": True,
        "paper_webhook_channels": ["feishu:paper"],
    }

    sent: list[tuple] = []
    svc = QuoteService.__new__(QuoteService)
    svc._app_state = MagicMock()
    svc._app_state.monitor_engine = MagicMock(rules={})

    with patch("app.services.quote_service._monitor_name_map", return_value={"600519.SH": "贵州茅台"}), \
         patch("app.services.quote_service._WEBHOOK_EXECUTOR") as ex:
        ex.submit = lambda fn, *a, **k: sent.append((fn.__name__, a))
        svc._maybe_send_paper_webhook([{
            "source": "paper", "type": "trade", "symbol": "600519.SH",
            "rule_id": "", "message": "买入成交 100股",
        }])

    assert len(sent) == 1
    assert sent[0][0] == "send_feishu"
    assert sent[0][1][0] == FEISHU_2
    assert sent[0][1][3] == "s2"


# ── 盘后复盘多飞书推送 ───────────────────────────────────────────


def test_review_pushes_to_multiple_feishu_channels(monkeypatch):
    preferences.set_feishu_webhooks([
        {"id": "feishu", "name": "默认群", "url": FEISHU_1, "secret": "s1"},
        {"id": "feishu:review", "name": "复盘群", "url": FEISHU_2, "secret": "s2"},
    ])
    preferences.set_review_push_channels(["feishu", "feishu:review"])

    calls: list[tuple] = []
    monkeypatch.setattr(
        "app.services.webhook_adapter.send_feishu_card",
        lambda url, title, subtitle, content, secret="": calls.append((url, title, secret)) or True,
    )

    daily_pipeline._maybe_push_review("今日复盘正文", {"as_of": "2026-12-16"})

    assert calls == [
        (FEISHU_1, "每日复盘", "s1"),
        (FEISHU_2, "每日复盘", "s2"),
    ]


# ── 测试发送端点支持特定飞书 ID ──────────────────────────────────


def test_webhook_test_supports_extra_feishu_channel(monkeypatch):
    preferences.set_feishu_webhooks([
        {"id": "feishu", "name": "主群", "url": FEISHU_1, "secret": "s1"},
        {"id": "feishu:short", "name": "短线群", "url": FEISHU_2, "secret": "s2"},
    ])
    captured: dict = {}
    monkeypatch.setattr(
        "app.services.webhook_adapter.send_feishu",
        lambda url, title, body, secret="", max_attempts=3: captured.update(
            url=url, title=title, body=body, secret=secret, max_attempts=max_attempts,
        ) or True,
    )

    result = run_webhook_test(WebhookTestIn(channel="feishu:short"))
    assert result["ok"] is True
    assert captured["url"] == FEISHU_2
    assert captured["secret"] == "s2"
    assert "短线群" in captured["body"]
    assert captured["max_attempts"] == 1

    missing = run_webhook_test(WebhookTestIn(channel="feishu:nonexistent"))
    assert missing["ok"] is False
    assert "未找到" in missing["detail"]

    with pytest.raises(ValidationError):
        WebhookTestIn(channel="feishu:INVALID SPACE")


# ── 配置备份脱敏覆盖 feishu_webhooks ──────────────────────────────


def test_config_backup_sanitizes_feishu_webhooks_by_default(tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    user_data = tmp_path / "user_data"
    user_data.mkdir(parents=True, exist_ok=True)
    (user_data / "preferences.json").write_text(
        json.dumps({
            "quote_interval": 6,
            "feishu_webhook_url": FEISHU_1,
            "feishu_webhook_secret": "s1",
            "feishu_webhooks": [
                {"id": "feishu", "name": "主群", "url": FEISHU_1, "secret": "s1"},
                {"id": "feishu:short", "name": "短线群", "url": FEISHU_2, "secret": "s2"},
            ],
        }, ensure_ascii=False),
        encoding="utf-8",
    )

    buf, _ = config_backup.build_backup(categories={"preferences"})
    with zipfile.ZipFile(io.BytesIO(buf)) as zf:
        exported = json.loads(zf.read("user_data/preferences.json").decode("utf-8"))
    assert exported["quote_interval"] == 6
    assert "feishu_webhooks" not in exported
    assert "feishu_webhook_url" not in exported
    assert "feishu_webhook_secret" not in exported

    buf_full, _ = config_backup.build_backup(categories={"preferences", "secrets"})
    with zipfile.ZipFile(io.BytesIO(buf_full)) as zf:
        exported_full = json.loads(zf.read("user_data/preferences.json").decode("utf-8"))
    assert len(exported_full["feishu_webhooks"]) == 2
