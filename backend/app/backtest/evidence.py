"""回测输入指纹及有限次时间因果检查。只在正式回测 worker 中启用。

检查固定本次输入、参数和预热起点，比较截断/扰动未来后的历史输出；
它不能证明上游供应商数据本身满足 point-in-time，也不替代样本外验证。
"""
from __future__ import annotations

import gc
import hashlib
import io
import json
import os
import re
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl

from app.backtest.matrix import MarketDataMatrix, SignalMatrix, slice_market_data_matrix
from app.backtest.native_minute import partition_engine
from app.backtest.shared_research import HAS_SHARED_RESEARCH

_SAMPLES = 3
_EXAMPLES = 5
_RUN_ID = re.compile(r"[0-9a-f]{10,32}\Z")
_MAX_MANIFEST_BYTES = 4 * 1024 * 1024


def json_digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, default=str, allow_nan=False).encode()
    ).hexdigest()


def _array_digest(array: np.ndarray) -> str:
    digest = hashlib.sha256()
    digest.update(str(array.dtype).encode())
    digest.update(str(array.shape).encode())
    # memmap 和非连续视图分块处理，避免为整个回测矩阵再复制一份。
    for start in range(0, len(array), 256):
        block = np.ascontiguousarray(array[start:start + 256])
        digest.update(memoryview(block).cast("B"))
    return digest.hexdigest()


def fingerprint_matrix(market: MarketDataMatrix) -> dict:
    fields = {
        name: _array_digest(getattr(market, name))
        for name in (
            "timestamps", "session_ids", "open", "high", "low", "close", "volume",
            "tradable", "limit_up_locked", "limit_down_locked",
        )
    }
    fields.update({f"field:{key}": _array_digest(value) for key, value in sorted(market.fields.items())})
    identity = {"timestamps": market.timestamp_labels, "symbols": market.symbols, "names": market.names}
    return {
        "sha256": json_digest({"identity": identity, "fields": fields}),
        "fields": fields,
        "rows": market.shape[0] * market.shape[1],
        "symbols": len(market.symbols),
        "start": market.timestamp_labels[0] if market.timestamp_labels else None,
        "end": market.timestamp_labels[-1] if market.timestamp_labels else None,
    }


def _frame_summary(frame: pl.DataFrame) -> dict:
    time_col = next((col for col in ("datetime", "date") if col in frame.columns), None)
    return {
        "sha256": "skipped",
        "fields": {},
        "rows": frame.height,
        "symbols": frame["symbol"].n_unique() if "symbol" in frame.columns else None,
        "start": str(frame[time_col].min()) if time_col and frame.height else None,
        "end": str(frame[time_col].max()) if time_col and frame.height else None,
    }


def _matrix_summary(market: MarketDataMatrix) -> dict:
    return {
        "sha256": "skipped",
        "fields": {},
        "rows": market.shape[0] * market.shape[1],
        "symbols": len(market.symbols),
        "start": market.timestamp_labels[0] if market.timestamp_labels else None,
        "end": market.timestamp_labels[-1] if market.timestamp_labels else None,
    }


def fingerprint_frame(frame: pl.DataFrame) -> dict:
    keys = [name for name in ("symbol", "date", "datetime") if name in frame.columns]
    # 公告/股本表同一标的有多行；补齐排序键，避免物理行序变化被误判为内容变化。
    symbol_count = None
    # A unique (symbol, datetime) key already determines the complete sort.
    # Canonicalize the UTF-8 buffers before slicing, as the old sort did.
    if (
        keys == ["symbol", "datetime"] and partition_engine is not None
        and set(frame.columns) == {"symbol", "datetime", "open", "high", "low", "close", "volume", "amount"}
        and not any(frame.null_count().row(0))
        and (symbol_count := partition_engine.ordered_symbol_count(frame)) is not None
    ):
        frame = frame.with_columns(frame["symbol"].rechunk())
    else:
        frame = frame.sort(keys + sorted(set(frame.columns) - set(keys)))
    fields = {}
    for name in sorted(frame.columns):
        digest = hashlib.sha256(str(frame.schema[name]).encode())
        for block in frame.select(name).iter_slices(65536):
            buffer = io.BytesIO()
            block.rechunk().write_ipc(buffer)
            digest.update(buffer.getbuffer())
        fields[name] = digest.hexdigest()
    time_col = next((col for col in ("datetime", "date") if col in frame.columns), None)
    return {
        "sha256": json_digest({"rows": frame.height, "fields": fields}),
        "fields": fields,
        "rows": frame.height,
        "symbols": symbol_count if symbol_count is not None else (frame["symbol"].n_unique() if "symbol" in frame.columns else None),
        "start": str(frame[time_col].min()) if time_col and frame.height else None,
        "end": str(frame[time_col].max()) if time_col and frame.height else None,
    }


