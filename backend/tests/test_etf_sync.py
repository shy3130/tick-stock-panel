"""ETF 五档与分红同步，严格隔离用户目录。"""

from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.data import router
from app.backtest.etf_actions import load_actions, settled_units
from app.backtest.etf_orders import read_depth
from app.data_providers import etf_books
from app.market_time import CN_TZ
from app.services import etf_depth as depth
from app.services import etf_distributions as dist
from app.services import etf_sync as sync

S = "518880.SH"
DAY = date(2025, 3, 10)
STAMP = datetime(2025, 3, 10, 10, 14, 42)
NOW = STAMP.replace(tzinfo=CN_TZ) + timedelta(seconds=2)


def book(stamp=STAMP, symbol=S):
    return etf_books._flat(symbol, stamp, [[7.500, 5], [7.501, 2]], [[7.499, 3], [7.498, 1]])


def repo(root):
    return SimpleNamespace(store=SimpleNamespace(data_dir=root))


@pytest.fixture
def client(tmp_path):
    app = FastAPI()
    app.state.repo = repo(tmp_path)
    app.include_router(router)
    with TestClient(app) as session:
        yield session


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    monkeypatch.delenv("TSP_ETF_AUTHORIZED_SOURCES", raising=False)
    monkeypatch.setattr(sync, "cn_now", lambda: NOW)
    monkeypatch.setattr(sync, "cn_today", lambda: DAY)
    monkeypatch.setattr(sync, "sleep_between_batches", lambda *args: None)
    monkeypatch.setattr(
        sync.watchlist, "list_symbols", lambda: [dict(symbol=S), dict(symbol="000001.SZ")]
    )
    monkeypatch.setattr(sync.trading_day, "cached_verdict", lambda t: True)


def test_default_disabled_and_settings_validation(tmp_path, client):
    sync.scheduled_live(repo(tmp_path))
    sync.scheduled_daily(repo(tmp_path))
    assert not list(tmp_path.iterdir())
    url = "/api/data/etf-sync"
    assert not client.get(url).json()["config"]["live"]
    for data in (dict(symbols=["600000"]), dict(auto_days=31), dict(live_source="illegal")):
        assert client.put(url, json=data).status_code == 422
    result = client.put(url, json=dict(live=True, symbols=["518880", "518880.sh", "159920"])).json()
    assert result["config"]["symbols"] == ["159920.SZ", S]
    assert (
        client.post(
            url + "/run", json=dict(task="history", start="2025-03-10", end="2025-03-01")
        ).status_code
        == 422
    )


def test_live_watchlist_no_lookahead_or_stale_timestamp(tmp_path, monkeypatch):
    monkeypatch.setenv("TSP_ETF_AUTHORIZED_SOURCES", "tencent,eastmoney")
    sync.configure(tmp_path, sync.Config(allow_network=True, live=True, live_source="tencent"))
    calls = []

    def fetch(source, symbols, approved_provider):
        calls.append((source, symbols))
        return [book()]

    monkeypatch.setattr(etf_books, "live_books", fetch)
    sync.scheduled_live(repo(tmp_path))
    sync.scheduled_live(repo(tmp_path))
    assert calls == [("tencent", [S])] * 2
    assert sync.status(tmp_path)["results"]["live"]["added"] == 0
    assert list(read_depth(tmp_path, DAY, [S], None)) == [(S, "10:15")]
    monkeypatch.setattr(etf_books, "live_books", lambda *args: [book(STAMP - timedelta(minutes=1))])
    with pytest.raises(ValueError, match="时间过期"):
        sync.sync(tmp_path, sync.RequestSync(task="live"))
    assert not sync.status(tmp_path)["running"]
    assert depth.coverage(tmp_path, DAY, [S]) == {S: 1}
    monkeypatch.setattr(sync, "cn_now", lambda: NOW.replace(hour=12))
    sync.scheduled_live(repo(tmp_path))
    assert len(calls) == 2


