"""策略列方案不改变选股结果、数据源版本或旧客户端的默认列。"""
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import screener, settings
from app.services import preferences

URL = "/api/settings/preferences/screener-column-profiles"
LEGACY = "/api/settings/preferences/screener-result-columns"
PRICE = {"id": "builtin:price", "label": "现价", "visible": True,
         "source": {"type": "builtin", "key": "price"}}
PROFILE = {"id": "p1", "name": "竞价", "columns": [{**PRICE, "displayRule": {"decimals": 3}}]}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(preferences, "_path", lambda: tmp_path / "preferences.json")
    preferences._invalidate_cache()
    app = FastAPI()
    app.include_router(settings.router)
    app.include_router(screener.router)
    app.state.repo = object()
    with TestClient(app) as session:
        yield session
    preferences._invalidate_cache()


def test_old_default_and_shared_profiles_round_trip(client):
    preferences.save({"other": "keep"})
    stamp = preferences.data_source_stamp()
    client.put(LEGACY, json={"columns": [PRICE]}).raise_for_status()
    original = client.get(URL).raise_for_status().json()
    assert original["columns"] == [PRICE]
    assert original["profiles"] == [] and original["bindings"] == {}
    payload = {**original, "profiles": [PROFILE], "bindings": {"a": "p1", "b": "p1"}}
    saved = client.put(URL, json=payload).raise_for_status().json()
    assert saved["revision"] != original["revision"]
    preferences._invalidate_cache()
    assert client.get(URL).json() == {**payload, "revision": saved["revision"]}
    assert preferences.load()["other"] == "keep"
    assert preferences.data_source_stamp() == stamp
    # 旧客户端只改全局默认。过期标签页的提交不可覆盖它或清空绑定。
    client.put(LEGACY, json={"columns": [{**PRICE, "visible": False}]}).raise_for_status()
    assert client.put(URL, json={**original, "revision": saved["revision"]}).status_code == 409
    current = client.get(URL).json()
    assert current["bindings"] == payload["bindings"]
    assert current["profiles"] == [PROFILE]
    assert current["columns"] == client.get(LEGACY).json()["columns"]
    assert not current["columns"][0]["visible"]
    client.put(URL, json={**current, "profiles": [], "bindings": {}}).raise_for_status()
    assert client.get(URL).json()["bindings"] == {}


@pytest.mark.parametrize("invalid", [
    {"bindings": {"daily": "missing"}},
    {"profiles": [PROFILE, {**PROFILE, "name": "另一个"}]},
    {"profiles": [PROFILE, {**PROFILE, "id": "p2", "name": " 竞价 "}]},
    {"profiles": [{**PROFILE, "name": "  "}]},
    {"profiles": [{**PROFILE, "columns": [PRICE, PRICE]}]},
    {"columns": [{"id": "bad"}]},
])
def test_invalid_update_never_replaces_settings(client, invalid):
    original = client.get(URL).raise_for_status().json()
    assert original["columns"] is None
    rejected = client.put(URL, json={**original, "columns": [PRICE], **invalid})
    assert rejected.status_code == 422
    assert client.get(URL).json() == original


def test_two_concurrent_edits_only_apply_one_complete_snapshot(client):
    original = client.get(URL).raise_for_status().json()

    def update(key):
        return client.put(URL, json={
            **original, "columns": [PRICE], "profiles": [{**PROFILE, "id": key}], "bindings": {"s": key},
        }).status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        statuses = list(executor.map(update, ("one", "two")))
    assert sorted(statuses) == [200, 409]
    saved = client.get(URL).json()
    assert saved["bindings"] == {"s": saved["profiles"][0]["id"]}


def test_project_existing_hits_only_for_selected_date(client, monkeypatch):
    calls = []

    def load(repo, ext_columns, as_of):
        calls.append((ext_columns, as_of))
        return {"rank__n": {"A": 3, "C": 4}}

    monkeypatch.setattr(screener, "_load_ext_value_maps", load)
    url = "/api/screener/result-ext"
    payload = {"as_of": "2026-11-06", "symbols": ["A", "B", "A"], "ext_columns": "rank.n@09:25"}
    assert client.post(url, json={**payload, "symbols": []}).json() == {"values": {}}
    assert client.post(url, json=payload).json() == {"values": {"A": {"rank__n": 3}, "B": {"rank__n": None}}}
    assert calls == [("rank.n@09:25", "2026-11-06")]
    assert client.post(url, json={**payload, "as_of": None}).status_code == 422
