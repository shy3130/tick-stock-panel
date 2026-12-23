"""Tests for desktop storage bootstrap, preflight checks, offline migration, and API."""
from __future__ import annotations

import errno
import os
import sqlite3
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import config as config_mod
from app.api import settings as settings_api
from app.services import data_dir_migration as mig
from app.services import data_dir_upgrade as upgrade_mod
from app.services import fs_utils
from app.services import storage_bootstrap as boot
from app.services.mining_process_lock import MiningProcessLock


@pytest.fixture
def isolated_bootstrap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cfg_dir = tmp_path / "tsp-bootstrap"
    monkeypatch.setenv("TSP_STORAGE_CONFIG_DIR", str(cfg_dir))
    monkeypatch.delenv("DATA_DIR", raising=False)
    monkeypatch.delenv("TSP_DOCKER", raising=False)
    return cfg_dir


def _seed_sample_data_dir(root: Path) -> None:
    (root / "user_data").mkdir(parents=True, exist_ok=True)
    (root / "user_data" / "secrets.json").write_text('{"ai_model": "test"}', encoding="utf-8")
    (root / "user_data" / "preferences.json").write_text('{"onboarding_completed": true}', encoding="utf-8")
    (root / "kline_daily" / "date=2026-12-20").mkdir(parents=True, exist_ok=True)
    (root / "kline_daily" / "date=2026-12-20" / "part.parquet").write_bytes(b"PAR1dummyparquetdataPAR1")
    (root / "strategies" / "custom").mkdir(parents=True, exist_ok=True)
    (root / "strategies" / "custom" / "demo.py").write_text("# demo strategy\n", encoding="utf-8")

    # WAL-mode SQLite database with active WAL pages (not yet checkpointed).
    engine_dir = root / "research" / "engine"
    engine_dir.mkdir(parents=True, exist_ok=True)
    jobs_db = engine_dir / "jobs.sqlite3"
    conn = sqlite3.connect(jobs_db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, state TEXT)")
    conn.execute("INSERT INTO jobs VALUES ('job-1', 'succeeded')")
    conn.commit()
    conn.close()

    # Desktop engine combinations DB (delete journal mode).
    desktop_dir = root / "tivelo-desktop"
    desktop_dir.mkdir(parents=True, exist_ok=True)
    combos_db = desktop_dir / "combinations.sqlite3"
    c2 = sqlite3.connect(combos_db)
    c2.execute("CREATE TABLE active (baseline TEXT PRIMARY KEY, id TEXT NOT NULL, revision INTEGER NOT NULL)")
    c2.execute("INSERT INTO active VALUES ('b1', 'c1', 1)")
    c2.commit()
    c2.close()
    (desktop_dir / "versions" / "cached_wheel").mkdir(parents=True, exist_ok=True)
    (desktop_dir / "versions" / "cached_wheel" / "skip.pyc").write_bytes(b"cache")

    # Transient files that MUST be excluded during migration.
    (root / ".DS_Store").write_bytes(b"ds")
    (root / "kline_daily" / "._part.parquet").write_bytes(b"appledouble")
    (root / "user_data" / "temp.json.tmp").write_text("partial", encoding="utf-8")
    (root / "webview" / "Cache").mkdir(parents=True, exist_ok=True)
    (root / "webview" / "Cache" / "blob").write_bytes(b"cached")
    (root / "webview" / "Local Storage").mkdir(parents=True, exist_ok=True)
    (root / "webview" / "Local Storage" / "prefs.ldb").write_bytes(b"keep-me")


# ── 1. Bootstrap config & priority ──────────────────────────────────────

def test_bootstrap_dir_is_outside_default_macos_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TSP_STORAGE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(config_mod, "_IS_FROZEN", True)

    default_data = config_mod._default_user_data_root()
    boot_dir = boot.bootstrap_config_dir()
    assert boot_dir != default_data
    assert not boot_dir.is_relative_to(default_data)
    assert not default_data.is_relative_to(boot_dir)


def test_desktop_bootstrap_config_priority_and_fail_closed_boot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_bootstrap: Path,
) -> None:
    external = tmp_path / "external_ssd" / "TSP-Data"
    external.mkdir(parents=True)
    boot.set_direct_binding(external)

    monkeypatch.setattr(config_mod, "_IS_FROZEN", True)
    monkeypatch.setattr(sys, "frozen", True, raising=False)

    assert config_mod._user_data_root() == external.resolve()
    ok, reason, target = boot.check_pinned_data_dir_ready()
    assert ok is True
    assert reason is None
    assert target == external.resolve()

    # Env var overrides bootstrap pointer.
    env_override = tmp_path / "env_dir"
    monkeypatch.setenv("DATA_DIR", str(env_override))
    info = config_mod.data_dir_source_info()
    assert info["source"] == "env"
    assert info["env_overridden"] is True
    assert info["can_modify_in_ui"] is False

    # Remove env var and unplug external disk -> fail closed, NEVER auto-mkdir.
    monkeypatch.delenv("DATA_DIR")
    external.rename(tmp_path / "unmounted")
    ok2, reason2, target2 = boot.check_pinned_data_dir_ready()
    assert ok2 is False
    assert reason2 and "不存在" in reason2
    assert target2 == external.resolve()
    assert not external.exists()


def test_corrupt_bootstrap_config_raises_strict_but_does_not_crash_early_import(
    isolated_bootstrap: Path,
) -> None:
    path = boot.bootstrap_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{broken-json", encoding="utf-8")

    with pytest.raises(boot.StorageBootstrapError):
        boot.load_storage_config(strict=True)
    fallback = boot.load_storage_config(strict=False)
    assert fallback["active_data_dir"] is None


def test_pinned_desktop_skips_legacy_data_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_bootstrap: Path,
) -> None:
    pinned_dir = tmp_path / "ssd" / "TSP-Data"
    pinned_dir.mkdir(parents=True)
    legacy = tmp_path / "TSP.app" / "Contents" / "MacOS" / "data"
    (legacy / "user_data").mkdir(parents=True)
    (legacy / "user_data" / "secrets.json").write_text('{"old": 1}', encoding="utf-8")

    boot.set_direct_binding(pinned_dir)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(sys, "executable", str(legacy.parent / "TSP"))

    upgrade_mod.recover_desktop_data(pinned_dir)
    assert not (pinned_dir / "user_data" / "secrets.json").exists()


# ── 2. Cross-drive underlying fixes ─────────────────────────────────────

def test_link_or_create_exclusive_falls_back_on_exfat_enotsup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.name == "nt":
        pytest.skip("POSIX os.link ENOTSUP fallback test")

    src = tmp_path / "staged.tmp"
    dst = tmp_path / "published.py"
    src.write_text("hello", encoding="utf-8")

    def fake_link(_a, _b):
        raise OSError(errno.ENOTSUP, "Operation not supported")

    monkeypatch.setattr(os, "link", fake_link)
    assert fs_utils.link_or_create_exclusive(src, dst, mode=0o600) is True
    assert dst.read_text(encoding="utf-8") == "hello"

    # Existing file must never be overwritten.
    src2 = tmp_path / "staged2.tmp"
    src2.write_text("overwrite-attempt", encoding="utf-8")
    assert fs_utils.link_or_create_exclusive(src2, dst, mode=0o600) is False
    assert dst.read_text(encoding="utf-8") == "hello"


def test_config_resolve_data_dir_expands_tilde_and_normalizes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TSP_DOCKER", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    resolved = config_mod._resolve_data_dir(Path("~/custom-tsp-data"))
    assert resolved == (tmp_path / "custom-tsp-data").resolve()


def test_custom_provider_token_from_env_finds_project_dotenv_after_data_dir_moved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.data_providers.custom import provider as custom_provider

    project_env = tmp_path / "project" / ".env"
    project_env.parent.mkdir(parents=True)
    project_env.write_text("MY_CUSTOM_TOKEN=secret-from-project-env\n", encoding="utf-8")
    moved_data = tmp_path / "other_drive" / "TSP-Data"
    moved_data.mkdir(parents=True)

    monkeypatch.delenv("MY_CUSTOM_TOKEN", raising=False)
    monkeypatch.setattr(config_mod, "_ENV_FILE", project_env)
    monkeypatch.setattr(config_mod, "_PROJECT_ROOT", project_env.parent)
    monkeypatch.setattr(custom_provider.settings, "data_dir", moved_data)

    assert custom_provider._token_from_env("MY_CUSTOM_TOKEN") == "secret-from-project-env"


def test_datastore_has_parquet_ignores_macos_appledouble(tmp_path: Path) -> None:
    from app.repository.store import DataStore

    store = DataStore(tmp_path / "data", defer_database=True)
    try:
        (store.data_dir / "kline_daily" / "._part.parquet").write_bytes(b"not-a-parquet")
        assert store._has_parquet("kline_daily") is False
        (store.data_dir / "kline_daily" / "part.parquet").write_bytes(b"PAR1")
        assert store._has_parquet("kline_daily") is True
    finally:
        store.close()


# ── 3. Preflight validation ─────────────────────────────────────────────

def test_preflight_blocks_invalid_paths_nesting_symlinks_and_active_tasks(
    tmp_path: Path,
    isolated_bootstrap: Path,
) -> None:
    src = tmp_path / "current_data"
    _seed_sample_data_dir(src)

    # Relative path
    r_rel = mig.preflight_data_dir_change(src, "./other", mode="migrate")
    assert not r_rel["ok"]
    assert any(e["code"] == "NOT_ABSOLUTE" for e in r_rel["errors"])

    # Same directory
    r_same = mig.preflight_data_dir_change(src, str(src), mode="migrate", auto_append_subdir=False)
    assert not r_same["ok"]
    assert any(e["code"] == "SAME_DIRECTORY" for e in r_same["errors"])

    # Nested inside source
    r_nested = mig.preflight_data_dir_change(src, str(src / "sub"), mode="migrate")
    assert not r_nested["ok"]
    assert any(e["code"] == "NESTED_IN_SOURCE" for e in r_nested["errors"])

    # Symlink target
    real_dir = tmp_path / "real_target"
    real_dir.mkdir()
    link_dir = tmp_path / "link_target"
    link_dir.symlink_to(real_dir, target_is_directory=True)
    r_link = mig.preflight_data_dir_change(src, str(link_dir), mode="rebind")
    assert not r_link["ok"]
    assert any(e["code"] == "TARGET_SYMLINK" for e in r_link["errors"])

    # Active tasks block migration
    clean_dst = tmp_path / "clean_dst"
    r_active = mig.preflight_data_dir_change(
        src,
        str(clean_dst),
        mode="migrate",
        active_tasks=[{"kind": "mining", "label": "策略挖掘任务", "detail": "1 个运行中"}],
    )
    assert not r_active["ok"]
    assert any(e["code"] == "ACTIVE_TASKS" for e in r_active["errors"])


