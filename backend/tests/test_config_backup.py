"""配置备份 (导出/导入) — 数据契约与安全边界。

覆盖: 导出打包与脱敏、inspect 预览与冲突统计、恶意 ZIP 拒绝、
apply 的冲突/merge/逐条容错语义、策略安全校验 fail-closed。
"""
from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import polars as pl
import pytest

from app.services import config_backup

SAFE_STRATEGY = '''\
META = {"id": "custom_demo", "name": "demo", "description": "", "tags": []}

import polars as pl

def compute(df: pl.DataFrame) -> pl.DataFrame:
    return df
'''

DEP_STRATEGY_HELPER = "def helper(x):\n    return x\n"

STRATEGY_WITH_DEP = '''\
META = {"id": "custom_withdep", "name": "wd", "description": "", "tags": []}

import _helper

def compute(df):
    return _helper.helper(df)
'''

UNSAFE_STRATEGY = '''\
META = {"id": "custom_evil", "name": "evil", "description": "", "tags": []}

import os

def compute(df):
    return os.system("rm -rf /")
'''


def _write(path: Path, content: str | bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


@pytest.fixture()
def src_env(tmp_path, monkeypatch):
    """源环境: 把全局 data_dir 指到 tmp, 造一份各类别齐全的用户配置。"""
    from app.config import settings as app_settings

    monkeypatch.setattr(app_settings, "data_dir", tmp_path)
    root = tmp_path
    _write(root / "strategies" / "custom" / "custom_demo.py", SAFE_STRATEGY)
    _write(root / "strategies" / "custom" / "_helper.py", DEP_STRATEGY_HELPER)
    _write(root / "strategies" / "custom" / "custom_withdep.py", STRATEGY_WITH_DEP)
    _write(root / "user_data" / "strategy_overrides" / "custom_demo.json", '{"params": {"n": 5}}')
    _write(root / "user_data" / "custom_signals" / "cs_demo.json", '{"id": "cs_demo", "name": "s"}')
    _write(root / "user_data" / "custom_factors" / "uf_demo.json", '{"id": "uf_demo", "formula": "close"}')
    _write(root / "user_data" / "monitor_rules" / "mr_demo.json",
           json.dumps({"id": "mr_demo", "name": "r", "webhook_url": "https://hook/secret",
                       "webhook_channels": ["feishu"]}))
    _write(root / "user_data" / "watchlist_groups.json", '[{"name": "g1", "symbols": ["000001.SZ"]}]')
    pl.DataFrame({"symbol": ["000001.SZ"], "name": ["平安银行"]}).write_parquet(
        root / "user_data" / "watchlist.parquet"
    )
    _write(root / "data_sources" / "my_src.yaml", "name: my_src\nbase_url: https://x\n")
    _write(root / "analysis_menus" / "am_demo.json", '{"id": "am_demo", "title": "m"}')
    _write(root / "ext_data" / "ext1" / "config.json", '{"id": "ext1", "url": "https://y"}')
    _write(root / "user_data" / "preferences.json", json.dumps({
        "quote_interval": 5,
        "feishu_webhook_url": "https://open.feishu.cn/hook/tok",
        "feishu_webhook_secret": "s3cret",
        "wecom_bot_secret": "bot-s3cret",
    }))
    _write(root / "user_data" / "secrets.json", json.dumps({"ai_api_key": "sk-1", "tickflow_api_key": "tf-1"}))
    # 彻底迁移范围内的其余类别
    _write(root / "user_data" / "lots" / "lot_a.json", '{"id": "lot_a", "symbol": "000001.SZ"}')
    _write(root / "paper" / "accounts" / "acc1" / "account.json", '{"id": "acc1", "cash": 100000}')
    _write(root / "paper" / "accounts" / "acc1" / "fills.jsonl", '{"seq": 1}\n{"seq": 2}\n')
    _write(root / "paper" / "accounts" / "acc1" / "nav" / "daily.jsonl", '{"nav": 100000}\n')
    _write(root / "user_data" / "research_candidates.json", '[{"id": "rc1"}]')
    _write(root / "ext_pages" / "mypage" / "page.json", '{"id": "mypage", "title": "p"}')
    _write(root / "ext_pages" / "mypage" / "bundle.js", "export default function P() { return null }")
    _write(root / "sound_packs" / "ding.mp3", b"ID3fakeaudio")
    _write(root / "user_data" / "alerts.jsonl", '{"msg": "m"}\n')
    _write(root / "user_data" / "assistant_sessions.json", '{"sessions": []}')
    _write(root / "user_data" / "auth.json", json.dumps({"password_hash": "h", "sessions": {}}))
    # 派生/临时数据, 任何情况下都不应进入备份
    _write(root / "user_data" / "strategy_cache.json", '{"derived": 1}')
    _write(root / "user_data" / "task_registry.json", '{"tasks": []}')
    yield root


@pytest.fixture(autouse=True)
def _reset_store_caches(monkeypatch):
    """preferences/secrets 是 mtime 签名缓存, 换 data_dir 前后都要清, 防串台。"""
    from app.config import settings
    from app.data_providers.custom import loader
    from app.services import preferences

    # 导出生效配置时不能读到开发机的凭据或已加载插件。
    for field, info in type(settings).model_fields.items():
        if field.startswith("ai_") or field == "tickflow_api_key":
            monkeypatch.setattr(settings, field, info.default)
    monkeypatch.setattr(loader, "list_plugins", lambda: [])
    monkeypatch.delenv("EXT_EXT1_API_KEY", raising=False)
    preferences._invalidate_cache()
    import app.secrets_store as secrets_store

    secrets_store._cache = None
    secrets_store._cache_sig = None
    yield
    preferences._invalidate_cache()
    secrets_store._cache = None
    secrets_store._cache_sig = None


def _zip_entries(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return {name: zf.read(name) for name in zf.namelist()}


def test_strategy_library_backup_roundtrip_and_conflict_policy(src_env, tmp_path, monkeypatch):
    from app.config import settings
    from app.services import strategy_pool

    _, group = strategy_pool.create_group("长期观察")
    strategy_pool.set_pool(["custom_demo", "custom_withdep"])
    strategy_pool.set_strategy_group("custom_demo", group["id"])
    strategy_pool.archive("custom_withdep")
    original = strategy_pool.load_snapshot()
    data, _ = config_backup.build_backup(categories=["strategy_pool"])
    assert "user_data/strategy_pool.json" in _zip_entries(data)
    assert config_backup.inspect_archive(data)["categories"][0]["key"] == "strategy_pool"

    destination = tmp_path / "restored"
    monkeypatch.setattr(settings, "data_dir", destination)
    result = config_backup.apply_archive(data)
    assert result["categories"][0]["imported"] == 1
    restored = strategy_pool.load_snapshot()
    for key in ("pool", "groups", "meta"):
        assert restored[key] == original[key]
    assert strategy_pool.load_snapshot() == restored  # 重启式读取不漂移

    strategy_pool.add("new_local")
    result = config_backup.apply_archive(data)
    assert result["categories"][0]["skipped_conflict"] == 1
    assert "new_local" in strategy_pool.load_snapshot()["pool"]
    result = config_backup.apply_archive(data, allow_overwrite=True)
    assert result["categories"][0]["imported"] == 1
    assert strategy_pool.load_snapshot()["pool"] == original["pool"]


@pytest.mark.parametrize("payload", [
    {"version": 99, "groups": [], "pool": [], "meta": {}},
    {"version": 2, "groups": [], "pool": "invalid", "meta": {}},
    {"version": 2, "groups": [], "pool": [], "meta": []},
])
def test_invalid_strategy_library_restore_preserves_existing(src_env, payload):
    from app.services import strategy_pool

    strategy_pool.add("keep_me")
    path = src_env / "user_data/strategy_pool.json"
    before = path.read_bytes()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"format": config_backup.BACKUP_FORMAT, "version": 1}))
        zf.writestr("user_data/strategy_pool.json", json.dumps(payload))
    result = config_backup.apply_archive(buf.getvalue(), allow_overwrite=True)
    assert result["categories"][0]["failed"]
    assert path.read_bytes() == before


