"""工具目录 — 把因子 / 数据源 / 策略元数据统一序列化为 OpenAI tools 格式。

让 LLM 通过工具按需检索目录 (而非把全部因子塞进 system prompt 撑爆上下文);
run_backtest 复用现有 StrategyBacktestConfig + worker, 只读、受控窗口, 只回传
精简 stats 关键键 (不把 equity_curve / trades 塞给 LLM)。

设计边界:
  - 本模块只做「序列化 + 分发」, 不持有策略引擎 / 数据目录单例, 依赖由调用方注入。
  - run_backtest 是重任务 (子进程), 由 execute_tool 用 asyncio.to_thread 挪出事件循环。
  - Codex CLI 无 tools= 协议, 相关门控在 api 层入口 fail-closed, 不在本模块降级。
"""
from __future__ import annotations

import asyncio
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from app.market_time import cn_today

# 工具名常量 (与 build_tool_schemas 里 function.name 一一对应)
LIST_FACTORS = "list_factors"
LIST_STRATEGIES = "list_strategies"
LIST_DATA_CAPABILITIES = "list_data_capabilities"
RUN_BACKTEST = "run_backtest"

# run_backtest 回传给 LLM 的 stats 键白名单 (控制 token, 不塞曲线/成交明细)
_BACKTEST_STATS_KEYS: frozenset[str] = frozenset({
    "total_return",
    "annual_return",
    "benchmark_symbol",
    "benchmark_return",
    "excess_return",
    "alpha",
    "max_drawdown",
    "sharpe",
    "sortino",
    "calmar",
    "win_rate",
    "profit_factor",
    "n_trades",
    "avg_pnl",
})

# 回测默认窗口 (对齐 api/backtest.py 的 FACTOR_DEFAULT_DAYS, 受控窗口防超大区间)
_DEFAULT_BACKTEST_DAYS = 180


def _function_schema(name: str, description: str, parameters: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": parameters,
        },
    }


def build_tool_schemas() -> list[dict[str, Any]]:
    """组装 4 个工具的 OpenAI tools 格式 JSON Schema (纯静态, 无运行时状态)。"""
    return [
        _function_schema(
            LIST_FACTORS,
            "检索可用因子目录 (约 100 个)。返回因子 id、中文名、分组、公式说明、"
            "依赖列、适用资产与本地数据就绪情况。data_ready 为 false 时请先检查 data_hint。可按 asset_type "
            "(stock/etf) 过滤, stable_only=true 时只返回稳定因子。",
            {
                "type": "object",
                "properties": {
                    "asset_type": {
                        "type": "string",
                        "enum": ["stock", "etf"],
                        "description": "按适用资产过滤; 缺省返回全部",
                    },
                    "stable_only": {
                        "type": "boolean",
                        "description": "只返回稳定因子 (排除实验/废弃)",
                    },
                },
                "required": [],
            },
        ),
        _function_schema(
            LIST_STRATEGIES,
            "检索已加载的策略目录 (含 research_only 研究模板)。返回策略 id、名称、"
            "描述、标签、适用资产/周期、可调参数与执行后端, 用于参考已有策略或路由。",
            {
                "type": "object",
                "properties": {},
                "required": [],
            },
        ),
        _function_schema(
            LIST_DATA_CAPABILITIES,
            "检索可用的数据源能力目录 (日K/除权/实时/分钟/五档/财务/全量分钟等)。"
            "返回能力 id、中文名、说明、当前生效 source 与实际可用状态 usable，用于判断可用数据范围。",
            {
                "type": "object",
                "properties": {},
                "required": [],
            },
        ),
        _function_schema(
            RUN_BACKTEST,
            "对已保存到 data/strategies/ 的策略 (含 ai_ 草稿) 跑一次全量回测, "
            "返回同期上证收益、超额收益、年化 Alpha、夏普、回撤等指标。缺失值表示无法计算。只读操作。",
            {
                "type": "object",
                "properties": {
                    "strategy_id": {
                        "type": "string",
                        "description": "要回测的策略 id",
                    },
                    "params": {
                        "type": "object",
                        "description": "可选的参数覆盖 (键为参数 id, 值为数值/布尔)",
                    },
                    "start": {
                        "type": "string",
                        "description": "开始日期 YYYY-MM-DD; 缺省=最近 180 天",
                    },
                    "end": {
                        "type": "string",
                        "description": "结束日期 YYYY-MM-DD; 缺省=今天",
                    },
                    "asset_type": {
                        "type": "string",
                        "enum": ["stock", "etf"],
                        "description": "资产类型; 缺省按策略声明选择，多资产策略优先 stock",
                    },
                },
                "required": ["strategy_id"],
            },
        ),
    ]


