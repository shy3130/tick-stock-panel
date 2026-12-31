"""429 限流退避回归: 按 retry_after(响应头/JSON body)退避, 不再 1s 硬重发。"""
from __future__ import annotations

from datetime import datetime

import httpx

import app.data_providers.custom.provider as provider_mod
from app.data_providers.custom.config import CustomSourceConfig, DatasetConfig
from app.data_providers.custom.provider import (
    _RATE_LIMIT_MAX_RETRIES,
    GenericHTTPProvider,
    _rate_limit_wait,
)
from app.data_providers.rate_limits import DEPTH_RETRY_WAIT_S


def _httpx_429(*, retry_after=None, header: str | None = None) -> httpx.HTTPStatusError:
    headers = {"Retry-After": header} if header is not None else {}
    kwargs = {"json": {"ok": False, "error": "overload", "retry_after": retry_after}} if retry_after is not None else {}
    resp = httpx.Response(429, headers=headers, request=httpx.Request("GET", "https://example.test/adj_factor"), **kwargs)
    return httpx.HTTPStatusError("429 Too Many Requests", request=resp.request, response=resp)


def _httpx_status(code: int) -> httpx.HTTPStatusError:
    resp = httpx.Response(code, request=httpx.Request("GET", "https://example.test/adj_factor"))
    return httpx.HTTPStatusError(f"{code} error", request=resp.request, response=resp)


def _provider() -> GenericHTTPProvider:
    return GenericHTTPProvider(CustomSourceConfig(
        name="test_source",
        display_name="Test Source",
        datasets={"adj_factor": DatasetConfig(url="https://example.test/adj_factor", field_map={}, batch=2)},
    ))


def test_rate_limit_wait_parses_body_and_header() -> None:
    # TdxSharp 只在 body 里给 retry_after, 无 Retry-After 头
    assert _rate_limit_wait(_httpx_429(retry_after=3)) == 3.0
    # 标准 Retry-After 头优先
    assert _rate_limit_wait(_httpx_429(retry_after=3, header="7")) == 7.0
    # 429 无任何提示 → 默认 2s
    assert _rate_limit_wait(_httpx_429()) == 2.0
    # 非 429 不参与限流退避
    assert _rate_limit_wait(_httpx_status(502)) is None
    assert _rate_limit_wait(RuntimeError("boom")) is None
    # 异常大的 retry_after 被单次上限截断
    assert _rate_limit_wait(_httpx_429(retry_after=600)) == 30.0


def test_request_rows_retry_backs_off_on_429(monkeypatch) -> None:
    provider = _provider()
    sleeps: list[float] = []
    monkeypatch.setattr(provider_mod.time, "sleep", lambda s: sleeps.append(s))
    calls = 0

    def request_rows(cfg, symbols=None, **kwargs):
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise _httpx_429(retry_after=2)
        return [{"symbol": "600000.SH"}]

    monkeypatch.setattr(provider, "_request_rows", request_rows)
    rows = provider._request_rows_retry(
        provider._dataset("adj_factor"), ["600000.SH"],
        start_time=datetime(2026, 1, 1), end_time=datetime(2026, 12, 20),
    )
    assert rows == [{"symbol": "600000.SH"}]
    assert calls == 3
    # 按 retry_after 退避, 而不是普通重试的 1s/2s
    assert sleeps == [2.0, 2.0]


def test_request_rows_retry_429_exhausts_quota(monkeypatch) -> None:
    provider = _provider()
    sleeps: list[float] = []
    monkeypatch.setattr(provider_mod.time, "sleep", lambda s: sleeps.append(s))
    calls = 0

    def request_rows(cfg, symbols=None, **kwargs):
        nonlocal calls
        calls += 1
        raise _httpx_429(retry_after=1)

    monkeypatch.setattr(provider, "_request_rows", request_rows)
    try:
        provider._request_rows_retry(provider._dataset("adj_factor"), ["600000.SH"])
        raise AssertionError("应当抛出 429 异常")
    except httpx.HTTPStatusError as e:
        assert e.response.status_code == 429
    # 429 独立配额: 最多重试 _RATE_LIMIT_MAX_RETRIES 次 → 共 N+1 次请求
    assert calls == _RATE_LIMIT_MAX_RETRIES + 1
    assert sleeps == [1.0] * _RATE_LIMIT_MAX_RETRIES


def test_request_rows_retry_429_respects_total_wait_cap(monkeypatch) -> None:
    provider = _provider()
    sleeps: list[float] = []
    monkeypatch.setattr(provider_mod.time, "sleep", lambda s: sleeps.append(s))
    calls = 0

    def request_rows(cfg, symbols=None, **kwargs):
        nonlocal calls
        calls += 1
        raise _httpx_429(retry_after=30)

    monkeypatch.setattr(provider, "_request_rows", request_rows)
    try:
        provider._request_rows_retry(provider._dataset("adj_factor"), ["600000.SH"])
        raise AssertionError("应当抛出 429 异常")
    except httpx.HTTPStatusError:
        pass
    # 累计等待上限 60s: 30 + 30 后不再重试(第 3 次 30s 会超上限 → 抛出)
    assert sleeps == [30.0, 30.0]
    assert calls == 3