def test_tencent_and_current_route_use_original_clock(monkeypatch):
    monkeypatch.setenv("TSP_ETF_AUTHORIZED_SOURCES", "tencent,eastmoney")
    fields = [""] * 31
    fields[2] = S[:6]
    fields[30] = "20250310101442"
    fields[9:13] = ["7.499", "3", "7.498", "1"]
    fields[19:23] = ["7.500", "5", "7.501", "2"]
    data = ('v_sh518880="' + "~".join(fields) + '~";').encode()
    monkeypatch.setattr(
        etf_books.httpx,
        "get",
        lambda *a, **k: SimpleNamespace(content=data, raise_for_status=lambda: None),
    )
    assert etf_books.live_books("tencent", [S]) == [book()]
    d = dict(
        ask_prices=[7.5, 7.501], ask_volumes=[5, 2], bid_prices=[7.499, 7.498], bid_volumes=[3, 1]
    )
    monkeypatch.setattr(
        etf_books, "_route", lambda _: SimpleNamespace(get_depth_batch=lambda _: {S: d})
    )
    with pytest.raises(ValueError, match="行情时间"):
        etf_books.live_books("route", [S])
    d["timestamp"] = int(STAMP.replace(tzinfo=CN_TZ).timestamp() * 1000)
    assert etf_books.live_books("route", [S]) == [book()]


def test_import_history_dedup_and_manual_priority(tmp_path, client):
    path = depth.path_for(tmp_path, DAY, False)
    path.parent.mkdir(parents=True)
    pl.DataFrame([book(STAMP - timedelta(seconds=20))]).write_parquet(path)
    original = path.read_bytes()

    def upload(rows):
        return client.post(
            "/api/data/etf-sync/import",
            files={"file": ("x.csv", pl.DataFrame(rows).write_csv().encode(), "text/csv")},
        )

    assert upload([dict(symbol=S, datetime=STAMP, close=1)]).status_code == 400
    assert upload([book(), {**book(), "bid_volume1": 10}]).status_code == 400
    assert (
        upload(
            [
                book(),
                book(STAMP + timedelta(minutes=1)),
                book(STAMP + timedelta(minutes=1, seconds=5)),
            ]
        ).json()["added"]
        == 2
    )
    assert upload([book()]).json()["added"] == 0
    snapshot = read_depth(tmp_path, DAY, [S], None)
    assert snapshot[S, "10:15"][0] == STAMP - timedelta(seconds=20)
    assert snapshot[S, "10:16"][0] == STAMP + timedelta(minutes=1, seconds=5)
    assert path.read_bytes() == original
    assert not (tmp_path / "depth5").exists()


def test_offline_historical_gaps_and_retry(tmp_path, monkeypatch):
    sync.configure(tmp_path, sync.Config(symbols=[S], history_source="archive", auto_days=1))
    path = tmp_path / "etf_depth5_inbox" / f"{DAY}.parquet"
    path.parent.mkdir()
    pl.DataFrame([book(), book(STAMP - timedelta(minutes=1))]).write_parquet(path)
    monkeypatch.setattr(sync, "cn_now", lambda: NOW.replace(hour=16, minute=10))
    sync.scheduled_daily(repo(tmp_path))
    report = sync.status(tmp_path)["results"]["history"]
    assert (
        report["added"] == 2
        and report["missing_slots"] == len(depth.SLOTS) - 2
        and not report["ok"]
    )
    assert S in report["warnings"][0] and str(DAY) in report["warnings"][0]
    pl.DataFrame([book(STAMP - timedelta(minutes=2))]).write_parquet(path)
    sync.scheduled_daily(repo(tmp_path))
    assert depth.coverage(tmp_path, DAY, [S]) == {S: 3}
    assert sync.status(tmp_path)["results"]["history"]["added"] == 1


def test_short_manual_run_does_not_skip_automatic_range_or_new_symbols(tmp_path, monkeypatch):
    calls = []

    def history(symbol, day):
        calls.append((symbol, day))
        start = datetime.combine(day, datetime.min.time())
        return [book(start + timedelta(minutes=minute), symbol) for minute in depth.SLOTS]

    monkeypatch.setattr(etf_books, "history_source", lambda source, approved_provider: history)
    monkeypatch.setattr(sync, "cn_now", lambda: NOW.replace(hour=16, minute=30))
    sync.configure(tmp_path, sync.Config(allow_network=True, symbols=[S], auto_days=2))
    assert sync.sync(tmp_path, sync.RequestSync(task="history", start=DAY, end=DAY))["ok"]
    prior = DAY - timedelta(days=3)
    sync.scheduled_daily(repo(tmp_path))
    assert calls == [(S, DAY), (S, prior)]
    assert sync.status(tmp_path)["results"]["history"]["days"] == 2
    other = "510300.SH"
    sync.configure(tmp_path, sync.Config(allow_network=True, symbols=[other], auto_days=2))
    sync.scheduled_daily(repo(tmp_path))
    sync.scheduled_daily(repo(tmp_path))
    assert calls == [(S, DAY), (S, prior), (other, prior), (other, DAY)]


