"""Regression tests use a synthetic external library, never the operator's data."""
from __future__ import annotations

import io
import json
import runpy
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import strategy_library as library
from app.api import strategy as api
from app.backtest.worker import _strategy_dirs
from app.services import resource_bundle
from app.strategy.engine import StrategyEngine

SAMPLE = """import polars as pl

META = {"id": "sample_local", "name": "Sample"}


def filter(df, params):
    return pl.lit(True)
"""


@pytest.fixture
def external(monkeypatch, tmp_path):
    root = tmp_path / "external"
    source = root / "data/strategies/custom"
    source.mkdir(parents=True)
    (root / "backend/app/custom").mkdir(parents=True)
    (source / "sample_local.py").write_text(SAMPLE, encoding="utf-8")
    monkeypatch.setenv("TSP_STRATEGY_LIBRARY", str(root.resolve()))
    library.library_root.cache_clear()
    library.provider.cache_clear()
    try:
        yield root.resolve()
    finally:
        library.provider.cache_clear()
        library.library_root.cache_clear()


def test_worker_and_service_share_sources_and_keep_market_root(external, tmp_path):
    data = tmp_path / "host"
    assert _strategy_dirs(data) == library.strategy_dirs(data)
    engine = StrategyEngine(_strategy_dirs(data))
    assert engine._user_data_dir() == data
    assert engine.get("sample_local").file_path == external / "data/strategies/custom/sample_local.py"
    assert not (data / "strategies/custom/sample_local.py").exists()
    assert library.is_local(engine.get("sample_local").file_path)
    with pytest.raises(resource_bundle.StrategyBundleError, match="不可打包"):
        resource_bundle.build_bundle(data, engine, "sample_local")
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(strategy_engine=engine)))
    with pytest.raises(HTTPException) as exc:
        api.get_strategy_source("sample_local", request)
    assert exc.value.status_code == 403
    saved = api.StrategyCodeSaveRequest(code=SAMPLE, strategy_id="sample_local", mode="update")
    with pytest.raises(ValueError, match="外部目录"):
        api.save_strategy_code_core(saved, engine, data)


def test_no_implicit_discovery(external, monkeypatch, tmp_path):
    monkeypatch.setenv("TSP_STRATEGY_LIBRARY", "")
    assert library.library_root() is None
    assert len(_strategy_dirs(tmp_path)) == 4


def test_external_files_still_use_strategy_safety_checks(external):
    source = external / "data/strategies/custom"
    (source / "bad.py").write_text("import os\n" + SAMPLE, encoding="utf-8")
    engine = StrategyEngine([source])
    assert engine.get("sample_local")
    assert len(engine.load_errors()) == 1
    assert "bad.py" in engine.load_errors()[0]["file"]


def test_refuse_links_to_outside_modules(external, tmp_path):
    foreign = tmp_path / "elsewhere.py"
    foreign.write_text("raise AssertionError\n", encoding="utf-8")
    try:
        (external / "backend/app/custom/code.py").symlink_to(foreign)
    except OSError:
        pytest.skip("symlinks unavailable")
    assert library.library_root() is None


def test_release_rejects_renamed_and_nested_files(tmp_path):
    module = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/check_distribution.py"))
    path = tmp_path / "rules.json"
    path.write_text(json.dumps({"tokens": ["example123", "样例检查"], "paths": [], "blobs": []}), encoding="utf-8")
    guard = module["Guard"]([path])
    bad = module["UnsafeDistributionError"]
    guard.content("web/public.js", b"example")
    with pytest.raises(bad):
        guard.content("examples/Example123.py", b"")
    with pytest.raises(bad):
        guard.content("js/bundle.js", json.dumps("样例检查").encode())
    with pytest.raises(bad):
        guard.content("data/strategies/custom/test.py", b"")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as out:
        out.writestr("renamed.py", "ExAmple123")
    with pytest.raises(bad):
        guard.content("test.whl", archive.getvalue())

