"""审计桥接（v1）：quant-signal-audit 5 类红旗 ↔ 平台 IntegrityIssue.kind 5 类。

映射来源（写死在模块内，不依赖外部脚本可导入）：
- 外部红旗：``skills/finance/quant-signal-audit/SKILL.md``
  「算法层 5 类红旗」与 ``scripts/audit_report.py`` 的 ``DATA_MISMATCH / BI_STALE /
  NOISE / DIVERGE / ALGO_INCONSISTENT`` 及其阈值；
- 设计文档：``docs/signal_freeze_design.md`` §8.1（外部审计事实）与 §8.2
  （平台内部数据完整性预检）；
- 内部枚举：``backend/app/services/data_integrity.py`` 的 ``IntegrityIssue.kind``
  （``snapshot / missing / corrupt / invalid / unconfirmed``，见该文件 62-71 行）。

``scan_for_issues(freeze_id)`` 只读扫描冻结记录 + 复现历史 + 信号快照，输出
``{issue_code, kind, severity, detail, suggested_action, source, ...}`` 清单；
``issue_code`` 与 ``IntegrityIssue.kind`` 同值，外部审计工具可直接消费。

消费方注意（口径约定）：
- ``severity`` 是桥接自定口径（NOISE→invalid、DIVERGE→unconfirmed 为 MEDIUM），
  与设计文档「全部阻断」的表述不同，消费方按本模块实际输出判断；
- 同一 ``kind`` 存在多来源多严重度（``corrupt`` 由 7 处产出），
  **必须同时读 ``source`` 字段**，只按 ``kind`` 反查会低估 HIGH 项；
- ``audit`` 输入当前无生产写入方（``build_freeze_record`` 的 ``audit`` 参数
  在生产调用点未传值），§8.1 对接点 1 尚未打通——本模块的审计链路在写入侧
 补齐前不会被运行链路触发。
"""
from __future__ import annotations

import json
import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from app.backtest.reproduce import (
    _freeze_dir,
    _store_data_dir,
    read_reproduce_history,
)
from app.backtest.signal_freeze import (
    ERROR_INTEGRITY_MISMATCH,
    SIGNAL_COLUMNS,
    SignalFreezeError,
    load_signal_freeze,
    signal_output_sha256,
)

__all__ = [
    "FLAG_MAPPINGS",
    "FLAG_TO_MAPPING",
    "ISSUE_TO_MAPPING",
    "FlagMapping",
    "IssueCode",
    "Severity",
    "mapping_for_flag",
    "mapping_for_issue",
    "mapping_table",
    "scan_for_issues",
]


class IssueCode(StrEnum):
    """与 ``IntegrityIssue.kind`` 一致的 5 类内部问题码。"""

    SNAPSHOT = "snapshot"
    MISSING = "missing"
    CORRUPT = "corrupt"
    INVALID = "invalid"
    UNCONFIRMED = "unconfirmed"