if HAS_SHARED_RESEARCH:
    from tivelo_backtest.research.causality import (
        _check,
        _compare_frames,
        _cutoffs,
        _different,
        _perturb_frame,
        _perturb_matrix,
        _report,
        _scalar,
        audit_frame,
        audit_matrix,
    )
else:
    def _cutoffs(values: list) -> list:
        if not values:
            return []
        indices = np.linspace(0, len(values) - 1, min(_SAMPLES, len(values)), dtype=int)
        return [values[int(i)] for i in indices]


    def _scalar(value):
        if isinstance(value, np.generic):
            value = value.item()
        if isinstance(value, float) and not np.isfinite(value):
            return None
        return value


    def _different(left: np.ndarray, right: np.ndarray) -> np.ndarray:
        if left.shape != right.shape:
            raise ValueError("重算输出形状与基线不一致")
        if left.dtype.kind in "iufb" and right.dtype.kind in "iufb":
            return ~np.isclose(left, right, rtol=1e-6, atol=1e-7, equal_nan=True)
        return ~((left == right) | (np.equal(left, None) & np.equal(right, None)))


    def _report(checks: list[dict]) -> dict:
        differences = sum(c.get("differences", 0) for c in checks)
        status = (
            "error" if any(c["kind"] == "repeat" and c["status"] == "error" for c in checks)
            else "failed" if differences else "error" if any(c["status"] == "error" for c in checks)
            else "passed" if any(c.get("compared_values", 0) > 0 for c in checks) else "insufficient"
        )
        return {"status": status, "checks": checks, "differences": differences}


    def _check(kind: str, cutoff, compare: Callable[[], dict]) -> dict:
        try:
            return {"kind": kind, "cutoff": str(cutoff), "status": "completed", **compare()}
        except Exception as exc:  # noqa: BLE001 — 单次审计失败记入报告，不中断其他抽样
            return {
                "kind": kind, "cutoff": str(cutoff), "status": "error",
                "error": f"重算未完成（{type(exc).__name__}）",
                "differences": 0, "compared_values": 0, "examples": [],
            }


    def _perturb_matrix(market: MarketDataMatrix, cutoff: int) -> MarketDataMatrix:
        def change(array):
            if array.ndim != 2 or array.dtype.kind not in "fiu":
                return array
            values = array.copy()
            future_rows = len(values) - cutoff - 1
            future = values[cutoff + 1:]
            if array.dtype.kind == "f":
                # 浮点矩阵原地按原精度缩放，避免临时升级成 float64 再转回造成双倍峰值内存。
                scale_dtype = array.dtype.type
                scale = scale_dtype(1.5) + np.arange(future_rows, dtype=array.dtype)[:, None] * scale_dtype(0.03)
                zero_mask = future == 0
                future *= scale
                future[zero_mask] = scale_dtype(1.0)
            else:
                scale = 1.5 + np.arange(future_rows)[:, None] * 0.03
                values[cutoff + 1:] = (future * scale + (future == 0)).astype(array.dtype)
            values.flags.writeable = False
            return values

        return replace(
            market,
            **{name: change(getattr(market, name)) for name in ("open", "high", "low", "close", "volume")},
            fields={name: change(value) for name, value in market.fields.items()},
            _valid_bars=None,
        )


    def audit_matrix(
        market: MarketDataMatrix,
        baseline: SignalMatrix,
        evaluate: Callable[[MarketDataMatrix], SignalMatrix],
        *, start: str, end: str, cancel_event=None,
    ) -> dict:
        candidates = [
            i for i, label in enumerate(market.timestamp_labels[:-1])
            if start <= label[:10] <= end
        ]
        checks = []

        def compare(kind, cutoff):
            label = market.timestamp_labels[cutoff]
            if kind == "repeat":
                data = market
            elif kind == "truncate":
                data = slice_market_data_matrix(market, 0, cutoff + 1)
            else:
                data = _perturb_matrix(market, cutoff)
            actual = evaluate(data)
            if actual.shape != data.shape:
                raise ValueError("重算信号形状不匹配")
            rows = np.array([start <= t[:10] <= label[:10] for t in market.timestamp_labels[:cutoff + 1]])
            count, compared, examples = 0, 0, []
            for name in ("entry", "exit", "score", "entry_signal_code", "exit_signal_code"):
                expected = getattr(baseline, name)[:cutoff + 1]
                observed = getattr(actual, name)[:cutoff + 1]
                diff = _different(expected, observed) & rows[:, None]
                count += int(diff.sum())
                compared += int(rows.sum()) * market.shape[1]
                for t, a in np.argwhere(diff)[:max(0, _EXAMPLES - len(examples))]:
                    examples.append({
                        "date": market.timestamp_labels[t], "symbol": market.symbols[a],
                        "field": name, "baseline": _scalar(expected[t, a]),
                        "recomputed": _scalar(observed[t, a]), "cutoff": label,
                    })
            del data, actual
            return {"differences": count, "compared_values": compared, "examples": examples}

        large_matrix = market.shape[0] * market.shape[1] >= 1_000_000
        for cutoff in _cutoffs(candidates):
            label = market.timestamp_labels[cutoff]
            for kind in ("truncate", "perturb"):
                if cancel_event is not None and cancel_event.is_set():
                    return {**_report(checks), "status": "cancelled"}

                checks.append(_check(kind, label, lambda kind=kind, cutoff=cutoff: compare(kind, cutoff)))
                if large_matrix:
                    gc.collect()
        if any(check["differences"] for check in checks):
            # 先排除非确定性/带状态策略，避免把随机变化直接解释为未来数据依赖。
            kind = "repeat"
            cutoff = max(i for i, label in enumerate(market.timestamp_labels) if start <= label[:10] <= end)
            label = market.timestamp_labels[cutoff]
            control = _check(kind, label, lambda: compare("repeat", cutoff))
            if control["differences"]:
                control.update(status="error", error="相同输入重算结果不一致，无法归因于未来数据")
            checks.append(control)
        return _report(checks)


    def _perturb_frame(frame: pl.DataFrame, time_col: str, cutoff) -> pl.DataFrame:
        future, scale = frame.select(
            (pl.col(time_col) > cutoff).alias("future"),
            (1.5 + pl.col(time_col).rank("dense") * 0.03).alias("scale"),
        ).get_columns()
        return frame.with_columns([
            pl.when(future).then(pl.col(name) * scale + (pl.col(name) == 0))
            .otherwise(pl.col(name)).cast(dtype).alias(name)
            for name, dtype in frame.schema.items()
            if dtype.is_numeric() and name != time_col
        ])


    def _compare_frames(baseline, actual, time_col, start, cutoff):
        keys = ["symbol", time_col]
        bounds = (pl.col(time_col) >= start) & (pl.col(time_col) <= cutoff)
        left, right = baseline.filter(bounds), actual.filter(bounds)
        left_keys, right_keys = left.select(keys), right.select(keys)
        aligned = left_keys.schema == right_keys.schema and left_keys.equals(right_keys)
        if left_keys.is_duplicated().any() or (not aligned and right_keys.is_duplicated().any()):
            raise ValueError("检查输出包含重复时间和标的")
        names = [name for name, dtype in left.schema.items() if name not in keys and (dtype.is_numeric() or dtype == pl.Boolean)]
        if any(name not in right.columns for name in names):
            raise ValueError("重算输出缺少字段")
        if aligned and all(not left_keys[name].has_nulls() for name in keys) and all(
            left[name].equals(right[name], check_dtypes=True) for name in names
        ):
            return {"differences": 0, "compared_values": left.height * (len(names) + 1), "examples": []}
        # full join 能发现消失或新增的历史信号，而不只检查两边都存在的行。
        joined = (
            left.select(*keys, *names).with_columns(pl.lit(True).alias("_present"))
            .join(
                right.select(*keys, *names).with_columns(pl.lit(True).alias("_present")),
                on=keys, how="full", coalesce=True, suffix="__audit",
            ).sort(keys)
        )
        count, examples = 0, []
        for name in ["_present", *names]:
            expected, observed = joined[name].to_numpy(), joined[f"{name}__audit"].to_numpy()
            diff = _different(expected, observed)
            count += int(diff.sum())
            for row in np.flatnonzero(diff)[:max(0, _EXAMPLES - len(examples))]:
                examples.append({
                    "date": str(joined[time_col][int(row)]), "symbol": joined["symbol"][int(row)],
                    "field": "signal_presence" if name == "_present" else name,
                    "baseline": _scalar(expected[row]), "recomputed": _scalar(observed[row]),
                    "cutoff": str(cutoff),
                })
        return {"differences": count, "compared_values": joined.height * (len(names) + 1), "examples": examples}


    def audit_frame(
        raw: pl.DataFrame, baseline: pl.DataFrame, evaluate: Callable[[pl.DataFrame], pl.DataFrame],
        *, start, end, time_col: str = "date", cancel_event=None,
    ) -> dict:
        times = raw[time_col].unique().sort().to_list()
        if times and isinstance(start, str) and not isinstance(times[0], str):
            start = type(times[0]).fromisoformat(start)
            end = type(times[0]).fromisoformat(end)
        candidates = [t for t in times[:-1] if start <= t <= end]
        checks = []

        def compare(kind, cutoff):
            if kind == "repeat":
                variant = raw
            elif kind == "truncate":
                variant = raw.filter(pl.col(time_col) <= cutoff)
            else:
                variant = _perturb_frame(raw, time_col, cutoff)
            return _compare_frames(baseline, evaluate(variant), time_col, start, cutoff)

        large_panel = raw.height >= 100_000
        for cutoff in _cutoffs(candidates):
            for kind in ("truncate", "perturb"):
                if cancel_event is not None and cancel_event.is_set():
                    return {**_report(checks), "status": "cancelled"}

                checks.append(_check(kind, cutoff, lambda kind=kind, cutoff=cutoff: compare(kind, cutoff)))
                if large_panel:
                    gc.collect()
        if any(check["differences"] for check in checks):
            kind, cutoff = "repeat", end
            control = _check(kind, cutoff, lambda: compare("repeat", cutoff))
            if control["differences"]:
                control.update(status="error", error="相同输入重算结果不一致，无法归因于未来数据")
            checks.append(control)
        return _report(checks)