def test_history_plugin_checks_all_dates_and_symbols(tmp_path, monkeypatch):
    sync.configure(tmp_path, sync.Config(allow_network=True))
    monkeypatch.setattr(
        etf_books, "_route", lambda _: SimpleNamespace(get_etf_depth_history=lambda s, d: [book()])
    )
    req = sync.RequestSync(task="history", start=DAY, end=DAY)
    assert sync.sync(tmp_path, req)["added"] == 1
    monkeypatch.setattr(
        etf_books,
        "_route",
        lambda _: SimpleNamespace(get_etf_depth_history=lambda s, d: [book(symbol="510300.SH")]),
    )
    report = sync.sync(tmp_path, req)
    assert not report["ok"] and report["added"] == 0 and "标的" in report["warnings"][0]
    monkeypatch.setattr(etf_books, "_route", lambda _: object())
    with pytest.raises(ValueError, match="只提供快照"):
        sync.sync(tmp_path, req)
    assert not sync.status(tmp_path)["running"]


def test_zhun_volume_is_converted_to_lots(monkeypatch):
    monkeypatch.delenv("ZHUNDATA_API_KEY", raising=False)
    with pytest.raises(ValueError, match="ZHUNDATA_API_KEY"):
        etf_books.history_source("zhundata")
    row = dict(date=str(DAY), time="20250310101442", code=S[:6])
    sample = book()
    for i in range(1, 6):
        for side in ("bid", "ask"):
            row[f"{side[0]}{i}_p"] = sample[side + str(i)]
            row[f"{side[0]}{i}_v"] = sample[f"{side}_volume{i}"] * 100
    payload = {"code": "00000", "data": {"keys": list(row), "data": [list(row.values())]}}
    assert etf_books._zhun_rows(payload, S, DAY) == [sample]
    with pytest.raises(ValueError, match="代码或日期"):
        etf_books._zhun_rows(payload, S, DAY + timedelta(days=1))


def test_announcement_priority_and_missing_history_preserves_prior(tmp_path, monkeypatch):
    monkeypatch.setenv("TSP_ETF_AUTHORIZED_SOURCES", "tencent,eastmoney")
    s = "510100.SH"
    rec = date(2025, 3, 7)
    monkeypatch.setattr(
        dist, "fund_history", lambda symbol: [dict(record_date=rec, quantity_ratio="0.4972")]
    )
    sync.configure(
        tmp_path,
        sync.Config(allow_network=True, actions_source="eastmoney", symbols=[s], actions=True),
    )
    sync.scheduled_daily(repo(tmp_path))
    (stored,) = dist.cached_history(tmp_path, s)
    assert stored["quantity_ratio"] == "0.49719902" and stored["fraction_policy"] == "ceil"
    assert settled_units(43200, Decimal(stored["quantity_ratio"]), "ceil") == 21479
    monkeypatch.setattr(dist, "fund_history", lambda symbol: [])
    with pytest.raises(ValueError, match="缺失历史记录"):
        sync.sync(tmp_path, sync.RequestSync(task="actions"))
    assert dist.cached_history(tmp_path, s) == [stored]
    events, _ = load_actions(
        tmp_path,
        [rec, DAY],
        [s],
        {(rec, s): (1, 1, 1.33, s), (DAY, s): (2.675, 0.49719902, 2.66, s)},
        public=False,
        explicit=True,
        evidence=None,
        cancel_event=None,
    )
    assert events[DAY][s][1] == "local.etf_actions_auto"
    with pytest.raises(ValueError, match="不符"):
        dist.verified_event(s, dict(record_date=rec, quantity_ratio=".4888"))