def test_archive_flags_remain_in_factor_and_signal_backup(src_env):
    for directory, name in (("custom_factors", "uf_demo"), ("custom_signals", "cs_demo")):
        path = src_env / "user_data" / directory / f"{name}.json"
        doc = json.loads(path.read_text())
        doc.update(archived=True, archived_at="2026-11-08T10:00:00")
        path.write_text(json.dumps(doc), encoding="utf-8")
    entries = _zip_entries(config_backup.build_backup()[0])
    for name in ("custom_factors/uf_demo", "custom_signals/cs_demo"):
        assert json.loads(entries[f"user_data/{name}.json"])["archived"] is True


def test_old_backups_preserve_library_and_v1_library_restore_is_supported(src_env):
    from app.services import strategy_pool

    strategy_pool.add("local")
    before = strategy_pool.load_snapshot()
    # 已发布版本的备份不包含新文件, 导入它不能把本机策略库清空。
    old_backup, _ = config_backup.build_backup(categories=["preferences"])
    config_backup.apply_archive(old_backup, allow_overwrite=True)
    assert strategy_pool.load_snapshot() == before

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"format": config_backup.BACKUP_FORMAT, "version": 1}))
        zf.writestr("user_data/strategy_pool.json", json.dumps({
            "version": 1, "groups": [{"id": "g", "name": "旧分组"}],
            "entries": [{"id": "a", "group": "g", "added_at": "2025-01-01"}],
            "archived": [{"id": "b", "group": "g", "archived_at": "2025-02-01"}],
        }))
        zf.writestr("user_data/preferences.json", json.dumps({"ui_prefs": {"strategy_pool": '["stale"]'}}))
    result = config_backup.apply_archive(buf.getvalue(), allow_overwrite=True)
    assert not any(category["failed"] for category in result["categories"])
    state = strategy_pool.load_snapshot()
    assert state["pool"] == ["a"]
    assert state["meta"]["b"]["archived"] is True
    assert state["meta"]["a"]["added_at"] == "2025-01-01"
    from app.services import preferences

    assert json.loads(preferences.get_ui_prefs()["strategy_pool"]) == ["a"]


def test_legacy_pool_import_requires_overwrite_and_keeps_group_and_archive_metadata(src_env):
    from app.services import strategy_pool

    _, group = strategy_pool.create_group("保留分组")
    strategy_pool.set_strategy_group("local", group["id"])
    strategy_pool.add("local")
    strategy_pool.archive("archived")
    before_meta = strategy_pool.load_snapshot()["meta"]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"format": config_backup.BACKUP_FORMAT, "version": 1}))
        zf.writestr("user_data/preferences.json", json.dumps({
            "ui_prefs": {"strategy_pool": '["legacy", "archived"]'},
        }))
    config_backup.apply_archive(buf.getvalue())
    assert strategy_pool.load_snapshot()["pool"] == ["local"]
    config_backup.apply_archive(buf.getvalue(), allow_overwrite=True)
    assert strategy_pool.load_snapshot()["pool"] == ["legacy"]
    assert strategy_pool.load_snapshot()["meta"] == before_meta


def test_export_contains_all_categories_and_manifest(src_env):
    data, filename = config_backup.build_backup()
    assert filename.startswith("tsp-config-backup-") and filename.endswith(".zip")
    entries = _zip_entries(data)
    assert "manifest.json" in entries
    expected = {
        "strategies/custom/custom_demo.py",
        "strategies/custom/_helper.py",
        "strategies/custom/custom_withdep.py",
        "user_data/strategy_overrides/custom_demo.json",
        "user_data/custom_signals/cs_demo.json",
        "user_data/custom_factors/uf_demo.json",
        "user_data/monitor_rules/mr_demo.json",
        "user_data/watchlist.parquet",
        "user_data/watchlist_groups.json",
        "user_data/lots/lot_a.json",
        "paper/accounts/acc1/account.json",
        "paper/accounts/acc1/fills.jsonl",
        "paper/accounts/acc1/nav/daily.jsonl",
        "user_data/research_candidates.json",
        "data_sources/my_src.yaml",
        "analysis_menus/am_demo.json",
        "ext_pages/mypage/page.json",
        "ext_pages/mypage/bundle.js",
        "ext_data/ext1/config.json",
        "sound_packs/ding.mp3",
        "user_data/alerts.jsonl",
        "user_data/assistant_sessions.json",
        "user_data/preferences.json",
    }
    assert expected <= set(entries)
    # 敏感与派生数据默认不打包
    assert "user_data/auth.json" not in entries
    assert "user_data/secrets.json" not in entries
    assert "user_data/strategy_cache.json" not in entries
    assert "user_data/task_registry.json" not in entries

    manifest = json.loads(entries["manifest.json"])
    assert manifest["format"] == config_backup.BACKUP_FORMAT
    assert manifest["version"] == config_backup.BACKUP_VERSION
    assert manifest["include_secrets"] is False
    counts = {c["key"]: c["count"] for c in manifest["categories"]}
    assert counts["strategies"] == 3
    assert counts["watchlist"] == 2
    assert counts["paper"] == 3
    assert counts["ext_pages"] == 2
    assert "auth" not in counts and "secrets" not in counts


