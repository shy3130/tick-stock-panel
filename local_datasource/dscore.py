# -*- coding: utf-8 -*-
"""local_datasource 共用层：配置 / symbol 标准化 / DuckDB schema / 连接与重试 / sync_log。

只依赖 backend/.venv 已有的包（duckdb / pandas / pyarrow）。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"


# ---------------------------------------------------------------- 配置

def load_config(path: Path | None = None) -> dict:
    cfg = json.loads((path or CONFIG_PATH).read_text(encoding="utf-8"))
    cfg["_base_dir"] = str(BASE_DIR)
    for key in ("data_dir", "vipdoc_dir", "tdx_down_path"):
        if cfg.get(key):
            cfg[key] = os.path.abspath(str(cfg[key]))
    cfg["db_path"] = os.path.join(cfg["data_dir"], cfg.get("db_file", "local.duckdb"))
    return cfg


# ---------------------------------------------------------------- symbol

_SYMBOL_RE = re.compile(r"^(?:(sh|sz|bj)\.?)?(\d{6})(?:\.(sh|sz|bj))?$", re.I)
_EX_MARKET = {"SH": 1, "SZ": 0, "BJ": 2}
# 前缀规则按「长前缀优先」顺序匹配：北交所 92/43/83/87/88 必须先于沪市 9/4。
_PREFIX_RULES = [
    ("92", "BJ"), ("43", "BJ"), ("83", "BJ"), ("87", "BJ"), ("88", "BJ"), ("4", "BJ"), ("8", "BJ"),
    ("68", "SH"), ("60", "SH"), ("69", "SH"), ("50", "SH"), ("51", "SH"), ("52", "SH"),
    ("56", "SH"), ("58", "SH"), ("5", "SH"), ("9", "SH"), ("7", "SH"),
    ("30", "SZ"), ("00", "SZ"), ("12", "SZ"), ("15", "SZ"), ("16", "SZ"), ("18", "SZ"),
    ("1", "SZ"), ("2", "SZ"), ("3", "SZ"),
]


def infer_exchange(code: str) -> str:
    for prefix, ex in _PREFIX_RULES:
        if code.startswith(prefix):
            return ex
    return "SZ"


def normalize_symbol(raw: str) -> str | None:
    """任意输入 -> '000001.SZ'；识别不了返回 None。后缀优先于前缀。"""
    s = str(raw or "").strip().upper().replace(" ", "")
    if not s:
        return None
    m = _SYMBOL_RE.match(s)
    if not m:
        return None
    pre, code, suf = m.group(1), m.group(2), m.group(3)
    ex = suf or pre or infer_exchange(code)
    return f"{code}.{str(ex).upper()}"


def symbol_parts(symbol: str) -> tuple[int, str]:
    """'600519.SH' -> (market, code)。"""
    code, _, ex = symbol.partition(".")
    return _EX_MARKET.get((ex or infer_exchange(code)).upper(), 0), code


def normalize_symbols(raw_list) -> tuple[list[str], list[str]]:
    out, bad = [], []
    for item in raw_list or []:
        sym = normalize_symbol(item if isinstance(item, str) else str(item))
        (out if sym else bad).append(sym or str(item))
    return list(dict.fromkeys(out)), bad


def parse_date_arg(value) -> dt.date | None:
    """接受 '2024-01-01' / '2024-01-01T00:00:00' / '20240101' / date / datetime。"""
    if value in (None, ""):
        return None
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    text = str(value).strip()
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y%m%d"):
        try:
            return dt.datetime.strptime(text[: len(fmt) + 2].strip(), fmt).date()
        except ValueError:
            continue
    try:
        return dt.datetime.fromisoformat(text).date()
    except ValueError:
        return None


# ---------------------------------------------------------------- DuckDB

DDL = """
CREATE TABLE IF NOT EXISTS instruments(
  symbol VARCHAR PRIMARY KEY, code VARCHAR, name VARCHAR, exchange VARCHAR,
  market TINYINT, asset_type VARCHAR, source VARCHAR, updated_at TIMESTAMP);

CREATE TABLE IF NOT EXISTS kline_daily(
  symbol VARCHAR, trade_date DATE, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
  volume DOUBLE, amount DOUBLE, source VARCHAR, synced_at TIMESTAMP,
  PRIMARY KEY(symbol, trade_date));

