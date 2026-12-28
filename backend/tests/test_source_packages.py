from __future__ import annotations

import io
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import secrets_store
from app.api.settings import PluginKeyIn, save_plugin_key
from app.custom.source_packages.routes import router
from app.data_providers.base import ProviderRequestError
from app.data_providers.custom import loader, packages
from app.data_providers.custom.managed import ManagedProvider
from app.services import preferences

CODE = '''from types import SimpleNamespace
from .client import price
name = "demo_source"
def probe_api_key(key):
    return key == "valid-key", "ok" if key == "valid-key" else "invalid"
class Provider:
    name = "demo_source"
    config = SimpleNamespace(datasets={"realtime": {}})
    def get_realtime(self):
        return [{"symbol": "600000.SH", "last": price, "change_pct": 0.02}]
    def close(self):
        pass
'''

AUCTION_DATASETS = ["auction_process", "auction_match"]
AUCTION_CODE = CODE + '''
Provider.config.datasets = dict.fromkeys(("auction_process", "auction_match"))
Provider.get_auction_process = lambda self, symbol, date: []
Provider.get_auction_match = lambda self, symbols, date: []
'''


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(packages.settings, "data_dir", tmp_path)
    monkeypatch.setattr(loader, "plugins_dir", lambda: tmp_path / "builtins")
    monkeypatch.setattr(loader, "_PROVIDERS", {})
    monkeypatch.setattr(loader, "_PLUGIN_STATUS", {})
    monkeypatch.setattr(packages, "_started", set())
    monkeypatch.setattr(secrets_store, "_cache", None)
    monkeypatch.setattr(secrets_store, "_cache_sig", None)
    monkeypatch.setattr(preferences, "_cache", None)
    monkeypatch.setattr(preferences, "_cache_sig", None)
    return tmp_path


def bundle(version="1.0.0", *, code=CODE, extra=None, **changes):
    doc = dict(name="demo_source", display_name="演示数据源", version=version,
               plugin_api_version=1, entry="provider:Provider", datasets=["realtime"], runtime="none")
    doc.update(changes)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("plugin.yaml", yaml.safe_dump(doc))
        archive.writestr("provider.py", code)
        archive.writestr("client.py", f"price = {int(version.split('.')[0])}\n")
        for name, value in (extra or {}).items():
            archive.writestr(name, value)
    return buf.getvalue()


def install(data):
    preview, _ = packages.inspect_archive(data)
    return packages.install(data, preview["digest"])


def cold_restart():
    loader._PROVIDERS = {}
    loader._PLUGIN_STATUS = {}
    packages._started.clear()
    packages.discover()


def test_inspection_does_not_execute_code(isolated):
    data = bundle(code="raise RuntimeError('must not execute during preview')")
    preview, _ = packages.inspect_archive(data)
    assert preview["manifest"]["name"] == "demo_source"
    assert not loader.names()
    with pytest.raises(ValueError, match="加载失败"):
        packages.install(data, preview["digest"])
    assert packages.read_state("demo_source") is None


def test_install_routes_and_reload_keeps_instance(isolated):
    install(bundle())
    provider = loader.get_provider("demo_source")
    assert provider.get_realtime()[0]["last"] == 1
    assert loader.provider_has_dataset("demo_source", "realtime")
    assert not loader.is_builtin("demo_source")
    assert loader.list_sources() == []
    loader.load_all()
    assert loader.get_provider("demo_source") is provider
    assert loader.list_plugins()[0]["origin"] == "external"


def test_plugin_link_labels_and_markdown_survive_install_and_restart(isolated):
    from app.api.settings import router as settings_router

    fields = {
        "homepage": "https://example.com/docs", "homepage_label": "使用文档",
        "key_manage_url": "https://example.com/account", "key_manage_label": "获取个人 Key",
        "register_url": "https://example.com/register",
        "description": "## 连接说明\n使用 **个人 Key**。",
        "usage_notes": ["阅读 [文档](https://example.com/docs)。"],
    }
    data = bundle(**fields)
    preview, _ = packages.inspect_archive(data)
    assert all(preview["manifest"][key] == value for key, value in fields.items())
    install(data)
    cold_restart()
    app = FastAPI()
    app.include_router(settings_router)
    with TestClient(app) as client:
        response = client.get("/api/settings/data-sources")
    assert response.status_code == 200
    plugin = next(p for p in response.json()["plugins"] if p["name"] == "demo_source")
    assert all(plugin[key] == value for key, value in fields.items())