class Severity(StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


@dataclass(frozen=True)
class FlagMapping:
    """一条外部红旗 ↔ 内部 IntegrityIssue 的双向映射。"""

    flag: str
    issue_code: IssueCode
    severity: Severity
    trigger: str
    suggested_action: str


# 5 类红旗 ↔ 5 类 IntegrityIssue.kind 一一对应（顺序与外部 SKILL.md 表一致）。
# 语义对应说明：
#   DATA_MISMATCH      → missing     （三级末日不齐/数据缺失 → 日期/分区缺失）
#   BI_STALE           → snapshot    （末笔停在旧数据 → 盘中快照/未定版）
#   NOISE              → invalid     （末笔幅度过小 → 数值/信号无效）
#   DIVERGE            → unconfirmed （末笔方向与斜率冲突 → 待人工确认）
#   ALGO_INCONSISTENT  → corrupt     （多级别算法输出自相矛盾 → 结构/结果损坏）
FLAG_MAPPINGS: tuple[FlagMapping, ...] = (
    FlagMapping(
        flag="DATA_MISMATCH",
        issue_code=IssueCode.MISSING,
        severity=Severity.HIGH,
        trigger=(
            "day/30min/5min 三级末日 [:10] 不一致，或收复盘价误差 >= 0.011；"
            "对应 DATA_*** 数据缺失（audit_report.py: data missing / 三级末日不齐）"
        ),
        suggested_action=(
            "核对审计数据源与本地回测快照是否为同一份数据；重新同步/修补缺失分区后"
            "重新冻结，禁止用旧信号出报告"
        ),
    ),
    FlagMapping(
        flag="BI_STALE",
        issue_code=IssueCode.SNAPSHOT,
        severity=Severity.HIGH,
        trigger=(
            "末笔止点距数据末根超过阈值（day>5 / 30min>10 / 5min>20 根），"
            "当前方向来自过期数据（audit_report.py STALE_BARS）"
        ),
        suggested_action=(
            "确认数据是否停在盘中快照或未定版；完成盘后定版同步并重新计算后再使用"
            "该级别方向"
        ),
    ),
    FlagMapping(
        flag="NOISE",
        issue_code=IssueCode.INVALID,
        severity=Severity.MEDIUM,
        trigger=(
            "末笔幅度低于噪声阈值（day<2% / 30min<1% / 5min<1.5%），"
            "方向无统计意义（audit_report.py NOISE_AMP）"
        ),
        suggested_action=(
            "将该级别方向降级为 flat / 不参与共振结论；待幅度放大或换用更高一级别确认"
        ),
    ),
    FlagMapping(
        flag="DIVERGE",
        issue_code=IssueCode.UNCONFIRMED,
        severity=Severity.MEDIUM,
        trigger=(
            "末笔方向与近 20 根收盘线性回归斜率方向冲突（|归一化斜率|>0.05%/根，"
            "audit_report.py SLIDE_N）"
        ),
        suggested_action=(
            "标记为待确认，不作为交易依据；人工复核近 20 根走势与末笔结构后再决定"
        ),
    ),
    FlagMapping(
        flag="ALGO_INCONSISTENT",
        issue_code=IssueCode.CORRUPT,
        severity=Severity.HIGH,
        trigger="30min 与 5min 末笔方向相反且两者幅度均非噪声",
        suggested_action=(
            "判定算法输出内部矛盾；暂停使用该票信号，检查分型/笔处理与多级别数据一致性"
        ),
    ),
)

FLAG_TO_MAPPING: dict[str, FlagMapping] = {item.flag: item for item in FLAG_MAPPINGS}
ISSUE_TO_MAPPING: dict[IssueCode, FlagMapping] = {
    item.issue_code: item for item in FLAG_MAPPINGS
}

# 外部脚本还会产出 DATA_*** / ALGO_NOBI；归并到 5 类映射，避免漏报。
_FLAG_ALIASES = {
    "DATA_***": "DATA_MISMATCH",
    "ALGO_NOBI": "NOISE",
}

_HISTORY_STATUS_ISSUES: dict[str, tuple[IssueCode, Severity, str, str]] = {
    "data_drift": (
        IssueCode.MISSING,
        Severity.HIGH,
        "复现判定 data_drift：重新加载的数据指纹与冻结记录不一致（与外部 DATA_MISMATCH 联动）",
        "核对上游数据是否被修订；重新同步并确认数据版本后重新冻结，禁止用旧信号出报告",
    ),
    "signal_diff": (
        IssueCode.INVALID,
        Severity.HIGH,
        "复现判定 signal_diff：同输入重算得到的信号与冻结信号不一致",
        "排查非确定性/未纳管状态；查看 differences 明细后决定修复或重新冻结",
    ),
    "code_diff": (
        IssueCode.UNCONFIRMED,
        Severity.HIGH,
        "复现判定 code_diff：策略或定义目录代码已变更",
        "确认策略变更是否有意；还原代码或重新冻结新版本",
    ),
    "config_diff": (
        IssueCode.UNCONFIRMED,
        Severity.MEDIUM,
        "复现判定 config_diff：配置/默认参数已漂移",
        "核对配置字段（如 slippage_bps）变更；还原配置或重新冻结",
    ),
    "error": (
        IssueCode.CORRUPT,
        Severity.HIGH,
        "复现判定 error：复现流程失败，无法完成判定",
        "查看 reproduce.jsonl 的 error 字段，修复前置条件后重试",
    ),
}


def _normalize_flag(flag: str) -> str:
    name = flag.strip()
    if name in FLAG_TO_MAPPING:
        return name
    if name in _FLAG_ALIASES:
        return _FLAG_ALIASES[name]
    if name.startswith("DATA_"):
        return "DATA_MISMATCH"
    return name


def mapping_for_flag(flag: str) -> FlagMapping | None:
    """外部红旗名 → 映射项；未知旗标返回 None。"""
    if not isinstance(flag, str) or not flag.strip():
        return None
    return FLAG_TO_MAPPING.get(_normalize_flag(flag))


def mapping_for_issue(issue_code: str | IssueCode) -> FlagMapping | None:
    """内部 IntegrityIssue.kind → 外部红旗映射项（反向对照）。

    注意：只覆盖 ``FLAG_MAPPINGS``（外部红旗表）。复现判定历史状态
    （``_HISTORY_STATUS_ISSUES``）共用同一个 ``kind`` 但严重度口径不同，
    按 ``kind`` 反查会低估 HIGH 项——需要历史映射时用
    ``mapping_table(include_history=True)`` 并读 ``source`` 字段。
    """
    try:
        code = IssueCode(str(issue_code))
    except ValueError:
        return None
    return ISSUE_TO_MAPPING.get(code)


def mapping_table(*, include_history: bool = False) -> list[dict[str, str]]:
    """双向对照表（红旗名 ↔ 严重度 ↔ 触发条件 ↔ 处置建议）。

    默认只返回外部红旗 ↔ IntegrityIssue 的 5 条映射（FLAG_MAPPINGS）；
    ``include_history=True`` 时追加复现判定状态（_HISTORY_STATUS_ISSUES）的映射，
    ``source`` 字段标注 ``quant-signal-audit`` 或 ``reproduce_history``，
    方便审计工具区分来源——两类映射共用 IssueCode，严重度口径不同。
    """
    return [
        {
            "flag": item.flag,
            "issue_code": item.issue_code.value,
            "kind": item.issue_code.value,
            "severity": item.severity.value,
            "trigger": item.trigger,
            "suggested_action": item.suggested_action,
            "source": "quant-signal-audit",
        }
        for item in FLAG_MAPPINGS
    ] + (
        [
            {
                "flag": status,
                "issue_code": spec[0].value,
                "kind": spec[0].value,
                "severity": spec[1].value,
                "trigger": spec[2],
                "suggested_action": spec[3],
                "source": "reproduce_history",
            }
            for status, spec in _HISTORY_STATUS_ISSUES.items()
        ]
        if include_history
        else []
    )


def _build_issue(
    *,
    code: IssueCode,
    severity: Severity,
    detail: str,
    suggested_action: str,
    source: str,
    **extra: Any,
) -> dict[str, Any]:
    detail_text = detail.strip() or f"{code.value} 异常"
    action_text = suggested_action.strip() or "请人工复核数据与信号"
    issue: dict[str, Any] = {
        "issue_code": code.value,
        "kind": code.value,
        "severity": severity.value,
        "detail": detail_text,
        "suggested_action": action_text,
        "source": source,
    }
    for key, value in extra.items():
        if value is not None:
            issue[key] = value
    return issue


def _issue_from_flag(flag: Mapping[str, Any]) -> dict[str, Any]:
    raw_type = str(flag.get("type") or flag.get("flag") or flag.get("kind") or "").strip()
    symbol = str(flag.get("code") or flag.get("symbol") or "").strip()
    level = str(flag.get("level") or "").strip()
    message = str(flag.get("msg") or flag.get("message") or flag.get("detail") or "").strip()
    detail_parts = [
        part for part in (
            f"[{raw_type or 'UNKNOWN'}]" if raw_type else "",
            symbol,
            level,
            message,
        ) if part
    ]
    detail = " ".join(detail_parts) or "外部审计红旗（无明细）"
    mapping = mapping_for_flag(raw_type) if raw_type else None
    if mapping is None:
        return _build_issue(
            code=IssueCode.UNCONFIRMED,
            severity=Severity.LOW,
            detail=f"{detail}（未在 5 类红旗映射表中的外部旗标）",
            suggested_action="人工核对外部审计旗标类型，必要时补充映射表后重新扫描",
            source="quant-signal-audit",
            flag=raw_type or None,
            symbol=symbol or None,
            level=level or None,
            message=message or None,
        )
    return _build_issue(
        code=mapping.issue_code,
        severity=mapping.severity,
        detail=detail,
        suggested_action=mapping.suggested_action,
        source="quant-signal-audit",
        flag=mapping.flag,
        external_flag=raw_type if raw_type != mapping.flag else None,
        symbol=symbol or None,
        level=level or None,
        message=message or None,
    )


def _issues_from_audit(record: Mapping[str, Any]) -> list[dict[str, Any]]:
    audit = record.get("audit")
    if not isinstance(audit, Mapping):
        return []
    issues: list[dict[str, Any]] = []
    flags = audit.get("flags")
    if isinstance(flags, Sequence) and not isinstance(flags, (str, bytes)):
        for flag in flags:
            if isinstance(flag, Mapping):
                issues.append(_issue_from_flag(flag))

    # flags 是截断后的明细（设计上限 200 条），by_type 是全量聚合计数；
    # 两者必须合并：by_type 计数超过 flags 明细条数的部分才是被截断漏掉的，
    # 只对差值补聚合条目，避免同一旗标重复报两次。
    by_type = audit.get("by_type")
    if isinstance(by_type, Mapping) and by_type:
        issues.extend(_issues_from_by_type(by_type, issues))
    elif str(audit.get("status") or "").lower() == "flagged":
        issues.append(_build_issue(
            code=IssueCode.UNCONFIRMED,
            severity=Severity.MEDIUM,
            detail="外部审计标记 flagged 但未提供旗标明细",
            suggested_action="重新运行 quant-signal-audit 并保存 audit_result_*.json 明细后复核",
            source="quant-signal-audit",
        ))
    return issues


def _issues_from_by_type(
    by_type: Mapping[str, Any],
    existing: Sequence[Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """把外部审计的按旗标聚合计数转成 Issue。

    只报差值：``by_type`` 计数超过 ``flags`` 明细条数的部分才是被截断漏掉的，
    避免同一旗标重复报两次。与 `_issue_from_flag` 共用同一套归一化/映射逻辑，
    保证对同一旗标给出同一种 kind/severity。
    """
    detail_counts: Counter[str] = Counter()
    if existing:
        for issue in existing:
            flag = issue.get("flag")
            if isinstance(flag, str) and flag:
                detail_counts[flag] += 1

    issues: list[dict[str, Any]] = []
    for flag_name, count in sorted(by_type.items()):
        try:
            numeric = int(count)
        except (TypeError, ValueError):
            numeric = 0
        if numeric <= 0:
            continue
        flag = str(flag_name).strip()
        truncated = numeric - detail_counts.get(flag, 0)
        if truncated <= 0:
            continue
        mapping = mapping_for_flag(flag)
        if mapping is None:
            issues.append(_build_issue(
                code=IssueCode.UNCONFIRMED,
                severity=Severity.LOW,
                detail=f"[{flag}] 外部审计报告计数 {numeric}，明细仅 {detail_counts.get(flag, 0)} 条，"
                       f"有 {truncated} 条被截断未展示",
                suggested_action="人工核对外部审计旗标类型，必要时补充映射表后重新扫描",
                source="quant-signal-audit",
                flag=flag,
            ))
        else:
            issues.append(_build_issue(
                code=mapping.issue_code,
                severity=mapping.severity,
                detail=f"[{mapping.flag}] 外部审计报告计数 {numeric}，明细仅 {detail_counts.get(flag, 0)} 条，"
                       f"有 {truncated} 条被截断未展示",
                suggested_action=mapping.suggested_action,
                source="quant-signal-audit",
                flag=mapping.flag,
            ))
    return issues


def _issues_from_history(history: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for entry in history:
        if not isinstance(entry, Mapping):
            continue
        status = str(entry.get("status") or "").strip()
        spec = _HISTORY_STATUS_ISSUES.get(status)
        if spec is None:
            continue
        code, severity, detail, action = spec
        key = (code.value, status)
        if key in seen:
            continue
        seen.add(key)
        created = entry.get("created_at") or entry.get("at") or entry.get("finished_at")
        detail_text = f"{detail}（{created}）" if created else detail
        issues.append(_build_issue(
            code=code,
            severity=severity,
            detail=detail_text,
            suggested_action=action,
            source="reproduce_history",
            status=status,
            created_at=created,
        ))
    return issues


def _finite(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _issues_from_signals(
    record: Mapping[str, Any],
    rows: Sequence[Any] | None,
) -> list[dict[str, Any]]:
    if rows is None:
        return []
    issues: list[dict[str, Any]] = []
    signal = record.get("signal") if isinstance(record.get("signal"), Mapping) else {}
    try:
        row_list = [list(row) for row in rows]
    except TypeError:
        return [_build_issue(
            code=IssueCode.CORRUPT,
            severity=Severity.HIGH,
            detail="signals.json 的 rows 结构无法解析",
            suggested_action="从原始回测重跑并重新冻结，不要手工编辑 signals.json",
            source="signals",
        )]

    expected_count = signal.get("row_count")
    if isinstance(expected_count, int) and len(row_list) != expected_count:
        issues.append(_build_issue(
            code=IssueCode.CORRUPT,
            severity=Severity.HIGH,
            detail=f"signals.json 行数 {len(row_list)} 与冻结记录 row_count {expected_count} 不一致",
            suggested_action="检查 signals.json 是否被截断或篡改；从原始回测重跑并重新冻结",
            source="signals",
        ))

    bad_rows: list[tuple[int, str]] = []
    for index, row in enumerate(row_list):
        if len(row) != len(SIGNAL_COLUMNS):
            bad_rows.append((index, "列数不符"))
            continue
        signal_date, symbol, side, _signal_id, score, price, _reason = row
        if not str(signal_date or "").strip():
            bad_rows.append((index, "signal_date 为空"))
        elif not str(symbol or "").strip():
            bad_rows.append((index, "symbol 为空"))
        elif str(side) not in ("buy", "sell"):
            bad_rows.append((index, f"side 无效: {side!r}"))
        elif score is not None and not _finite(score):
            bad_rows.append((index, f"score 非有限数值: {score!r}"))
        elif price is not None and not _finite(price):
            bad_rows.append((index, f"price 非有限数值: {price!r}"))
    if bad_rows:
        sample = "; ".join(f"row {index}: {why}" for index, why in bad_rows[:3])
        issues.append(_build_issue(
            code=IssueCode.INVALID,
            severity=Severity.MEDIUM,
            detail=f"信号行存在 {len(bad_rows)} 处非法值（{sample}）",
            suggested_action="核对信号规范化口径（symbol/side/score/price）；修复后重新冻结",
            source="signals",
            invalid_rows=len(bad_rows),
        ))

    # 行内可能含 list/dict 等不可哈希值（手工编辑 signals.json 的典型损坏形态）；
    # 先分离出来单独报 corrupt，剩余可哈希行才做重复检测，避免 Counter 抛
    # TypeError 导致整条扫描链路崩溃，或在 reproduce_pipeline 里被静默清空。
    hashable_rows: list[tuple[Any, ...]] = []
    unhashable_indices: list[int] = []
    for index, row in enumerate(row_list):
        candidate = tuple(row)
        try:
            hash(candidate)
        except TypeError:
            unhashable_indices.append(index)
        else:
            hashable_rows.append(candidate)
    if unhashable_indices:
        issues.append(_build_issue(
            code=IssueCode.CORRUPT,
            severity=Severity.HIGH,
            detail=f"信号行存在 {len(unhashable_indices)} 条不可哈希的损坏行（行号 {unhashable_indices[:5]}{'...' if len(unhashable_indices) > 5 else ''}）",
            suggested_action="signals.json 被手工编辑或写入非法嵌套值；从原始回测重跑并重新冻结，不要手工编辑",
            source="signals",
            unhashable_rows=len(unhashable_indices),
        ))

    row_counter = Counter(hashable_rows)
    duplicate_rows = sum(count - 1 for count in row_counter.values() if count > 1)
    if duplicate_rows:
        issues.append(_build_issue(
            code=IssueCode.INVALID,
            severity=Severity.MEDIUM,
            detail=f"信号行存在 {duplicate_rows} 条完全重复记录",
            suggested_action="检查信号去重逻辑（canonical_signal_rows 应已去重）；重新规范化并冻结",
            source="signals",
            duplicate_rows=duplicate_rows,
        ))

    if not bad_rows:
        columns = signal.get("columns")
        if not isinstance(columns, Sequence) or isinstance(columns, (str, bytes)) or not columns:
            columns = SIGNAL_COLUMNS
        try:
            actual_sha = signal_output_sha256(
                row_list,
                source=str(record.get("source") or ""),
                scope=str(record.get("scope") or ""),
                columns=[str(name) for name in columns],
            )
        except (ValueError, TypeError, KeyError, OverflowError):
            # source/scope 非法、行数超上限等可预期异常——这些情况下
            # 指纹算不出来本就是数据损坏的证据，不能静默放过。
            actual_sha = None
            issues.append(_build_issue(
                code=IssueCode.CORRUPT,
                severity=Severity.HIGH,
                detail="signals.json 的 signal_sha256 无法重算（source/scope 非法或行数超上限）",
                suggested_action="从原始回测重跑并重新冻结；检查冻结记录的 source/scope 字段",
                source="signals",
            ))
        except Exception:  # noqa: BLE001 — 非预期异常走兜底
            actual_sha = None
        expected_sha = signal.get("sha256")
        if actual_sha is not None and isinstance(expected_sha, str) and actual_sha != expected_sha:
            issues.append(_build_issue(
                code=IssueCode.CORRUPT,
                severity=Severity.HIGH,
                detail="signals.json 重算的 signal_sha256 与冻结记录不一致",
                suggested_action="检查 signals.json 是否被篡改；从原始回测重跑并重新冻结",
                source="signals",
            ))
    return issues


def scan_for_issues(
    freeze_id: str,
    *,
    data_dir: Path | str | None = None,
    record: Mapping[str, Any] | None = None,
    history: Sequence[Mapping[str, Any]] | None = None,
    signals: Sequence[Any] | None = None,
) -> list[dict[str, Any]]:
    """扫描一份冻结的 record + reproduce history + signals，输出 Issue 清单。"""
    resolved = _store_data_dir(data_dir)
    issues: list[dict[str, Any]] = []
    loaded_record: Mapping[str, Any] | None = record
    if loaded_record is None:
        try:
            loaded_record = load_signal_freeze(resolved, freeze_id)
        except SignalFreezeError as exc:
            if exc.code == ERROR_INTEGRITY_MISMATCH:
                # 冻结记录自身损坏时仍然继续扫描 audit/history/signals，
                # 把所有可获得的诊断都报出来，而不是只报一条就丢其余来源。
                issues.append(_build_issue(
                    code=IssueCode.CORRUPT,
                    severity=Severity.HIGH,
                    detail=f"冻结记录完整性校验失败: {exc}",
                    suggested_action=(
                        "冻结记录可能被事后编辑；核对 freeze.json / signals.json，"
                        "从原始回测重新冻结"
                    ),
                    source="freeze_record",
                ))
                # 记录自校验失败但 JSON 本身仍可解析——直接读原始内容继续扫描，
                # 让 audit/history/signals 的诊断不因一条记录损坏而全部丢失。
                try:
                    loaded_record = json.loads(
                        (resolved / "signal_freezes" / freeze_id / "freeze.json")
                        .read_text(encoding="utf-8")
                    )
                except (OSError, ValueError):
                    loaded_record = {}
            else:
                raise
    if not isinstance(loaded_record, Mapping):
        raise ValueError("record 必须是对象")

    if history is None:
        history = read_reproduce_history(
            freeze_id, limit=1_000_000, offset=0, data_dir=resolved,
        )
    issues.extend(_issues_from_audit(loaded_record))
    issues.extend(_issues_from_history(history))

    if signals is None:
        path = _freeze_dir(resolved, freeze_id) / "signals.json"
        if not path.is_file():
            issues.append(_build_issue(
                code=IssueCode.CORRUPT,
                severity=Severity.HIGH,
                detail="signals.json 缺失，无法核对信号快照",
                suggested_action="从原始回测重跑并重新冻结",
                source="signals",
            ))
        else:
            try:
                document = json.loads(path.read_text(encoding="utf-8"))
                rows = document.get("rows") if isinstance(document, Mapping) else None
                if isinstance(rows, list):
                    signals = rows
                else:
                    issues.append(_build_issue(
                        code=IssueCode.CORRUPT,
                        severity=Severity.HIGH,
                        detail="signals.json 缺少 rows 数组",
                        suggested_action="从原始回测重跑并重新冻结",
                        source="signals",
                    ))
            except (OSError, ValueError) as exc:
                issues.append(_build_issue(
                    code=IssueCode.CORRUPT,
                    severity=Severity.HIGH,
                    detail=f"signals.json 无法解析: {exc}",
                    suggested_action="从原始回测重跑并重新冻结",
                    source="signals",
                ))
    if signals is not None:
        issues.extend(_issues_from_signals(loaded_record, signals))
    return issues
