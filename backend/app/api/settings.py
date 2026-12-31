"""设置 API — Key 配置 / 模式切换。

提供面向非开发者的 UI 配置入口,避免逼用户改 .env。
"""
from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app import secrets_store
from app.api.auth import require_management
from app.data_providers.custom.config import MAX_TIMEOUT
from app.data_providers.custom.loader import SourceRevisionConflictError, get_editor_config
from app.services import screener_column_profiles
from app.services.preferences import STOCK_PREVIEW_DAILY_BARS_MAX
from app.services.stock_info_bar import StockInfoBarLayout
from app.tickflow import client as tf_client
from app.tickflow.policy import (
    detect_capabilities,
    extras_caps,
    missing_caps,
    probe_log,
    tier_label,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/settings", tags=["settings"])
_MANAGE = [Depends(require_management)]

# 默认端点 —— endpoints.json 列表第一项,UI"当前使用"始终对齐此项。
# 注意:Free 模式 SDK 实际走 free-api(免费数据通道),但 UI 显示统一用默认节点。
DEFAULT_PAID_ENDPOINT = "https://api.tickflow.org"


def _sync_financial_scheduler_caps(app_state, capset) -> None:
    """把重新探测出的能力同步给财务调度器。

    app.state.capabilities 在此已更新, 但 FinancialScheduler 在启动时捕获的是旧引用,
    需显式刷新, 否则用户升级到 Expert 后点「全部同步」仍会因调度器读旧 capset 而被拒。
    """
    fs = getattr(app_state, "financial_scheduler", None)
    if fs is None:
        return
    try:
        fs.update_capabilities(capset)
    except Exception as e:  # noqa: BLE001
        logging.getLogger(__name__).warning("update financial_scheduler capabilities failed: %s", e)


class TickflowKeyIn(BaseModel):
    api_key: str


@router.get("")
def get_settings() -> dict:
    """返回当前配置概况(Key 脱敏)。"""
    from app.config import settings
    from app.services import preferences
    from app.services.ai_provider import (
        ai_configured,
        current_ai_context_window,
        current_ai_max_output_tokens,
        current_ai_model,
        current_ai_protocol,
        current_ai_round_checkpoint,
        current_codex_command,
        current_codex_model,
        current_codex_reasoning_effort,
        current_openai_model,
        current_openai_reasoning_effort,
    )

    key = secrets_store.get_tickflow_key()
    ai_provider = secrets_store.get_ai_config("ai_provider", settings.ai_provider)
    return {
        "mode": tf_client.current_mode(),
        "tickflow_api_key_masked": secrets_store.mask(key),
        "has_tickflow_key": bool(key),
        "tier_label": tier_label(),
        "current_endpoint": tf_client.current_endpoint(),
        "probe_log": probe_log(),
        "missing_caps": missing_caps(),
        "extras_caps": extras_caps(),
        # 首次使用引导
        "onboarding_completed": preferences.get_onboarding_completed(),
        # 配置文件位置 (AI 与数据源 Key 统一存放, 支持外部编辑后热加载)
        "secrets_path": str(secrets_store.file_path()),
        # AI 配置
        "ai_provider": ai_provider,
        "ai_protocol": current_ai_protocol(),
        "ai_base_url": secrets_store.get_ai_config("ai_base_url", settings.ai_base_url),
        "ai_api_key_masked": secrets_store.mask(secrets_store.get_ai_key()),
        "has_ai_key": bool(secrets_store.get_ai_key()),
        "ai_configured": ai_configured(ai_provider),
        "ai_model": current_ai_model(),
        "ai_openai_model": current_openai_model(),
        "ai_reasoning_effort": current_openai_reasoning_effort(),
        "ai_codex_model": current_codex_model(),
        "ai_codex_command": current_codex_command(),
        "ai_codex_reasoning_effort": current_codex_reasoning_effort(),
        "ai_user_agent": secrets_store.get_ai_config("ai_user_agent", settings.ai_user_agent),
        "ai_max_output_tokens": current_ai_max_output_tokens(),
        "ai_context_window": current_ai_context_window(),
        "ai_round_checkpoint": current_ai_round_checkpoint(),
    }


class SwitchEndpointIn(BaseModel):
    url: str


@router.post("/switch_endpoint")
def switch_endpoint(req: SwitchEndpointIn, request: Request) -> dict:
    """切换 TickFlow 端点并立即生效。

    端点切换仅对付费档(starter+,走 api.tickflow.org)有意义;
    none/free 档运行在 free-api 服务器,无付费端点权限,禁止切换。
    """
    # none/free 档没有付费端点权限,禁止切换
    if tf_client.current_mode() != "api_key":
        return {"ok": False, "error": "当前档位无法切换端点,仅付费套餐(Starter+)支持"}

    url = req.url.strip().rstrip("/")
    if not url.startswith("https://"):
        return {"ok": False, "error": "仅支持 HTTPS 端点"}

    # 持久化到 secrets.json
    secrets_store.save({"tickflow_base_url": url})
    # 重置客户端，下次调用自动用新端点
    tf_client.reset_clients()

    return {
        "ok": True,
        "current_endpoint": tf_client.current_endpoint(),
    }


@router.post("/tickflow-key")
def save_tickflow_key(req: TickflowKeyIn, request: Request) -> dict:
    """保存 TickFlow API Key 并立即重新探测能力。

    先探后存(关键改动,修复乱填 key 也会被持久化的问题):
      1. 临时用新 key 探测(付费端点),判定档位
      2. 判定为 none(连单只日K都拿不到)→ key 无效:不存,清除已存的,
         返回 {ok: false, reason: "invalid"},前端提示「Key 无效」
      3. 判定为 free(免费有效 key)→ 存 key,客户端切到 free-api 服务器
      4. 判定为 starter+ → 存 key,切到付费端点(现有逻辑)

    端点联动:从无 key 升级到付费 key 时,残留的 free-api 端点不可用,
    故自动切到默认付费端点(api.tickflow.org);free 档则清除自定义端点。
    """
    from app.tickflow.policy import (
        base_tier_name,
        is_invalid_key,
    )

    key = req.api_key.strip()
    if not key:
        return {"ok": False, "error": "key empty"}

    # ===== 1) 临时存 key + 重置客户端,让探测走付费端点 =====
    secrets_store.save({"tickflow_api_key": key})
    tf_client.reset_clients()

    # 立即重新探测(此时 client 已按档位判定,但首次探测必然走付费端点验证)
    capset = detect_capabilities(force=True)
    request.app.state.capabilities = capset
    _sync_financial_scheduler_caps(request.app.state, capset)

    # ===== 2) 判定为无效 key(连单只日K都拿不到)→ 不存,清除 =====
    if is_invalid_key() or base_tier_name() == "none":
        # 无效 key:清除刚存的,避免乱填被持久化;退回 none 档
        secrets_store.clear("tickflow_api_key", "tickflow_base_url")
        tf_client.reset_clients()
        capset = detect_capabilities(force=True)
        request.app.state.capabilities = capset
        _sync_financial_scheduler_caps(request.app.state, capset)
        return {
            "ok": False,
            "reason": "invalid",
            "error": "Key 无效或已过期,请检查后重试",
            "mode": "none",
            "tier_label": tier_label(),
            "current_endpoint": tf_client.current_endpoint(),
            "probe_log": [],
            "capabilities_count": len(capset.all()),
        }

    # ===== 3) free 档(免费有效 key)→ 存 key,切到 free-api 服务器 =====
    if base_tier_name() == "free":
        # 免费档运行时走 free-api 服务器,清除付费端点的自定义配置
        secrets_store.clear("tickflow_base_url")
        tf_client.reset_clients()
        return {
            "ok": True,
            "tickflow_api_key_masked": secrets_store.mask(key),
            "mode": "free",
            "tier_label": tier_label(),
            "current_endpoint": tf_client.current_endpoint(),
            "probe_log": [],
            "capabilities_count": len(capset.all()),
        }

    # ===== 4) starter+ 付费档 → 确保走付费端点(现有逻辑) =====
    # 若之前是 none/free(无自定义付费端点),切到默认付费端点
    base = secrets_store.load().get("tickflow_base_url")
    if not base:
        secrets_store.save({"tickflow_base_url": DEFAULT_PAID_ENDPOINT})
    tf_client.reset_clients()

    return {
        "ok": True,
        "tickflow_api_key_masked": secrets_store.mask(key),
        "mode": "api_key",
        "tier_label": tier_label(),
        "current_endpoint": tf_client.current_endpoint(),
        "probe_log": [],
        "capabilities_count": len(capset.all()),
    }


@router.delete("/tickflow-key")
def clear_tickflow_key(request: Request) -> dict:
    """清除 Key,退回无档(none)。

    同时清除 tickflow_base_url(测速切换的自定义端点),使客户端走 free-api
    服务器取历史日K;档位标签为 None(无档)。
    """
    secrets_store.clear("tickflow_api_key", "tickflow_base_url")
    tf_client.reset_clients()

    capset = detect_capabilities(force=True)
    request.app.state.capabilities = capset
    _sync_financial_scheduler_caps(request.app.state, capset)

    return {
        "ok": True,
        "mode": "none",
        "tier_label": tier_label(),
        "current_endpoint": tf_client.current_endpoint(),
        "capabilities_count": len(capset.all()),
    }


@router.post("/onboarding/complete")
def complete_onboarding() -> dict:
    """标记首次使用向导完成。

    写入 preferences.json,前端守卫据此判断是否需要再次展示向导。
    跨设备/清缓存安全 —— 状态落在后端文件,不依赖浏览器本地存储。
    """
    from app.services import preferences
    done = preferences.set_onboarding_completed(True)
    return {"ok": True, "onboarding_completed": done}


class AiSettingsIn(BaseModel):
    provider: str = "openai_compat"
    base_url: str = ""
    api_key: str | None = None
    model: str = ""
    protocol: str = ""              # chat_completions | responses; 空=保持原值
    reasoning_effort: str = Field(default="high", max_length=64)
    codex_command: str = ""
    codex_reasoning_effort: str = ""
    user_agent: str = ""
    max_output_tokens: int | None = None   # 输出上限, 钳制所有任务的 max_tokens
    context_window: int | None = None      # 输入上下文窗口上限 (约 token)
    round_checkpoint: int | None = None    # 助手工具轮次检查点; 0=不检查


class AiTestIn(BaseModel):
    """草稿连通性测试入参 — 只读表单值, 与保存完全解耦。"""

    provider: str = "openai_compat"
    base_url: str = ""
    api_key: str | None = None      # 留空回退已保存 Key (改模型/协议不必重输)
    model: str = ""
    protocol: str = ""


@router.post("/ai/test")
async def test_ai_settings(req: AiTestIn) -> dict:
    """用当前表单值发一次最小请求验证连通性, 不保存/不修改任何配置。

    与 POST /ai (保存) 解耦: 测试失败不影响已保存配置, 状态栏也不会把
    未验证的草稿展示为已生效。错误保留 200 包体 (ok=false), 由前端内联
    展示在测试结果徽章, 不触发全局 toast。
    """
    from app.services.ai_provider import (
        RESPONSES_PROTOCOL,
        _format_openai_error,
        _is_openai_transport_error,
        probe_ai_config,
    )

    provider = req.provider or "openai_compat"
    api_key = (req.api_key or "").strip() or (secrets_store.get_ai_key() or "")
    protocol = req.protocol if req.protocol == RESPONSES_PROTOCOL else ""
    try:
        text = await probe_ai_config(
            provider=provider,
            api_key=api_key,
            base_url=req.base_url.strip(),
            model=req.model.strip(),
            protocol=protocol,
        )
    except Exception as exc:  # noqa: BLE001 — 连通性测试: 任何异常都转为结果回报
        detail = str(exc) or repr(exc)
        if _is_openai_transport_error(exc):
            detail = _format_openai_error(exc)
        return {"ok": False, "error": detail, "error_type": type(exc).__name__}
    return {"ok": True, "model": req.model.strip() or provider, "response": text[:80]}


@router.post("/ai")
def save_ai_settings(req: AiSettingsIn) -> dict:
    """保存 AI 配置（全部持久化到 secrets.json）"""
    from app.config import settings
    from app.services.ai_provider import (
        CHAT_COMPLETIONS_PROTOCOL,
        OPENAI_PROVIDER,
        RESPONSES_PROTOCOL,
        ai_configured,
        current_ai_context_window,
        current_ai_max_output_tokens,
        current_ai_model,
        current_ai_protocol,
        current_ai_provider,
        current_ai_round_checkpoint,
        current_codex_command,
        current_codex_model,
        current_codex_reasoning_effort,
        current_openai_model,
        current_openai_reasoning_effort,
        normalize_codex_command,
        normalize_codex_model,
        normalize_codex_reasoning_effort,
    )

    updates: dict = {}
    if req.provider:
        updates["ai_provider"] = req.provider
        settings.ai_provider = req.provider
    if req.provider == "codex_cli":
        updates["ai_codex_model"] = normalize_codex_model(req.model)
        try:
            codex_command = normalize_codex_command(req.codex_command)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        codex_reasoning_effort = normalize_codex_reasoning_effort(req.codex_reasoning_effort)
        updates["ai_codex_command"] = codex_command
        updates["ai_codex_reasoning_effort"] = codex_reasoning_effort
        settings.ai_codex_command = codex_command
        settings.ai_codex_reasoning_effort = codex_reasoning_effort
    else:
        if req.base_url:
            updates["ai_base_url"] = req.base_url
            settings.ai_base_url = req.base_url
        if req.protocol:
            # 协议仅对 openai/openai_compat 有意义; 非法值 fail-loud, 避免静默落错协议。
            if req.protocol not in (CHAT_COMPLETIONS_PROTOCOL, RESPONSES_PROTOCOL):
                raise HTTPException(status_code=400, detail=f"不支持的协议: {req.protocol}")
            updates["ai_protocol"] = req.protocol
            settings.ai_protocol = req.protocol
        if req.api_key is not None:
            if req.api_key:
                updates["ai_api_key"] = req.api_key
                settings.ai_api_key = req.api_key
            else:
                secrets_store.clear("ai_api_key")
                settings.ai_api_key = ""
        if req.model:
            updates["ai_model"] = req.model
            settings.ai_model = req.model
        if req.provider == OPENAI_PROVIDER:
            updates["ai_reasoning_effort"] = req.reasoning_effort.strip()
    # user_agent 允许清空(回到默认浏览器 UA),故无条件持久化
    updates["ai_user_agent"] = req.user_agent
    settings.ai_user_agent = req.user_agent

    # 输出上限 / 输入上下文窗口 (数值配置, 缺省保持原值)
    if req.max_output_tokens is not None:
        if req.max_output_tokens <= 0:
            raise HTTPException(status_code=400, detail="输出上限必须为正整数")
        updates["ai_max_output_tokens"] = req.max_output_tokens
        settings.ai_max_output_tokens = req.max_output_tokens
    if req.context_window is not None:
        if req.context_window <= 0:
            raise HTTPException(status_code=400, detail="上下文窗口必须为正整数")
        updates["ai_context_window"] = req.context_window
        settings.ai_context_window = req.context_window
    if req.round_checkpoint is not None:
        # 0=关闭检查点(不询问), 正值须 ≥5 防误填 1/2 造成每轮都弹卡
        if req.round_checkpoint != 0 and req.round_checkpoint < 5:
            raise HTTPException(status_code=400, detail="轮次检查点须为 0(不检查)或不小于 5 的整数")
        updates["ai_round_checkpoint"] = req.round_checkpoint
        settings.ai_round_checkpoint = req.round_checkpoint

    if updates:
        secrets_store.save(updates)

    provider = current_ai_provider()
    return {
        "ok": True,
        "ai_provider": provider,
        "ai_protocol": current_ai_protocol(),
        "ai_model": current_ai_model(),
        "ai_openai_model": current_openai_model(),
        "ai_reasoning_effort": current_openai_reasoning_effort(),
        "ai_codex_model": current_codex_model(),
        "ai_codex_command": current_codex_command(),
        "ai_codex_reasoning_effort": current_codex_reasoning_effort(),
        "ai_configured": ai_configured(provider),
        "ai_max_output_tokens": current_ai_max_output_tokens(),
        "ai_context_window": current_ai_context_window(),
        "ai_round_checkpoint": current_ai_round_checkpoint(),
    }


@router.delete("/ai")
def clear_ai_settings() -> dict:
    """一键清空 AI 配置(provider / base_url / api_key / model)。

    保留 ai_user_agent —— 自定义请求头与凭证解耦,清空凭证不影响绕过 CDN 拦截的设置。
    """
    from app.config import settings

    secrets_store.clear(
        "ai_provider",
        "ai_base_url",
        "ai_api_key",
        "ai_model",
        "ai_reasoning_effort",
        "ai_codex_model",
        "ai_codex_command",
        "ai_codex_reasoning_effort",
    )
    secrets_store.clear("ai_provider", "ai_protocol", "ai_base_url", "ai_api_key", "ai_model", "ai_codex_command", "ai_codex_reasoning_effort", "ai_max_output_tokens", "ai_context_window")
    # 同步重置运行时内存(provider 回默认值,其余置空)
    settings.ai_provider = "openai_compat"
    settings.ai_protocol = "chat_completions"
    settings.ai_base_url = ""
    settings.ai_api_key = ""
    settings.ai_model = ""
    settings.ai_codex_command = "codex"
    settings.ai_codex_reasoning_effort = ""
    settings.ai_max_output_tokens = 16384
    settings.ai_context_window = 128000

    return {"ok": True}


@router.get("/ai/sponsor-models")
async def list_sponsor_models() -> dict:
    """代理获取赞助商(RunningHub)的模型列表。

    仅在用户请求时读取。使用不透明来源，避免外发工作台所在内网地址。
    上游未返回的条目不补查。

    /v1/models 除 id 外还携带 pricing (discountRate/分层单价) 与
    context_length; 精简为 items 下发供前端展示折扣徽章与价格,
    models 保持纯 id 列表向后兼容。
    """
    import httpx

    try:
        async with httpx.AsyncClient(timeout=15, headers={"Origin": "null"}) as client:
            res = await client.get("https://llm.runninghub.ai/v1/models")
            res.raise_for_status()
            data = res.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(status_code=502, detail="获取模型列表失败，请核对服务可用范围") from None

    def _amount(pricing: dict, dim: str) -> float | None:
        value = (pricing.get(dim) or {}).get("amount")
        return float(value) if isinstance(value, (int, float)) else None

    def _rate(band: dict | None) -> float | None:
        if not isinstance(band, dict):
            return None
        value = band.get("discountRate")
        return float(value) if isinstance(value, (int, float)) else None

    items: list[dict] = []
    for raw in data.get("data", []):
        if not isinstance(raw, dict):
            continue
        model_id = raw.get("id")
        if not isinstance(model_id, str) or not model_id:
            continue
        pricing = raw.get("pricing") if isinstance(raw.get("pricing"), dict) else {}
        rate = pricing.get("discountRate")
        context_length = raw.get("context_length")
        # 忙闲时定价: 上游把两档折扣放在 pricing.timePricing.timeBands。
        # 顶层 discountRate 为忙时价, 忙闲时展示需单独透传。
        time_pricing = pricing.get("timePricing")
        time_pricing = time_pricing if isinstance(time_pricing, dict) else {}
        bands = time_pricing.get("timeBands")
        bands = [b for b in bands if isinstance(b, dict)] if isinstance(bands, list) else []
        busy = next((b for b in bands if b.get("code") == "BUSY"), None)
        offpeak = next((b for b in bands if b.get("code") == "OFF_PEAK"), None)
        current_band = time_pricing.get("currentBand")
        current = next((b for b in bands if b.get("code") == current_band), None) if isinstance(current_band, str) else None
        items.append({
            "id": model_id,
            "context_length": context_length if isinstance(context_length, int) else None,
            "discount_rate": float(rate) if isinstance(rate, (int, float)) else 1.0,
            "input_price": _amount(pricing, "input"),
            "output_price": _amount(pricing, "output"),
            # 忙闲时 (无 timePricing 的模型为 None, 前端回退单一折扣)
            "busy_discount_rate": _rate(busy),
            "offpeak_discount_rate": _rate(offpeak),
            "offpeak_label": offpeak.get("label") if isinstance(offpeak, dict) and isinstance(offpeak.get("label"), str) else None,
            "current_band": current_band if isinstance(current_band, str) else None,
            "current_discount_rate": _rate(current),
        })
    items.sort(key=lambda x: x["id"])
    return {"models": [item["id"] for item in items], "items": items}


# ===== 偏好设置 =====

def _realtime_allowed() -> bool:
    """当前档位是否允许实时行情(none/free 不允许)。"""
    from app.services.quote_service import QuoteService
    return QuoteService.is_realtime_allowed()


def _minute_history_days() -> int | None:
    """当前分钟源的 1 分钟历史深度(交易日); None = 深历史(tickflow 基准)。

    provider 可选类属性 minute_history_days 声明 (如浅源 = 5,
    免费分时接口只保留最近 5 个交易日); 未声明或走 tickflow 时视为深历史。
    前端分时档位/默认值据此收窄。
    """
    from app.services import kline_sync, preferences
    provider_name = preferences.get_minute_data_provider()
    provider, fallback, _err = kline_sync._resolve_minute_provider(provider_name)
    if fallback or provider is None:
        return None
    return getattr(provider, "minute_history_days", None)


class MinuteSyncPrefs(BaseModel):
    minute_sync_enabled: bool
    minute_sync_days: int = 5
    # 单段大小(交易日),None 表示不修改现有值。范围 [5, 30],默认 20。
    minute_sync_segment_days: int | None = None


class DataProvidersIn(BaseModel):
    daily_data_provider: str | None = None
    instruments_data_provider: str | None = None
    adj_factor_provider: str | None = None
    minute_data_provider: str | None = None
    full_minute_data_provider: str | None = None
    depth5_data_provider: str | None = None
    realtime_data_provider: str | None = None
    financial_data_provider: str | None = None
    auction_process_data_provider: str | None = None
    auction_match_data_provider: str | None = None


class PluginKeyIn(BaseModel):
    plugin: str
    api_key: str


class DataSourceJobTimeoutPrefs(BaseModel):
    data_source_job_timeout_s: int = Field(ge=60)
    data_source_long_job_timeout_s: int = Field(ge=60)


class MinuteBatchCompressPrefs(BaseModel):
    minute_batch_compress: bool


class DailyBatchCompressPrefs(BaseModel):
    daily_batch_compress: bool


class DatasetFieldMapItem(BaseModel):
    source: str
    target: str


class DatasetConfigIn(BaseModel):
    url: str
    method: str = "GET"
    batch: int | None = None
    rpm: int | None = None
    response_path: str = ""
    research_profile: Literal[
        "cn.equity.regular.raw.lot100.v1", "cn.equity.ex-factor.events.v1",
        "cn.equity.regular.1m.raw.lot100.start.v1", "cn.equity.regular.1m.raw.lot100.end.v1",
    ] | None = None
    field_map: dict[str, str] = {}
    transforms: dict[str, str] = {}
    symbols_param: str = "symbols"
    start_param: str = "start_time"
    end_param: str = "end_time"
    asset_type_param: str | None = None
    freq_param: str | None = None
    timeout: float | None = Field(
        default=None,
        gt=0,
        le=MAX_TIMEOUT,
        allow_inf_nan=False,
    )


class AuthConfigIn(BaseModel):
    type: str = "none"
    token_env: str | None = None
    header: str = "Authorization"
    param: str = "token"


class CustomSourceIn(BaseModel):
    name: str
    display_name: str = ""
    auth: AuthConfigIn = AuthConfigIn()
    datasets: dict[str, DatasetConfigIn] = {}
    # 乐观并发: GET 返回的配置内容哈希。带上时后端校验 yaml 未被其他操作改过,
    # 不匹配返回 409 —— 防止过期页面(旧配置 state)保存时静默覆盖新增的数据集。
    rev: str | None = None


class CustomSourceTestIn(BaseModel):
    provider: str
    dataset: str
    symbols: list[str] | None = None
    config: CustomSourceIn | None = None


class MiningSchedulePrefs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    mining_schedule_enabled: bool
    mining_schedule_weekday: int = Field(ge=0, le=4)
    mining_budget_profile: Literal["balanced", "strict"]


@router.get("/preferences")
def get_preferences() -> dict:
    """返回用户偏好设置。"""
    from app.services import preferences
    return {
        "realtime_quotes_enabled": preferences.get_realtime_quotes_enabled(),
        "realtime_allowed": _realtime_allowed(),
        "watchlist_groups_in_nav": preferences.get_watchlist_groups_in_nav(),
        "minute_sync_enabled": preferences.get_minute_sync_enabled(),
        "minute_sync_days": preferences.get_minute_sync_days(),
        "minute_sync_segment_days": preferences.get_minute_sync_segment_days(),
        "minute_refresh_enabled": preferences.get_minute_refresh_enabled(),
        "minute_refresh_interval": preferences.get_minute_refresh_interval(),
        "daily_data_provider": preferences.get_daily_data_provider(),
        "instruments_data_provider": preferences.get_instruments_data_provider(),
        "adj_factor_provider": preferences.get_adj_factor_provider(),
        "minute_data_provider": preferences.get_minute_data_provider(),
        "full_minute_data_provider": preferences.get_full_minute_data_provider(),
        "minute_history_days": _minute_history_days(),
        "depth5_data_provider": preferences.get_depth5_data_provider(),
        "realtime_data_provider": preferences.get_realtime_data_provider(),
        "financial_data_provider": preferences.get_financial_provider(),
        "auction_process_data_provider": preferences.get_auction_process_provider(),
        "auction_match_data_provider": preferences.get_auction_match_provider(),
        "data_source_job_timeout_s": preferences.get_data_source_job_timeout_s(),
        "data_source_long_job_timeout_s": preferences.get_data_source_long_job_timeout_s(),
        "minute_batch_compress": preferences.get_minute_batch_compress(),
        "daily_batch_compress": preferences.get_daily_batch_compress(),
        **preferences.get_realtime_quote_scope(),
        "pipeline_pull_a_share": preferences.get_pipeline_pull_a_share(),
        "pipeline_pull_etf": preferences.get_pipeline_pull_etf(),
        "pipeline_pull_index": preferences.get_pipeline_pull_index(),
        "pipeline_regime_enabled": preferences.get_pipeline_regime_enabled(),
        "regime_batch_days": preferences.get_regime_batch_days(),
        "regime_warmup_days": preferences.get_regime_warmup_days(),
        "pipeline_index_symbols": preferences.get_pipeline_index_symbols(),
        "pipeline_schedule": preferences.get_pipeline_schedule(),
        "instruments_schedule": preferences.get_instruments_schedule(),
        "enriched_batch_size": preferences.get_enriched_batch_size(),
        "index_daily_batch_size": preferences.get_index_daily_batch_size(),
        "daily_batch_symbols": preferences.get_daily_batch_symbols(),
        "minute_batch_symbols": preferences.get_minute_batch_symbols(),
        "backtest_worker_rss_limit_gib": preferences.get_backtest_worker_rss_limit_gib(),
        "watchlist_columns": preferences.get_watchlist_columns(),
        "screener_result_columns": preferences.get_screener_result_columns(),
        "sse_refresh_pages": preferences.get_sse_refresh_pages(),
        "strategy_monitor_enabled": preferences.get_strategy_monitor_enabled(),
        "strategy_monitor_ids": preferences.get_strategy_monitor_ids(),
        "system_notify_enabled": preferences.get_system_notify_enabled(),
        "paper_webhook_enabled": preferences.get_paper_webhook_enabled(),
        "paper_webhook_channels": preferences.get_paper_webhook_channels(),
        "feishu_webhook_url": preferences.get_feishu_webhook_url(),
        "feishu_webhook_secret": preferences.get_feishu_webhook_secret(),
        "feishu_webhooks": preferences.get_feishu_webhooks(),
        "wecom_webhook_url": preferences.get_wecom_webhook_url(),
        "custom_webhook_url": preferences.get_custom_webhook_url(),
        "custom_webhook_secret_set": bool(secrets_store.get_custom_webhook_secret()),
        "email_smtp_config": preferences.get_email_smtp_config(),
        "email_smtp_password_set": bool(secrets_store.get_email_smtp_password()),
        "wecom_bot_id": preferences.get_wecom_bot_id(),
        "wecom_bot_secret": preferences.get_wecom_bot_secret(),
        "wecom_bot_enabled": preferences.get_wecom_bot_enabled(),
        "webhook_enabled_default": preferences.get_webhook_enabled_default(),
        "webhook_default_channels": preferences.get_webhook_default_channels(),
        "minute_intraday_refresh": preferences.get_minute_intraday_refresh(),
        "stock_preview_daily_bars": preferences.get_stock_preview_daily_bars(),
        "stock_preview_prefetch": preferences.get_stock_preview_prefetch(),
        "stock_preview_periods": preferences.get_stock_preview_periods(),
        "stock_info_bar_layout": preferences.load().get("stock_info_bar_layout"),
        "minute_intraday_refresh_interval": preferences.get_minute_intraday_refresh_interval(),
        "monitor_ext_fields": preferences.get_monitor_ext_fields(),
        "nav_order": preferences.get_nav_order(),
        "nav_hidden": preferences.get_nav_hidden(),
        "nav_layout": preferences.get_nav_layout(),
        "dashboard_layout": preferences.get_dashboard_layout(),
        "screener_auto_run": preferences.get_screener_auto_run(),
        "assistant_auto_approve_actions": preferences.get_assistant_auto_approve_actions(),
        "assistant_mask_enabled": preferences.get_assistant_mask_enabled(),
        "index_intraday_equal_weight_enabled": preferences.get_index_intraday_equal_weight_enabled(),
        "limit_ladder_monitor_enabled": preferences.get_limit_ladder_monitor_enabled(),
        "depth_polling_interval": preferences.get_depth_polling_interval(),
        "depth_finalize_time": preferences.get_depth_finalize_time(),
        "review_schedule": preferences.get_review_schedule(),
        "review_push_channels": preferences.get_review_push_channels(),
        "review_push_mode": preferences.get_review_push_mode(),
        "market_recap_system_prompt": preferences.get_market_recap_system_prompt(),
        # 界面偏好 (通知弹窗/声效/语音播报/外链模板/界面缩放): 历史只存 localStorage,
        # 桌面版端口变化后 origin 改变导致读取不到 — 后端保存权威副本, 前端启动时回填。
        "ui_prefs": preferences.get_ui_prefs(),
        **preferences.get_mining_schedule(),
    }


@router.get("/data-sources")
def list_data_sources() -> dict:
    """列出已加载的数据源 (内置 / 插件 / 用户自定义)。"""
    from app.data_providers import custom as custom_sources
    return {
        "builtin": [{"name": "tickflow", "display_name": "TickFlow", "datasets": ["daily", "adj_factor", "realtime", "minute"]}],
        "plugins": custom_sources.list_plugins(),
        "custom": custom_sources.list_sources(),
        "errors": custom_sources.errors(),
        "config_dir": str(custom_sources.data_sources_dir()),
    }


@router.get("/capability-matrix")
def get_capability_matrix() -> dict:
    """能力 x 源路由矩阵: 能力注册表 + 各源能力声明 + 当前路由偏好, 设置页一次拉全。

    偏好值经 preferences getters 注入 (自带合法源校验, 非法值回退默认),
    TickFlow 当前档位由 tickflow policy 注入 (候选按档位过滤),
    组装逻辑在 data_providers.capabilities, 本层保持薄。
    """
    from app.data_providers.capabilities import build_capability_matrix
    from app.services import preferences
    from app.tickflow import policy

    return build_capability_matrix(
        {
            "realtime_data_provider": preferences.get_realtime_data_provider(),
            "daily_data_provider": preferences.get_daily_data_provider(),
            "instruments_data_provider": preferences.get_instruments_data_provider(),
            "minute_data_provider": preferences.get_minute_data_provider(),
            "full_minute_data_provider": preferences.get_full_minute_data_provider(),
            "depth5_data_provider": preferences.get_depth5_data_provider(),
            "adj_factor_provider": preferences.get_adj_factor_provider(),
            "financial_data_provider": preferences.get_financial_provider(),
            "auction_process_data_provider": preferences.get_auction_process_provider(),
            "auction_match_data_provider": preferences.get_auction_match_provider(),
        },
        tickflow_tier=policy.base_tier_name(),
    )


@router.post("/plugin-key")
def save_plugin_key(req: PluginKeyIn) -> dict:
    """保存插件 API Key(先探后存, 对齐 /tickflow-key 语义)。

    流程: probe_plugin_key 用候选 Key 实探 → 有效才写 secrets.json
    ({plugin}_api_key, 优先级高于 .env) → 定向刷新当前插件。
    """
    from app.data_providers import custom as custom_sources

    name = req.plugin.strip().lower()
    key = req.api_key.strip()
    if not key:
        return {"ok": False, "error": "key empty"}
    from contextlib import nullcontext

    from app.data_providers.custom import packages
    external = packages.read_state(name) is not None
    with packages.mutation() if external else nullcontext():
        ok, message = custom_sources.probe_plugin_key(name, key)
        if not ok:
            return {"ok": False, "reason": "probe_failed" if ok is None else "invalid", "error": message}
        previous = secrets_store.load().get(f"{name}_api_key") if external else None
        secrets_store.save({f"{name}_api_key": key})
        try:
            if external:
                custom_sources.refresh_plugin(name, strict=True)
            else:
                custom_sources.refresh_plugin(name)
        except ValueError:
            if previous is None:
                secrets_store.clear(f"{name}_api_key")
            else:
                secrets_store.save({f"{name}_api_key": previous})
            return {"ok": False, "error": "插件初始化失败，已保留原配置"}
    status = next((p for p in custom_sources.list_plugins() if p["name"] == name), None)
    return {
        "ok": True,
        "api_key_masked": secrets_store.mask(key),
        "probe_message": message if message and message != "ok" else None,
        "plugin_available": bool(status and status.get("available")),
        "plugin": status,
    }


@router.delete("/plugin-key/{name}")
def clear_plugin_key(name: str) -> dict:
    """清除插件的界面配置 Key(secrets.json);.env 里的同名变量仍然生效。"""
    from app.data_providers import custom as custom_sources

    manifest = custom_sources.plugin_manifest(name)
    if manifest is None:
        raise HTTPException(status_code=404, detail=f"插件 '{name}' 不存在")
    if not manifest.get("api_key_env"):
        raise HTTPException(status_code=400, detail=f"插件 '{name}' 不支持在界面配置 Key")
    secrets_store.clear(f"{name.lower()}_api_key")
    custom_sources.refresh_plugin(name)
    status = next((p for p in custom_sources.list_plugins() if p["name"] == name), None)
    return {
        "ok": True,
        "plugin_available": bool(status and status.get("available")),
        "plugin": status,
    }


@router.post("/data-sources/reload", dependencies=_MANAGE)
def reload_data_sources() -> dict:
    """重新加载 data_sources/*.yaml。"""
    from app.data_providers import custom as custom_sources
    custom_sources.load_all()
    return list_data_sources()


@router.post("/plugins/{name}/install", dependencies=_MANAGE)
def install_plugin(name: str) -> dict:
    """安装指定插件的依赖 (npm install / pip install), 完成后重新扫描。

    根据 plugin.yaml 的 runtime 字段决定安装方式。安装可能耗时较长 (网络下载),
    客户端需设较长超时。
    """
    from app.data_providers import custom as custom_sources
    if not custom_sources.is_builtin(name):
        raise HTTPException(status_code=404, detail=f"插件 '{name}' 不存在")
    ok, message = custom_sources.install_plugin(name)
    # 无论成功失败都重新扫描, 刷新插件状态 (安装可能部分成功)
    custom_sources.load_all()
    result = list_data_sources()
    result["install_ok"] = ok
    result["install_message"] = message
    return result


@router.delete("/plugins/{name}/install", dependencies=_MANAGE)
def uninstall_plugin(name: str) -> dict:
    """卸载指定插件的依赖 (删除 node_modules / pip uninstall), 完成后重新扫描。

    如果该插件当前正被使用, 自动回退到 tickflow。
    """
    from app.data_providers import custom as custom_sources
    from app.services import preferences
    if not custom_sources.is_builtin(name):
        raise HTTPException(status_code=404, detail=f"插件 '{name}' 不存在")
    ok, message = custom_sources.uninstall_plugin(name)
    # 卸载后若该插件正被使用, 回退 tickflow
    for getter, key, default in [
        (preferences.get_daily_data_provider, "daily_data_provider", "tickflow"),
        (preferences.get_instruments_data_provider, "instruments_data_provider", "tickflow"),
        (preferences.get_minute_data_provider, "minute_data_provider", "tickflow"),
        (preferences.get_realtime_data_provider, "realtime_data_provider", "tickflow"),
        (preferences.get_financial_provider, "financial_data_provider", "tickflow"),
    ]:
        if getter() == name:
            preferences.save({key: default})
    custom_sources.load_all()
    result = list_data_sources()
    result["uninstall_ok"] = ok
    result["uninstall_message"] = message
    return result


@router.get("/data-sources/{name}")
def get_data_source(name: str) -> dict:
    """读取一个自定义数据源的完整配置(用于前端编辑回填), 附内容哈希 rev 供保存时校验。"""
    try:
        cfg = get_editor_config(name)
    except SourceRevisionConflictError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    if cfg is None:
        raise HTTPException(status_code=404, detail=f"数据源 '{name}' 不存在")
    return cfg


@router.post("/data-sources", dependencies=_MANAGE)
def save_data_source(req: CustomSourceIn) -> dict:
    """创建或更新一个自定义数据源 yaml, 保存后自动 reload。

    先验后存 (对齐插件 Key 的先探后存语义): 用与加载同一套校验试建临时
    provider, 不通过直接 400 且不落盘 — 否则 YAML 写入但 load_all 校验失败,
    源从列表静默消失, 前端还弹"已保存"成功提示 (用户反馈: 全量分钟缺
    amount 映射被拒, 以为存上了)。
    """
    from app.data_providers import custom as custom_sources
    config = req.model_dump()
    config["name"] = (config.get("name") or "").lower()
    probe = None
    try:
        probe = custom_sources.create_provider(config)  # 失败自抛 ValueError(含全部校验原因)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    finally:
        if probe is not None:
            probe.close()  # 临时探针(仅校验用), 不留连接资源
    try:
        custom_sources.save_config(config["name"], config)
        custom_sources.load_all()
    except SourceRevisionConflictError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return list_data_sources()


@router.delete("/data-sources/{name}", dependencies=_MANAGE)
def delete_data_source(name: str, request: Request) -> dict:
    """删除一个自定义数据源 yaml, 保存后自动 reload。

    若当前总开关选中的就是被删的源, 回退到 tickflow。
    """
    from app.data_providers import custom as custom_sources
    from app.services import preferences
    try:
        custom_sources.delete_config(name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    custom_sources.load_all()
    # 回退被删源的偏好
    updates: dict = {}
    if preferences.get_daily_data_provider() == name:
        updates["daily_data_provider"] = "tickflow"
    if preferences.get_realtime_data_provider() == name:
        updates["realtime_data_provider"] = "tickflow"
    if preferences.get_financial_provider() == name:
        updates["financial_data_provider"] = "tickflow"
    if preferences.get_adj_factor_provider() == name:
        updates["adj_factor_provider"] = "tickflow"
    if updates:
        preferences.save(updates)
    # 删除源可能触发偏好回退 tickflow, 同步刷新能力快照
    request.app.state.capabilities = detect_capabilities()
    return list_data_sources()


@router.post("/data-sources/test", dependencies=_MANAGE)
def test_data_source(req: CustomSourceTestIn) -> dict:
    """试拉自定义数据源，不写盘。"""
    from app.data_providers import custom as custom_sources

    temporary = req.config is not None
    provider = None
    try:
        if req.config:
            config = req.config.model_dump()
            dataset_config = config["datasets"].get(req.dataset)
            if dataset_config is None:
                raise ValueError(f"dataset '{req.dataset}' is not configured")
            config["datasets"] = {req.dataset: dataset_config}
            provider = custom_sources.create_provider(config)
        else:
            provider = custom_sources.get_provider(req.provider)
        return provider.test_dataset(req.dataset, req.symbols)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"自定义数据源测试失败: {e}") from e
    finally:
        if temporary and provider is not None:
            provider.close()


@router.put("/preferences/data-providers")
def update_data_providers(req: DataProvidersIn, request: Request) -> dict:
    """保存数据源选择。"""
    from app.services import preferences
    updates = req.model_dump(exclude_none=True)
    with preferences.mutation():
        from app.data_providers import custom as custom_sources
        removing = {p["name"] for p in custom_sources.list_plugins() if p.get("pending_remove")}
        if any(provider.lower() in removing for provider in updates.values()):
            raise HTTPException(400, "该插件正在等待卸载，请选择其他数据源")
        if updates:
            preferences.save(updates)
        # 与插件卸载共用写锁，避免并发请求重新引用已移除的数据源。
        request.app.state.capabilities = detect_capabilities()
    return {
        "daily_data_provider": preferences.get_daily_data_provider(),
        "instruments_data_provider": preferences.get_instruments_data_provider(),
        "adj_factor_provider": preferences.get_adj_factor_provider(),
        "minute_data_provider": preferences.get_minute_data_provider(),
        "full_minute_data_provider": preferences.get_full_minute_data_provider(),
        "depth5_data_provider": preferences.get_depth5_data_provider(),
        "realtime_data_provider": preferences.get_realtime_data_provider(),
        "financial_data_provider": preferences.get_financial_provider(),
        "auction_process_data_provider": preferences.get_auction_process_provider(),
        "auction_match_data_provider": preferences.get_auction_match_provider(),
    }


@router.put("/preferences/data-source-job-timeouts")
def update_data_source_job_timeouts(req: DataSourceJobTimeoutPrefs) -> dict:
    """保存普通与长数据后台任务的卡死判定时间。"""
    from app.services import preferences
    preferences.save(req.model_dump())
    return req.model_dump()


@router.put("/preferences/minute-batch-compress")
def update_minute_batch_compress(req: MinuteBatchCompressPrefs) -> dict:
    """保存分时详情与批量响应的 gzip 传输压缩开关。逐请求即时读取, 保存后立即生效。"""
    from app.services import preferences
    preferences.save({"minute_batch_compress": req.minute_batch_compress})
    return {"minute_batch_compress": preferences.get_minute_batch_compress()}


@router.put("/preferences/daily-batch-compress")
def update_daily_batch_compress(req: DailyBatchCompressPrefs) -> dict:
    """保存日K详情与批量响应的 gzip 传输压缩开关 (与分时独立)。逐请求即时读取。"""
    from app.services import preferences
    preferences.save({"daily_batch_compress": req.daily_batch_compress})
    return {"daily_batch_compress": preferences.get_daily_batch_compress()}


@router.put("/preferences/mining-schedule")
def update_mining_schedule(req: MiningSchedulePrefs) -> dict:
    """一次更新周度自动 mining 配置。"""
    from app.services import preferences

    return preferences.set_mining_schedule(
        req.mining_schedule_enabled,
        req.mining_schedule_weekday,
        req.mining_budget_profile,
    )


@router.get("/preferences/watchlist-columns")
def get_watchlist_columns() -> dict:
    """返回自选列表列配置。"""
    from app.services import preferences
    cols = preferences.get_watchlist_columns()
    return {"columns": cols}


class NavOrderIn(BaseModel):
    nav_order: list[str]


class NavHiddenIn(BaseModel):
    nav_hidden: list[str]


class NavLayoutIn(BaseModel):
    nav_layout: dict | None
    nav_hidden: list[str] | None = None


@router.put("/preferences/nav-layout")
def update_nav_layout(req: NavLayoutIn) -> dict:
    from app.services import preferences

    try:
        layout = preferences.set_nav_layout(req.nav_layout, req.nav_hidden)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"nav_layout": layout, "nav_order": preferences.get_nav_order(),
            "nav_hidden": preferences.get_nav_hidden()}


