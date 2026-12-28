"""交易所规则同步仅使用临时目录和本地报表替身。"""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from tivelo_market_cn.etf_rules import load_etf_rules

from app.etf_rules import HISTORY_FILE, etf_rules
from app.market_time import CN_TZ
from app.services import etf_rule_sync as sync
from app.services import etf_sync

BASE = load_etf_rules()
DAY = BASE.as_of + timedelta(days=4)
NEW = "588999.SH"
GOLD = "518880.SH"


@pytest.fixture
def repo(tmp_path):
    etf_sync.configure(tmp_path, etf_sync.Config(rule_sync=True))
    return SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path), invalidate_enriched_asset=Mock()
    )


def reports(today, *, add=False, remove=False, fault=None):
    def respond(request):
        assert request.headers["user-agent"] == "Tick-Stock-Panel/ETF-Rules"
        params = request.url.params
        if fault == "offline":
            raise httpx.ConnectError("offline")
        if request.url.host == "www.sse.com.cn":
            if fault == "blocked":
                return httpx.Response(403)
            if fault == "invalid_page":
                return httpx.Response(200, html="页面暂不可用")
            assert params["tabActive"] in {"6", "8"}
            return httpx.Response(200, html="基金列表")
        if "sqlId" in params:
            same = "swingTrade" in params
            assert request.headers["referer"] == (
                "https://www.sse.com.cn/assortment/fund/list/?tabActive=" + ("8" if same else "6")
            )
            members = {s for s in BASE.members(same_day=same) if s.endswith(".SH")}
            if add and not same:
                members.add(NEW)
            if remove:
                members.discard(GOLD)
            if fault == "shrunk":
                members = {min(members)}
            rows = [
                {
                    "fundCode": s[:6],
                    "fundType": "00",
                    "subClass": "09",
                    "listingDate": BASE.listing_dates.get(s, DAY - timedelta(days=1)).strftime(
                        "%Y%m%d"
                    ),
                }
                for s in sorted(members)
            ]
            rows.append({"fundCode": "501018", "fundType": "10", "subClass": "15"})
            if fault == "duplicate":
                rows.append(rows[0])
            if fault == "future":
                rows[0]["listingDate"] = "20991231"
            meta = {"pageNo": 1, "pageCount": 1, "total": len(rows) + int(fault == "short")}
            return httpx.Response(200, json={"pageHelp": meta, "result": rows})
        assert "referer" not in request.headers
        same = params["TABKEY"] == "tab3"
        page = int(params["PAGENO"])
        rows = [
            {
                "jjlb": "ETF",
                "sys_key": f"<a href='?code={s[:6]}'>",
                "zdfxz": "20%",
                "ssrq": BASE.listing_dates[s].isoformat(),
            }
            for s in sorted(BASE.members(same_day=same))
            if s.endswith(".SZ")
        ]
        rows.append({"jjlb": "LOF"})
        meta = {
            "tabkey": params["TABKEY"],
            "name": "日内回转交易基金列表" if same else "20%涨跌幅限制基金列表",
            "subname": (BASE.as_of if fault == "stale" else today).isoformat(),
            "pageno": 1 if fault == "page" else page,
            "pagecount": 2,
            "recordcount": len(rows),
        }
        return httpx.Response(
            200, json=[{"metadata": meta, "data": rows[:80] if page == 1 else rows[80:]}]
        )

    return httpx.MockTransport(respond)


def test_auto_add_backdates_only_new_listing_and_observes_removal(repo, tmp_path):
    old = etf_rules(tmp_path)
    history = sync.refresh_etf_rules(repo, today=DAY, transport=reports(DAY, add=True, remove=True))
    assert len(history.changes) == 2
    assert {r.basis for r in history.changes} == {"observed", "listing"}
    updated = etf_rules(tmp_path)
    assert old.fingerprint != updated.fingerprint
    assert old.resolve(GOLD, DAY).sell_lag_sessions == 0
    assert updated.resolve(GOLD, DAY - timedelta(days=1)).sell_lag_sessions == 0
    assert updated.resolve(GOLD, DAY).sell_lag_sessions == 1
    assert updated.resolve(NEW, DAY - timedelta(days=1)).limit_pct == 0.20
    assert updated.resolve(NEW, DAY - timedelta(days=2)).limit_pct == 0.10
    repo.invalidate_enriched_asset.assert_called_once_with("etf")
    assert (
        sync.refresh_etf_rules(repo, today=DAY, transport=reports(DAY, fault="offline")) == history
    )
    tomorrow = DAY + timedelta(days=1)
    sync.refresh_etf_rules(repo, today=tomorrow, transport=reports(tomorrow, add=True))
    assert etf_rules(tmp_path).resolve(GOLD, DAY).sell_lag_sessions == 1
    assert etf_rules(tmp_path).resolve(GOLD, tomorrow).sell_lag_sessions == 0


