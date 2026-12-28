from datetime import date

import polars as pl
import pytest

from app.custom.assistant import tools
from app.services import financial_analyzer, stock_analyzer
from app.services import financial_sync as fs
from app.services.financial_versions import ReportConflictError, select_reports


def _rows():
    return pl.DataFrame({
        "symbol": ["001299.SZ"] * 5,
        "period_end": ["2024-03-31", "2024-03-31", "2023-12-31", "2023-09-30", "2023-06-30"],
        "announce_date": ["2024-04-28", "2024-08-27", "2024-04-03", "2023-10-30", "2023-08-30"],
        "income": [10, -20, 7, 8, 9],
        "eps": [1, None, 3, 4, 5],
    })


def test_full_then_incremental_preserves_versions_and_rejects_conflicts(tmp_path, monkeypatch):
    source = _rows()
    symbol = "001299.SZ"
    table = "income"
    monkeypatch.setattr(fs, "_fetch_table", lambda *a, **k: pl.concat([source, source.head(1)]))
    for _ in range(2):
        assert fs._sync_history_table_for_symbols(table, [symbol], tmp_path, None) == 5
    raw = fs.get_financial_df(tmp_path, table)
    before = select_reports(raw, symbol, table, 1, as_of=date(2024, 8, 26))
    assert before["income"].item() == 10
    first = financial_analyzer._load_stock_financials(tmp_path, symbol)[table]
    assert len(first) == 4
    assert first[0]["income"] == -20 and first[0]["eps"] is None
    assert first[0]["restated"] and first[0]["versions_available"] == 2
    assert first[0]["selected_announce_date"] == "2024-08-27"
    assert stock_analyzer._load_financials(tmp_path, symbol)[table] == first[:2]
    ctx = tools.ToolContext.build(data_dir=tmp_path)
    args = {"symbol": symbol, "table": table, "as_of": "2024-08-26"}
    assert tools._get_financials(args, ctx)["rows"][-1]["income"] == 10
    conflict = source.slice(1, 1).with_columns(pl.lit(88, dtype=pl.Int64).alias("income"))
    with pytest.raises(ReportConflictError, match="公告版本冲突"):
        select_reports(pl.concat([source, conflict]), symbol, table, 1)


def test_wide_income_table_keeps_version_metadata_in_assistant(tmp_path):
    wide = _rows().with_columns(*[pl.lit(i).alias(f"metric_{i}") for i in range(70)])
    fs._write_table("income", wide, tmp_path)
    ctx = tools.ToolContext.build(data_dir=tmp_path)
    result = tools._get_financials({"symbol": "001299.SZ", "table": "income", "periods": 1}, ctx)
    row = result["rows"][0]
    assert row["selected_announce_date"] == "2024-08-27" and row["restated"]
    assert row["versions_available"] == 2


def test_no_future_or_invalid_announcement_and_legacy_dates():
    df = _rows().with_columns(pl.col("period_end").str.to_date(), pl.col("announce_date").str.to_date())
    assert select_reports(df, "001299.SZ", "income", 1, as_of=date(2023, 8, 29)).is_empty()
    nulls = df.with_columns(pl.lit(None).alias("announce_date"))
    assert select_reports(nulls, "001299.SZ", "income", 1).is_empty()
    assert select_reports(df.drop("announce_date"), "001299.SZ", "income", 2, as_of=date(2024, 9, 1)).is_empty()