@router.put("/preferences/nav-order")
def update_nav_order(req: NavOrderIn) -> dict:
    """保存左侧菜单排序（内置页面 path + 扩展分析菜单 id 的有序列表）。"""
    from app.services import preferences
    saved = preferences.set_nav_order(req.nav_order)
    return {"nav_order": saved}


@router.put("/preferences/nav-hidden")
def update_nav_hidden(req: NavHiddenIn) -> dict:
    """保存左侧菜单隐藏项。"""
    from app.services import preferences
    saved = preferences.set_nav_hidden(req.nav_hidden)
    return {"nav_hidden": saved}


class DashboardLayoutIn(BaseModel):
    """看板自定义布局; layout=null 恢复默认。"""
    layout: dict | None = None


@router.put("/preferences/dashboard-layout")
def update_dashboard_layout(req: DashboardLayoutIn) -> dict:
    """保存看板自定义布局(网格 blob); null = 清除回默认布局。"""
    from app.services import preferences
    try:
        saved = preferences.set_dashboard_layout(req.layout)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {"dashboard_layout": saved}


@router.put("/preferences/watchlist-columns")
def update_watchlist_columns(req: dict) -> dict:
    """保存自选列表列配置。"""
    from app.services import preferences
    columns = req.get("columns", [])
    saved = preferences.set_watchlist_columns(columns)
    return {"columns": saved}


