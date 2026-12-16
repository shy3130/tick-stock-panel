"""Exercise the upgrade checks offline, without invoking uv or modifying a checkout."""

import json
import shutil
import subprocess
import sys
from fnmatch import fnmatchcase
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def switch(tmp_path):
    script = tmp_path / "scripts/dependency_updates.py"
    policy = tmp_path / ".github/dependabot.yml"
    for path in (script, policy):
        path.parent.mkdir()
        shutil.copyfile(ROOT / path.relative_to(tmp_path), path)

    def run(*args, check=True):
        return subprocess.run(
            [sys.executable, "-I", str(script), *args],
            text=True,
            capture_output=True,
            check=check,
        )

    return policy, run


def test_auto_updates_switch_preserves_limits_and_format(switch):
    policy, run = switch
    run("on")
    original = policy.read_text(encoding="utf-8").replace("\n", "\r\n").encode()
    policy.write_bytes(original)
    assert run().stdout.strip() == "on"
    assert run("off").stdout.strip() == "off"
    paused = policy.read_bytes()
    queues = yaml.safe_load(paused)["updates"]
    assert [queue["open-pull-requests-limit"] for queue in queues] == [0, 0, 0]
    assert run("status").stdout.strip() == "off"
    run("off")
    assert policy.read_bytes() == paused
    run("on")
    run("on")
    assert policy.read_bytes() == original


def test_auto_updates_rejects_incomplete_policy_without_writing(switch):
    policy, run = switch
    malformed = policy.read_bytes().replace(b"open-pull-requests-limit:", b"unknown-key:", 1)
    policy.write_bytes(malformed)
    assert run("off", check=False).returncode != 0
    assert policy.read_bytes() == malformed


def test_auto_updates_does_not_report_partial_pause_as_off(switch):
    policy, run = switch
    run("off")
    partial = policy.read_bytes().replace(b"0  # resume=8", b"8", 1)
    policy.write_bytes(partial)
    assert run("status", check=False).returncode != 0
    assert run("on", check=False).returncode != 0
    assert policy.read_bytes() == partial


@pytest.fixture
def check(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import check_python_wheels

    return check_python_wheels


def test_weekly_groups_keep_engine_and_numeric_dependencies_separate():
    policy = yaml.safe_load((ROOT / ".github/dependabot.yml").read_text(encoding="utf-8"))
    updates = {item["directory"]: item for item in policy["updates"]}
    assert updates.keys() == {"/backend", "/frontend", "/mcp-server"}
    for item in updates.values():
        assert item["schedule"]["interval"] == "weekly"
        assert item["versioning-strategy"] == "lockfile-only"
        assert all(group["applies-to"] == "version-updates" for group in item["groups"].values())

    def group_for(package):
        for name, group in updates["/backend"]["groups"].items():
            if any(fnmatchcase(package, pattern) for pattern in group["patterns"]) and not any(
                fnmatchcase(package, pattern) for pattern in group.get("exclude-patterns", [])
            ):
                return name
        return None

    for package in ("tivelo-backtest", "numpy", "numba", "llvmlite", "duckdb", "pyarrow"):
        assert group_for(package) is None
    assert group_for("polars") == group_for("polars-runtime-compat") == "polars-runtime"
    assert group_for("fastapi") == "backend-routine"


def test_frozen_installs_have_no_unlocked_fallback():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert 'uv sync --frozen "$@"\n' in dockerfile
    assert 'CMD ["uv", "run", "--no-sync"' in dockerfile
    assert "RUN pnpm install --frozen-lockfile\n" in dockerfile
    for script in ("dev.sh", "dev.ps1"):
        assert "pnpm install --frozen-lockfile" in (ROOT / script).read_text(encoding="utf-8")


def test_wheel_matrix_follows_bounds_and_checks_every_target(check, tmp_path, monkeypatch):
    assert list(check.supported_minors(">=3.12, <3.14")) == [12, 13]
    for invalid in (">=3.11", ">=3.14,<3.14", ">=3.15,<3.12"):
        with pytest.raises(ValueError):
            check.supported_minors(invalid)
    seen = []

    def sync(cmd, **kwargs):
        assert {"--dry-run", "--frozen", "--no-install-local", "--no-build"} <= set(cmd)
        assert cmd[cmd.index("--python") + 1] == "cpython-3.14"
        target = cmd[cmd.index("--python-platform") + 1]
        seen.append(target)
        if "windows" in target:
            return subprocess.CompletedProcess(cmd, 1, stderr="error: x has no binary distribution")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", sync)
    errors = check.missing_wheels(tmp_path, 14, {})
    assert seen == list(check.TARGETS)
    assert len(errors) == 1 and "windows" in errors[0]


def test_other_uv_errors_are_not_silenced(check, tmp_path, monkeypatch):
    def fail(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, stderr="error: invalid lock")

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(RuntimeError, match="invalid lock"):
        check.missing_wheels(tmp_path, 14, {})


def test_next_python_waits_for_standard_release(check, tmp_path, monkeypatch, capsys):
    available = [
        {"version": "3.15.0rc1", "variant": "default"},
        {"version": "3.15.0", "variant": "freethreaded"},
    ]
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: json.dumps(available))
    check.preview(tmp_path, ">=3.11,<3.15", 15, {})
    assert "未验证" in capsys.readouterr().out
    assert not (tmp_path / "backend").exists()


def test_audit_distinguishes_new_from_existing_findings(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import audit_dependencies as audit

    before, after = tmp_path / "before", tmp_path / "after"
    for root in (before, after):
        for name, lock in audit.LOCKS.items():
            (root / name).mkdir(parents=True)
            (root / name / lock).write_text(root.name if name == "backend" else "same")
    old = {("library", "A"), ("library", "B")}
    candidate = {("library", "B")}

    def scan(path):
        assert path.name == "backend"
        return old if path.parent == before else candidate

    monkeypatch.setattr(audit, "findings", scan)
    audit.audit(after, before)
    candidate.add(("library", "C"))
    with pytest.raises(SystemExit, match="library / C"):
        audit.audit(after, before)


@pytest.mark.parametrize("project", ["backend", "frontend"])
def test_audit_rejects_missing_or_failed_reports(project, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import audit_dependencies as audit

    def failure(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, stdout=b'{"error": "registry unavailable"}')

    monkeypatch.setattr(subprocess, "run", failure)
    with pytest.raises(RuntimeError, match=project):
        audit.findings(ROOT / project)