def list_factors(
    asset_type: str | None = None, stable_only: bool = False, data_dir: str | Path | None = None,
) -> dict[str, Any]:
    """序列化因子目录: factors/registry.py 的 FactorSpec → 精简 dict 列表。"""
    from app.factors.registry import all_factors

    specs = all_factors(asset_type=asset_type, stable_only=stable_only)
    readiness = {}
    if data_dir is not None:
        from app.factors.readiness import factor_readiness

        readiness = factor_readiness(specs, Path(data_dir), asset_type)
    factors = [
        {
            "id": spec.id,
            "label": spec.label,
            "group": spec.group,
            "formula_text": spec.formula_text,
            "kind": spec.kind,
            "dependencies": sorted(spec.dependencies),
            "asset_types": sorted(spec.asset_types),
            "stability": spec.stability,
            "pit": spec.pit,
            **readiness.get(spec.id, {}),
        }
        for spec in specs
    ]
    return {"factors": factors}


def list_strategies(engine) -> dict[str, Any]:
    """序列化策略目录: StrategyEngine.list_strategies(include_research=True) 精简视图。"""
    strategies = []
    for meta in engine.list_strategies(include_research=True):
        strategies.append({
            "id": meta.get("id"),
            "name": meta.get("name", ""),
            "description": meta.get("description", ""),
            "tags": meta.get("tags", []),
            "asset_types": meta.get("asset_types", ["stock"]),
            "timeframes": meta.get("timeframes", ["1d"]),
            "execution_backend": meta.get("execution_backend"),
            "source": meta.get("source"),
            "params": [
                {
                    "id": p.get("id"),
                    "label": p.get("label", ""),
                    "type": p.get("type", ""),
                    "default": p.get("default"),
                }
                for p in meta.get("params", [])
            ],
        })
    return {"strategies": strategies}


def list_data_capabilities() -> dict[str, Any]:
    """返回能力目录及当前生效数据源的可用状态。"""
    from app.data_providers.capabilities import CAPABILITY_REGISTRY, resolve_capability_sources
    from app.tickflow import policy

    routing = {row["id"]: row for row in resolve_capability_sources(policy.base_tier_name())}

    capabilities = [
        {
            "id": cap["id"],
            "label": cap["label"],
            "desc": cap["desc"],
            "tf_tier": cap["tf_tier"],
            **routing.get(cap["id"], {}),
        }
        for cap in CAPABILITY_REGISTRY
    ]
    return {"capabilities": capabilities}


def resolve_strategy_target(strategy, *, asset_type: str | None = None,
                            timeframe: str | None = None) -> tuple[str, str]:
    """缺省参数遵循策略声明，多资产/周期策略优先保持 stock/1d。"""
    assets = strategy.meta.get("asset_types", ["stock"])
    periods = strategy.meta.get("timeframes", ["1d"])
    asset = asset_type or ("stock" if "stock" in assets else assets[0])
    period = timeframe or ("1d" if "1d" in periods else periods[0])
    if asset not in assets or period not in periods:
        raise ValueError(f"策略不支持资产/周期 {asset}/{period}，支持 {assets}/{periods}")
    return asset, period