def test_preflight_auto_appends_subdir_for_non_empty_folder_and_warns_cloud(
    tmp_path: Path,
    isolated_bootstrap: Path,
) -> None:
    src = tmp_path / "current_data"
    _seed_sample_data_dir(src)

    non_empty = tmp_path / "OneDrive" / "Documents"
    non_empty.mkdir(parents=True)
    (non_empty / "personal.txt").write_text("do not mix", encoding="utf-8")

    res = mig.preflight_data_dir_change(src, str(non_empty), mode="migrate", auto_append_subdir=True)
    assert res["ok"] is True
    assert res["auto_appended_subdir"] is True
    assert Path(res["resolved_target"]) == (non_empty / mig.DEFAULT_SUBDIR_NAME).resolve()
    assert any(w["code"] == "CLOUD_SYNC_DIR" for w in res["warnings"])


def test_preflight_blocks_insufficient_space_and_warns_on_empty_rebind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_bootstrap: Path,
) -> None:
    src = tmp_path / "current_data"
    _seed_sample_data_dir(src)
    dst = tmp_path / "new_drive"
    dst.mkdir()

    monkeypatch.setattr(
        mig.shutil,
        "disk_usage",
        lambda _p: SimpleNamespace(total=1024 * 1024 * 1024, used=1024 * 1024 * 1024 - 1024, free=1024),
    )
    res_mig = mig.preflight_data_dir_change(src, str(dst), mode="migrate")
    assert not res_mig["ok"]
    assert any(e["code"] == "INSUFFICIENT_SPACE" for e in res_mig["errors"])

    res_rebind = mig.preflight_data_dir_change(src, str(dst), mode="rebind")
    assert res_rebind["ok"] is True
    assert any(w["code"] == "REBIND_EMPTY_DIR" for w in res_rebind["warnings"])


# ── 4. Offline migration engine & cleanup ───────────────────────────────

def test_offline_migration_copies_sqlite_and_files_excludes_transient_and_commits(
    tmp_path: Path,
    isolated_bootstrap: Path,
) -> None:
    src = tmp_path / "old_data"
    dst = tmp_path / "new_ssd" / "TSP-Data"
    _seed_sample_data_dir(src)
    boot.set_pending_migration(migration_id="mig_test_1", mode="migrate", source=src, target=dst)

    stages: list[str] = []
    summary = mig.execute_offline_migration(
        src,
        dst,
        migration_id="mig_test_1",
        progress_cb=lambda p: stages.append(p.stage),
        commit_bootstrap=True,
    )
    assert summary["ok"] is True
    assert summary["databases"] == 2
    assert "completed" in stages

    # Core data and WebView Local Storage copied intact
    assert (dst / "user_data" / "secrets.json").read_text(encoding="utf-8") == '{"ai_model": "test"}'
    assert (dst / "kline_daily" / "date=2026-12-20" / "part.parquet").read_bytes() == b"PAR1dummyparquetdataPAR1"
    assert (dst / "webview" / "Local Storage" / "prefs.ldb").read_bytes() == b"keep-me"

    # Excluded transient files absent
    assert not (dst / ".DS_Store").exists()
    assert not (dst / "kline_daily" / "._part.parquet").exists()
    assert not (dst / "user_data" / "temp.json.tmp").exists()
    assert not (dst / "webview" / "Cache").exists()
    assert not (dst / "tivelo-desktop" / "versions").exists()
    assert not (dst / mig.MIGRATION_MARKER).exists()

    # SQLite databases intact and checkpointed cleanly
    with sqlite3.connect(dst / "research" / "engine" / "jobs.sqlite3") as conn:
        assert conn.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        assert conn.execute("SELECT id, state FROM jobs").fetchall() == [("job-1", "succeeded")]
    with sqlite3.connect(dst / "tivelo-desktop" / "combinations.sqlite3") as conn:
        assert conn.execute("SELECT baseline, id, revision FROM active").fetchall() == [("b1", "c1", 1)]

    # Bootstrap pointer atomically committed; source preserved as backup
    cfg = boot.load_storage_config(strict=True)
    assert cfg["active_data_dir"] == str(dst.resolve())
    assert cfg["pinned"] is True
    assert cfg["previous_data_dir"] == str(src.resolve())
    assert cfg["previous_cleanup_pending"] is True
    assert cfg["pending_migration"] is None
    assert (src / "user_data" / "secrets.json").exists()

    # Cleanup previous directory safely removes old backup
    ticket = cfg["migration_receipt"]["ticket"]
    with pytest.raises(mig.DataDirMigrationError, match="确认已失效"):
        mig.cleanup_previous_data_dir(active_data_dir=dst, ticket=ticket)
    boot.confirm_desktop_start(dst)
    cleanup = mig.cleanup_previous_data_dir(active_data_dir=dst, ticket=ticket)
    assert cleanup["ok"] is True
    assert cleanup["action"] == "deleted"
    assert not src.exists()
    assert boot.load_storage_config(strict=True)["previous_cleanup_pending"] is False


def test_offline_migration_fails_closed_when_source_lock_held(
    tmp_path: Path,
    isolated_bootstrap: Path,
) -> None:
    src = tmp_path / "old_data"
    dst = tmp_path / "new_data"
    _seed_sample_data_dir(src)

    lock = MiningProcessLock(src)
    lock.acquire(role="running-backend")
    try:
        with pytest.raises(mig.DataDirMigrationError, match="占用"):
            mig.execute_offline_migration(src, dst, commit_bootstrap=True)
    finally:
        lock.release()

    # Active data dir was never switched
    cfg = boot.load_storage_config(strict=True)
    assert cfg["active_data_dir"] is None


def test_offline_migration_cancel_and_resume_reuses_verified_files(
    tmp_path: Path,
    isolated_bootstrap: Path,
) -> None:
    src = tmp_path / "old_data"
    dst = tmp_path / "new_data"
    _seed_sample_data_dir(src)
    (src / "kline_daily" / "date=2026-12-21").mkdir(parents=True)
    (src / "kline_daily" / "date=2026-12-21" / "part.parquet").write_bytes(b"B" * 4096)

    boot.set_pending_migration(migration_id="mig_resume", mode="migrate", source=src, target=dst)
    cancel = threading.Event()
    orig_copy = mig._copy_regular_file
    copied_calls = 0

    def cancel_after_first(*args, **kwargs):
        nonlocal copied_calls
        copied_calls += 1
        result = orig_copy(*args, **kwargs)
        if copied_calls >= 1:
            cancel.set()
        return result

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(mig, "_copy_regular_file", cancel_after_first)
    try:
        with pytest.raises(mig.DataDirMigrationCancelledError):
            mig.execute_offline_migration(
                src, dst, migration_id="mig_resume", cancel_event=cancel, commit_bootstrap=True,
            )
    finally:
        monkeypatch.undo()

    # Pointer still not switched; marker left in target for resume
    cfg_mid = boot.load_storage_config(strict=True)
    assert cfg_mid["active_data_dir"] is None
    assert (dst / mig.MIGRATION_MARKER).is_file()

    # Resume completes and reuses at least one already-copied file
    summary = mig.execute_offline_migration(
        src, dst, migration_id="mig_resume", commit_bootstrap=True,
    )
    assert summary["ok"] is True
    assert summary["reused_files"] >= 1
    assert not (dst / mig.MIGRATION_MARKER).exists()
    assert boot.load_storage_config(strict=True)["active_data_dir"] == str(dst.resolve())


def test_offline_migration_aborts_on_source_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_bootstrap: Path,
) -> None:
    src = tmp_path / "old_data"
    dst = tmp_path / "new_data"
    _seed_sample_data_dir(src)
    boot.set_pending_migration(migration_id="mig_drift", mode="migrate", source=src, target=dst)

    orig_copy = mig._copy_regular_file
    mutated = False

    def mutate_source_mid_copy(*args, **kwargs):
        nonlocal mutated
        res = orig_copy(*args, **kwargs)
        if not mutated:
            mutated = True
            (src / "strategies" / "custom" / "injected.py").write_text("# drift\n", encoding="utf-8")
        return res

    monkeypatch.setattr(mig, "_copy_regular_file", mutate_source_mid_copy)
    with pytest.raises(mig.DataDirMigrationError, match="被外部修改"):
        mig.execute_offline_migration(src, dst, migration_id="mig_drift", commit_bootstrap=True)
    # Active pointer must remain unchanged on drift!
    assert boot.load_storage_config(strict=True)["active_data_dir"] is None


def test_cleanup_previous_refuses_non_tsp_folder(
    tmp_path: Path,
    isolated_bootstrap: Path,
) -> None:
    active = tmp_path / "active_tsp"
    active.mkdir()
    random_dir = tmp_path / "user_photos"
    random_dir.mkdir()
    (random_dir / "vacation.jpg").write_bytes(b"jpg")

    boot.commit_migration_target(target=active, previous=random_dir, cleanup_pending=True)
    with pytest.raises(mig.DataDirMigrationError, match="没有匹配的待清理迁移记录"):
        mig.cleanup_previous_data_dir(active_data_dir=active, dismiss_only=False)
    assert (random_dir / "vacation.jpg").exists()


# ── 5. Settings API integration tests ───────────────────────────────────

