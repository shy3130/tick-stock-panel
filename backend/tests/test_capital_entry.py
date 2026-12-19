"""资金起量监控服务测试 — 纯口径分类、扫描/历史接口与监控池持久化。"""
from __future__ import annotations

import math
from datetime import date, timedelta
from types import SimpleNamespace

import polars as pl
import pytest

from app.services import capital_entry, preferences

# ── 合成行情 ──────────────────────────────────────────────

def _frame(rows: list[dict]) -> pl.DataFrame:
    return pl.DataFrame(rows).with_columns(pl.col("date").cast(pl.Date))


def _series(
    symbol: str,
    closes: list[float],
    *,
    volumes: list[float] | None = None,
    amounts: list[float] | None = None,
    highs: list[float] | None = None,
    lows: list[float] | None = None,
) -> list[dict]:
    n = len(closes)
    volumes = volumes or [100.0] * n
    amounts = amounts or [v * 10 for v in volumes]
    highs = highs or [c * 1.01 for c in closes]
    lows = lows or [c * 0.99 for c in closes]
    return [
        {
            "symbol": symbol,
            "date": date(2026, 1, 1) + timedelta(days=i),
            "open": c, "high": h, "low": low, "close": c,
            "volume": v, "amount": a,
        }
        for i, (c, h, low, v, a) in enumerate(zip(closes, highs, lows, volumes, amounts, strict=True))
    ]


def _wave(n: int, amplitude: float = 0.3, period: float = 3.0, base: float = 10.0) -> list[float]:
    return [base + amplitude * math.sin(i / period) for i in range(n)]


def _latest(scored: pl.DataFrame, symbol: str) -> dict:
    row = scored.filter(
        (pl.col("symbol") == symbol) & (pl.col("date") == scored["date"].max())
    ).to_dicts()
    assert row, f"{symbol} 没有最新行"
    return row[0]


# ── 纯口径 ────────────────────────────────────────────────

def test_confirmed_first_new_high_with_volume_band():
    n = 80
    rows = _series("CONF", [*_wave(n - 1), 10.45], volumes=[100.0] * (n - 1) + [200.0])
    row = _latest(capital_entry.classify(_frame(rows)), "CONF")
    assert row["first_new_high"] is True
    assert row["status"] == "confirmed"
    assert row["flags"] == []
    assert row["score"] >= 80


def test_watch_near_high_moderate_volume():
    n = 80
    closes = [*_wave(n - 1, period=2.5), 10.1]
    rows = _series(
        "WATCH", closes,
        volumes=[100.0] * (n - 1) + [150.0],
        highs=[c + 0.02 for c in closes[:-1]] + [10.2],
        lows=[c - 0.02 for c in closes[:-1]] + [9.9],
    )
    row = _latest(capital_entry.classify(_frame(rows)), "WATCH")
    assert row["status"] == "watch"
    assert 0 < row["dist_60d_high"] <= 0.03
    assert row["close_position"] > 0.6
    assert row["above_ma20"] and row["above_ma60"]


def test_amount_ratio_can_confirm_when_volume_flat():
    n = 80
    rows = _series(
        "AMT", [*_wave(n - 1), 10.45],
        volumes=[100.0] * n,
        amounts=[1000.0] * (n - 1) + [2000.0],
    )
    row = _latest(capital_entry.classify(_frame(rows)), "AMT")
    assert row["vol_ratio"] == pytest.approx(1.0, abs=1e-6)
    assert row["amount_ratio"] == pytest.approx(2.0, abs=1e-6)
    assert row["status"] == "confirmed"


def test_veto_volume_spike_over_five():
    n = 80
    rows = _series("SPIKE", [*_wave(n - 1), 10.45], volumes=[100.0] * (n - 1) + [600.0])
    row = _latest(capital_entry.classify(_frame(rows)), "SPIKE")
    assert row["status"] == "vetoed"
    assert "量比>5（一日游）" in row["flags"]


def test_veto_volume_below_ma60():
    n = 80
    closes = [12 - i * 0.03 for i in range(n)]
    rows = _series("BELOW", closes, volumes=[100.0] * (n - 1) + [250.0])
    row = _latest(capital_entry.classify(_frame(rows)), "BELOW")
    assert row["above_ma60"] is False
    assert row["status"] == "vetoed"
    assert "放量且在 MA60 下方" in row["flags"]


def test_veto_boll_upper_break():
    n = 80
    rows = _series("BOLL", [*_wave(n - 1), 11.5], volumes=[100.0] * (n - 1) + [200.0])
    row = _latest(capital_entry.classify(_frame(rows)), "BOLL")
    assert row["status"] == "vetoed"
    assert "突破布林上轨" in row["flags"]


def test_veto_shrink_after_volume():
    n = 80
    closes = [*_wave(n - 1), 10.0]
    volumes = [100.0] * (n - 2) + [220.0, 60.0]
    rows = _series("SHRINK", closes, volumes=volumes)
    row = _latest(capital_entry.classify(_frame(rows)), "SHRINK")
    assert "连续放量后缩量滞涨" in row["flags"]
    assert row["status"] == "vetoed"