def test_export_sanitizes_secrets_by_default(src_env):
    entries = _zip_entries(config_backup.build_backup()[0])
    prefs = json.loads(entries["user_data/preferences.json"])
    assert prefs["quote_interval"] == 5
    for key in config_backup.SENSITIVE_PREFERENCE_KEYS:
        assert key not in prefs
    rule = json.loads(entries["user_data/monitor_rules/mr_demo.json"])
    assert "webhook_url" not in rule
    assert rule["webhook_channels"] == ["feishu"]


def test_export_with_secrets_keeps_plaintext(src_env):
    entries = _zip_entries(config_backup.build_backup(categories=config_backup.CATEGORY_KEYS)[0])
    assert "user_data/secrets.json" in entries
    prefs = json.loads(entries["user_data/preferences.json"])
    assert prefs["feishu_webhook_secret"] == "s3cret"
    rule = json.loads(entries["user_data/monitor_rules/mr_demo.json"])
    assert rule["webhook_url"] == "https://hook/secret"
    manifest = json.loads(entries["manifest.json"])
    assert manifest["include_secrets"] is True


def test_export_includes_env_keys_without_secrets_file(src_env, monkeypatch):
    from app.config import settings

    path = src_env / "user_data" / "secrets.json"
    path.unlink()
    monkeypatch.setattr(settings, "ai_api_key", "test-env-ai-key")
    monkeypatch.setattr(settings, "tickflow_api_key", "test-env-tickflow-key")
    monkeypatch.setattr(settings, "ai_base_url", "https://example.test/v1")
    monkeypatch.setattr(settings, "ai_model", "test-env-model")
    monkeypatch.setenv("UNRELATED_BACKUP_TEST_SECRET", "must-not-export")

    entries = _zip_entries(config_backup.build_backup(categories={"secrets"})[0])
    saved = json.loads(entries["user_data/secrets.json"])
    assert saved["ai_api_key"] == "test-env-ai-key"
    assert saved["tickflow_api_key"] == "test-env-tickflow-key"
    assert saved["ai_base_url"] == "https://example.test/v1"
    assert saved["ai_model"] == "test-env-model"
    assert "must-not-export" not in entries["user_data/secrets.json"].decode()
    assert set(entries) == {"manifest.json", "user_data/secrets.json"}
    assert not path.exists()  # 导出不能回写源设备的密钥文件


def test_export_without_configured_keys_has_no_secrets_entry(src_env):
    (src_env / "user_data" / "secrets.json").unlink()
    data, _ = config_backup.build_backup(categories={"secrets"})
    assert set(_zip_entries(data)) == {"manifest.json"}
    assert config_backup.inspect_archive(data)["has_secrets"] is False


@pytest.mark.parametrize("stored_key", ["test-local-key", ""])
def test_export_resolves_plugin_and_ext_keys_with_store_priority(src_env, monkeypatch, stored_key):
    from app.config import settings
    from app.data_providers.custom import loader

    path = src_env / "user_data" / "secrets.json"
    path.write_text(json.dumps({
        "ai_api_key": stored_key,
        "tickflow_api_key": stored_key,
        "sample_api_key": stored_key,
        "ext_ext1_api_key": stored_key,
        "ai_base_url": "https://local.test/v1",
        "ai_round_checkpoint": 0,
        "local_only": "keep",
    }), encoding="utf-8")
    original = path.read_bytes()
    monkeypatch.setattr(settings, "ai_api_key", "test-fallback-key")
    monkeypatch.setattr(settings, "tickflow_api_key", "test-fallback-key")
    monkeypatch.setattr(settings, "ai_base_url", "https://fallback.test/v1")
    monkeypatch.setattr(loader, "list_plugins", lambda: [
        {"name": "sample", "api_key_env": "SAMPLE_BACKUP_API_KEY", "available": False},
        {"name": "no_key"},
    ])
    monkeypatch.setenv("SAMPLE_BACKUP_API_KEY", "test-fallback-key")
    monkeypatch.setenv("EXT_EXT1_API_KEY", "test-fallback-key")

    entries = _zip_entries(config_backup.build_backup(categories={"secrets"})[0])
    saved = json.loads(entries["user_data/secrets.json"])
    for key in ("ai_api_key", "tickflow_api_key", "sample_api_key", "ext_ext1_api_key"):
        assert saved[key] == (stored_key or "test-fallback-key")
    assert saved["ai_base_url"] == "https://local.test/v1"
    assert saved["ai_round_checkpoint"] == 0
    assert saved["local_only"] == "keep"
    assert path.read_bytes() == original