@router.get("/preferences/screener-result-columns")
def get_screener_result_columns() -> dict:
    """返回策略结果列表列配置。"""
    from app.services import preferences
    cols = preferences.get_screener_result_columns()
    return {"columns": cols}


@router.get("/preferences/screener-column-profiles")
def get_screener_column_profiles() -> dict:
    return screener_column_profiles.read()


@router.put("/preferences/screener-column-profiles")
def update_screener_column_profiles(req: screener_column_profiles.ColumnProfiles) -> dict:
    try:
        return {"revision": screener_column_profiles.write(req)}
    except screener_column_profiles.StaleProfilesError as exc:
        raise HTTPException(409, "列方案已在其他页面更新，请重新加载后再编辑。") from exc


class StockPreviewPrefsIn(BaseModel):
    stock_preview_prefetch: bool | None = Field(default=None, strict=True)
    stock_preview_daily_bars: int | None = Field(
        default=None, strict=True, ge=1, le=STOCK_PREVIEW_DAILY_BARS_MAX
    )
    stock_preview_periods: dict | None = None


@router.put("/preferences/stock-preview")
def update_stock_preview_preferences(req: StockPreviewPrefsIn) -> dict:
    """保存个股详情默认配置（日 K 首屏根数、邻股预加载与周期配置）。"""
    from app.services import preferences

    updates: dict = {}
    if req.stock_preview_daily_bars is not None:
        updates["stock_preview_daily_bars"] = req.stock_preview_daily_bars
    if req.stock_preview_prefetch is not None:
        updates["stock_preview_prefetch"] = req.stock_preview_prefetch
    with preferences.mutation():
        if req.stock_preview_periods is not None:
            periods = req.stock_preview_periods
            if periods and periods.keys() <= preferences.STOCK_PREVIEW_SIDE_PANEL_FIELDS:
                periods = {**preferences.get_stock_preview_periods(), **periods}
            try:
                updates["stock_preview_periods"] = preferences.validate_stock_preview_periods(periods)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        if not updates:
            raise HTTPException(status_code=422, detail="至少需要提供一项个股详情配置")
        preferences.save(updates)
    return updates