CREATE TABLE IF NOT EXISTS kline_minute(
  symbol VARCHAR, period VARCHAR, bar_time TIMESTAMP,
  open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, volume DOUBLE, amount DOUBLE,
  source VARCHAR, synced_at TIMESTAMP,
  PRIMARY KEY(symbol, period, bar_time));

-- 全量分钟落盘（/full_minute 修复轮 + 冷启动逐日）：与 kline_minute 隔离，
-- 五端点契约零影响；PK(symbol, period, bar_time) 幂等去重（盘中全天重拉 upsert），
-- trade_date 供按日增量（历史日已落盘不重算，只追加新日）。
CREATE TABLE IF NOT EXISTS kline_minute_full(
  symbol VARCHAR, period VARCHAR, bar_time TIMESTAMP, trade_date DATE,
  open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, volume DOUBLE, amount DOUBLE,
  source VARCHAR, synced_at TIMESTAMP,
  PRIMARY KEY(symbol, period, bar_time));

CREATE TABLE IF NOT EXISTS adj_factor(
  symbol VARCHAR, trade_date DATE, ex_factor DOUBLE, source VARCHAR, synced_at TIMESTAMP,
  PRIMARY KEY(symbol, trade_date));

CREATE TABLE IF NOT EXISTS realtime_snapshot(
  symbol VARCHAR PRIMARY KEY, name VARCHAR, snap_time TIMESTAMP,
  last_price DOUBLE, prev_close DOUBLE, open DOUBLE, high DOUBLE, low DOUBLE,
  volume DOUBLE, amount DOUBLE, change_pct DOUBLE, change_amount DOUBLE,
  amplitude DOUBLE, turnover_rate DOUBLE, market TINYINT, source VARCHAR);

CREATE TABLE IF NOT EXISTS financial_report(
  symbol VARCHAR, report_date DATE,
  eps DOUBLE, eps_deducted DOUBLE, retained_per_share DOUBLE, bvps DOUBLE,
  cap_reserve_per_share DOUBLE, roe DOUBLE, ocf_per_share DOUBLE,
  revenue DOUBLE, operating_cost DOUBLE, net_profit DOUBLE, net_profit_attrib DOUBLE,
  total_assets DOUBLE, total_liab DOUBLE, equity DOUBLE, cash DOUBLE,
  ocf_net DOUBLE, icf_net DOUBLE, fcf_net DOUBLE,
  source VARCHAR, synced_at TIMESTAMP,
  PRIMARY KEY(symbol, report_date));

CREATE TABLE IF NOT EXISTS share_capital(
  symbol VARCHAR, report_date DATE, total_share DOUBLE, float_share DOUBLE,
  source VARCHAR, synced_at TIMESTAMP,
  PRIMARY KEY(symbol, report_date));

CREATE TABLE IF NOT EXISTS sync_log(
  seq BIGINT PRIMARY KEY, ts TIMESTAMP, dataset VARCHAR, source VARCHAR,
  status VARCHAR, rows INTEGER, seconds DOUBLE, message VARCHAR);

CREATE SEQUENCE IF NOT EXISTS sync_log_seq START 1;

CREATE MACRO IF NOT EXISTS src_prio(s) AS CASE s
  WHEN 'vipdoc' THEN 4 WHEN 'tdx_down' THEN 3 WHEN 'ths' THEN 2 WHEN 'wind' THEN 1 ELSE 0 END;

-- 同花顺快照：独立表。/realtime 契约仍只读 realtime_snapshot（tdx_down 全市场，唯一实时源），
-- ths 侧作为备源/交叉校验入独立表，避免部分失败的 ths 行污染 tickflow 契约（DESIGN §3）。
CREATE TABLE IF NOT EXISTS ths_snapshot(
  symbol VARCHAR PRIMARY KEY, ths_code VARCHAR, name VARCHAR, snap_time TIMESTAMP,
  last_price DOUBLE, prev_close DOUBLE, open DOUBLE, high DOUBLE, low DOUBLE,
  volume DOUBLE, amount DOUBLE, change_pct DOUBLE, limit_up DOUBLE, limit_down DOUBLE,
  source VARCHAR, synced_at TIMESTAMP);

