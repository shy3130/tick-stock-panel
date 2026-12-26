"""信号冻结核心（v1）：规范化、内容寻址哈希、冻结记录构建与快照存储。

设计依据：docs/signal_freeze_design.md（§3.2 / §3.3 / §3.4 / §4.1 / §4.2 / §5 / §6.1）。
本模块只新增能力，不修改回测引擎、矩阵、策略执行与证据记录器；三要素哈希直接复用
`evidence.json_digest` / `definition_versions` / `runtime_version` 的既有口径。

约定：
- `freeze_id` 是输入身份（策略代码 + 输入数据 + 配置快照 + source/scope 域分隔），不含 runtime；
- `signal_sha256` 是输出身份（规范化后的信号行集合）；
- 存储是内容寻址的：`<data_dir>/signal_freezes/<freeze_id>/{signals.json,freeze.json}`。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import polars as pl

from app.backtest.evidence import json_digest
from app.services.fs_utils import atomic_write_text

__all__ = [
    "MAX_SIGNAL_ROWS",
    "SCOPES",
    "SCREENER_CUSTOM_COLUMNS",
    "SCREENER_PRESET_COLUMNS",
    "SIGNAL_COLUMNS",
    "SIGNAL_FREEZE_SCHEMA_VERSION",
    "SOURCES",
    "FreezeAnchor",
    "SignalFreezeError",
    "build_freeze_record",
    "canonical_json",
    "canonical_signal_rows",
    "compute_freeze_id",
    "diff_signal_rows",
    "evidence_anchor",
    "list_signal_freezes",
    "load_signal_freeze",
    "reproduce_command",
    "save_signal_freeze",
    "signal_output_sha256",
    "signal_rows_from_trades",
    "verify_signal_freeze",
]

SIGNAL_FREEZE_SCHEMA_VERSION = 1
SIGNAL_COLUMNS = ("signal_date", "symbol", "side", "signal_id", "score", "price", "reason")
SCREENER_PRESET_COLUMNS = ("symbol", "name", "score", "entry_signals", "exit_signals")
SCREENER_CUSTOM_COLUMNS = ("symbol", "name", "score")

SOURCES = ("backtest_evidence", "screener_preset", "screener_custom")
SCOPES = (
    "daily_signals", "minute_signals", "screener_preset", "screener_custom",
    "monitor_signals", "custom",
)
SIGNAL_SOURCES = ("trades", "explicit", "screener_preset", "screener_custom")

# 单条冻结的上限：行数（§3.3）与 freeze.json / signals.json 体积（§5.2，继承 evidence 的 4MB 口径）。
MAX_SIGNAL_ROWS = 50_000
MAX_RECORD_BYTES = 4 * 1024 * 1024
MAX_SIGNALS_BYTES = 4 * 1024 * 1024

# 稳定错误码：API / CLI 层据此映射状态码，不在异常文本上做匹配。
ERROR_INVALID_ID = "signalFreeze.invalidId"
ERROR_INTEGRITY_MISMATCH = "signalFreeze.integrityMismatch"
ERROR_ID_COLLISION = "signalFreeze.idCollision"
ERROR_TOO_MANY_SIGNALS = "signalFreeze.tooManySignals"
ERROR_TOO_LARGE = "signalFreeze.tooLarge"
ERROR_NOT_FOUND = "signalFreeze.notFound"
ERROR_LOCKED = "signalFreeze.locked"

_FREEZE_ID = re.compile(r"[0-9a-f]{64}\Z")
_RUN_ID = re.compile(r"[0-9a-f]{10,32}\Z")
_LOCK_TIMEOUT_SECONDS = 30.0
_LOCK_STALE_SECONDS = 120.0
_LOCK_POLL_SECONDS = 0.005
_EXAMPLES = 5
# 与 evidence._different 同口径：浮点末位不误报。
_RTOL = 1e-6
_ATOL = 1e-7

_SIGNALS_FILE = "signals.json"
_RECORD_FILE = "freeze.json"
_INDEX_FILE = "index.jsonl"
_REPRODUCE_FILE = "reproduce.jsonl"


class SignalFreezeError(ValueError):
    """带稳定错误码的信号冻结异常；`code` 形如 `signalFreeze.invalidId`。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


# ---------------------------------------------------------------------------
# §3.2 哈希定义
# ---------------------------------------------------------------------------


def canonical_json(value: Any) -> bytes:
    """§3.2 的规范化 JSON 字节：sort_keys + ensure_ascii=False + allow_nan=False + 定分隔符。"""
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")


def _validate_source_scope(source: Any, scope: Any) -> None:
    if source not in SOURCES:
        raise ValueError(f"source 无效: {source!r}")
    if scope not in SCOPES:
        raise ValueError(f"scope 无效: {scope!r}")


def _validate_sha256(name: str, value: Any) -> str:
    if not isinstance(value, str) or not _FREEZE_ID.fullmatch(value):
        raise ValueError(f"{name} 必须是 64 位小写十六进制 SHA-256")
    return value


def compute_freeze_id(
    *,
    source: str,
    scope: str,
    strategy_sha256: str,
    data_sha256: str,
    config_sha256: str,
) -> str:
    """§3.2 的 freeze_id：三要素 + source/scope 域分隔；不含 runtime 与 run_id。"""
    _validate_source_scope(source, scope)
    _validate_sha256("strategy_sha256", strategy_sha256)
    _validate_sha256("data_sha256", data_sha256)
    _validate_sha256("config_sha256", config_sha256)
    return hashlib.sha256(canonical_json({
        "schema_version": SIGNAL_FREEZE_SCHEMA_VERSION,
        "source": source,
        "scope": scope,
        "strategy_sha256": strategy_sha256,
        "data_sha256": data_sha256,
        "config_sha256": config_sha256,
    })).hexdigest()