@pytest.mark.parametrize("field", ["homepage_label", "key_manage_label"])
@pytest.mark.parametrize("value", [123, [], "x" * 201])
def test_plugin_link_labels_require_short_text(isolated, field, value):
    with pytest.raises(ValueError, match=field):
        packages.inspect_archive(bundle(**{field: value}))


def test_plugin_registration_link_requires_https(isolated):
    with pytest.raises(ValueError, match="register_url 必须使用 HTTPS"):
        packages.inspect_archive(bundle(register_url="http://example.com/register"))


def test_key_first_probe_then_save_and_only_refresh_target(isolated):
    other = SimpleNamespace(close=lambda: pytest.fail("unrelated provider closed"))
    loader._PROVIDERS["other"] = other
    install(bundle(api_key_env="DEMO_KEY"))
    handle = loader.get_provider("demo_source")
    with pytest.raises(ProviderRequestError):
        handle.get_realtime()
    assert not save_plugin_key(PluginKeyIn(plugin="demo_source", api_key="bad"))["ok"]
    assert not secrets_store.load()
    result = save_plugin_key(PluginKeyIn(plugin="demo_source", api_key="valid-key"))
    assert result["ok"] and result["plugin_available"]
    assert handle.get_realtime()[0]["last"] == 1
    assert loader.get_provider("other") is other
    assert secrets_store.load()["demo_source_api_key"] == "valid-key"


def test_upgrade_restart_rollback_and_failed_upgrade(isolated):
    install(bundle())
    install(bundle("2.0.0"))
    loader.load_all()
    assert loader.get_provider("demo_source").get_realtime()[0]["last"] == 1
    assert loader.list_plugins()[0]["pending_version"] == "2.0.0"
    cold_restart()
    assert loader.get_provider("demo_source").get_realtime()[0]["last"] == 2
    packages.manage("demo_source", "rollback")
    cold_restart()
    assert loader.get_provider("demo_source").get_realtime()[0]["last"] == 1
    install(bundle("3.0.0", code="raise RuntimeError('broken')"))
    cold_restart()
    assert loader.get_provider("demo_source").get_realtime()[0]["last"] == 1
    assert "失败" in loader.list_plugins()[0]["update_error"]


def test_same_version_collision_and_preview_digest(isolated):
    data = bundle()
    install(data)
    assert "已安装" in install(data)["message"]
    with pytest.raises(ValueError, match="相同版本"):
        install(bundle(extra={"readme.md": "different"}))
    with pytest.raises(ValueError, match="预览不一致"):
        packages.install(bundle("2.0.0"), "0" * 64)


def test_pending_replacement_preview_rejects_stale_install_state(isolated):
    install(bundle())
    next_data = bundle("3.0.0")
    preview, _ = packages.inspect_archive(next_data)
    install(bundle("2.0.0"))
    with pytest.raises(ValueError, match="状态已变化"):
        packages.install(next_data, preview["digest"], preview["revision"])
    current, _ = packages.inspect_archive(next_data)
    assert current["installed_version"] == "1.0.0"
    assert current["pending_version"] == "2.0.0"


@pytest.mark.parametrize("filename", ["../escape.py", "/escape.py", "a\\b.py", "a/../b.py", "CON.py", "client.PY", "x.dll", "a./b.py"])
def test_archive_paths_and_payload_limits(isolated, filename):
    with pytest.raises(ValueError):
        packages.inspect_archive(bundle(extra={filename: "pass"}))
    assert not (isolated.parent / "escape.py").exists()


