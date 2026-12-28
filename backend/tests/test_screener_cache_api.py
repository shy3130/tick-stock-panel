from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import polars as pl

from app.api import screener as screener_api


class _MonitorEngine:
    def __init__(self, results=None):
        self.results = results or {}

    def latest_strategy_results(self):
        return self.results


def _request(tmp_path, monitor_results=None, live=None, live_date=None):
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    if live is not None:
        repo.get_enriched_latest = lambda: (live, live_date)
    state = SimpleNamespace(repo=repo, monitor_engine=_MonitorEngine(monitor_results))
    return SimpleNamespace(app=SimpleNamespace(state=state))


def test_cached_summary_cannot_complete_task_with_snapshot_read_before_publication(monkeypatch, tmp_path):
    state = {"complete": False, "total": 1}

    def task_status(task_id):
        return {"id": task_id, "complete": state["complete"],
                "pending": [] if state["complete"] else ["strategy_a"]}

    def read_cache(_request, _as_of, _scope):
        cached = {"as_of": "2026-07-20", "results": {
            "strategy_a": {"as_of": "2026-07-20", "total": state["total"]},
        }}
        # The writer commits just after this request captures the old cache.
        state.update(complete=True, total=2)
        return cached

    monkeypatch.setattr(screener_api.strategy_run_queue, "MANAGER", SimpleNamespace(
        task_status=task_status, minute_summaries=lambda **_kwargs: [],
    ))
    monkeypatch.setattr(screener_api, "_cached_with_realtime", read_cache)
    monkeypatch.setattr(screener_api.screener_work, "hard_identity", lambda *_args: ())

    first = screener_api.get_cached_summary(_request(tmp_path), task_id="new-task")
    assert first["results"]["strategy_a"]["total"] == 1
    assert first["task"]["complete"] is False
    second = screener_api.get_cached_summary(_request(tmp_path), task_id="new-task")
    assert second["task"]["complete"] is True
    assert second["results"]["strategy_a"]["total"] == 2


def test_cached_summary_omits_rows_and_counts_realtime_expirations(monkeypatch, tmp_path):
    cached = {
        "as_of": "2026-07-20",
        "results": {
            "strategy_a": {
                "as_of": "2026-07-20",
                "total": 2,
                "rows": [{"symbol": "000001.SZ"}, {"symbol": "000002.SZ"}],
            },
        },
        "today_ever_rows": {
            "strategy_a": {
                "000001.SZ": {"symbol": "000001.SZ"},
                "600000.SH": {"symbol": "600000.SH"},
            },
        },
        "updated_at": 1,
    }
    realtime = {
        "strategy_a": {
            "as_of": "2026-07-20",
            "total": 2,
            "rows": [{"symbol": "000002.SZ"}, {"symbol": "300001.SZ"}],
        },
    }
    monkeypatch.setattr(screener_api.strategy_cache, "read_cache", lambda *_args: cached)

    payload = screener_api.get_cached_summary(_request(tmp_path, realtime))

    assert payload["results"] == {
        "strategy_a": {"total": 2, "as_of": "2026-07-20", "computed_at": None}
    }
    assert payload["today_ever_counts"] == {"strategy_a": 4}
    assert "rows" not in payload["results"]["strategy_a"]


def test_group_cache_scope_filters_daily_realtime_and_minute_results(monkeypatch, tmp_path):
    day = date(2026, 7, 20)
    row = {"symbol": "000001.SZ"}
    result = {"as_of": str(day), "rows": [row], "total": 1}
    cached = {
        "as_of": str(day),
        "results": dict.fromkeys(["a", "b"], result),
        "today_ever_rows": {sid: {row["symbol"]: row} for sid in ("a", "b")},
        "today_ever_matched": {sid: [row["symbol"]] for sid in ("a", "b")},
    }
    monkeypatch.setattr(screener_api.strategy_cache, "read_cache", lambda *_: cached)
    monkeypatch.setattr(screener_api.screener_work, "hard_identity", lambda *_: ())
    minutes = {
        "as_of": str(day), "results": {"m1": {"total": 2}, "m2": {"total": 3}},
        "pending": ["p1", "p2"],
    }
    monkeypatch.setattr(
        screener_api.strategy_run_queue.MANAGER, "minute_summaries", lambda **_: [minutes],
    )
    request = _request(tmp_path, {"live": result})
    args = {"as_of": day, "strategy_ids": "a,m1,p1"}
    summary = screener_api.get_cached_summary(request, **args)
    assert set(summary["results"]) == {"a", "m1"}
    assert summary["today_ever_counts"] == {"a": 1}
    assert summary["minute_pending"] == ["p1"]
    full = screener_api.get_cached(request, ext_columns=None, **args)
    for field in ("results", "today_ever_rows", "today_ever_matched"):
        assert set(full[field]) == {"a"}
    detail = screener_api.get_cached_result("a", request, ext_columns=None, **args)
    assert detail["strategy_ids_by_symbol"] == {"000001.SZ": ["a"]}
    assert screener_api.get_cached_result("b", request, ext_columns=None, **args)["result"] is None
    assert screener_api.get_cached_summary(request, strategy_ids="")["results"] == {}
    # 组内查询不修改共享缓存，切回全部后仍能看到其他策略。
    assert set(screener_api.get_cached(request, ext_columns=None)["results"]) == {"a", "b", "live"}
    assert set(cached["today_ever_rows"]) == {"a", "b"}


