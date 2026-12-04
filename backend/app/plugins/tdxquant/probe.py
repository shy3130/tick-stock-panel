"""候选 Key 探测 — 独立子进程「格式 + 连通性」探测。

原生 DLL 每进程加载一次且绑定一个 token: 主进程可能已用旧 Key 加载,
候选 Key 无法在进程内替换, 因此探测必须另起进程(临时 lib 目录 +
TDX_AI_DATA_LIB 指向), 结论通过临时 JSON 文件回传。

可靠性设计(实测教训):
  - DLL 原生握手固定 ~30s(同 IP 并发会话疑似服务端节流), 超时必须 >45s;
  - 子进程可能在原生层直接死亡(段错误级, 无任何输出) — 每阶段把进度写入
    父进程指定的进度文件, 父进程据此定位死点并附退出码, 不再返回"无输出";
  - TDX 会话按 IP 复用: 同 IP 有活跃好 Key 会话时(常驻后端必然如此),
    错误 Key 的日K也能返回 ⇒ "无效 Key 拒绝"不可靠。本探测只验证
    格式 + 连通性; 服务端明确拒绝凭据/额度时拒绝保存。
    通过连接探测仍不代表所有数据接口的权限均可用。
"""
from __future__ import annotations

import json
import logging
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import date
from pathlib import Path

from tivelo_data.legacy.tdx_runtime import (
    TdxQuantAuthError,
    TdxQuantError,
    TdxQuantRateLimitError,
    _raise_response_error,
    historical_arguments,
)

from app.market_time import cn_today

logger = logging.getLogger(__name__)

_PROBE_ENV_KEY = "TDX_PROBE_CANDIDATE_KEY"
_PROBE_ENV_TMP = "TDX_PROBE_TMP_DIR"
# frozen 版哨兵: 桌面版没有可用的 python 解释器 (sys.executable 是应用本身,
# -c 会被 PyInstaller bootloader 无视而重启整个桌面应用), 因此以
# 「重执行自身 + 本哨兵」拉起 worker, 由 desktop.main 最先分发到 run_worker
_PROBE_ENV_WORKER = "TDX_PROBE_WORKER"

# dev 模式子进程入口: 直接调用本模块的 run_worker, 与 frozen 哨兵共用同一份实现
_SCRIPT = "from app.plugins.tdxquant.probe import run_worker; run_worker()"
_SYMBOL = "600519.SH"


def platform_problem() -> str | None:
    # 项目锁定的 tdxaidata wheel 只为 Linux 提供 x86-64 ELF。macOS 是通用二进制。
    if sys.platform == "linux" and (machine := platform.machine().lower()) not in {"x86_64", "amd64"}:
        return (
            f"通达信 Linux 行情库仅支持 x86_64，当前后端架构为 {machine}。"
            "请使用 x86_64 后端，或在支持 amd64 仿真的 Docker 中使用 --platform linux/amd64。"
        )
    return None


def _safe_detail(text: str, key: str, limit: int = 300) -> str:
    if key:
        text = text.replace(key, "[redacted]")
    text = re.sub(r"TDX-[\w-]+", "[redacted]", text, flags=re.IGNORECASE)
    return " ".join(text.split())[:limit]


def _has_price(value) -> bool:
    if isinstance(value, list):
        value = next(iter(value), None)
    if isinstance(value, bool):
        return False
    try:
        price = float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(price) and price > 0


def _market_fields(raw, key: str) -> dict:
    from tdxaidata import tqs

    _raise_response_error(raw, key)
    data = tqs._clean(raw)
    if isinstance(data, dict):
        data = data.get("Value", data)
    return data if isinstance(data, dict) else {}


def _has_daily_bar(data: dict) -> bool:
    dates, closes = data.get("Date"), data.get("Close")
    if not isinstance(dates, list) or not dates or not isinstance(closes, list) or len(closes) != len(dates):
        return False
    try:
        date.fromisoformat(str(dates[0]).strip()[:10])
    except ValueError:
        return False
    return _has_price(closes[0])


