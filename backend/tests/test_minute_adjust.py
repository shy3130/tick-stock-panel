"""minute_adjust 复权投影 / 基准标记 / 存量迁移 测试。

固定因子样本数值断言 (CONTRIBUTING §9): 除权日前后 ratio、VWAP 一致性、
标记门控 (未迁移行为逐字节不变)、迁移幂等与混合基准收敛。
"""

from datetime import date, datetime, time
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest

from app.services import minute_adjust
from app.tickflow.repository import DataStore, KlineRepository

# 样本: AA 除权日 2026-07-01, ex_factor=1.25 (10送2.5量级);
#       BB 无除权事件。分钟窗口 06-30 (除权前) / 07-01 (除权日)。
AA, BB = "600001.SH", "600002.SH"
EX_DATE = date(2026, 7, 1)
EX_FACTOR = 1.25
RATIO_BEFORE = 1.0 / EX_FACTOR  # 前复权: 除权日前一日价格 * 1/1.25


def _minute_frame(symbol: str, day: date, price: float, rows: int = 3) -> pl.DataFrame:
    base = datetime(day.year, day.month, day.day, 9, 30)
    return pl.DataFrame({
        "symbol": [symbol] * rows,
        "datetime": [base.replace(minute=30 + i) for i in range(rows)],
        "open": [price] * rows,
        "high": [price * 1.01] * rows,
        "low": [price * 0.99] * rows,
        "close": [price] * rows,
        "volume": [100.0] * rows,
        "amount": [price * 100 * 100] * rows,  # volume(手)*100*price → VWAP=price
    })


def _completed_minutes(symbol: str, day: date, price: float) -> pl.DataFrame:
    times = [datetime.combine(day, t) for t in (time(9, 31), time(14, 59), time(15))]
    return _minute_frame(symbol, day, price).with_columns(pl.Series("datetime", times))


def _write_factor_table(data_dir: Path, rows: list[tuple[str, date, float]]) -> None:
    d = data_dir / "adj_factor"
    d.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {"symbol": [r[0] for r in rows], "trade_date": [r[1] for r in rows], "ex_factor": [r[2] for r in rows]},
        schema={"symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64},
    ).write_parquet(d / "all.parquet")


def _write_minute_partition(data_dir: Path, day: date, df: pl.DataFrame, etf: bool = False) -> None:
    root = data_dir / ("kline_etf_minute" if etf else "kline_minute")
    part = root / f"date={day.isoformat()}"
    part.mkdir(parents=True, exist_ok=True)
    df.write_parquet(part / "part.parquet")


def _write_daily_partition(data_dir: Path, day: date, closes: dict[str, float], etf: bool = False) -> None:
    root = data_dir / ("kline_etf_daily" if etf else "kline_daily")
    part = root / f"date={day.isoformat()}"
    part.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": list(closes.keys()),
        "close": list(closes.values()),
    }).write_parquet(part / "part.parquet")


# ================================================================
# 复权投影数学
# ================================================================

def test_apply_adjustment_factor_math(tmp_path):
    """除权日前的价格与 amount * ratio, 除权日起不动; volume 不变。"""
    _write_factor_table(tmp_path, [(AA, EX_DATE, EX_FACTOR)])
    df = pl.concat([_minute_frame(AA, date(2026, 6, 30), 10.0), _minute_frame(AA, EX_DATE, 8.0)])
    out = minute_adjust.apply_minute_adjustment(df, tmp_path, "stock")

    before = out.filter(pl.col("datetime").dt.date() == date(2026, 6, 30))
    after = out.filter(pl.col("datetime").dt.date() == EX_DATE)
    assert abs(before["close"][0] - 10.0 * RATIO_BEFORE) < 1e-9
    assert abs(before["high"][0] - 10.0 * 1.01 * RATIO_BEFORE) < 1e-9
    assert abs(before["amount"][0] - 10.0 * 100 * 100 * RATIO_BEFORE) < 1e-6
    assert before["volume"][0] == 100.0
    assert abs(after["close"][0] - 8.0) < 1e-12
    assert abs(after["amount"][0] - 8.0 * 100 * 100) < 1e-6