def test_request_rows_retry_non_429_keeps_short_backoff(monkeypatch) -> None:
    provider = _provider()
    sleeps: list[float] = []
    monkeypatch.setattr(provider_mod.time, "sleep", lambda s: sleeps.append(s))
    calls = 0

    def request_rows(cfg, symbols=None, **kwargs):
        nonlocal calls
        calls += 1
        raise _httpx_status(502)

    monkeypatch.setattr(provider, "_request_rows", request_rows)
    try:
        provider._request_rows_retry(provider._dataset("adj_factor"), ["600000.SH"])
        raise AssertionError("应当抛出 502 异常")
    except httpx.HTTPStatusError as e:
        assert e.response.status_code == 502
    assert calls == 2  # 普通重试仍为 retries=1 次
    assert sleeps == [1.0]


# ---------- 评审 2026-12-30 P2: 实时五档整轮 429 等待上限 ----------


def _depth_provider() -> GenericHTTPProvider:
    return GenericHTTPProvider(CustomSourceConfig(
        name="test_depth",
        display_name="Test Depth",
        datasets={"depth5": DatasetConfig(
            url="https://example.test/depth5",
            field_map={"code": "symbol", "asks": "asks", "bids": "bids"},
            batch=1,
        )},
    ))


def test_depth_round_continuous_429_shares_round_wait_cap(monkeypatch) -> None:
    """两批都持续 429 Retry-After:30: 整轮共享短预算, 不再每批各等 60s。"""
    provider = _depth_provider()
    sleeps: list[float] = []
    monkeypatch.setattr(provider_mod.time, "sleep", lambda s: sleeps.append(s))
    calls = 0

    def request_rows(cfg, symbols=None, **kwargs):
        nonlocal calls
        calls += 1
        raise _httpx_429(header="30")

    monkeypatch.setattr(provider, "_request_rows", request_rows)
    assert provider.get_depth_batch(["600000.SH", "000001.SZ"]) == {}
    # 首批按整轮预算(6s)等待后重试一次, 第二批预算已耗尽直接失败
    assert sleeps == [DEPTH_RETRY_WAIT_S]
    assert sum(sleeps) <= DEPTH_RETRY_WAIT_S
    assert calls == 3


def test_depth_round_429_recovers_within_round_budget(monkeypatch) -> None:
    """首批 429 后按整轮预算等待重试成功, 后续批次不再消耗预算, 全部正常返回。"""
    provider = _depth_provider()
    sleeps: list[float] = []
    monkeypatch.setattr(provider_mod.time, "sleep", lambda s: sleeps.append(s))
    calls = 0

    def request_rows(cfg, symbols=None, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise _httpx_429(header="30")
        return [
            {"code": symbol, "asks": [[10.0, 100.0]], "bids": [[9.9, 200.0]]}
            for symbol in (symbols or [])
        ]

    monkeypatch.setattr(provider, "_request_rows", request_rows)
    books = provider.get_depth_batch(["600000.SH", "000001.SZ"])
    assert set(books) == {"600000.SH", "000001.SZ"}
    assert books["600000.SH"]["ask_volumes"] == [100.0]
    assert sleeps == [DEPTH_RETRY_WAIT_S]
    assert calls == 3


def test_depth_service_shares_wait_budget_across_outer_batches(monkeypatch):
    from app.data_providers import custom
    from app.data_providers.capability_set import CapabilitySet
    from app.services import depth_service, preferences

    service = depth_service.DepthService()
    provider = _depth_provider()
    monkeypatch.setattr(service, "_get_capset", lambda: CapabilitySet())
    monkeypatch.setattr(preferences, "get_depth5_data_provider", lambda: "test_depth")
    monkeypatch.setattr(custom, "provider_has_dataset", lambda *_: True)
    monkeypatch.setattr(custom, "get_provider", lambda _: provider)
    waits = []
    monkeypatch.setattr(provider_mod.time, "sleep", waits.append)
    monkeypatch.setattr(depth_service, "sleep_between_batches", lambda *a, **kw: None)

    def limited(*args, **kwargs):
        raise _httpx_429(header="30")

    monkeypatch.setattr(provider, "_request_rows", limited)
    for _ in range(2):
        waits.clear()
        service._call_depth_batch([f"{600000 + i}.SH" for i in range(201)])
        assert waits == [DEPTH_RETRY_WAIT_S]