def test_on_exchange_dates_and_uncertain_records():
    row = dict(
        record_date=date(2026, 1, 20),
        ex_date=date(2026, 1, 20),
        payment_date=date(2026, 1, 21),
        dividend="0.075",
    )
    cash = dist.verified_event("510310.SH", row)
    assert cash["record_date"] == date(2026, 1, 19) and cash["payment_date"] == date(2026, 1, 23)
    assert dist.verified_event("510300.SH", row)["unconfirmed"]
    assert dist.verified_event("510300.SH", dict(record_date=DAY, quantity_ratio="0.4972"))[
        "unconfirmed"
    ]


def test_old_split_uses_its_own_notice():
    row = dist.verified_event(
        "510210.SH", {"record_date": date(2011, 3, 11), "quantity_ratio": "0.3422"}
    )
    assert row["quantity_ratio"] == "0.34223209" and row["fraction_policy"] == "half_up"
    assert settled_units(1000, Decimal(row["quantity_ratio"]), row["fraction_policy"]) == 342


def test_same_symbol_uses_different_fraction_rules_over_time():
    symbol = "510580.SH"
    initial = dist.verified_event(
        symbol, dict(record_date=date(2015, 9, 9), quantity_ratio="0.1541", unconfirmed=True)
    )
    merged = dist.verified_event(
        symbol, dict(record_date=date(2024, 8, 30), quantity_ratio="0.2480")
    )
    assert "unconfirmed" not in initial
    assert initial["quantity_ratio"] == "0.15409267" and initial["fraction_policy"] == "floor"
    assert merged["quantity_ratio"] == "0.24798687" and merged["fraction_policy"] == "ceil"
    assert settled_units(200, Decimal(initial["quantity_ratio"]), initial["fraction_policy"]) == 30
    assert settled_units(300, Decimal(merged["quantity_ratio"]), merged["fraction_policy"]) == 75


def test_unconfirmed_cash_never_blocks_verified_history(tmp_path, monkeypatch):
    monkeypatch.setenv("TSP_ETF_AUTHORIZED_SOURCES", "tencent,eastmoney")
    sync.configure(tmp_path, sync.Config(allow_network=True, actions_source="eastmoney"))
    good = dict(record_date=date(2025, 3, 7), ex_date=DAY, payment_date=DAY, dividend="0.1")
    previous = date(2024, 12, 20)
    bad = dict(record_date=previous, ex_date=previous, payment_date=previous, dividend="0.1")
    monkeypatch.setattr(dist, "fund_history", lambda s: [good, bad])
    assert dist.sync_history(tmp_path, S, DAY) == (2, 1)
    assert dist.cached_history(tmp_path, S)[0] == good
    assert dist.cached_history(tmp_path, S)[1]["unconfirmed"]


def test_incomplete_depth_must_not_be_filled_with_close_prices(tmp_path, monkeypatch):
    sync.configure(tmp_path, sync.Config(allow_network=True))
    monkeypatch.setattr(
        etf_books, "history_source", lambda source, approved_provider: lambda s, day: []
    )
    req = sync.RequestSync(task="history", start=DAY, end=DAY)
    with pytest.raises(ValueError, match="没有获取"):
        sync.sync(tmp_path, req)
    assert not depth.path_for(tmp_path, DAY, True).exists()
    assert sync.status(tmp_path)["results"]["history"]["missing_slots"] == len(depth.SLOTS)


def test_scheduled_open_uses_post_auction_clock_and_counts_once(tmp_path, monkeypatch):
    monkeypatch.setenv("TSP_ETF_AUTHORIZED_SOURCES", "tencent,eastmoney")
    sync.configure(tmp_path, sync.Config(allow_network=True, live=True, live_source="tencent"))
    calls = []

    def fetch(source, symbols, approved_provider):
        now = sync.cn_now().replace(tzinfo=None)
        calls.append(now.minute)
        return [book(now)]

    monkeypatch.setattr(etf_books, "live_books", fetch)
    for minute in (24, 25, 26):
        now = NOW.replace(hour=9, minute=minute, second=25)
        monkeypatch.setattr(sync, "cn_now", lambda now=now: now)
        sync.scheduled_live(repo(tmp_path))
    assert calls == [25, 26]
    assert list(read_depth(tmp_path, DAY, [S], None)) == [(S, "09:26"), (S, "09:27")]
    assert depth.coverage(tmp_path, DAY, [S])[S] == 1
    assert depth.normalize([book(STAMP.replace(hour=9, minute=24))])[1] == 1