def test_api_env_key_backup_restores_on_new_device(src_env, tmp_path_factory, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app import secrets_store
    from app.api.config_backup import router
    from app.config import settings
    from app.data_providers.custom import loader
    from app.services import auth as auth_service
    from app.services.ext_data import get_ext_api_key

    monkeypatch.setattr(auth_service, "is_configured", lambda: False)
    (src_env / "user_data" / "secrets.json").unlink()
    monkeypatch.setattr(settings, "ai_api_key", "test-env-ai")
    monkeypatch.setattr(settings, "tickflow_api_key", "test-env-tickflow")
    monkeypatch.setattr(settings, "ai_base_url", "https://backup.test/v1")
    monkeypatch.setattr(settings, "ai_model", "backup-test-model")
    monkeypatch.setattr(loader, "list_plugins", lambda: [
        {"name": "sample", "api_key_env": "SAMPLE_BACKUP_API_KEY"},
    ])
    monkeypatch.setenv("SAMPLE_BACKUP_API_KEY", "test-env-plugin")
    monkeypatch.setenv("EXT_EXT1_API_KEY", "test-env-ext")
    app = FastAPI()
    app.include_router(router)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 12345)) as client:
        for params in ({}, {"categories": "preferences"}, {"categories": "auth"}):
            response = client.get("/api/config-backup/export", params=params)
            assert response.status_code == 200
            assert "user_data/secrets.json" not in _zip_entries(response.content)

        response = client.get("/api/config-backup/export", params={"categories": "secrets"})
        assert response.status_code == 200
        archive = response.content
        root = _fresh_env(tmp_path_factory, monkeypatch)
        monkeypatch.setattr(settings, "ai_api_key", "")
        monkeypatch.setattr(settings, "tickflow_api_key", "")
        monkeypatch.setattr(settings, "ai_base_url", "https://new-device.test/v1")
        monkeypatch.setattr(settings, "ai_model", "new-device-model")
        monkeypatch.delenv("SAMPLE_BACKUP_API_KEY")
        monkeypatch.delenv("EXT_EXT1_API_KEY")
        files = {"file": ("backup.zip", archive, "application/zip")}
        preview = client.post("/api/config-backup/inspect", files=files)
        assert preview.status_code == 200
        assert preview.json()["has_secrets"] is True
        restored = client.post("/api/config-backup/apply", files=files, data={"categories": "secrets"})
        assert restored.status_code == 200
        assert restored.json()["secrets_merged"] is True

    assert secrets_store.get_ai_key() == "test-env-ai"
    assert secrets_store.get_tickflow_key() == "test-env-tickflow"
    assert secrets_store.get_ai_config("ai_base_url") == "https://backup.test/v1"
    assert secrets_store.get_ai_config("ai_model") == "backup-test-model"
    assert secrets_store.get_env_backed_secret("sample_api_key", "SAMPLE_BACKUP_API_KEY") == "test-env-plugin"
    assert get_ext_api_key("ext1") == "test-env-ext"
    assert (root / "user_data" / "secrets.json").is_file()


def test_inspect_reports_counts_conflicts_and_secrets(src_env):
    data, _ = config_backup.build_backup(categories=config_backup.CATEGORY_KEYS)
    summary = config_backup.inspect_archive(data)
    assert summary["has_secrets"] is True
    # 23 个常规配置文件 + secrets + auth
    assert summary["total_files"] == 25
    assert summary["conflict_files"] == 25 - 2  # 除偏好/密钥 (merge 语义) 外全部同名冲突
    cats = {c["key"]: c for c in summary["categories"]}
    assert cats["strategies"]["count"] == 3
    assert cats["strategies"]["conflicts"] == 3
    assert cats["preferences"]["conflicts"] == 0
    assert cats["auth"]["count"] == 1


def test_reject_invalid_archives(src_env):
    with pytest.raises(config_backup.ConfigBackupError):
        config_backup.inspect_archive(b"not a zip at all")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("user_data/monitor_rules/x.json", "{}")
    with pytest.raises(config_backup.ConfigBackupError, match="manifest"):
        config_backup.inspect_archive(buf.getvalue())

    def _zip_with_manifest(filename: str, content: bytes, manifest: object) -> bytes:
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as zf:
            if not isinstance(manifest, bytes):
                manifest = json.dumps(manifest)
            zf.writestr("manifest.json", manifest)
            zf.writestr(filename, content)
        return out.getvalue()

    good_manifest = {
        "format": config_backup.BACKUP_FORMAT,
        "version": config_backup.BACKUP_VERSION,
    }
    with pytest.raises(config_backup.ConfigBackupError, match="路径"):
        config_backup.inspect_archive(_zip_with_manifest("../evil.py", "x", good_manifest))
    with pytest.raises(config_backup.ConfigBackupError, match="路径"):
        config_backup.inspect_archive(_zip_with_manifest("..\\evil.py", "x", good_manifest))
    with pytest.raises(config_backup.ConfigBackupError, match="路径"):
        config_backup.inspect_archive(_zip_with_manifest("/etc/passwd", "x", good_manifest))
    with pytest.raises(config_backup.ConfigBackupError, match="版本"):
        config_backup.inspect_archive(_zip_with_manifest(
            "user_data/monitor_rules/x.json", "{}",
            {"format": config_backup.BACKUP_FORMAT, "version": 99},
        ))
    with pytest.raises(config_backup.ConfigBackupError, match="不是本应用"):
        config_backup.inspect_archive(_zip_with_manifest(
            "user_data/monitor_rules/x.json", "{}", {"format": "other", "version": 1},
        ))
    # 防炸弹: 声明尺寸超单文件上限直接拒绝 (重复字节压缩后很小, 测试开销低)
    with pytest.raises(config_backup.ConfigBackupError, match="单文件"):
        config_backup.inspect_archive(_zip_with_manifest(
            "user_data/monitor_rules/big.json",
            b"x" * (config_backup.MAX_FILE_BYTES + 1),
            good_manifest,
        ))


def test_inspect_counts_out_of_scope_entries(src_env):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("manifest.json", json.dumps({
            "format": config_backup.BACKUP_FORMAT,
            "version": config_backup.BACKUP_VERSION,
        }))
        zf.writestr("user_data/unknown_store/x.json", "{}")
        zf.writestr("strategies/builtin/x.py", "y = 1\n")
    summary = config_backup.inspect_archive(out.getvalue())
    assert summary["out_of_scope_files"] == 2
    assert summary["total_files"] == 0


def _fresh_env(tmp_path_factory, monkeypatch):
    """全新环境 (模拟新设备): 只重定向 data_dir, 不造任何文件。"""
    from app.config import settings as app_settings

    root = tmp_path_factory.mktemp("fresh")
    monkeypatch.setattr(app_settings, "data_dir", root)
    return root


