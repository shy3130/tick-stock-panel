from __future__ import annotations

import polars as pl

from app.services.stock_analyzer import _resolve_symbol


def test_bare_stock_symbol_resolves_by_instruments_code() -> None:
    repo = type("Repo", (), {
        "get_instruments": lambda self: pl.DataFrame({
            "symbol": ["000711.SZ", "000712.SZ"], "code": ["000711", "000712"]
        }),
    })()
    assert _resolve_symbol(repo, "000711") == "000711.SZ"
    assert _resolve_symbol(repo, "000711.SZ") == "000711.SZ"