def run_backtest(
    data_dir: str | Path,
    *,
    strategy_id: str,
    params: dict[str, Any] | None = None,
    start: str | None = None,
    end: str | None = None,
    asset_type: str = "stock",
    strategy=None,
    repo=None,
) -> dict[str, Any]:
    """回测工具桥: 复用 StrategyBacktestConfig + make_worker_task/run_worker_task。

    同步阻塞 (spawn 子进程), 由 execute_tool 用 asyncio.to_thread 调用。
    返回 {"strategy_id", "start", "end", "stats": 精简白名单键}。
    """
    from app.backtest.strategy import StrategyBacktestConfig, validate_minute_backtest_coverage
    from app.backtest.worker import make_worker_task, run_worker_task
    from app.services.heavy_job_limiter import shared_heavy_job_limiter

    # 缺省结束日用北京日期; 服务器本地 date.today() 会在 UTC/美西主机少取一天。
    end_date = date.fromisoformat(end) if end else cn_today()
    start_date = (
        date.fromisoformat(start) if start else end_date - timedelta(days=_DEFAULT_BACKTEST_DAYS)
    )
    if strategy is not None:
        validate_minute_backtest_coverage(strategy, repo, start_date, asset_type)

    cfg = StrategyBacktestConfig(
        strategy_id=strategy_id,
        symbols=None,
        start=start_date,
        end=end_date,
        params=params,
        asset_type=asset_type,
        # 其余成本/撮合口径走默认 (与 api/backtest.py 的 /strategy/run 默认一致)
    )
    # 与其它重回测端点一致: 走共享重任务限流 (容量 2), 防并发迭代/手动回测叠加挤爆内存
    with shared_heavy_job_limiter.slot("normal"):
        task = make_worker_task("backtest", Path(data_dir), cfg)
        result = run_worker_task(task)

    error = result.get("error")
    if error:
        raise ValueError(f"回测失败: {error}")
    stats = result.get("stats") or {}
    return {
        "strategy_id": strategy_id,
        "start": str(start_date),
        "end": str(end_date),
        "stats": {key: stats[key] for key in _BACKTEST_STATS_KEYS if key in stats},
    }


async def execute_tool(
    name: str,
    args: dict[str, Any],
    *,
    engine=None,
    repo=None,
    data_dir: str | Path | None = None,
) -> dict[str, Any]:
    """按 name 分发执行, 返回 {"ok": bool, "result": ... | "error": str}。

    engine / data_dir 由 api 层注入 (request.app.state); list_factors /
    list_data_capabilities 不需要二者, 传 None 亦可。
    """
    try:
        if name == LIST_FACTORS:
            result = await asyncio.to_thread(
                list_factors, data_dir=data_dir,
                asset_type=args.get("asset_type"),
                stable_only=bool(args.get("stable_only", False)),
            )
        elif name == LIST_STRATEGIES:
            if engine is None:
                return {"ok": False, "error": "策略引擎未注入"}
            result = list_strategies(engine)
        elif name == LIST_DATA_CAPABILITIES:
            result = list_data_capabilities()
        elif name == RUN_BACKTEST:
            if data_dir is None:
                return {"ok": False, "error": "数据目录未注入"}
            strategy_id = str(args.get("strategy_id") or "").strip()
            if not strategy_id:
                return {"ok": False, "error": "run_backtest 缺少 strategy_id"}
            if engine is not None and not engine.has(strategy_id):
                # 附带可用 id, 模型一次即可自行修正(先列再选), 不必再来回试探
                try:
                    available = ", ".join(
                        str(s.get("id")) for s in engine.list_strategies()[:12] if s.get("id")
                    )
                except Exception:  # 列举失败不影响错误本身
                    available = ""
                hint = f"; 可用策略: {available}" if available else "; 可先用 list_strategies 查询"
                return {"ok": False, "error": f"策略 {strategy_id} 不存在{hint}"}
            asset_type = args.get("asset_type") or "stock"
            strategy = None
            if engine is not None:
                strategy = engine.get(strategy_id)
                asset_type, _ = resolve_strategy_target(
                    strategy, asset_type=args.get("asset_type"),
                )
            result = await asyncio.to_thread(
                run_backtest,
                data_dir,
                strategy_id=strategy_id,
                params=args.get("params"),
                start=args.get("start"),
                end=args.get("end"),
                asset_type=asset_type,
                strategy=strategy,
                repo=repo,
            )
        else:
            return {"ok": False, "error": f"未知工具: {name}"}
        return {"ok": True, "result": result}
    except Exception as exc:  # noqa: BLE001 — 工具执行错误统一回填给 LLM, 不打断循环
        from app.services.diagnostics import sensitive_diagnostic

        message = str(exc) or type(exc).__name__
        if sensitive_diagnostic(message):
            message = "工具执行失败，已隐藏敏感详情"
        return {"ok": False, "error": message}
