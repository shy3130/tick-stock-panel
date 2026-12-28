"""工作台 ETF 规则。交易所历史与用户覆盖文件隔离，撮合路径不联网。"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from threading import RLock

from tivelo_market_cn.etf_rules import (
    ETF_PATTERN,
    ETFRule,
    ETFRules,
    ExchangeHistory,
    is_etf_symbol,
    load_etf_rules,
    tick_price,
)

__all__ = ["ETF_PATTERN", "ETFRule", "ETFRules", "etf_rules", "is_etf_symbol", "tick_price"]

logger = logging.getLogger(__name__)
HISTORY_FILE = "etf_exchange_history.json"
_lock = RLock()
_pinned: ContextVar[ETFRules | None] = ContextVar("etf_rules_snapshot", default=None)


@contextmanager
def pin_etf_rules():
    """保证同一次矩阵构建用同一个版本算缓存指纹、涨跌幅和涨跌停。"""
    token = _pinned.set(etf_rules())
    try:
        yield
    finally:
        _pinned.reset(token)


def etf_rules(data_dir: Path | None = None) -> ETFRules:
    if data_dir is None:
        if (pinned := _pinned.get()) is not None:
            return pinned
        from app.config import settings

        data_dir = settings.data_dir
    with _lock:
        return _load(Path(data_dir))


def invalidate_etf_rules() -> None:
    with _lock:
        _load.cache_clear()


@lru_cache(maxsize=16)
def _load(root: Path) -> ETFRules:
    history = None
    path = root / HISTORY_FILE
    try:
        history = ExchangeHistory.model_validate_json(path.read_bytes())
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        logger.error("交易所 ETF 历史文件 %s 无法读取，回退内置名单：%s", path, exc)

    path = root / "etf_trading_rules.json"
    try:
        return load_etf_rules(history=history, overrides=path.read_bytes())
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        logger.error("ETF 交易规则文件 %s 读取失败，本次使用内置名单及交易所更新：%s", path, exc)
    return load_etf_rules(history=history)