def test_apply_into_fresh_env_roundtrip(src_env, tmp_path_factory, monkeypatch):
    data, _ = config_backup.build_backup(categories=config_backup.CATEGORY_KEYS)
    root = _fresh_env(tmp_path_factory, monkeypatch)
    result = config_backup.apply_archive(data)

    imported = {c["key"]: c["imported"] for c in result["categories"]}
    assert imported["strategies"] == 3
    assert imported["monitor_rules"] == 1
    assert imported["watchlist"] == 2
    assert imported["preferences"] == 1
    assert imported["secrets"] == 1
    assert imported["auth"] == 1
    assert imported["lots"] == 1
    assert imported["paper"] == 3
    assert imported["research_candidates"] == 1
    assert imported["ext_pages"] == 2
    assert imported["sound_packs"] == 1
    assert imported["history"] == 2
    assert all(not c["failed"] for c in result["categories"])
    assert result["reload_hints"] == {
        "strategies": True, "custom_signals": True, "monitor_rules": True, "data_sources": True, "watchlist": True,
    }

    assert (root / "strategies" / "custom" / "custom_demo.py").read_text(encoding="utf-8") == SAFE_STRATEGY
    assert (root / "user_data" / "watchlist.parquet").is_file()
    # 嵌套路径与二进制类别按原样落盘
    assert (root / "paper" / "accounts" / "acc1" / "nav" / "daily.jsonl").is_file()
    assert (root / "sound_packs" / "ding.mp3").read_bytes() == b"ID3fakeaudio"

    # 回环: 新环境再导出, 条目集合一致
    data2, _ = config_backup.build_backup(categories=config_backup.CATEGORY_KEYS)
    assert set(_zip_entries(data2)) == set(_zip_entries(data))


def test_apply_conflict_default_skip_and_overwrite(src_env):
    data, _ = config_backup.build_backup()
    local = src_env / "strategies" / "custom" / "custom_demo.py"
    local.write_text("META = {'id': 'local'}\n", encoding="utf-8")
    (src_env / "strategies" / "custom" / "_helper.py").unlink()
    (src_env / "strategies" / "custom" / "custom_withdep.py").unlink()

    result = config_backup.apply_archive(data)
    strategies = next(c for c in result["categories"] if c["key"] == "strategies")
    assert strategies["skipped_conflict"] == 1
    assert strategies["imported"] == 2  # 另两个策略已删, 无冲突
    assert local.read_text(encoding="utf-8") == "META = {'id': 'local'}\n"  # 未被覆盖

    result2 = config_backup.apply_archive(data, allow_overwrite=True)
    strategies2 = next(c for c in result2["categories"] if c["key"] == "strategies")
    assert strategies2["imported"] == 3
    assert local.read_text(encoding="utf-8") == SAFE_STRATEGY


def test_apply_preferences_merges_not_replaces(src_env):
    from app.services import preferences

    data, _ = config_backup.build_backup()  # 备份内 quote_interval=5, 无 local_only_key
    preferences.save({"local_only_key": "keep", "quote_interval": 1})
    result = config_backup.apply_archive(data)
    assert result["preferences_merged"] is True

    after = preferences.load()
    assert after["quote_interval"] == 5       # 备份键覆盖
    assert after["local_only_key"] == "keep"  # 本地新增键保留 (merge 而非整替)
    # 备份导出时已脱敏 → 导入不清掉本地已有敏感键, 也不写入新的
    assert after["feishu_webhook_secret"] == "s3cret"


