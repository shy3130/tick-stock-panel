"""Pre-launch desktop storage UI: offline migration progress & fail-closed recovery.

All windows in this module run *before* ``DesktopStore`` or ``app.main`` starts:
  - Uses ``private_mode=True`` (no ``storage_path`` under ``data/``) so WebView
    never opens handles inside the source or target data directory.
  - Logs only to ``TSP-Config/migration.log`` (outside ``data/``).
"""
from __future__ import annotations

import html
import logging
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from app.services.data_dir_migration import (
    DataDirMigrationCancelledError,
    MigrationProgress,
    _is_forbidden_target,
    _is_symlink_or_reparse,
    execute_offline_migration,
    inspect_target_contents,
)
from app.services.storage_bootstrap import (
    MIGRATION_MARKER,
    StorageBootstrapError,
    check_pinned_data_dir_ready,
    clear_pending_migration,
    directory_token,
    load_storage_config,
    migration_log_path,
    reset_to_default_data_dir,
    set_direct_binding,
)

logger = logging.getLogger(__name__)


def _setup_migration_logging() -> None:
    log_path = migration_log_path()
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(log_path, mode="a", encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        logging.getLogger().addHandler(handler)
    except OSError:
        pass


def spawn_detached_desktop(extra_args: list[str] | None = None) -> None:
    """Launch a fresh detached instance of the current desktop executable."""
    args = [sys.executable]
    if not getattr(sys, "frozen", False):
        args.extend(["-m", "app.desktop"])
    if extra_args:
        args.extend(extra_args)

    env = dict(os.environ)
    if getattr(sys, "frozen", False):
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"

    kwargs: dict[str, Any] = {"env": env, "close_fds": True}
    if os.name == "nt":
        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
        kwargs["creationflags"] = creationflags
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(args, **kwargs)


def wait_for_pid_exit(pid: int, *, timeout_s: float = 15.0) -> bool:
    """Wait until ``pid`` exits so OS releases all DLLs and file handles."""
    if pid <= 0 or pid == os.getpid():
        return True
    from app.desktop import _pid_alive

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            # Brief grace pause for WebView2 child helper handles on Windows.
            time.sleep(0.3)
            return True
        time.sleep(0.2)
    return not _pid_alive(pid)


def _base_css() -> str:
    return """
    *{box-sizing:border-box}
    html,body{margin:0;height:100%;background:#0d1117;color:#e6edf3;
      font-family:-apple-system,BlinkMacSystemFont,"Microsoft YaHei",system-ui,sans-serif}
    body{display:flex;align-items:center;justify-content:center;padding:24px}
    .card{width:100%;max-width:560px;background:#161b22;border:1px solid #30363d;
      border-radius:12px;padding:24px 26px;box-shadow:0 12px 36px rgba(0,0,0,.45)}
    h1{margin:0 0 8px;font-size:18px;font-weight:600;color:#f0f6fc}
    .sub{font-size:13px;color:#8b949e;line-height:1.6;margin:0 0 16px;white-space:pre-line}
    .path{background:#0d1117;border:1px solid #30363d;border-radius:8px;padding:10px 12px;
      font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px;
      color:#c9d1d9;word-break:break-all;margin:8px 0 14px}
    .bar-wrap{height:10px;background:#21262d;border-radius:999px;overflow:hidden;margin:14px 0 8px}
    .bar{height:100%;width:0%;background:linear-gradient(90deg,#2f81f7,#3fb950);transition:width .2s}
    .meta{display:flex;justify-content:space-between;font-size:12px;color:#8b949e;margin-bottom:6px}
    .file{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:11px;color:#8b949e;
      white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-height:16px}
    .err{background:rgba(248,81,73,.12);border:1px solid rgba(248,81,73,.4);border-radius:8px;
      padding:10px 12px;font-size:12px;color:#ffa198;line-height:1.6;margin:12px 0;white-space:pre-line}
    .ok{background:rgba(63,185,80,.12);border:1px solid rgba(63,185,80,.4);border-radius:8px;
      padding:10px 12px;font-size:12px;color:#7ee787;line-height:1.6;margin:12px 0}
    .actions{display:flex;flex-wrap:wrap;gap:8px;margin-top:18px;justify-content:flex-end}
    button{border:1px solid #30363d;background:#21262d;color:#c9d1d9;border-radius:8px;
      padding:8px 14px;font-size:13px;cursor:pointer}
    button:hover:not(:disabled){background:#30363d}
    button:disabled{opacity:.5;cursor:not-allowed}
    button.primary{background:#238636;border-color:#2ea043;color:#fff}
    button.primary:hover:not(:disabled){background:#2ea043}
    button.danger{background:rgba(248,81,73,.15);border-color:rgba(248,81,73,.45);color:#ff7b72}
    button.danger:hover:not(:disabled){background:rgba(248,81,73,.25)}
    """


def run_offline_migration_gui(*, wait_pid: int | None = None) -> int:
    """Run pending data directory migration in a dedicated progress window."""
    _setup_migration_logging()
    if wait_pid and not wait_for_pid_exit(wait_pid, timeout_s=15.0):
        logger.error("旧实例尚未退出，保留迁移计划，未开始复制")
        return 1

    try:
        record = load_storage_config(strict=True)
    except StorageBootstrapError as exc:
        logger.error("读取迁移配置失败: %s", exc)
        return 1

    pending = record.get("pending_migration")
    if not pending:
        logger.info("无待执行迁移任务，直接启动主程序")
        spawn_detached_desktop()
        return 0

    source = Path(pending["source"])
    target = Path(pending["target"])
    mig_id = str(pending["id"])

    import webview  # type: ignore[import-not-found]

    state_lock = threading.Lock()
    cancel_event = threading.Event()
    state: dict[str, Any] = {
        "stage": "locking",
        "percent": 0.0,
        "copied_files": 0,
        "total_files": 0,
        "copied_bytes": 0,
        "total_bytes": 0,
        "reused_files": 0,
        "current_file": "",
        "message": "正在准备离线迁移…",
        "error": None,
        "done": False,
        "succeeded": False,
        "next_action": None,  # "launch" | "abort_and_launch" | "exit"
    }
    window_holder: list[Any] = []
    worker_holder: list[threading.Thread] = []

    def _start_worker() -> None:
        thread = threading.Thread(target=_run_worker, daemon=True, name="data-dir-migration")
        with state_lock:
            worker_holder.clear()
            worker_holder.append(thread)
        thread.start()

    def _on_progress(progress: MigrationProgress) -> None:
        with state_lock:
            state.update(progress.to_dict())

    def _run_worker() -> None:
        with state_lock:
            state["error"] = None
            state["done"] = False
            state["succeeded"] = False
            state["stage"] = "locking"
            state["message"] = "正在获取源目录独占锁并校验静止状态…"
        try:
            summary = execute_offline_migration(
                source,
                target,
                migration_id=mig_id,
                progress_cb=_on_progress,
                cancel_event=cancel_event,
                commit_bootstrap=True,
            )
            logger.info("离线迁移完成: %s", summary)
            with state_lock:
                state["done"] = True
                state["succeeded"] = True
                state["percent"] = 100.0
                state["stage"] = "completed"
                state["message"] = "迁移校验完成，正在自动重启 TSP…"
                state["next_action"] = "launch"
            time.sleep(0.8)
            if window_holder:
                window_holder[0].destroy()
        except DataDirMigrationCancelledError as exc:
            logger.info("迁移已取消: %s", exc)
            with state_lock:
                state["done"] = True
                state["succeeded"] = False
                state["stage"] = "cancelled"
                state["error"] = str(exc)
        except Exception as exc:
            logger.exception("离线迁移失败")
            with state_lock:
                state["done"] = True
                state["succeeded"] = False
                state["stage"] = "failed"
                state["error"] = f"{exc}\n\n原始数据已保留，请检查磁盘和目录状态后重试。"

    class _MigrationApi:
        def get_state(self) -> dict[str, Any]:
            with state_lock:
                return dict(state)

        def cancel(self) -> bool:
            with state_lock:
                if state["stage"] in ("committing", "completed"):
                    return False
                cancel_event.set()
                if not state["done"]:
                    state["message"] = "正在安全中止，等待当前文件写入结束…"
            return True

        def retry(self) -> bool:
            with state_lock:
                if not state["done"] or state["succeeded"]:
                    return False
                cancel_event.clear()
                state["done"] = False
            _start_worker()
            return True

        def abort_and_launch_old(self) -> bool:
            with state_lock:
                if not state["done"] or state["succeeded"]:
                    return False
                try:
                    clear_pending_migration(mig_id)
                except (StorageBootstrapError, OSError, ValueError) as exc:
                    state["error"] = str(exc)
                    return False
                state["next_action"] = "abort_and_launch"
            if window_holder:
                window_holder[0].destroy()
            return True

        def close_app(self) -> bool:
            with state_lock:
                state["next_action"] = "exit"
            if window_holder:
                window_holder[0].destroy()
            return True

    html_doc = f"""<!doctype html><html><head><meta charset="utf-8"><style>{_base_css()}</style></head>
<body><div class="card">
  <h1>正在迁移 TSP 数据目录</h1>
  <p class="sub">迁移过程在后台离线执行，全部校验通过后才会切换绑定；中途取消或断电不会影响原数据。</p>
  <div class="path">源目录：{html.escape(str(source))}<br>目标目录：{html.escape(str(target))}</div>
  <div class="meta"><span id="msg">准备中…</span><span id="pct">0%</span></div>
  <div class="bar-wrap"><div class="bar" id="bar"></div></div>
  <div class="meta"><span id="files">0 / 0 文件</span><span id="bytes">0 GB / 0 GB</span></div>
  <div class="file" id="cur"></div>
  <div id="err" class="err" style="display:none"></div>
  <div id="ok" class="ok" style="display:none"></div>
  <div class="actions">
    <button id="btnCancel" onclick="doCancel()">取消迁移</button>
    <button id="btnRetry" class="primary" style="display:none" onclick="doRetry()">重试迁移</button>
    <button id="btnOld" style="display:none" onclick="doOld()">放弃并用原目录启动</button>
  </div>
</div>
<script>
function fmt(b){{
  if(!b) return '0.00 GB';
  if(b < 1024*1024) return (b/1024).toFixed(1)+' KB';
  if(b < 1024*1024*1024) return (b/1024/1024).toFixed(1)+' MB';
  return (b/1024/1024/1024).toFixed(2)+' GB';
}}
async function poll(){{
  if(!window.pywebview || !window.pywebview.api) return;
  const s = await window.pywebview.api.get_state();
  document.getElementById('msg').textContent = s.message || s.stage;
  document.getElementById('pct').textContent = (s.percent ?? 0).toFixed(1) + '%';
  document.getElementById('bar').style.width = Math.min(100, s.percent ?? 0) + '%';
  document.getElementById('files').textContent = `${{s.copied_files}} / ${{s.total_files}} 文件` + (s.reused_files ? `（已复用 ${{s.reused_files}}）` : '');
  document.getElementById('bytes').textContent = `${{fmt(s.copied_bytes)}} / ${{fmt(s.total_bytes)}}`;
  document.getElementById('cur').textContent = s.current_file || '';
  const errEl = document.getElementById('err');
  const okEl = document.getElementById('ok');
  if(s.error){{
    errEl.style.display = 'block'; errEl.textContent = s.error;
    document.getElementById('btnCancel').style.display = 'none';
    document.getElementById('btnRetry').style.display = 'inline-block';
    document.getElementById('btnOld').style.display = 'inline-block';
  }} else if(s.succeeded){{
    errEl.style.display = 'none';
    okEl.style.display = 'block'; okEl.textContent = s.message;
    document.getElementById('btnCancel').style.display = 'none';
  }} else {{
    errEl.style.display = 'none'; okEl.style.display = 'none';
    document.getElementById('btnCancel').style.display = s.stage === 'committing' ? 'none' : 'inline-block';
    document.getElementById('btnRetry').style.display = 'none';
    document.getElementById('btnOld').style.display = 'none';
  }}
}}
async function doCancel(){{
  document.getElementById('btnCancel').disabled = true;
  await window.pywebview.api.cancel();
}}
async function doRetry(){{
  if (await window.pywebview.api.retry()) document.getElementById('btnCancel').disabled = false;
}}
async function doOld(){{
  await window.pywebview.api.abort_and_launch_old();
}}
setInterval(poll, 250);
window.addEventListener('pywebviewready', poll);
</script></body></html>"""

    api = _MigrationApi()
    window = webview.create_window(
        "TSP — 数据目录迁移",
        html=html_doc,
        width=620,
        height=430,
        resizable=False,
        confirm_close=False,
        js_api=api,
    )
    window_holder.append(window)

    def _on_start() -> None:
        window.show()
        _start_worker()

    webview.start(_on_start, debug=False, private_mode=True)

    with state_lock:
        active_worker = worker_holder[-1] if worker_holder else None
        stage = state["stage"]
    if active_worker is not None and active_worker.is_alive():
        if stage not in ("committing", "completed"):
            cancel_event.set()
        active_worker.join(timeout=10.0)

    with state_lock:
        action = state["next_action"]
        succeeded = state["succeeded"]

    if action in ("launch", "abort_and_launch") or succeeded:
        spawn_detached_desktop()
        return 0
    return 1


def _open_recovery_window(
    *,
    title: str,
    heading: str,
    subtitle: str,
    path_text: str,
    mode: str,  # "missing_pinned" | "pending_migration" | "corrupt_config"
    migration_id: str | None = None,
) -> str:
    """Display interactive startup recovery dialog and return user decision."""
    import webview  # type: ignore[import-not-found]

    result = {"action": "exit", "error": ""}
    pending_relocate: dict[str, Path | None] = {"path": None}
    window_holder: list[Any] = []

    def _validate_relocate_candidate(chosen: Path) -> tuple[bool, str | None]:
        if _is_symlink_or_reparse(chosen) or not chosen.is_dir():
            return False, f"所选路径无效或为符号链接：{chosen}"
        resolved = chosen.resolve()
        if _is_symlink_or_reparse(resolved):
            return False, f"所选路径包含符号链接或目录联接：{chosen}"
        forbidden = _is_forbidden_target(resolved)
        if forbidden:
            return False, forbidden
        marker = resolved / MIGRATION_MARKER
        if marker.exists() or marker.is_symlink():
            return False, "所选目录包含未完成的迁移记录，不能直接绑定"
        probe = resolved / f".tsp_boot_probe_{uuid.uuid4().hex}"
        try:
            with probe.open("x", encoding="utf-8") as stream:
                stream.write("ok")
        finally:
            probe.unlink(missing_ok=True)
        return True, None

    class _RecoveryApi:
        def retry_check(self) -> dict[str, Any]:
            pending_relocate["path"] = None
            ok, reason, _ = check_pinned_data_dir_ready()
            if ok:
                result["action"] = "continue"
                if window_holder:
                    window_holder[0].destroy()
                return {"ok": True}
            return {"ok": False, "error": reason or "目录仍不可用"}

        def relocate(self) -> dict[str, Any]:
            pending_relocate["path"] = None
            if not window_holder:
                return {"ok": False, "error": "窗口未就绪"}
            selected = window_holder[0].create_file_dialog(webview.FOLDER_DIALOG)
            if not selected:
                return {"ok": False, "cancelled": True}
            raw_selected = selected if isinstance(selected, str) else str(selected[0])
            chosen = Path(raw_selected).expanduser()
            try:
                ok_cand, err_msg = _validate_relocate_candidate(chosen)
                if not ok_cand:
                    return {"ok": False, "error": err_msg or "所选目录不可用"}
                resolved = chosen.resolve()
                record = load_storage_config()
                token = record.get("active_token")
                if token and directory_token(resolved) == token:
                    set_direct_binding(resolved)
                    result["action"] = "continue"
                    window_holder[0].destroy()
                    return {"ok": True}

                info = inspect_target_contents(resolved)
                if not info["has_tsp_signature"]:
                    return {
                        "ok": False,
                        "error": (
                            "所选目录既不是原绑定目录，也未发现 TSP 数据结构（如 user_data / kline_daily）。\n"
                            "请连接原磁盘或选择包含 TSP 数据的备份目录；如需空库启动请点击「恢复默认目录」。"
                        ),
                    }
                pending_relocate["path"] = resolved
                matched = "、".join(info["matched_entries"][:5])
                return {
                    "ok": False,
                    "needs_confirm": True,
                    "error": (
                        "所选目录与原绑定标识不一致（可能是手动恢复的备份盘或旧版目录），"
                        f"已检测到 TSP 数据结构（{matched}）：\n{resolved}\n"
                        "如确认切换到该目录，请点击「确认改绑到所选目录」。"
                    ),
                }
            except (OSError, StorageBootstrapError, ValueError) as exc:
                return {"ok": False, "error": f"所选目录不可用：{exc}"}

        def confirm_relocate(self) -> dict[str, Any]:
            chosen = pending_relocate.get("path")
            pending_relocate["path"] = None
            if chosen is None:
                return {"ok": False, "error": "请先点击「重新定位目录」选择目标文件夹"}
            try:
                ok_cand, err_msg = _validate_relocate_candidate(chosen)
                if not ok_cand:
                    return {"ok": False, "error": err_msg or "所选目录不可用"}
                info = inspect_target_contents(chosen)
                if not info["has_tsp_signature"]:
                    return {"ok": False, "error": "所选目录已不包含 TSP 数据结构，已取消改绑"}
                set_direct_binding(chosen)
            except (OSError, StorageBootstrapError, ValueError) as exc:
                return {"ok": False, "error": f"改绑所选目录失败：{exc}"}
            result["action"] = "continue"
            if window_holder:
                window_holder[0].destroy()
            return {"ok": True}

        def resume_migration(self) -> dict[str, Any]:
            pending = load_storage_config(strict=False).get("pending_migration")
            if not pending or pending["id"] != migration_id:
                return {"ok": False, "error": "迁移计划已变化，请重新启动"}
            result["action"] = "resume_migration"
            if window_holder:
                window_holder[0].destroy()
            return {"ok": True}

        def abort_migration(self) -> dict[str, Any]:
            if not migration_id:
                return {"ok": False, "error": "没有待处理的迁移计划"}
            try:
                clear_pending_migration(migration_id)
            except (StorageBootstrapError, OSError, ValueError) as exc:
                return {"ok": False, "error": str(exc)}
            result["action"] = "continue"
            if window_holder:
                window_holder[0].destroy()
            return {"ok": True}

        def reset_default(self) -> dict[str, Any]:
            reset_to_default_data_dir()
            result["action"] = "continue"
            if window_holder:
                window_holder[0].destroy()
            return {"ok": True}

        def quit_app(self) -> None:
            result["action"] = "exit"
            if window_holder:
                window_holder[0].destroy()

    if mode == "pending_migration":
        buttons_html = """
        <button class="primary" onclick="act('resume_migration')">继续迁移（断点续传）</button>
        <button onclick="act('abort_migration')">放弃迁移，用原目录启动</button>
        <button onclick="act('quit_app')">退出</button>
        """
    elif mode == "corrupt_config":
        buttons_html = """
        <button class="danger" onclick="confirmReset()">重置为默认目录并启动</button>
        <button onclick="act('quit_app')">退出</button>
        """
    else:
        buttons_html = """
        <button class="primary" onclick="act('retry_check')">重新检测</button>
        <button onclick="act('relocate')">重新定位目录</button>
        <button id="btnConfirmRelocate" class="primary" style="display:none" onclick="act('confirm_relocate')">确认改绑到所选目录</button>
        <button class="danger" onclick="confirmReset()">恢复默认目录</button>
        <button onclick="act('quit_app')">退出</button>
        """

    html_doc = f"""<!doctype html><html><head><meta charset="utf-8"><style>{_base_css()}</style></head>
<body><div class="card">
  <h1>{html.escape(heading)}</h1>
  <p class="sub">{html.escape(subtitle)}</p>
  <div class="path">{html.escape(path_text)}</div>
  <div id="err" class="err" style="display:none"></div>
  <div class="actions">{buttons_html}</div>
</div>
<script>
let resetArmed = false;
function showErr(msg){{
  const el = document.getElementById('err');
  el.style.display = msg ? 'block' : 'none';
  el.textContent = msg || '';
}}
function setConfirmRelocate(visible){{
  const btn = document.getElementById('btnConfirmRelocate');
  if(btn) btn.style.display = visible ? 'inline-block' : 'none';
}}
async function act(fn){{
  showErr('');
  if(fn !== 'confirm_relocate') setConfirmRelocate(false);
  const res = await window.pywebview.api[fn]();
  if(res && res.needs_confirm) setConfirmRelocate(true);
  if(res && res.error) showErr(res.error);
}}
async function confirmReset(){{
  if(!resetArmed){{
    resetArmed = true;
    showErr('再次点击「恢复默认目录」确认：不会删除外置盘上的原数据，程序将以系统默认数据目录启动。');
    return;
  }}
  await act('reset_default');
}}
</script></body></html>"""

    window = webview.create_window(
        title,
        html=html_doc,
        width=600,
        height=390,
        resizable=False,
        confirm_close=False,
        js_api=_RecoveryApi(),
    )
    window_holder.append(window)
    webview.start(lambda: window.show(), debug=False, private_mode=True)
    return result["action"]


def ensure_desktop_storage_ready() -> tuple[str, int]:
    """Run before ``DesktopStore`` / ``app.main`` on frozen desktop startup.

    Returns ``("proceed", 0)`` to continue normal boot, ``("migrate", 0)`` if
    user chose to resume an interrupted migration, or ``("exit", code)``.
    """
    if os.environ.get("DATA_DIR", "").strip() or os.environ.get("TSP_DOCKER") == "1":
        return "proceed", 0

    try:
        record = load_storage_config(strict=True)
    except StorageBootstrapError as exc:
        logger.error("存储引导配置损坏: %s", exc)
        action = _open_recovery_window(
            title="TSP — 存储配置异常",
            heading="数据目录引导配置无法读取",
            subtitle=f"{exc}\n\n为保护数据安全，程序已停止自动建库。",
            path_text=str(migration_log_path().parent),
            mode="corrupt_config",
        )
        return ("proceed", 0) if action == "continue" else ("exit", 1)

    pending = record.get("pending_migration")
    if pending:
        action = _open_recovery_window(
            title="TSP — 检测到未完成迁移",
            heading="上次数据目录迁移尚未完成",
            subtitle="你可以继续断点续传（已拷贝并通过校验的文件会自动跳过），或放弃本次迁移直接用原目录启动。",
            path_text=f"源目录：{pending['source']}\n目标目录：{pending['target']}",
            mode="pending_migration",
            migration_id=pending["id"],
        )
        if action == "resume_migration":
            return "migrate", 0
        if action == "continue":
            return ensure_desktop_storage_ready()
        return "exit", 0

    ok, reason, target = check_pinned_data_dir_ready()
    if not ok:
        logger.error("绑定的数据目录不可用: %s (%s)", target, reason)
        action = _open_recovery_window(
            title="TSP — 数据目录不可用",
            heading="无法访问已绑定的数据目录",
            subtitle=reason or "请检查外置硬盘是否已连接，程序不会自动新建空库以免覆盖或丢失数据。",
            path_text=str(target or ""),
            mode="missing_pinned",
        )
        if action == "continue":
            return "proceed", 0
        return "exit", 1

    return "proceed", 0