def _make_settings_client(data_dir: Path) -> TestClient:
    app = FastAPI()
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=data_dir))
    app.include_router(settings_api.router)
    return TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))


def test_settings_data_dir_api_desktop_migrate_and_rebind_and_source_dotenv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_bootstrap: Path,
) -> None:
    from app.services import auth as auth_service

    monkeypatch.setattr(auth_service, "is_configured", lambda: False)
    src = tmp_path / "src_data"
    _seed_sample_data_dir(src)
    dst_migrate = tmp_path / "ssd_migrate"
    dst_rebind = tmp_path / "ssd_rebind"
    _seed_sample_data_dir(dst_rebind)

    # Desktop mode tests
    monkeypatch.setattr(config_mod, "_IS_FROZEN", True)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    restarts: list[str] = []
    monkeypatch.setattr("app.desktop.request_desktop_restart", lambda action: restarts.append(action) or True)

    client = _make_settings_client(src)
    # Bearer token must be rejected by require_management
    assert client.get("/api/settings/data-dir", headers={"Authorization": "Bearer fake"}).status_code == 403

    st = client.get("/api/settings/data-dir")
    assert st.status_code == 200
    body = st.json()
    assert body["deployment_mode"] == "desktop"
    assert body["can_auto_migrate"] is True
    assert body["source_stats"]["files"] >= 4

    # Rebind into empty dir without confirming warning must return 400
    empty_dir = tmp_path / "empty_rebind"
    empty_dir.mkdir()
    unconfirmed = client.post(
        "/api/settings/data-dir/apply",
        json={"target_dir": str(empty_dir), "mode": "rebind", "confirmed_warnings": []},
    )
    assert unconfirmed.status_code == 400

    pre = client.post("/api/settings/data-dir/preflight", json={"target_dir": str(dst_migrate), "mode": "migrate"})
    assert pre.status_code == 200
    assert pre.json()["ok"] is True

    applied = client.post(
        "/api/settings/data-dir/apply",
        json={"target_dir": str(dst_migrate), "mode": "migrate", "confirmed_warnings": [w["code"] for w in pre.json()["warnings"]]},
    )
    assert applied.status_code == 200
    assert applied.json()["action"] == "migrate"
    assert applied.json()["restarting"] is True
    assert restarts == ["migrate"]
    # active_data_dir must still be unset until offline migration commits!
    cfg = boot.load_storage_config(strict=True)
    assert cfg["active_data_dir"] is None
    assert cfg["pending_migration"]["target"] == str(dst_migrate.resolve())

    # Rebind existing TSP dir
    applied_rebind = client.post(
        "/api/settings/data-dir/apply",
        json={"target_dir": str(dst_rebind), "mode": "rebind", "confirmed_warnings": []},
    )
    assert applied_rebind.status_code == 200
    assert applied_rebind.json()["action"] == "rebind"
    assert restarts == ["migrate", "relaunch"]
    assert boot.load_storage_config(strict=True)["active_data_dir"] == str(dst_rebind.resolve())

    # Source mode: uvicorn --env-file injects .env value into os.environ; must still be detected as dotenv!
    monkeypatch.setattr(config_mod, "_IS_FROZEN", False)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("TICKFLOW_API_KEY=keep-me\nDATA_DIR=./data\n", encoding="utf-8")
    monkeypatch.setattr(config_mod, "_ENV_FILE", env_file)
    monkeypatch.setenv("DATA_DIR", "./data")
    src_info = config_mod.data_dir_source_info()
    assert src_info["source"] == "dotenv"
    assert src_info["env_overridden"] is False
    assert src_info["can_modify_in_ui"] is True
    # Explicit different env value still locks UI modification
    monkeypatch.setenv("DATA_DIR", "/override/from/shell")
    assert config_mod.data_dir_source_info()["env_overridden"] is True
    monkeypatch.delenv("DATA_DIR", raising=False)

    src_mig = client.post(
        "/api/settings/data-dir/apply",
        json={"target_dir": str(tmp_path / "src_new"), "mode": "migrate", "confirmed_warnings": []},
    )
    assert src_mig.status_code == 409
    assert "app.services.data_dir_migration" in src_mig.json()["detail"]

    src_rebind = client.post(
        "/api/settings/data-dir/apply",
        json={"target_dir": str(dst_rebind), "mode": "rebind", "confirmed_warnings": []},
    )
    assert src_rebind.status_code == 200
    assert src_rebind.json()["action"] == "dotenv_updated"
    env_text = env_file.read_text(encoding="utf-8")
    assert "TICKFLOW_API_KEY=keep-me" in env_text
    assert f"DATA_DIR={dst_rebind.resolve()}" in env_text

    # Docker mode is strictly read-only
    monkeypatch.setenv("TSP_DOCKER", "1")
    docker_res = client.post(
        "/api/settings/data-dir/apply",
        json={"target_dir": str(dst_rebind), "mode": "rebind", "confirmed_warnings": []},
    )
    assert docker_res.status_code == 409


# ── 6. Post-migration backup/import, factors, strategies, and worker backtest ──

def test_backup_export_restore_reloads_custom_factors_strategies_and_ignores_appledouble(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from app.api import config_backup as backup_api
    from app.backtest import position_policies
    from app.factors import registry as factor_registry
    from app.factors import store as factor_store
    from app.services import auth as auth_service
    from app.services import config_backup
    from app.strategy.engine import StrategyEngine

    monkeypatch.setattr(auth_service, "is_configured", lambda: False)
    src = tmp_path / "src_env"
    dst = tmp_path / "migrated_env"
    src.mkdir()
    dst.mkdir()

    # Seed custom factor + strategy referencing that factor + custom position policy + AppleDouble junk
    factor_id = "uf_mig_backup_alpha"
    factor_def = {
        "id": factor_id,
        "label": "迁移测试因子",
        "kind": "custom",
        "lang": "dsl",
        "formula": "rank(close / ts_delay(close, 5) - 1)",
        "version": 1,
        "status": "active",
    }
    factor_store.save_one(src, factor_def)
    (src / "user_data" / "custom_factors" / "._uf_mig_backup_alpha.json").write_bytes(b"\x00\x05appledouble")

    strategy_dir = src / "strategies" / "custom"
    strategy_dir.mkdir(parents=True)
    strategy_code = (
        'import polars as pl\n'
        'META = {\n'
        '    "id": "custom_mig_factor_strat",\n'
        '    "name": "迁移因子测试策略",\n'
        '    "description": "test",\n'
        '    "asset_types": ["stock"],\n'
        '    "timeframes": ["1d"],\n'
        '    "params": [],\n'
        '    "required_features": ["uf_mig_backup_alpha"],\n'
        '}\n'
        'def filter(df, params):\n'
        '    return pl.col("uf_mig_backup_alpha").is_not_null()\n'
    )
    (strategy_dir / "custom_mig_factor_strat.py").write_text(strategy_code, encoding="utf-8")
    (strategy_dir / "._custom_mig_factor_strat.py").write_bytes(b"\x00\x05appledouble")

    ds_dir = src / "data_sources"
    ds_dir.mkdir(parents=True)
    (ds_dir / "._ghost_source.yaml").write_bytes(b"\x00\x05appledouble")

    policy_dir = src / "user_data" / "position_policies"
    policy_dir.mkdir(parents=True)
    (policy_dir / "._up_junk.py").write_bytes(b"\x00\x05appledouble")
    saved_policy = position_policies.save_policy(
        src,
        {"id": "up_mig_equal", "label": "迁移等权", "description": "", "params": []},
        "def compute(ctx):\n    n = max(len(ctx.selected), 1)\n    return PositionSizingResult(weights=[1.0 / n] * len(ctx.selected), budget_scale=1.0)\n",
    )
    assert saved_policy["ok"] is True

    # AppleDouble files must not break strategy, factor, position policy, or custom data source loading!
    from app.data_providers.custom import loader as custom_ds_loader

    engine_src = StrategyEngine(strategy_dirs=[strategy_dir])
    assert engine_src.has("custom_mig_factor_strat")
    assert engine_src.load_errors() == []
    assert len(factor_store.load_all(src)) == 1
    policies, policy_errors = position_policies.list_policies(src)
    assert any(p["id"] == "up_mig_equal" for p in policies)
    assert policy_errors == {}
    custom_ds_loader.load_all(path=ds_dir, include_plugins=False)
    assert custom_ds_loader.errors() == []

    # Export config backup from src
    monkeypatch.setattr(config_mod.settings, "data_dir", src)
    archive_bytes, _ = config_backup.build_backup(categories={"strategies", "custom_factors", "position_policies"})

    # Switch to fresh migrated directory dst and apply backup via API
    monkeypatch.setattr(config_mod.settings, "data_dir", dst)
    factor_registry.unregister_factor(factor_id)
    assert factor_registry.get_factor(factor_id) is None

    engine_dst = StrategyEngine(strategy_dirs=[dst / "strategies" / "custom"])
    app = FastAPI()
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=dst), clear_cache=lambda: None)
    app.state.strategy_engine = engine_dst
    app.include_router(backup_api.router)
    client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))

    try:
        resp = client.post(
            "/api/config-backup/apply",
            files={"file": ("backup.zip", archive_bytes, "application/zip")},
            data={"allow_overwrite": "false", "categories": "strategies,custom_factors,position_policies"},
        )
        assert resp.status_code == 200
        # Factor is immediately registered in runtime registry AND strategy immediately loaded!
        spec = factor_registry.get_factor(factor_id)
        assert spec is not None
        assert "ts_delay(close, 5)" in (spec.formula_text or "")
        assert engine_dst.has("custom_mig_factor_strat")
        assert position_policies.get_policy(dst, "up_mig_equal") is not None

        # Same-version overwrite restore updates factor formula in runtime registry immediately
        factor_def_v1_updated = {**factor_def, "formula": "rank(close / ts_delay(close, 10) - 1)"}
        (src / "user_data" / "custom_factors" / f"{factor_id}.json").write_text(
            json.dumps(factor_def_v1_updated, ensure_ascii=False), encoding="utf-8",
        )
        monkeypatch.setattr(config_mod.settings, "data_dir", src)
        archive2, _ = config_backup.build_backup(categories={"custom_factors"})
        monkeypatch.setattr(config_mod.settings, "data_dir", dst)

        resp2 = client.post(
            "/api/config-backup/apply",
            files={"file": ("backup2.zip", archive2, "application/zip")},
            data={"allow_overwrite": "true", "categories": "custom_factors"},
        )
        assert resp2.status_code == 200
        spec2 = factor_registry.get_factor(factor_id)
        assert spec2 is not None
        assert "ts_delay(close, 10)" in (spec2.formula_text or "")
    finally:
        factor_registry.unregister_factor(factor_id)


