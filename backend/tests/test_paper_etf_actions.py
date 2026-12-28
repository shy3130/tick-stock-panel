"""ETF 模拟盘按登记权益记账。日期、资金与持仓全部隔离。"""

from datetime import date

import polars as pl
import pytest

from app.services import etf_distributions, etf_sync
from app.strategy import paper


def trade(root, monkeypatch, symbol, day, side, qty, price):
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    order, error = paper.create_order(
        root, symbol, side, qty=qty, ref_price=price, asset_type="etf"
    )
    assert not error
    assert paper._fill_order(root, order, price, str(day))


def factor(root, symbol, day, value):
    path = root / "adj_factor_etf/all.parquet"
    path.parent.mkdir(exist_ok=True)
    pl.DataFrame([dict(symbol=symbol, trade_date=day, ex_factor=value)]).write_parquet(path)


@pytest.mark.parametrize("case", ["hold", "sold", "new", "add"])
def test_cash_dividend_registered_once_payable_after_sale(tmp_path, monkeypatch, case):
    symbol = "159399.SZ"
    record, ex, pay = date(2026, 12, 15), date(2026, 12, 16), date(2026, 12, 18)
    row = dict(record_date=record, ex_date=ex, payment_date=pay, dividend="0.0033")
    monkeypatch.setattr(etf_distributions, "fund_history", lambda _: [row])
    monkeypatch.setenv("TSP_ETF_AUTHORIZED_SOURCES", "eastmoney")
    etf_sync.configure(tmp_path, etf_sync.Config(allow_network=True, actions_source="eastmoney"))
    etf_distributions.sync_history(tmp_path, symbol, record)
    factor(tmp_path, symbol, ex, 0.946 / (0.946 - 0.0033))
    paper.create_account(tmp_path, 300000, commission_pct=0, slippage_bps=0)
    if case != "new":
        trade(tmp_path, monkeypatch, symbol, record, "buy", 106200, 0.941)
    if case != "hold":
        trade(tmp_path, monkeypatch, symbol, ex, "sell" if case == "sold" else "buy", 106200, 0.942)
    cash = paper.get_account(tmp_path)["cash"]
    due = 350.46 if case != "new" else 0
    for _ in range(2):
        paper.settle_day(tmp_path, str(ex))
        ov = paper.overview(tmp_path, {symbol: 0.942})
        assert ov["cash"] == cash and ov.get("receivable", 0) == due
        assert ov["total"] == round(cash + ov["market_value"] + due, 2)
        nav = paper.daily_nav(tmp_path, str(ex), {symbol: 0.942})
        assert nav["nav"] == ov["total"]
    if case == "sold":
        # 模拟盘即使费率为零，仍逐笔收最低佣金 5 元。
        assert paper.round_trips(tmp_path)[0]["pnl"] == 446.66
    for _ in range(2):
        paper.settle_day(tmp_path, str(pay))
        paper.rebuild_positions(tmp_path)
        positions, amount = paper.replay_positions(tmp_path)
        assert amount == round(cash + due, 2)
        assert positions[symbol]["qty"] == (
            0 if case == "sold" else 212400 if case == "add" else 106200
        )
        assert not paper.get_account(tmp_path)["receivable"]
    assert sum(f["kind"] == "dividend_payment" for f in paper.load_fills(tmp_path)) == (
        case != "new"
    )
    histories = paper.nav_histories(tmp_path, ["default"])["default"]
    assert histories[0].get("receivable", 0) == due and not histories[-1].get("receivable")