def test_apply_adjustment_vwap_consistency(tmp_path):
    """复权后 amount/(volume*100) 与复权 close 同口径 (均价线契约)。"""
    _write_factor_table(tmp_path, [(AA, EX_DATE, EX_FACTOR)])
    df = _minute_frame(AA, date(2026, 6, 30), 10.0)
    out = minute_adjust.apply_minute_adjustment(df, tmp_path, "stock")
    vwap = out["amount"][0] / (out["volume"][0] * 100)
    assert abs(vwap - out["close"][0]) < 1e-9


def test_apply_adjustment_identity_cases(tmp_path):
    """指数恒等 / 无因子表恒等 / 无事件恒等 (fail-open 语义)。"""
    df = _minute_frame(AA, date(2026, 6, 30), 10.0)

    out_index = minute_adjust.apply_minute_adjustment(df, tmp_path, "index")
    assert out_index.equals(df)

    out_no_factors = minute_adjust.apply_minute_adjustment(df, tmp_path, "stock")
    assert out_no_factors.equals(df)

    _write_factor_table(tmp_path, [(BB, EX_DATE, EX_FACTOR)])
    out_no_events = minute_adjust.apply_minute_adjustment(df, tmp_path, "stock")
    assert out_no_events.equals(df)


def test_apply_adjustment_etf_routing(tmp_path):
    """ETF 用 adj_factor_etf 表路由。"""
    etf = "159001.SZ"
    (tmp_path / "adj_factor_etf").mkdir(parents=True)
    pl.DataFrame({
        "symbol": [etf], "trade_date": [EX_DATE], "ex_factor": [EX_FACTOR],
    }, schema={"symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64},
    ).write_parquet(tmp_path / "adj_factor_etf" / "all.parquet")

    df = _minute_frame(etf, date(2026, 6, 30), 10.0)
    out = minute_adjust.apply_minute_adjustment(df, tmp_path, "etf")
    assert abs(out["close"][0] - 10.0 * RATIO_BEFORE) < 1e-9


def test_legacy_chart_vwap_matches_minute_price_without_rewriting_turnover(tmp_path):
    """旧库价格按下载当时的因子复权。不能再用今天的因子复权一次。"""
    day = date(2026, 6, 30)
    _write_factor_table(tmp_path, [(AA, EX_DATE, EX_FACTOR), (AA, date(2026, 9, 1), 2.0)])
    _write_daily_partition(tmp_path, day, {AA: 10.0, BB: 6.0})
    adjusted = _completed_minutes(AA, day, 10.0).with_columns(
        pl.col(c) * RATIO_BEFORE for c in minute_adjust.PRICE_COLS
    )
    original = _completed_minutes(BB, day, 6.0)
    frames = {AA: adjusted, BB: original}
    chart = minute_adjust.chart_vwap_frames(frames, tmp_path, day, "stock")
    assert chart[AA]["vwap_factor"].to_list() == pytest.approx([0.8] * 3)
    assert chart[AA].drop("vwap_factor").equals(adjusted)
    assert chart[BB] is original
    assert "vwap_factor" not in frames[AA].columns

    # 已迁移的库在仓库层对价和额一起投影，不能重复折算。
    minute_adjust.mark_minute_basis_raw(tmp_path)
    assert minute_adjust.chart_vwap_frames(frames, tmp_path, day, "stock") is frames


def test_legacy_chart_vwap_requires_a_reliable_close_and_uses_etf_daily(tmp_path):
    day = date(2026, 6, 30)
    _write_daily_partition(tmp_path, day, {AA: 5.0})
    _write_daily_partition(tmp_path, day, {AA: 10.0, BB: 0.0}, etf=True)
    bars = _completed_minutes(AA, day, 8.0)
    frames = {AA: bars, BB: _completed_minutes(BB, day, 7.0)}
    chart = minute_adjust.chart_vwap_frames(frames, tmp_path, day, "etf")
    assert chart[AA]["vwap_factor"][0] == pytest.approx(0.8)
    assert chart[BB]["vwap_factor"].null_count() == 3
    # 缺 15:00 的部分行情，不能把 14:59 的价格当作收盘价。
    partial = minute_adjust.chart_vwap_frames({AA: bars.head(2)}, tmp_path, day, "etf")[AA]
    assert partial["vwap_factor"].null_count() == 2
    assert minute_adjust.chart_vwap_frames(frames, tmp_path, day, "index") is frames


# ================================================================
# 基准标记与读取门控
# ================================================================

def test_fetch_adjust_param_gated_by_marker(tmp_path):
    assert minute_adjust.minute_fetch_adjust(tmp_path) == "forward"
    minute_adjust.mark_minute_basis_raw(tmp_path)
    assert minute_adjust.minute_fetch_adjust(tmp_path) == "none"
    assert minute_adjust.minute_basis_is_raw(tmp_path) is True


def test_repository_marker_gate(tmp_path):
    """标记未开启 → 读取原样 (旧行为逐字节不变); 开启 → 读取应用投影。"""
    _write_factor_table(tmp_path, [(AA, EX_DATE, EX_FACTOR)])
    raw_day = date(2026, 6, 30)
    _write_minute_partition(tmp_path, raw_day, _minute_frame(AA, raw_day, 10.0))
    repo = KlineRepository(DataStore(tmp_path))

    legacy = repo.get_minute(AA, raw_day)
    assert abs(legacy["close"][0] - 10.0) < 1e-12  # 未迁移: 原始值原样返回

    minute_adjust.mark_minute_basis_raw(tmp_path)
    adjusted = repo.get_minute(AA, raw_day)
    assert abs(adjusted["close"][0] - 10.0 * RATIO_BEFORE) < 1e-9

    # 当日 (因子事件之后) 恒等短路
    today_day = EX_DATE
    _write_minute_partition(tmp_path, today_day, _minute_frame(AA, today_day, 8.0))
    same = repo.get_minute(AA, today_day)
    assert abs(same["close"][0] - 8.0) < 1e-12


# ================================================================
# 存量迁移
# ================================================================

def test_migration_mixed_basis_partitions(tmp_path):
    """前复权存量 → 原始; 原始存量 no-op; 全部成功建标记; 幂等。"""
    _write_factor_table(tmp_path, [(AA, EX_DATE, EX_FACTOR)])
    day = date(2026, 6, 30)
    raw_price = 10.0
    # AA: 旧架构落盘形态 — 价格为"拉取时前复权"(*1/1.25), amount 保持原始 (复权只动价格)
    adjusted_stored = _completed_minutes(AA, day, raw_price).with_columns(
        [pl.col(c) * RATIO_BEFORE for c in ("open", "high", "low", "close")]
    )
    raw_stored = _completed_minutes(BB, day, raw_price)
    _write_minute_partition(tmp_path, day, pl.concat([adjusted_stored, raw_stored]))
    _write_daily_partition(tmp_path, day, {AA: raw_price, BB: raw_price})

    stats = minute_adjust.migrate_minute_to_raw(tmp_path)
    assert stats["failed"] == 0
    assert stats["skipped_incomplete"] == 0
    assert stats["marked"] is True
    assert stats["converted_symbols"] == 1  # 仅 AA
    assert minute_adjust.minute_basis_is_raw(tmp_path) is True

    stored = pl.read_parquet(tmp_path / "kline_minute" / f"date={day.isoformat()}" / "part.parquet")
    aa = stored.filter(pl.col("symbol") == AA)
    bb = stored.filter(pl.col("symbol") == BB)
    assert abs(aa["close"][0] - raw_price) < 1e-9          # 前复权被还原为原始
    assert abs(bb["close"][0] - raw_price) < 1e-12         # 原始 no-op
    assert abs(aa["amount"][0] - raw_price * 100 * 100) < 1e-6  # amount 本就原始, 不动

    # 幂等: 二次运行为 no-op
    stats2 = minute_adjust.migrate_minute_to_raw(tmp_path)
    assert stats2["marked"] is True
    assert stats2["converted_symbols"] == 0


def test_migration_missing_daily_anchor_skipped(tmp_path):
    """无日K锚点的分区跳过且不建标记 (未收敛), 日K补齐后可续跑。"""
    _write_factor_table(tmp_path, [(AA, EX_DATE, EX_FACTOR)])
    day = date(2026, 6, 30)
    _write_minute_partition(tmp_path, day, _completed_minutes(AA, day, 10.0))  # 无日K分区

    stats = minute_adjust.migrate_minute_to_raw(tmp_path)
    assert stats["skipped_no_daily"] == 1
    assert stats["marked"] is False
    assert minute_adjust.minute_basis_is_raw(tmp_path) is False

    # 补齐日K锚点后续跑 → 收敛并标记
    _write_daily_partition(tmp_path, day, {AA: 10.0})
    stats2 = minute_adjust.migrate_minute_to_raw(tmp_path)
    assert stats2["marked"] is True


def test_migration_partial_missing_anchor_not_marked(tmp_path):
    """部分分区缺日K锚点: 其余分区照常换算, 但不建标记; 日K补齐后续跑换算剩余分区并收敛。"""
    _write_factor_table(tmp_path, [(AA, EX_DATE, EX_FACTOR)])
    day1, day2 = date(2026, 6, 29), date(2026, 6, 30)
    raw_price = 10.0
    # 两个分区都是旧架构落盘形态 (拉取时前复权), 日K锚点只有 day1
    for day in (day1, day2):
        _write_minute_partition(
            tmp_path, day,
            _completed_minutes(AA, day, raw_price).with_columns(
                [pl.col(c) * RATIO_BEFORE for c in ("open", "high", "low", "close")]
            ),
        )
    _write_daily_partition(tmp_path, day1, {AA: raw_price})

    stats = minute_adjust.migrate_minute_to_raw(tmp_path)
    assert stats["skipped_no_daily"] == 1
    assert stats["converted_symbols"] == 1
    assert stats["marked"] is False
    assert minute_adjust.minute_basis_is_raw(tmp_path) is False

    # 补齐 day2 日K锚点后续跑 → day2 换算为原始价并建标记
    _write_daily_partition(tmp_path, day2, {AA: raw_price})
    stats2 = minute_adjust.migrate_minute_to_raw(tmp_path)
    assert stats2["marked"] is True
    assert stats2["converted_symbols"] == 1
    stored = pl.read_parquet(tmp_path / "kline_minute" / f"date={day2.isoformat()}" / "part.parquet")
    assert abs(stored["close"][0] - raw_price) < 1e-9
    # 读取投影只复权一次: 除权日前 = 原始价 * 1/1.25
    shown = minute_adjust.apply_minute_adjustment(stored, tmp_path)
    assert abs(shown["close"][0] - raw_price * RATIO_BEFORE) < 1e-9


def test_migration_anchor_out_of_sane_range_rejected(tmp_path):
    """锚点偏离合理界 (数据异常) 不换算, 不产生破坏性写入。"""
    _write_factor_table(tmp_path, [(AA, EX_DATE, EX_FACTOR)])
    day = date(2026, 6, 30)
    # 日K锚点 0.001 vs 分钟 10 → k=10000 超界: 视为异常, 原样保留
    _write_minute_partition(tmp_path, day, _completed_minutes(AA, day, 10.0))
    _write_daily_partition(tmp_path, day, {AA: 0.001})

    stats = minute_adjust.migrate_minute_to_raw(tmp_path)
    assert stats["marked"] is True  # 分区处理完成 (仅未换算), 仍可收敛
    stored = pl.read_parquet(tmp_path / "kline_minute" / f"date={day.isoformat()}" / "part.parquet")
    assert abs(stored["close"][0] - 10.0) < 1e-12


def test_migration_skips_incomplete_intraday_anchors_without_corrupting_prices(tmp_path):
    """未收盘/截断的分钟标的绝不用午盘或开盘价除以全天收盘价误算比例，且阻止提前打标。"""
    day = date(2026, 6, 30)
    cc = "600003.SH"
    # AA: 完整已收盘前复权标的 (8.0 vs raw 10.0) -> 应正常换算为 10.0
    aa_complete = _completed_minutes(AA, day, 10.0).with_columns(
        [pl.col(c) * RATIO_BEFORE for c in ("open", "high", "low", "close")]
    )
    # BB: 仅拉到 09:30..09:32 的截断标的 (开盘价 10.12, 全天收盘 9.57, 无除权) -> 绝不能被误除成 9.57
    bb_truncated = _minute_frame(BB, day, 10.12)
    # CC: 当日停牌/不在日K表中的单根占位 -> 不阻塞收敛
    cc_suspended = _minute_frame(cc, day, 5.0, rows=1)
    _write_minute_partition(tmp_path, day, pl.concat([aa_complete, bb_truncated, cc_suspended]))
    _write_daily_partition(tmp_path, day, {AA: 10.0, BB: 9.57})

    stats = minute_adjust.migrate_minute_to_raw(tmp_path)
    assert stats["failed"] == 0
    assert stats["converted_symbols"] == 1  # 仅 AA
    assert stats["skipped_incomplete"] == 1
    assert stats["incomplete_dates"] == [day.isoformat()]
    assert stats["marked"] is False
    assert minute_adjust.minute_basis_is_raw(tmp_path) is False

    stored = pl.read_parquet(tmp_path / "kline_minute" / f"date={day.isoformat()}" / "part.parquet")
    assert abs(stored.filter(pl.col("symbol") == AA)["close"][0] - 10.0) < 1e-9
    # BB 原价 10.12 完整保留，未被误除成 9.57
    assert abs(stored.filter(pl.col("symbol") == BB)["close"][0] - 10.12) < 1e-12

    # 补齐 BB 收盘分钟后续跑 → BB 已是原价 (no-op)，停牌 CC 不阻断，收敛并创建 .raw_basis 标记
    bb_full = _completed_minutes(BB, day, 9.57)
    aa_now_raw = stored.filter(pl.col("symbol") == AA)
    _write_minute_partition(tmp_path, day, pl.concat([aa_now_raw, bb_full, cc_suspended]))
    stats2 = minute_adjust.migrate_minute_to_raw(tmp_path)
    assert stats2["skipped_incomplete"] == 0
    assert stats2["incomplete_dates"] == []
    assert stats2["marked"] is True
    assert minute_adjust.minute_basis_is_raw(tmp_path) is True


def test_data_status_minute_aggregate_exposes_raw_basis(tmp_path):
    """_safe_aggregate_minute 暴露 raw_basis，与 .raw_basis 标记保持一致。"""
    from types import SimpleNamespace

    from app.api.data import _safe_aggregate_minute

    day = date(2026, 6, 30)
    _write_minute_partition(tmp_path, day, _completed_minutes(AA, day, 10.0))
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))

    before = _safe_aggregate_minute(repo)
    assert before is not None
    assert before["trading_days"] == 1
    assert before["raw_basis"] is False

    minute_adjust.mark_minute_basis_raw(tmp_path)
    after = _safe_aggregate_minute(repo)
    assert after is not None
    assert after["raw_basis"] is True


