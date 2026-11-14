"""本地数据源 (local_datasource DuckDB 只读服务 :3021) 内置插件。

v0.3.36 适配 (原 local/master 1b6a315f 的 data_providers/local_provider.py 旧 API):
- 注册方式从 registry._PROVIDERS + FallbackProvider 兜底链改为 app/plugins/ 内置
  插件 + 能力路由矩阵 (capabilities.build_capability_matrix / provider_has_dataset);
- get_realtime 从返回 DataFrame 改为插件契约的 list[dict] canonical record
  (补 timestamp 毫秒戳, session 置 None);
- 新增 get_financials (financial_sync 路由): :3021 /financial 的 report_date
  为报告期, 映射为 canonical period_end 合并键;
- 新增 availability() 启动自检 (:3021 /healthz 探活) 与 test_dataset (设置页试拉)。

数据口径 (local_datasource/DESIGN.md 与项目契约一致, 透传不转换):
- 日K OHLC 原始价, volume 手, amount 元;
- realtime change_pct/amplitude/turnover_rate 小数制, volume 手;
- 分钟 datetime 北京墙钟 naive。

失败语义:
- realtime 软失败返回 [] (不阻断轮询线程, 契约同 fuyao);
- 其余数据集请求失败抛 ProviderRequestError (调用方记录, 不转换成成功空数据);
- :3021 返回空数组且 error 以 "no data:" 开头视为合法空结果, 其余 error 视为
  请求失败 (:3021 铁律: 取不到 = 空数组 + error, 区分"无数据"与"库打不开")。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

import httpx
import polars as pl

from app.config import settings
from app.data_providers.base import ProviderRequestError
from app.data_providers.normalizer import normalize_adj_factors, normalize_daily

logger = logging.getLogger(__name__)

# 只声明真实提供的数据集; instruments 无 :3021 端点 → 不声明 (维表仍走 TickFlow)
_DATASETS = ("daily", "adj_factor", "minute", "realtime", "financial")

_TIMEOUT = 10.0  # realtime 可能触发 :3021 进程内 TDX 协议刷新, 旧版 3s 偏紧
_CHECK_TIMEOUT = 3.0
_TZ_CN = timezone(timedelta(hours=8))  # :3021 时间串均为北京墙钟


@dataclass
class _LocalConfig:
    """轻量 config shim, 让 custom loader 的 provider_has_dataset 能识别本 provider。"""

    name: str = "local"
    display_name: str = "本地数据源 (DuckDB :3021)"
    datasets: dict = field(default_factory=lambda: dict.fromkeys(_DATASETS))
    path: None = None
    builtin: bool = True


def base_url() -> str:
    return (str(settings.local_datasource_url) or "http://127.0.0.1:3021").rstrip("/")


def _http_get_json(url: str, timeout: float) -> dict:
    with httpx.Client(timeout=timeout) as client:
        resp = client.get(url)
        resp.raise_for_status()
        return resp.json()


def availability() -> tuple[bool, str]:
    """loader 启动自检: :3021 /healthz 探活; 服务未起时不注册 (fail-closed)。不抛异常。"""
    try:
        payload = _http_get_json(base_url() + "/healthz", _CHECK_TIMEOUT)
    except Exception as e:  # noqa: BLE001 — 自检不抛, 状态供设置页灰显提示
        return False, f"local_datasource 服务不可达 ({base_url()}): {e}"
    if payload.get("ok") is False:
        return False, f":3021 healthz 异常: {payload.get('error')}"
    return True, "ok"


def _window(start_time: datetime | None, end_time: datetime | None) -> dict:
    out: dict = {}
    if start_time:
        out["start_time"] = start_time.isoformat()
    if end_time:
        out["end_time"] = end_time.isoformat()
    return out


def _snap_ms(value) -> int | None:
    """"YYYY-MM-DD HH:MM:SS" 北京墙钟 → epoch 毫秒 (realtime final 定版边界用)。"""
    if not value:
        return None
    try:
        moment = datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S").replace(tzinfo=_TZ_CN)
    except ValueError:
        return None
    return int(moment.timestamp() * 1000)


def _is_legitimate_empty(error) -> bool:
    """:3021 合法空结果标记: "no data: ..." (窗口内无数据/停牌), 其余为请求失败。"""
    return bool(error) and str(error).startswith("no data:")


class LocalDatasourceProvider:
    """本地数据源插件: HTTP 调本机 :3021 (DuckDB 只读服务), 只读不缓存不写库。"""

    name = "local"
    builtin = True

    def __init__(self) -> None:
        self.config = _LocalConfig()
        self._client: httpx.Client | None = None

    def close(self) -> None:  # loader.load_all 重建注册表时会对每个 provider 调 close
        if self._client is not None:
            self._client.close()
            self._client = None

    def _get_client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(timeout=_TIMEOUT)
        return self._client

    def _post(self, path: str, payload: dict) -> list[dict]:
        """POST 并取 data 数组; 请求失败抛 ProviderRequestError (不静默转空)。"""
        try:
            resp = self._get_client().post(base_url() + path, json=payload)
            resp.raise_for_status()
            body = resp.json()
        except ProviderRequestError:
            raise
        except Exception as e:  # noqa: BLE001 — 统一转明确失败
            raise ProviderRequestError(f":3021 {path} 请求失败: {e}") from e
        rows = body.get("data") or []
        error = body.get("error")
        if rows:
            if error:
                logger.warning(":3021 %s 返回告警: %s", path, error)
            return rows
        if error and not _is_legitimate_empty(error):
            raise ProviderRequestError(f":3021 {path}: {error}")
        return []

    # ---- 日K / 因子 / 分钟 ----
    def get_daily(
        self, symbols: list[str], start_time: datetime | None, end_time: datetime | None,
        asset_type: str = "stock", on_chunk_done=None,  # noqa: ARG002 契约参数, :3021 单请求
    ) -> pl.DataFrame:
        if not symbols:
            return pl.DataFrame()
        rows = self._post("/daily", {"symbols": list(symbols), **_window(start_time, end_time)})
        return normalize_daily(rows, source=self.name)

    def get_adj_factors(
        self, symbols: list[str], start_time: datetime | None, end_time: datetime | None,
        asset_type: str = "stock", on_chunk_done=None,  # noqa: ARG002
    ) -> pl.DataFrame:
        if not symbols:
            return pl.DataFrame()
        rows = self._post("/adj_factor", {"symbols": list(symbols), **_window(start_time, end_time)})
        return normalize_adj_factors(rows, source=self.name)

    def get_minute(
        self, symbols: list[str], start_time: datetime | None, end_time: datetime | None,
        asset_type: str = "stock", freq: str = "1m", on_chunk_done=None,  # noqa: ARG002
    ) -> pl.DataFrame:
        if not symbols:
            return pl.DataFrame()
        if on_chunk_done:
            on_chunk_done(1, 1)  # :3021 单请求完成即回调 (cur, total)
        rows = self._post(
            "/minute",
            {"symbols": list(symbols), "period": freq, **_window(start_time, end_time)},
        )
        if not rows:
            return pl.DataFrame()
        df = pl.DataFrame(rows)
        if "datetime" in df.columns:
            df = df.with_columns(pl.col("datetime").str.to_datetime("%Y-%m-%d %H:%M:%S", strict=False))
        for col in ("open", "high", "low", "close", "volume", "amount"):
            if col in df.columns:
                df = df.with_columns(pl.col(col).cast(pl.Float64, strict=False))
        return df

    # ---- 实时快照 (软失败, 不阻断轮询线程) ----
    def get_realtime(self) -> list[dict]:
        try:
            resp = self._get_client().get(base_url() + "/realtime")
            resp.raise_for_status()
            body = resp.json()
        except Exception as e:  # noqa: BLE001 — 契约: 失败软返回 []
            logger.warning("本地数据源实时行情拉取失败: %s", e)
            return []
        error = body.get("error")
        if error:
            logger.warning(":3021 /realtime 返回告警: %s", error)
        out = []
        for row in body.get("data") or []:
            symbol = row.get("symbol")
            if not symbol:
                continue
            out.append({
                "symbol": symbol,
                "name": row.get("name"),
                "last_price": row.get("last_price"),
                "prev_close": row.get("prev_close"),
                "open": row.get("open"),
                "high": row.get("high"),
                "low": row.get("low"),
                "volume": row.get("volume"),  # 已是手
                "amount": row.get("amount"),
                "change_pct": row.get("change_pct"),  # 已是小数制
                "change_amount": row.get("change_amount"),
                "amplitude": row.get("amplitude"),
                "turnover_rate": row.get("turnover_rate"),
                "timestamp": _snap_ms(row.get("snap_time")),
                "session": None,
            })
        return out

    # ---- 财务 ----
    def get_financials(self, table: str, symbols: list[str], latest_only: bool = False) -> pl.DataFrame:
        if not symbols:
            return pl.DataFrame()
        rows = self._post(
            "/financial", {"table": table, "symbols": list(symbols), "latest": latest_only},
        )
        if not rows:
            return pl.DataFrame()
        df = pl.DataFrame(rows)
        # :3021 report_date = 报告期 → canonical period_end (财务多源合并键)
        if "report_date" in df.columns:
            df = df.rename({"report_date": "period_end"})
            df = df.with_columns(pl.col("period_end").str.to_date("%Y-%m-%d", strict=False))
        return df

    # ---- 设置页试拉 ----
    def test_dataset(self, dataset: str, symbols: list[str] | None = None) -> dict:
        now = datetime.now()
        head = lambda df: [  # noqa: E731 — date/datetime → ISO 保证 JSON 可序列化
            {k: (v.isoformat() if isinstance(v, (date, datetime)) else v) for k, v in row.items()}
            for row in df.head(5).to_dicts()
        ]
        try:
            if dataset == "daily":
                syms = [s for s in (symbols or [])][:3] or ["000001.SZ"]
                df = self.get_daily(syms, now - timedelta(days=30), now)
            elif dataset == "adj_factor":
                syms = [s for s in (symbols or [])][:3] or ["000001.SZ"]
                df = self.get_adj_factors(syms, now - timedelta(days=365), now)
            elif dataset == "minute":
                syms = [s for s in (symbols or [])][:3] or ["000001.SZ"]
                df = self.get_minute(syms, now - timedelta(days=5), now)
            elif dataset == "financial":
                syms = [s for s in (symbols or [])][:1] or ["600519.SH"]
                df = self.get_financials("metrics", syms, latest_only=True)
            elif dataset == "realtime":
                rows = self.get_realtime()[:5]
                return {
                    "provider": self.name, "dataset": dataset,
                    "rows": len(rows),
                    "columns": list(rows[0].keys()) if rows else [],
                    "preview": rows,
                }
            else:
                return {
                    "provider": self.name, "dataset": dataset, "rows": 0,
                    "error": f"本地数据源未接入 {dataset} 数据集(自动回退 TickFlow)",
                }
        except ProviderRequestError as e:
            return {"provider": self.name, "dataset": dataset, "rows": 0, "error": str(e)}
        return {
            "provider": self.name, "dataset": dataset,
            "rows": df.height, "columns": df.columns, "preview": head(df),
        }