def test_split_at_account_level_before_sale_odd_units_and_ledger_replay(tmp_path, monkeypatch):
    s = "510100.SH"
    record, ex = date(2025, 3, 7), date(2025, 3, 10)
    monkeypatch.setattr(
        etf_distributions,
        "fund_history",
        lambda _: [
            dict(record_date=record, quantity_ratio="0.4972"),
        ],
    )
    monkeypatch.setenv("TSP_ETF_AUTHORIZED_SOURCES", "eastmoney")
    etf_sync.configure(tmp_path, etf_sync.Config(allow_network=True, actions_source="eastmoney"))
    etf_distributions.sync_history(tmp_path, s, record)
    paper.create_account(tmp_path, 100000, commission_pct=0, slippage_bps=0)
    for qty in (21600, 21600):
        trade(tmp_path, monkeypatch, s, record, "buy", qty, 1.333)
    monkeypatch.setattr(paper, "cn_today", lambda: ex)
    _, error = paper.create_order(tmp_path, s, "sell", qty=79, asset_type="etf")
    assert error
    assert paper.load_positions(tmp_path)[s]["qty"] == 21479
    trade(tmp_path, monkeypatch, s, ex, "sell", 21479, 2.680)
    for _ in range(2):
        paper.settle_day(tmp_path, str(ex))
        assert paper.rebuild_positions(tmp_path)[s]["qty"] == 0
        assert paper.get_account(tmp_path)["cash"] == 99963.12
        assert sum(t["qty"] for t in paper.round_trips(tmp_path)) == 21479
        assert sum(t["pnl"] for t in paper.round_trips(tmp_path)) == pytest.approx(-36.88)


def test_unidentified_factor_cannot_resize_etf(tmp_path, monkeypatch):
    s, day = "510300.SH", date(2026, 1, 6)
    paper.create_account(tmp_path, 100000)
    trade(tmp_path, monkeypatch, s, date(2026, 1, 5), "buy", 1000, 4)
    factor(tmp_path, s, day, 1.05)
    with pytest.raises(ValueError, match="只有复权因子"):
        paper.settle_day(tmp_path, str(day))
    assert paper.replay_positions(tmp_path)[0][s]["qty"] == 1000
    assert len(paper.load_fills(tmp_path)) == 1


def test_opening_quote_applies_split_once_without_pending_order(tmp_path, monkeypatch):
    s = "510100.SH"
    record, ex = date(2025, 3, 7), date(2025, 3, 10)
    monkeypatch.setattr(
        etf_distributions,
        "fund_history",
        lambda _: [
            dict(record_date=record, quantity_ratio="0.4972"),
        ],
    )
    monkeypatch.setenv("TSP_ETF_AUTHORIZED_SOURCES", "eastmoney")
    etf_sync.configure(tmp_path, etf_sync.Config(allow_network=True, actions_source="eastmoney"))
    etf_distributions.sync_history(tmp_path, s, record)
    paper.create_account(tmp_path, 100000, commission_pct=0, slippage_bps=0)
    trade(tmp_path, monkeypatch, s, record, "buy", 43200, 1.333)
    monkeypatch.setattr(paper, "cn_today", lambda: ex)
    for _ in range(2):
        assert not paper.evaluate_intraday(tmp_path, {s: 2.68}, quote_times={s: 1741570200000})
        assert paper.load_positions(tmp_path)[s]["qty"] == 21479
    assert not paper.settle_day(tmp_path, str(ex))["corp_actions"]
    assert len(paper.load_fills(tmp_path)) == 2


def test_new_buyer_on_reverse_split_uses_adjusted_price_only(tmp_path, monkeypatch):
    s, ex = "510100.SH", date(2025, 3, 10)
    paper.create_account(tmp_path, 100000, commission_pct=0, slippage_bps=0)
    factor(tmp_path, s, ex, 0.49719902)
    monkeypatch.setattr(paper, "_prev_close", lambda *args: 1.333)
    trade(tmp_path, monkeypatch, s, ex, "buy", 1000, 2.68)
    assert not paper.settle_day(tmp_path, str(ex))["corp_actions"]
    assert paper.load_positions(tmp_path)[s]["qty"] == 1000


def test_late_dividend_after_sale_is_apportioned_to_registered_lots_in_cents():
    s = "159399.SZ"
    buy = dict(symbol=s, side="buy", date="2026-12-15", qty=100, price=1)
    sell = dict(symbol=s, side="sell", date="2026-12-16", qty=300, price=1)
    late = dict(
        symbol=s,
        date=sell["date"],
        kind="corp_action",
        qty_before=300,
        qty_after=300,
        dividend=0.01,
    )
    rounds, remaining = paper._fifo([buy, buy, buy, sell, {**buy, "date": sell["date"]}, late])
    assert sum(r["pnl"] for r in rounds) == 0.01
    assert not remaining[s][0].get("income")