@router.put("/preferences/stock-info-bar")
def update_stock_info_bar_layout(layout: StockInfoBarLayout, only_if_unset: bool = False) -> dict:
    """保存个股信息条与默认方案。浏览器旧配置仅在服务端未配置时迁入。"""
    from app.services import preferences

    key = "stock_info_bar_layout"
    with preferences.mutation():
        if only_if_unset:
            current = preferences.load().get(key)
            if current is not None:
                return {key: current}
        updates = {key: layout.model_dump(by_alias=True, exclude_unset=True)}
        preferences.save(updates)
    return updates


class UiPrefsIn(BaseModel):
    """界面偏好增量更新; 值为 null = 删除该项 (回前端默认)。"""

    model_config = ConfigDict(extra="allow")


@router.put("/preferences/ui-prefs")
def update_ui_prefs(req: UiPrefsIn) -> dict:
    """保存界面偏好 (通知弹窗/声效/语音播报/外链模板/界面缩放)。

    键集合由 services.preferences 的白名单约束 (未知键忽略); 用 extra=allow 的
    透传模型而非逐字段声明, 新增一项只需前后端各加一个键, 不产生两处易漂移的清单。
    """
    from app.services import preferences
    try:
        saved = preferences.set_ui_prefs(req.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {"ui_prefs": saved}


@router.put("/preferences/screener-result-columns")
def update_screener_result_columns(req: dict) -> dict:
    """保存策略结果列表列配置。"""
    from app.services import preferences
    columns = req.get("columns", [])
    saved = preferences.set_screener_result_columns(columns)
    return {"columns": saved}


@router.put("/preferences/minute-sync")
def update_minute_sync(req: MinuteSyncPrefs) -> dict:
    """保存分钟 K 同步偏好。

    minute_sync_segment_days 为可选:未传(None)时不覆盖现有值,便于开关/天数
    与段大小各自独立更新。
    """
    from app.services import preferences
    days = max(1, min(30, req.minute_sync_days))
    updates: dict = {
        "minute_sync_enabled": req.minute_sync_enabled,
        "minute_sync_days": days,
    }
    if req.minute_sync_segment_days is not None:
        updates["minute_sync_segment_days"] = max(5, min(30, req.minute_sync_segment_days))
    preferences.save(updates)
    return {
        "minute_sync_enabled": req.minute_sync_enabled,
        "minute_sync_days": days,
        "minute_sync_segment_days": preferences.get_minute_sync_segment_days(),
    }


@router.get("/minute-refresh/status")
def minute_refresh_status(request: Request) -> dict:
    """盘中分钟增量刷新服务状态 (开关/能力门控/最近一轮/下一轮)。"""
    svc = getattr(request.app.state, "minute_refresh", None)
    if svc is None:
        return {"available": False}
    return {"available": True, **svc.status()}


class RealtimeQuotesPrefs(BaseModel):
    realtime_quotes_enabled: bool


class RealtimeQuoteScopePrefs(BaseModel):
    realtime_pull_stock: bool | None = None
    realtime_pull_etf: bool | None = None


@router.put("/preferences/realtime-quotes")
def update_realtime_quotes(req: RealtimeQuotesPrefs, request: Request) -> dict:
    """保存全局实时行情开关。

    无实时能力的档位(TickFlow none/free)开关回弹强制关闭;
    starter+ 或自定义实时源(如 fuyao)为全市场实时。前端据此把开关置灰 / 回弹。
    """
    from app.services import preferences
    qs = getattr(request.app.state, "quote_service", None)
    depth_svc = getattr(request.app.state, "depth_service", None)

    def _sync_depth_polling(realtime_on: bool) -> None:
        """实时行情开关联动 depth 盘中轮询: 开→恢复(仍受监控开关/能力门控), 关→立即停。

        实时行情关闭时 enriched 停留在上一交易日, depth 轮询只会反复拉陈旧名单。
        """
        if not depth_svc:
            return
        if realtime_on:
            depth_svc.start_polling()
        else:
            depth_svc.stop_polling()

    allowed = qs.is_realtime_allowed() if qs else True
    if req.realtime_quotes_enabled and not allowed:
        # 当前档位不允许开启实时行情 — 强制关闭
        preferences.save({"realtime_quotes_enabled": False})
        if qs:
            qs.disable()
        _sync_depth_polling(False)
        return {"realtime_quotes_enabled": False, "realtime_allowed": False}
    if req.realtime_quotes_enabled:
        # 首用门禁: 本地完全无数据 (日K/enriched 均空, 与看板首用弹窗同口径) 时
        # 禁止开启 — 实时行情的展示 (enriched 底座 + 快照覆盖)、监控、连板梯队
        # 全部依赖本地数据, 空数据下轮询只是空转耗配额, 且无 instruments 维表。
        repo = getattr(request.app.state, "repo", None)
        if repo is not None and repo.latest_daily_date() is None and repo.latest_enriched_date() is None:
            raise HTTPException(
                status_code=409,
                detail="本地暂无行情数据，请先在「数据」页同步后再开启实时行情",
            )
    if req.realtime_quotes_enabled and qs and qs.is_paused():
        # 管道/数据修正运行期间禁止开启实时行情 — 防止写盘竞态
        raise HTTPException(status_code=409, detail="数据同步运行中，实时行情已临时暂停，请稍后再开启")
    if req.realtime_quotes_enabled:
        # 历史完整性门禁: 检测到最近交易日的盘中快照/缺口时禁止开启 —
        # 实时 flush 写出"今天"分区后, 盘后管道的"只刷今天"分支会让停机日的
        # 半日快照永久留存。同时自动创建修复任务, 修完即可正常开启。
        from app.services import data_integrity

        repo = getattr(request.app.state, "repo", None)
        if repo is not None:
            try:
                issues = data_integrity.scan_recent_integrity(repo.store.data_dir)
                issues = [i for i in issues if i.table in data_integrity.active_daily_tables()]
            except Exception:  # noqa: BLE001
                issues = []
            earliest = data_integrity.earliest_issue_day(issues)
            if issues and data_integrity.within_auto_repair_window(earliest):
                symbols = data_integrity._stock_snapshot_symbols(issues)
                job_id, is_new = data_integrity.launch_integrity_repair(
                    request.app.state, earliest, "realtime_gate", symbols=symbols,
                )
                if job_id is not None:
                    detail = (
                        f"检测到{data_integrity.describe_issues(issues)}，"
                        + ("已自动创建修复任务，完成后即可开启实时行情"
                           if is_new else "修复任务正在进行中，请稍后再开启")
                        + f"（任务 {job_id}）"
                    )
                    raise HTTPException(status_code=409, detail=detail)
                backoff = data_integrity.repair_backoff_remaining_s(
                    repo.store.data_dir, earliest,
                )
                if backoff > 0:
                    raise HTTPException(status_code=409, detail=(
                        f"检测到{data_integrity.describe_issues(issues)}；"
                        f"上次自动修复未成功（多为数据源拉取失败），"
                        f"{int(backoff // 60) + 1} 分钟后将自动重试，"
                        "也可到 数据→修正数据 手动执行"
                    ))

    enabled = req.realtime_quotes_enabled
    # 完整性检查期间数据源可能被切换或卸载，最终以服务启动结果为准。
    if enabled and qs and qs.enable() is False:
        enabled = allowed = False
    if qs and not enabled:
        qs.disable()
    preferences.save({"realtime_quotes_enabled": enabled})
    _sync_depth_polling(enabled)

    return {"realtime_quotes_enabled": enabled, "realtime_allowed": allowed}


@router.put("/preferences/realtime-quote-scope")
def update_realtime_quote_scope(req: RealtimeQuoteScopePrefs) -> dict:
    """保存盘中实时行情范围；独立于盘后管道范围。"""
    from app.services import preferences
    cfg = req.model_dump(exclude_none=True)
    return preferences.set_realtime_quote_scope(cfg)


class AssistantAutoApproveIn(BaseModel):
    """AI 助手动作工具免确认开关。"""

    enabled: bool


@router.put("/preferences/assistant-auto-approve")
def update_assistant_auto_approve(req: AssistantAutoApproveIn) -> dict:
    """保存 AI 助手「动作工具免确认」开关。

    打开后 create_signal_strategy / run_backtest / add_to_watchlist / sync_data
    不再弹确认卡, 直接执行。默认关闭; 轮次检查点不受影响。
    """
    from app.services import preferences
    saved = preferences.set_assistant_auto_approve_actions(req.enabled)
    return {"assistant_auto_approve_actions": saved}


class AssistantMaskIn(BaseModel):
    """AI 助手毛玻璃遮罩开关。"""

    enabled: bool


@router.put("/preferences/assistant-mask")
def update_assistant_mask(req: AssistantMaskIn) -> dict:
    """保存 AI 助手「毛玻璃遮罩」开关 (默认开启)。

    开启时助手抽屉背后覆盖毛玻璃遮罩, 点击遮罩关闭助手;
    关闭则恢复非模态体验 (页面主体可正常交互)。纯视觉偏好, 无副作用。
    """
    from app.services import preferences
    saved = preferences.set_assistant_mask_enabled(req.enabled)
    return {"assistant_mask_enabled": saved}


class WatchlistGroupsInNavPrefs(BaseModel):
    watchlist_groups_in_nav: bool


@router.put("/preferences/watchlist-groups-in-nav")
def update_watchlist_groups_in_nav(req: WatchlistGroupsInNavPrefs) -> dict:
    """保存自选分组是否显示在侧边栏开关。"""
    from app.services import preferences
    preferences.save({"watchlist_groups_in_nav": req.watchlist_groups_in_nav})
    return {"watchlist_groups_in_nav": req.watchlist_groups_in_nav}


class RealtimeMonitorConfigIn(BaseModel):
    sse_refresh_pages: dict[str, bool] | None = None
    strategy_monitor_enabled: bool | None = None
    strategy_monitor_ids: list[str] | None = None
    screener_auto_run: bool | None = None
    minute_intraday_refresh: bool | None = None
    minute_intraday_refresh_interval: int | None = None
    # 盘中分钟增量落盘 (Expert 专有) — 交易时段常驻服务, 归实时监控配置
    minute_refresh_enabled: bool | None = None
    minute_refresh_interval: int | None = None
    monitor_ext_fields: dict | None = None


@router.put("/preferences/realtime-monitor")
def update_realtime_monitor_config(req: RealtimeMonitorConfigIn, request: Request) -> dict:
    """更新实时监控配置。策略监控统一迁移为 MonitorRule,由监控引擎评估。"""
    from app.services import preferences

    cfg = req.model_dump(exclude_none=True)
    result = preferences.set_realtime_monitor_config(cfg)

    # 策略监控开关/池变化 → 同步迁移为 type=strategy 规则 + reload 引擎
    if req.strategy_monitor_ids is not None or req.strategy_monitor_enabled is not None:
        monitor_engine = getattr(request.app.state, "monitor_engine", None)
        strategy_engine = getattr(request.app.state, "strategy_engine", None)
        data_dir = request.app.state.repo.store.data_dir
        if monitor_engine is not None and strategy_engine is not None:
            from app.strategy import monitor_rules as mr_store
            try:
                if preferences.get_strategy_monitor_enabled():
                    ids = preferences.get_strategy_monitor_ids()
                    names = {s.id: s.name for s in strategy_engine.list_strategies()}
                    mr_store.migrate_strategy_monitors(data_dir, ids, names)
                else:
                    # 关闭策略监控: 停用所有策略规则
                    mr_store.migrate_strategy_monitors(data_dir, [], {})
                # reload 规则到引擎
                monitor_engine.set_rules(mr_store.load_all(data_dir))
            except Exception:
                pass

    return result


class PipelinePullTypesIn(BaseModel):
    """盘后管道拉取内容开关(A股 / ETF / 指数 独立控制)。"""
    pipeline_pull_a_share: bool | None = None
    pipeline_pull_etf: bool | None = None
    pipeline_pull_index: bool | None = None


@router.put("/preferences/pipeline-pull-types")
def update_pipeline_pull_types(req: PipelinePullTypesIn) -> dict:
    """更新盘后管道拉取内容开关。"""
    from app.services import preferences
    cfg = req.model_dump(exclude_none=True)
    return preferences.set_pipeline_pull_types(cfg)


class PipelineRegimeEnabledIn(BaseModel):
    """盘后管道是否自动计算市场环境(regime)。"""
    pipeline_regime_enabled: bool


@router.put("/preferences/pipeline-regime-enabled")
def update_pipeline_regime_enabled(req: PipelineRegimeEnabledIn) -> dict:
    """更新盘后管道 regime 自动计算开关。"""
    from app.services import preferences
    preferences.save({"pipeline_regime_enabled": bool(req.pipeline_regime_enabled)})
    return {"pipeline_regime_enabled": preferences.get_pipeline_regime_enabled()}


class IndexIntradayEqualWeightIn(BaseModel):
    """是否开启侧栏指数分时等权黄线计算。"""
    index_intraday_equal_weight_enabled: bool


@router.put("/preferences/index-intraday-equal-weight")
def update_index_intraday_equal_weight(req: IndexIntradayEqualWeightIn) -> dict:
    """更新侧栏指数分时等权黄线计算开关。"""
    from app.services import preferences
    preferences.save({"index_intraday_equal_weight_enabled": bool(req.index_intraday_equal_weight_enabled)})
    return {"index_intraday_equal_weight_enabled": preferences.get_index_intraday_equal_weight_enabled()}


class RegimeBatchParamsIn(BaseModel):
    """regime 全量回填分批参数(控制内存峰值)。"""
    batch_days: int | None = None
    warmup_days: int | None = None


@router.put("/preferences/regime-batch-params")
def update_regime_batch_params(req: RegimeBatchParamsIn) -> dict:
    """更新 regime 分批参数。仅在传入字段时保存对应项(支持部分更新)。"""
    from app.services import preferences
    updates: dict = {}
    if req.batch_days is not None:
        updates["regime_batch_days"] = req.batch_days
    if req.warmup_days is not None:
        updates["regime_warmup_days"] = req.warmup_days
    if updates:
        preferences.save(updates)
    return {
        "regime_batch_days": preferences.get_regime_batch_days(),
        "regime_warmup_days": preferences.get_regime_warmup_days(),
    }


class PipelineIndexSymbolsIn(BaseModel):
    """指数自定义拉取代码(逗号/换行/空格分隔,空串表示全量)。"""
    symbols: str = ""


class MainlineFilterIn(BaseModel):
    """市场主线过滤配置(宽基/风格标签按成员数过滤 + 名称黑名单 + ST 剔除开关)。"""

    min_members: int | None = None
    max_members: int | None = None
    blacklist: list[str] | str | None = None
    exclude_st: bool | None = None


class EmotionScoreConfigIn(BaseModel):
    """情绪评分口径 (维度权重 / 子项权重与归一化区间 / 档位阈值)。

    config 为整棵树或 null — 传 null 表示恢复出厂口径。不做逐字段白名单:
    结构由 emotion_score.merge_config 归一化 (未知 key 丢弃、缺项补默认、
    阈值乱序自动重排), 用户改坏权重也不会让看板算不出分。
    """

    config: dict | None = None


@router.get("/emotion-score/config")
def get_emotion_score_config() -> dict:
    """情绪评分口径: 当前配置 + 出厂默认 + 维度顺序 + 档位名。

    看板「情绪雷达」卡片的配置对话框一次拉全 —— 前端不硬编码任何权重/区间/
    阈值字面量, 表单全部由本接口返回的结构渲染。
    """
    from app.services import preferences
    from app.services.emotion_score import public_config

    payload = public_config(preferences.get_emotion_score_config())
    payload["customized"] = preferences.get_emotion_score_config() is not None
    return payload


@router.put("/emotion-score/config")
def update_emotion_score_config(req: EmotionScoreConfigIn) -> dict:
    """保存情绪评分口径; config 传 null/{} = 恢复出厂。

    形状校验在 preferences 层 (经 emotion_score.merge_config), 值的合法性
    (负权重/区间倒置/阈值乱序) 由计算时归一化兜底, 故此处不做逐字段白名单。
    """
    from app.services import preferences
    from app.services.emotion_score import public_config

    saved = preferences.set_emotion_score_config(req.config)
    payload = public_config(saved)
    payload["customized"] = saved is not None
    return payload


@router.put("/preferences/mainline-filter")
def update_mainline_filter(req: MainlineFilterIn) -> dict:
    """更新市场主线过滤配置。部分更新; 修改后需重算主线(POST /api/regime/mainline/recompute)生效。

    exclude_st 同步控制市场环境(regime)统计口径 — 切换后需全量重算 regime。
    """
    from app.services import preferences

    payload = req.model_dump()
    return preferences.set_mainline_filter_config(payload)


@router.put("/preferences/pipeline-index-symbols")
def update_pipeline_index_symbols(req: PipelineIndexSymbolsIn) -> dict:
    """保存指数自定义拉取代码。"""
    from app.services import preferences
    symbols = preferences.set_pipeline_index_symbols(req.symbols)
    return {"pipeline_index_symbols": symbols}


class QuoteIntervalIn(BaseModel):
    interval: float


class AuctionStrategyWindowIn(BaseModel):
    """竞价策略评估窗口。字段均可选, 只更新传入项。"""
    enabled: bool | None = None
    start: str | None = Field(None, pattern=r"^\d{2}:\d{2}(:\d{2})?$")
    end: str | None = Field(None, pattern=r"^\d{2}:\d{2}(:\d{2})?$")


class SystemNotifyPrefsIn(BaseModel):
    enabled: bool


class PaperWebhookPrefsIn(BaseModel):
    enabled: bool
    channels: list[str] | None = None


@router.put("/preferences/paper-webhook")
def update_paper_webhook(req: PaperWebhookPrefsIn) -> dict:
    """模拟盘成交推送开关与渠道多选 — 只影响模拟盘成交的 Webhook, 不动监控规则与竞价推送。

    兼容老调用方只传 {"enabled": bool}; 传入 channels 时同步保存多选渠道 (支持多个飞书)。
    """
    from app.services import preferences

    saved = preferences.set_paper_webhook_enabled(req.enabled)
    saved_channels = (
        preferences.set_paper_webhook_channels(req.channels)
        if req.channels is not None
        else preferences.get_paper_webhook_channels()
    )
    return {
        "paper_webhook_enabled": saved,
        "paper_webhook_channels": saved_channels,
    }


@router.put("/preferences/system-notify")
def update_system_notify(req: SystemNotifyPrefsIn) -> dict:
    """系统通知开关 — 开启后监控告警同时推送到操作系统通知中心。

    纯偏好, 无副作用 (不像策略监控要迁移规则), 直接落盘即可。
    quote_service 在每轮告警评估时读此开关决定是否发系统通知。
    """
    from app.services import preferences
    saved = preferences.set_system_notify_enabled(req.enabled)
    return {"system_notify_enabled": saved}


@router.post("/preferences/system-notify/test", dependencies=_MANAGE)
def send_system_notification_test() -> dict[str, bool]:
    """仅向运行面板后端的设备提交固定自检文案，不产生监控或交易事件。"""
    from app.services import notify_adapter, preferences

    if not preferences.get_system_notify_enabled():
        raise HTTPException(status_code=409, detail="请先开启系统通知")
    accepted = notify_adapter.notify(
        "行情面板 · 系统通知测试",
        "这是买入、卖出和风险提醒的通道自检。没有交易信号，未下单。",
    )
    if not accepted:
        raise HTTPException(status_code=503, detail="系统通知提交失败，请检查后端设备的通知权限和桌面环境")
    return {"accepted": True}


class FeishuWebhookPrefsIn(BaseModel):
    url: str
    secret: str = ""


class FeishuWebhookItemIn(BaseModel):
    id: str = ""
    name: str = ""
    url: str = ""
    secret: str = ""


class FeishuWebhooksPrefsIn(BaseModel):
    items: list[FeishuWebhookItemIn]


@router.put("/preferences/feishu-webhook")
def update_feishu_webhook(req: FeishuWebhookPrefsIn) -> dict:
    """默认飞书 Webhook 地址 + 签名密钥 (兼容旧接口, 对应 id='feishu' 通道)。

    - url: 传入空串表示清空配置; 非空则需为合法的飞书自定义机器人地址。
    - secret: 机器人启用了「签名校验」时填密钥, 留空表示不验签。
    """
    from app.services import preferences, webhook_adapter

    url = (req.url or "").strip()
    if url and not webhook_adapter.is_valid_feishu_url(url):
        raise HTTPException(
            status_code=400,
            detail="Webhook 地址非法, 需为飞书自定义机器人地址 "
                   "(https://open.feishu.cn/open-apis/bot/v2/hook/...)",
        )
    saved_url = preferences.set_feishu_webhook_url(url)
    saved_secret = preferences.set_feishu_webhook_secret((req.secret or "").strip())
    return {
        "feishu_webhook_url": saved_url,
        "feishu_webhook_secret": saved_secret,
        "feishu_webhooks": preferences.get_feishu_webhooks(),
    }


@router.put("/preferences/feishu-webhooks")
def update_feishu_webhooks(req: FeishuWebhooksPrefsIn) -> dict:
    """保存全部飞书 Webhook 通道列表 (支持多个飞书群, 每条可独立改名/配密钥)。"""
    from app.services import preferences, webhook_adapter

    raw_items: list[dict] = []
    for idx, item in enumerate(req.items):
        url = (item.url or "").strip()
        if url and not webhook_adapter.is_valid_feishu_url(url):
            label = (item.name or "").strip() or f"第 {idx + 1} 个飞书"
            raise HTTPException(
                status_code=400,
                detail=f"「{label}」Webhook 地址非法, 需为飞书自定义机器人地址 "
                       "(https://open.feishu.cn/open-apis/bot/v2/hook/...)",
            )
        raw_items.append({
            "id": (item.id or "").strip(),
            "name": (item.name or "").strip(),
            "url": url,
            "secret": (item.secret or "").strip(),
        })
    try:
        saved = preferences.set_feishu_webhooks(raw_items)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "feishu_webhooks": saved,
        "feishu_webhook_url": preferences.get_feishu_webhook_url(),
        "feishu_webhook_secret": preferences.get_feishu_webhook_secret(),
        "webhook_default_channels": preferences.get_webhook_default_channels(),
        "review_push_channels": preferences.get_review_push_channels(),
        "paper_webhook_channels": preferences.get_paper_webhook_channels(),
    }