def test_migration_treats_intraday_today_as_already_raw(tmp_path, monkeypatch):
    """交易日盘中 (当日) 不存在未来除权事件, 跳过锚点换算且不阻塞 .raw_basis 收敛。"""
    past_day = date(2026, 6, 30)
    today = date(2026, 7, 1)
    monkeypatch.setattr("app.market_time.cn_today", lambda: today)
    _write_factor_table(tmp_path, [(AA, today, EX_FACTOR)])
    _write_minute_partition(
        tmp_path, past_day,
        _completed_minutes(AA, past_day, 10.0).with_columns(
            [pl.col(c) * RATIO_BEFORE for c in ("open", "high", "low", "close")]
        ),
    )
    _write_daily_partition(tmp_path, past_day, {AA: 10.0})
    # 当日仅拉到上午 09:32, 且无当日日K分区
    _write_minute_partition(tmp_path, today, _minute_frame(AA, today, 8.0))

    stats = minute_adjust.migrate_minute_to_raw(tmp_path)
    assert stats["converted_symbols"] == 1
    assert stats["skipped_no_daily"] == 0
    assert stats["skipped_incomplete"] == 0
    assert stats["marked"] is True
    assert minute_adjust.minute_basis_is_raw(tmp_path) is True
    today_stored = pl.read_parquet(tmp_path / "kline_minute" / f"date={today.isoformat()}" / "part.parquet")
    assert abs(today_stored["close"][0] - 8.0) < 1e-12


