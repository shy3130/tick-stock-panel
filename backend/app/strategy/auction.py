"""声明 auction_only 的股票日线策略只在盘前评估，当日以最后一份竞价结果为准。"""
from __future__ import annotations

import logging
import threading
from datetime import date, datetime, time
from pathlib import Path

from pydantic_core import to_jsonable_python

from app import market_time
from app.definitions import JsonDefinitionStore
from app.services import preferences

logger = logging.getLogger(__name__)

_STORE = JsonDefinitionStore("cache/auction_results", label="竞价结果")


def in_window(now: datetime) -> bool:
    enabled, start, end = preferences.get_auction_strategy_window()
    return enabled and now.weekday() < 5 and start <= now.strftime("%H:%M:%S") < end


def is_open(now: datetime | None = None) -> bool:
    now = now or market_time.cn_now()
    # 即使系统设置延长了额外评估窗口，竞价选股也不得用连续竞价行情。
    return now.time() < time(9, 30) and in_window(now)


def frozen(day: date) -> bool:
    now = market_time.cn_now()
    return day == now.date() and not is_open(now)


def _valid_snapshot(record: dict, sid: str) -> dict | None:
    if not isinstance(record, dict) or record.get("id") != sid:
        return None
    result = record.get("result")
    if not isinstance(result, dict):
        return None
    rows = result.get("rows")
    if not isinstance(rows, list) or len(rows) != result.get("total"):
        return None
    if not all(isinstance(row, dict) and row.get("symbol") for row in rows):
        return None
    return result


class AuctionResults:
    """每策略只保留最近一天。普通扫描缓存会被历史查询覆盖，不能用它还原竞价。"""

    def __init__(self, data_dir: Path | None):
        self._data_dir = data_dir
        self._lock = threading.Lock()
        self._results: dict[str, dict | None] = {}

    def get(self, sid: str, day: date) -> dict | None:
        """返回只读快照。首读时恢复一次，后续行情轮询不访问磁盘。"""
        with self._lock:
            if sid not in self._results and self._data_dir is not None:
                saved = None
                try:
                    record = _STORE.load_one(self._data_dir, sid)
                    if record is not None:
                        saved = _valid_snapshot(record, sid)
                        if saved is None:
                            logger.warning("忽略格式无效的竞价结果 %s", sid)
                except (OSError, ValueError) as exc:
                    logger.warning("无法恢复竞价结果 %s: %s", sid, exc)
                self._results[sid] = saved
            result = self._results.get(sid)
        return result if result and result.get("as_of") == day.isoformat() else None

    def publish(self, sid: str, result: dict) -> None:
        """仅由盘前监控发布，保留零命中。手工试算或盘中刷新不写回。"""
        with self._lock:
            self._results[sid] = result
            if self._data_dir is None:
                return
            try:
                _STORE.save_one(self._data_dir, {"id": sid, "result": to_jsonable_python(result)})
            except (OSError, TypeError, ValueError) as exc:
                logger.warning("竞价结果 %s 仅在内存中保留: %s", sid, exc)
