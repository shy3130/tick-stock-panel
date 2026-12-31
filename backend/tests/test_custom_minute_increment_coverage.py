"""自定义源分钟增量覆盖回归 (#619 第二轮评审)。

评审复现: 两只正常交易的股票从 10:00 到 10:05 连续刷新 6 轮, 两种情况都会让
``600000.SH`` 更新到 10:05、``000001.SZ`` 停在 10:00, 服务不报错、下一轮仍选增量:
- A: 首轮全量有两只股票, 后续 instruments 接口只返回其中一只 (provider 宇宙缓存
  被更小的列表覆盖);
- B: 股票列表完整, 但上游把 ``count=3`` 理解为整批共 3 行, 全部来自第一只股票。

另覆盖: 上游对带 count 的请求返回 HTTP 400 时应降级为全量修复, 而不是反复
「两轮增量失败 + 一轮全量修复」。

测试用真实 GenericHTTPProvider + MockTransport + 真实 KlineRepository 落盘,
只替换时钟与偏好存储, 6 轮后断言落盘分区两只股票的最新分钟时间都推进到 10:05。
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

import httpx
import polars as pl
import pytest
from tivelo_data.http.config import CustomSourceConfig, DatasetConfig

from app.data_providers.custom import provider as provider_module
from app.data_providers.custom.provider import GenericHTTPProvider
from app.market_time import CN_TZ
from app.repository import DataStore, KlineRepository
from app.services import kline_sync, minute_refresh, preferences
from app.services.minute_refresh import MinuteRefreshService

DAY = date(2026, 12, 4)
TRADE_SYMBOLS = ["600000.SH", "000001.SZ"]
MINUTE_FIELD_MAP = {
    "symbol": "symbol", "datetime": "datetime",
    "open": "open", "high": "high", "low": "low", "close": "close", "volume": "volume",
}
INSTRUMENT_FIELD_MAP = {"code": "symbol", "name": "name", "exchange": "exchange"}


class _Clock:
    """可推进的北京时间时钟 (朴素 datetime 供落盘, 带时区供 cn_now)。"""

    def __init__(self, moment: datetime) -> None:
        self.now = moment.replace(tzinfo=CN_TZ)

    def set(self, moment: datetime) -> None:
        self.now = moment.replace(tzinfo=CN_TZ)


class _Repo(KlineRepository):
    def __init__(self, data_dir, symbols: list[str]) -> None:
        super().__init__(DataStore(data_dir))
        self._inst = pl.DataFrame({"symbol": symbols})

    def get_instruments(self) -> pl.DataFrame:
        return self._inst


def _bars(symbols: list[str], now: datetime, limit: int | None = None) -> list[dict]:
    """09:30 到当前分钟的分钟K; limit 给定时每只只留末尾 limit 根。"""
    end = now.replace(tzinfo=None).replace(second=0, microsecond=0)
    start = datetime.combine(DAY, datetime.min.time()) + timedelta(hours=9, minutes=30)
    rows: list[dict] = []
    for symbol in symbols:
        moment = start
        bars: list[dict] = []
        while moment <= end:
            bars.append({
                "symbol": symbol,
                "datetime": moment.strftime("%Y-%m-%d %H:%M:%S"),
                "open": 10.0, "high": 10.1, "low": 9.9, "close": 10.05, "volume": 1000,
            })
            moment += timedelta(minutes=1)
        rows.extend(bars[-limit:] if limit else bars)
    return rows


def _instrument_rows(symbols: list[str]) -> list[dict]:
    return [
        {"code": symbol, "name": f"名称{symbol[:6]}", "exchange": symbol.split(".")[1]}
        for symbol in symbols
    ]


def _config(*, batch: int = 100) -> CustomSourceConfig:
    return CustomSourceConfig(
        name="tdxapi",
        display_name="自建行情",
        datasets={
            "full_minute": DatasetConfig(
                url="https://quote.example/api/minute",
                response_path="data",
                batch=batch,
                rpm=60000,
                field_map=dict(MINUTE_FIELD_MAP),
            ),
            "instruments": DatasetConfig(
                url="https://quote.example/api/instruments",
                response_path="data",
                field_map=dict(INSTRUMENT_FIELD_MAP),
            ),
        },
    )


def _handler(clock: _Clock, calls: dict, *, instruments_rows: list[dict],
             count_mode: str, omit_in_increment: set[str] | None = None,
             suspended: set[str] | None = None) -> httpx.MockTransport:
    """模拟 HTTP: count_mode = "per_symbol" | "batch_total" | "reject400"。

    omit_in_increment: 带 count 的增量请求不返回这些股票 (模拟上游漏报);
    suspended: 当日从未成交的停牌股, 全量/增量都不返回。
    """
    omit = omit_in_increment or set()
    halted = suspended or set()

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/api/instruments" in url:
            calls["instruments"] = calls.get("instruments", 0) + 1
            return httpx.Response(200, json={"data": list(instruments_rows)})
        params = dict(request.url.params)
        requested = [s for s in str(params.get("symbols", "")).split(",") if s]
        requested = [s for s in requested if s not in halted]
        count_raw = params.get("count")
        if count_mode == "reject400" and count_raw is not None:
            calls["count_rejected"] = calls.get("count_rejected", 0) + 1
            return httpx.Response(400, json={"detail": "unknown param count"})
        if count_raw is None:
            calls["minute_full"] = calls.get("minute_full", 0) + 1
            return httpx.Response(200, json={"data": _bars(requested, clock.now)})
        calls["minute_increment"] = calls.get("minute_increment", 0) + 1
        count = int(count_raw)
        if count_mode == "batch_total":
            # 上游把 count 当整批总行数: 只回第一只股票 (固定 600000.SH) 的 count 行
            # (必须传列表, 传单个字符串会被 _bars 逐字符遍历股票代码)
            only = ["600000.SH"] if "600000.SH" in requested else requested[:1]
            rows = _bars(only, clock.now, limit=count)
        else:
            rows = []
            for symbol in requested:
                if symbol in omit:
                    continue
                rows.extend(_bars([symbol], clock.now, limit=count))
        # 记录增量轮实际返回的标的集合, 供用例断言 (如 batch_total 只回了 600000.SH)
        calls.setdefault("increment_returned", set()).update(str(row["symbol"]) for row in rows)
        return httpx.Response(200, json={"data": rows})

    return httpx.MockTransport(handle)


def _service(tmp_path, monkeypatch, clock: _Clock, transport: httpx.MockTransport,
             panel_dir=None, *, symbols: list[str] | None = None,
             batch: int = 100):
    """组装真实 provider/repo/preferences 的 MinuteRefreshService。

    ``panel_dir`` 复用同一数据目录时模拟「盘中重启」: 保留当日分区与仓库名单,
    service / repository / provider 全部重新创建 (内存状态清空)。
    """
    pref_path = tmp_path / "preferences.json"
    monkeypatch.setattr(preferences, "_path", lambda: pref_path)
    preferences._invalidate_cache()
    preferences.save({
        "minute_refresh_enabled": True,
        "full_minute_data_provider": "tdxapi",
    })
    monkeypatch.setattr(preferences, "get_full_minute_data_provider", lambda: "tdxapi")
    monkeypatch.setattr(minute_refresh, "cn_now", lambda: clock.now)
    monkeypatch.setattr(minute_refresh, "cn_today", lambda: clock.now.date())
    monkeypatch.setattr(provider_module, "cn_now", lambda: clock.now)

    provider = GenericHTTPProvider(_config(batch=batch))
    provider._client = httpx.Client(transport=transport)
    monkeypatch.setattr(
        kline_sync, "_resolve_full_minute_provider", lambda name: (provider, False, None),
    )
    panel_dir = panel_dir if panel_dir is not None else tmp_path / "panel"
    repo = _Repo(panel_dir, list(symbols if symbols is not None else TRADE_SYMBOLS))
    svc = MinuteRefreshService(repo)
    svc._test_clock = clock  # 测试注入: 由用例推进时钟
    return svc, provider, panel_dir


def _run_six_rounds(svc) -> list[datetime]:
    moments = [
        datetime(2026, 12, 4, 10, minute) for minute in range(6)
    ]
    clock = getattr(svc, "_test_clock", None)
    assert clock is not None
    for moment in moments:
        clock.set(moment)
        svc._run_round(force_flush=True)
    return moments


def _latest_by_symbol(panel_dir) -> dict[str, datetime]:
    part = panel_dir / "kline_minute" / f"date={DAY.isoformat()}" / "part.parquet"
    df = pl.read_parquet(part)
    return {
        str(symbol): moment
        for symbol, moment in df.group_by("symbol").agg(pl.col("datetime").max()).iter_rows()
    }


def _make_scene(tmp_path, monkeypatch, *, instruments_rows, count_mode):
    clock = _Clock(datetime(2026, 12, 4, 10, 0))
    calls: dict = {}
    transport = _handler(clock, calls, instruments_rows=instruments_rows, count_mode=count_mode)
    svc, provider, panel_dir = _service(tmp_path, monkeypatch, clock, transport)
    svc._test_clock = clock  # 测试注入: 由 _run_six_rounds 推进时钟
    return svc, provider, panel_dir, calls


def test_partial_instruments_after_full_round_still_advances_both_stocks(tmp_path, monkeypatch):
    """场景 A: 后续 instruments 只返回 600000.SH, 两只股票 6 轮后都更新到 10:05。"""
    svc, provider, panel_dir, calls = _make_scene(
        tmp_path, monkeypatch,
        instruments_rows=_instrument_rows(["600000.SH"]),
        count_mode="per_symbol",
    )
    _run_six_rounds(svc)

    latest = _latest_by_symbol(panel_dir)
    assert set(latest) == set(TRADE_SYMBOLS)
    assert latest["600000.SH"] == datetime(2026, 12, 4, 10, 5)
    assert latest["000001.SZ"] == datetime(2026, 12, 4, 10, 5)
    # 服务用全量修复确认的标的池 (两只) 传给增量轮: 无需靠 provider 自查股票池,
    # 唯一一次 instruments 请求不会再让 000001.SZ 从增量里消失。
    assert calls.get("instruments", 0) == 0
    assert provider.supports_intraday_latest() is True
    assert svc.status()["last_expected_symbols"] == 2
    assert svc.status()["last_covered_symbols"] == 2


def test_upstream_count_as_batch_total_still_advances_both_stocks(tmp_path, monkeypatch):
    """场景 B: count=3 被当整批总行数只回 600000.SH, 服务补拉缺失股票并回到全量。"""
    svc, provider, panel_dir, calls = _make_scene(
        tmp_path, monkeypatch,
        instruments_rows=_instrument_rows(TRADE_SYMBOLS),
        count_mode="batch_total",
    )
    _run_six_rounds(svc)

    latest = _latest_by_symbol(panel_dir)
    assert latest["600000.SH"] == datetime(2026, 12, 4, 10, 5)
    assert latest["000001.SZ"] == datetime(2026, 12, 4, 10, 5)
    # 缺失股票被补拉 (get_intraday_batch 无 count 的全量窗口), 且后续轮次回到全量修复
    assert calls.get("minute_increment", 0) >= 1
    assert calls.get("minute_full", 0) >= 2
    # 增量响应本身只回了 600000.SH (模拟上游把 count 当整批总行数)
    assert calls["increment_returned"] == {"600000.SH"}
    assert svc.status()["last_mode"] == "increment"
    assert provider.supports_intraday_latest() is True


def test_http_400_on_count_degrades_to_full_repair_rounds(tmp_path, monkeypatch):
    """场景 C: 上游拒绝 count (HTTP 400) → 降级标记置位, 后续直接走全量修复。"""
    svc, provider, panel_dir, calls = _make_scene(
        tmp_path, monkeypatch,
        instruments_rows=_instrument_rows(TRADE_SYMBOLS),
        count_mode="reject400",
    )
    _run_six_rounds(svc)

    assert provider.supports_intraday_latest() is False
    # count 只被拒绝一次: 确认不支持后永久降级, 不再每两轮增量失败一次
    assert calls.get("count_rejected", 0) == 1
    # 首轮全量 + 第 2 轮确认 400 后降级, 后续 4 轮直接全量修复 (无 count 参数)
    assert calls.get("minute_full", 0) == 5
    assert calls.get("minute_increment", 0) == 0
    assert svc.status()["last_mode"] == "full"
    assert svc.status()["last_error"] is None
    latest = _latest_by_symbol(panel_dir)
    assert latest["600000.SH"] == datetime(2026, 12, 4, 10, 5)
    assert latest["000001.SZ"] == datetime(2026, 12, 4, 10, 5)


@pytest.mark.parametrize(
    ("restart", "instrument_symbols"),
    [
        (False, ["600000.SH"]),        # 不重启, 插件名单缺一只
        (True, list(TRADE_SYMBOLS)),   # 重启, 插件名单完整
        (True, ["600000.SH"]),         # 重启, 插件名单缺一只 (评审复现场景)
    ],
    ids=["no-restart-partial", "restart-full", "restart-partial"],
)
def test_restart_mid_session_still_advances_both_stocks(
    tmp_path, monkeypatch, restart, instrument_symbols,
):
    """#619 第三轮评审 [P1]: 盘中重启后不得有一只股票静默停更。

    10:00 跑一轮全量确认两只都写到了 10:00; 之后 (可选) 丢弃 service/repository/
    provider 内存状态模拟重启, 时钟 10:01..10:06 每分钟一轮 ``_run_round``。
    三组场景最后两只股票都必须更新到 10:06:
    重启后 ``_confirmed_symbols`` 为空, 必须先从仓库维表恢复确认范围, 否则增量轮
    传 symbols=None 由插件自查股票池 (只回 600000.SH), 缺失的 000001.SZ 既不
    被请求也判不出覆盖不足。
    """
    clock = _Clock(datetime(2026, 12, 4, 10, 0))
    calls: dict = {}
    transport = _handler(
        clock, calls,
        instruments_rows=_instrument_rows(instrument_symbols),
        count_mode="per_symbol",
    )
    svc, _provider, panel_dir = _service(tmp_path, monkeypatch, clock, transport)
    svc._run_round(force_flush=True)
    assert _latest_by_symbol(panel_dir) == {
        "600000.SH": datetime(2026, 12, 4, 10, 0),
        "000001.SZ": datetime(2026, 12, 4, 10, 0),
    }
    if restart:
        svc, _provider, restarted_dir = _service(
            tmp_path, monkeypatch, clock, transport, panel_dir=panel_dir,
        )
        assert restarted_dir == panel_dir
        assert svc._confirmed_symbols is None  # 新进程: 内存状态为空

    for minute in range(1, 7):
        clock.set(datetime(2026, 12, 4, 10, minute))
        svc._run_round(force_flush=True)

    latest = _latest_by_symbol(panel_dir)
    assert set(latest) == set(TRADE_SYMBOLS)
    assert latest["600000.SH"] == datetime(2026, 12, 4, 10, 6)
    assert latest["000001.SZ"] == datetime(2026, 12, 4, 10, 6)
    assert svc.status()["last_error"] is None
    # 重启后确认范围从仓库维表恢复 (两只), 不再传 symbols=None 给插件
    assert set(svc._confirmed_symbols or ()) == set(TRADE_SYMBOLS)
    if restart:
        assert svc.status()["last_expected_symbols"] == 2
        assert calls.get("minute_full", 0) == 1  # 重启后 6 轮全是增量, 0 次额外全量修复


def test_increment_coverage_gap_without_confirmed_scope_is_not_full_coverage(tmp_path, monkeypatch):
    """没有确认范围时覆盖率不得是 1.0 (否则缺失股票静默停更)。"""
    svc, _provider, _panel_dir, _calls = _make_scene(
        tmp_path, monkeypatch,
        instruments_rows=_instrument_rows(TRADE_SYMBOLS),
        count_mode="per_symbol",
    )
    assert svc._confirmed_symbols is None
    df = pl.DataFrame({
        "symbol": ["600000.SH"],
        "datetime": [datetime(2026, 12, 4, 10, 1)],
    })
    missing, active_missing, ratio = svc._increment_coverage_gap(df)
    assert (missing, active_missing, ratio) == (set(), set(), 0.0)
    assert svc.status()["last_expected_symbols"] == 0
    assert svc.status()["last_covered_symbols"] == 0


def test_unconfirmed_increment_reports_gap_and_schedules_full_repair(
    tmp_path, monkeypatch, caplog,
):
    """确认范围缺失 (重启后维表也为空) 时要明确报告覆盖不足并安排下一轮全量修复。"""
    svc, provider, panel_dir, _calls = _make_scene(
        tmp_path, monkeypatch,
        instruments_rows=_instrument_rows(TRADE_SYMBOLS),
        count_mode="per_symbol",
    )
    svc._confirmed_symbols = None
    df = pl.DataFrame({
        "symbol": ["600000.SH"],
        "datetime": [datetime(2026, 12, 4, 10, 1)],
    })
    with caplog.at_level(logging.WARNING, logger="app.services.minute_refresh"):
        out, requests = svc._repair_increment_coverage(
            provider, "tdxapi", df, DAY, panel_dir / "kline_minute",
        )
    assert out.height == 1 and requests == 0
    assert svc._force_full is True
    assert svc._coverage_failures == 1
    assert any("覆盖不足" in record.getMessage() for record in caplog.records)


def test_restarted_service_without_repo_universe_falls_back_to_full_repair(
    tmp_path, monkeypatch, caplog,
):
    """重启后仓库维表也为空: 不允许增量, 明确报告覆盖不足 (标的池为空) 而非静默停更。"""
    clock = _Clock(datetime(2026, 12, 4, 10, 0))
    calls: dict = {}
    transport = _handler(
        clock, calls, instruments_rows=_instrument_rows(TRADE_SYMBOLS), count_mode="per_symbol",
    )
    svc, _provider, panel_dir = _service(tmp_path, monkeypatch, clock, transport)
    svc._run_round(force_flush=True)
    assert set(svc._confirmed_symbols or ()) == set(TRADE_SYMBOLS)

    # 重启 + 仓库维表为空 (无法恢复确认范围)
    svc2, _provider2, _same_dir = _service(
        tmp_path, monkeypatch, clock, transport, panel_dir=panel_dir,
    )
    _repo_inst = pl.DataFrame({"symbol": []})
    svc2._repo.get_instruments = lambda: _repo_inst  # type: ignore[method-assign]
    increments_before = calls.get("minute_increment", 0)

    clock.set(datetime(2026, 12, 4, 10, 1))
    with caplog.at_level(logging.WARNING, logger="app.services.minute_refresh"):
        svc2._run_round(force_flush=True)

    # 缺确认范围时不进入增量 (增量传 symbols=None 会让缺失股票静默停更), 改走全量修复;
    # 维表为空 → 本轮明确报错而不是静默成功。
    assert svc2._confirmed_symbols is None
    assert calls.get("minute_increment", 0) == increments_before
    assert "empty universe" in (svc2.status()["last_error"] or "")
    assert svc2.status()["last_expected_symbols"] == 0
    assert svc2._select_mode() == "full"


def test_universe_symbols_keeps_larger_cache_when_enumeration_shrinks():
    """provider 侧: 更小的非空股票列表不得覆盖已有更大的缓存 (合并保留旧代码)。"""
    responses = iter([
        _instrument_rows(["600000.SH", "000001.SZ"]),
        _instrument_rows(["600000.SH"]),
    ])

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": next(responses)})

    provider = GenericHTTPProvider(_config())
    provider._client = httpx.Client(transport=httpx.MockTransport(handle))
    provider._universe_ttl_s = 0.0  # 每次强制重新枚举

    assert set(provider._universe_symbols()) == {"600000.SH", "000001.SZ"}
    merged = provider._universe_symbols()
    assert merged == ["600000.SH", "000001.SZ"]
    assert provider._universe_cache is not None
    assert provider._universe_cache[1] == ["600000.SH", "000001.SZ"]


class _OldPluginProvider:
    """老插件契约: get_intraday_latest 只接受 count。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def get_intraday_latest(self, count: int = 3):
        self.calls.append({"count": count})
        return pl.DataFrame({"symbol": ["600000.SH"], "datetime": [datetime(2026, 12, 4, 10, 0)]})


