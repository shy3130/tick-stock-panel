from __future__ import annotations

import types
from datetime import date
from typing import ClassVar

import pytest

from app.api import screener as screener_api
from app.services.screener import ScreenerResult


class _CapturingScreenerService:
    calls: ClassVar[list[dict]] = []

    def __init__(self, repo, asset_type="stock"):
        self.repo = repo
        self.asset_type = asset_type

    def latest_date(self):
        return date(2026, 7, 15)

    def build_strategy_context(
        self,
        engine,
        as_of,
        strategy_ids,
        *,
        timeframe="1d",
        params_map=None,
        overrides_map=None,
    ):
        self.calls.append({
            "kind": "context",
            "strategy_ids": strategy_ids,
            "timeframe": timeframe,
            "params_map": params_map,
            "overrides_map": overrides_map,
        })
        return types.SimpleNamespace(as_of=as_of)


class _CapturingStrategyEngine:
    calls: ClassVar[list[dict]] = []

    def has(self, strategy_id):
        return strategy_id == "builtin_strategy"

    def get(self, strategy_id):
        if not self.has(strategy_id):
            raise ValueError(f"unknown strategy: {strategy_id}")
        return types.SimpleNamespace(meta={"id": strategy_id})

    def run(self, strategy_id, context, *, pool=None, params=None, overrides=None):
        self.calls.append({
            "kind": "run",
            "strategy_id": strategy_id,
            "pool": pool,
            "params": params,
            "overrides": overrides,
        })
        return ScreenerResult(as_of=context.as_of, strategy=strategy_id)

    def run_all(self, context, *, params_map=None, overrides_map=None, strategy_ids=None, parallel=True):
        self.calls.append({
            "kind": "run_all",
            "params_map": params_map,
            "overrides_map": overrides_map,
            "strategy_ids": strategy_ids,
        })
        return {
            strategy_id: ScreenerResult(as_of=context.as_of, strategy=strategy_id)
            for strategy_id in strategy_ids or []
        }


def _api_request(tmp_path, engine):
    repo = types.SimpleNamespace(store=types.SimpleNamespace(data_dir=tmp_path))
    state = types.SimpleNamespace(repo=repo, strategy_engine=engine)
    return types.SimpleNamespace(app=types.SimpleNamespace(state=state))


