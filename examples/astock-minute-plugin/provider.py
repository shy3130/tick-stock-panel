"""a-stock-data / 同花顺分钟 K Provider（TSP 适配层）。"""
from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import polars as pl
from app.data_providers.base import ProviderRequestError

from .client import BEIJING, ThsMinuteClient

_COLUMNS = ["symbol", "datetime", "open", "high", "low", "close", "volume", "amount"]
_SCHEMA = {
    "symbol": pl.String,
    "datetime": pl.Datetime("us"),
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "volume": pl.Float64,
    "amount": pl.Float64,
}


def _empty_frame() -> pl.DataFrame:
    return pl.DataFrame(schema=_SCHEMA)


class Provider:
    name = "astock_minute"
    # 上游 1 分钟约近两个月；40 个交易日用于收窄工作台的可选历史范围。
    minute_history_days = 40

    def __init__(self, client: Any | None = None, *, request_interval_s: float = 0.2) -> None:
        self.config = SimpleNamespace(datasets={"minute": {}})
        self._client = client or ThsMinuteClient()
        self._request_interval_s = request_interval_s

    def close(self) -> None:
        self._client.close()

    @staticmethod
    def _frame(rows: list[dict[str, Any]]) -> pl.DataFrame:
        if not rows:
            return _empty_frame()
        try:
            return pl.DataFrame(rows, schema=_SCHEMA, strict=True).select(_COLUMNS)
        except (TypeError, ValueError, pl.exceptions.PolarsError) as exc:
            raise ProviderRequestError("a-stock-data 分钟响应不符合 TSP 字段契约") from exc

    def iter_minute(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: str = "stock",
        freq: str = "1m",
        on_chunk_done: Callable[[int, int], None] | None = None,
    ) -> Iterator[pl.DataFrame]:
        """逐标的有界返回；asset_type 仅用于路由，代码后缀决定上游市场。"""
        del asset_type
        if freq != "1m":
            raise ProviderRequestError("a-stock-data 插件当前只支持 freq='1m'")
        total = len(symbols)
        for index, symbol in enumerate(symbols):
            if index:
                # 等待前的重复进度既作心跳，也让取消异常原样透传。
                if on_chunk_done is not None:
                    on_chunk_done(index, total)
                time.sleep(self._request_interval_s)
            try:
                rows = self._client.fetch_minute(symbol, start_time, end_time)
                frame = self._frame(rows)
            except ProviderRequestError:
                raise
            except Exception as exc:
                raise ProviderRequestError(
                    f"a-stock-data 分钟请求失败（{symbol}）: {exc}"
                ) from exc
            # 合法的休市/停牌也产出一个空帧，并照常报告完成进度。
            yield frame
            if on_chunk_done is not None:
                on_chunk_done(index + 1, total)

    def get_minute(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: str = "stock",
        freq: str = "1m",
        on_chunk_done: Callable[[int, int], None] | None = None,
    ) -> pl.DataFrame:
        frames = [
            frame for frame in self.iter_minute(
                symbols, start_time, end_time, asset_type, freq, on_chunk_done,
            )
            if not frame.is_empty()
        ]
        return pl.concat(frames, how="diagonal_relaxed") if frames else _empty_frame()

    def test_dataset(self, dataset: str, symbols: list[str] | None = None) -> dict:
        if dataset != "minute":
            return {
                "provider": self.name,
                "dataset": dataset,
                "rows": 0,
                "error": "此插件只提供 minute；其他能力保留原数据源",
            }
        selected = list(symbols or ["000001.SZ"])[:3]
        end = datetime.now(BEIJING).replace(tzinfo=None, microsecond=0)
        try:
            frame = self.get_minute(selected, end - timedelta(days=7), end)
        except ProviderRequestError as exc:
            return {"provider": self.name, "dataset": dataset, "rows": 0, "error": str(exc)}
        preview = frame.head(5).to_dicts()
        for row in preview:
            if isinstance(row.get("datetime"), datetime):
                row["datetime"] = row["datetime"].isoformat()
        return {
            "provider": self.name,
            "dataset": dataset,
            "rows": frame.height,
            "columns": frame.columns,
            "preview": preview,
        }