def test_pure_volume_is_not_an_entry_signal():
    n = 80
    closes = [8 + i * 0.05 for i in range(60)] + [11 - i * 0.05 for i in range(20)]
    rows = _series("PUREVOL", closes, volumes=[100.0] * (n - 1) + [250.0])
    row = _latest(capital_entry.classify(_frame(rows)), "PUREVOL")
    assert row["status"] == "vetoed"
    assert row["status"] != "confirmed" and row["status"] != "watch"
    assert "纯放量（负 alpha）" in row["flags"]


def test_quiet_stock_has_no_status():
    n = 80
    rows = _series("QUIET", [10.0] * n, volumes=[100.0] * n)
    row = _latest(capital_entry.classify(_frame(rows)), "QUIET")
    assert row["status"] is None


def test_score_orders_confirmed_above_vetoed():
    n = 80
    rows = (
        _series("CONF", [*_wave(n - 1), 10.45], volumes=[100.0] * (n - 1) + [200.0])
        + _series("SPIKE", [*_wave(n - 1), 10.45], volumes=[100.0] * (n - 1) + [600.0])
    )
    scored = capital_entry.classify(_frame(rows))
    assert _latest(scored, "CONF")["score"] > _latest(scored, "SPIKE")["score"]


# ── 扫描 / 历史 / 监控池 ───────────────────────────────────

class _FakeRepo:
    def __init__(self, df: pl.DataFrame):
        self._df = df

    store = SimpleNamespace(data_dir=None)

    def get_enriched_range(self, start, end, columns=None):
        subset = self._df.filter((pl.col("date") >= start) & (pl.col("date") <= end))
        return subset.select(columns or subset.columns)

    def get_enriched_latest(self):
        return self._df.group_by("symbol").last(), self._df["date"].max()

    def get_instruments(self):
        return pl.DataFrame({"symbol": ["CONF", "WATCH"], "name": ["确认股", "起量股"]})

    def get_daily(self, symbol, start, end, columns=None):
        subset = self._df.filter(
            (pl.col("symbol") == symbol) & (pl.col("date") >= start) & (pl.col("date") <= end)
        )
        return subset.select(columns or subset.columns)


@pytest.fixture(autouse=True)
def _isolated_preferences(tmp_path, monkeypatch):
    monkeypatch.setattr(preferences, "_path", lambda: tmp_path / "preferences.json")
    preferences._invalidate_cache()
    yield
    preferences._invalidate_cache()


def _market_frame() -> pl.DataFrame:
    n = 80
    closes = [*_wave(n - 1, period=2.5), 10.1]
    return _frame(
        _series("CONF", [*_wave(n - 1), 10.45], volumes=[100.0] * (n - 1) + [200.0])
        + _series(
            "WATCH", closes,
            volumes=[100.0] * (n - 1) + [150.0],
            highs=[c + 0.02 for c in closes[:-1]] + [10.2],
            lows=[c - 0.02 for c in closes[:-1]] + [9.9],
        )
        + _series("SPIKE", [*_wave(n - 1), 10.45], volumes=[100.0] * (n - 1) + [600.0])
        + _series("QUIET", [10.0] * n)
    )


def test_scan_counts_names_and_latest_date():
    repo = _FakeRepo(_market_frame())
    out = capital_entry.scan(repo)
    assert out["as_of"] == "2026-03-21"
    assert out["counts"] == {"confirmed": 1, "watch": 1, "vetoed": 1}
    by_symbol = {row["symbol"]: row for row in out["rows"]}
    assert by_symbol["CONF"]["name"] == "确认股"
    assert by_symbol["WATCH"]["status_label"] == "疑似起量"
    assert "QUIET" not in by_symbol
    # 默认按综合评分降序
    assert [row["symbol"] for row in out["rows"]][:2] == ["CONF", "WATCH"]


def test_scan_status_filter_and_pool_only():
    repo = _FakeRepo(_market_frame())
    capital_entry.set_watch_pool(["WATCH"])
    out = capital_entry.scan(repo, status="watch")
    assert [row["symbol"] for row in out["rows"]] == ["WATCH"]
    assert out["rows"][0]["in_pool"] is True
    pooled = capital_entry.scan(repo, pool_only=True)
    assert [row["symbol"] for row in pooled["rows"]] == ["WATCH"]


def test_history_returns_only_signal_days():
    repo = _FakeRepo(_market_frame())
    out = capital_entry.history(repo, "CONF", days=120)
    assert out["symbol"] == "CONF" and out["name"] == "确认股"
    assert out["rows"], "应至少返回一个信号日"
    assert all(row["status"] in {"confirmed", "watch", "vetoed"} for row in out["rows"])


def test_watch_pool_persists_in_user_data():
    assert capital_entry.get_watch_pool() == []
    saved = capital_entry.set_watch_pool([" 600000.sh ", "600000.SH", "", "000001.SZ", "X" * 40])
    assert saved == ["600000.SH", "000001.SZ"]
    assert capital_entry.get_watch_pool() == ["600000.SH", "000001.SZ"]
    assert preferences.load()["capital_entry_watch_pool"] == ["600000.SH", "000001.SZ"]