@pytest.mark.parametrize("basis", ["qfq", "hfq"])
def test_etf_liquidity_uses_raw_amount_without_changing_adjusted_amount(tmp_path, basis):
    from tivelo_backtest.research.matrix import LEGACY_PRICE_SCALE

    from app.backtest.minute_replay import MinuteSignalReplayer

    symbol = "159558.SZ"
    day = date(2026, 6, 30)
    bars = _minute_frame(symbol, day, 12)
    _write_minute_partition(tmp_path, day, bars, etf=True)
    factors = tmp_path / "adj_factor_etf"
    factors.mkdir()
    pl.DataFrame({"symbol": [symbol], "trade_date": [EX_DATE], "ex_factor": [3.0]}).write_parquet(
        factors / "all.parquet"
    )
    minute_adjust.mark_minute_basis_raw(tmp_path)
    repo = KlineRepository(DataStore(tmp_path))
    replayer = MinuteSignalReplayer(SimpleNamespace(repo=repo), None)
    panel = pl.DataFrame({"symbol": [symbol], "date": [day], LEGACY_PRICE_SCALE: [2.0]})
    strategy = SimpleNamespace(meta={}, minute_daily_bars=0)

    def read():
        inputs = replayer.inputs(
            strategy, panel=panel, minute_days=[day], params={}, overrides={},
            price_basis=basis, asset_type="etf",
        )
        return inputs["load_day"](day)

    original = read()
    assert "raw_amount" not in original.columns
    strategy.meta["minute_raw_amount"] = True
    history = read()
    assert history.drop("raw_amount").equals(original)
    assert history["raw_amount"].to_list() == bars["amount"].to_list()
    assert history["amount"][0] == pytest.approx(40000 if basis == "qfq" else 240000)