def test_fetch_latest_accepts_old_plugin_without_symbols_param():
    """老插件不接受 symbols 参数时回退只传 count, 不被 TypeError 打断。"""
    provider = _OldPluginProvider()
    result = kline_sync.fetch_intraday_custom_latest(
        provider, "old", count=3, symbols=["600000.SH", "000001.SZ"],
    )
    assert result is not None
    df, requests = result
    assert df.height == 1 and requests == 1
    assert provider.calls == [{"count": 3}]


def test_fetch_latest_passes_confirmed_symbols_to_provider():
    """服务确认的 symbols 传到 provider, 不再依赖其内部 TTL 缓存自查股票池。"""
    seen: list[list[str]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        requested = [s for s in str(params.get("symbols", "")).split(",") if s]
        seen.append(requested)
        return httpx.Response(200, json={"data": _bars(["600000.SH","000001.SZ"], datetime(2026, 12, 4, 10, 1), limit=3)})

    provider = GenericHTTPProvider(_config())
    provider._client = httpx.Client(transport=httpx.MockTransport(handle))
    result = kline_sync.fetch_intraday_custom_latest(
        provider, "tdxapi", count=3, symbols=["600000.SH", "000001.SZ"],
    )
    assert result is not None
    df, _requests = result
    assert df.height == 6
    assert seen == [["600000.SH", "000001.SZ"]]


# ── #619 第四轮评审 (2026-12-30) ─────────────────────────────────────


def _symbol_range(count: int) -> list[str]:
    return [f"{600000 + i:06d}.SH" for i in range(count)]


@pytest.mark.parametrize("count", [2, 20, 100])
def test_restart_omitted_active_symbol_is_backfilled_each_round(tmp_path, monkeypatch, count):
    """[P1] 重启后增量漏掉最后一只已活跃股票: 定向补拉, 其余股票与最后一只都推进到 10:06。"""
    symbols = _symbol_range(count)
    clock = _Clock(datetime(2026, 12, 4, 10, 0))
    calls: dict = {}
    transport = _handler(
        clock, calls,
        instruments_rows=_instrument_rows(symbols),
        count_mode="per_symbol",
        omit_in_increment={symbols[-1]},
    )
    svc, _provider, panel_dir = _service(
        tmp_path, monkeypatch, clock, transport, symbols=symbols,
    )
    svc._run_round(force_flush=True)
    assert _latest_by_symbol(panel_dir) == {
        symbol: datetime(2026, 12, 4, 10, 0) for symbol in symbols
    }

    # 盘中重启: 同一数据目录, 内存状态清空
    svc2, _provider2, restarted_dir = _service(
        tmp_path, monkeypatch, clock, transport, panel_dir=panel_dir, symbols=symbols,
    )
    assert restarted_dir == panel_dir
    assert svc2._active_symbols == {}
    for minute in range(1, 7):
        clock.set(datetime(2026, 12, 4, 10, minute))
        svc2._run_round(force_flush=True)
        latest = _latest_by_symbol(panel_dir)
        assert latest[symbols[-1]] == datetime(2026, 12, 4, 10, minute)
        assert latest[symbols[0]] == datetime(2026, 12, 4, 10, minute)
        assert svc2.status()["last_error"] is None
        assert svc2._today_coverage_lag_minutes() == 0

    latest = _latest_by_symbol(panel_dir)
    assert set(latest) == set(symbols)
    assert all(moment == datetime(2026, 12, 4, 10, 6) for moment in latest.values())
    # 重启后活跃股票与最新时间从当日分区恢复 (含最初被漏报的那只)
    assert set(svc2._active_symbols) == set(symbols)
    assert set(svc2._confirmed_symbols or ()) == set(symbols)
    st = svc2.status()
    assert st["last_expected_symbols"] == count
    assert st["last_covered_symbols"] == count
    # 增量漏报的股票由不带 count 的全量请求定向补回, 不是整轮退回全量
    assert calls.get("minute_increment", 0) >= 1
    assert calls.get("minute_full", 0) >= 1


def test_suspended_symbol_never_traded_does_not_force_full_rounds(tmp_path, monkeypatch):
    """停牌对照: 当日从未成交的股票缺失不算活跃缺口, 重启后不每轮退回全量。"""
    symbols = _symbol_range(20)
    suspended = "600020.SH"
    universe = [*symbols, suspended]
    clock = _Clock(datetime(2026, 12, 4, 10, 0))
    calls: dict = {}
    transport = _handler(
        clock, calls,
        instruments_rows=_instrument_rows(universe),
        count_mode="per_symbol",
        suspended={suspended},
    )
    svc, _provider, panel_dir = _service(
        tmp_path, monkeypatch, clock, transport, symbols=universe,
    )
    svc._run_round(force_flush=True)
    assert set(_latest_by_symbol(panel_dir)) == set(symbols)
    assert calls.get("minute_full", 0) == 1

    svc2, _provider2, _same_dir = _service(
        tmp_path, monkeypatch, clock, transport, panel_dir=panel_dir, symbols=universe,
    )
    for minute in range(1, 7):
        clock.set(datetime(2026, 12, 4, 10, minute))
        svc2._run_round(force_flush=True)
        st = svc2.status()
        assert st["last_mode"] == "increment"
        assert st["last_error"] is None
        assert svc2._today_coverage_lag_minutes() == 0

    latest = _latest_by_symbol(panel_dir)
    assert set(latest) == set(symbols)
    assert all(moment == datetime(2026, 12, 4, 10, 6) for moment in latest.values())
    assert calls.get("minute_full", 0) == 1  # 重启后 6 轮都是增量, 没有退回全量
    assert calls.get("minute_increment", 0) == 6


def test_status_last_requests_counts_single_batch_and_extra_backfill(tmp_path, monkeypatch):
    """[P2] 单批增量上报 1 次请求; 漏报股票的额外定向补拉计入请求数。"""
    symbols = _symbol_range(20)
    clock = _Clock(datetime(2026, 12, 4, 10, 0))
    calls: dict = {}
    transport = _handler(
        clock, calls,
        instruments_rows=_instrument_rows(symbols),
        count_mode="per_symbol",
        omit_in_increment={symbols[-1]},
    )
    svc, _provider, _panel_dir = _service(
        tmp_path, monkeypatch, clock, transport, symbols=symbols,
    )
    svc._run_round(force_flush=True)
    assert svc.status()["last_requests"] == 1  # 20 只 < batch 100 单批

    clock.set(datetime(2026, 12, 4, 10, 1))
    svc._run_round(force_flush=True)
    assert calls["minute_increment"] == 1
    # 1 次增量请求 + 1 次定向补拉
    assert svc.status()["last_requests"] == 2
    assert svc.status()["last_mode"] == "increment"


def test_status_last_requests_counts_multi_batch_and_extra_backfill(tmp_path, monkeypatch):
    """[P2] 205 只 batch=100: 增量 3 次请求, 再叠加漏报股票的定向补拉计数。"""
    symbols = _symbol_range(205)
    clock = _Clock(datetime(2026, 12, 4, 10, 0))
    calls: dict = {}
    omitted = set(symbols[-3:])
    transport = _handler(
        clock, calls,
        instruments_rows=_instrument_rows(symbols),
        count_mode="per_symbol",
        omit_in_increment=omitted,
    )
    svc, _provider, panel_dir = _service(
        tmp_path, monkeypatch, clock, transport, symbols=symbols, batch=100,
    )
    svc._run_round(force_flush=True)
    assert calls.get("minute_increment", 0) == 0
    assert calls["minute_full"] == 3  # 205 只 / batch 100 = 3 批
    assert svc.status()["last_requests"] == 3

    clock.set(datetime(2026, 12, 4, 10, 1))
    svc._run_round(force_flush=True)
    assert calls["minute_increment"] == 3
    # 3 次增量分批请求 + 3 只缺失股票补拉 1 批 = 4
    assert svc.status()["last_requests"] == 4
    latest = _latest_by_symbol(panel_dir)
    assert all(
        latest[symbol] == datetime(2026, 12, 4, 10, 1) for symbol in omitted
    )


@pytest.mark.parametrize("return_old_bars", [False, True])
def test_unresolved_active_stock_disables_local_only_until_recovery(tmp_path, monkeypatch, return_old_bars):
    import threading

    symbols = _symbol_range(20)
    clock = _Clock(datetime(2026, 12, 4, 10, 0))
    svc, _, panel = _service(tmp_path, monkeypatch, clock, _handler(
        clock, {}, instruments_rows=_instrument_rows(symbols), count_mode="per_symbol",
    ), symbols=symbols)
    svc._run_round(force_flush=True)
    stale = symbols[-1]
    full_requests = []

    def handler(request):
        requested = request.url.params["symbols"].split(",")
        count = int(request.url.params.get("count", 0)) or None
        if not count:
            full_requests.append(requested)
        rows = _bars([s for s in requested if s != stale], clock.now, count)
        if stale in requested:
            if clock.now.minute >= 7:
                rows += _bars([stale], clock.now, count)
            elif return_old_bars:
                rows += _bars([stale], datetime(2026, 12, 4, 10), count)
        return httpx.Response(200, json={"data": rows})

    svc, _, _ = _service(tmp_path, monkeypatch, clock, httpx.MockTransport(handler),
                         panel_dir=panel, symbols=symbols)
    svc._thread = threading.current_thread()
    for minute in range(1, 7):
        clock.set(datetime(2026, 12, 4, 10, minute))
        svc._run_round(force_flush=True)
    assert _latest_by_symbol(panel)[stale] == datetime(2026, 12, 4, 10)
    assert stale in (svc.status()["last_error"] or "")
    assert svc.status()["last_covered_symbols"] == 19
    assert not svc.is_healthy()
    assert [stale] in full_requests
    assert sum(len(request) == 20 for request in full_requests) <= 1

    clock.set(datetime(2026, 12, 4, 10, 7))
    svc._run_round(force_flush=True)
    assert _latest_by_symbol(panel)[stale] == datetime(2026, 12, 4, 10, 7)
    part = panel / "kline_minute" / f"date={DAY.isoformat()}" / "part.parquet"
    recovered = pl.read_parquet(part).filter(pl.col("symbol") == stale)
    assert datetime(2026, 12, 4, 10, 1) in recovered["datetime"].to_list()
    assert svc.status()["last_error"] is None
    assert svc.is_healthy()


def test_failed_increment_reports_attempted_batches(tmp_path, monkeypatch):
    symbols = _symbol_range(205)
    clock = _Clock(datetime(2026, 12, 4, 10, 0))
    requests = []

    def handler(request):
        requested = request.url.params["symbols"].split(",")
        if "count" in request.url.params:
            requests.append(requested)
            if len(requests) == 2:
                return httpx.Response(503)
        return httpx.Response(200, json={"data": _bars(requested, clock.now)})

    svc, _, _ = _service(tmp_path, monkeypatch, clock, httpx.MockTransport(handler), symbols=symbols)
    svc._run_round(force_flush=True)
    clock.set(datetime(2026, 12, 4, 10, 1))
    svc._run_round(force_flush=True)
    assert svc.status()["last_requests"] == len(requests) == 2