def _check_market(native, key: str, stage) -> str:
    stage("snapshot")
    snapshot_ok = False
    snapshot_issue = "行情快照未返回有效价格"
    for attempt in range(3):
        try:
            raw = native.get_market_snapshot_batch(_SYMBOL, "Now")
            data = _market_fields(raw, key)
            row = data.get(_SYMBOL, data)
            if isinstance(row, dict) and _has_price(row.get("Now")):
                snapshot_ok = True
                break
        except (TdxQuantAuthError, TdxQuantRateLimitError):
            raise
        except Exception as exc:  # noqa: BLE001 — SDK 冷启动或暂时不可用，保留原因
            snapshot_issue = f"行情快照请求失败（{_safe_detail(str(exc) or type(exc).__name__, key, 120)}）"
        if attempt < 2:
            time.sleep(1.2)

    # 沿用原有的一次日 K 探测。快照暂时无数据时，一条真实日 K 也能确认连接。
    stage("daily")
    daily_issue = "日 K 未返回有效记录"
    try:
        raw = native.get_his_dats(*historical_arguments(_SYMBOL, cn_today(), 1, "1d"))
        if _has_daily_bar(_market_fields(raw, key)):
            return "his_ok" if snapshot_ok else "daily_only"
    except (TdxQuantAuthError, TdxQuantRateLimitError):
        raise
    except Exception as exc:  # noqa: BLE001 — 同时报告两个接口的失败原因
        daily_issue = f"日 K 请求失败（{_safe_detail(str(exc) or type(exc).__name__, key, 120)}）"
    if snapshot_ok:
        return "snapshot_only"
    raise TdxQuantError(f"{snapshot_issue}。{daily_issue}。请检查后端与通达信的连接后重试。")