def test_ordered_minute_partition_preserves_evidence_and_exchange_prices(tmp_path):
    """桌面兼容内核使用 64 位分段长度，单日读取、指纹和旧价还原都要可用。"""
    from app.backtest.evidence import fingerprint_frame

    day = date(2026, 6, 30)
    bars = pl.concat([_completed_minutes(AA, day, 5.0), _completed_minutes(BB, day, 20.0)])
    _write_minute_partition(tmp_path, day, bars)
    _write_daily_partition(tmp_path, day, {AA: 10.0, BB: 20.0})
    repo = KlineRepository(DataStore(tmp_path))

    saved = repo.get_persisted_minute_by_dates([BB, AA], [day])
    assert saved.equals(bars)
    evidence = fingerprint_frame(saved)
    assert (evidence["symbols"], evidence["rows"]) == (2, 6)
    assert fingerprint_frame(bars) == fingerprint_frame(bars.reverse())

    decoded = repo.get_minute_for_backtest([BB, AA], [day])
    multiplier = pl.when(pl.col("symbol") == AA).then(2.0).otherwise(1.0)
    expected = bars.with_columns(pl.col("open", "high", "low", "close") * multiplier)
    assert decoded.equals(expected)
    assert fingerprint_frame(decoded)["fields"]["close"] != evidence["fields"]["close"]