def _install_api_fakes(monkeypatch):
    _CapturingScreenerService.calls = []
    _CapturingStrategyEngine.calls = []
    monkeypatch.setattr(screener_api, "ScreenerService", _CapturingScreenerService)
    monkeypatch.setattr(screener_api, "_load_ext_value_maps", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(screener_api, "_update_cache_strategy", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(screener_api.strategy_cache, "write_cache", lambda *_args, **_kwargs: None)


def test_single_run_passes_saved_params_to_strategy_engine(monkeypatch, tmp_path):
    engine = _CapturingStrategyEngine()
    request = _api_request(tmp_path, engine)
    _install_api_fakes(monkeypatch)
    saved = {"params": {"threshold": 3.0, "enabled": False}}
    screener_api.strategy_config.save_override(tmp_path, "builtin_strategy", saved)

    screener_api.run_preset(
        screener_api.PresetRequest(
            strategy_id="builtin_strategy",
            as_of=date(2026, 7, 15),
        ),
        request,
    )

    context_call = _CapturingScreenerService.calls[0]
    run_call = _CapturingStrategyEngine.calls[0]
    assert context_call["params_map"] == {"builtin_strategy": saved["params"]}
    assert context_call["overrides_map"] == {"builtin_strategy": saved}
    assert run_call["params"] == saved["params"]
    assert run_call["overrides"] == saved


@pytest.mark.parametrize("timeframe", ["1d", "1m"])
@pytest.mark.parametrize("asset_type", ["stock", "etf"])
def test_single_run_accepts_legacy_null_filter_without_reporting_changed_params(monkeypatch, tmp_path, timeframe, asset_type):
    engine = _CapturingStrategyEngine()
    request = _api_request(tmp_path, engine)
    _install_api_fakes(monkeypatch)
    saved = {"params": {"threshold": 3.0, "enabled": False},
             "basic_filter": {"amount_min": None, "price_min": 0, "enabled": False}}
    screener_api.strategy_config.save_override(tmp_path, "builtin_strategy", saved)
    path = tmp_path / "user_data" / "strategy_overrides" / "builtin_strategy.json"
    before = path.read_bytes()

    payload = screener_api.run_preset(screener_api.PresetRequest(
        strategy_id="builtin_strategy", as_of=date(2026, 7, 15),
        asset_type=asset_type, timeframe=timeframe, ensure=True,
    ), request)

    assert payload["strategy"] == "builtin_strategy"
    run_call = next(call for call in engine.calls if call["kind"] == "run")
    assert run_call["params"] == saved["params"]
    assert run_call["overrides"]["basic_filter"] == {"price_min": 0, "enabled": False}
    assert path.read_bytes() == before


def test_batch_run_passes_saved_params_to_strategy_engine(monkeypatch, tmp_path):
    engine = _CapturingStrategyEngine()
    request = _api_request(tmp_path, engine)
    _install_api_fakes(monkeypatch)
    saved = {"params": {"threshold": 3.0, "enabled": False}}
    monkeypatch.setattr(
        screener_api.strategy_config,
        "list_overrides",
        lambda *_args: {"builtin_strategy": saved},
    )

    screener_api.run_all(
        request,
        body={"as_of": "2026-07-15", "strategy_ids": ["builtin_strategy"]},
    )

    context_call = _CapturingScreenerService.calls[0]
    run_all_call = _CapturingStrategyEngine.calls[0]
    expected_params = {"builtin_strategy": saved["params"]}
    expected_overrides = {"builtin_strategy": saved}
    assert context_call["params_map"] == expected_params
    assert context_call["overrides_map"] == expected_overrides
    assert run_all_call["params_map"] == expected_params
    assert run_all_call["overrides_map"] == expected_overrides


def test_batch_summary_response_still_writes_full_cache(monkeypatch, tmp_path):
    engine = _CapturingStrategyEngine()
    request = _api_request(tmp_path, engine)
    _install_api_fakes(monkeypatch)
    written = []
    monkeypatch.setattr(screener_api.strategy_config, "list_overrides", lambda *_args: {})
    monkeypatch.setattr(screener_api.strategy_cache, "write_cache", lambda *args, **kwargs: written.append(args))

    payload = screener_api.run_all(
        request,
        body={
            "as_of": "2026-07-15",
            "strategy_ids": ["builtin_strategy"],
            "summary_only": True,
        },
    )

    assert payload["as_of"] == "2026-07-15"
    assert payload["results"]["builtin_strategy"]["total"] == 0
    assert payload["results"]["builtin_strategy"]["as_of"] == "2026-07-15"
    # 渐进式路径: 全部算完 → complete 且无 pending
    assert payload["pending"] == []
    assert payload["complete"] is True
    assert payload["error"] is None
    # 渐进式增量写 + 收尾全量写都带 rows, 缓存口径不变
    assert written[0][2]["builtin_strategy"]["rows"] == []
    assert written[-1][2]["builtin_strategy"]["rows"] == []


@pytest.mark.parametrize("mode", ["single", "summary", "full"])
def test_etf_strategy_does_not_replace_stock_cache(monkeypatch, tmp_path, mode):
    request = _api_request(tmp_path, _CapturingStrategyEngine())
    _install_api_fakes(monkeypatch)
    writes = []
    monkeypatch.setattr(screener_api, "_update_cache_strategy", lambda *args, **kw: writes.append(args))
    monkeypatch.setattr(screener_api.strategy_cache, "write_cache", lambda *args, **kw: writes.append(args))
    if mode == "single":
        payload = screener_api.run_preset(
            screener_api.PresetRequest(strategy_id="builtin_strategy", asset_type="etf"), request,
        )
        assert payload["strategy"] == "builtin_strategy"
    else:
        payload = screener_api.run_all(request, body={
            "asset_type": "etf", "strategy_ids": ["builtin_strategy"], "summary_only": mode == "summary",
        })
        assert "builtin_strategy" in payload["results"]
    assert writes == []
