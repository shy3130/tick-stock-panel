"""查询参数凭据不得出现在请求失败日志里 (#602 复核阻断项)。

覆盖: 请求异常文本、重试与上层隔离日志、自定义鉴权参数名。
"""
from __future__ import annotations

import logging

import httpx
import pytest
from tivelo_data._http_request import redact_text, redact_url
from tivelo_data.http.client import CheckedHTTPClient
from tivelo_data.http.config import AuthConfig, CustomSourceConfig, DatasetConfig

SECRET = "s3cr3t-query-token-value"
SOURCE_URL = "https://quote.example/api/daily"


def _config(*, param: str = "key") -> CustomSourceConfig:
    return CustomSourceConfig(
        name="tdxapi",
        display_name="自建行情",
        auth=AuthConfig(type="query", token_env="TDX_TOKEN", param=param),
        datasets={
            "daily": DatasetConfig(url=SOURCE_URL, response_path="data", batch=100, rpm=600),
        },
    )


def _client(handler) -> CheckedHTTPClient:
    client = CheckedHTTPClient(_config(), lambda env: SECRET)
    client._client = httpx.Client(transport=httpx.MockTransport(handler))
    return client


def test_redact_url_masks_userinfo_and_known_query_keys():
    url = "https://user:pw@host/api?token=abc&api_key=def&symbols=000001.SZ&start=2026-01-01"
    out = redact_url(url)
    assert "abc" not in out and "def" not in out and "pw" not in out
    # 非敏感参数保留, 便于定位是哪次请求
    assert "symbols=000001.SZ" in out and "start=2026-01-01" in out


def test_redact_url_masks_custom_auth_param():
    assert "abc" not in redact_url(f"{SOURCE_URL}?ak=abc", extra_keys=("ak",))


def test_redact_text_rewrites_embedded_urls():
    message = (
        "Client error '403 Forbidden' for url "
        f"'{SOURCE_URL}?key={SECRET}&symbols=000001.SZ'"
    )
    out = redact_text(message, ("key",))
    assert SECRET not in out
    assert "403 Forbidden" in out and SOURCE_URL in out


def test_http_failure_raises_redacted_exception(caplog):
    """异常文本仍能定位数据源与状态码, 但不含密钥原值。"""
    client = _client(lambda request: httpx.Response(403, json={"detail": "forbidden"}))

    with (
        caplog.at_level(logging.DEBUG),
        pytest.raises(httpx.HTTPStatusError) as excinfo,
    ):
        client._request_rows(client._dataset("daily"), symbols=["000001.SZ"])

    blob = str(excinfo.value) + caplog.text
    assert SECRET not in blob
    assert "403" in str(excinfo.value)
    assert "quote.example" in str(excinfo.value)


def test_connect_error_raises_redacted_exception():
    def boom(request):
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

    client = _client(boom)
    with pytest.raises(httpx.RequestError) as excinfo:
        client._request_rows(client._dataset("daily"), symbols=["000001.SZ"])
    assert SECRET not in str(excinfo.value)


def test_provider_batch_failure_log_has_no_credential(caplog, monkeypatch):
    """上层隔离日志 (custom daily: batch failed) 同样不含密钥。"""
    from app.data_providers.custom.provider import GenericHTTPProvider

    provider = GenericHTTPProvider(_config())
    provider._client = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(500, json={}))
    )
    monkeypatch.setattr(
        "app.data_providers.custom.provider.sleep_between_batches", lambda *a, **k: None
    )

    with caplog.at_level(logging.WARNING):
        frame = provider.get_daily(["000001.SZ"], None, None)

    assert frame.is_empty()
    assert "custom daily" in caplog.text  # 仍能定位数据源与失败批次
    assert SECRET not in caplog.text