CREATE TABLE IF NOT EXISTS ths_concept(
  concept_code VARCHAR PRIMARY KEY, concept_name VARCHAR, parent_code VARCHAR, depth TINYINT,
  degree VARCHAR, concept_degree VARCHAR, market_id VARCHAR, source VARCHAR, synced_at TIMESTAMP);

CREATE TABLE IF NOT EXISTS wind_lhb(
  trade_date DATE, symbol VARCHAR, name VARCHAR, chg_pct DOUBLE, seats VARCHAR,
  on_bill_num INTEGER, source VARCHAR, synced_at TIMESTAMP,
  PRIMARY KEY(trade_date, symbol));

CREATE TABLE IF NOT EXISTS wind_calendar(
  trade_date DATE PRIMARY KEY, source VARCHAR, synced_at TIMESTAMP);

CREATE TABLE IF NOT EXISTS wind_stockcheck(
  trade_date DATE, symbol VARCHAR, report_date DATE, payload JSON,
  source VARCHAR, synced_at TIMESTAMP, PRIMARY KEY(trade_date, symbol));

CREATE TABLE IF NOT EXISTS wind_forecast(
  trade_date DATE, symbol VARCHAR, name VARCHAR, report_year VARCHAR, report_period VARCHAR,
  pre_alert_type VARCHAR, net_profit_range VARCHAR, net_profit_changing VARCHAR,
  growth_lower_pct DOUBLE, growth_upper_pct DOUBLE, alert_date DATE, prepare_date DATE,
  source VARCHAR, synced_at TIMESTAMP, PRIMARY KEY(trade_date, symbol));

-- 留位表：0102001 复盘/资金流 = 账号权益死锁（wmstock_api.md §9.6/§9.8 终审），不写取数代码。
CREATE TABLE IF NOT EXISTS wind_moneyflow(
  trade_date DATE, symbol VARCHAR, money_type VARCHAR, net_inflow DOUBLE,
  source VARCHAR, synced_at TIMESTAMP, PRIMARY KEY(trade_date, symbol, money_type));
"""


def connect_read(cfg: dict, retries: int | None = None):
    """只读短连接（每次请求用完即关，见 DESIGN §0 文件锁实测）。"""
    import duckdb

    attempts = retries if retries is not None else int(cfg.get("request", {}).get("db_retry", 3))
    last = None
    for i in range(max(1, attempts)):
        try:
            return duckdb.connect(cfg["db_path"], read_only=True)
        except Exception as e:  # noqa: BLE000
            last = e
            # 30 秒一次的实时快照写库会让只读连接短时间打不开 (Windows 文件锁), 退避上限 0.3s
            time.sleep(min(0.05 * (2**i), 0.3))
    raise RuntimeError(f"db busy: {last}")


def connect_write(cfg: dict, retries: int = 20, wait: float = 0.5):
    import duckdb

    Path(cfg["data_dir"]).mkdir(parents=True, exist_ok=True)
    last = None
    for i in range(max(1, retries)):
        try:
            conn = duckdb.connect(cfg["db_path"])
            conn.execute(DDL)
            return conn
        except Exception as e:  # noqa: BLE000
            last = e
            if not _is_lock_error(e):        # 真错误（SQL/权限）立刻抛出，不空转
                raise
            time.sleep(wait)
    raise RuntimeError(f"无法获得写锁（{retries} 次重试）: {last}")


def _is_lock_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return "lock" in text or "being used" in text or "正在使用" in text or "another process" in text


def log_sync(conn, dataset: str, source: str, status: str, rows: int, seconds: float, message: str = "") -> None:
    conn.execute(
        "INSERT INTO sync_log SELECT nextval('sync_log_seq'), now(), ?, ?, ?, ?, ?, ?",
        [dataset, source, status, int(rows or 0), round(float(seconds or 0), 3), (message or "")[:2000]],
    ).fetchall()  # 必须消费结果：未 fetch 的 INSERT + 后续 SELECT/fetch 会让 register 报 ResourceInUse（实测复现）


# ---------------------------------------------------------------- 输出整形

def clean(value):
    """numpy / Decimal -> JSON 可序列化；NaN/Inf -> None（不编造成 0）。"""
    import math

    if value is None:
        return None
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    if hasattr(value, "item"):
        value = value.item()
    if isinstance(value, float):
        return None if (math.isnan(value) or math.isinf(value)) else round(value, 6)
    if isinstance(value, bytes):
        return value.decode("utf-8", "ignore")
    return value