def test_backtest_legacy_anchor_and_raw_partitions_use_exchange_prices(tmp_path):
    day = date(2026, 6, 30)
    minute = _completed_minutes(AA, day, 8.)
    _write_minute_partition(tmp_path, day, minute)
    _write_factor_table(tmp_path, [(AA, EX_DATE, EX_FACTOR)])
    _write_daily_partition(tmp_path, day, {AA: 10.})
    repo = KlineRepository(DataStore(tmp_path))
    decoded = repo.get_minute_for_backtest([AA], [day])
    assert decoded["close"].to_list() == [10.]*3
    assert decoded["amount"].to_list() == minute["amount"].to_list()
    _write_minute_partition(tmp_path, day, minute.head(1))
    with pytest.raises(minute_adjust.MinutePriceBasisError, match="收盘锚点"):
        repo.get_minute_for_backtest([AA], [day])
    minute_adjust.mark_minute_basis_raw(tmp_path)
    _write_minute_partition(tmp_path, day, decoded)
    assert repo.get_minute_for_backtest([AA], [day])["close"].to_list() == [10.]*3
    assert repo.get_minute_by_dates([AA], [day])["close"].to_list() == [8.]*3


def test_replay_omits_only_prelisting_sessions_with_zero_turnover(tmp_path):
    before, listing = date(2026, 6, 15), date(2026, 6, 29)
    repo = KlineRepository(DataStore(tmp_path, defer_database=True))
    pl.DataFrame({"symbol": [BB], "listing_date": [listing.isoformat()]}).write_parquet(
        tmp_path / "instruments" / "instruments.parquet"
    )
    traded = _completed_minutes(AA, before, 8.0)
    placeholder = _completed_minutes(BB, before, 15.0).with_columns(
        pl.lit(0.0).alias("volume"), pl.lit(0.0).alias("amount")
    )
    debut = _completed_minutes(BB, listing, 16.0).with_columns(
        pl.Series("volume", [0.0, 100.0, 100.0]), pl.Series("amount", [0.0, 160000.0, 160000.0])
    )
    _write_minute_partition(tmp_path, before, pl.concat([traded, placeholder]))
    _write_daily_partition(tmp_path, before, {AA: 10.0})
    _write_minute_partition(tmp_path, listing, debut)
    _write_daily_partition(tmp_path, listing, {BB: 16.0})

    decoded = repo.get_minute_for_backtest([AA, BB], [before, listing])
    assert decoded["close"].to_list() == [10.0] * 3 + [16.0] * 3
    assert decoded.filter(pl.col("symbol") == BB).equals(debut)
    assert repo.get_minute_for_backtest([BB], [before]).equals(placeholder.clear())
    expected = pl.concat([traded, debut])
    assert repo.get_persisted_minute_by_dates([AA, BB], [before, listing]).equals(expected)
    minute_adjust.mark_minute_basis_raw(tmp_path)
    assert repo.get_minute_for_backtest([AA, BB], [before, listing]).equals(expected)
    assert pl.read_parquet(tmp_path / "kline_minute" / f"date={before}" / "part.parquet").height == 6