def test_offline_migration_excludes_stale_matrix_cache_and_worker_syncs_data_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_bootstrap: Path,
) -> None:
    from app.backtest import worker as worker_mod

    src = tmp_path / "src_data"
    dst = tmp_path / "dst_data"
    _seed_sample_data_dir(src)
    # Seed stale matrix cache referencing old parquet_root
    stale = src / ".backtest_matrix_cache" / "entry1"
    stale.mkdir(parents=True)
    (stale / "matrix.bin").write_bytes(b"stale-matrix-bytes")
    (stale / "manifest.json").write_text('{"parquet_root":"/old/path"}', encoding="utf-8")

    mig.execute_offline_migration(src, dst, commit_bootstrap=False)
    assert not (dst / ".backtest_matrix_cache").exists()

    # Verify _worker_entry synchronizes settings.data_dir and DATA_DIR to task["data_dir"]
    other = tmp_path / "unrelated_default"
    other.mkdir()
    monkeypatch.setattr(config_mod.settings, "data_dir", other)
    monkeypatch.setenv("DATA_DIR", str(other))

    observed: dict[str, Path] = {}

    class _Queue:
        def __init__(self):
            self.items = []

        def put(self, item):
            self.items.append(item)

    def fake_run_mining(cfg, *, data_dir, service, strategy_engine, progress_cb, cancel_check, rss_sampler):
        observed["settings_data_dir"] = config_mod.settings.data_dir
        observed["env_data_dir"] = Path(os.environ["DATA_DIR"])
        observed["arg_data_dir"] = data_dir
        return {"ok": True}

    monkeypatch.setattr("app.backtest.mining_runtime.run_mining_runtime", fake_run_mining)
    monkeypatch.setattr(worker_mod.os, "_exit", lambda _code: None)
    q = _Queue()
    worker_mod._worker_entry(
        {"kind": "mining", "data_dir": str(dst), "config": {}},
        q,
        threading.Event(),
    )
    assert observed["settings_data_dir"] == dst.resolve()
    assert observed["env_data_dir"] == dst.resolve()
    assert observed["arg_data_dir"] == dst.resolve()
    assert any(item.get("type") == "result" for item in q.items)


def test_migrated_data_dir_spawned_worker_runs_factor_strategy_and_policy_backtest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_bootstrap: Path,
) -> None:
    from datetime import date, timedelta

    import polars as pl

    from app.backtest import position_policies
    from app.backtest.strategy import StrategyBacktestConfig
    from app.backtest.worker import make_worker_task, run_worker_task
    from app.factors import store as factor_store
    from app.strategy import config as strategy_config
    from app.strategy import custom_signals

    src = tmp_path / "src_bt_data"
    dst = tmp_path / "dst_bt_data"
    unrelated = tmp_path / "unrelated_env_data"
    src.mkdir()
    unrelated.mkdir()
    custom_signals.seed_if_empty(src)

    # Seed multi-day daily enriched parquet + instruments + AppleDouble sidecars
    start = date(2025, 1, 2)
    for offset in range(10):
        current = start + timedelta(days=offset)
        close = 10.0 + offset * 0.5
        part = src / "kline_daily_enriched" / f"date={current.isoformat()}"
        part.mkdir(parents=True)
        pl.DataFrame([{
            "symbol": "600000.SH",
            "date": current,
            "open": close,
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "volume": 1_000_000.0,
            "amount": 50_000_000.0,
            "raw_close": close,
            "raw_high": close * 1.01,
            "raw_low": close * 0.99,
            "turnover_rate": 2.0,
            "consecutive_limit_ups": 0,
            "consecutive_limit_downs": 0,
            "signal_limit_up": False,
            "signal_limit_down": False,
        }]).write_parquet(part / "part.parquet")
        (part / "._part.parquet").write_bytes(b"\x00\x05appledouble")

    inst_dir = src / "instruments"
    inst_dir.mkdir(parents=True)
    pl.DataFrame({
        "symbol": ["600000.SH"],
        "name": ["浦发银行"],
        "total_shares": [1_000_000_000.0],
        "float_shares": [1_000_000_000.0],
    }).write_parquet(inst_dir / "part.parquet")

    # Seed custom factor + custom strategy using that factor + custom position policy
    factor_store.save_one(src, {
        "id": "uf_mig_bt_mom",
        "label": "迁移回测动量",
        "kind": "custom",
        "lang": "dsl",
        "formula": "close / ts_delay(close, 2) - 1",
        "version": 1,
        "status": "active",
    })
    (src / "user_data" / "custom_factors" / "._uf_mig_bt_mom.json").write_bytes(b"\x00\x05appledouble")

    strat_dir = src / "strategies" / "custom"
    strat_dir.mkdir(parents=True)
    (strat_dir / "custom_mig_bt_strat.py").write_text(
        (
            'import polars as pl\n'
            'META = {\n'
            '    "id": "custom_mig_bt_strat",\n'
            '    "name": "迁移因子回测策略",\n'
            '    "description": "e2e",\n'
            '    "asset_types": ["stock"],\n'
            '    "timeframes": ["1d"],\n'
            '    "params": [],\n'
            '    "scoring": {"uf_mig_bt_mom": 1.0},\n'
            '    "required_features": ["close"],\n'
            '}\n'
            'BASIC_FILTER = {"min_amount": 0, "exclude_st": False}\n'
            'MAX_HOLD_DAYS = 2\n'
            'def filter(df, params):\n'
            '    return pl.col("close") > 0\n'
        ),
        encoding="utf-8",
    )
    (strat_dir / "._custom_mig_bt_strat.py").write_bytes(b"\x00\x05appledouble")
    strategy_config.save_override(
        src,
        "custom_mig_bt_strat",
        {"overlay_filter": [{"left": "uf_mig_bt_mom", "op": ">", "right": 0.0}]},
    )

    saved_policy = position_policies.save_policy(
        src,
        {"id": "up_mig_bt_equal", "label": "迁移回测等权", "description": "", "params": []},
        "def compute(ctx):\n    n = max(len(ctx.selected), 1)\n    return PositionSizingResult(weights=[1.0 / n] * len(ctx.selected), budget_scale=1.0)\n",
    )
    assert saved_policy["ok"] is True
    (src / "user_data" / "position_policies" / "._up_mig_bt_equal.py").write_bytes(b"\x00\x05appledouble")

    # Migrate src -> dst
    mig.execute_offline_migration(src, dst, commit_bootstrap=False)

    # Point process env to an unrelated dir to prove the spawned worker syncs DATA_DIR & settings.data_dir to dst
    monkeypatch.setenv("DATA_DIR", str(unrelated))
    monkeypatch.setattr(config_mod.settings, "data_dir", unrelated)

    cfg = StrategyBacktestConfig(
        strategy_id="custom_mig_bt_strat",
        symbols=["600000.SH"],
        start=start + timedelta(days=2),
        end=start + timedelta(days=9),
        asset_type="stock",
        max_positions=2,
        position_sizing="policy",
        position_policy="up_mig_bt_equal",
        price_basis="qfq",
    )
    result = run_worker_task(make_worker_task("backtest", dst, cfg))
    assert result["error"] is None
    assert len(result["trades"]) >= 1
    assert len(result["equity_curve"]) >= 1


# ── 7. Windows path, dotenv, FAT32, and transient lock compatibility ──

def test_windows_path_validation_rules() -> None:
    # Valid Windows paths (drive letter, forward slashes, UNC share)
    assert mig._validate_windows_path(r"D:\TSP-Data") is None
    assert mig._validate_windows_path(r"D:/My Folder/TSP-Data") is None
    assert mig._validate_windows_path(r"\\nas\share\TSP-Data") is None

    # Drive-relative paths missing backslash after colon
    err_drive = mig._validate_windows_path("D:")
    assert err_drive is not None and err_drive[0] == "NOT_ABSOLUTE" and "D:\\TSP-Data" in err_drive[1]
    err_drive_rel = mig._validate_windows_path(r"D:subdir")
    assert err_drive_rel is not None and err_drive_rel[0] == "NOT_ABSOLUTE"

    # Relative path
    err_rel = mig._validate_windows_path(r"relative\path")
    assert err_rel is not None and err_rel[0] == "NOT_ABSOLUTE"

    # Illegal characters & extra colon in segment
    for bad in (r"D:\TSP\bad?dir", r"D:\TSP\a*b", r"D:\TSP\foo:bar"):
        err = mig._validate_windows_path(bad)
        assert err is not None and err[0] == "INVALID_WIN_CHARS"

    # Trailing space (on an inner segment) or trailing dot
    for bad in (r"D:\TSP\folder \sub", r"D:\TSP\folder."):
        err = mig._validate_windows_path(bad)
        assert err is not None and err[0] == "INVALID_WIN_SEGMENT"

    # Reserved Windows device names (case-insensitive, with or without extension)
    for bad in (r"D:\TSP\CON", r"D:\TSP\nul.data", r"D:\TSP\com1"):
        err = mig._validate_windows_path(bad)
        assert err is not None and err[0] == "INVALID_WIN_RESERVED"