def test_manifest_contract_and_dependency_compatibility(isolated):
    for changes in ({"plugin_api_version": 9}, {"entry": "app.other:Provider"}, {"datasets": ["invented"]}):
        with pytest.raises(ValueError):
            packages.inspect_archive(bundle(**changes))
    data = bundle(requires_python=">=99")
    preview, _ = packages.inspect_archive(data)
    assert preview["errors"]
    with pytest.raises(ValueError, match="requires_python"):
        packages.install(data, preview["digest"])


def test_name_conflict_and_yaml_mutation_rejected(isolated):
    loader.plugins_dir().mkdir()
    (loader.plugins_dir() / "demo_source").mkdir()
    with pytest.raises(ValueError, match="冲突"):
        install(bundle())
    (loader.plugins_dir() / "demo_source").rmdir()
    install(bundle())
    with pytest.raises(ValueError):
        loader.save_config("demo_source", {})
    with pytest.raises(ValueError):
        loader.delete_config("demo_source")


def test_disable_uninstall_blocks_all_routing_references(isolated, monkeypatch):
    install(bundle())
    monkeypatch.setattr(preferences, "load", lambda: {"depth5_data_provider": "demo_source"})
    for action in ("disable", "remove"):
        with pytest.raises(ValueError, match="先切换"):
            packages.manage("demo_source", action)
    monkeypatch.setattr(preferences, "load", lambda: {})
    secrets_store.save({"demo_source_api_key": "keep-me"})
    packages.manage("demo_source", "disable")
    assert not loader.list_plugins()[0]["available"]
    with pytest.raises(ProviderRequestError):
        loader.get_provider("demo_source").get_realtime()
    packages.manage("demo_source", "enable")
    assert loader.list_plugins()[0]["available"]
    packages.manage("demo_source", "remove")
    cold_restart()
    assert not loader.names()
    assert not packages.directory("demo_source").exists()
    assert secrets_store.load()["demo_source_api_key"] == "keep-me"


def test_confirmed_uninstall_resets_only_its_routes_and_preserves_keys(isolated):
    from app.data_providers.capabilities import CAPABILITY_REGISTRY

    install(bundle())
    routes = {cap["field"]: "demo_source" for cap in CAPABILITY_REGISTRY if cap["field"]}
    routes["daily_data_provider"] = "other_source"
    routes["depth5_data_provider"] = "DEMO_SOURCE"
    preferences.save({**routes, "realtime_quotes_enabled": False})
    secrets_store.save({"demo_source_api_key": "keep-me"})

    result = packages.manage("demo_source", "remove", reset_routes=True)

    expected = {cap["field"]: cap["default"] for cap in CAPABILITY_REGISTRY if cap["field"]}
    expected["daily_data_provider"] = "other_source"
    assert preferences.load() == {**expected, "realtime_quotes_enabled": False}
    assert "恢复默认" in result["message"]
    assert packages.read_state("demo_source")["remove"]
    with pytest.raises(ProviderRequestError):
        loader.get_provider("demo_source").get_realtime()
    cold_restart()
    assert not loader.names()
    assert not packages.directory("demo_source").exists()
    assert secrets_store.load()["demo_source_api_key"] == "keep-me"


def test_uninstall_restores_installation_when_routing_write_fails(isolated, monkeypatch):
    install(bundle())
    preferences.save({"realtime_data_provider": "demo_source"})
    before = packages.read_state("demo_source")
    provider = loader.get_provider("demo_source")

    def fail_write(_updates):
        raise OSError("preferences are read-only")

    monkeypatch.setattr(preferences, "save", fail_write)
    with pytest.raises(OSError, match="read-only"):
        packages.manage("demo_source", "remove", reset_routes=True)
    assert packages.read_state("demo_source") == before
    assert preferences.load()["realtime_data_provider"] == "demo_source"
    assert provider.get_realtime()[0]["last"] == 1