def signal_output_sha256(
    rows: Sequence[Sequence],
    *,
    source: str,
    scope: str,
    columns: Sequence[str] = SIGNAL_COLUMNS,
) -> str:
    """§3.2 的 signal_sha256：规范化信号行（列序固定）的输出身份。"""
    _validate_source_scope(source, scope)
    materialized = [list(row) for row in rows]
    if len(materialized) > MAX_SIGNAL_ROWS:
        raise SignalFreezeError(
            ERROR_TOO_MANY_SIGNALS,
            f"信号行数 {len(materialized)} 超过上限 {MAX_SIGNAL_ROWS}",
        )
    return hashlib.sha256(canonical_json({
        "schema_version": SIGNAL_FREEZE_SCHEMA_VERSION,
        "source": source,
        "scope": scope,
        "columns": [str(name) for name in columns],
        "rows": materialized,
    })).hexdigest()


# ---------------------------------------------------------------------------
# §3.3 信号行规范化
# ---------------------------------------------------------------------------


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _round4(value: Any) -> float | None:
    """统一 round(x, 4)；NaN/inf 与不可数值化输入记为 None（对应 evidence._scalar 口径）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    rounded = round(number, 4)
    # -0.0 与 0.0 在 JSON 文本里不同，统一成 0.0 保证哈希稳定。
    return 0.0 if rounded == 0 else rounded


def _signal_date(value: Any, scope: str) -> str:
    """signal_date 规范化：日线截断到 YYYY-MM-DD；分钟级保留 YYYY-MM-DDTHH:MM:SS。"""
    if value is None:
        return ""
    if isinstance(value, datetime):
        if scope == "minute_signals":
            return value.strftime("%Y-%m-%dT%H:%M:%S")
        return value.strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    text = str(value).strip()
    if not text:
        return ""
    if scope == "minute_signals":
        try:
            return datetime.fromisoformat(text).strftime("%Y-%m-%dT%H:%M:%S")
        except ValueError:
            return text
    return text[:10]


def _iter_mappings(signals: Sequence[Mapping] | pl.DataFrame) -> Iterator[Mapping]:
    if isinstance(signals, pl.DataFrame):
        yield from signals.iter_rows(named=True)
    else:
        yield from signals


def _row_sort_key(row: list) -> tuple:
    signal_date, symbol, side, signal_id, score, price, reason = row
    # None 与数值不可直接比较：用 (是否非空, 值) 包一层，保持全序。
    return (
        signal_date,
        symbol,
        side,
        signal_id,
        (score is not None, 0.0 if score is None else score),
        (price is not None, 0.0 if price is None else price),
        reason,
    )


def canonical_signal_rows(
    signals: Sequence[Mapping] | pl.DataFrame,
    *,
    scope: str = "daily_signals",
) -> list[list]:
    """规范化信号行（§3.3）：固定列序、日期截断、symbol 大写去空白、round4、NaN->None。

    排序键 (signal_date, symbol, side, signal_id, score, price)，去重保留最后一条；
    同键并列时以 reason 兜底排序，保证输入行序/列序打乱后结果不变。
    """
    rows: list[list] = []
    for item in _iter_mappings(signals):
        rows.append([
            _signal_date(item.get("signal_date"), scope),
            _text(item.get("symbol")).strip().upper(),
            _text(item.get("side")).strip().lower(),
            _text(item.get("signal_id")),
            _round4(item.get("score")),
            _round4(item.get("price")),
            _text(item.get("reason")),
        ])
    rows.sort(key=_row_sort_key)
    canonical: list[list] = []
    for row in rows:
        if canonical and canonical[-1][:6] == row[:6]:
            canonical[-1] = row
        else:
            canonical.append(row)
    if len(canonical) > MAX_SIGNAL_ROWS:
        raise SignalFreezeError(
            ERROR_TOO_MANY_SIGNALS,
            f"信号行数 {len(canonical)} 超过上限 {MAX_SIGNAL_ROWS}",
        )
    return canonical


def signal_rows_from_trades(
    trades: Sequence[Mapping],
    *,
    scope: str = "daily_signals",
) -> list[dict]:
    """从回测 trades 派生信号行（§3.3 最小行来源）：入场 buy + exit_reason=="signal" 的 sell。"""
    rows: list[dict] = []
    for trade in trades:
        symbol = trade.get("symbol")
        entry_date = trade.get("entry_signal_date")
        if entry_date:
            rows.append({
                "signal_date": _signal_date(entry_date, scope),
                "symbol": symbol,
                "side": "buy",
                "signal_id": trade.get("entry_signal_id") or "",
                "score": _round4(trade.get("entry_score") or 0),
                "price": _round4(trade.get("entry_price")),
                "reason": "signal",
            })
        exit_date = trade.get("exit_signal_date")
        if trade.get("exit_reason") == "signal" and exit_date:
            rows.append({
                "signal_date": _signal_date(exit_date, scope),
                "symbol": symbol,
                "side": "sell",
                "signal_id": trade.get("exit_signal_id") or "",
                "score": _round4(trade.get("entry_score") or 0),
                "price": _round4(trade.get("exit_price")),
                "reason": "signal",
            })
    return rows


# ---------------------------------------------------------------------------
# §4.1 冻结记录构建
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FreezeAnchor:
    """三要素的运行时容器：回测来自 evidence，筛选来自 context/服务。"""

    strategy_sha256: str
    data_sha256: str
    config_sha256: str
    strategy: dict
    data: dict
    config: dict
    runtime: dict


def evidence_anchor(evidence: dict) -> FreezeAnchor:
    """把 evidence（EvidenceRecorder.finish 产物）的 data/strategy/config/runtime 映射为 anchor。

    只做字段映射，不新增采集点；`config` 统一成记录里的 `{effective, sha256}` 结构。
    """
    if not isinstance(evidence, Mapping):
        raise ValueError("evidence 必须是字典")
    strategy = evidence.get("strategy")
    data = evidence.get("data")
    runtime = evidence.get("runtime")
    config = evidence.get("config")
    config_sha256 = evidence.get("config_sha256")
    if not isinstance(strategy, Mapping) or not isinstance(data, Mapping):
        raise ValueError("evidence 缺少 strategy/data")
    if not isinstance(runtime, Mapping):
        raise ValueError("evidence 缺少 runtime")
    if not isinstance(config, Mapping) or not isinstance(config_sha256, str):
        raise ValueError("evidence 缺少 config/config_sha256")
    strategy_sha256 = _validate_sha256("strategy.sha256", strategy.get("sha256"))
    data_sha256 = _validate_sha256("data.sha256", data.get("sha256"))
    config_sha256 = _validate_sha256("config_sha256", config_sha256)
    return FreezeAnchor(
        strategy_sha256=strategy_sha256,
        data_sha256=data_sha256,
        config_sha256=config_sha256,
        strategy=dict(strategy),
        data=dict(data),
        config={"effective": dict(config), "sha256": config_sha256},
        runtime=dict(runtime),
    )


def _strategy_view(raw: Mapping, sha256: str) -> dict:
    """投影到 §4.1 schema 的 strategy 字段（不携带 evidence 里的 meta）。"""
    definitions = raw.get("definitions")
    definitions = definitions if isinstance(definitions, Mapping) else {}
    files = definitions.get("files")
    files = files if isinstance(files, Mapping) else {}
    return {
        "sha256": sha256,
        "id": None if raw.get("id") is None else str(raw["id"]),
        "backend": _text(raw.get("backend")),
        "definitions": {
            "sha256": _validate_sha256("strategy.definitions.sha256", definitions.get("sha256")),
            "files": {
                str(name): (None if value is None else str(value))
                for name, value in files.items()
            },
        },
        "children": list(raw.get("children") or []),
        "changed_during_run": bool(raw.get("changed_during_run", False)),
    }


def _data_view(raw: Mapping, sha256: str) -> dict:
    """投影到 §4.1 schema 的 data 字段；数据集指纹逐项只保留 schema 声明的键。"""
    datasets_raw = raw.get("datasets")
    datasets_raw = datasets_raw if isinstance(datasets_raw, Mapping) else {}
    datasets: dict[str, dict] = {}
    for name in sorted(datasets_raw):
        entry = datasets_raw[name]
        if not isinstance(entry, Mapping):
            raise ValueError(f"数据集指纹无效: {name}")
        item: dict[str, Any] = {
            "sha256": _validate_sha256(f"datasets.{name}.sha256", entry.get("sha256")),
        }
        for key in ("rows", "symbols", "start", "end", "snapshotId"):
            if key in entry:
                item[key] = entry[key]
        if "fields" in entry:
            fields = entry["fields"]
            item["fields"] = dict(fields) if isinstance(fields, Mapping) else {}
        datasets[str(name)] = item
    view: dict[str, Any] = {
        "sha256": sha256,
        "asset_type": _text(raw.get("asset_type")),
        "daily_price_basis": _text(raw.get("daily_price_basis")),
        "datasets": datasets,
    }
    if raw.get("origin") is not None:
        view["origin"] = _text(raw.get("origin"))
    return view


def _config_view(anchor: FreezeAnchor) -> dict:
    raw = anchor.config
    if isinstance(raw, Mapping) and "effective" in raw and "sha256" in raw:
        effective = raw["effective"]
    else:
        effective = raw
    if not isinstance(effective, Mapping):
        raise ValueError("config.effective 必须是字典")
    return {"effective": dict(effective), "sha256": anchor.config_sha256}


def _runtime_view(raw: Any) -> dict:
    """投影到 §4.1 schema 的 runtime 字段（evidence.runtime_version 的产物）。"""
    if not isinstance(raw, Mapping):
        raise ValueError("runtime 必须是字典")
    view: dict[str, Any] = {
        "code_sha256": _validate_sha256("runtime.code_sha256", raw.get("code_sha256")),
    }
    for key in ("application", "python", "polars", "numpy"):
        if raw.get(key) is not None:
            view[key] = str(raw[key])
    files = raw.get("code_files")
    if isinstance(files, Mapping):
        view["code_files"] = {
            str(name): (None if value is None else str(value)) for name, value in files.items()
        }
    return view


def _signal_source(signal_source: str | None, source: str) -> str:
    if signal_source is None:
        return source if source in ("screener_preset", "screener_custom") else "trades"
    if signal_source not in SIGNAL_SOURCES:
        raise ValueError(f"signal_source 无效: {signal_source!r}")
    return signal_source


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _dump_document(document: Mapping) -> str:
    """落盘 JSON：固定分隔符、allow_nan=False、只含原始值（与 snapshot.py 同构）。"""
    return json.dumps(document, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _signals_document(
    *,
    freeze_id: str,
    scope: str,
    columns: Sequence[str],
    rows: Sequence[Sequence],
    signal_sha256: str,
) -> dict:
    """§4.2 的 signals.json 结构；build 与 save 共用，保证字节一致。"""
    return {
        "schema_version": SIGNAL_FREEZE_SCHEMA_VERSION,
        "freeze_id": freeze_id,
        "scope": scope,
        "columns": [str(name) for name in columns],
        "rows": [list(row) for row in rows],
        "row_count": len(rows),
        "signal_sha256": signal_sha256,
    }


def _record_digest(record: Mapping) -> str:
    """§5.2 的记录自校验：integrity.record_sha256 置 null 后的规范化 JSON 摘要。"""
    body = dict(record)
    integrity = body.get("integrity")
    integrity = dict(integrity) if isinstance(integrity, Mapping) else {}
    integrity["record_sha256"] = None
    body["integrity"] = integrity
    return hashlib.sha256(canonical_json(body)).hexdigest()


def _content_identity(record: Mapping) -> str:
    """忽略 created_at / record_sha256 的内容身份，用于「同内容幂等、异内容 idCollision」。"""
    body = {key: value for key, value in record.items() if key != "created_at"}
    integrity = body.get("integrity")
    integrity = dict(integrity) if isinstance(integrity, Mapping) else {}
    integrity["record_sha256"] = None
    body["integrity"] = integrity
    return hashlib.sha256(canonical_json(body)).hexdigest()


def _default_data_dir() -> Path:
    from app.config import settings

    return Path(settings.data_dir)


def reproduce_command(freeze_id: str, *, data_dir: Path) -> str:
    """§6.4 的一键复现命令（在 backend/ 下执行）。"""
    _validate_freeze_id(freeze_id)
    return (
        "cd backend && uv run python scripts/signal_freeze_cli.py verify "
        f"{freeze_id} --data-dir {Path(data_dir)}"
    )


def build_freeze_record(
    *,
    anchor: FreezeAnchor,
    signals: Sequence[Mapping],
    scope: str,
    source: str,
    run_id: str | None = None,
    audit: dict | None = None,
    signal_source: str | None = None,
    data_dir: Path | None = None,
) -> tuple[dict, list[list]]:
    """由 anchor + signals 生成 (freeze_record, canonical_rows)；不写盘。

    回测模式用 evidence_anchor(evidence) 构造 anchor。`signal_source` 缺省按 source 推导
    （backtest_evidence -> trades）；`data_dir` 只用于拼 reproduce.command，缺省取 settings.data_dir。
    """
    _validate_source_scope(source, scope)
    if run_id is not None and (not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id)):
        raise ValueError(f"run_id 无效: {run_id!r}")
    if not isinstance(anchor, FreezeAnchor):
        raise ValueError("anchor 必须是 FreezeAnchor")
    _validate_sha256("strategy_sha256", anchor.strategy_sha256)
    _validate_sha256("data_sha256", anchor.data_sha256)
    _validate_sha256("config_sha256", anchor.config_sha256)

    rows = canonical_signal_rows(signals, scope=scope)
    signal_sha256 = signal_output_sha256(
        rows, source=source, scope=scope, columns=SIGNAL_COLUMNS,
    )
    freeze_id = compute_freeze_id(
        source=source,
        scope=scope,
        strategy_sha256=anchor.strategy_sha256,
        data_sha256=anchor.data_sha256,
        config_sha256=anchor.config_sha256,
    )
    signals_text = _dump_document(_signals_document(
        freeze_id=freeze_id,
        scope=scope,
        columns=SIGNAL_COLUMNS,
        rows=rows,
        signal_sha256=signal_sha256,
    ))
    resolved_data_dir = Path(data_dir) if data_dir is not None else _default_data_dir()

    record: dict[str, Any] = {
        "schema_version": SIGNAL_FREEZE_SCHEMA_VERSION,
        "freeze_id": freeze_id,
        "created_at": datetime.now(UTC).isoformat(),
        "source": source,
        "scope": scope,
        "run_id": run_id,
        "strategy": _strategy_view(anchor.strategy, anchor.strategy_sha256),
        "data": _data_view(anchor.data, anchor.data_sha256),
        "config": _config_view(anchor),
        "runtime": _runtime_view(anchor.runtime),
        "signal": {
            "sha256": signal_sha256,
            "row_count": len(rows),
            "columns": list(SIGNAL_COLUMNS),
            "file": _SIGNALS_FILE,
            "source": _signal_source(signal_source, source),
        },
        "reproduce": {
            "command": reproduce_command(freeze_id, data_dir=resolved_data_dir),
            "entry": "app.backtest.signal_freeze.verify_signal_freeze",
            "cwd": "backend",
        },
        "integrity": {
            "record_sha256": None,
            "files": [{"path": _SIGNALS_FILE, "sha256": _sha256_text(signals_text)}],
        },
    }
    if audit is not None:
        record["audit"] = audit
    record["integrity"]["record_sha256"] = _record_digest(record)
    return record, rows


# ---------------------------------------------------------------------------
# §5 快照存储
# ---------------------------------------------------------------------------


def _validate_freeze_id(freeze_id: Any) -> str:
    if not isinstance(freeze_id, str) or not _FREEZE_ID.fullmatch(freeze_id):
        raise SignalFreezeError(ERROR_INVALID_ID, f"冻结编号无效: {freeze_id!r}")
    return freeze_id


def _resolved(path: Path) -> Path:
    # 与 evidence._resolved 同口径：Windows 上 os.replace 落地的瞬间 realpath 可能残留 \\?\ 前缀。
    text = str(path.resolve())
    for prefix, replacement in (("\\\\?\\UNC\\", "\\\\"), ("\\\\?\\", "")):
        if text.startswith(prefix):
            text = replacement + text[len(prefix):]
            break
    return Path(text)


def _freeze_root(data_dir: Path) -> Path:
    return _resolved(Path(data_dir)) / "signal_freezes"


def _freeze_dir(data_dir: Path, freeze_id: str) -> Path:
    """校验 freeze_id 并确认 resolve 后仍在 signal_freezes 根目录内（防越界与符号链接）。"""
    _validate_freeze_id(freeze_id)
    root = _freeze_root(data_dir)
    path = root / freeze_id
    if _resolved(path) != path:
        raise SignalFreezeError(ERROR_INVALID_ID, f"冻结目录无效: {freeze_id}")
    return path


@contextmanager
def _exclusive_lock(lock_path: Path, *, timeout: float = _LOCK_TIMEOUT_SECONDS) -> Iterator[None]:
    """O_EXCL 文件锁（跨线程/跨进程）；崩溃遗留的过期锁会被清理。"""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    while True:
        try:
            descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            try:
                age = time.time() - lock_path.stat().st_mtime
            except OSError:
                age = 0.0
            if age > _LOCK_STALE_SECONDS:
                lock_path.unlink(missing_ok=True)
                continue
            if time.monotonic() > deadline:
                raise SignalFreezeError(ERROR_LOCKED, f"等待写锁超时: {lock_path.name}") from None
            time.sleep(_LOCK_POLL_SECONDS)
        except PermissionError:
            # Windows 上另一个线程刚删锁时，O_EXCL 建锁会瞬时拒绝访问而不是 FileExistsError。
            if time.monotonic() > deadline:
                raise SignalFreezeError(ERROR_LOCKED, f"等待写锁超时: {lock_path.name}") from None
            time.sleep(_LOCK_POLL_SECONDS)
        else:
            os.close(descriptor)
            break
    try:
        yield
    finally:
        lock_path.unlink(missing_ok=True)


def _index_entry(record: Mapping) -> dict:
    signal = record.get("signal")
    signal = signal if isinstance(signal, Mapping) else {}
    return {
        "freeze_id": record.get("freeze_id"),
        "created_at": record.get("created_at"),
        "run_id": record.get("run_id"),
        "scope": record.get("scope"),
        "signal_sha256": signal.get("sha256"),
        "row_count": signal.get("row_count"),
    }


def _read_index_entries(root: Path) -> list[dict]:
    try:
        text = (root / _INDEX_FILE).read_text(encoding="utf-8")
    except OSError:
        return []
    entries: list[dict] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            entries.append(value)
    return entries


def _ensure_indexed(root: Path, record: Mapping) -> None:
    """在 .index.lock 下追加 index.jsonl（已存在则跳过）；索引只是列表加速。"""
    entry = _index_entry(record)
    freeze_id = entry["freeze_id"]
    index_path = root / _INDEX_FILE
    with _exclusive_lock(root / ".index.lock"):
        if any(item.get("freeze_id") == freeze_id for item in _read_index_entries(root)):
            return
        with index_path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(_dump_document(entry) + "\n")


def _prepare_freeze_files(record: Mapping, rows: Sequence[Sequence]) -> tuple[str, str]:
    """校验记录与行的一致性，返回 (signals.json 文本, freeze.json 文本)。"""
    for key in ("schema_version", "freeze_id", "source", "scope", "signal", "integrity"):
        if key not in record:
            raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, f"冻结记录缺少字段: {key}")
    signal = record["signal"]
    integrity = record["integrity"]
    if not isinstance(signal, Mapping) or not isinstance(integrity, Mapping):
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, "冻结记录缺少 signal/integrity")
    columns = signal.get("columns")
    if not isinstance(columns, Sequence) or isinstance(columns, (str, bytes)) or not columns:
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, "signal.columns 无效")
    columns = [str(name) for name in columns]
    canonical = [list(row) for row in rows]
    if len(canonical) != signal.get("row_count"):
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, "信号行数与冻结记录不一致")
    if signal.get("sha256") != signal_output_sha256(
        canonical, source=record["source"], scope=record["scope"], columns=columns,
    ):
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, "信号行指纹与冻结记录不一致")
    signals_text = _dump_document(_signals_document(
        freeze_id=record["freeze_id"],
        scope=record["scope"],
        columns=columns,
        rows=canonical,
        signal_sha256=signal["sha256"],
    ))
    if len(signals_text.encode("utf-8")) > MAX_SIGNALS_BYTES:
        raise SignalFreezeError(
            ERROR_TOO_LARGE, "signals.json 超过 4MB 上限，请按 scope 分批冻结",
        )
    expected = integrity.get("record_sha256")
    if not isinstance(expected, str) or _record_digest(record) != expected:
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, "冻结记录自校验失败")
    files = integrity.get("files")
    if not isinstance(files, Sequence) or isinstance(files, (str, bytes)):
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, "integrity.files 无效")
    by_path = {
        entry.get("path"): entry.get("sha256")
        for entry in files
        if isinstance(entry, Mapping)
    }
    if by_path.get(_SIGNALS_FILE) != _sha256_text(signals_text):
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, "signals.json 指纹与冻结记录不一致")
    freeze_text = _dump_document(record)
    if len(freeze_text.encode("utf-8")) > MAX_RECORD_BYTES:
        raise SignalFreezeError(ERROR_TOO_LARGE, "freeze.json 超过 4MB 上限")
    return signals_text, freeze_text


def _existing_record(target: Path) -> dict | None:
    path = target / _RECORD_FILE
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # 损坏的既有记录与任何新记录都不同内容，交给 idCollision 拒绝覆盖。
        return {}
    return value if isinstance(value, dict) else {}


def _assert_same_content(existing: Mapping, record: Mapping) -> None:
    if _content_identity(existing) != _content_identity(record):
        raise SignalFreezeError(
            ERROR_ID_COLLISION,
            f"冻结 {record.get('freeze_id')} 已存在且内容不同，拒绝覆盖",
        )


def save_signal_freeze(data_dir: Path, record: dict, rows: Sequence[Sequence]) -> Path:
    """原子写 <data_dir>/signal_freezes/<freeze_id>/{signals.json,freeze.json} 并追加 index.jsonl。

    写入顺序 signals.json -> freeze.json -> index.jsonl；同一 freeze_id 同内容幂等（返回既有目录），
    异内容报 signalFreeze.idCollision。返回冻结目录。
    """
    if not isinstance(record, Mapping):
        raise ValueError("record 必须是字典")
    freeze_id = _validate_freeze_id(record.get("freeze_id"))
    target = _freeze_dir(data_dir, freeze_id)
    root = target.parent
    signals_text, freeze_text = _prepare_freeze_files(record, rows)
    root.mkdir(parents=True, exist_ok=True)

    with _exclusive_lock(root / f".{freeze_id}.lock"):
        existing = _existing_record(target)
        if existing is not None:
            _assert_same_content(existing, record)
            signals_path = target / _SIGNALS_FILE
            if not signals_path.is_file():
                # 上次写入可能停在 freeze.json 之前；同内容补写不改变内容寻址语义。
                atomic_write_text(signals_path, signals_text)
            elif _sha256_bytes(signals_path.read_bytes()) != _sha256_text(signals_text):
                raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, "既有 signals.json 与冻结记录不一致")
            _ensure_indexed(root, existing)
            return target
        target.mkdir(parents=True, exist_ok=True)
        atomic_write_text(target / _SIGNALS_FILE, signals_text)
        atomic_write_text(target / _RECORD_FILE, freeze_text)
        _ensure_indexed(root, record)
    return target


def _resolve_member(target: Path, relative: Any) -> Path:
    """解析 integrity.files 的相对路径，拒绝绝对路径、.. 与符号链接。"""
    if not isinstance(relative, str) or not relative:
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, "integrity.files 路径无效")
    candidate = Path(relative)
    if candidate.is_absolute() or candidate.drive or ".." in candidate.parts:
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, f"integrity.files 路径越界: {relative}")
    path = target / candidate
    if _resolved(path) != path or not path.is_file():
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, f"完整性清单文件缺失或无效: {relative}")
    return path


def _verify_signals_document(record: Mapping, path: Path) -> None:
    """读时复核：signals.json 的 rows 重新计算后必须仍得到记录的 signal_sha256。"""
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, f"signals.json 无法解析: {exc}") from exc
    if not isinstance(document, Mapping):
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, "signals.json 结构无效")
    signal = record.get("signal")
    signal = signal if isinstance(signal, Mapping) else {}
    columns = signal.get("columns")
    rows = document.get("rows")
    if not isinstance(columns, list) or not columns or not isinstance(rows, list):
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, "signals.json 缺少 rows/columns")
    if document.get("freeze_id") != record.get("freeze_id") or document.get("scope") != record.get("scope"):
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, "signals.json 与 freeze.json 不一致")
    if document.get("columns") != columns or document.get("row_count") != len(rows):
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, "signals.json 列集或行数不一致")
    if len(rows) != signal.get("row_count"):
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, "signals.json 行数与冻结记录不一致")
    try:
        actual = signal_output_sha256(
            rows, source=record["source"], scope=record["scope"], columns=columns,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, "signals.json 行无法计算指纹") from exc
    if actual != signal.get("sha256") or actual != document.get("signal_sha256"):
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, "signals.json 信号指纹不一致")


def load_signal_freeze(data_dir: Path, freeze_id: str) -> dict:
    """读 freeze.json + 完整性校验（record_sha256、integrity.files、signal.sha256）。"""
    target = _freeze_dir(data_dir, freeze_id)
    path = target / _RECORD_FILE
    if not path.is_file():
        raise SignalFreezeError(ERROR_NOT_FOUND, f"冻结记录不存在: {freeze_id}")
    if path.stat().st_size > MAX_RECORD_BYTES:
        raise SignalFreezeError(ERROR_TOO_LARGE, "freeze.json 超过 4MB 上限")
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, f"freeze.json 无法解析: {exc}") from exc
    if not isinstance(record, dict) or record.get("schema_version") != SIGNAL_FREEZE_SCHEMA_VERSION:
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, "freeze.json 结构无效")
    if record.get("freeze_id") != freeze_id:
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, "freeze.json 的 freeze_id 与目录不一致")
    integrity = record.get("integrity")
    if not isinstance(integrity, Mapping):
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, "freeze.json 缺少 integrity")
    files = integrity.get("files")
    if not isinstance(files, Sequence) or isinstance(files, (str, bytes)):
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, "integrity.files 无效")
    if integrity.get("record_sha256") != _record_digest(record):
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, "freeze.json 记录自校验失败")
    try:
        expected_id = compute_freeze_id(
            source=record["source"],
            scope=record["scope"],
            strategy_sha256=record["strategy"]["sha256"],
            data_sha256=record["data"]["sha256"],
            config_sha256=record["config"]["sha256"],
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, "freeze.json 三要素无效") from exc
    if expected_id != freeze_id:
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, "freeze.json 的 freeze_id 与三要素不一致")
    members: dict[str, Path] = {}
    for entry in files:
        if not isinstance(entry, Mapping):
            raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, "integrity.files 条目无效")
        member = _resolve_member(target, entry.get("path"))
        if _sha256_bytes(member.read_bytes()) != entry.get("sha256"):
            raise SignalFreezeError(
                ERROR_INTEGRITY_MISMATCH, f"{entry.get('path')} 内容指纹不一致",
            )
        members[str(entry["path"])] = member
    if _SIGNALS_FILE not in members:
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, "integrity.files 缺少 signals.json")
    _verify_signals_document(record, members[_SIGNALS_FILE])
    return record


def _read_record_quietly(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict) or not isinstance(value.get("freeze_id"), str):
        return None
    return value


def list_signal_freezes(data_dir: Path, *, limit: int = 50, offset: int = 0) -> list[dict]:
    """读 index.jsonl（按 created_at 倒序）；索引缺失/损坏/漏项时按目录扫描补齐（只读）。"""
    root = _freeze_root(data_dir)
    if not root.is_dir():
        return []
    entries: dict[str, dict] = {}
    for entry in _read_index_entries(root):
        freeze_id = entry.get("freeze_id")
        if (
            isinstance(freeze_id, str)
            and _FREEZE_ID.fullmatch(freeze_id)
            and (root / freeze_id / _RECORD_FILE).is_file()
        ):
            entries.setdefault(freeze_id, entry)
    for child in sorted(root.iterdir()):
        if not child.is_dir() or not _FREEZE_ID.fullmatch(child.name) or child.name in entries:
            continue
        record = _read_record_quietly(child / _RECORD_FILE)
        if record is not None:
            entries[child.name] = _index_entry(record)
    ordered = sorted(
        entries.values(),
        key=lambda item: (str(item.get("created_at") or ""), str(item.get("freeze_id") or "")),
        reverse=True,
    )
    start = max(int(offset), 0)
    count = max(int(limit), 0)
    return ordered[start:start + count]


# ---------------------------------------------------------------------------
# §3.4 差异比对
# ---------------------------------------------------------------------------


def _empty_differences() -> dict:
    return {
        "missing": 0,
        "extra": 0,
        "changed": 0,
        "examples": {"missing": [], "extra": [], "changed": []},
    }


def _row_key(row: Sequence) -> tuple:
    values = list(row[:4])
    return tuple(values + [None] * (4 - len(values)))


def _key_dict(key: tuple) -> dict:
    return {"signal_date": key[0], "symbol": key[1], "side": key[2], "signal_id": key[3]}


def _key_sort(key: tuple) -> tuple:
    return tuple("" if value is None else str(value) for value in key)


def _values_equal(left: Any, right: Any) -> bool:
    if left is None or right is None:
        return left is None and right is None
    if isinstance(left, bool) or isinstance(right, bool):
        return left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return math.isclose(left, right, rel_tol=_RTOL, abs_tol=_ATOL)
    return left == right


def _rows_equal(left: Sequence, right: Sequence) -> bool:
    if len(left) != len(right):
        return False
    return all(_values_equal(a, b) for a, b in zip(left, right, strict=True))


def _group_rows(rows: Sequence[Sequence]) -> dict[tuple, list[list]]:
    groups: dict[tuple, list[list]] = {}
    for row in rows:
        groups.setdefault(_row_key(row), []).append(list(row))
    return groups


def diff_signal_rows(expected: Sequence[Sequence], actual: Sequence[Sequence]) -> dict:
    """按 (signal_date, symbol, side, signal_id) 对齐，返回 missing/extra/changed 与示例。

    数值字段允许 rtol=1e-6, atol=1e-7 的容差（与 evidence._different 同口径）。
    """
    expected_groups = _group_rows(expected)
    actual_groups = _group_rows(actual)
    missing: list[dict] = []
    extra: list[dict] = []
    changed: list[dict] = []
    for key in sorted(set(expected_groups) | set(actual_groups), key=_key_sort):
        left = list(expected_groups.get(key, []))
        right = list(actual_groups.get(key, []))
        # 先抵消容差内相等的行，剩余同键行按出现顺序配对为 changed。
        for row in list(left):
            match = next((i for i, other in enumerate(right) if _rows_equal(row, other)), None)
            if match is not None:
                left.remove(row)
                right.pop(match)
        for row, other in zip(left, right, strict=False):
            changed.append({"key": _key_dict(key), "expected": row, "actual": other})
        for row in left[len(right):]:
            missing.append({"key": _key_dict(key), "row": row})
        for row in right[len(left):]:
            extra.append({"key": _key_dict(key), "row": row})
    return {
        "missing": len(missing),
        "extra": len(extra),
        "changed": len(changed),
        "examples": {
            "missing": missing[:_EXAMPLES],
            "extra": extra[:_EXAMPLES],
            "changed": changed[:_EXAMPLES],
        },
    }


# ---------------------------------------------------------------------------
# §6.1 verify（核心比对；复算入口由调用方注入 rerun）
# ---------------------------------------------------------------------------


def _nested_sha(evidence: Mapping, key: str) -> str:
    value = evidence.get(key)
    if not isinstance(value, Mapping):
        raise ValueError(f"evidence 缺少 {key}")
    return _validate_sha256(f"{key}.sha256", value.get("sha256"))


def _canonical_rows(signals: Any, scope: str) -> list[list]:
    if isinstance(signals, pl.DataFrame):
        return canonical_signal_rows(signals, scope=scope)
    items = list(signals)
    if items and not isinstance(items[0], Mapping):
        # 已是列序固定的规范行（例如直接回传 signals.json 的 rows）。
        items = [dict(zip(SIGNAL_COLUMNS, row, strict=False)) for row in items]
    return canonical_signal_rows(items, scope=scope)


def _compare_rerun(
    freeze: Mapping,
    evidence: Any,
    signals: Any,
    expected_rows: Sequence[Sequence],
) -> dict:
    if not isinstance(evidence, Mapping):
        raise ValueError("rerun 未返回 evidence")
    new_strategy = _nested_sha(evidence, "strategy")
    new_data = _nested_sha(evidence, "data")
    new_config = evidence.get("config_sha256")
    if new_config is None and isinstance(evidence.get("config"), Mapping):
        new_config = json_digest(evidence["config"])
    code_match = new_strategy == freeze["strategy"]["sha256"] and not bool(
        freeze["strategy"].get("changed_during_run")
    )
    config_match = new_config == freeze["config"]["sha256"]
    data_match = new_data == freeze["data"]["sha256"]

    actual_rows = _canonical_rows(signals, freeze["scope"])
    actual_sha = signal_output_sha256(
        actual_rows,
        source=freeze["source"],
        scope=freeze["scope"],
        columns=freeze["signal"]["columns"],
    )
    signal_match = actual_sha == freeze["signal"]["sha256"]
    differences = _empty_differences() if signal_match else diff_signal_rows(expected_rows, actual_rows)
    runtime_match = _runtime_view(evidence.get("runtime")) == freeze["runtime"]

    if not code_match:
        status = "code_diff"
    elif not config_match:
        status = "config_diff"
    elif not data_match:
        status = "data_drift"
    elif not signal_match:
        status = "signal_diff"
    elif runtime_match:
        status = "identical"
    else:
        status = "identical_runtime_diff"
    return {
        "freeze_id": freeze["freeze_id"],
        "status": status,
        "signal_match": signal_match,
        "data_match": data_match,
        "config_match": config_match,
        "code_match": code_match,
        "runtime_match": runtime_match,
        "signal_sha256": actual_sha,
        "expected_signal_sha256": freeze["signal"]["sha256"],
        "data_sha256": new_data,
        "differences": differences,
        "audit": None,
    }


def _load_signal_rows(target: Path) -> list[list]:
    document = json.loads((target / _SIGNALS_FILE).read_text(encoding="utf-8"))
    rows = document.get("rows") if isinstance(document, Mapping) else None
    if not isinstance(rows, list):
        raise SignalFreezeError(ERROR_INTEGRITY_MISMATCH, "signals.json 缺少 rows")
    return [list(row) for row in rows]


def _append_reproduce(target: Path, *, at: str, result: Mapping, audit: Mapping | None) -> None:
    """按 §4.3 固定字段追加一行复现历史。"""
    differences = result.get("differences") or {}
    entry = {
        "at": at,
        "status": result["status"],
        "signal_sha256": result.get("signal_sha256"),
        "expected_signal_sha256": result.get("expected_signal_sha256"),
        "data_sha256": result.get("data_sha256"),
        "runtime_match": bool(result.get("runtime_match")),
        "differences": {
            "missing": int(differences.get("missing", 0)),
            "extra": int(differences.get("extra", 0)),
            "changed": int(differences.get("changed", 0)),
        },
        "audit": {
            "report_date": None if audit is None else audit.get("report_date"),
            "flag_count": None if audit is None else audit.get("flag_count"),
        },
        "integrity": {"status": "unchecked", "flags": []},
    }
    with (target / _REPRODUCE_FILE).open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(_dump_document(entry) + "\n")


def verify_signal_freeze(
    data_dir: Path,
    freeze_id: str,
    *,
    rerun: Callable[[dict], tuple[dict, list[dict]]],
    with_audit: bool = False,
) -> dict:
    """复算并比对（§3.4），追加 reproduce.jsonl。

    `rerun(freeze_record)` 返回 (evidence, signals)：evidence 为 EvidenceRecorder.finish 口径，
    signals 为信号行（mapping 或规范行）。判定优先级 code -> config -> data -> signal -> runtime。
    外部 quant-signal-audit 不在本模块范围内，`with_audit` 只保留参数位，audit 记为 null。
    """
    freeze = load_signal_freeze(data_dir, freeze_id)
    target = _freeze_dir(data_dir, freeze_id)
    expected_rows = _load_signal_rows(target)
    at = datetime.now(UTC).isoformat()
    try:
        evidence, signals = rerun(freeze)
        result = _compare_rerun(freeze, evidence, signals, expected_rows)
    except Exception as exc:  # noqa: BLE001 — §3.4：复算异常记 error，不得记为通过
        result = {
            "freeze_id": freeze_id,
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "signal_match": False,
            "data_match": False,
            "config_match": False,
            "code_match": False,
            "runtime_match": False,
            "signal_sha256": None,
            "expected_signal_sha256": freeze["signal"]["sha256"],
            "data_sha256": None,
            "differences": _empty_differences(),
            "audit": None,
        }
    result["at"] = at
    # 外部 quant-signal-audit 不在本模块范围内：audit 摘要固定为 null，只保留字段位。
    _append_reproduce(target, at=at, result=result, audit=None)
    return result