def test_windows_dotenv_formatting_and_reading_avoid_backslash_escapes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dotenv import dotenv_values

    # Unquoted Windows path stays literal
    assert mig._format_dotenv_data_dir(r"D:\new\tsp") == r"DATA_DIR=D:\new\tsp"
    # Quoted Windows path with spaces normalizes backslashes so uvicorn --env-file won't turn \n / \t into control chars
    assert mig._format_dotenv_data_dir(r"D:\My Data\new\tsp") == 'DATA_DIR="D:/My Data/new/tsp"'
    assert mig._format_dotenv_data_dir(r"\\server\My Share\tsp") == 'DATA_DIR="//server/My Share/tsp"'

    env_file = tmp_path / ".env"
    mig._update_dotenv_data_dir(env_file, r"D:\My Data\new\tsp")
    raw_parsed = dotenv_values(env_file)
    assert raw_parsed["DATA_DIR"] == "D:/My Data/new/tsp"
    assert "\t" not in raw_parsed["DATA_DIR"]
    assert "\n" not in raw_parsed["DATA_DIR"]

    # Legacy hand-edited double-quoted Windows backslash path is also read safely on win32
    env_file.write_text('DATA_DIR="D:\\new\\tsp"\n', encoding="utf-8")
    monkeypatch.setattr(config_mod.sys, "platform", "win32")
    assert config_mod._dotenv_data_dir_value(env_file) == "D:/new/tsp"


def test_windows_bootstrap_dir_uses_localappdata_and_fat32_blocks_4gb_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with monkeypatch.context() as m:
        m.delenv("TSP_STORAGE_CONFIG_DIR", raising=False)
        m.setattr(boot.sys, "platform", "win32")
        m.setenv("LOCALAPPDATA", "/fake/Users/Alice/AppData/Local")
        assert boot.bootstrap_config_dir() == Path("/fake/Users/Alice/AppData/Local/TSP")

    src = tmp_path / "src"
    dst = tmp_path / "dst"
    _seed_sample_data_dir(src)
    dst.mkdir()

    monkeypatch.setattr(
        mig,
        "scan_data_dir_size",
        lambda _p: {"bytes": 5 * 1024**3, "files": 2, "max_file_bytes": 5 * 1024**3},
    )
    monkeypatch.setattr(
        mig,
        "_probe_target_filesystem",
        lambda _p: {
            "writable": True,
            "sqlite_wal_ok": True,
            "file_lock_ok": True,
            "supports_hardlink": False,
            "fs_type": "fat32",
            "error": None,
        },
    )
    monkeypatch.setattr(
        mig.shutil,
        "disk_usage",
        lambda _p: SimpleNamespace(total=100 * 1024**3, used=10 * 1024**3, free=90 * 1024**3),
    )
    res = mig.preflight_data_dir_change(src, str(dst), mode="migrate")
    assert res["ok"] is False
    assert any(e["code"] == "FAT32_FILE_TOO_LARGE" for e in res["errors"])


def test_replace_file_with_retry_handles_transient_windows_defender_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import fs_utils

    src = tmp_path / "staged.tmp"
    dst = tmp_path / "target.parquet"
    src.write_bytes(b"payload")

    real_replace = os.replace
    attempts = {"count": 0}

    def flaky_replace(a, b):
        attempts["count"] += 1
        if attempts["count"] <= 2:
            err = PermissionError("sharing violation")
            err.winerror = 32  # type: ignore[attr-defined]
            raise err
        return real_replace(a, b)

    monkeypatch.setattr(fs_utils.os, "name", "nt")
    monkeypatch.setattr(fs_utils.os, "replace", flaky_replace)
    monkeypatch.setattr(fs_utils.time, "sleep", lambda _s: None)

    fs_utils.replace_file_with_retry(src, dst)
    assert attempts["count"] == 3
    assert dst.read_bytes() == b"payload"


def test_managed_workspace_unwraps_logical_root_and_source_dotenv_update_keeps_ui_editable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_bootstrap: Path,
) -> None:
    from app.services import auth as auth_service

    monkeypatch.setattr(auth_service, "is_configured", lambda: False)

    # 1. Desktop managed workspace slot unwraps to logical anchor root in settings API
    anchor = tmp_path / "logical_root"
    slot_data = anchor / "tivelo-desktop" / "workspaces" / ("a" * 64) / "data"
    slot_data.mkdir(parents=True)
    _seed_sample_data_dir(anchor)

    app = FastAPI()
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=slot_data))
    app.include_router(settings_api.router)
    client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))

    resp = client.get("/api/settings/data-dir")
    assert resp.status_code == 200
    assert Path(resp.json()["data_dir"]).resolve() == anchor.resolve()

    # 2. Source mode booted via uvicorn --env-file .env keeps UI unlocked after writing new DATA_DIR to .env
    env_file = tmp_path / ".env"
    old_dir = tmp_path / "old_dir"
    new_dir = tmp_path / "new_dir"
    old_dir.mkdir()
    new_dir.mkdir()
    env_file.write_text(f"DATA_DIR={old_dir}\n", encoding="utf-8")

    monkeypatch.setattr(config_mod, "_IS_FROZEN", False)
    monkeypatch.setattr(config_mod, "_ENV_FILE", env_file)
    monkeypatch.setattr(config_mod, "_STARTUP_ENV_FILE", env_file.resolve())
    monkeypatch.setattr(config_mod, "_STARTUP_ENV_DATA_DIR", str(old_dir))
    monkeypatch.setattr(config_mod, "_STARTUP_DOTENV_DATA_DIR", str(old_dir))
    monkeypatch.setenv("DATA_DIR", str(old_dir))

    # Simulate user updating .env to new_dir before restarting backend
    mig._update_dotenv_data_dir(env_file, new_dir)
    info = config_mod.data_dir_source_info()
    assert info["env_overridden"] is False
    assert info["can_modify_in_ui"] is True
    assert info["source"] == "dotenv"



# Safety regressions: always use isolated_bootstrap and temporary synthetic data.
def _moved(tmp_path):
    src, dst = tmp_path / "source", tmp_path / "destination"
    _seed_sample_data_dir(src)
    boot.set_pending_migration(migration_id="move-1", mode="migrate", source=src, target=dst)
    mig.execute_offline_migration(src, dst, migration_id="move-1")
    boot.confirm_desktop_start(dst)
    return src, dst, boot.load_storage_config()["migration_receipt"]["ticket"]


@pytest.mark.parametrize("scenario", ["rebind", "retained", "stale", "missing", "pending"])
def test_cleanup_requires_current_confirmed_migration(
    tmp_path, monkeypatch, isolated_bootstrap, scenario,
):
    from app.services import auth

    monkeypatch.setattr(auth, "is_configured", lambda: False)
    monkeypatch.setattr(config_mod, "_IS_FROZEN", True)
    src, dst, ticket = _moved(tmp_path)
    client = _make_settings_client(dst)
    url = "/api/settings/data-dir"
    status = client.get(url).json()
    assert status["cleanup_ticket"] == ticket
    if scenario == "rebind":
        boot.set_direct_binding(dst, previous=src)
    elif scenario == "retained":
        retained = client.post(url + "/cleanup-previous", json={"action": "dismiss", "ticket": ticket})
        assert retained.status_code == 200
        assert client.get(url).json()["cleanup_ticket"] is None
    elif scenario == "pending":
        boot.set_pending_migration(migration_id="move-2", mode="migrate", source=dst, target=tmp_path / "next")
    elif scenario == "stale":
        ticket = "f" * 32
    body = {"action": "delete"}
    if scenario != "missing":
        body["ticket"] = ticket
    response = client.post(url + "/cleanup-previous", json=body)
    assert response.status_code in (400, 422)
    assert (src / "user_data/secrets.json").read_text() == '{"ai_model": "test"}'


@pytest.mark.parametrize("scenario", [
    "source_replaced", "dest_replaced", "new_data", "truncated_target", "missing_target_file",
    "changed_source", "extra_cache", "db_open", "desktop_busy", "engine_busy", "corrupt_target_database",
])
def test_cleanup_retains_original_on_drift_or_occupancy(tmp_path, isolated_bootstrap, scenario):
    from contextlib import ExitStack, closing

    src, dst, ticket = _moved(tmp_path)
    original = src
    with ExitStack() as locks:
        if scenario == "source_replaced":
            original = src.rename(tmp_path / "saved")
            _seed_sample_data_dir(src)
        elif scenario == "dest_replaced":
            dst.rename(tmp_path / "removed-disk")
            dst.mkdir()
            assert not boot.check_pinned_data_dir_ready()[0]
        elif scenario == "new_data":
            (src / "strategies/only-copy.json").write_text("new")
        elif scenario == "extra_cache":
            (src / "webview/Cache/new-only.tmp").write_text("new")
        elif scenario == "changed_source":
            (src / "user_data/preferences.json").write_text("different")
        elif scenario == "truncated_target":
            (dst / "user_data/preferences.json").write_bytes(b"")
        elif scenario == "missing_target_file":
            (dst / "user_data/secrets.json").unlink()
        elif scenario == "desktop_busy":
            mig._acquire_desktop_lock(src, locks)
        elif scenario == "engine_busy":
            lock = MiningProcessLock(src)
            lock.acquire(role="active-engine")
            locks.callback(lock.release)
        elif scenario == "corrupt_target_database":
            (dst / "research/engine/jobs.sqlite3").write_bytes(b"corrupt-sqlite-bytes")
        else:
            db = locks.enter_context(closing(sqlite3.connect(src / "research/engine/jobs.sqlite3")))
            db.execute("BEGIN IMMEDIATE")
        with pytest.raises((mig.DataDirMigrationError, boot.StorageBootstrapError)):
            mig.cleanup_previous_data_dir(active_data_dir=dst, ticket=ticket)
        assert (original / "user_data/secrets.json").is_file()
        assert (src / "user_data/secrets.json").is_file()
        assert boot.load_storage_config()["previous_cleanup_pending"]