def test_pre_auction_quote_in_old_partition_does_not_block_real_open(tmp_path):
    stamp = STAMP.replace(hour=9, minute=25, second=0)
    groups, _ = depth.normalize([book(stamp)])
    assert depth.publish(tmp_path, groups, "archive") == 1
    path = depth.path_for(tmp_path, DAY, True)
    old = pl.read_parquet(path).with_columns(
        pl.lit(stamp - timedelta(seconds=35)).alias("datetime")
    )
    old.write_parquet(path)
    assert not depth.coverage(tmp_path, DAY, [S])[S]
    assert depth.publish(tmp_path, groups, "archive") == 1
    assert depth.publish(tmp_path, groups, "archive") == 0
    assert pl.read_parquet(path).height == 2
    assert list(read_depth(tmp_path, DAY, [S], None)) == [(S, "09:25")]


def test_invalid_manual_quote_cannot_hide_real_book_or_count_as_coverage(tmp_path):
    path = depth.path_for(tmp_path, DAY, False)
    path.parent.mkdir(parents=True)
    pl.DataFrame([dict(symbol=S, datetime=STAMP)]).write_parquet(path)
    original = path.read_bytes()
    assert depth.coverage(tmp_path, DAY, [S])[S] == 0
    depth.publish(tmp_path, depth.normalize([book()])[0], "archive")
    assert depth.coverage(tmp_path, DAY, [S])[S] == 1
    assert read_depth(tmp_path, DAY, [S], None)[S, "10:15"][1]["bid1"] == 7.499
    assert path.read_bytes() == original


def test_historical_closures_not_requested_or_counted(tmp_path, monkeypatch):
    sync.configure(tmp_path, sync.Config(allow_network=True))
    asked = []
    monkeypatch.setattr(
        etf_books,
        "history_source",
        lambda source, approved_provider: lambda s, d: asked.append(d) or [],
    )
    with pytest.raises(ValueError, match="没有获取"):
        sync.sync(
            tmp_path,
            sync.RequestSync(task="history", start=date(2023, 9, 29), end=date(2023, 10, 9)),
        )
    assert asked == [date(2023, 10, 9)]
    assert sync.status(tmp_path)["results"]["history"]["missing_slots"] == len(depth.SLOTS)
    assert not list(sync.trading_dates(date(2020, 1, 24), date(2020, 2, 2)))
    with pytest.raises(ValueError, match="交易日历"):
        list(sync.trading_dates(date(2004, 1, 1), date(2004, 1, 4)))


def test_missing_split_uses_announcement_even_for_empty_store(tmp_path, monkeypatch):
    monkeypatch.setenv("TSP_ETF_AUTHORIZED_SOURCES", "tencent,eastmoney")
    s = "512760.SH"
    d, e = date(2026, 3, 26), date(2026, 3, 27)
    monkeypatch.setattr(sync, "cn_today", lambda: e)
    monkeypatch.setattr(dist, "fund_history", lambda _: [])
    sync.configure(
        tmp_path, sync.Config(allow_network=True, actions_source="eastmoney", symbols=[s])
    )
    for _ in range(2):
        report = sync.sync(tmp_path, sync.RequestSync(task="actions"))
        assert report["events"] == 2 and "公告补齐" in report["warnings"][0]
    for public in (False, True):
        by_day, _ = load_actions(
            tmp_path,
            [d, e],
            {s},
            {(d, s): (1, 0.5, 1, s), (e, s): (0.5, 1, 0.5, s)},
            public=public,
            explicit=True,
            evidence=None,
            cancel_event=None,
        )
        assert Decimal(by_day[e][s][0]["quantity_ratio"]) == 2


