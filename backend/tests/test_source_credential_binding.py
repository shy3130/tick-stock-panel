"""Credential authorization uses configuration metadata only."""
import pytest

from app.data_providers.custom import loader


def source(name="sample", ref="SAMPLE_FEED", url="https://feed.example/v1"):
    return {
        "name": name,
        "auth": {"type": "bearer", "token_env": ref},
        "datasets": {"daily": {"url": url}},
    }


def test_draft_can_reuse_approved_origin_and_reference(monkeypatch):
    monkeypatch.setattr(loader, "get_config_dict", lambda name: source() if name == "sample" else None)
    loader.validate_draft_credentials(source(url="https://FEED.example:443/v2"))
    loader.validate_draft_credentials({"name": "new", "auth": {"type": "none"}})


@pytest.mark.parametrize("draft", [
    source(name="another"), source(ref="OTHER_FEED"), source(url="https://mirror.example/v1"),
    source(url="http://feed.example/v1"), source(url="https://feed.example:8443/v1"),
    {**source(), "datasets": {**source()["datasets"], "minute": {"url": "https://other.example"}}},
])
def test_draft_changes_require_local_authorization(monkeypatch, draft):
    monkeypatch.setattr(loader, "get_config_dict", lambda name: source() if name == "sample" else None)
    with pytest.raises(ValueError, match="本地 YAML"):
        loader.validate_draft_credentials(draft)


def test_management_gate_covers_draft_test_and_configuration_writes():
    from app.api.auth import require_management
    from app.api.settings import router

    expected = {("/data-sources", "POST"), ("/data-sources/test", "POST"),
                ("/data-sources/{name}", "DELETE"), ("/data-sources/reload", "POST")}
    protected = {(route.path.removeprefix("/api/settings"), method)
                 for route in router.routes for method in route.methods
                 if any(dep.call is require_management for dep in route.dependant.dependencies)}
    assert expected <= protected


def test_unbound_source_is_rejected_before_provider_construction_or_persistence(tmp_path, monkeypatch):
    monkeypatch.setattr(loader, "data_sources_dir", lambda: tmp_path)
    monkeypatch.setattr(loader, "get_config_dict", lambda name: None)
    draft = source()
    with pytest.raises(ValueError, match="本地 YAML"):
        loader.create_provider(draft)
    with pytest.raises(ValueError, match="本地 YAML"):
        loader.save_config("sample", draft)
    assert list(tmp_path.iterdir()) == []