def test_cleanup_never_deletes_a_recreated_path(tmp_path, isolated_bootstrap, monkeypatch):
    src, dst, ticket = _moved(tmp_path)
    remove = mig._remove_verified_backup
    attempted = []

    def concurrent_start(path, *args, **kwargs):
        if Path(path).name == "backup":
            assert Path(path) != src
            assert not src.exists()
            src.mkdir()
            (src / "created-after-detach.txt").write_text("new instance")
            attempted.append(True)
        return remove(path, *args, **kwargs)

    monkeypatch.setattr(mig, "_remove_verified_backup", concurrent_start)
    assert mig.cleanup_previous_data_dir(active_data_dir=dst, ticket=ticket)["ok"]
    assert attempted and (src / "created-after-detach.txt").read_text() == "new instance"
    with pytest.raises(mig.DataDirMigrationError):
        mig.cleanup_previous_data_dir(active_data_dir=dst, ticket=ticket)


def test_managed_workspace_lock_and_lock_exclusions(tmp_path, isolated_bootstrap):
    src, dst = tmp_path / "src", tmp_path / "dst"
    path = Path("tivelo-desktop/workspaces") / ("a" * 64) / "data"
    slot = src / path
    _seed_sample_data_dir(slot)
    lock = MiningProcessLock(slot)
    lock.acquire(role="active-slot")
    try:
        with pytest.raises(mig.DataDirMigrationError, match="占用"):
            mig.execute_offline_migration(src, dst, commit_bootstrap=False)
    finally:
        lock.release()
    mig.execute_offline_migration(src, dst, commit_bootstrap=False)
    assert (dst / path / "user_data/preferences.json").exists()
    assert not list((dst / path).glob(".*lock"))


@pytest.mark.parametrize("when", ["removed", "changed", "new_file", "cancel", "cancel_at_commit", "stale_plan"])
def test_final_checks_block_changes_before_binding(tmp_path, isolated_bootstrap, when):
    src, dst = tmp_path / "source", tmp_path / "destination"
    _seed_sample_data_dir(src)
    boot.set_pending_migration(migration_id="m", mode="migrate", source=src, target=dst)
    cancel = threading.Event()

    def inject(p):
        part = dst / "kline_daily/date=2026-12-20/part.parquet"
        if p.stage == "committing" and when == "cancel_at_commit":
            cancel.set()
        if p.stage != "verifying":
            return
        if when == "stale_plan":
            boot.set_pending_migration(migration_id="next", mode="migrate", source=src, target=tmp_path / "new")
        elif when == "cancel":
            cancel.set()
        elif when == "removed":
            part.unlink()
        elif when == "changed":
            part.write_bytes(b"X" * part.stat().st_size)
        elif when == "new_file":
            (dst / "unexpected-file").touch()

    with pytest.raises((mig.DataDirMigrationError, boot.StorageBootstrapError)):
        mig.execute_offline_migration(src, dst, migration_id="m", progress_cb=inject, cancel_event=cancel)
    record = boot.load_storage_config()
    assert not record["previous_cleanup_pending"] and not record["active_data_dir"]
    assert record["pending_migration"]["id"] == ("next" if when == "stale_plan" else "m")
    assert (src / "kline_daily/date=2026-12-20/part.parquet").read_bytes().startswith(b"PAR1")
    assert (dst / mig.MIGRATION_MARKER).is_file()


def test_commit_failure_leaves_retryable_target_and_rejects_incomplete_rebind(
    tmp_path, isolated_bootstrap, monkeypatch,
):
    src, dst = tmp_path / "source", tmp_path / "destination"
    _seed_sample_data_dir(src)
    boot.set_pending_migration(migration_id="move", mode="migrate", source=src, target=dst)

    def fail(**kwargs):
        raise OSError("bootstrap write failed")

    with monkeypatch.context() as m:
        m.setattr(mig, "commit_migration_target", fail)
        with pytest.raises(OSError, match="bootstrap write failed"):
            mig.execute_offline_migration(src, dst, migration_id="move")
    assert (dst / mig.MIGRATION_MARKER).is_file()
    assert not mig.preflight_data_dir_change(src, str(dst), mode="rebind")["ok"]
    with pytest.raises(boot.StorageBootstrapError):
        boot.set_direct_binding(dst)
    (src / "strategies/custom/demo.py").rename(src / "strategies/custom/renamed.py")
    with pytest.raises(mig.DataDirMigrationError, match="多余文件"):
        mig.execute_offline_migration(src, dst, migration_id="move")
    (src / "strategies/custom/renamed.py").rename(src / "strategies/custom/demo.py")
    result = mig.execute_offline_migration(src, dst, migration_id="move")
    assert result["ok"] and result["reused_files"] > 0
    assert not (dst / mig.MIGRATION_MARKER).exists()


def test_no_switch_on_lost_mount_or_replaced_source(tmp_path, isolated_bootstrap, monkeypatch):
    src, dst = tmp_path / "src", tmp_path / "target"
    _seed_sample_data_dir(src)
    boot.set_pending_migration(migration_id="one", mode="migrate", source=src, target=dst)
    with monkeypatch.context() as m:
        m.setattr(mig, "_check_volume_mounted", lambda p: "外置磁盘未挂载" if p == dst else None)
        with pytest.raises(mig.DataDirMigrationError, match="未挂载"):
            mig.execute_offline_migration(src, dst, migration_id="one")
    src.rename(tmp_path / "old-src")
    _seed_sample_data_dir(src)
    with pytest.raises(mig.DataDirMigrationError, match="源目录已改变"):
        mig.execute_offline_migration(src, dst, migration_id="one")
    assert not dst.exists()


def test_dotenv_update_handles_multiline_and_duplicate_keys(tmp_path):
    from dotenv import dotenv_values

    path = tmp_path / ".env"
    path.write_text('OTHER="first\nDATA_DIR=inside\nlast"\nexport DATA_DIR=one\nDATA_DIR=two\n')
    target = tmp_path / "中文 data #1"
    mig._update_dotenv_data_dir(path, target)
    assert dotenv_values(path) == {"OTHER": "first\nDATA_DIR=inside\nlast", "DATA_DIR": str(target)}


def test_win32_cold_import_with_dotenv(tmp_path):
    import subprocess

    env = tmp_path / "cold.env"
    env.write_text('DATA_DIR="D:/My Data"\n')
    result = subprocess.run(
        [sys.executable, "-B", "-c", "import sys, pathlib, pydantic_settings, dotenv; "
         "sys.platform='win32'; from app.config import settings; print(settings.data_dir)"],
        env={k: v for k, v in {**os.environ, "TICKFLOW_ENV_FILE": str(env)}.items() if k != "DATA_DIR"},
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert "My Data" in result.stdout


@pytest.mark.parametrize("failure", ["create_identity", "unlink_marker", "missing_directory"])
def test_binding_is_recoverable_on_each_side_of_commit(tmp_path, isolated_bootstrap, monkeypatch, failure):
    src, dst = tmp_path / "src", tmp_path / "dst"
    _seed_sample_data_dir(src)
    boot.set_direct_binding(src)
    boot.set_pending_migration(migration_id="one", mode="migrate", source=src, target=dst)
    marker = dst / mig.MIGRATION_MARKER

    if failure == "create_identity":
        token = mig.directory_token

        def fail(root, **kw):
            if root == dst and kw.get("create"):
                raise OSError("write interrupted")
            return token(root, **kw)

        with monkeypatch.context() as m:
            m.setattr(mig, "directory_token", fail)
            with pytest.raises(OSError, match="interrupted"):
                mig.execute_offline_migration(src, dst, migration_id="one")
        assert marker.exists() and not (dst / boot.DIRECTORY_ID).exists()
        assert boot.load_storage_config()["active_data_dir"] == str(src.resolve())
        assert mig.execute_offline_migration(src, dst, migration_id="one")["reused_files"] > 0
    elif failure == "unlink_marker":
        unlink = Path.unlink

        def block_removal(path, **kwargs):
            if path == marker:
                raise PermissionError("marker in use")
            return unlink(path, **kwargs)

        with monkeypatch.context() as m:
            m.setattr(Path, "unlink", block_removal)
            assert mig.execute_offline_migration(src, dst, migration_id="one")["ok"]
        assert marker.exists()
    else:
        mig.execute_offline_migration(src, dst, migration_id="one")
        moved = (dst / "user_data").rename(tmp_path / "elsewhere")
        assert not boot.check_pinned_data_dir_ready()[0]
        moved.rename(dst / "user_data")
    assert boot.check_pinned_data_dir_ready()[0]
    assert not marker.exists()
    assert (src / "user_data/secrets.json").read_bytes() == (dst / "user_data/secrets.json").read_bytes()
    assert boot.load_storage_config()["active_data_dir"] == str(dst.resolve())


@pytest.mark.parametrize("failure", ["write_error", "active_changed", "new_source", "new_after_seal"])
def test_during_backup_detach_no_unverified_files_are_removed(tmp_path, isolated_bootstrap, monkeypatch, failure):
    src, dst, ticket = _moved(tmp_path)
    rename = Path.rename
    remove = mig._remove_verified_backup

    def race(self, target):
        path = rename(self, target)
        if self == src:
            if failure == "active_changed":
                (dst / "user_data/secrets.json").unlink()
            if failure == "new_source":
                (path / "new-only").write_text("retained")
        return path

    def interrupted():
        raise OSError("config fsync failed")

    def new_file(path, plan):
        (path / "new-only").write_text("retained")
        remove(path, plan)

    monkeypatch.setattr(Path, "rename", race)
    if failure == "new_after_seal":
        monkeypatch.setattr(mig, "_remove_verified_backup", new_file)
        result = mig.cleanup_previous_data_dir(active_data_dir=dst, ticket=ticket)
        assert not result["ok"] and result["action"] == "partial"
        assert (Path(result["previous_data_dir"]) / "new-only").read_text() == "retained"
        assert (dst / "user_data/secrets.json").is_file()
        return
    if failure == "write_error":
        monkeypatch.setattr(mig, "mark_previous_cleanup_done", interrupted)
    with pytest.raises((OSError, mig.DataDirMigrationError)):
        mig.cleanup_previous_data_dir(active_data_dir=dst, ticket=ticket)
    assert (src / "user_data/secrets.json").read_text() == '{"ai_model": "test"}'
    assert boot.load_storage_config()["previous_cleanup_pending"]
    if failure == "new_source":
        assert (src / "new-only").read_text() == "retained"


def test_storage_change_does_not_truncate_stale_temporary_paths(tmp_path, isolated_bootstrap):
    env = tmp_path / ".env"
    existing = tmp_path / ".env.tmp"
    existing.write_text("user file")
    env.write_bytes(b"OTHER=value\r\nDATA_DIR=old\r\n")
    mig._update_dotenv_data_dir(env, tmp_path / "new")
    assert existing.read_text() == "user file"
    assert env.read_bytes().startswith(b"OTHER=value\r\nDATA_DIR=")
    assert b"\r\r\n" not in env.read_bytes()


def test_mining_lock_hardlink_does_not_truncate_user_file(tmp_path, isolated_bootstrap):
    src = tmp_path / "src"
    _seed_sample_data_dir(src)
    secret = src / "user_data/secrets.json"
    (src / ".mining_process.lock").hardlink_to(secret)
    with pytest.raises(mig.DataDirMigrationError, match="进程锁"):
        mig.execute_offline_migration(src, tmp_path / "dst", commit_bootstrap=False)
    assert secret.read_text() == '{"ai_model": "test"}'


def test_sqlite_failure_reaches_offline_window(tmp_path, isolated_bootstrap, monkeypatch):
    from app import desktop_storage_ui as ui

    src, dst = tmp_path / "src", tmp_path / "dst"
    _seed_sample_data_dir(src)
    (src / "broken.db").write_bytes(b"SQLite format 3\x00" + b"broken" * 128)
    boot.set_pending_migration(migration_id="one", mode="migrate", source=src, target=dst)
    views = []

    def create_window(*args, **kw):
        views.append(kw["js_api"])
        return SimpleNamespace(show=lambda: None)

    def start(ready, **kw):
        ready()
        workers[0].join(timeout=10)
        assert not workers[0].is_alive()

    workers = []

    def worker(**kw):
        thread = threading.Thread(**kw)
        workers.append(thread)
        return thread

    monkeypatch.setattr(ui, "_setup_migration_logging", lambda: None)
    monkeypatch.setattr(ui, "threading", SimpleNamespace(Thread=worker, Lock=threading.Lock, Event=threading.Event))
    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(create_window=create_window, start=start))
    monkeypatch.setattr(ui, "spawn_detached_desktop", lambda: pytest.fail("unexpected restart"))
    assert ui.run_offline_migration_gui() == 1
    state = views[0].get_state()
    assert state["stage"] == "failed" and state["done"] and not state["succeeded"]
    assert "原始数据已保留" in state["error"]
    assert boot.load_storage_config()["active_data_dir"] is None