def test_user_override_kept_separate_and_no_change_skips_invalidation(repo, tmp_path):
    path = tmp_path / "etf_trading_rules.json"
    data = json.dumps([{"symbol": GOLD, "effective_from": DAY.isoformat(), "sell_lag_sessions": 1}])
    path.write_text(data)
    before = etf_rules(tmp_path)
    history = sync.refresh_etf_rules(repo, today=DAY, transport=reports(DAY))
    assert not history.changes
    assert etf_rules(tmp_path).fingerprint == before.fingerprint
    assert etf_rules(tmp_path).resolve(GOLD, DAY).sell_lag_sessions == 1
    assert path.read_text() == data
    repo.invalidate_enriched_asset.assert_not_called()


@pytest.mark.parametrize(
    "fault",
    [
        "short",
        "future",
        "duplicate",
        "stale",
        "page",
        "shrunk",
        "offline",
        "blocked",
        "invalid_page",
    ],
)
def test_partial_invalid_or_failed_update_keeps_last_good_version(repo, tmp_path, fault):
    sync.refresh_etf_rules(repo, today=DAY, transport=reports(DAY, add=True))
    path = tmp_path / HISTORY_FILE
    contents = path.read_bytes()
    before = etf_rules(tmp_path)
    tomorrow = DAY + timedelta(days=1)
    with pytest.raises((ValueError, httpx.HTTPError)):
        sync.refresh_etf_rules(repo, today=tomorrow, transport=reports(tomorrow, fault=fault))
    assert path.read_bytes() == contents
    assert etf_rules(tmp_path) is before


def test_never_overwrites_invalid_local_history(repo, tmp_path):
    path = tmp_path / HISTORY_FILE
    path.write_text("invalid")
    with pytest.raises(ValueError):
        sync.refresh_etf_rules(repo, today=DAY, transport=reports(DAY))
    assert path.read_text() == "invalid"


def test_scheduler_catches_up_and_respects_etf_preferences(repo, monkeypatch):
    from app.jobs import daily_pipeline
    from app.services import preferences

    scheduler = Mock()
    etf_sync.configure(repo.store.data_dir, etf_sync.Config())
    now = datetime(2026, 12, 18, 10, tzinfo=CN_TZ)
    monkeypatch.setattr(daily_pipeline, "cn_now", lambda: now)
    monkeypatch.setattr(daily_pipeline, "AsyncIOScheduler", lambda **kw: scheduler)
    daily_pipeline.start_scheduler(repo, None)
    (job,) = [c for c in scheduler.add_job.call_args_list if c.kwargs["id"] == "etf_rules_sync"]
    assert job.kwargs["next_run_time"] == now + timedelta(seconds=20)
    assert job.kwargs["trigger"].get_next_fire_time(None, now) == now.replace(hour=16, minute=5)
    refresh = Mock(side_effect=httpx.ConnectError("offline"))
    monkeypatch.setattr(sync, "refresh_etf_rules", refresh)
    monkeypatch.setattr(preferences, "get_pipeline_pull_etf", lambda: False)
    monkeypatch.setattr(preferences, "get_realtime_pull_etf", lambda: False)
    job.args[0](repo)
    refresh.assert_not_called()
    monkeypatch.setattr(preferences, "get_realtime_pull_etf", lambda: True)
    job.args[0](repo)
    refresh.assert_not_called()
    etf_sync.configure(repo.store.data_dir, etf_sync.Config(rule_sync=True))
    job.args[0](repo)
    refresh.assert_called_once_with(repo)
    assert etf_sync.status(repo.store.data_dir)["rules"]["as_of"] is None
    refresh.side_effect = None
    refresh.return_value = BASE
    job.args[0](repo)
    assert etf_sync.status(repo.store.data_dir)["rules"]["as_of"] == BASE.as_of.isoformat()


def test_check_permission_before_each_exchange_request(repo, tmp_path):
    def revoke(request):
        assert request.url.host == "www.sse.com.cn"
        etf_sync.configure(tmp_path, etf_sync.Config())
        return httpx.Response(200, html="基金列表")

    with pytest.raises(ValueError, match="联网核对未启用"):
        sync.refresh_etf_rules(repo, today=DAY, transport=httpx.MockTransport(revoke))
    assert not (tmp_path / HISTORY_FILE).exists()


def test_change_during_a_matrix_build_is_seen_only_by_the_next_build(repo, tmp_path, monkeypatch):
    from app.etf_rules import pin_etf_rules

    monkeypatch.setattr("app.config.settings.data_dir", tmp_path)
    with pin_etf_rules():
        first = etf_rules()
        sync.refresh_etf_rules(repo, today=DAY, transport=reports(DAY, add=True))
        assert etf_rules() is first
        assert etf_rules().resolve(NEW, DAY).limit_pct == 0.10
    assert etf_rules().resolve(NEW, DAY).limit_pct == 0.20
