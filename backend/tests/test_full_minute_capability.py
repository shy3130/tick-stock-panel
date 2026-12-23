"""全量分钟能力 (Cap.INTRADAY_UNIVERSE) 契约。

- 能力位存在且值为 "intraday.universe"
- tiers.yaml 仅 expert 档声明该能力 (Pro/自定义源天然没有)
- 探测层注册了该能力的探测调用, 显示标签为「全量分钟」
- 缓存 schema 已 bump (旧 capabilities.json 触发重探测)
- 盘中分钟服务门控挂在该能力位上
"""
from pathlib import Path
from types import SimpleNamespace

import polars as pl

from app.services.minute_refresh import MinuteRefreshService
from app.tickflow.capabilities import Cap, CapabilityLimits, CapabilitySet
from app.tickflow.policy import _CACHE_SCHEMA_VERSION, _CAP_ALIASES, _load_tiers_yaml


def test_capability_enum_value():
    assert Cap("intraday.universe") is Cap.INTRADAY_UNIVERSE


def test_tiers_yaml_grants_universe_to_expert_only():
    tiers = _load_tiers_yaml()
    assert "intraday.universe" in tiers["expert"]
    for tier in ("free", "starter", "pro"):
        assert "intraday.universe" not in tiers[tier]


def test_policy_labels_and_cache_schema():
    assert _CAP_ALIASES[Cap.INTRADAY_UNIVERSE] == "全量分钟"
    assert _CACHE_SCHEMA_VERSION >= 6


def test_service_gate_requires_universe_not_batch_alone():
    class _Repo:
        store = SimpleNamespace(data_dir=Path("."))

        def get_instruments(self) -> pl.DataFrame:
            return pl.DataFrame({"symbol": []})

    def _svc_with(caps: dict) -> MinuteRefreshService:
        svc = MinuteRefreshService(_Repo())
        svc.set_app_state(SimpleNamespace(capabilities=CapabilitySet(caps)))
        return svc

    universe = {Cap.INTRADAY_UNIVERSE: CapabilityLimits(rpm=20)}
    batch_only = {Cap.INTRADAY_BATCH: CapabilityLimits(rpm=60, batch=200)}

    assert _svc_with(universe).capability_ok() is True
    assert _svc_with(batch_only).capability_ok() is False       # 仅有 intraday.batch 不放行
    assert _svc_with({}).capability_ok() is False


def test_startup_full_minute_route_uses_detected_tier(monkeypatch, tmp_path, caplog):
    """能力日志要和实际档位匹配，只有批量分钟时不能显示全量分钟可用。"""
    import logging

    from app.bootstrap import lifespan
    from app.data_providers import capabilities, custom
    from app.extensions import packages
    from app.services import upgrade_guard
    from app.tickflow import policy

    monkeypatch.setattr(custom, "load_all", lambda: None)
    monkeypatch.setattr(custom, "list_sources", lambda: [])
    monkeypatch.setattr(custom, "list_plugins", lambda: [])
    monkeypatch.setattr(capabilities, "_current_routing", lambda: {})
    monkeypatch.setattr(packages, "start_managed_extensions", lambda *_: None)
    monkeypatch.setattr(lifespan, "current_extension_context", lambda **_: None)
    guard = SimpleNamespace(start_background_scan=lambda: None)
    monkeypatch.setattr(upgrade_guard, "UpgradeGuard", lambda _: guard)
    log = logging.getLogger(__name__)
    caplog.set_level(logging.INFO, logger=log.name)
    app = SimpleNamespace(state=SimpleNamespace())
    store = SimpleNamespace(data_dir=tmp_path)
    for tier, cap, expected in (
        ("expert", Cap.INTRADAY_UNIVERSE, "可用"),
        ("pro", Cap.INTRADAY_BATCH, "不可用"),
    ):
        caplog.clear()
        detected = CapabilitySet({cap: CapabilityLimits(rpm=20)})
        monkeypatch.setattr(lifespan, "detect_capabilities", lambda c=detected: c)
        monkeypatch.setattr(policy, "base_tier_name", lambda t=tier: t)
        lifespan._bootstrap_providers_and_extensions(app, store, None, log=log)
        line = next(msg for msg in caplog.messages if "全量分钟" in msg)
        assert line.split()[-1] == expected