@pytest.mark.parametrize("mode", ["rebind", "migrate"])
def test_desktop_script_and_settings_share_handoff_state(tmp_path, isolated_bootstrap, monkeypatch, mode):
    import runpy

    from app import desktop, desktop_storage_ui
    from app.services import auth

    src, dst = tmp_path / "src", tmp_path / "dst"
    _seed_sample_data_dir(src)
    if mode == "rebind":
        _seed_sample_data_dir(dst)
    boot.set_direct_binding(src)
    restarts = []
    closed = threading.Event()
    window = SimpleNamespace(show=lambda: None, destroy=closed.set)

    def start(ready, **kwargs):
        ready()
        assert desktop._active_window is window
        body = {"mode": mode, "target_dir": str(dst), "auto_append_subdir": False}
        with _make_settings_client(src) as client:
            result = client.post("/api/settings/data-dir/preflight", json=body).json()
            assert result["ok"]
            body["confirmed_warnings"] = [w["code"] for w in result["warnings"]]
            response = client.post("/api/settings/data-dir/apply", json=body)
            assert response.status_code == 200 and response.json()["restarting"]
        assert closed.wait(3)

    def launch(gui):
        assert gui is desktop.main
        desktop._open_window("http://127.0.0.1")
        return 0

    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(
        settings={}, create_window=lambda *args, **kw: window, start=start,
    ))
    monkeypatch.setitem(sys.modules, "app.desktop_engines.launcher", SimpleNamespace(launch=launch))
    monkeypatch.setattr(desktop_storage_ui, "spawn_detached_desktop", restarts.append)
    monkeypatch.setattr(config_mod, "_IS_FROZEN", True)
    monkeypatch.setattr(config_mod.settings, "data_dir", src)
    monkeypatch.setattr(auth, "is_configured", lambda: False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "argv", ["desktop.py"])
    with pytest.raises(SystemExit) as exited:
        runpy.run_path(desktop.__file__, run_name="__main__")
    assert exited.value.code == 0
    assert len(restarts) == 1 and "--wait-pid" in restarts[0]
    assert ("--apply-data-migration" in restarts[0]) == (mode == "migrate")
    assert (src / "user_data/secrets.json").is_file()


def test_sqlite_locks_survive_scans_and_backup_detach(tmp_path, isolated_bootstrap, monkeypatch):
    """A second connection in the same process cannot expose lost POSIX locks."""
    import subprocess

    src, dst = tmp_path / "src", tmp_path / "dst"
    _seed_sample_data_dir(src)
    boot.set_pending_migration(migration_id="one", mode="migrate", source=src, target=dst)
    probed = []

    def assert_locked(root):
        for name in ("research/engine/jobs.sqlite3", "tivelo-desktop/combinations.sqlite3"):
            result = subprocess.run(
                [sys.executable, "-B", "-c",
                 "import sqlite3, sys; db=sqlite3.connect(sys.argv[1], timeout=0); db.execute('BEGIN IMMEDIATE')",
                 str(root / name)],
                capture_output=True, text=True, timeout=10,
            )
            assert result.returncode != 0 and "locked" in result.stderr, (root, name, result.stderr)
        probed.append(root)

    def check(stage):
        if stage.stage == "committing":
            assert_locked(src)
            assert_locked(dst)

    mig.execute_offline_migration(src, dst, migration_id="one", progress_cb=check)
    boot.confirm_desktop_start(dst)
    ticket = boot.load_storage_config()["migration_receipt"]["ticket"]
    remove = mig._remove_verified_backup

    def before_remove(root, plan):
        if os.name != "nt":  # Windows needs closed source handles to remove files.
            assert_locked(root)
        remove(root, plan)

    monkeypatch.setattr(mig, "_remove_verified_backup", before_remove)
    assert mig.cleanup_previous_data_dir(active_data_dir=dst, ticket=ticket)["ok"]
    assert probed[:2] == [src, dst]
    if os.name != "nt":
        assert len(probed) == 3


@pytest.mark.parametrize("case", ["checkpoint", "new_wal_row", "log_rotated"])
def test_sqlite_checkpoint_and_appended_log_preserve_the_complete_backup(tmp_path, isolated_bootstrap, case):
    from contextlib import closing

    src, dst = tmp_path / "src", tmp_path / "dst"
    _seed_sample_data_dir(src)
    (src / "logs").mkdir()
    (src / "logs/desktop.log").write_text("before\n")
    boot.set_pending_migration(migration_id="one", mode="migrate", source=src, target=dst)
    with closing(sqlite3.connect(src / "test.db")) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
        db.execute("INSERT INTO t VALUES (1)")
        db.commit()
        assert (src / "test.db-wal").stat().st_size > 0
        mig.execute_offline_migration(src, dst, migration_id="one")
    boot.confirm_desktop_start(dst)
    ticket = boot.load_storage_config()["migration_receipt"]["ticket"]
    with (dst / "logs/desktop.log").open("a") as stream:
        stream.write("started\n")
    if case == "log_rotated":
        (dst / "logs/desktop.log").write_text("new rotated log file\n")
    if case in ("checkpoint", "log_rotated"):
        assert mig.cleanup_previous_data_dir(active_data_dir=dst, ticket=ticket)["ok"]
        assert not src.exists()
        with closing(sqlite3.connect(dst / "test.db")) as db:
            assert db.execute("SELECT * FROM t").fetchall() == [(1,)]
        expected_log = "new rotated log file\n" if case == "log_rotated" else "before\nstarted\n"
        assert (dst / "logs/desktop.log").read_text() == expected_log
        return
    with closing(sqlite3.connect(src / "test.db")) as db:
        db.execute("INSERT INTO t VALUES (2)")
        db.commit()
        with pytest.raises(mig.DataDirMigrationError):
            mig.cleanup_previous_data_dir(active_data_dir=dst, ticket=ticket)
        assert db.execute("SELECT * FROM t ORDER BY id").fetchall() == [(1,), (2,)]
        assert (src / "logs/desktop.log").read_text() == "before\n"


def test_orphaned_worker_lock_blocks_migration(tmp_path, isolated_bootstrap):
    src, dst = tmp_path / "src", tmp_path / "dst"
    _seed_sample_data_dir(src)
    attempt = src / "research/engine/jobs/job/node/attempt-1"
    lock = MiningProcessLock(attempt)
    lock.acquire(role="engine-node")
    try:
        with pytest.raises(mig.DataDirMigrationError, match="研究任务"):
            mig.execute_offline_migration(src, dst, commit_bootstrap=False)
    finally:
        lock.release()
    assert not dst.exists()
    assert mig.execute_offline_migration(src, dst, commit_bootstrap=False)["ok"]
    assert not (dst / attempt.relative_to(src) / ".mining_process.lock").exists()


def test_cancel_pending_requires_same_plan_and_same_source(tmp_path, isolated_bootstrap):
    src, dst = tmp_path / "src", tmp_path / "dst"
    _seed_sample_data_dir(src)
    boot.set_pending_migration(migration_id="latest", mode="migrate", source=src, target=dst)
    with pytest.raises(boot.StorageBootstrapError, match="失效"):
        boot.clear_pending_migration("obsolete")
    saved = src.rename(tmp_path / "detached")
    src.mkdir()
    with pytest.raises(boot.StorageBootstrapError, match="原目录身份"):
        boot.clear_pending_migration("latest")
    assert boot.load_storage_config()["pending_migration"]["id"] == "latest"
    src.rename(tmp_path / "different-volume")
    saved.rename(src)
    boot.clear_pending_migration("latest")
    assert not boot.load_storage_config()["pending_migration"]
    assert (src / "user_data/secrets.json").is_file()


