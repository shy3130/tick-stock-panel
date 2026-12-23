"""Shared rate-limit parsing, credential redaction and scoped logging for HTTP requests."""

import logging
import math
import re
import threading
from collections.abc import Iterable
from contextlib import contextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# 查询参数式鉴权 (auth.type=query) 的参数名不固定, 由调用方通过 extra_keys 补充;
# 这里覆盖常见命名, 避免调用方漏传时把密钥原值写进日志。
SENSITIVE_QUERY_KEYS = frozenset({
    "token", "access_token", "refresh_token", "api_key", "apikey", "api-key",
    "key", "secret", "client_secret", "password", "passwd", "auth",
    "sig", "signature", "credential", "ticket",
})

REDACTED = "***"
_URL_PATTERN = re.compile(r"https?://[^\s'\"<>()]+")


def redact_url(url: str, extra_keys: Iterable[str] = ()) -> str:
    """把 URL 中的凭据替换成 ``***``: userinfo 与敏感 query 值。

    非敏感 query (symbols/start/end 等) 保留, 便于定位是哪个数据源、哪次请求出错。
    """
    sensitive = SENSITIVE_QUERY_KEYS | {k.lower() for k in extra_keys if k}
    try:
        parts = urlsplit(str(url))
    except ValueError:
        return "<unparsable-url>"
    netloc = parts.netloc
    if "@" in netloc:  # user:password@host
        netloc = f"{REDACTED}@{netloc.rsplit('@', 1)[1]}"
    if not parts.query:
        return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    redacted = [(k, REDACTED if k.lower() in sensitive else v) for k, v in pairs]
    return urlunsplit((parts.scheme, netloc, parts.path, urlencode(redacted), parts.fragment))


def redact_text(text: str, extra_keys: Iterable[str] = ()) -> str:
    """把任意文本中出现的 http(s) URL 脱敏 (异常消息里通常内嵌完整 URL)。"""
    keys = tuple(extra_keys)
    return _URL_PATTERN.sub(lambda m: redact_url(m.group(0), keys), str(text))


def retry_after(value: str) -> float | None:
    try:
        seconds = float(value)
    except ValueError:
        try:
            at = parsedate_to_datetime(value)
            if at.tzinfo is None:
                return None
            seconds = max(0.0, (at - datetime.now(UTC)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


@contextmanager
def checked_request_logging():
    # HTTPX logs the entire URL at INFO. Other concurrent callers keep their own logs.
    caller = threading.get_ident()
    transport_log = logging.getLogger("httpx")

    def other_thread(record):
        return record.thread != caller

    transport_log.addFilter(other_thread)
    try:
        yield
    finally:
        transport_log.removeFilter(other_thread)
