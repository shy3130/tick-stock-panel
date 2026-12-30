"""本地交易日历 — 从 local_datasource DuckDB 日K实际日期集合取交易日。

平台后端对 :3021 同库做只读直连 (该服务每请求短连接, 允许多只读进程并发;
LOCAL_DATASOURCE_DB 可覆盖文件路径)。取不到一律返回 None / 空集合, 调用方
回退周几近似 — 不编造交易日。

两个口径:
  - duckdb_trading_days(): 权威交易日集合 (kline_daily 的 distinct trade_date,
    剔除「瘦日」: 行数不足邻域中位数 20% 的日期, 见 _THIN_DAY_RATIO)。
    进程内 TTL 缓存 + 失败沿用上次结果 (stale-while-error): 节假日表近乎不变,
    陈旧日历远好于退回工作日近似 (长假期内误报会让门禁反复死锁)。
  - partition_trading_days(): 平台自有日K parquet 分区日期 (= 本地已知交易日),
    供历史回补等「只关心本地有哪些日」的场景。
"""
from __future__ import annotations

import logging
import re
import threading
import time
from datetime import date
from pathlib import Path

logger = logging.getLogger(__name__)

# 只读查询 TTL: 日历变化极稀疏, 成功/失败结论统一 30 分钟复取
_CAL_TTL_S = 1800.0
_CAL_LOCK = threading.Lock()
_CAL: tuple[float, set[date] | None] = (0.0, None)

# 瘦日阈值: 某天行数不足「前后各 10 个交易日行数中位数」的 20% → 视为非交易日。
# 源端个别标的会在休市日留下占位 K 线 (例: 2026-10-07 国庆假期仍有 57 行 16xxxx
# 的 close=10/volume=0 无效记录), 只按 distinct 日期取日历会把休市日当交易日 →
# 完整性自检永远报该日缺失、修补又拉不到数据 → 数据门禁 409 死锁。
# 用邻域中位数而非全局阈值: 早期年份全市场只有十几只票 (逐日 15~18 行), 全局阈值
# 会把它们整段误删。
_THIN_DAY_RATIO = 0.2
_THIN_DAY_SQL = f"""
SELECT trade_date FROM (
    SELECT trade_date,
           count(*) AS day_rows,
           median(count(*)) OVER (
               ORDER BY trade_date ROWS BETWEEN 10 PRECEDING AND 10 FOLLOWING
           ) AS neighbour_rows
    FROM kline_daily
    GROUP BY 1
)
WHERE day_rows >= neighbour_rows * {_THIN_DAY_RATIO}
"""

_DATE_DIR_RE = re.compile(r"^date=(\d{4}-\d{2}-\d{2})$")


def duckdb_trading_days() -> set[date] | None:
    """本地 DuckDB 日K的实际交易日集合; 从未取到过 → None (调用方回退周几近似)。

    只读直连 local_datasource 库 (同 :3021 服务数据)。库文件缺失 / 被写入方
    独占 / 查询失败 → None, 不抛异常 (日历只是优化, 不是主流程依赖)。
    线程安全 (实时门禁 / 完整性自检 / 修复管道共用)。
    """
    now = time.monotonic()
    global _CAL
    with _CAL_LOCK:
        fetched_at, cached = _CAL
        if now - fetched_at < _CAL_TTL_S:
            return cached
    fetched: set[date] | None = None
    try:
        from app.config import settings

        path = Path(settings.local_datasource_db)
        if path.exists():
            import duckdb

            con = duckdb.connect(str(path), read_only=True)
            try:
                rows = con.execute(_THIN_DAY_SQL).fetchall()
                fetched = {
                    v if isinstance(v, date) else date.fromisoformat(str(v))
                    for (v,) in rows
                } or None   # 空库视为未取到 (调用方回退周几近似)
            finally:
                con.close()
    except Exception as e:  # noqa: BLE001 — 日历不可用不上抛, 回退 stale/近似
        logger.warning("本地交易日历读取失败 (回退上次结果/周几近似): %s", e)
        fetched = None
    with _CAL_LOCK:
        _CAL = (now, fetched if fetched is not None else cached)
    return _CAL[1]


def reset_cache() -> None:
    """清空日历缓存 (测试用)。"""
    global _CAL
    with _CAL_LOCK:
        _CAL = (0.0, None)


def known_trading_day_on_or_before(day: date) -> date | None:
    """在本地日历已覆盖的日期范围内, 返回 day 当天或之前最近交易日。

    day 超出日历覆盖上限时返回 None —— 调用方不能把“未来/未同步”误当作
    上一个交易日; 库不可用同样返回 None, 由调用方做明确的近似回退。
    """
    days = duckdb_trading_days()
    if not days:
        return None
    if day > max(days):
        return None
    return max((known for known in days if known <= day), default=None)


def partition_trading_days(data_dir: Path) -> list[date]:
    """本地日K parquet 分区日期 = 已知交易日集合 (升序)。扫描失败返回空。"""
    root = Path(data_dir) / "kline_daily"
    out: list[date] = []
    try:
        for d in root.iterdir():
            m = _DATE_DIR_RE.match(d.name)
            if d.is_dir() and m:
                try:
                    out.append(date.fromisoformat(m.group(1)))
                except ValueError:
                    continue
    except OSError:
        return []
    return sorted(out)