def test_public_lookup_only_supplements_cache_and_rejects_conflicts(tmp_path, monkeypatch):
    monkeypatch.setenv("TSP_ETF_AUTHORIZED_SOURCES", "tencent,eastmoney")
    sync.configure(tmp_path, sync.Config(allow_network=True, actions_source="eastmoney"))
    old = dict(record_date=date(2025, 3, 7), ex_date=DAY, payment_date=DAY, dividend="0.1")
    new = dict(
        record_date=DAY, ex_date=date(2025, 3, 11), payment_date=date(2025, 3, 13), dividend="0.2"
    )
    monkeypatch.setattr(dist, "fund_history", lambda _: [old])
    dist.sync_history(tmp_path, S, DAY)
    for remote in ([], [new]):
        monkeypatch.setattr(dist, "fund_history", lambda _, remote=remote: remote)
        rows = dist.history_for_run(tmp_path, S, True, DAY)
        assert [r for r, _ in rows] == [old, *remote]
        assert rows[0][1] == "local.etf_actions_auto"
    monkeypatch.setattr(dist, "fund_history", lambda _: [{**old, "dividend": "0.3"}])
    with pytest.raises(ValueError, match="冲突"):
        dist.history_for_run(tmp_path, S, True, DAY)
    with pytest.raises(ValueError, match="冲突"):
        dist.sync_history(tmp_path, S, DAY)
    assert dist.cached_history(tmp_path, S) == [old]


def test_empty_source_with_factor_is_not_verified(tmp_path, monkeypatch):
    monkeypatch.setenv("TSP_ETF_AUTHORIZED_SOURCES", "tencent,eastmoney")
    sync.configure(tmp_path, sync.Config(allow_network=True, actions_source="eastmoney"))
    monkeypatch.setattr(dist, "fund_history", lambda _: [])
    path = tmp_path / "adj_factor_etf/all.parquet"
    path.parent.mkdir()
    pl.DataFrame([dict(symbol=S, trade_date=DAY, ex_factor=1.1)]).write_parquet(path)
    report = sync.sync(tmp_path, sync.RequestSync(task="actions"))
    assert not report["ok"] and report["empty_symbols"] == [S]
    assert "复权变化" in report["warnings"][0]


def test_historical_fund_notices_and_same_day_entitlement():
    from app.services.etf_entitlements import build_actions

    for s, stamp, short, precise, policy in [
        ("159934.SZ", "2025-09-19", "0.9481", "0.948126035", "ceil"),
        ("159919.SZ", "2012-11-30", "0.3822", "0.38221954", "floor"),
        ("159919.SZ", "2019-01-11", "1.1107", "1.110680861", "ceil"),
        ("510500.SH", "2015-04-14", "0.2803", "0.28032483", "floor"),
        ("510500.SH", "2022-08-26", "1.1454", "1.14539", "ceil"),
        ("512100.SH", "2022-09-02", "0.3656", "0.36555", "ceil"),
    ]:
        row = dist.verified_event(
            s, dict(record_date=date.fromisoformat(stamp), quantity_ratio=short)
        )
        assert (row["quantity_ratio"], row["fraction_policy"]) == (precise, policy)
        assert dist.verified_event(s, row) == row
    day = date(2018, 6, 22)
    row = dist.verified_event("159920.SZ", dict(record_date=day, ex_date=day, dividend="0.076"))
    (action,) = build_actions(
        "159920.SZ", day, day - timedelta(days=1), row, "local.etf_actions_auto"
    )
    assert action.record_at.date() == date(2018, 6, 21)
    assert action.payment_at.date() == date(2018, 6, 26)


def test_partial_sync_preserves_missing_rows_and_imports_new_ones(tmp_path, monkeypatch):
    monkeypatch.setenv("TSP_ETF_AUTHORIZED_SOURCES", "tencent,eastmoney")
    sync.configure(tmp_path, sync.Config(allow_network=True, actions_source="eastmoney"))
    old = dict(record_date=date(2025, 3, 7), ex_date=DAY, payment_date=DAY, dividend="0.1")
    new = dict(
        record_date=DAY, ex_date=date(2025, 3, 11), payment_date=date(2025, 3, 13), dividend="0.2"
    )
    monkeypatch.setattr(dist, "fund_history", lambda _: [old])
    dist.sync_history(tmp_path, S, DAY)
    monkeypatch.setattr(dist, "fund_history", lambda _: [new])
    report = sync.sync(tmp_path, sync.RequestSync(task="actions"))
    assert not report["ok"] and "合入新增" in report["warnings"][0]
    assert dist.cached_history(tmp_path, S) == [{**old, "cache_only": True}, new]
    monkeypatch.setattr(dist, "fund_history", lambda _: [new, old])
    assert sync.sync(tmp_path, sync.RequestSync(task="actions"))["ok"]
    assert dist.cached_history(tmp_path, S) == [old, new]


