"""Report existing advisories and reject new ones without changing the lockfiles."""

import argparse
import json
import os
import subprocess
from collections import Counter
from pathlib import Path

LOCKS = {"backend": "uv.lock", "mcp-server": "uv.lock", "frontend": "pnpm-lock.yaml"}


def findings(project: Path) -> set[tuple[str, str]]:
    frontend = project.name == "frontend"
    command = (
        ["pnpm", "audit", "--json", "--registry=https://registry.npmjs.org"]
        if frontend
        else ["uv", "audit", "--frozen", "--output-format", "json"]
    )
    result = subprocess.run(command, cwd=project, stdout=subprocess.PIPE, check=False)
    # Both tools return 1 for known advisories. An unavailable registry, error
    # document or unrecognised result must never count as a clean audit.
    if result.returncode not in (0, 1):
        result.check_returncode()
    try:
        data = json.loads(result.stdout)
        return parse_report(data, frontend, result.returncode)
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError(f"Missing or invalid audit report for {project.name}") from exc


def parse_report(data: dict, frontend: bool, returncode: int) -> set[tuple[str, str]]:
    if frontend:
        expected = sum(data["metadata"]["vulnerabilities"].values())
        issues = {
            (item["module_name"], str(item["id"])) for item in data["advisories"].values()
        }
    else:
        expected = data["summary"]["vulnerabilities"] + data["summary"]["adverse_statuses"]
        issues = {(item["dependency"]["name"], item["id"]) for item in data["vulnerabilities"]}
        issues.update(
            (item["dependency"]["name"], "adverse-status") for item in data["adverse_statuses"]
        )
    if bool(expected) != bool(issues) or (returncode and not issues):
        raise ValueError("Inconsistent advisory count or audit exit code")
    return issues


def audit(root: Path, previous: Path | None) -> None:
    new = []
    for name, lock in LOCKS.items():
        project = root / name
        if previous and (previous / name / lock).read_bytes() == (project / lock).read_bytes():
            continue
        current = findings(project)
        counts = Counter(package for package, _ in current)
        details = ", ".join(f"{package} ({count})" for package, count in sorted(counts.items()))
        message = f"{name} — {len(current)} 条依赖告警。{details}"
        print(message)
        if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
            with Path(summary).open("a", encoding="utf-8") as stream:
                print(f"- {message}", file=stream)
        if previous:
            added = current - findings(previous / name)
            new.extend(f"{name} / {package} / {issue}" for package, issue in sorted(added))
        elif current:
            print(f"::warning::{name} 有待复核的依赖告警，详见任务摘要。")
    if new:
        raise SystemExit("升级引入了新的依赖告警，需人工复核。\n" + "\n".join(new))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compare", action="store_true", help="Compare to the previous/ checkout")
    root = Path(__file__).resolve().parents[1]
    audit(root, root / "previous" if parser.parse_args().compare else None)