def test_cached_result_returns_only_requested_rows_with_ext_and_strategy_membership(monkeypatch, tmp_path):
    cached = {
        "as_of": "2026-07-20",
        "results": {
            "strategy_a": {
                "as_of": "2026-07-20",
                "total": 1,
                "rows": [{"symbol": "000001.SZ"}],
            },
            "strategy_b": {
                "as_of": "2026-07-20",
                "total": 2,
                "rows": [{"symbol": "000001.SZ"}, {"symbol": "600000.SH"}],
            },
        },
        "today_ever_rows": {
            "strategy_a": {
                "000001.SZ": {"symbol": "000001.SZ"},
                "000002.SZ": {"symbol": "000002.SZ"},
            },
        },
        "updated_at": 1,
    }
    monkeypatch.setattr(screener_api.strategy_cache, "read_cache", lambda *_args: cached)
    monkeypatch.setattr(
        screener_api,
        "_load_ext_value_maps",
        lambda *_args, **_kwargs: {"concept.concept": {"000001.SZ": "银行", "000002.SZ": "科技"}},
    )

    payload = screener_api.get_cached_result(
        "strategy_a",
        _request(tmp_path),
        ext_columns="concept.concept",
    )

    assert payload["result"]["strategy"] == "strategy_a"
    assert payload["result"]["rows"] == [{"symbol": "000001.SZ", "concept.concept": "银行"}]
    assert payload["today_ever_rows"]["000002.SZ"]["concept.concept"] == "科技"
    assert payload["strategy_ids_by_symbol"] == {"000001.SZ": ["strategy_a", "strategy_b"]}


# ---------------------------------------------------------------------------
# 列表价格与实时行情对齐: 缓存只记录策略计算时刻的价格
# ---------------------------------------------------------------------------

def _live_frame() -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": ["002543.SZ", "600000.SH"],
        "date": ["2026-10-20", "2026-10-20"],
        "open": [7.8, 10.0],
        "high": [8.44, 10.5],
        "low": [7.77, 9.9],
        "close": [8.39, 10.2],
        "prev_close": [8.03, 10.0],
        "volume": [449688.0, 1000.0],
        "amount": [3.63e8, 1.0e7],
        "change_pct": [0.04483, 0.02],
        "change_amount": [0.36, 0.2],
        "turnover_rate": [6.8, 1.0],
        "raw_close": [8.39, 10.2],
        "raw_high": [8.44, 10.5],
        "raw_low": [7.77, 9.9],
        "quote_ts": [1792479600000, 1792479600000],
    })


def _cached_row() -> dict:
    return {
        "symbol": "002543.SZ",
        "name": "万和电气",
        "date": "2026-10-20",
        "close": 8.23,
        "prev_close": 8.03,
        "change_pct": 0.0249,
        "change_amount": 0.20,
        "amount": 1.84e8,
        "score": 50.0,
        "ma20": 7.5,
        "vol_ratio_5d": 1.32,
    }


def _cached_payload(rows=None, as_of="2026-10-20") -> dict:
    return {
        "as_of": as_of,
        "results": {
            "everbloom_qibao": {
                "as_of": as_of,
                "total": 1,
                "rows": rows if rows is not None else [_cached_row()],
            },
        },
        "today_ever_rows": {
            "everbloom_qibao": {"002543.SZ": dict(_cached_row())},
        },
        "updated_at": 1,
    }


def test_selected_date_keeps_cached_members_and_prices_under_newer_monitor_result(monkeypatch, tmp_path):
    sid = "everbloom_qibao"
    day = date(2026, 10, 19)
    old = {"symbol": "002543.SZ", "date": str(day), "close": 7.9}
    cached = _cached_payload([old], as_of=str(day))
    cached["today_ever_rows"] = {sid: {
        old["symbol"]: old,
        "600000.SH": {"symbol": "600000.SH", "date": "2026-10-16"},
    }}
    monkeypatch.setattr(screener_api.strategy_cache, "read_cache", lambda *_: cached)
    realtime = {sid: {"as_of": "2026-10-20", "total": 2, "rows": [{"symbol": "600000.SH"}]}}
    request = _request(tmp_path, realtime, _live_frame(), "2026-10-20")

    summary = screener_api.get_cached_summary(request, as_of=day)
    assert summary["results"][sid]["total"] == 1
    assert summary["today_ever_counts"][sid] == 1
    assert screener_api.get_cached(request, ext_columns=None, as_of=day)["results"][sid]["rows"] == [old]
    selected = screener_api.get_cached_result(sid, request, ext_columns=None, as_of=day)
    assert selected["result"]["rows"] == [old]
    assert selected["today_ever_rows"] == {old["symbol"]: old}
    assert selected["strategy_ids_by_symbol"] == {old["symbol"]: [sid]}
    absent = screener_api.get_cached_result(sid, request, ext_columns=None, as_of=date(2026, 10, 16))
    assert absent["result"] is None and absent["today_ever_rows"] is None


