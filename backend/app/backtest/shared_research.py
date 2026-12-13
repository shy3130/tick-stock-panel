"""Detect shared research support in retained desktop engine versions."""

from importlib.util import find_spec

# Detect the capability without swallowing import errors from a broken installation.
HAS_SHARED_RESEARCH = find_spec("tivelo_backtest.research.factor_metrics") is not None