def test_partial_directory_cannot_become_offline_source(tmp_path, isolated_bootstrap):
    src, dst = tmp_path / "src", tmp_path / "dst"
    _seed_sample_data_dir(src)
    (src / mig.MIGRATION_MARKER).write_text("{}")
    assert not mig.preflight_data_dir_change(src, str(dst), mode="migrate")["ok"]
    with pytest.raises(mig.DataDirMigrationError, match="源目录含有未完成的迁移"):
        mig.execute_offline_migration(src, dst, commit_bootstrap=False)
    assert not dst.exists() and (src / mig.MIGRATION_MARKER).exists()


def test_cleanup_succeeds_after_real_boot_detect_capabilities_webview_and_normal_usage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_bootstrap: Path,
) -> None:
    from contextlib import closing

    from app.repository.store import DataStore
    from app.tickflow.policy import detect_capabilities

    src, dst = tmp_path / "src", tmp_path / "dst"
    _seed_sample_data_dir(src)
    (src / "capabilities.json").write_text('{"tier": "free", "checked_at": "2026-01-01"}', encoding="utf-8")
    (src / ".matrix_generation_stock.json").write_text('{"gen": 1}', encoding="utf-8")
    (src / ".staging").mkdir(exist_ok=True)
    (src / ".staging" / "stale.part").write_bytes(b"tmp")
    (src / ".daily_repair_staging").mkdir(exist_ok=True)
    (src / ".daily_repair_staging" / "old.part").write_bytes(b"tmp")
    (src / "user_data" / "integrity_report.json").write_text('{"ok": true}', encoding="utf-8")
    (src / "user_data" / "daily_integrity_state.json").write_text('{"rev": 1}', encoding="utf-8")
    (src / "logs").mkdir(exist_ok=True)
    (src / "logs" / "desktop.log").write_text("before\n", encoding="utf-8")

    boot.set_pending_migration(migration_id="real-boot", mode="migrate", source=src, target=dst)
    mig.execute_offline_migration(src, dst, migration_id="real-boot")
    boot.confirm_desktop_start(dst)
    ticket = boot.load_storage_config()["migration_receipt"]["ticket"]

    # Simulate real desktop startup & usage on dst:
    # 1. DataStore + detect_capabilities() rewrites capabilities.json
    # 2. Matrix generation metadata & integrity reports update; staging dirs cleaned
    # 3. WebView LevelDB compacts/deletes old ldb and writes a new one
    # 4. User edits preferences.json & inserts a new job row in SQLite
    # 5. DesktopStore.guard() holds a lifetime read transaction on combinations.sqlite3
    monkeypatch.setattr(config_mod.settings, "data_dir", dst)
    store = DataStore(dst, defer_database=True)
    try:
        detect_capabilities()
        (dst / ".matrix_generation_stock.json").write_text('{"gen": 2}', encoding="utf-8")
        (dst / ".staging" / "stale.part").unlink()
        (dst / ".daily_repair_staging" / "old.part").unlink()
        (dst / ".daily_repair_staging").rmdir()
        (dst / "user_data" / "integrity_report.json").write_text('{"ok": true, "checked": 2}', encoding="utf-8")
        (dst / "user_data" / "daily_integrity_state.json").write_text('{"rev": 2}', encoding="utf-8")
        (dst / "webview" / "Local Storage" / "prefs.ldb").unlink()
        (dst / "webview" / "Local Storage" / "000005.ldb").write_bytes(b"compacted")
        (dst / "user_data" / "preferences.json").write_text('{"onboarding_completed": true, "theme": "light"}', encoding="utf-8")
        with closing(sqlite3.connect(dst / "research/engine/jobs.sqlite3")) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("INSERT INTO jobs VALUES ('job-2', 'running')")
            conn.commit()

        with closing(sqlite3.connect(dst / "tivelo-desktop/combinations.sqlite3", isolation_level=None)) as guard_db:
            guard_db.execute("BEGIN")
            guard_db.execute("SELECT 1 FROM active").fetchall()
            result = mig.cleanup_previous_data_dir(active_data_dir=dst, ticket=ticket)
            assert result["ok"] is True
            assert result["action"] == "deleted"
    finally:
        store.close()

    assert not src.exists()
    assert '"light"' in (dst / "user_data" / "preferences.json").read_text(encoding="utf-8")
    with closing(sqlite3.connect(dst / "research/engine/jobs.sqlite3")) as conn:
        assert conn.execute("SELECT id FROM jobs ORDER BY id").fetchall() == [("job-1",), ("job-2",)]


def test_recovery_relocate_allows_confirmed_tsp_backup_and_rejects_random_folder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_bootstrap: Path,
) -> None:
    from app import desktop_storage_ui as ui

    original = tmp_path / "original"
    _seed_sample_data_dir(original)
    boot.set_direct_binding(original)
    # Simulate unplugged original drive
    original.rename(tmp_path / "unplugged")

    random_dir = tmp_path / "random_empty"
    random_dir.mkdir()
    incomplete_dir = tmp_path / "incomplete_backup"
    _seed_sample_data_dir(incomplete_dir)
    (incomplete_dir / boot.MIGRATION_MARKER).write_text("{}", encoding="utf-8")
    manual_backup = tmp_path / "manual_backup"
    _seed_sample_data_dir(manual_backup)  # No .tsp-storage-id

    picked = {"path": str(random_dir)}
    apis: list[object] = []
    destroyed = {"count": 0}

    class _FakeWindow:
        def show(self):
            return None

        def destroy(self):
            destroyed["count"] += 1

        def create_file_dialog(self, _kind):
            return [picked["path"]]

    def create_window(*_args, **kw):
        apis.append(kw["js_api"])
        return _FakeWindow()

    def start(ready, **_kw):
        ready()
        api_obj = apis[-1]
        # 1. Random folder without TSP signature is rejected immediately
        r1 = api_obj.relocate()
        assert r1["ok"] is False and not r1.get("needs_confirm")
        # 2. Incomplete migration dir is rejected immediately
        picked["path"] = str(incomplete_dir)
        r2 = api_obj.relocate()
        assert r2["ok"] is False and not r2.get("needs_confirm")
        # 3. Manual TSP backup without .tsp-storage-id asks for explicit confirmation
        picked["path"] = str(manual_backup)
        r3 = api_obj.relocate()
        assert r3["ok"] is False and r3.get("needs_confirm") is True
        assert boot.load_storage_config()["active_data_dir"] == str(original.resolve())
        # 4. Confirming binds cleanly and writes a new .tsp-storage-id
        r4 = api_obj.confirm_relocate()
        assert r4["ok"] is True

    monkeypatch.setitem(
        sys.modules,
        "webview",
        SimpleNamespace(FOLDER_DIALOG=1, create_window=create_window, start=start),
    )
    action = ui._open_recovery_window(
        title="t", heading="h", subtitle="s", path_text=str(original), mode="missing_pinned",
    )
    assert action == "continue"
    assert destroyed["count"] == 1
    cfg = boot.load_storage_config()
    assert cfg["active_data_dir"] == str(manual_backup.resolve())
    assert cfg["active_token"] == boot.directory_token(manual_backup)


def test_offline_migration_emits_verifying_progress_for_target_files(
    tmp_path: Path,
    isolated_bootstrap: Path,
) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _seed_sample_data_dir(src)
    stages: list[tuple[str, str]] = []
    mig.execute_offline_migration(
        src,
        dst,
        commit_bootstrap=False,
        progress_cb=lambda p: stages.append((p.stage, p.current_file)),
    )
    assert any(stage == "verifying" and bool(cur) for stage, cur in stages)


def test_windows_dotenv_handles_utf8_bom(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pydantic_settings import DotEnvSettingsSource

    env_file = tmp_path / ".env"
    env_file.write_bytes(b'\xef\xbb\xbfDATA_DIR="D:\\new\\tsp"\nOTHER=1\n')
    monkeypatch.setattr(config_mod.sys, "platform", "win32")

    assert config_mod._dotenv_data_dir_value(env_file) == "D:/new/tsp"
    src = DotEnvSettingsSource(config_mod.Settings, env_file=env_file, env_file_encoding="utf-8")
    parsed = config_mod._windows_dotenv_vars(src)
    assert parsed.get("data_dir") == "D:/new/tsp"
    assert parsed.get("other") == "1"


def test_offline_migration_gui_closing_window_signals_cancel_and_joins_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_bootstrap: Path,
) -> None:
    from app import desktop_storage_ui as ui

    src, dst = tmp_path / "src", tmp_path / "dst"
    _seed_sample_data_dir(src)
    boot.set_pending_migration(migration_id="close-mid-copy", mode="migrate", source=src, target=dst)

    entered = threading.Event()
    observed = {"cancelled": False, "exited": False}

    def fake_execute(*_args, cancel_event=None, **_kwargs):
        entered.set()
        if cancel_event is not None and cancel_event.wait(timeout=5.0):
            observed["cancelled"] = True
        observed["exited"] = True
        raise mig.DataDirMigrationCancelledError("cancelled on window close")

    def create_window(*_args, **_kw):
        return SimpleNamespace(show=lambda: None, destroy=lambda: None)

    def start(ready, **_kw):
        ready()
        assert entered.wait(timeout=5.0)
        # Simulate user clicking the OS window close button while copying is active.

    monkeypatch.setattr(ui, "_setup_migration_logging", lambda: None)
    monkeypatch.setattr(ui, "execute_offline_migration", fake_execute)
    monkeypatch.setattr(ui, "spawn_detached_desktop", lambda: pytest.fail("unexpected restart"))
    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(create_window=create_window, start=start))

    code = ui.run_offline_migration_gui()
    assert code == 1
    assert observed["cancelled"] is True
    assert observed["exited"] is True