def test_stock_preview_bars_persist_and_roundtrip_in_config_backup(src_env, tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import settings as settings_api
    from app.config import settings
    from app.services import preferences

    monkeypatch.setattr(settings_api, "_realtime_allowed", lambda: False)
    monkeypatch.setattr(settings_api, "_minute_history_days", lambda: None)
    app = FastAPI()
    app.include_router(settings_api.router)
    path = "/api/settings/preferences"
    field = "stock_preview_daily_bars"
    old_backup, _ = config_backup.build_backup(categories=["preferences"])
    source_stamp = preferences.data_source_stamp()
    with TestClient(app) as client:
        assert client.get(path).json()[field] == 60
        response = client.put(f"{path}/stock-preview", json={field: 85})
        assert response.status_code == 200
        assert response.json() == {field: 85}
        for invalid in (0, True, 5.5, "85", 2**53):
            assert client.put(f"{path}/stock-preview", json={field: invalid}).status_code == 422
        assert preferences.data_source_stamp() == source_stamp
        preferences._invalidate_cache()
        assert client.get(path).json()[field] == 85

        archive, _ = config_backup.build_backup(categories=["preferences"])
        backed_up = json.loads(_zip_entries(archive)["user_data/preferences.json"])
        assert backed_up[field] == 85

        monkeypatch.setattr(settings, "data_dir", tmp_path / "restored")
        preferences._invalidate_cache()
        assert client.get(path).json()[field] == 60
        assert config_backup.apply_archive(archive)["preferences_merged"] is True
        assert client.get(path).json()[field] == 85
        config_backup.apply_archive(old_backup)
        assert client.get(path).json()[field] == 85


def test_stock_preview_prefetch_persists_and_roundtrips(src_env, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import settings as settings_api
    from app.services import preferences

    monkeypatch.setattr(settings_api, "_realtime_allowed", lambda: False)
    monkeypatch.setattr(settings_api, "_minute_history_days", lambda: None)
    app = FastAPI()
    app.include_router(settings_api.router)
    path = "/api/settings/preferences"
    field = "stock_preview_prefetch"
    stamp = preferences.data_source_stamp()
    with TestClient(app) as client:
        assert client.get(path).json()[field] is True
        for invalid in (0, 1, "false"):
            assert client.put(f"{path}/stock-preview", json={field: invalid}).status_code == 422
        assert client.put(f"{path}/stock-preview", json={field: False}).json() == {field: False}
        client.put(f"{path}/stock-preview", json={"stock_preview_daily_bars": 85}).raise_for_status()
        preferences._invalidate_cache()
        assert client.get(path).json()[field] is False
        assert preferences.data_source_stamp() == stamp
        archive, _ = config_backup.build_backup(categories=["preferences"])
        assert client.put(f"{path}/stock-preview", json={field: True}).json() == {field: True}
        config_backup.apply_archive(archive)
        assert client.get(path).json()[field] is False

    with pytest.raises(config_backup.ConfigBackupError, match="相邻股票预加载"):
        config_backup._validate_preferences(json.dumps({field: "false"}).encode())


def test_stock_preview_bars_reject_invalid_backup_before_merging(src_env):
    from app.services import preferences

    preferences.save({"stock_preview_daily_bars": 0, "quote_interval": 99})
    archive, _ = config_backup.build_backup(categories=["preferences"])
    preferences.save({"stock_preview_daily_bars": 85, "quote_interval": 5})
    with pytest.raises(config_backup.ConfigBackupError, match="日 K 默认显示根数"):
        config_backup.apply_archive(archive)
    assert preferences.get_stock_preview_daily_bars() == 85
    assert preferences.load()["quote_interval"] == 5


def test_stock_info_bar_migration_and_backup_roundtrip(src_env, tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import settings as settings_api
    from app.config import settings
    from app.services import preferences

    monkeypatch.setattr(settings_api, "_realtime_allowed", lambda: False)
    monkeypatch.setattr(settings_api, "_minute_history_days", lambda: None)
    app = FastAPI()
    app.include_router(settings_api.router)
    path = "/api/settings/preferences"
    update = f"{path}/stock-info-bar"
    key = "stock_info_bar_layout"
    size = {
        "id": "builtin:market_cap", "source": {"type": "builtin", "key": "market_cap"},
        "label": "市值", "visible": True,
    }
    sector = {
        "id": "ext:sector:theme",
        "source": {"type": "ext", "configId": "sector", "fieldName": "theme", "fieldType": "STRING"},
        "label": "题材", "visible": True, "standalone": True,
        "extDisplay": {"displayMode": "tag", "separator": "、", "maxTags": 6, "hiddenIndices": [1]},
    }
    legacy = {"fields": [size, sector], "baseline": [size, sector]}
    edited = {"fields": [{**sector, "visible": False}, size], "baseline": legacy["baseline"]}
    old_archive, _ = config_backup.build_backup(categories=["preferences"])
    source_stamp = preferences.data_source_stamp()

    with TestClient(app) as client:
        assert client.get(path).json()[key] is None
        assert client.put(f"{update}?only_if_unset=true", json=legacy).json() == {key: legacy}
        assert client.put(update, json=edited).json() == {key: edited}
        assert client.put(f"{update}?only_if_unset=true", json=legacy).json() == {key: edited}
        invalid = {**edited, "fields": [{**sector, "source": {"type": "ext"}}]}
        assert client.put(update, json=invalid).status_code == 422
        assert preferences.data_source_stamp() == source_stamp
        preferences._invalidate_cache()
        assert client.get(path).json()[key] == edited

        archive, _ = config_backup.build_backup(categories=["preferences"])
        backed_up = json.loads(_zip_entries(archive)["user_data/preferences.json"])
        assert backed_up[key] == edited

        monkeypatch.setattr(settings, "data_dir", tmp_path / "info-layout-restored")
        preferences._invalidate_cache()
        assert client.get(path).json()[key] is None
        assert config_backup.apply_archive(archive)["preferences_merged"] is True
        assert client.get(path).json()[key] == edited
        config_backup.apply_archive(old_archive)
        assert client.get(path).json()[key] == edited
        assert client.get(path).json()["stock_preview_daily_bars"] == 60


def test_stock_info_bar_rejects_malformed_backup_before_merging(src_env):
    from app.services import preferences

    key = "stock_info_bar_layout"
    preferences.save({key: {"fields": [None], "baseline": []}, "quote_interval": 99})
    archive, _ = config_backup.build_backup(categories=["preferences"])
    layout = {"fields": [], "baseline": None}
    preferences.save({key: layout, "quote_interval": 5})
    with pytest.raises(config_backup.ConfigBackupError, match="个股信息条配置无效"):
        config_backup.apply_archive(archive)
    assert preferences.load()[key] == layout
    assert preferences.load()["quote_interval"] == 5


def test_apply_secrets_via_store(src_env, tmp_path_factory, monkeypatch):
    data, _ = config_backup.build_backup(categories=config_backup.CATEGORY_KEYS)
    root = _fresh_env(tmp_path_factory, monkeypatch)
    (root / "user_data").mkdir(parents=True)
    (root / "user_data" / "secrets.json").write_text(
        json.dumps({"local_key": "lv"}), encoding="utf-8"
    )
    result = config_backup.apply_archive(data)
    assert result["secrets_merged"] is True

    import app.secrets_store as secrets_store

    secrets_store._cache = None
    secrets_store._cache_sig = None
    merged = secrets_store.load()
    assert merged["ai_api_key"] == "sk-1"
    assert merged["local_key"] == "lv"


def test_apply_skips_unsafe_strategy(src_env):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("manifest.json", json.dumps({
            "format": config_backup.BACKUP_FORMAT,
            "version": config_backup.BACKUP_VERSION,
        }))
        zf.writestr("strategies/custom/custom_evil.py", UNSAFE_STRATEGY)
        zf.writestr("user_data/custom_signals/cs_ok.json", '{"id": "cs_ok"}')
    result = config_backup.apply_archive(out.getvalue())
    strategies = next(c for c in result["categories"] if c["key"] == "strategies")
    assert strategies["imported"] == 0
    assert len(strategies["failed"]) == 1 and "custom_evil.py" in strategies["failed"][0]["file"]
    assert not (src_env / "strategies" / "custom" / "custom_evil.py").exists()
    # 单条失败不影响其他条目
    signals = next(c for c in result["categories"] if c["key"] == "custom_signals")
    assert signals["imported"] == 1


def test_apply_strategy_with_dependency_passes_safety(src_env):
    data, _ = config_backup.build_backup()
    # 本地删掉策略后重新导入: 依赖文件参与白名单, 不应被误杀
    for name in ("custom_demo.py", "_helper.py", "custom_withdep.py"):
        (src_env / "strategies" / "custom" / name).unlink()
    result = config_backup.apply_archive(data)
    strategies = next(c for c in result["categories"] if c["key"] == "strategies")
    assert strategies["imported"] == 3
    assert strategies["failed"] == []


def test_apply_invalid_payload_reports_and_continues(src_env):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("manifest.json", json.dumps({
            "format": config_backup.BACKUP_FORMAT,
            "version": config_backup.BACKUP_VERSION,
        }))
        zf.writestr("user_data/monitor_rules/broken.json", "{not json")
        zf.writestr("data_sources/bad.yaml", "name: [unclosed")
        zf.writestr("analysis_menus/ok.json", '{"id": "am_ok"}')
    result = config_backup.apply_archive(out.getvalue())
    by_key = {c["key"]: c for c in result["categories"]}
    assert by_key["monitor_rules"]["failed"] and by_key["monitor_rules"]["imported"] == 0
    assert by_key["data_sources"]["failed"] and by_key["data_sources"]["imported"] == 0
    assert by_key["analysis_menus"]["imported"] == 1


def test_export_category_selection(src_env):
    data, _ = config_backup.build_backup(categories={"custom_signals", "custom_factors", "非法键"})
    entries = _zip_entries(data)
    assert set(entries) == {
        "manifest.json",
        "user_data/custom_signals/cs_demo.json",
        "user_data/custom_factors/uf_demo.json",
    }
    manifest = json.loads(entries["manifest.json"])
    assert manifest["include_secrets"] is False
    counts = {c["key"]: c["count"] for c in manifest["categories"]}
    assert set(counts) == {"custom_signals", "custom_factors"}


def test_apply_category_selection(src_env, tmp_path_factory, monkeypatch):
    from app.config import settings as app_settings

    data, _ = config_backup.build_backup()  # 全量备份 (不含密钥)
    root = _fresh_env(tmp_path_factory, monkeypatch)
    result = config_backup.apply_archive(data, categories={"monitor_rules", "preferences"})

    assert result["skipped_unselected"] > 0
    assert result["preferences_merged"] is True
    assert result["secrets_merged"] is False
    by_key = {c["key"]: c for c in result["categories"]}
    assert set(by_key) == {"monitor_rules", "preferences"}
    assert by_key["monitor_rules"]["imported"] == 1
    assert result["reload_hints"] == {
        "strategies": False, "custom_signals": False, "monitor_rules": True, "data_sources": False, "watchlist": False,
    }
    # 未勾选的类别确实没有落盘
    assert (root / "user_data" / "monitor_rules" / "mr_demo.json").is_file()
    assert not (root / "strategies" / "custom" / "custom_demo.py").exists()
    assert not (root / "user_data" / "watchlist.parquet").exists()

    # 空选择 = fail-closed 什么都不写, 不回退成全量
    monkeypatch.setattr(app_settings, "data_dir", root)
    empty = config_backup.apply_archive(data, categories=frozenset())
    assert empty["categories"] == []
    assert empty["preferences_merged"] is False


def test_sensitive_categories_require_explicit_selection(src_env):
    """密钥/访问凭证只在显式勾选时导出; 显式勾选 auth 时带上 auth.json。"""
    default = _zip_entries(config_backup.build_backup()[0])
    assert "user_data/auth.json" not in default
    assert "user_data/secrets.json" not in default

    data, _ = config_backup.build_backup(categories={"auth"})
    entries = _zip_entries(data)
    assert set(entries) == {"manifest.json", "user_data/auth.json"}

    # 导入端: 嵌套白名单外的伪造条目仍被拒绝
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("manifest.json", json.dumps({
            "format": config_backup.BACKUP_FORMAT,
            "version": config_backup.BACKUP_VERSION,
        }))
        zf.writestr("paper/accounts/acc1/evil.sh", "x")
        zf.writestr("paper/accounts/../escape.json", "{}")
    with pytest.raises(config_backup.ConfigBackupError, match="路径"):
        config_backup.inspect_archive(out.getvalue())
    out2 = io.BytesIO()
    with zipfile.ZipFile(out2, "w") as zf:
        zf.writestr("manifest.json", json.dumps({
            "format": config_backup.BACKUP_FORMAT,
            "version": config_backup.BACKUP_VERSION,
        }))
        zf.writestr("paper/accounts/acc1/evil.sh", "x")
    summary = config_backup.inspect_archive(out2.getvalue())
    assert summary["out_of_scope_files"] == 1


def test_paper_backup_roundtrips_large_ledger_and_order_history(src_env, tmp_path_factory, monkeypatch):
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import config_backup as backup_api
    from app.api import import_center
    from app.services import auth

    monkeypatch.setattr(auth, "is_configured", lambda: False)
    account = Path("paper/accounts/acc1")
    fill = b'{"order_id":"ord_91","symbol":"600001.SH","quantity":100,"fill_price":10.2}\n'
    ledger = fill * (11 * 1024 * 1024 // len(fill) + 1)
    (src_env / account / "fills.jsonl").write_bytes(ledger)
    orders = {f"order_{i}.json": json.dumps({"id": i}) for i in range(1999)}
    for name, content in orders.items():
        _write(src_env / account / "orders" / name, content)

    app = FastAPI()
    app.include_router(backup_api.router)
    app.include_router(import_center.router)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 12345)) as client:
        download = client.get("/api/config-backup/export", params={"categories": "paper"})
        assert download.status_code == 200
        archive = ("backup.zip", download.content, "application/zip")
        root = _fresh_env(tmp_path_factory, monkeypatch)
        app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=root))
        preview = client.post("/api/import-center/inspect", files={"files": archive})
        assert preview.status_code == 200
        assert preview.json()["kind"] == "backup"
        restored = client.post("/api/config-backup/apply", files={"file": archive}, data={"categories": "paper"})
        assert restored.status_code == 200
        category = restored.json()["categories"][0]
        assert category["imported"] == len(orders) + 3
        assert not category["failed"]
    assert (root / account / "fills.jsonl").read_bytes() == ledger
    assert {p.name: p.read_text() for p in (root / account / "orders").iterdir()} == orders