def test_cached_rows_take_live_quote_fields_but_keep_indicator_values(monkeypatch, tmp_path):
    """列表的 close/change_pct 用实时值; 指标列仍是策略计算时点值。

    实测现场: 13:27 扫描时涨幅 2.49%, 收盘 4.48%, 详情弹窗读实时行情,
    同一只票在两处显示不同涨幅。
    """
    monkeypatch.setattr(
        screener_api.strategy_cache, "read_cache", lambda *_a: _cached_payload()
    )

    payload = screener_api.get_cached(
        _request(tmp_path, live=_live_frame(), live_date="2026-10-20"),
        ext_columns=None,
        as_of=date(2026, 10, 20),
    )

    row = payload["results"]["everbloom_qibao"]["rows"][0]
    assert row["close"] == 8.39
    assert row["change_pct"] == 0.04483
    assert row["change_amount"] == 0.36
    assert row["amount"] == 3.63e8
    # 指标/评分不覆盖: 它们属于「计算时点」的策略结果
    assert row["score"] == 50.0
    assert row["ma20"] == 7.5
    assert row["vol_ratio_5d"] == 1.32

    ever = payload["today_ever_rows"]["everbloom_qibao"]["002543.SZ"]
    assert ever["close"] == 8.39
    assert ever["score"] == 50.0


def test_cached_rows_keep_historical_prices_for_other_dates(monkeypatch, tmp_path):
    """历史日期的结果不能被今天的实时价覆盖 (回看昨日/上周必须显示当时价格)。"""
    monkeypatch.setattr(
        screener_api.strategy_cache,
        "read_cache",
        lambda *_a: _cached_payload(as_of="2026-10-17"),
    )

    payload = screener_api.get_cached(
        _request(tmp_path, live=_live_frame(), live_date="2026-10-20"),
        ext_columns=None,
    )

    row = payload["results"]["everbloom_qibao"]["rows"][0]
    assert row["close"] == 8.23
    assert row["change_pct"] == 0.0249


def test_cached_rows_unchanged_when_live_cache_is_empty(monkeypatch, tmp_path):
    """实时缓存为空 (启动预热中) 时保持原样, 不能伪造价格。"""
    monkeypatch.setattr(
        screener_api.strategy_cache, "read_cache", lambda *_a: _cached_payload()
    )

    payload = screener_api.get_cached(
        _request(tmp_path, live=pl.DataFrame(), live_date=None),
        ext_columns=None,
    )

    assert payload["results"]["everbloom_qibao"]["rows"][0]["close"] == 8.23


def test_cached_result_overlays_live_quotes(monkeypatch, tmp_path):
    """/cached-result (详情接口) 与列表使用同一套实时覆盖。"""
    monkeypatch.setattr(
        screener_api.strategy_cache, "read_cache", lambda *_a: _cached_payload()
    )
    monkeypatch.setattr(screener_api, "_load_ext_value_maps", lambda *_a, **_k: {})

    payload = screener_api.get_cached_result(
        "everbloom_qibao",
        _request(tmp_path, live=_live_frame(), live_date="2026-10-20"),
        ext_columns=None,
    )

    row = payload["result"]["rows"][0]
    assert row["close"] == 8.39
    assert row["change_pct"] == 0.04483
    assert row["score"] == 50.0
    assert payload["today_ever_rows"]["002543.SZ"]["close"] == 8.39


def test_daily_candle_events_follow_the_live_quote_without_changing_strategy_signals(monkeypatch, tmp_path):
    data = _cached_payload([{**_cached_row(), "signal_limit_up": True}])
    monkeypatch.setattr(screener_api.strategy_cache, "read_cache", lambda *_: data)
    live = _live_frame().with_columns(pl.lit(False).alias("signal_limit_up"), pl.lit(True).alias("signal_broken_limit_up"))
    req = _request(tmp_path, live=live, live_date="2026-10-20")
    assert "candle_events" not in screener_api.get_cached(req, None)["results"]["everbloom_qibao"]["rows"][0]
    full = screener_api.get_cached(req, None, include_events=True)
    single = screener_api.get_cached_result("everbloom_qibao", req, None, include_events=True)
    for row in (full["results"]["everbloom_qibao"]["rows"][0], single["result"]["rows"][0]):
        assert row["signal_limit_up"] is True
        assert row["candle_events"]["signal_limit_up"] is False
        assert row["candle_events"]["signal_broken_limit_up"] is True
        assert row["candle_events"]["date"] == "2026-10-20"

    older = live.with_columns(pl.lit("2026-10-19").alias("date"))
    stale = screener_api.get_cached(_request(tmp_path, live=older, live_date="2026-10-20"), None, include_events=True)
    assert stale["results"]["everbloom_qibao"]["rows"][0]["candle_events"] is None
