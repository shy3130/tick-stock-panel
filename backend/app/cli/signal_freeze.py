"""信号冻结 CLI（v1）—— 四命令：freeze / verify / reproduce / list。

在 backend/ 目录下运行：

    python -m app.cli.signal_freeze freeze \
        --evidence=evidence.json --strategy=strategy.json \
        --config=config.json --signal=signals.json [--data-dir=<dir>]
    python -m app.cli.signal_freeze verify --freeze-id=<id> [--rerun] [--data-dir=<dir>]
    python -m app.cli.signal_freeze reproduce --freeze-id=<id> [--data-dir=<dir>]
    python -m app.cli.signal_freeze list [--limit=50] [--offset=0] [--data-dir=<dir>]

verify 缺省做静态预检（复核策略定义/配置/运行时，不重跑回测）；``--rerun`` 才会真实重跑。
退出码：0 = identical / identical_runtime_diff；2 = 各类 diff；3 = error；1 = 命令/参数错误。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import click

from app.backtest.api import signal_freeze as api
from app.backtest.signal_freeze import SignalFreezeError

_VERDICT_EXIT_CODES: dict[str, int] = {
    "identical": 0,
    "identical_runtime_diff": 0,
    "signal_diff": 2,
    "data_drift": 2,
    "config_diff": 2,
    "code_diff": 2,
    "error": 3,
}

_LIST_HEADER = "freeze_id  created_at  scope  signal_sha256  row_count"


def _resolve_data_dir(value: Path | None) -> Path:
    if value is not None:
        return Path(value)
    from app.config import settings

    return Path(settings.data_dir)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise click.ClickException(f"无法读取 {path}: {exc}") from exc
    except ValueError as exc:
        raise click.ClickException(f"{path} 不是合法 JSON: {exc}") from exc


def _signal_rows(document: Any) -> list:
    from app.backtest.signal_freeze import SIGNAL_COLUMNS

    if isinstance(document, dict) and isinstance(document.get("rows"), list):
        rows = document["rows"]
    elif isinstance(document, list):
        rows = document
    else:
        raise click.ClickException("信号文件必须是行数组或 signals.json（含 rows）")
    if rows and not isinstance(rows[0], dict):
        # 规范行数组（signals.json 的 rows）按固定列序还原为行映射
        return [dict(zip(SIGNAL_COLUMNS, row, strict=False)) for row in rows]
    return rows


def _echo_verdict(result: dict[str, Any]) -> None:
    click.echo(f"freeze_id: {result.get('freeze_id')}")
    click.echo(f"status: {result.get('status')}")
    click.echo(f"signal_sha256: {result.get('signal_sha256')}")
    click.echo(f"expected_signal_sha256: {result.get('expected_signal_sha256')}")
    differences = result.get("differences") or {}
    click.echo(
        "differences: missing={} extra={} changed={}".format(
            differences.get("missing", 0),
            differences.get("extra", 0),
            differences.get("changed", 0),
        )
    )
    if result.get("error"):
        click.echo(f"error: {result['error']}")


@click.group(help="信号冻结 CLI（v1）：freeze / verify / reproduce / list。")
def main() -> None:
    """信号冻结命令行入口。"""


@main.command("freeze")
@click.option(
    "--evidence", "evidence_path", required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="evidence JSON 文件（EvidenceRecorder.finish 口径）",
)
@click.option(
    "--strategy", "strategy_path", required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="策略快照 JSON 文件（含 id/backend/definitions/children，可含 sha256）",
)
@click.option(
    "--config", "config_path", required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="有效配置 JSON 文件（config.effective 口径）",
)
@click.option(
    "--signal", "signal_path", required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="信号行 JSON 文件（行数组或 signals.json）",
)
@click.option("--scope", default="daily_signals", show_default=True, help="信号域")
@click.option("--source", default="backtest_evidence", show_default=True, help="冻结来源")
@click.option("--run-id", "run_id", default=None, help="回测 run_id（缺省取 evidence.run_id）")
@click.option(
    "--data-dir", "data_dir", default=None,
    type=click.Path(file_okay=False, path_type=Path),
    help="数据目录（缺省 settings.data_dir）",
)
def freeze_command(
    evidence_path: Path,
    strategy_path: Path,
    config_path: Path,
    signal_path: Path,
    scope: str,
    source: str,
    run_id: str | None,
    data_dir: Path | None,
) -> None:
    """按 evidence + strategy + config + signal 建冻结。"""
    payload = {
        "evidence": _read_json(evidence_path),
        "strategy": _read_json(strategy_path),
        "config": _read_json(config_path),
        "signal_source": "explicit",
        "signals": _signal_rows(_read_json(signal_path)),
        "scope": scope,
        "source": source,
        "run_id": run_id,
    }
    try:
        result = api.create_signal_freeze(_resolve_data_dir(data_dir), payload)
    except (SignalFreezeError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"freeze_id: {result['freeze_id']}")
    click.echo(f"signal_sha256: {result['signal_sha256']}")
    click.echo(f"row_count: {result['row_count']}")
    click.echo(f"created: {str(result['created']).lower()}")


@main.command("verify")
@click.argument("freeze_id_arg", required=False, metavar="[FREEZE_ID]")
@click.option("--freeze-id", "freeze_id", default=None, help="冻结编号（64 位小写十六进制）")
@click.option("--rerun", is_flag=True, default=False, help="真实重跑回测后比对（缺省静态预检）")
@click.option(
    "--data-dir", "data_dir", default=None,
    type=click.Path(file_okay=False, path_type=Path),
    help="数据目录（缺省 settings.data_dir）",
)
@click.pass_context
def verify_command(
    ctx: click.Context,
    freeze_id_arg: str | None,
    freeze_id: str | None,
    rerun: bool,
    data_dir: Path | None,
) -> None:
    """验证冻结：静态预检，或 --rerun 重跑回测后比对。"""
    identifier = freeze_id or freeze_id_arg
    if not identifier:
        raise click.UsageError("缺少 --freeze-id")
    try:
        result = api.verify_freeze(_resolve_data_dir(data_dir), identifier, rerun=rerun)
    except (SignalFreezeError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    _echo_verdict(result)
    ctx.exit(_VERDICT_EXIT_CODES.get(str(result.get("status")), 3))


@main.command("reproduce")
@click.argument("freeze_id_arg", required=False, metavar="[FREEZE_ID]")
@click.option("--freeze-id", "freeze_id", default=None, help="冻结编号（64 位小写十六进制）")
@click.option(
    "--data-dir", "data_dir", default=None,
    type=click.Path(file_okay=False, path_type=Path),
    help="数据目录（缺省 settings.data_dir）",
)
@click.pass_context
def reproduce_command(
    ctx: click.Context,
    freeze_id_arg: str | None,
    freeze_id: str | None,
    data_dir: Path | None,
) -> None:
    """一键复现：重跑回测 + 比对 + 追加 reproduce.jsonl，并输出摘要。"""
    identifier = freeze_id or freeze_id_arg
    if not identifier:
        raise click.UsageError("缺少 --freeze-id")
    try:
        result = api.reproduce_freeze(_resolve_data_dir(data_dir), identifier)
    except (SignalFreezeError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    _echo_verdict(result)
    summary = result.get("reproduce") or {}
    click.echo(f"reproduce.jsonl: entries={summary.get('entries', 0)}")
    ctx.exit(_VERDICT_EXIT_CODES.get(str(result.get("status")), 3))


@main.command("list")
@click.option("--limit", default=50, show_default=True, type=int, help="每页条数")
@click.option("--offset", default=0, show_default=True, type=int, help="偏移量")
@click.option(
    "--data-dir", "data_dir", default=None,
    type=click.Path(file_okay=False, path_type=Path),
    help="数据目录（缺省 settings.data_dir）",
)
def list_command(limit: int, offset: int, data_dir: Path | None) -> None:
    """列出冻结记录（按 created_at 倒序）。"""
    try:
        result = api.list_freeze_index(_resolve_data_dir(data_dir), limit=limit, offset=offset)
    except (SignalFreezeError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(_LIST_HEADER)
    for item in result["items"]:
        click.echo(
            "{}  {}  {}  {}  {}".format(
                item.get("freeze_id"),
                item.get("created_at"),
                item.get("scope"),
                item.get("signal_sha256"),
                item.get("row_count"),
            )
        )
    click.echo(f"total: {result['total']} (limit={limit}, offset={offset})")


if __name__ == "__main__":
    main()