@pytest.mark.parametrize(("limit", "value", "category", "message"), [
    ("MAX_FILE_BYTES", 8, "sound_packs", "ding.mp3"),
    ("MAX_TOTAL_BYTES", 1, "paper", "上限"),
    ("MAX_ENTRIES", 1, "sound_packs", "条目"),
    ("MAX_ARCHIVE_BYTES", 64, "lots", "上限"),
])
def test_export_rejects_incomplete_archive(src_env, monkeypatch, limit, value, category, message):
    from fastapi import HTTPException

    from app.api.config_backup import export_backup

    monkeypatch.setattr(config_backup, limit, value)
    with pytest.raises(HTTPException, match=message) as err:
        export_backup(category)
    assert err.value.status_code == 400


def test_order_count_limit_is_enforced_on_export_and_restore(src_env, monkeypatch):
    for i in range(3):
        _write(src_env / f"paper/accounts/acc1/orders/order_{i}.json", "{}")
    data, _ = config_backup.build_backup(categories={"paper"})
    monkeypatch.setattr(config_backup, "MAX_PAPER_ORDERS", 2)
    for operation in (lambda: config_backup.build_backup(categories={"paper"}),
                      lambda: config_backup.inspect_archive(data),
                      lambda: config_backup.apply_archive(data)):
        with pytest.raises(config_backup.ConfigBackupError, match="模拟盘订单条目数"):
            operation()


