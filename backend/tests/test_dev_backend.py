"""Exercise the shared dev launcher without touching the checkout's environment."""

import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def launcher(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import dev_backend

    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_bytes((ROOT / "backend/pyproject.toml").read_bytes())
    (tmp_path / "uv.lock").write_bytes(b"lock one")
    return dev_backend


def create_env(folder):
    python = folder / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    python.parent.mkdir(parents=True)
    python.touch()
    (folder / "pyvenv.cfg").touch()
    return python


def test_launchers_request_the_project_python_range():
    requirement = tomllib.loads((ROOT / "backend/pyproject.toml").read_text("utf-8"))["project"][
        "requires-python"
    ]
    assert requirement == ">=3.11,<3.15"
    for name in ("dev.sh", "dev.ps1"):
        script = (ROOT / name).read_text("utf-8")
        assert f"cpython{requirement}" in script
        assert "dev_backend.py" in script


def test_sync_reuses_existing_environment_and_keeps_extras(launcher, monkeypatch):
    python = create_env(Path(".venv"))
    calls = []

    def sync(cmd, **kwargs):
        calls.append((cmd, kwargs["env"]["UV_PROJECT_ENVIRONMENT"]))

    monkeypatch.setattr(launcher, "compatible", lambda path: path == python)
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", "unrelated")
    monkeypatch.setattr(subprocess, "run", sync)
    assert launcher.prepare([]) == Path(".venv")
    assert calls == [
        (
            ["uv", "sync", "--frozen", "--inexact", "--python", str(python.absolute())],
            str(Path(".venv").absolute()),
        )
    ]
    launcher.prepare([])
    assert len(calls) == 1
    Path("uv.lock").write_bytes(b"lock two")
    launcher.prepare([])
    assert len(calls) == 2
    launcher.prepare(["legacy-cpu", "dev"])
    assert calls[-1][0][-4:] == ["--extra", "legacy-cpu", "--extra", "dev"]


def test_incompatible_environment_is_preserved_and_fallback_reused(launcher, monkeypatch):
    old = create_env(Path(".venv"))
    old.write_bytes(b"old python")
    stamp = old.parents[1] / ".tsp-deps-stamp"
    stamp.write_text("old stamp")
    calls = []

    def sync(cmd, **kwargs):
        folder = Path(kwargs["env"]["UV_PROJECT_ENVIRONMENT"])
        assert folder == Path(".uv/.venv").absolute()
        calls.append(cmd)
        create_env(folder)

    monkeypatch.setattr(launcher, "compatible", lambda path: path != old and path.exists())
    monkeypatch.setattr(subprocess, "run", sync)
    for _ in range(2):
        assert launcher.prepare([]) == Path(".uv/.venv")
    assert len(calls) == 1
    assert old.read_bytes() == b"old python"
    assert stamp.read_text() == "old stamp"


def test_failed_sync_does_not_mark_installed_or_retry(launcher, monkeypatch):
    calls = []

    def fail(cmd, **kwargs):
        calls.append(cmd)
        raise subprocess.CalledProcessError(2, cmd)

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(subprocess.CalledProcessError):
        launcher.prepare([])
    assert len(calls) == 1
    assert not Path(".venv/.tsp-deps-stamp").exists()


def test_unusable_fallback_is_never_overwritten(launcher, monkeypatch):
    for folder in (Path(".venv"), Path(".uv/.venv")):
        folder.mkdir(parents=True)
        (folder / "keep").write_text("preserved")
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected sync"))
    with pytest.raises(RuntimeError, match="venv"):
        launcher.prepare([])
    assert Path(".uv/.venv/keep").read_text() == "preserved"


def test_interpreter_probe(launcher, tmp_path):
    assert launcher.compatible(Path(sys.executable))
    assert not launcher.compatible(tmp_path / "missing")


@pytest.mark.skipif(shutil.which("uv") is None, reason="dev launcher requires uv")
def test_uv_setup_offline_with_broken_venv(tmp_path):
    root = tmp_path / "source checkout"
    backend = root / "backend"
    old = backend / ".venv"
    old.mkdir(parents=True)
    (old / "pyvenv.cfg").write_text("home = missing\n")
    (root / "scripts").mkdir()
    helper = root / "scripts/dev_backend.py"
    shutil.copyfile(ROOT / "scripts/dev_backend.py", helper)
    (backend / "pyproject.toml").write_text(
        '[project]\nname="launcher-test"\nversion="0.0.1"\nrequires-python=">=3.11,<3.15"\n'
    )
    env = {
        **os.environ,
        "UV_OFFLINE": "1",
        "UV_CACHE_DIR": str(tmp_path / "cache"),
        "UV_PROJECT_ENVIRONMENT": str(tmp_path / "other"),
    }
    subprocess.run(["uv", "lock", "--python", sys.executable], cwd=backend, env=env, check=True)

    def launch():
        return subprocess.run(
            [sys.executable, "-I", str(helper)],
            cwd=backend,
            env=env,
            check=True,
            text=True,
            capture_output=True,
        )

    assert launch().stdout.strip() == ".uv/.venv"
    assert (backend / ".uv/.venv/.tsp-deps-stamp").is_file()
    assert (old / "pyvenv.cfg").read_text() == "home = missing\n"
    assert not (tmp_path / "other").exists()
    assert "Syncing" not in launch().stderr