def test_uninstall_keeps_routes_when_installation_write_fails(isolated, monkeypatch):
    install(bundle())
    preferences.save({"depth5_data_provider": "demo_source"})
    before = packages.read_state("demo_source")

    def fail_write(_name, _state):
        raise OSError("plugin state is read-only")

    monkeypatch.setattr(packages, "write_state", fail_write)
    with pytest.raises(OSError, match="read-only"):
        packages.manage("demo_source", "remove", reset_routes=True)
    assert preferences.load()["depth5_data_provider"] == "demo_source"
    assert packages.read_state("demo_source") == before
    assert loader.get_provider("demo_source").get_realtime()[0]["last"] == 1


def test_uninstall_restores_routes_and_provider_when_refresh_fails(isolated, monkeypatch):
    install(bundle())
    preferences.save({"realtime_data_provider": "demo_source"})
    before = packages.read_state("demo_source")
    original_refresh = loader.refresh_plugin
    calls = 0

    def fail_once(name):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ValueError("cannot refresh plugin")
        return original_refresh(name)

    monkeypatch.setattr(loader, "refresh_plugin", fail_once)
    with pytest.raises(ValueError, match="cannot refresh"):
        packages.manage("demo_source", "remove", reset_routes=True)
    assert packages.read_state("demo_source") == before
    assert preferences.get_realtime_data_provider() == "demo_source"
    assert loader.get_provider("demo_source").get_realtime()[0]["last"] == 1


def test_management_api_accepts_confirmed_route_reset_and_refreshes_capabilities(isolated, monkeypatch):
    from app.tickflow import policy

    monkeypatch.setattr("app.services.auth.is_configured", lambda: False)
    sentinel = object()
    monkeypatch.setattr(policy, "detect_capabilities", lambda: sentinel)
    install(bundle())
    preferences.save({"realtime_data_provider": "demo_source"})
    app = FastAPI()
    app.include_router(router)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        refused = client.post("/api/custom/source-packages/demo_source/manage", json={"action": "remove"})
        assert refused.status_code == 400
        result = client.post("/api/custom/source-packages/demo_source/manage", json={"action": "remove", "reset_routes": True})
        assert result.status_code == 200
        assert preferences.get_realtime_data_provider() == "tickflow"
        assert app.state.capabilities is sentinel


def test_cannot_route_back_to_a_plugin_pending_uninstall(isolated):
    from fastapi import HTTPException

    from app.api.settings import DataProvidersIn, update_data_providers

    install(bundle())
    packages.manage("demo_source", "remove")
    with pytest.raises(HTTPException, match="等待卸载"):
        update_data_providers(DataProvidersIn(realtime_data_provider="demo_source"), SimpleNamespace())
    assert "realtime_data_provider" not in preferences.load()


def test_uninstall_serializes_with_a_concurrent_routing_request(isolated, monkeypatch):
    from fastapi import HTTPException

    from app.api.settings import DataProvidersIn, update_data_providers

    install(bundle())
    preferences.save({"realtime_data_provider": "demo_source"})
    saving, finish = threading.Event(), threading.Event()
    original_save = preferences.save

    def delayed_save(updates):
        saving.set()
        assert finish.wait(3)
        return original_save(updates)

    monkeypatch.setattr(preferences, "save", delayed_save)
    with ThreadPoolExecutor(max_workers=2) as executor:
        removal = executor.submit(packages.manage, "demo_source", "remove", reset_routes=True)
        assert saving.wait(3)
        routing = executor.submit(
            update_data_providers,
            DataProvidersIn(realtime_data_provider="demo_source"),
            SimpleNamespace(),
        )
        finish.set()
        removal.result(timeout=3)
        with pytest.raises(HTTPException, match="等待卸载"):
            routing.result(timeout=3)
    assert preferences.get_realtime_data_provider() == "tickflow"


def test_handle_delays_close_until_stream_consumed():
    closed = []
    class Source:
        def iter_daily(self):
            yield 1
            yield 2
        def close(self):
            closed.append(self)
    old, new = Source(), Source()
    handle = ManagedProvider(old)
    stream = handle.iter_daily()
    handle.replace(new)
    assert not closed
    assert list(stream) == [1, 2]
    assert closed == [old]
    handle.close()
    assert closed == [old, new]


