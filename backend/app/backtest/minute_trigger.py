"""分钟级成交回放的参考价计算 — 直接复用独立引擎 ``tivelo_backtest.research.minute_trigger``。"""
from __future__ import annotations

from tivelo_backtest.research.minute_trigger import (
    MINUTE_EXIT_TRIGGER_SIGNALS as MINUTE_EXIT_TRIGGER_SIGNALS,
)
from tivelo_backtest.research.minute_trigger import (
    build_minute_entry_reference as build_minute_entry_reference,
)
from tivelo_backtest.research.minute_trigger import (
    build_minute_exit_reference as build_minute_exit_reference,
)
from tivelo_backtest.research.minute_trigger import (
    unsupported_minute_exit_signals as unsupported_minute_exit_signals,
)