class WecomWebhookPrefsIn(BaseModel):
    url: str


@router.put("/preferences/wecom-webhook")
def update_wecom_webhook(req: WecomWebhookPrefsIn) -> dict:
    """企业微信群推送 Webhook 地址 — 与飞书并列的第二推送通道。

    - url: 传入空串表示清空配置; 非空需为合法企业微信群推送 Webhook 地址, 或纯 key。
    - 用户可只填 key (webhook/send?key=xxx 的 xxx 部分), 后端自动补全为完整 URL。
    """
    from app.services import preferences, webhook_adapter

    url = (req.url or "").strip()
    if url and not webhook_adapter.is_valid_wecom_url(url):
        raise HTTPException(
            status_code=400,
            detail="Webhook 地址非法, 需为企业微信群推送 Webhook 地址 "
                   "(https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=... 或纯 key)",
        )
    saved_url = preferences.set_wecom_webhook_url(url)
    return {"wecom_webhook_url": saved_url}


class CustomWebhookPrefsIn(BaseModel):
    url: str
    # None preserves the stored secret; an explicit empty string clears it.
    secret: str | None = None


@router.put("/preferences/custom-webhook")
def update_custom_webhook(req: CustomWebhookPrefsIn) -> dict:
    """Configure the generic third-party JSON webhook and optional HMAC secret."""
    from app.services import preferences, webhook_adapter

    url = (req.url or "").strip()
    if url and not webhook_adapter.is_valid_custom_url(url):
        raise HTTPException(status_code=400, detail="Webhook 地址必须是完整的 HTTP(S) URL")
    saved_url = preferences.set_custom_webhook_url(url)
    if not saved_url:
        secrets_store.set_custom_webhook_secret("")
    elif req.secret is not None:
        secrets_store.set_custom_webhook_secret(req.secret)
    return {
        "custom_webhook_url": saved_url,
        "custom_webhook_secret_set": bool(secrets_store.get_custom_webhook_secret()),
    }