def test_handle_delays_close_during_concurrent_request():
    started, finish = threading.Event(), threading.Event()
    closed = []
    class Source:
        def get_realtime(self):
            started.set()
            assert finish.wait(3)
            return [1]
        def close(self):
            closed.append(self)
    old, new = Source(), Source()
    handle = ManagedProvider(old)
    worker = threading.Thread(target=handle.get_realtime)
    worker.start()
    assert started.wait(3)
    handle.replace(new)
    assert not closed
    finish.set()
    worker.join(3)
    assert closed == [old]


def test_management_auth_and_upload_api(isolated, monkeypatch):
    from app.services import auth
    monkeypatch.setattr(auth, "is_configured", lambda: False)
    app = FastAPI()
    app.include_router(router)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        assert client.post("/api/custom/source-packages/inspect", files={"file": ("source.zip", bundle())}, headers={"Origin": "https://evil.example"}).status_code == 403
        preview = client.post("/api/custom/source-packages/inspect", files={"file": ("source.zip", bundle())})
        assert preview.status_code == 200
        result = client.post("/api/custom/source-packages/install", files={"file": ("source.zip", bundle())}, data={"digest": preview.json()["digest"]})
        assert result.status_code == 200
        assert client.post("/api/custom/source-packages/demo_source/manage", json={"action": "disable"}).status_code == 200
    with TestClient(app, base_url="http://localhost", client=("192.168.1.3", 50000)) as client:
        assert client.post("/api/custom/source-packages/inspect", files={"file": ("s.zip", bundle())}).status_code == 403


def test_valid_key_with_failed_initialization_restores_original(isolated):
    code = CODE.replace('    def get_realtime(self):', '''    def __init__(self):
        from app import secrets_store
        if secrets_store.load().get("demo_source_api_key") == "valid-key":
            raise RuntimeError("constructor failed")
    def get_realtime(self):''')
    install(bundle(code=code, api_key_env="DEMO_KEY"))
    secrets_store.save({"demo_source_api_key": "old-key"})
    loader.refresh_plugin("demo_source")
    original = loader.get_provider("demo_source")
    assert original.get_realtime()
    result = save_plugin_key(PluginKeyIn(plugin="demo_source", api_key="valid-key"))
    assert not result["ok"]
    assert secrets_store.load()["demo_source_api_key"] == "old-key"
    assert original.get_realtime()
    assert loader.list_plugins()[0]["available"]


def test_disabled_plugin_does_not_execute_pending_version_on_start(isolated):
    install(bundle())
    packages.manage("demo_source", "disable")
    install(bundle("2.0.0", code="raise RuntimeError('must not run')"))
    cold_restart()
    assert loader.list_plugins()[0]["pending_version"] == "2.0.0"
    assert loader.list_plugins()[0]["version"] == "1.0.0"
    assert not loader.list_plugins()[0]["available"]


def test_bad_package_does_not_hide_healthy_provider(isolated):
    install(bundle())
    path = packages.root() / "broken"
    path.mkdir()
    (path / "state.json").write_text('{"schema": 999}')
    packages.discover()
    assert loader.get_provider("demo_source").get_realtime()
    assert not next(p for p in loader.list_plugins() if p["name"] == "broken")["available"]
    assert loader.provider_has_dataset("broken", "daily")
    with pytest.raises(ProviderRequestError):
        loader.get_provider("broken").get_daily([])


def test_zip_symlink_is_rejected(isolated):
    data = io.BytesIO(bundle())
    with zipfile.ZipFile(data, "a") as archive:
        info = zipfile.ZipInfo("link.py")
        info.create_system = 3
        info.external_attr = 0o120777 << 16
        archive.writestr(info, "../outside")
    with pytest.raises(ValueError, match="符号链接"):
        packages.inspect_archive(data.getvalue())