def run_worker() -> int:
    """探测 worker — 必须在独立子进程内执行 (见 run 的拉起方式)。

    从环境变量读候选 Key 与进度目录, 各阶段进度写入 progress.json,
    结论写入 result.json, 同时保留 stdout 输出供源码运行时诊断。
    复用 client.materialize_lib 保持与主进程同一套物化/写 token 逻辑。
    """
    key = os.environ.pop(_PROBE_ENV_KEY, "")
    tmp = Path(os.environ.pop(_PROBE_ENV_TMP, ""))
    os.environ.pop(_PROBE_ENV_WORKER, None)
    progress = tmp / "progress.json" if str(tmp) else None

    def stage(name: str, **extra) -> None:
        if progress is None:
            return
        try:
            progress.write_text(json.dumps({"stage": name, **extra}), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

    def report(payload: dict) -> None:
        if payload.get("reason"):
            payload["reason"] = _safe_detail(str(payload["reason"]), key)
        encoded = json.dumps(payload)
        # Windows console=False 下 stdout 被 _guard_streams 替换为空流,
        # 即使父进程 capture_output 也收不到 print, 必须用文件回传结论。
        try:
            (tmp / "result.json").write_text(encoded, encoding="utf-8")
        except OSError:
            logger.warning("TdxQuant 探测结果文件写入失败")
        print(encoded)

    try:
        stage("imports")
        from app.plugins.tdxquant import client as tc

        stage("materialize")
        dll = tc.materialize_lib(key, tmp)
        os.environ[tc.LIB_ENV] = str(dll)

        stage("load_dll")
        try:
            from tdxaidata.tdxaidata import _NativeTdxAiData

            native = _NativeTdxAiData.get_instance()
        except (OSError, AttributeError, ImportError) as exc:
            raise TdxQuantError(f"通达信原生行情库加载失败，请检查后端安装与运行依赖（{exc}）") from exc
        if native._dll is None:  # SDK 捕获加载错误后仍返回单例
            raise TdxQuantError("通达信原生行情库加载失败，请检查后端架构、安装包和系统运行依赖。")
        aux = _check_market(native, key, stage)
        stage("done", ok=True)
        report({"ok": True, "reason": "", "aux": aux})
    except TdxQuantAuthError as exc:
        stage("done", ok=False)
        report({"ok": False, "rejected": True, "reason": str(exc)})
    except TdxQuantRateLimitError:
        stage("done", ok=False)
        report({"ok": False, "reason": "通达信请求频率已达上限，请稍后重试。"})
    except Exception as exc:  # noqa: BLE001
        reason = _safe_detail(str(exc) or type(exc).__name__, key)
        stage("exception", reason=reason)
        report({"ok": False, "reason": reason})
    return 0


def _read_stage(tmp_dir: str) -> str:
    try:
        data = json.loads((Path(tmp_dir) / "progress.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — 进度文件缺失/损坏按未知处理
        return "未知(无进度文件)"
    stage = str(data.get("stage", "?"))
    if stage == "exception":
        return f"异常: {str(data.get('reason', ''))[:150]}"
    return stage


def _tail(text: str, key: str) -> str:
    lines = (text or "").strip().splitlines()
    return _safe_detail(lines[-1], key, 150) if lines else "(空)"


# 留出时间让后端在前端 75s 截止前回传阶段诊断, 避免浏览器先报笼统超时。
def run(api_key: str, timeout_s: float = 60.0) -> tuple[bool | None, str]:
    """True 表示行情可达，False 表示凭据被拒绝，None 表示未能完成验证。"""
    if not api_key:
        return False, "Key 为空"
    if problem := platform_problem():
        return None, problem
    backend_root = Path(__file__).resolve().parents[3]
    try:
        tmp_dir = tempfile.mkdtemp(prefix="tdx_probe_")
    except OSError:
        return None, "无法创建通达信验证临时目录，请检查后端临时目录的写入权限。"
    env = {
        **os.environ,
        _PROBE_ENV_KEY: api_key,
        _PROBE_ENV_TMP: tmp_dir,
        "PYTHONPATH": str(backend_root),
    }
    if getattr(sys, "frozen", False):
        # 打包版 sys.executable 是应用本身, `-c` 会被 bootloader 无视并重启
        # 整个桌面应用 — 必须裸重执行自身, 由 desktop.main 的哨兵分发 worker
        cmd = [sys.executable]
        env[_PROBE_ENV_WORKER] = "1"
    else:
        cmd = [sys.executable, "-c", _SCRIPT]
    try:
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=timeout_s,
                cwd=str(backend_root),
                env=env,
            )
        except subprocess.TimeoutExpired:
            stage = _safe_detail(_read_stage(tmp_dir), api_key)
            return None, f"探测超时({timeout_s:.0f}s, 停在阶段[{stage}])，请检查后端连接后重试"
        except OSError:
            return None, "探测进程启动失败，请检查客户端安装与运行权限"
        if proc.returncode == 0:
            try:
                result = (Path(tmp_dir) / "result.json").read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                result = ""
            for line in [result, *reversed((proc.stdout or "").splitlines())]:
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(payload, dict) or not isinstance(payload.get("ok"), bool):
                    continue
                if payload["ok"]:
                    if payload.get("aux") == "daily_only":
                        return True, "日 K 连接正常，实时快照暂未验证。"
                    return True, "快照连通正常。"
                reason = _safe_detail(str(payload.get("reason") or "未知原因"), api_key)
                return (False if payload.get("rejected") is True else None), f"探测失败: {reason}"
        # 无有效结论或非零退出: 原生层直接死亡或入口即崩, 用进度文件定位死点。
        stage = _read_stage(tmp_dir)
        message = (
            f"探测失败: 子进程死在阶段[{stage}], exit={proc.returncode}, "
            f"stderr={_tail(proc.stderr, api_key)}"
        )
        return None, _safe_detail(message, api_key)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