def test_truncated_public_table_is_not_an_empty_history(monkeypatch):
    monkeypatch.setenv("TSP_ETF_AUTHORIZED_SOURCES", "tencent,eastmoney")
    import httpx

    response = httpx.Response(
        200,
        request=httpx.Request("GET", "https://example.org/"),
        text="每10份分红 拆分折算日 <tr><td>意外格式</td></tr>",
    )
    monkeypatch.setattr(httpx, "get", lambda *args, **kwargs: response)
    with pytest.raises(ValueError, match="无法核实"):
        dist.fund_history(S)


def test_old_settings_and_metadata_do_not_grant_network_access(tmp_path, client, monkeypatch):
    import json

    path = tmp_path / "etf_minute_sync/config.json"
    path.parent.mkdir()
    data = json.dumps(
        dict(live=True, live_source="tencent", actions=True, auto_days=1, symbols=[S])
    )
    path.write_text(data)
    monkeypatch.setenv("TSP_ETF_AUTHORIZED_SOURCES", "tencent,eastmoney")
    monkeypatch.setattr(etf_books.httpx, "get", lambda *a, **kw: pytest.fail("不得联网"))
    monkeypatch.setattr(etf_books, "history_source", lambda *_: pytest.fail("不得加载插件"))
    sync.scheduled_live(repo(tmp_path))
    sync.scheduled_daily(repo(tmp_path))
    for task in ("actions", "history", "live"):
        payload = dict(task=task, start=str(DAY), end=str(DAY))
        r = client.post("/api/data/etf-sync/run", json=payload)
        assert r.status_code == 403 and "联网未启用" in r.json()["detail"]
    assert not sync.status(tmp_path)["config"]["allow_network"]
    with pytest.raises(ValueError, match="联网未启用"):
        dist.history_for_run(tmp_path, S, True, DAY)
    assert dist.history_for_run(tmp_path, S, False, DAY) == []
    assert path.read_text() == data


def test_site_permissions_are_per_deployment_and_not_writable_via_api(
    tmp_path, client, monkeypatch
):
    url = "/api/data/etf-sync"
    monkeypatch.setattr(etf_books.httpx, "get", lambda *a, **kw: pytest.fail("不得联网"))
    cfg = dict(allow_network=True, live_source="tencent", actions_source="eastmoney", symbols=[S])
    assert client.put(url, json=dict(**cfg, direct_sources=["tencent"])).status_code == 422
    assert client.put(url, json=cfg).json()["direct_sources"] == []
    assert client.post(url + "/run", json={"task": "live"}).status_code == 403
    assert client.post(url + "/run", json={"task": "actions"}).status_code == 403
    with pytest.raises(ValueError, match="专项授权"):
        etf_books.live_books("tencent", [S])
    with pytest.raises(ValueError, match="专项授权"):
        dist.fund_history(S)
    monkeypatch.setenv("TSP_ETF_AUTHORIZED_SOURCES", "tencent")
    assert sync.status(tmp_path)["direct_sources"] == ["tencent"]
    with pytest.raises(ValueError, match="专项授权"):
        dist.history_for_run(tmp_path, S, True, DAY)


