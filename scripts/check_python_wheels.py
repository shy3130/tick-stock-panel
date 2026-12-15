"""Check registry wheels for source installs. Never write the checkout's lock or venv."""

import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
import tomllib
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
TARGETS = (
    "x86_64-pc-windows-msvc",
    "aarch64-apple-darwin",
    "x86_64-unknown-linux-gnu",
    "aarch64-unknown-linux-gnu",
)


def supported_minors(requirement: str) -> range:
    match = re.fullmatch(r">=3\.(\d+),\s*<3\.(\d+)", requirement)
    if not match or int(match[1]) >= int(match[2]):
        raise ValueError(f"Expected a bounded CPython 3 range, got {requirement!r}")
    return range(int(match[1]), int(match[2]))


def report(message: str) -> None:
    print(message, flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as stream:
            print(message, file=stream)


def missing_wheels(project: Path, minor: int, env: dict[str, str]) -> list[str]:
    errors = []
    for target in TARGETS:
        result = subprocess.run(
            [
                "uv",
                "sync",
                "--frozen",
                "--extra",
                "dev",
                "--dry-run",
                "--no-install-local",
                "--no-build",
                "--python",
                f"cpython-3.{minor}",
                "--python-platform",
                target,
            ],
            cwd=project,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode:
            detail = result.stderr.strip()
            # Only a known wheel gap is advisory in preview. Network, resolver
            # and interpreter failures must still fail the job.
            if (
                "has no binary distribution" not in detail
                and "source distribution or wheel" not in detail
            ):
                raise RuntimeError(detail)
            errors.append(f"CPython 3.{minor} / {target} — {detail.split('error: ')[-1]}")
        else:
            print(f"CPython 3.{minor} / {target} OK")
    return errors


def preview(temp: Path, requirement: str, minor: int, env: dict[str, str]) -> None:
    python = f"cpython-3.{minor}"
    downloads = subprocess.check_output(
        ["uv", "python", "list", python, "--only-downloads", "--output-format", "json"],
        text=True,
        env=env,
    )
    if not any(
        item["variant"] == "default"
        and re.fullmatch(rf"3\.{minor}\.\d+", item["version"])
        for item in json.loads(downloads)
    ):
        report(f"uv 尚未提供标准 CPython 3.{minor} 正式版，本次未验证。")
        return

    # Keep all local sources at their original relative paths. Only the two
    # manifest files in this private directory are writable inputs to uv.
    project = temp / "backend"
    project.mkdir()
    (temp / "packages").symlink_to(
        BACKEND.parent / "packages", target_is_directory=True
    )
    (project / "app").symlink_to(BACKEND / "app", target_is_directory=True)
    manifest = (BACKEND / "pyproject.toml").read_text(encoding="utf-8")
    widened = requirement.replace(f"<3.{minor}", f"<3.{minor + 1}")
    (project / "pyproject.toml").write_text(
        manifest.replace(requirement, widened, 1), encoding="utf-8"
    )
    shutil.copyfile(BACKEND / "uv.lock", project / "uv.lock")
    subprocess.run(["uv", "lock", "--python", python], cwd=project, env=env, check=True)

    def versions(path: Path) -> set[tuple[str, str]]:
        packages = tomllib.loads((path / "uv.lock").read_text(encoding="utf-8"))[
            "package"
        ]
        return {(pkg["name"], pkg["version"]) for pkg in packages}

    changes = versions(project) ^ versions(BACKEND)
    if changes:
        report(
            f"CPython 3.{minor} 需要调整依赖，暂不扩大支持范围。差异为 {sorted(changes)}"
        )
        print(f"::warning::CPython 3.{minor} 需要调整依赖，详见任务摘要。")
        return
    errors = missing_wheels(project, minor, env)
    if errors:
        report("预检发现安装包缺口，暂不扩大支持范围。\n\n" + "\n\n".join(errors))
        print(f"::warning::CPython 3.{minor} 缺少预编译包，详见任务摘要。")
        return
    subprocess.run(
        ["uv", "sync", "--locked", "--extra", "dev", "--python", python],
        cwd=project,
        env=env,
        check=True,
    )
    subprocess.run(
        [
            "uv",
            "run",
            "--project",
            str(project),
            "--no-sync",
            "python",
            "-m",
            "pytest",
            "-q",
            "tests/test_tivelo_backtest_bridge.py",
            "tests/backtest/test_dependency_replay.py",
            "tests/backtest/test_cost_model.py",
            "tests/backtest/test_engine_portfolio.py",
            "tests/backtest/test_minute_backtest.py",
        ],
        cwd=BACKEND,
        env=env,
        check=True,
    )
    report(f"CPython 3.{minor} 预检通过。正式开放前仍需验证各平台的启动与回测。")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preview", action="store_true")
    args = parser.parse_args()
    project = tomllib.loads((BACKEND / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]
    versions = supported_minors(project["requires-python"])
    with tempfile.TemporaryDirectory() as folder:
        temp = Path(folder)
        env = dict(
            os.environ,
            UV_PROJECT_ENVIRONMENT=str(temp / "venv"),
            DATA_DIR=str(temp / "data"),
            TSP_STRATEGY_LIBRARY="",
        )
        env.pop("VIRTUAL_ENV", None)
        if args.preview:
            preview(temp, project["requires-python"], versions.stop, env)
            return
        errors = [
            error for minor in versions for error in missing_wheels(BACKEND, minor, env)
        ]
        if errors:
            raise SystemExit("\n".join(errors))
        report(f"全部 {len(versions) * len(TARGETS)} 组 CPython 与平台组合均有安装包。")


if __name__ == "__main__":
    main()