@pytest.mark.parametrize(("listing", "volume", "amount"), [
    ("2026-06-15", 0.0, 0.0),
    (None, 0.0, 0.0),
    ("2026-06-29", 1.0, 0.0),
    ("2026-06-29", 0.0, 15.0),
    ("2026-06-29", None, 0.0),
    ("2026-06-29", 0.0, None),
])
def test_legacy_anchor_required_unless_prelisting_and_all_bars_untraded(tmp_path, listing, volume, amount):
    day = date(2026, 6, 15)
    repo = KlineRepository(DataStore(tmp_path, defer_database=True))
    pl.DataFrame({"symbol": [BB], "listing_date": [listing]}, schema_overrides={"listing_date": pl.String}).write_parquet(
        tmp_path / "instruments" / "instruments.parquet"
    )
    bars = _completed_minutes(BB, day, 15.0).with_columns(
        pl.Series("volume", [0.0, volume, 0.0]), pl.Series("amount", [0.0, amount, 0.0])
    )
    _write_minute_partition(tmp_path, day, bars)
    _write_daily_partition(tmp_path, day, {AA: 10.0})

    with pytest.raises(minute_adjust.MinutePriceBasisError, match="缺少可靠原始价格锚点"):
        repo.get_minute_for_backtest([BB], [day])


@pytest.mark.parametrize("asset_type", ["stock", "etf"])
@pytest.mark.parametrize(("rows", "needs_sort"), [
    pytest.param([0, 1, 2, 3, 4, 5], False, id="ordered-per-symbol"),
    pytest.param([0, 1, 2, 5, 4, 3], True, id="one-symbol-out-of-order"),
    pytest.param([0, 1, 2, 3, 3, 4, 5], True, id="duplicate-minute"),
])
def test_legacy_replay_reuses_only_strictly_ordered_closes(tmp_path, monkeypatch, asset_type, rows, needs_sort):
    day = date(2026, 6, 30)
    _write_daily_partition(tmp_path, day, {AA: 10.0, BB: 20.0}, etf=asset_type == "etf")
    # 两只证券按分钟交错，收盘价相同，换算比例不同。
    bars = pl.concat([
        _completed_minutes(AA, day, 5.0).with_columns(pl.Series("close", [4.5, 4.75, 5.0])),
        _completed_minutes(BB, day, 5.0).with_columns(pl.Series("close", [5.5, 5.25, 5.0])),
    ]).sort(["datetime", "symbol"])[rows]
    original = minute_adjust._partition_anchor_ratio
    sorted_parts = []

    def track_sort(part, daily_close):
        sorted_parts.append(part.height)
        return original(part, daily_close)

    monkeypatch.setattr(minute_adjust, "_partition_anchor_ratio", track_sort)
    decoded = minute_adjust.legacy_minutes_at_trade_price(bars, tmp_path, asset_type)
    assert sorted_parts == ([bars.height] if needs_sort else [])
    multiplier = pl.when(pl.col("symbol") == AA).then(2.0).otherwise(4.0)
    expected = bars.with_columns((pl.col(c) * multiplier).alias(c) for c in ("open", "high", "low", "close"))
    assert decoded.equals(expected)
