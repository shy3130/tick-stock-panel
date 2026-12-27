"""回归测试: 实时行情模式判定 — 免费档不再提供自选实时降级。

watchlist(自选前 5 只)模式已于 2026-08 移除: 自定义实时源(如 fuyao)的
全市场快照免费且更优, TickFlow 免费档不再保留降级通路。锁定判定结果,
防止该通路被无意恢复。
"""
import pytest

from app.data_providers import custom
from app.services.quote_service import QuoteService


def test_custom_realtime_source_is_full_market(monkeypatch):
    """自定义实时源(如 fuyao)无视 TickFlow 档位, 恒为全市场。"""
    from app.services import preferences
    monkeypatch.setattr(preferences, "get_realtime_data_provider", lambda: "fuyao")
    monkeypatch.setattr(custom, "list_plugins", lambda: [
        {"name": "fuyao", "datasets": ["realtime"], "available": True},
    ])
    monkeypatch.setattr(QuoteService, "_current_tier", lambda: "free")
    assert QuoteService.realtime_mode() == "full_market"


@pytest.mark.parametrize(("datasets", "available"), [(["daily"], True), (["realtime"], False)])
def test_unusable_realtime_source_cannot_borrow_another_sources_capability(monkeypatch, datasets, available):
    from app.services import preferences

    monkeypatch.setattr(preferences, "get_realtime_data_provider", lambda: "pending")
    monkeypatch.setattr(custom, "list_plugins", lambda: [
        {"name": "pending", "datasets": datasets, "available": available},
        {"name": "other", "datasets": ["realtime"], "available": True},
    ])
    monkeypatch.setattr(QuoteService, "_current_tier", lambda: "pro")
    assert not QuoteService.is_realtime_allowed()


def test_unknown_tickflow_tier_does_not_grant_realtime(monkeypatch):
    from app.services import preferences

    monkeypatch.setattr(preferences, "get_realtime_data_provider", lambda: "tickflow")
    monkeypatch.setattr(QuoteService, "_current_tier", lambda: "unknown")
    assert not QuoteService.is_realtime_allowed()


def test_removed_realtime_source_is_unavailable_even_with_paid_tickflow(monkeypatch):
    from app.services import preferences

    monkeypatch.setattr(preferences, "load", lambda: {"realtime_data_provider": "removed-source"})
    monkeypatch.setattr(QuoteService, "_current_tier", lambda: "pro")
    assert not QuoteService.is_realtime_allowed()


def test_empty_cached_tier_does_not_crash_realtime_check(monkeypatch):
    monkeypatch.setattr("app.services.preferences.get_realtime_data_provider", lambda: "tickflow")
    monkeypatch.setattr("app.tickflow.policy.tier_label", lambda: "  ")
    assert not QuoteService.is_realtime_allowed()


def test_tickflow_free_has_no_realtime(monkeypatch):
    """TickFlow 免费档 = 无实时(不再降级为自选模式)。"""
    from app.services import preferences
    monkeypatch.setattr(preferences, "get_realtime_data_provider", lambda: "tickflow")
    monkeypatch.setattr(QuoteService, "_current_tier", lambda: "free")
    assert QuoteService.realtime_mode() == "none"
    assert QuoteService.is_realtime_allowed() is False


def test_tickflow_paid_is_full_market(monkeypatch):
    from app.services import preferences
    monkeypatch.setattr(preferences, "get_realtime_data_provider", lambda: "tickflow")
    monkeypatch.setattr(QuoteService, "_current_tier", lambda: "pro")
    assert QuoteService.realtime_mode() == "full_market"