def test_authorized_actions_plugin_only_keeps_verified_fields(tmp_path, monkeypatch):
    from app.data_providers import custom
    from app.services import preferences

    monkeypatch.setattr(preferences, "configured_adj_factor_provider", lambda: "fixture")
    sync.configure(tmp_path, sync.Config(allow_network=True))
    monkeypatch.setattr(etf_books.httpx, "get", lambda *a, **k: pytest.fail("不得回退网站"))
    monkeypatch.setattr(
        custom, "provider_has_dataset", lambda n, d: (n, d) == ("fixture", "adj_factor")
    )

    def provider(symbol):
        return [
            dict(
                symbol=symbol,
                record_date="2025-03-07",
                ex_date=str(DAY),
                quantity_ratio="0.789012345",
                fraction_policy="ceil",
                extra="token=secret",
                notice="https://secret.invalid/?key=test",
            )
        ]

    plugin = SimpleNamespace(get_etf_actions=provider)
    monkeypatch.setattr(custom, "get_provider", lambda _: plugin)
    assert dist.history_for_run(tmp_path, S, True, DAY)[0][1] == "plugin.etf_actions"
    assert not dist.cached_history(tmp_path, S)
    r = sync.sync(tmp_path, sync.RequestSync(task="actions"))
    assert r["ok"] and r["events"] == 1 and r["source"] == "route"
    [event] = dist.cached_history(tmp_path, S)
    assert event["quantity_ratio"] == "0.789012345" and "secret" not in str(event)
    plugin.get_etf_actions = lambda _: provider("510300.SH")
    with pytest.raises(ValueError, match="插件请求失败"):
        sync.sync(tmp_path, sync.RequestSync(task="actions"))
    assert dist.cached_history(tmp_path, S) == [event]


def test_plugin_errors_do_not_persist_or_disclose_secrets(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("TSP_ETF_AUTHORIZED_SOURCES", "tencent")
    sync.configure(tmp_path, sync.Config(allow_network=True, live_source="tencent"))
    calls = []

    def fail(*a):
        calls.append(a)
        raise ValueError("https://fixture.invalid/?key=private-test-payload")

    monkeypatch.setattr(etf_books, "live_books", fail)
    monkeypatch.setattr(etf_books, "history_source", lambda *_: fail)
    monkeypatch.setattr(dist, "plugin_history", fail)
    for task in ("history", "actions", "live"):
        with pytest.raises(ValueError) as err:
            sync.sync(tmp_path, sync.RequestSync(task=task, start=DAY, end=DAY))
        assert "private-test-payload" not in str(err.value)
    assert len(calls) == 3
    assert "private-test-payload" not in str(sync.status(tmp_path)) + caplog.text
    assert all("private-test-payload" not in p.read_text() for p in tmp_path.rglob("*.json"))


def test_revoking_access_stops_subsequent_batches(tmp_path, monkeypatch):
    sync.configure(tmp_path, sync.Config(allow_network=True, symbols=[S, "510300.SH"]))
    calls = []

    def fetch(symbol, day):
        calls.append(symbol)
        sync.configure(tmp_path, sync.Config())
        return [book(symbol=symbol)]

    monkeypatch.setattr(etf_books, "history_source", lambda *_: fetch)
    with pytest.raises(ValueError, match="设置已更改"):
        sync.sync(tmp_path, sync.RequestSync(task="history", start=DAY, end=DAY))
    assert len(calls) == 1 and not sync.status(tmp_path)["running"]


def test_route_change_requires_new_consent_and_never_falls_back(tmp_path, client, monkeypatch):
    from app.data_providers import custom
    from app.services import preferences

    monkeypatch.setattr(preferences, "configured_depth5_data_provider", lambda: "old_provider")
    monkeypatch.setattr(custom, "provider_has_dataset", lambda *args: False)
    url = "/api/data/etf-sync"
    approved = client.put(url, json={"allow_network": True, "symbols": [S]}).json()["config"]
    assert approved["authorized_routes"]["depth5"] == "old_provider"
    with pytest.raises(ValueError, match="未声明"):
        etf_books._route("old_provider")
    monkeypatch.setattr(preferences, "configured_depth5_data_provider", lambda: "new_provider")
    with pytest.raises(ValueError, match="来源已变更"):
        etf_books._route("old_provider")
    status = client.get(url).json()
    assert status["routes"]["depth5"] == "new_provider"
    assert not status["config"]["allow_network"]
    assert client.post(url + "/run", json={"task": "live"}).status_code == 403
    with pytest.raises(ValueError, match="数据源已更改"):
        dist.history_for_run(tmp_path, S, True, DAY)
    assert client.put(url, json=approved).status_code == 409
    approved["authorized_routes"] = status["routes"]
    assert client.put(url, json=approved).json()["config"]["allow_network"]
