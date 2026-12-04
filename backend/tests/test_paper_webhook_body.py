"""模拟盘成交/跟单的飞书推送正文补全。

问题（用户反馈的截图）：推送正文只有 `000995.SZ 自动跟单触发卖出下单 (次日开盘)
1500股` —— 没有股票名称、看不出哪条策略触发的、也没有当时价位。收到消息的人
必须回应用里翻才能判断该不该跟。

补全后正文形如：
  000995.SZ 德豪润达 · 自动跟单触发卖出下单 (次日开盘) 1500股 ·
  策略「策略监控 · 竞价早封开板·竞昨比前9」 · 现价 12.34 · -5.2%
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import polars as pl

from app.services.quote_service import QuoteService


def _service(rule_name: str | None = "策略监控 · 竞价早封开板·竞昨比前9"):
    svc = QuoteService.__new__(QuoteService)
    svc._app_state = MagicMock()
    engine = MagicMock()
    engine.rules = (
        {"mr_test": {"name": rule_name}} if rule_name else {}
    )
    svc._app_state.monitor_engine = engine
    return svc


def _capture(svc, events, enriched=None, quote_extra=None, name_map=None):
    """跑一次推送, 返回 [(title, body), ...]。"""
    sent: list[tuple] = []
    with patch("app.services.preferences.get_paper_webhook_enabled", return_value=True), \
         patch("app.services.preferences.get_feishu_webhook_url",
               return_value="https://open.feishu.cn/open-apis/bot/v2/hook/xxx"), \
         patch("app.services.preferences.get_feishu_webhook_secret", return_value=""), \
         patch("app.services.preferences.get_wecom_webhook_url", return_value=None), \
         patch("app.services.preferences.get_custom_webhook_url", return_value=None), \
         patch("app.services.quote_service._monitor_name_map",
               return_value=name_map if name_map is not None else {"000995.SZ": "德豪润达"}), \
         patch("app.services.quote_service._WEBHOOK_EXECUTOR") as ex:
        ex.submit = lambda fn, *a, **k: sent.append((a[1], a[2]))  # title, body
        svc._maybe_send_paper_webhook(events, enriched, quote_extra)
    return sent


_EVENT = {
    "source": "paper", "type": "auto_order", "symbol": "000995.SZ",
    "rule_id": "mr_test", "side": "sell", "qty": 1500,
    "message": "自动跟单触发卖出下单 (次日开盘) 1500股",
}


def test_body_has_name_strategy_and_quote():
    """完整信息: 代码+名称、成交描述、策略名、现价与涨跌幅。"""
    svc = _service()
    enriched = pl.DataFrame({"symbol": ["000995.SZ"], "close": [12.34]})
    quote_extra = pl.DataFrame({"symbol": ["000995.SZ"], "change_pct": [-0.0523]})

    (title, body), = _capture(svc, [_EVENT], enriched, quote_extra)

    assert title == "模拟盘成交"
    assert "000995.SZ" in body and "德豪润达" in body, "必须带股票名称"
    assert "卖出下单" in body
    assert "策略「策略监控 · 竞价早封开板·竞昨比前9」" in body, "必须说明哪条策略触发"
    assert "现价 12.34" in body
    assert "-5.2%" in body, "涨跌幅按小数制转百分比"


def test_body_degrades_when_quote_missing():
    """没有实时快照时只缺价位, 名称与策略仍在 (不能整条丢失)。"""
    svc = _service()
    (_, body), = _capture(svc, [_EVENT], enriched=None, quote_extra=None)
    assert "德豪润达" in body
    assert "策略「" in body
    assert "现价" not in body


def test_body_degrades_when_rule_missing():
    """规则已被删除时 rule_id 查不到名字: 不报错、不出现空「策略「」」。"""
    svc = _service(rule_name=None)
    (_, body), = _capture(svc, [_EVENT], name_map={})
    assert "000995.SZ" in body
    assert "策略「" not in body
    assert "卖出下单" in body


def test_body_without_name_map_key_falls_back_to_symbol():
    svc = _service()
    (_, body), = _capture(svc, [_EVENT], name_map={})
    assert body.startswith("000995.SZ"), "无名称时以代码开头, 不留多余空格"


def test_fill_event_without_rule_id_still_pushes():
    """手动成交没有 rule_id, 正文不拼策略段。"""
    svc = _service()
    manual = {**_EVENT, "type": "trade", "rule_id": "", "message": "买入成交 1000股"}
    (_, body), = _capture(svc, [manual])
    assert "买入成交 1000股" in body
    assert "策略「" not in body


def test_no_webhook_configured_returns_early():
    svc = _service()
    with patch("app.services.preferences.get_feishu_webhook_url", return_value=None), \
         patch("app.services.preferences.get_wecom_webhook_url", return_value=None), \
         patch("app.services.preferences.get_custom_webhook_url", return_value=None):
        svc._maybe_send_paper_webhook([_EVENT])  # 不抛异常即可


def test_switch_off_sends_nothing():
    """开关关闭: 模拟盘成交不推送, 即使 Webhook 已配置。"""
    svc = _service()
    sent: list[tuple] = []
    with patch("app.services.preferences.get_paper_webhook_enabled", return_value=False), \
         patch("app.services.preferences.get_feishu_webhook_url",
               return_value="https://open.feishu.cn/open-apis/bot/v2/hook/xxx"), \
         patch("app.services.quote_service._WEBHOOK_EXECUTOR") as ex:
        ex.submit = lambda fn, *a, **k: sent.append((a[1], a[2]))
        svc._maybe_send_paper_webhook([_EVENT])
    assert sent == [], "模拟盘推送开关关闭时不应投递任何消息"


def test_switch_off_does_not_block_rule_alerts():
    """关键回归: 关掉模拟盘推送后, 监控规则告警仍走自己的 webhook_channels。"""
    from app.services.quote_service import QuoteService as QS

    svc = QS.__new__(QS)
    svc._app_state = MagicMock()
    engine = MagicMock()
    engine.rules = {"mr_test": {"name": "策略监控 · 竞价早封开板·竞昨比前9",
                                "webhook_channels": ["feishu"]}}
    svc._app_state.monitor_engine = engine

    rule_ev = {"source": "strategy", "rule_id": "mr_test", "symbol": "600198.SH",
               "name": "大唐电信", "message": "触发买入"}
    sent: list[tuple] = []
    with patch("app.services.preferences.get_paper_webhook_enabled", return_value=False), \
         patch("app.services.preferences.get_feishu_webhook_url",
               return_value="https://open.feishu.cn/open-apis/bot/v2/hook/xxx"), \
         patch("app.services.preferences.get_feishu_webhook_secret", return_value=""), \
         patch("app.services.preferences.get_wecom_webhook_url", return_value=None), \
         patch("app.services.preferences.get_custom_webhook_url", return_value=None), \
         patch("app.services.email_adapter.is_configured", return_value=False), \
         patch("app.services.quote_service._WEBHOOK_EXECUTOR") as ex:
        ex.submit = lambda fn, *a, **k: sent.append((a[1], a[2]))
        svc._maybe_send_webhook([rule_ev], engine)

    assert len(sent) == 1, "规则告警推送不受模拟盘开关影响"
    assert "大唐电信" in sent[0][1]


def test_default_is_off_when_preference_missing(tmp_path, monkeypatch):
    """偏好里没有这个键 (新装/重置/换机器) 时默认关闭。

    回归背景: 默认开启时, 为了收策略告警而配置的飞书地址会把自动跟单的
    成交/下单一起推出去; 偏好文件一重置模拟盘推送就又回来。
    """
    import json

    from app.services import preferences

    cfg = tmp_path / "preferences.json"
    cfg.write_text(json.dumps({"feishu_webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/x"}))
    monkeypatch.setattr(preferences, "_path", lambda: cfg)
    preferences._invalidate_cache()  # 丢弃真实偏好文件的 mtime 签名缓存

    assert preferences.get_paper_webhook_enabled() is False
    assert preferences.set_paper_webhook_enabled(True) is True
    assert preferences.get_paper_webhook_enabled() is True
    assert preferences.set_paper_webhook_enabled(False) is False
    assert preferences.get_paper_webhook_enabled() is False