class EmailSmtpPrefsIn(BaseModel):
    host: str
    port: int = Field(default=465, ge=1, le=65535)
    security: Literal["ssl", "starttls", "none"] = "ssl"
    username: str = ""
    # None preserves the stored password; an explicit empty string clears it.
    password: str | None = None
    from_address: str = ""
    to_addresses: list[str] = Field(default_factory=list)


@router.put("/preferences/email-smtp")
def update_email_smtp(req: EmailSmtpPrefsIn) -> dict:
    """Configure the SMTP transport shared by monitor alerts and review reports."""
    from app.services import email_adapter, preferences

    host = (req.host or "").strip()
    username = (req.username or "").strip()
    from_address = (req.from_address or username).strip()
    recipients = list(dict.fromkeys(item.strip() for item in req.to_addresses if item.strip()))
    if host:
        if not from_address or not email_adapter.is_valid_email(from_address):
            raise HTTPException(status_code=400, detail="请填写有效的发件人邮箱")
        if not recipients or any(not email_adapter.is_valid_email(item) for item in recipients):
            raise HTTPException(status_code=400, detail="请至少填写一个有效的收件人邮箱")
        effective_password = (
            secrets_store.get_email_smtp_password()
            if req.password is None
            else req.password
        )
        if username and not effective_password:
            raise HTTPException(status_code=400, detail="已填写 SMTP 登录用户名, 请同时填写密码或授权码")
    else:
        username = ""
        from_address = ""
        recipients = []

    config = preferences.set_email_smtp_config({
        "host": host,
        "port": req.port,
        "security": req.security,
        "username": username,
        "from_address": from_address,
        "to_addresses": recipients,
    })
    if not host or not username:
        secrets_store.set_email_smtp_password("")
    elif req.password is not None:
        secrets_store.set_email_smtp_password(req.password)
    return {
        "email_smtp_config": config,
        "email_smtp_password_set": bool(secrets_store.get_email_smtp_password()),
    }


class WebhookTestIn(BaseModel):
    channel: str

    @field_validator("channel")
    @classmethod
    def _validate_channel(cls, value: str) -> str:
        from app.services import preferences

        if not preferences.is_valid_push_channel(value):
            raise ValueError(f"unsupported webhook channel: {value}")
        return value


@router.post("/preferences/webhook-test")
def test_webhook(req: WebhookTestIn) -> dict:
    """向已保存的 Webhook 地址发送一条测试消息，验证配置是否正确。

    只测试已保存的配置（与生产推送同源），不测试未保存草稿。
    未配置 / 地址非法 / 发送失败均返回 HTTP 200 + {ok: False}，
    前端统一读 detail 渲染绿/红，不抛 400。
    """
    from app.services import preferences, webhook_adapter

    title = "Tick Stock Panel 推送测试"
    body = "如果你看到这条消息，说明推送配置正确 🎉"

    if preferences.is_feishu_channel(req.channel):
        target = preferences.get_feishu_webhook(req.channel)
        if target is None:
            return {"ok": False, "detail": "未找到该飞书通道，请先保存配置"}
        url = target.get("url", "")
        if not url:
            return {"ok": False, "detail": f"尚未配置「{target.get('name') or '飞书'}」Webhook，请先保存"}
        if not webhook_adapter.is_valid_feishu_url(url):
            return {"ok": False, "detail": f"已保存的「{target.get('name') or '飞书'}」Webhook 地址非法，请重新保存"}
        secret = target.get("secret", "")
        target_name = target.get("name", "")
        test_body = body if target_name in ("", "飞书") else f"通道：{target_name}\n{body}"
        # 诊断用途单次尝试: 失败即返回, 不等生产退避重试 (~17s)
        ok = webhook_adapter.send_feishu(url, title, test_body, secret, max_attempts=1)
    elif req.channel == "wecom":
        url = preferences.get_wecom_webhook_url()
        if not url:
            return {"ok": False, "detail": "尚未配置企业微信 Webhook，请先保存"}
        if not webhook_adapter.is_valid_wecom_url(url):
            return {"ok": False, "detail": "已保存的企业微信 Webhook 地址非法，请重新保存"}
        ok = webhook_adapter.send_wecom(url, title, body)
    elif req.channel == "custom":
        url = preferences.get_custom_webhook_url()
        if not url:
            return {"ok": False, "detail": "尚未配置第三方 Webhook, 请先保存"}
        if not webhook_adapter.is_valid_custom_url(url):
            return {"ok": False, "detail": "已保存的第三方 Webhook 地址非法, 请重新保存"}
        ok = webhook_adapter.send_custom(
            url,
            title,
            body,
            event_type="test",
            secret=secrets_store.get_custom_webhook_secret(),
            max_attempts=1,
        )
    else:  # email
        from app.services import email_adapter

        config = preferences.get_email_smtp_config()
        if not email_adapter.is_configured(config):
            return {"ok": False, "detail": "尚未完整配置邮件 SMTP, 请先保存"}
        ok = email_adapter.send_email(
            config,
            secrets_store.get_email_smtp_password(),
            title,
            body,
            max_attempts=1,
        )

    if ok:
        return {"ok": True, "detail": "测试消息已发送, 请检查对应接收端"}
    return {"ok": False, "detail": "推送失败：网络不可达或地址/密钥不正确，详情见后端日志"}


class WecomBotPrefsIn(BaseModel):
    bot_id: str
    secret: str
    enabled: bool = True


@router.put("/preferences/wecom-bot")
def update_wecom_bot(req: WecomBotPrefsIn, request: Request) -> dict:
    """企业微信智能机器人(BotID + Secret)配置 — 长连接通道。

    保存凭证后立即重建连接(stop→start), 因每机器人仅允许 1 条长连接。
    - bot_id/secret 均传空串表示清空配置并断开连接。
    - enabled 控制是否启用长连接(凭证齐全时生效)。
    """
    from app.services import preferences

    bot_id = (req.bot_id or "").strip()
    secret = (req.secret or "").strip()
    preferences.set_wecom_bot_id(bot_id)
    preferences.set_wecom_bot_secret(secret)
    # 凭证不齐时强制关闭(避免 enabled=True 但连不上)
    enabled = req.enabled and bool(bot_id) and bool(secret)
    preferences.set_wecom_bot_enabled(enabled)

    # 立即应用: 重建连接
    bot_svc = getattr(request.app.state, "wecom_bot_service", None)
    status: dict = {}
    if bot_svc:
        bot_svc.apply_credential_change()
        status = bot_svc.status()
    return {
        "wecom_bot_id": preferences.get_wecom_bot_id(),
        "wecom_bot_secret": preferences.get_wecom_bot_secret(),
        "wecom_bot_enabled": preferences.get_wecom_bot_enabled(),
        "wecom_bot_status": status,
    }


class WecomBotToggleIn(BaseModel):
    enabled: bool


@router.put("/preferences/wecom-bot-toggle")
def toggle_wecom_bot(req: WecomBotToggleIn, request: Request) -> dict:
    """独立开关: 启用/禁用智能机器人长连接(不改动凭证)。

    凭证不齐时强制返回未启用(无法连接)。
    """
    from app.services import preferences

    bot_id = preferences.get_wecom_bot_id()
    secret = preferences.get_wecom_bot_secret()
    enabled = req.enabled and bool(bot_id) and bool(secret)
    preferences.set_wecom_bot_enabled(enabled)

    bot_svc = getattr(request.app.state, "wecom_bot_service", None)
    status: dict = {}
    if bot_svc:
        bot_svc.apply_credential_change()
        status = bot_svc.status()
    return {"wecom_bot_enabled": enabled, "wecom_bot_status": status}


class WebhookEnabledDefaultIn(BaseModel):
    enabled: bool


@router.put("/preferences/webhook-enabled-default")
def update_webhook_enabled_default(req: WebhookEnabledDefaultIn) -> dict:
    """新建监控规则时是否默认勾选推送 (老布尔接口, 兼容旧前端)。

    新数据模型为渠道数组 (webhook_default_channels); 此处转译为
    True→['feishu','wecom'], False→[]。新前端请改用 webhook-default-channels 接口。
    """
    from app.services import preferences

    saved = preferences.set_webhook_enabled_default(req.enabled)
    return {"webhook_enabled_default": saved}


class WebhookDefaultChannelsIn(BaseModel):
    channels: list[str]  # 多选: feishu / wecom / custom / email; 空数组=不推送


@router.put("/preferences/webhook-default-channels")
def update_webhook_default_channels(req: WebhookDefaultChannelsIn) -> dict:
    """新建监控规则时默认勾选的推送渠道 (多选)。

    作为新建规则的默认推送渠道预填, 单条规则仍可在规则编辑页独立修改。
    空数组=默认不推送。白名单外的渠道会被过滤掉。
    """
    from app.services import preferences

    saved = preferences.set_webhook_default_channels(req.channels)
    return {"webhook_default_channels": saved}


@router.put("/preferences/quote-interval")
def update_quote_interval(req: QuoteIntervalIn, request: Request) -> dict:
    """更新行情轮询间隔。按档位自动 clamp。"""
    qs = getattr(request.app.state, "quote_service", None)
    if not qs:
        return {"interval": req.interval, "min_interval": 6.0, "max_interval": 60.0}
    clamped = qs.set_interval(req.interval)
    return {
        "interval": clamped,
        "min_interval": qs.get_min_interval(),
        "max_interval": qs.MAX_INTERVAL,
    }


@router.get("/preferences/quote-interval")
def get_quote_interval(request: Request) -> dict:
    """获取当前行情轮询间隔和档位限制。"""
    qs = getattr(request.app.state, "quote_service", None)
    if not qs:
        return {"interval": 6.0, "min_interval": 6.0, "max_interval": 60.0}
    return {
        "interval": qs._interval,
        "min_interval": qs.get_min_interval(),
        "max_interval": qs.MAX_INTERVAL,
    }


@router.get("/preferences/auction-strategy-window")
def get_auction_strategy_window_pref() -> dict:
    """竞价策略评估窗口 (盘前只跑 type=strategy 规则的时段)。

    默认 09:25:30~09:30:00。窗口必须晚于数据源定型时刻, 早于开盘, 才能让竞价
    策略在开盘前出结果并推送。
    """
    from app.services import preferences

    enabled, start, end = preferences.get_auction_strategy_window()
    return {
        "enabled": enabled, "start": start, "end": end,
        "default_start": "09:25:30", "default_end": "09:30:00",
    }


@router.put("/preferences/auction-strategy-window")
def update_auction_strategy_window_pref(req: AuctionStrategyWindowIn) -> dict:
    """更新竞价策略评估窗口。字段可选, 只改传入项; 非法时刻归一为默认值。"""
    from app.services import preferences

    enabled, start, end = preferences.set_auction_strategy_window(
        enabled=req.enabled, start=req.start, end=req.end,
    )
    return {"enabled": enabled, "start": start, "end": end}


class TestEndpointIn(BaseModel):
    url: str
    # 测试轮数;不传时取 endpoints.json 的 testRounds(默认 5)
    rounds: int | None = None


# 官方端点发现清单 —— 前端浏览器无法直接跨域拉取 tickflow.org/endpoints.json
# (无 CORS 头),因此由后端代理。缓存 5 分钟,失败时回退到内置列表。
ENDPOINTS_URL = "https://tickflow.org/endpoints.json"
ENDPOINTS_TTL = 300.0  # 秒

# 回退列表 —— 与官方 endpoints.json 的 endpoints[] 字段对齐。
# 当远程拉取失败时使用,保证 UI 永远有内容可显示。
_FALLBACK_ENDPOINTS: list[dict] = [
    {
        "id": "default",
        "url": "https://api.tickflow.org",
        "label": "默认端点",
        "region": "auto",
        "description": "默认端点",
        "premium": False,
    },
    {
        "id": "hk",
        "url": "https://hk-api.tickflow.org",
        "label": "香港端点",
        "region": "ap-east-1",
        "description": "备用端点，部分地区访问更稳定",
        "premium": False,
    },
    {
        "id": "sg",
        "url": "https://sg-api.tickflow.org",
        "label": "新加坡端点",
        "region": "ap-southeast-1",
        "description": "备用端点，亚太地区访问更稳定",
        "premium": False,
    },
    {
        "id": "us",
        "url": "https://us-api.tickflow.org",
        "label": "美国端点",
        "region": "us-east-1",
        "description": "备用端点，欧美地区访问更稳定",
        "premium": False,
    },
    {
        "id": "cn",
        "url": "https://139.196.55.234:50443",
        "label": "中国大陆端点（Beta）",
        "region": "cn-east-1",
        "description": "备用端点，中国大陆地区访问更稳定，目前处于测试阶段，谨慎使用",
        "premium": False,
    },
    {
        "id": "cn-premium",
        "url": "https://106.15.238.72:50443",
        "label": "中国大陆专线端点",
        "region": "cn-east-1",
        "description": "专线加速端点，需要专线加速权限（该权限包含在 Expert 及以上套餐中，也可通过自定义组合单独开通）",
        "premium": True,
    },
]

