"""Scalar validation shared by stock depth providers and the sealing service."""
from __future__ import annotations

import math
from typing import Any


def depth_number(value: Any) -> float | None:
    """Preserve finite numeric values, including fractional lots and true zeros."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def depth_volume(value: Any) -> float | None:
    """Invalid order sizes are unknown. Zero has a distinct meaning at a price limit."""
    number = depth_number(value)
    return number if number is not None and number >= 0 else None
