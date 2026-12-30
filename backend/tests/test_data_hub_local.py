"""data_hub_local 进程内直调单测 — 参数按端点注解归一化 (bool/int), 多余参数丢弃。"""
from __future__ import annotations

import inspect

import pytest

from app.services import data_hub_local


def test_call_converts_bool_and_int_annotations(monkeypatch: pytest.MonkeyPatch):
    """查询串值 → bool/int; 端点不认的参数丢弃, 与 HTTP 侧 query 语义一致。"""
    got: dict = {}

    def ep(date: str | None = None, with_ths: bool = True, n: int = 1):
        got.update(date=date, with_ths=with_ths, n=n)
        return {"data": {}, "error": None, "meta": {}}

    monkeypatch.setattr(data_hub_local, "_load", lambda: {"/x": (ep, inspect.signature(ep))})

    out = data_hub_local.call("/x", {"date": "20261228", "with_ths": "0", "n": "3", "unknown": "x"})
    assert out == {"data": {}, "error": None, "meta": {}}
    assert got == {"date": "20261228", "with_ths": False, "n": 3}

    data_hub_local.call("/x", {"with_ths": "true"})
    assert got["with_ths"] is True
    assert got["n"] == 1  # 缺省沿用端点默认值


def test_call_returns_none_for_unknown_path(monkeypatch: pytest.MonkeyPatch):
    """路由表里没有的路径返回 None, 调用方回退 HTTP 转发。"""
    monkeypatch.setattr(data_hub_local, "_load", lambda: {"/x": (lambda: None, inspect.signature(lambda: None))})
    assert data_hub_local.call("/nope") is None