def test_restore_updates_warm_signal_and_monitor_caches(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from app.api.config_backup import _apply_backup
    from app.config import settings
    from app.indicators import pipeline
    from app.services import watchlist
    from app.strategy import monitor

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    _, group = watchlist.create_group("测试分组")
    rule = {"id": "test_rule", "group_id": group["id"]}
    watchlist.add("600001.SH", group_id=group["id"])
    signal_path = tmp_path / "user_data/custom_signals/threshold.json"

    def write_signal(threshold):
        _write(signal_path, json.dumps({
            "id": "threshold", "name": "阈值", "mode": "all",
            "conditions": [{"left": "close", "op": ">", "right": str(threshold)}],
        }))

    def evaluate():
        frame = pl.DataFrame({"symbol": ["600001.SH"], "close": [10.0]})
        return pipeline.compute_signals(frame, attach_extensions=False)["csg_threshold"].item()

    write_signal(5)
    data, _ = config_backup.build_backup(categories={"custom_signals", "watchlist"})
    watchlist.remove("600001.SH")
    watchlist.add("600002.SH", group_id=group["id"])
    write_signal(15)
    pipeline.invalidate_custom_signals()
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=repo)))
    try:
        assert not evaluate()
        assert monitor._group_members_or_none(rule) == {"600002.SH"}
        result = _apply_backup(request, data, True, "custom_signals,watchlist")
        assert all(not c["failed"] for c in result["categories"])
        assert evaluate()
        assert monitor._group_members_or_none(rule) == {"600001.SH"}
    finally:
        pipeline.invalidate_custom_signals()


def test_stock_preview_periods_persist_validate_and_roundtrip(src_env, tmp_path, monkeypatch):
    from app.api import settings as settings_api
    from app.config import settings
    from app.services import preferences
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    monkeypatch.setattr(settings_api, "_realtime_allowed", lambda: False)
    monkeypatch.setattr(settings_api, "_minute_history_days", lambda: None)
    app = FastAPI()
    app.include_router(settings_api.router)
    path = "/api/settings/preferences"
    source_stamp = preferences.data_source_stamp()
    valid_periods = {
        "default_period": "weekly",
        "pinned": ["daily", "weekly", "intraday"],
        "menu": ["monthly", "m1", "custom:3d", "custom:120m"],
        "custom": [
            {"id": "custom:3d", "unit": "day", "multiplier": 3, "label": "3日"},
            {"id": "custom:120m", "unit": "minute", "multiplier": 120, "label": "2小时"},
        ],
        "side_intraday": "always",
        "side_panel": "extension:market.auction",
        "side_indicator_mode": "custom",
        "side_auto_pairs": {"monthly": "custom:3d"},
    }
    with TestClient(app) as client:
        default_cfg = client.get(path).json()["stock_preview_periods"]
        assert default_cfg["pinned"] == ["daily", "intraday"]
        assert default_cfg["side_intraday"] == "daily_only"
        assert default_cfg["side_panel"] == "intraday"
        assert default_cfg["side_indicator_mode"] == "compact"
        assert default_cfg["side_auto_pairs"] == {}

        resp = client.put(f"{path}/stock-preview", json={"stock_preview_periods": valid_periods})
        assert resp.status_code == 200
        assert resp.json()["stock_preview_periods"] == valid_periods
        assert preferences.data_source_stamp() == source_stamp
        resp = client.put(f"{path}/stock-preview", json={"stock_preview_periods": {"side_panel": "custom:3d"}})
        assert resp.json()["stock_preview_periods"] == {**valid_periods, "side_panel": "custom:3d"}
        resp = client.put(f"{path}/stock-preview", json={"stock_preview_periods": {"side_panel": valid_periods["side_panel"]}})
        assert resp.json()["stock_preview_periods"] == valid_periods

        for bad in (
            {"pinned": []},
            {"pinned": ["daily"], "custom": [{"unit": "day", "multiplier": 1}]},
            {"pinned": ["daily"], "custom": [{"unit": "minute", "multiplier": 15}]},
            {"pinned": ["daily"], "custom": [{"unit": "minute", "multiplier": 1}]},
            {"pinned": ["unknown_period"]},
            {"pinned": ["daily"], "side_intraday": "bad"},
            {"side_panel": "extension:../invalid"},
            {"side_panel": "custom:99d"},
            {"side_indicator_mode": "unknown"},
            {"side_auto_pairs": {"weekly": "weekly"}},
            {"side_auto_pairs": {"daily": ["intraday"]}},
            {"side_auto_pairs": {"weekly": "extension:demo"}},
        ):
            assert client.put(f"{path}/stock-preview", json={"stock_preview_periods": bad}).status_code == 422

        archive, _ = config_backup.build_backup(categories=["preferences"])
        preferences.save({"stock_preview_periods": {"pinned": ["invalid"]}})
        corrupted, _ = config_backup.build_backup(categories=["preferences"])
        preferences.save({"stock_preview_periods": valid_periods})
        with pytest.raises(config_backup.ConfigBackupError, match="个股详情周期配置无效"):
            config_backup.apply_archive(corrupted)

        monkeypatch.setattr(settings, "data_dir", tmp_path / "restore_periods")
        preferences._invalidate_cache()
        assert preferences.get_stock_preview_periods()["pinned"] == ["daily", "intraday"]
        config_backup.apply_archive(archive)
        assert preferences.get_stock_preview_periods() == valid_periods
