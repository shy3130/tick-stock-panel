"""tdx_down 解释器解析 — 必须逐个探测候选, 不能只试 PATH 上的 python。

实测:PATH 上的 python 是别的 venv (无 pytdx), 只试一个候选就 `chain.python_ok=false`,
download 阶段整段失败。这里锁住「逐个探测 + 取第一个能 import pytdx 的」行为。
"""
from __future__ import annotations

import os
import sys
from types import SimpleNamespace

import pytest

from app.services import local_import as mod


def _fake_run(ok: set[str], seen: list[str]):
    def run(cmd, **kw):
        seen.append(cmd[0])
        rc = 0 if cmd[0] in ok else 1
        return SimpleNamespace(returncode=rc, stdout="", stderr="ModuleNotFoundError: No module named 'pytdx'")
    return run


def test_resolve_falls_through_to_first_working_candidate(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(mod.subprocess, "run", _fake_run({"C:/ok/python.exe"}, seen))
    monkeypatch.setattr(mod, "_pytdx_candidate_pythons",
                        lambda: ["C:/bad/python.exe", "C:/ok/python.exe", "C:/never/python.exe"])

    assert mod.resolve_tdx_down_python("D:/apps/tdx_down") == "C:/ok/python.exe"
    assert seen == ["C:/bad/python.exe", "C:/ok/python.exe"]    # 命中即停, 不再试后面的


def test_resolve_error_lists_every_candidate(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(mod.subprocess, "run", _fake_run(set(), seen))
    monkeypatch.setattr(mod, "_pytdx_candidate_pythons", lambda: ["C:/a/python.exe", "C:/b/python.exe"])

    with pytest.raises(RuntimeError) as ei:
        mod.resolve_tdx_down_python("D:/apps/tdx_down")
    msg = str(ei.value)
    assert "C:/a/python.exe" in msg and "C:/b/python.exe" in msg and "TDX_DOWN_PYTHON" in msg


def test_candidates_start_with_env_and_include_sys_executable(monkeypatch):
    monkeypatch.setenv("TDX_DOWN_PYTHON", "C:/explicit/python.exe")
    cands = mod._pytdx_candidate_pythons()
    assert cands[0] == "C:/explicit/python.exe"
    keys = {os.path.normcase(os.path.abspath(c)) for c in cands}
    assert os.path.normcase(os.path.abspath(sys.executable)) in keys
    assert len(cands) == len(keys)                              # 去重


def test_candidates_deduped_without_env(monkeypatch):
    monkeypatch.delenv("TDX_DOWN_PYTHON", raising=False)
    cands = mod._pytdx_candidate_pythons()
    keys = [os.path.normcase(os.path.abspath(c)) for c in cands]
    assert len(keys) == len(set(keys))