def _manifest_path(data_dir: Path, run_id: str) -> Path:
    if not _RUN_ID.fullmatch(run_id):
        raise ValueError("回测编号无效")
    root = _resolved(Path(data_dir))
    path = root / "backtest_runs" / f"{run_id}.json"
    if _resolved(path) != path:
        raise ValueError("回测记录目录无效")
    return path


def _resolved(path: Path) -> Path:
    # Windows 上目标文件正被 os.replace 落地的瞬间，realpath 剥 \\?\ 前缀前的二次探测
    # 拿到的是「拒绝访问」而不是「不存在」，于是把前缀留在了结果里 (CPython ntpath.realpath)。
    # 前缀不改变路径指向，比较前统一去掉；防符号链接的语义不变。
    resolved = path.resolve()
    if os.name != "nt":
        return resolved
    text = str(resolved)
    for prefix, replacement in (("\\\\?\\UNC\\", "\\\\"), ("\\\\?\\", "")):
        if text.startswith(prefix):
            text = replacement + text[len(prefix):]
            break
    return Path(text)


def save_evidence(data_dir: Path, evidence: dict) -> None:
    from app.services.fs_utils import atomic_write_text

    path = _manifest_path(data_dir, evidence["run_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(evidence, ensure_ascii=False, sort_keys=True, allow_nan=False, default=str)
    if len(content.encode()) > _MAX_MANIFEST_BYTES:
        raise ValueError("回测版本记录超过大小限制")
    # 先占用同编号写锁，防止两个 worker 的检查与原子替换之间发生覆盖。
    lock_path = path.with_suffix(".lock")
    if os.name == "nt":
        # Windows 上并发写同一编号时，可能撞上另一线程正要删掉的旧锁文件（删除待定状态），
        # O_EXCL 建锁会报瞬时 PermissionError；锁文件已消失就短重试，锁文件存在则立即抛出。
        for _ in range(100):
            try:
                descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                break
            except PermissionError:
                if lock_path.exists():
                    raise
                time.sleep(0.01)
        else:
            raise PermissionError(f"回测版本记录写锁无法创建: {lock_path}")
    else:
        descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)
    try:
        if path.exists():
            raise FileExistsError("回测版本记录已存在")
        atomic_write_text(path, content)
    finally:
        lock_path.unlink(missing_ok=True)


def load_evidence(data_dir: Path, run_id: str) -> dict:
    path = _manifest_path(data_dir, run_id)
    if path.stat().st_size > _MAX_MANIFEST_BYTES:
        raise ValueError("回测版本记录超过大小限制")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("schema_version") != 1 or value.get("run_id") != run_id:
        raise ValueError("回测版本记录无效")
    return value


def _valid_etf_fills(trade, entry_day, entry_clock, signal, stamp, depth):
    entries = trade.get("entry_fills") or []
    exits = trade.get("exit_fills") or []
    times = [(str(x.get("date") or ""), str(x.get("time") or "")) for x in entries]
    if (not times or times[0] != (entry_day, entry_clock) or times != sorted(set(times))
            or times[-1] > (signal, stamp) or any(d != entry_day or not t for d, t in times)):
        return False
    for fills, total, buy in ((entries, trade.get("shares"), True), (exits, trade.get("exit_shares"), False)):
        if any(type(x.get("shares")) is not int or x["shares"] <= 0 for x in fills):
            return False
        if sum(x["shares"] for x in fills) != total:
            return False
        for leg in fills:
            limit, price = leg.get("limit_price"), leg.get("price")
            if depth and limit is not None:
                day = leg.get("date")
                clock = trade.get("entry_signal_time") if buy else (stamp if day == signal else "09:25")
                try:
                    if not buy and day != signal:
                        clock = leg.get("depth_order_time", clock)
                        if not "09:25" <= clock <= "09:30":
                            return False
                    decided = datetime.fromisoformat(f"{day}T{clock}")
                    seen = datetime.fromisoformat(leg["depth_at"])
                    if ((seen.hour, seen.minute) < (9, 25)
                            or clock >= leg["time"] or not 0 <= (decided - seen).total_seconds() < 60):
                        return False
                except (TypeError, ValueError, KeyError):
                    return False
            if not isinstance(price, (int, float)) or not 0 < price < float("inf"):
                return False
            if limit is not None and (not isinstance(limit, (int, float)) or not (price <= limit if buy else price >= limit)):
                return False
    return True


def audit_trade_timing(trades: list[dict], config: dict, backend: str, *, etf_policy=None) -> dict:
    """检查已记录的信号日与成交日，不把期末估值记录当成次日信号成交。"""
    differences, compared, examples = 0, 0, []
    post_auction = config.get("entry_execution") == "post_auction"
    etf_intraday = (
        backend == "minute_filter" and config.get("asset_type") == "etf"
        and config.get("minute_exit") == "etf_intraday"
    )
    if etf_intraday and etf_policy is None:
        from app.etf_rules import etf_rules

        etf_policy = etf_rules()
    for trade in trades:
        for side in ("entry", "exit"):
            signal = trade.get(f"{side}_signal_date")
            fill = trade.get(f"{side}_date")
            timed_exit = backend == "minute_filter" and bool(config.get("minute_exit"))
            if not signal or not fill:
                if timed_exit:
                    differences += 1
                    compared += 1
                continue
            signal, fill = str(signal)[:10], str(fill)[:10]
            next_open = config.get(f"{side}_fill") == "open_t+1"
            if side == "entry" and backend == "minute_filter":
                next_open = False  # 分钟策略按触发分钟入场，忽略日线 entry_fill。
            if side == "exit" and trade.get("exit_reason") != "signal":
                next_open = False
            compared += 1
            wrong_clock = post_auction and side == "entry" and (
                signal != fill or trade.get("entry_signal_time") != "09:26" or trade.get("entry_fill_time") != "09:30"
            )
            same_day_sale = post_auction and side == "exit" and fill <= str(trade.get("entry_date"))[:10]
            if timed_exit:
                next_open = False
                actual = str(trade[f"{side}_date"])[11:16]
                stamp = trade.get(f"{side}_signal_time")
                wrong_clock = (
                    not stamp or not actual or trade.get(f"{side}_fill_time") != actual
                    or (signal == fill and stamp >= actual)
                )
                if side == "entry":
                    order = trade.get("entry_order_time")
                    wrong_clock = wrong_clock or signal != fill or not order or not stamp <= order < actual
                else:
                    entry_day = str(trade.get("entry_date") or "")[:10]
                    same_day_sale = signal <= entry_day
                    raw_legs = trade.get("exit_fills") or []
                    legs = [(str(x.get("date") or "")[:10], str(x.get("time") or "")) for x in raw_legs]
                    wrong_clock = (
                        wrong_clock or not legs
                        or any(not d or not t for d, t in legs)
                        or legs[-1] != (fill, actual)
                        or legs != sorted(set(legs))
                    )
                    if not wrong_clock:
                        same_day_sale = same_day_sale or legs[0][0] <= entry_day
                        has_leg_signals = any("signal_date" in x or "signal_time" in x for x in raw_legs)
                        if has_leg_signals:
                            leg_signals = [
                                (str(x.get("signal_date") or "")[:10], str(x.get("signal_time") or ""))
                                for x in raw_legs
                            ]
                            same_day_sale = same_day_sale or any(d <= entry_day for d, _ in leg_signals)
                            wrong_clock = (
                                any(not d or not t for d, t in leg_signals)
                                or leg_signals[-1] != (signal, stamp)
                                or leg_signals != sorted(leg_signals)
                                or any(leg <= sig for leg, sig in zip(legs, leg_signals, strict=True))
                            )
                        else:
                            wrong_clock = legs[0] <= (signal, stamp)
                    if etf_intraday and not wrong_clock:
                        # T+1 允许买入日收盘发出次日卖单。只核对真实成交是否已解锁。
                        entry_clock = str(trade.get("entry_fill_time") or "")
                        try:
                            lag = etf_policy.resolve(trade["symbol"], date.fromisoformat(entry_day)).sell_lag_sessions
                        except (ValueError, KeyError):
                            wrong_clock = True
                        else:
                            same_day_sale = (
                                (signal, stamp) < (entry_day, entry_clock)
                                or legs[0] <= (entry_day, entry_clock)
                                or (lag == 1 and legs[0][0] == entry_day)
                                or trade.get("sell_lag_sessions") != lag
                                or not _valid_etf_fills(
                                    trade, entry_day, entry_clock, signal, stamp,
                                    (config.get("etf_orders") or {}).get("queue") == "depth",
                                )
                            )
            if wrong_clock or same_day_sale or signal > fill or (next_open and signal == fill):
                differences += 1
                if len(examples) < _EXAMPLES:
                    examples.append({
                        "symbol": trade["symbol"], "side": side,
                        "signal_date": signal, "fill_date": fill,
                    })
    return {
        "status": "failed" if differences else "passed" if compared else "insufficient",
        "compared_values": compared, "differences": differences, "examples": examples,
    }


def definition_versions(data_dir: Path, strategy) -> dict:
    """只读取策略及定义目录；绝不扫描偏好、密钥或环境变量。"""
    files = {}
    if strategy.file_path is not None:
        files["strategy"] = _file_digest(Path(strategy.file_path))
    for directory in ("custom_factors", "custom_signals", "position_policies"):
        root = Path(data_dir) / "user_data" / directory
        for path in sorted(root.glob("*")):
            if path.is_file() and path.suffix in {".json", ".py"}:
                files[f"{directory}/{path.name}"] = _file_digest(path)
    return {"sha256": json_digest(files), "files": files}


def _file_digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def runtime_version() -> dict:
    import tivelo_backtest

    from app import __version__

    root = Path(__file__).resolve().parents[1]
    paths = [
        "backtest/evidence.py", "backtest/engine.py", "backtest/strategy.py",
        "backtest/dynamic_daily.py", "backtest/native_minute.py", "backtest/minute_limit.py",
        "backtest/matrix.py", "backtest/fundamentals.py", "backtest/minute_replay.py",
        "strategy_library.py", "strategy/market_data.py", "backtest/etf_minute.py", "etf_rules.py",
        "backtest/etf_orders.py", "backtest/etf_actions.py", "services/etf_distributions.py", "services/etf_depth.py",
        "backtest/execution_costs.py", "backtest/tick_portfolio.py",
        "strategy/engine.py", "strategy/scoring.py", "indicators/pipeline.py",
    ]
    files = {
        name: _file_digest(root / name)  # 冻结发行版可能只携带字节码。
        for name in paths
    }
    from app.strategy_library import library_root

    library = library_root()
    if library:
        # A single digest covers helper code and model inputs without exporting paths.
        resources = [library / "backend/app/custom", library / "data/strategies/support"]
        files["local_library"] = json_digest({
            str(path.relative_to(library)): _file_digest(path)
            for folder in resources for path in sorted(folder.rglob("*"))
            if path.is_file() and "__pycache__" not in path.parts and not path.is_symlink()
        })
    return {
        "application": __version__, "python": sys.version.split()[0],
        "tivelo_backtest": tivelo_backtest.__version__,
        "polars": pl.__version__, "numpy": np.__version__,
        "code_sha256": json_digest(files), "code_files": files,
    }


class EvidenceRecorder:
    """一次回测专属的观察器，不进入共享缓存，也不保存全量行情副本。"""

    def __init__(
        self,
        data_dir: Path,
        config,
        strategy,
        strategy_engine,
        cancel_event=None,
        *,
        audit_future_leak: bool = True,
    ):
        self.data_dir = data_dir
        self.config = config
        self.etf_policy = None
        self.strategy = strategy
        self.cancel_event = cancel_event
        self.audit_future_leak = bool(audit_future_leak)
        self.datasets: dict[str, dict] = {}
        self.outputs: dict[str, dict] = {}
        self.reports: list[dict] = []
        self.raw_panel: pl.DataFrame | None = None
        self.prepare_panel: Callable | None = None
        self.definitions = definition_versions(data_dir, strategy)
        self.runtime = runtime_version()
        self.children = []
        if strategy.composite is not None:
            for child in strategy.composite.children:
                child_def = strategy_engine.get(child.strategy_id)
                self.children.append({
                    "id": child.strategy_id, "weight": child.weight,
                    "definitions": definition_versions(data_dir, child_def),
                })

    def record_frame(self, name: str, frame: pl.DataFrame) -> None:
        if not self.audit_future_leak and frame.height > 50_000:
            self.datasets[name] = _frame_summary(frame)
            return
        self.datasets[name] = fingerprint_frame(frame)

    def capture_panel(self, raw, prepare, auxiliaries) -> None:
        if self.audit_future_leak:
            self.raw_panel, self.prepare_panel = raw, prepare
        else:
            self.raw_panel, self.prepare_panel = None, None
        self.record_frame("daily_base", raw)
        for name, frame in auxiliaries.items():
            if frame is not None:
                self.record_frame(name, frame)

    def check_matrix(self, market, signals, evaluate) -> None:
        if not self.audit_future_leak:
            self.datasets["daily_matrix"] = _matrix_summary(market)
            return
        self.datasets["daily_matrix"] = fingerprint_matrix(market)
        self.reports.append({
            "scope": "daily_signals",
            **audit_matrix(
                market, signals, evaluate, start=str(self.config.start), end=str(self.config.end),
                cancel_event=self.cancel_event,
            ),
        })

    def check_panel(self, baseline, evaluate) -> None:
        if not self.audit_future_leak:
            self.outputs["daily_features_and_signals"] = _frame_summary(baseline)
            self.raw_panel, self.prepare_panel = None, None
            return
        self.outputs["daily_features_and_signals"] = fingerprint_frame(baseline)
        if self.raw_panel is None or self.prepare_panel is None:
            self.reports.append({"scope": "daily_signals", "status": "error", "checks": [], "differences": 0})
            return
        self.reports.append({
            "scope": "daily_features_and_signals",
            **audit_frame(
                self.raw_panel, baseline, lambda raw: evaluate(self.prepare_panel(raw)),
                start=self.config.start, end=self.config.end, cancel_event=self.cancel_event,
            ),
        })
        # 检查完成后释放对大面板及准备上下文的引用。
        self.raw_panel, self.prepare_panel = None, None

    def check_minute(self, history, result, evaluate) -> None:
        if not self.audit_future_leak:
            return
        dtype = history.schema["datetime"]

        def decisions(value):
            price_fields = ("limit_price", "sell_limit_price") if self.config.asset_type == "etf" else ()
            rows = []
            for row in value.rows:
                timestamp = row.get("last_datetime")
                if timestamp is None:
                    raise ValueError("分钟信号缺少触发时间，无法检查")
                if isinstance(timestamp, str):
                    timestamp = datetime.fromisoformat(timestamp)
                rows.append({
                    "symbol": str(row["symbol"]), "datetime": timestamp,
                    "close": row.get("close"),
                    "score": (row.get("score") or 0.0) if self.config.asset_type == "etf"
                    else value.scores.get(str(row["symbol"]), 0.0),
                    **{key: row.get(key) for key in price_fields},
                })
            return pl.DataFrame(rows, schema={
                "symbol": pl.Utf8, "datetime": dtype, "close": pl.Float64, "score": pl.Float64,
                **{key: pl.Float64 for key in price_fields},
            })

        try:
            baseline = decisions(result)
            report = audit_frame(
                history, baseline, lambda variant: decisions(evaluate(variant)),
                start=history["datetime"].min(), end=history["datetime"].max(),
                time_col="datetime", cancel_event=self.cancel_event,
            )
            # 相邻两次信号之间可能没有常规抽样点，额外在实际信号处截断。
            if self.config.asset_type == "etf" and report["status"] != "cancelled":
                checked = {c["cutoff"] for c in report["checks"] if c["kind"] == "truncate"}
                end = history["datetime"].max()
                times = sorted({t for t in baseline["datetime"] if t < end and str(t) not in checked})
                for cutoff in _cutoffs(times):
                    if self.cancel_event is not None and self.cancel_event.is_set():
                        report["status"] = "cancelled"
                        break
                    def compare(cutoff=cutoff):
                        variant = history.filter(pl.col("datetime") <= cutoff)
                        return _compare_frames(
                            baseline, decisions(evaluate(variant)), "datetime",
                            history["datetime"].min(), cutoff,
                        )
                    report = _report([*report["checks"], _check("truncate", cutoff, compare)])
        except (ValueError, TypeError, pl.exceptions.PolarsError):
            report = {"status": "error", "checks": [], "differences": 0}
        self.reports.append({"scope": "minute_signals", **report})

    @staticmethod
    def minute_sample_days(days):
        return set(_cutoffs(days))

    def finish(self, result, effective_config: dict) -> dict:
        if not self.audit_future_leak:
            summary = {"status": "skipped", "checks": [], "differences": 0}
            sampled = False
            limitations = [
                "本次回测已关闭未来数据抽样检查，未执行截断与扰动重算。",
                "供应商历史修订、历史股票池及静态维表的时点正确性需另行核实。",
                "记录内容指纹和有效参数，不归档全量行情；原始数据被覆盖后不能仅凭指纹还原。",
            ]
        else:
            checks = [check for report in self.reports for check in report["checks"]]
            summary = _report(checks)
            if any(r["status"] == "cancelled" for r in self.reports):
                summary["status"] = "cancelled"
            elif any(r["status"] == "error" for r in self.reports) and summary["status"] != "failed":
                summary["status"] = "error"
            elif any(r["status"] == "insufficient" for r in self.reports) and summary["status"] == "passed":
                summary["status"] = "partial"
            sampled = True
            limitations = [
                "按交易时间抽样检查本次加载的输入、特征和信号，不是全时点无未来数据证明。",
                "供应商历史修订、历史股票池及静态维表的时点正确性需另行核实。",
                "记录内容指纹和有效参数，不归档全量行情；原始数据被覆盖后不能仅凭指纹还原。",
            ]
        definitions_after = definition_versions(self.data_dir, self.strategy)
        data_digest = json_digest({key: value["sha256"] for key, value in sorted(self.datasets.items())})
        config_digest = json_digest(effective_config)
        strategy = {
            "id": self.config.strategy_id, "backend": self.strategy.execution_backend,
            "meta": self.strategy.meta, "definitions": self.definitions, "children": self.children,
            "changed_during_run": definitions_after != self.definitions,
        }
        strategy["sha256"] = json_digest(strategy)
        runtime = self.runtime
        execution = result.stats.get("execution") or {}
        return {
            "schema_version": 1, "run_id": result.run_id,
            "created_at": datetime.now(UTC).isoformat(),
            "runtime": runtime,
            "config": effective_config, "config_sha256": config_digest,
            "strategy": strategy,
            "data": {
                "sha256": data_digest, "origin": "local_normalized_snapshot",
                "asset_type": self.config.asset_type,
                "daily_price_basis": effective_config.get("price_basis", "qfq"),
                "datasets": self.datasets,
            },
            "reproducibility_sha256": json_digest({
                "data": data_digest, "strategy": strategy["sha256"], "config": config_digest, "runtime": runtime,
            }),
            "lookahead": {**summary, "reports": self.reports, "sampled": sampled},
            "execution_timing": audit_trade_timing(
                result.trades, effective_config, self.strategy.execution_backend, etf_policy=self.etf_policy,
            ),
            "outputs": self.outputs,
            "result_summary": {
                key: _scalar(result.stats.get(key)) for key in (
                    "total_return", "annual_return", "max_drawdown", "sharpe", "win_rate", "n_trades",
                    "benchmark_symbol", "benchmark_return", "excess_return", "alpha",
                )
            },
            **({"position_policy_execution": {
                "calls": execution["position_policy_calls"],
                "fallback": execution.get("position_policy_fallback", 0),
            }} if "position_policy_calls" in execution else {}),
            **({"opening_orders": result.stats["opening_orders"]} if "opening_orders" in result.stats else {}),
            "limitations": limitations,
        }
