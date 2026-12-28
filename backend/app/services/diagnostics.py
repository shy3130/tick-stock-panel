"""对错误描述做保守过滤，不把凭证、请求地址和本机路径带入日志或模型上下文。"""

import re

_PRIVATE_DETAIL = re.compile(
    r"://|\bbearer\s|authorization|\bsk-[a-z0-9_-]{8,}|"
    r"""(?:api[ _-]?key|token|secret|password|cookie|signature|key)["']?\s*[:=]|"""
    r"/Users/|/home/|/private/|[a-z]:\\",
    re.IGNORECASE,
)


def sensitive_diagnostic(text: str) -> bool:
    return bool(_PRIVATE_DETAIL.search(text))