def test_external_capability_matrix_marks_unconfigured_route_unusable(isolated):
    from app.data_providers.capabilities import build_capability_matrix
    install(bundle(api_key_env="DEMO_KEY"))
    matrix = build_capability_matrix({"realtime_data_provider": "demo_source"})
    realtime = next(row for row in matrix["capabilities"] if row["id"] == "realtime")
    assert realtime["current"] == "demo_source"
    assert not realtime["usable"]
    assert realtime["pending"][0]["name"] == "demo_source"


def test_auction_api_and_capabilities_reject_source_without_key(isolated, monkeypatch):
    from app.data_providers.capability_set import Cap

    monkeypatch.delenv("DEMO_AUCTION_KEY", raising=False)
    install(bundle(name="pending_source", code=AUCTION_CODE.replace("demo_source", "pending_source"),
                   datasets=AUCTION_DATASETS, api_key_env="DEMO_AUCTION_KEY"))

    with _auction_client() as client:
        routes = {
            "auction_process_data_provider": "pending_source",
            "auction_match_data_provider": "pending_source",
        }
        assert client.put("/api/settings/preferences/data-providers", json=routes).status_code == 200
        matrix = client.get("/api/settings/capability-matrix").json()["capabilities"]
        for row in matrix:
            if row["id"] in AUCTION_DATASETS:
                assert row["effective"] == "pending_source"
                assert not row["usable"]
                assert row["pending"][0]["name"] == "pending_source"
        assert client.get("/api/auction/process", params={"symbol": "600000.SH"}).status_code == 503
        assert client.get("/api/auction/match", params={"symbols": "600000.SH"}).status_code == 503
        assert not client.app.state.capabilities.has(Cap.AUCTION_PROCESS)
        assert not client.app.state.capabilities.has(Cap.AUCTION_MATCH)


def _auction_client():
    from app.api.auction import router as auction_router
    from app.api.settings import router as settings_router

    app = FastAPI()
    app.include_router(router)
    app.include_router(settings_router)
    app.include_router(auction_router)
    return TestClient(app, base_url="http://localhost", client=("127.0.0.1", 40000))


@pytest.mark.parametrize("apply_other_source", [False, True], ids=["reset", "apply"])
def test_reset_or_apply_releases_auction_plugin(isolated, apply_other_source):
    install(bundle(code=AUCTION_CODE, datasets=AUCTION_DATASETS))
    install(bundle(name="other_source", code=CODE.replace("demo_source", "other_source")))
    route_url = "/api/settings/preferences/data-providers"
    manage_url = "/api/custom/source-packages/demo_source/manage"
    auction_url = "/api/auction/process?symbol=600000.SH"
    with _auction_client() as client:
        matrix = client.get("/api/settings/capability-matrix").json()["capabilities"]
        auction_fields = {row["field"] for row in matrix if row["id"] in AUCTION_DATASETS}
        saved = client.put(route_url, json=dict.fromkeys(auction_fields, "demo_source"))
        assert saved.status_code == 200
        assert client.get(auction_url).json()["provider"] == "demo_source"
        assert client.post(manage_url, json={"action": "disable"}).status_code == 400

        routing = {row["field"]: row["default"] for row in matrix}
        if apply_other_source:
            routing["realtime_data_provider"] = "other_source"
        saved = client.put(route_url, json=routing)
        assert saved.status_code == 200
        assert saved.json() == routing
        assert client.get(auction_url).status_code == 503
        assert client.post(manage_url, json={"action": "disable"}).status_code == 200


def test_reload_picks_up_manually_changed_credentials(isolated):
    install(bundle(api_key_env="DEMO_KEY"))
    handle = loader.get_provider("demo_source")
    assert not loader.list_plugins()[0]["available"]
    secrets_store.save({"demo_source_api_key": "valid-key"})
    loader.load_all()
    assert loader.get_provider("demo_source") is handle
    assert loader.list_plugins()[0]["available"]
    secrets_store.clear("demo_source_api_key")
    loader.load_all()
    assert not loader.list_plugins()[0]["available"]
    with pytest.raises(ProviderRequestError):
        handle.get_realtime()