# 进程内缓存:{ "ts": float, "data": dict }
_endpoints_cache: dict = {"ts": 0.0, "data": None}


@router.get("/endpoints")
def list_endpoints() -> dict:
    """代理拉取 tickflow.org/endpoints.json 并返回规范化端点列表。

    前端无法跨域直连该 URL(无 CORS 头),故由本接口代理。带 8s 超时、
    5 分钟内存缓存,远程失败时回退到内置列表,保证 UI 始终有内容。
    返回结构与原始 endpoints.json 一致(透传 schema/version 等元信息)。
    """
    import httpx

    now = time.monotonic()
    cached = _endpoints_cache.get("data")
    if cached is not None and (now - _endpoints_cache["ts"]) < ENDPOINTS_TTL:
        return cached

    source = "remote"
    data: dict | None = None
    try:
        resp = httpx.get(ENDPOINTS_URL, timeout=8.0, follow_redirects=True)
        if resp.status_code == 200:
            parsed = resp.json()
            eps = parsed.get("endpoints")
            # 校验:必须是列表且每项含必要字段,否则视为无效
            if isinstance(eps, list) and all(
                isinstance(e, dict) and "url" in e for e in eps
            ):
                data = {
                    "version": parsed.get("version", 1),
                    "description": parsed.get(
                        "description", "TickFlow API 端点配置"
                    ),
                    "healthPath": parsed.get("healthPath", "/health"),
                    "testRounds": parsed.get("testRounds", 5),
                    "endpoints": eps,
                }
    except (httpx.HTTPError, ValueError):
        logger.warning("拉取 endpoints.json 失败，使用内置回退列表", exc_info=True)

    if data is None:
        source = "fallback"
        data = {
            "version": 1,
            "description": "TickFlow API 端点配置",
            "healthPath": "/health",
            "testRounds": 5,
            "endpoints": _FALLBACK_ENDPOINTS,
        }

    # 标记数据来源,便于前端提示(回退时显示"内置列表")。
    data["source"] = source
    _endpoints_cache["ts"] = now
    _endpoints_cache["data"] = data
    return data


async def _http_ping(url: str, timeout: float = 10.0) -> float | None:
    """单次异步 GET 请求并返回延迟(ms),失败返回 None。

    对齐官方 latency_test.py:用 /health 轻量端点测真实网络延迟,
    不携带 API Key(/health 公开)。异步实现,保证多端点并行测速不阻塞。
    """
    import httpx

    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            resp = await client.get(url)
            dt = (time.perf_counter() - t0) * 1000
            # 只把 <400 视为成功;4xx/5xx 也算"不可达"
            if resp.status_code < 400:
                return round(dt, 2)
            return None
    except (httpx.TimeoutException, httpx.ConnectError, httpx.HTTPError, OSError):
        return None


@router.post("/test_endpoint")
async def test_endpoint(req: TestEndpointIn) -> dict:
    """测试端点网络延迟:对 /health 多轮探测取中位数。

    参考 TickFlow 官方 latency_test.py:
    - 路径用 /health(公开、轻量),反映真实网络延迟而非业务接口耗时
    - 多轮探测(默认 5 轮,取自 endpoints.json 的 testRounds),间隔 0.3s
    - 返回 median/min/max/success,前端显示中位数
    - 异步实现,保证"全部测速"时多端点真正并行
    """
    import asyncio
    import statistics

    base = req.url.rstrip("/")
    # 缓存初值的 "data" 是 None(键存在, get 的默认值不生效), 端点清单未预热时要兜底
    manifest = _endpoints_cache.get("data") or {}
    rounds = max(1, min(10, req.rounds or manifest.get("testRounds", 5)))
    health_url = base + "/health"

    latencies: list[float] = []
    for _ in range(rounds):
        ms = await _http_ping(health_url)
        if ms is not None:
            latencies.append(ms)
        # 官方脚本间隔 0.3s;末轮无需等待
        await asyncio.sleep(0.3)

    success = len(latencies)
    if success == 0:
        return {
            "ok": False,
            "error": "不可达",
            "url": req.url,
            "rounds": rounds,
            "success": 0,
            "median_ms": None,
            "min_ms": None,
            "max_ms": None,
        }

    median = round(statistics.median(latencies), 2)
    return {
        "ok": True,
        "url": req.url,
        "rounds": rounds,
        "success": success,
        "median_ms": median,
        "min_ms": round(min(latencies), 2),
        "max_ms": round(max(latencies), 2),
        # 兼容旧字段:取中位数作为代表延迟
        "latency_ms": median,
    }


class PipelineScheduleIn(BaseModel):
    hour: int
    minute: int


@router.put("/preferences/pipeline-schedule")
def update_pipeline_schedule(req: PipelineScheduleIn, request: Request) -> dict:
    """保存盘后管道调度时间并立即 reschedule。"""
    from app.services import preferences
    sched = preferences.set_pipeline_schedule(req.hour, req.minute)

    # 动态 reschedule
    from apscheduler.triggers.cron import CronTrigger
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler:
        scheduler.reschedule_job(
            "daily_pipeline",
            trigger=CronTrigger(
                day_of_week="mon-fri",
                hour=sched["hour"],
                minute=sched["minute"],
                timezone="Asia/Shanghai",
            ),
        )
        logger.info("pipeline rescheduled to %02d:%02d mon-fri", sched["hour"], sched["minute"])

    return sched


@router.put("/preferences/instruments-schedule")
def update_instruments_schedule(req: PipelineScheduleIn, request: Request) -> dict:
    """保存盘前标的维表调度时间并立即 reschedule。"""
    from app.services import preferences
    sched = preferences.set_instruments_schedule(req.hour, req.minute)

    from apscheduler.triggers.cron import CronTrigger
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler:
        scheduler.reschedule_job(
            "pre_market_instruments",
            trigger=CronTrigger(
                day_of_week="mon-fri",
                hour=sched["hour"],
                minute=sched["minute"],
                timezone="Asia/Shanghai",
            ),
        )
        return sched


class EnrichedBatchSizeIn(BaseModel):
    size: int


@router.put("/preferences/enriched-batch-size")
def update_enriched_batch_size(req: EnrichedBatchSizeIn) -> dict:
    """保存 enriched 全量计算批次大小。"""
    from app.services import preferences
    size = preferences.set_enriched_batch_size(req.size)
    return {"enriched_batch_size": size}


class IndexDailyBatchSizeIn(BaseModel):
    size: int


@router.put("/preferences/index-daily-batch-size")
def update_index_daily_batch_size(req: IndexDailyBatchSizeIn) -> dict:
    """保存指数日 K 同步批次大小。"""
    from app.services import preferences
    size = preferences.set_index_daily_batch_size(req.size)
    return {"index_daily_batch_size": size}


class BatchSymbolsIn(BaseModel):
    size: int


@router.put("/preferences/daily-batch-symbols")
def update_daily_batch_symbols(req: BatchSymbolsIn) -> dict:
    """保存 daily-batch 单请求标的数上限 (同时是前端分块大小)。"""
    from app.services import preferences
    return {"daily_batch_symbols": preferences.set_daily_batch_symbols(req.size)}


@router.put("/preferences/minute-batch-symbols")
def update_minute_batch_symbols(req: BatchSymbolsIn) -> dict:
    """保存 minute-batch 单请求标的数上限 (同时是前端分块大小)。"""
    from app.services import preferences
    return {"minute_batch_symbols": preferences.set_minute_batch_symbols(req.size)}


class BacktestWorkerRssLimitIn(BaseModel):
    gib: int = Field(ge=0, le=64, description="回测/优化 worker RSS 上限 (GiB), 0 = 不限制")


@router.put("/preferences/backtest-worker-rss-limit")
def update_backtest_worker_rss_limit(req: BacktestWorkerRssLimitIn) -> dict:
    """保存回测/优化 worker RSS 内存上限 (GiB)。对下一个任务即生效, 无需重启。"""
    from app.services import preferences
    return {
        "backtest_worker_rss_limit_gib": preferences.set_backtest_worker_rss_limit_gib(req.gib)
    }


# ── 五档盘口 sealed 配置 ──────────────────────────────

class LimitLadderMonitorIn(BaseModel):
    enabled: bool


@router.put("/preferences/limit-ladder-monitor")
def update_limit_ladder_monitor(req: LimitLadderMonitorIn, request: Request) -> dict:
    """连板梯队 5 档监控开关。开启→启动 depth 轮询, 关闭→停止。"""
    from app.services import preferences
    preferences.save({"limit_ladder_monitor_enabled": req.enabled})

    # 立即应用: 启停 depth 轮询线程
    depth_svc = getattr(request.app.state, "depth_service", None)
    if depth_svc:
        depth_svc.apply_monitor_toggle(req.enabled)

    return {"limit_ladder_monitor_enabled": req.enabled}


@router.post("/preferences/limit-ladder-monitor/run")
def run_limit_ladder_fix(request: Request) -> dict:
    """立即手动修正一次真假板并更新缓存。需要批量五档盘口数据。"""
    from app.data_providers.capability_set import Cap
    capset = request.app.state.capabilities
    capset.require(Cap.DEPTH5_BATCH)  # 无能力抛 CapabilityDenied(403)

    depth_svc = getattr(request.app.state, "depth_service", None)
    if not depth_svc:
        raise HTTPException(status_code=503, detail="depth 服务未初始化")
    result = depth_svc.run_once()
    # sealed 数据变了, 清看板总览缓存, 否则看板在 TTL 窗口内仍返回旧的 limit_up/fake 等
    if result.get("ok"):
        from app.api.overview import invalidate_overview_cache
        invalidate_overview_cache()
    return result


class DepthPollingIntervalIn(BaseModel):
    interval: float


@router.put("/preferences/depth-polling-interval")
def update_depth_polling_interval(req: DepthPollingIntervalIn, request: Request) -> dict:
    """保存五档盘口盘中轮询间隔(秒)。需要批量五档盘口数据。"""
    from app.data_providers.capability_set import Cap
    request.app.state.capabilities.require(Cap.DEPTH5_BATCH)

    from app.services import preferences
    interval = preferences.set_depth_polling_interval(req.interval)
    return {"depth_polling_interval": interval}


class DepthFinalizeTimeIn(BaseModel):
    hour: int
    minute: int


@router.put("/preferences/depth-finalize-time")
def update_depth_finalize_time(req: DepthFinalizeTimeIn, request: Request) -> dict:
    """保存盘后 sealed 定版时间(范围15:01~18:00)并立即 reschedule。需要批量五档盘口数据。"""
    from app.data_providers.capability_set import Cap
    request.app.state.capabilities.require(Cap.DEPTH5_BATCH)

    from app.services import preferences
    sched = preferences.set_depth_finalize_time(req.hour, req.minute)

    from apscheduler.triggers.cron import CronTrigger
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler:
        scheduler.reschedule_job(
            "depth_finalize",
            trigger=CronTrigger(
                day_of_week="mon-fri",
                hour=sched["hour"],
                minute=sched["minute"],
                timezone="Asia/Shanghai",
            ),
        )
        logger.info("depth_finalize rescheduled to %02d:%02d mon-fri", sched["hour"], sched["minute"])

    return sched


class ReviewScheduleIn(BaseModel):
    enabled: bool
    hour: int
    minute: int


@router.put("/preferences/review-schedule")
def update_review_schedule(req: ReviewScheduleIn, request: Request) -> dict:
    """保存定时复盘调度并立即更新 APScheduler job。

    - enabled=True: 注册/更新 job(工作日定时生成复盘报告)
    - enabled=False: 移除 job(停止定时复盘)
    - 校验: 开启时若 AI Key 未配置则拒绝(复盘依赖 AI), 提示用户先配置。
    - 时间下限 15:00(A股收盘), 由 preferences 层强制。
    """
    from app.services import preferences

    if req.enabled:
        # 复盘必须有 AI Key, 否则每日报错刷日志
        from app import secrets_store
        if not secrets_store.get_ai_key():
            raise HTTPException(
                status_code=400,
                detail="复盘依赖 AI,请先在「设置 → AI」配置 API Key 后再开启定时复盘",
            )

    sched = preferences.set_review_schedule(req.enabled, req.hour, req.minute)

    # 动态操作 APScheduler job
    from app.jobs.daily_pipeline import REVIEW_JOB_ID, _register_review_job
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler:
        if sched["enabled"]:
            _register_review_job(scheduler, request.app.state.repo, sched["hour"], sched["minute"])
            logger.info("scheduled_review enabled @%02d:%02d mon-fri", sched["hour"], sched["minute"])
        else:
            try:
                scheduler.remove_job(REVIEW_JOB_ID)
                logger.info("scheduled_review disabled (job removed)")
            except Exception:
                pass  # job 本就不存在(从未开过), 无需处理

    return sched


class ReviewPushIn(BaseModel):
    channels: list[str]  # 多选: feishu / wecom / custom / email; 空数组=不推送
    mode: str | None = None  # 可选: auto=归档即推 / manual=仅显式 push; 不传则不变


@router.put("/preferences/review-push")
def update_review_push(req: ReviewPushIn) -> dict:
    """复盘推送设置(渠道多选 + 触发方式)。

    纯偏好, 与定时复盘 / 实时行情完全独立, 常驻可单独设置。空数组=不推送。
    实际推送由归档端点(POST /api/market-recap/reports)与定时任务(_run_scheduled_review)
    在归档后读取渠道列表, 并按 review_push_mode 决定是否外发:
      - manual: 定时复盘只归档不推送, 手动保存需显式 push=true
      - auto: 归档即推(行为与旧逻辑一致)
    白名单外的渠道会被过滤掉, 白名单外的 mode 值回退 manual。
    """
    from app.services import preferences
    saved = preferences.set_review_push_channels(req.channels)
    mode = preferences.get_review_push_mode()
    if req.mode is not None:
        mode = preferences.set_review_push_mode(req.mode)
    return {"review_push_channels": saved, "review_push_mode": mode}


