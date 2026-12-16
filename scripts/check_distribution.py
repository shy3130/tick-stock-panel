"""Fail a release on local strategy sources, artifacts or private fingerprints.

Uses only the standard library. Local fingerprints never travel with the app.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import stat
import sys
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
MAX_EXPANDED = 512 * 1024 * 1024
MAX_FILE = 128 * 1024 * 1024
FORBIDDEN = {
    ("data", "strategies"), ("data", "local_research"), ("data", "backtest_runs"),
    ("data", "backtest_filter_data"), ("data", "user_data"), ("data", "ext_data"),
}
SKIP_SOURCE_DIRS = {"__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", ".venv", "node_modules"}


class UnsafeDistributionError(ValueError):
    pass


def local_rules(root: Path) -> list[Path]:
    key = hashlib.sha256(os.fsencode(root.resolve())).hexdigest()
    config = Path.home() / ".config" / "tick-stock-panel" / "libraries" / (key + ".json")
    git_rules = root / ".git" / "hooks" / "strategy-privacy.json"
    paths = [git_rules] if git_rules.is_file() else []
    if config.is_file():
        paths.append(Path(json.loads(config.read_text(encoding="utf-8"))["root"]) / "protection.json")
    if os.environ.get("TSP_DISTRIBUTION_RULES"):
        paths.append(Path(os.environ["TSP_DISTRIBUTION_RULES"]))
    return paths


class Guard:
    def __init__(self, rules=()):
        self.count = 0
        self.expanded = 0
        self.blobs = set()
        self.paths = set()
        terms = set()
        for path in rules:
            spec = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(spec["tokens"], list) or not spec["tokens"] or not all(spec["tokens"]):
                raise UnsafeDistributionError("本地保护规则无效")
            self.blobs.update(spec["blobs"])
            self.paths.update(x.lower() for x in spec["paths"])
            for value in spec["tokens"]:
                terms.add(value.encode().lower())
                terms.add(json.dumps(value, ensure_ascii=True)[1:-1].lower().encode())
        self.pattern = re.compile(b"|".join(re.escape(t) for t in sorted(terms))) if terms else None

    def name(self, name: str) -> None:
        name = name.replace("\\", "/").lower()
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts or any(
            path.parts[i:i + 2] in FORBIDDEN for i in range(len(path.parts) - 1)
        ) or path.name in (".env", "protection.json", "strategy-privacy.json"):
            raise UnsafeDistributionError("不允许的发布路径")
        if any(name == p or (p.endswith("/") and name.startswith(p)) for p in self.paths):
            raise UnsafeDistributionError("发布清单包含本机文件")
        if self.pattern and self.pattern.search(name.encode()):
            raise UnsafeDistributionError("文件名命中本机保护规则")

    def content(self, name: str, data: bytes, depth: int = 0) -> None:
        self.name(name)
        self.count += 1
        if self.blobs:
            blob = hashlib.sha1(b"blob %d\x00" % len(data) + data, usedforsecurity=False)
            if blob.hexdigest() in self.blobs:
                raise UnsafeDistributionError("文件指纹命中本机保护规则")
        if self.pattern and self.pattern.search(data.lower()):
            raise UnsafeDistributionError("文件内容命中本机保护规则")
        if data.startswith(b"PK\x03\x04") or name.lower().endswith((".zip", ".whl", ".pyz")):
            if depth >= 4:
                raise UnsafeDistributionError("压缩包嵌套过深")
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                for entry in archive.infolist():
                    self.expanded += entry.file_size
                    if (self.expanded > MAX_EXPANDED or entry.file_size > MAX_FILE
                            or stat.S_ISLNK(entry.external_attr >> 16) or entry.flag_bits & 1):
                        raise UnsafeDistributionError("压缩包包含链接、加密项或超限文件")
                    self.content(entry.filename, archive.read(entry), depth + 1)

    def tree(self, path: Path, name: str, *, sources=False) -> None:
        self.name(name)
        if path.is_symlink():
            raise UnsafeDistributionError("发布输入包含符号链接")
        if path.is_dir():
            for child in sorted(path.iterdir()):
                if sources and child.name in SKIP_SOURCE_DIRS and child.is_dir() and not child.is_symlink():
                    continue
                self.tree(child, name + "/" + child.name, sources=sources)
            return
        if not path.is_file() or path.stat().st_size > MAX_FILE:
            raise UnsafeDistributionError("发布输入缺失或文件超限")
        self.content(name, path.read_bytes())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sources", action="store_true")
    parser.add_argument("paths", nargs="*", type=Path)
    args = parser.parse_args()
    if not args.sources and not args.paths:
        parser.error("specify --sources or a release input")
    rules = local_rules(ROOT)
    guard = Guard(rules)
    if args.sources:
        for name in ("backend/app", "backend/tests", "frontend/src", "frontend/public",
                     "frontend/vite.config.ts", "packages", "packaging", "scripts", "Dockerfile", ".github"):
            guard.tree(ROOT / name, name, sources=True)
    for path in args.paths:
        label = path.absolute().relative_to(ROOT).as_posix() if path.absolute().is_relative_to(ROOT) else path.name
        guard.tree(path, label)
    if not guard.count:
        raise UnsafeDistributionError("没有可检查的文件")
    print(f"发布检查通过，共 {guard.count} 个文件，{len(rules)} 份本地规则")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, zipfile.BadZipFile) as exc:
        reason = str(exc) if isinstance(exc, UnsafeDistributionError) else type(exc).__name__
        sys.exit(f"发布检查未通过，已阻止打包（{reason}）")