class MarketRecapPromptIn(BaseModel):
    prompt: str  # 自定义系统提示词全文; 空串 = 恢复内置默认模板


@router.get("/preferences/market-recap-prompt")
def get_market_recap_prompt() -> dict:
    """复盘系统提示词: 自定义值 + 内置默认全文。

    默认全文单独按需拉取 (约 2.4k 字符), 不塞进 GET /preferences 大 dict。
    """
    from app.services import preferences
    from app.services.market_recap import _SYSTEM_PROMPT

    custom = preferences.get_market_recap_system_prompt()
    return {"custom": custom, "default": _SYSTEM_PROMPT, "customized": bool(custom)}


@router.put("/preferences/market-recap-prompt")
def update_market_recap_prompt(req: MarketRecapPromptIn) -> dict:
    """保存自定义复盘系统提示词; 空串恢复默认模板。超长返回 400。"""
    from app.services import preferences

    try:
        saved = preferences.set_market_recap_system_prompt(req.prompt)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {"custom": saved, "customized": bool(saved)}


# ================================================================
# API Token 管理 (open-platform-plan §4) — 仅 UI 会话可达
# (挂在 /api/settings 前缀下, 受访问密码保护; Token 通道无对应 scope,
#  网关规则表里没有本组端点, Bearer 调用会被 403 拒绝)
# ================================================================
class ApiTokenCreateIn(BaseModel):
    name: str
    scopes: list[str]
    local_mcp: bool = False


@router.get("/api-tokens", dependencies=_MANAGE)
def api_tokens_list(request: Request) -> dict:
    from app.services import api_tokens as svc

    return {"tokens": svc.list_tokens(request.app.state.repo.store.data_dir)}


@router.post("/api-tokens", dependencies=_MANAGE)
def api_tokens_create(body: ApiTokenCreateIn, request: Request) -> dict:
    """创建 Token — 明文只在本次响应出现一次, 前端弹窗提示立即保存。"""
    from app.services import api_tokens as svc

    try:
        record, plaintext = svc.create_token(
            request.app.state.repo.store.data_dir, body.name, body.scopes, local_mcp=body.local_mcp,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {"token": record, "plaintext": plaintext}


@router.delete("/api-tokens/{token_id}", dependencies=_MANAGE)
def api_tokens_revoke(token_id: str, request: Request) -> dict:
    from app.services import api_tokens as svc

    if not svc.revoke_token(request.app.state.repo.store.data_dir, token_id):
        raise HTTPException(status_code=404, detail=f"Token '{token_id}' 不存在")
    return {"status": "revoked", "id": token_id}


# ── 声效语音包: 用户上传自定义提示音 (data/sound_packs), 前端以 custom:<文件名> 选择 ──

_SOUND_PACK_DIR = "sound_packs"
# 浏览器 <audio> 即取即播, 单文件无需过大; 过大的文件上传慢且占磁盘
_SOUND_PACK_MAX_BYTES = 4 * 1024 * 1024
_SOUND_PACK_EXTS = {".mp3", ".wav", ".ogg", ".m4a", ".aac", ".flac", ".opus", ".webm"}
_SOUND_PACK_MEDIA_TYPES = {
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg",
    ".m4a": "audio/mp4", ".aac": "audio/aac", ".flac": "audio/flac",
    ".opus": "audio/ogg", ".webm": "audio/webm",
}


def _sound_pack_dir(request: Request) -> Path:
    return request.app.state.repo.store.data_dir / _SOUND_PACK_DIR


def _safe_pack_path(pack_dir: Path, name: str) -> Path:
    """名字 → 目录内路径; 拒绝穿越/非法名。"""
    if not name or "/" in name or "\\" in name or ".." in name or name != name.strip():
        raise HTTPException(status_code=400, detail="语音包名称非法")
    path = (pack_dir / name).resolve()
    if path.parent != pack_dir.resolve():
        raise HTTPException(status_code=400, detail="语音包名称非法")
    return path


@router.get("/sound-packs")
def sound_packs_list(request: Request) -> dict:
    pack_dir = _sound_pack_dir(request)
    packs: list[dict] = []
    if pack_dir.is_dir():
        for f in sorted(pack_dir.iterdir()):
            if f.is_file() and f.suffix.lower() in _SOUND_PACK_EXTS:
                packs.append({
                    "name": f.name,
                    "size": f.stat().st_size,
                    "ext": f.suffix.lower().lstrip("."),
                })
    return {"packs": packs}


@router.post("/sound-packs")
async def sound_packs_upload(request: Request, file: UploadFile = File(...)) -> dict:
    import re

    raw = file.filename or ""
    suffix = Path(raw).suffix.lower()
    if suffix not in _SOUND_PACK_EXTS:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的音频格式 '{suffix or '(无后缀)'}', 可选: {', '.join(sorted(_SOUND_PACK_EXTS))}",
        )
    # 词干只保留安全字符 (中文/字母/数字/_-.), 其余替换为 _; 控制长度防文件名失控
    stem = re.sub(r"[^\w\-.()\u4e00-\u9fff]", "_", Path(raw).stem).strip("._")[:40] or "pack"
    name = f"{stem}{suffix}"

    data = await file.read()
    if len(data) > _SOUND_PACK_MAX_BYTES:
        raise HTTPException(
            status_code=400,
            detail=f"文件超过 {_SOUND_PACK_MAX_BYTES // 1024 // 1024}MB 上限 (当前 {len(data) / 1024 / 1024:.1f}MB)",
        )
    if not data:
        raise HTTPException(status_code=400, detail="空文件")

    pack_dir = _sound_pack_dir(request)
    pack_dir.mkdir(parents=True, exist_ok=True)
    target = _safe_pack_path(pack_dir, name)
    # 同名重传 = 替换 (用户自定义音的自然语义)
    target.write_bytes(data)
    return {"status": "saved", "pack": {"name": name, "size": len(data), "ext": suffix.lstrip(".")}}


@router.delete("/sound-packs/{name}")
def sound_packs_delete(name: str, request: Request) -> dict:
    path = _safe_pack_path(_sound_pack_dir(request), name)
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"语音包 '{name}' 不存在")
    path.unlink()
    return {"status": "deleted", "name": name}


@router.get("/sound-packs/{name}/file")
def sound_packs_file(name: str, request: Request) -> FileResponse:
    path = _safe_pack_path(_sound_pack_dir(request), name)
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"语音包 '{name}' 不存在")
    media_type = _SOUND_PACK_MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream")
    return FileResponse(path, media_type=media_type)


# ================================================================
# 数据存储目录管理 — 查看 / 预检 / 离线迁移绑定 / 旧备份清理
# ================================================================
class DataDirPreflightIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_dir: str
    mode: Literal["migrate", "rebind"] = "migrate"
    auto_append_subdir: bool = True


class DataDirApplyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_dir: str
    mode: Literal["migrate", "rebind"] = "migrate"
    auto_append_subdir: bool = True
    confirmed_warnings: list[str] = Field(default_factory=list)


class DataDirCleanupIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["delete", "dismiss"]
    ticket: str = Field(min_length=32, max_length=32)


def _logical_data_dir(request: Request) -> Path:
    """Resolve the logical data root (unwrapping desktop managed workspace slots)."""
    from app.desktop_engines.workspaces import logical_root

    return logical_root(Path(request.app.state.repo.store.data_dir))


@router.get("/data-dir", dependencies=_MANAGE)
def get_data_dir_status(request: Request) -> dict:
    """返回当前生效的数据目录、配置来源、体积、磁盘空间与旧目录清理状态。"""
    import shutil

    from app.config import data_dir_source_info
    from app.services.data_dir_migration import scan_data_dir_size

    data_dir = _logical_data_dir(request)
    info = data_dir_source_info()
    source_stats = scan_data_dir_size(data_dir)
    disk_stats: dict[str, int | None] = {"free_bytes": None, "total_bytes": None}
    try:
        usage = shutil.disk_usage(data_dir)
        disk_stats = {"free_bytes": usage.free, "total_bytes": usage.total}
    except OSError:
        pass

    previous_stats = None
    prev_raw = info.get("previous_data_dir")
    if info.get("previous_cleanup_pending") and isinstance(prev_raw, str):
        prev_path = Path(prev_raw)
        if prev_path.is_dir() and not prev_path.is_symlink():
            previous_stats = scan_data_dir_size(prev_path)

    return {
        "data_dir": str(data_dir),
        **info,
        "source_stats": source_stats,
        "disk_stats": disk_stats,
        "previous_dir_stats": previous_stats,
    }


@router.post("/data-dir/preflight", dependencies=_MANAGE)
def preflight_data_dir(body: DataDirPreflightIn, request: Request) -> dict:
    """对目标数据目录执行全面只读预检（路径、权限、SQLite 锁、空间、运行中任务）。"""
    from app.config import data_dir_source_info
    from app.services.data_dir_migration import collect_active_tasks, preflight_data_dir_change

    data_dir = _logical_data_dir(request)
    info = data_dir_source_info()
    tasks = collect_active_tasks(request.app.state)
    default_dir = Path(str(info["default_data_dir"]))
    return preflight_data_dir_change(
        data_dir,
        body.target_dir,
        mode=body.mode,
        active_tasks=tasks,
        auto_append_subdir=body.auto_append_subdir,
        default_data_dir=default_dir,
    )


@router.post("/data-dir/apply", dependencies=_MANAGE)
def apply_data_dir_change(body: DataDirApplyIn, request: Request) -> dict:
    """提交数据目录迁移或绑定（桌面端触发停服离线迁移/重启；源码模式更新 .env）。"""
    import uuid

    from app.config import _ENV_FILE, data_dir_source_info
    from app.desktop import request_desktop_restart
    from app.services.data_dir_migration import (
        _update_dotenv_data_dir,
        collect_active_tasks,
        preflight_data_dir_change,
    )
    from app.services.storage_bootstrap import (
        StorageBootstrapError,
        set_direct_binding,
        set_pending_migration,
    )

    info = data_dir_source_info()
    deployment_mode = str(info["deployment_mode"])
    if deployment_mode == "docker":
        raise HTTPException(
            status_code=409,
            detail="Docker 部署请在宿主机 .env 设置 HOST_DATA_DIR 并重建容器，不支持在页面内切换容器目录",
        )
    if info.get("env_overridden"):
        raise HTTPException(
            status_code=409,
            detail="当前数据目录由进程环境变量 DATA_DIR 强制指定，请先修改启动环境后再切换",
        )

    data_dir = _logical_data_dir(request)
    tasks = collect_active_tasks(request.app.state)
    preflight = preflight_data_dir_change(
        data_dir,
        body.target_dir,
        mode=body.mode,
        active_tasks=tasks,
        auto_append_subdir=body.auto_append_subdir,
        default_data_dir=Path(str(info["default_data_dir"])),
    )
    if not preflight["ok"]:
        first_err = preflight["errors"][0]["message"] if preflight["errors"] else "目录预检未通过"
        raise HTTPException(status_code=400, detail=first_err)

    unconfirmed = [
        w["code"]
        for w in preflight.get("warnings", [])
        if w["code"] not in set(body.confirmed_warnings)
    ]
    if unconfirmed:
        raise HTTPException(
            status_code=400,
            detail="请先确认所有风险提示后再提交更改",
        )

    resolved_target = Path(preflight["resolved_target"])

    if deployment_mode == "source":
        if body.mode == "migrate":
            cmd = f'uv run python -m app.services.data_dir_migration --to "{resolved_target}" --update-env'
            raise HTTPException(
                status_code=409,
                detail=f"源码模式请先停止运行中的服务，再在 backend 目录执行离线迁移命令：{cmd}",
            )
        try:
            _update_dotenv_data_dir(_ENV_FILE, resolved_target)
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=500, detail=f"写入 .env 失败：{exc}") from exc
        return {
            "ok": True,
            "action": "dotenv_updated",
            "target": str(resolved_target),
            "restarting": False,
            "message": f"已将 DATA_DIR={resolved_target} 写入 .env，重启后端服务后生效。",
        }

    # Frozen desktop mode
    try:
        if body.mode == "rebind":
            set_direct_binding(resolved_target, previous=data_dir)
            restarting = request_desktop_restart("relaunch")
            return {
                "ok": True,
                "action": "rebind",
                "target": str(resolved_target),
                "restarting": restarting,
                "message": (
                    "已绑定新数据目录，正在重启桌面应用…"
                    if restarting
                    else "已绑定新数据目录，请手动重启桌面应用生效。"
                ),
            }

        mig_id = f"mig_{uuid.uuid4().hex[:12]}"
        set_pending_migration(
            migration_id=mig_id,
            mode="migrate",
            source=data_dir,
            target=resolved_target,
            state="requested",
        )
        restarting = request_desktop_restart("migrate")
        return {
            "ok": True,
            "action": "migrate",
            "migration_id": mig_id,
            "target": str(resolved_target),
            "restarting": restarting,
            "message": (
                "正在优雅停服并切入离线迁移窗口，请勿拔出目标硬盘…"
                if restarting
                else "迁移计划已保存，请退出并重新打开桌面应用以开始离线迁移。"
            ),
        }
    except (StorageBootstrapError, OSError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/data-dir/cleanup-previous", dependencies=_MANAGE)
def cleanup_previous_data_directory(body: DataDirCleanupIn, request: Request) -> dict:
    """迁移完成后清理旧目录备份，或隐藏提示保留备份。"""
    import sqlite3

    from app.services.data_dir_migration import DataDirMigrationError, cleanup_previous_data_dir
    from app.services.storage_bootstrap import StorageBootstrapError

    data_dir = _logical_data_dir(request)
    try:
        return cleanup_previous_data_dir(
            active_data_dir=data_dir,
            ticket=body.ticket,
            dismiss_only=(body.action == "dismiss"),
        )
    except (DataDirMigrationError, StorageBootstrapError, OSError, ValueError, sqlite3.Error) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
