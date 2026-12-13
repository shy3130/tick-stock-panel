"""稳健参数优化器: 多段互不重叠验证窗上的稳健分排名。

设计: docs/robust-optimizer-plan.md 第三节。核心转变 — 排名对象从"样本内得分"
改为"折外稳健分": R(p) = 0.6×median(oos₁…K) + 0.4×worst(oos₁…K), 一组参数只有在
多个互不重叠的验证段上都表现好才有资格当冠军。

阶段一 (本模块): 全网格 × K 个验证窗, 每窗独立回测 (参数固定不变)。
阶段二 (Top-N 全窗 IS + 邻域细化, 见 P2): 预留结果字段。

复用 optimizer.py 的网格展开/目标求值/方向推导与矩阵准备路径; 复用 walkforward
的"共享窗口准备 → 各段 run"纪律。运行环境与旧优化器一致 (独立 worker 进程)。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import date

from tivelo_backtest.legacy.robust_optimizer import (  # noqa: F401
    _MIN_SEGMENT_DAYS,
    K_SEGMENTS_MAX,
    K_SEGMENTS_MIN,
    _norm,
    champion_convergence,
    neighborhood_plateau,
    robust_score,
    split_validation_windows,
)

from app.backtest import guards
from app.backtest.optimizer import (
    default_direction,
    expand_param_grid,
    objective_value,
)

logger = logging.getLogger(__name__)


@dataclass
class RobustOptimizeConfig:
    strategy_id: str
    symbols: list[str] | None
    start: date
    end: date
    param_grid: dict
    objective: str = "sortino"
    direction: str | None = None
    k_segments: int = 4
    min_trades_total: int = 30   # K 段合计交易数门槛 (<=0 关闭)
    stage2_top_n: int = 20       # 阶段二全窗 IS 细化名额 (<=0 关闭)
    max_workers: int = 4
    base_params: dict = field(default_factory=dict)
    overrides: dict | None = None
    backtest_kwargs: dict = field(default_factory=dict)
    matrix_cache_max_mb: int = 512


class RobustOptimizeService:
    """与 StrategyOptimizer 同构 (service + strategy_engine), 供 worker 构造。"""

    def __init__(self, service, strategy_engine) -> None:
        self.service = service
        self.strategy_engine = strategy_engine

    def robust_optimize(
        self,
        cfg: RobustOptimizeConfig,
        progress_cb=None,
        cancel_event: threading.Event | None = None,
    ) -> dict:
        from app.backtest.optimizer import _validate_backtest_kwargs
        from app.backtest.strategy import BacktestResultPolicy, StrategyBacktestConfig

        t0 = time.perf_counter()
        guards.validate_primary_objective(cfg.objective)
        direction = cfg.direction or default_direction(cfg.objective)
        _validate_backtest_kwargs(cfg.backtest_kwargs)
        if int(cfg.matrix_cache_max_mb) <= 0:
            raise ValueError("matrix_cache_max_mb 必须为正整数")

        s = self.strategy_engine.get(cfg.strategy_id)  # 可能抛 ValueError
        params_meta = s.meta.get("params", [])
        combos = expand_param_grid(params_meta, cfg.param_grid)
        if not combos:
            raise ValueError("参数网格为空或无有效组合")
        windows = split_validation_windows(cfg.start, cfg.end, cfg.k_segments)
        n_total = len(combos)

        trial_policy = BacktestResultPolicy.optimizer_trial(cfg.objective)

        # 共享矩阵准备 (与 walkforward 同一纪律): matrix_native 后端先造覆盖全区间的
        # 超集矩阵; 各验证段经 market_data_override 取只读时间视图, 不重复扫盘编矩阵。
        # prepare_matrix_optimization 要求全部 trial 同区间 —— 不能直接喂各段 config。
        prepared = None
        if getattr(s, "execution_backend", "polars_expr") == "matrix_native":
            prepare_started = time.perf_counter()
            full_span_configs = [
                StrategyBacktestConfig(
                    strategy_id=cfg.strategy_id,
                    symbols=cfg.symbols,
                    start=cfg.start,
                    end=cfg.end,
                    params={**cfg.base_params, **combos[0]},
                    overrides=cfg.overrides,
                    **cfg.backtest_kwargs,
                )
            ]
            prepared = self.service.prepare_matrix_optimization(
                full_span_configs,
                matrix_cache_max_bytes=int(cfg.matrix_cache_max_mb) * 1024 * 1024,
            )
            if progress_cb is not None:
                progress_cb({
                    "type": "robust_optimizer_prepare",
                    "done": 0,
                    "total": n_total,
                    "prepare_ms": round((time.perf_counter() - prepare_started) * 1000, 1),
                })

        # 段级只读视图只建 K 次 (视图与参数无关), 全组合复用 —— 逐段重建会付出
        # 组合数×K 次签名/上下文校验的固定开销 (126 组合×4 段实测约占总耗时一半)。
        # 单窗视图准备失败只让该段走通用路径 (慢而正确), 不中断整体。
        seg_views: list | None = None
        if prepared is not None:
            seg_views = []
            for ws, we in windows:
                seg_cfg = StrategyBacktestConfig(
                    strategy_id=cfg.strategy_id,
                    symbols=cfg.symbols,
                    start=ws,
                    end=we,
                    params={**cfg.base_params, **combos[0]},
                    overrides=cfg.overrides,
                    **cfg.backtest_kwargs,
                )
                try:
                    seg_views.append(self.service.prepare_matrix_optimization(
                        [seg_cfg],
                        matrix_cache_max_bytes=int(cfg.matrix_cache_max_mb) * 1024 * 1024,
                        market_data_override=prepared.market_data,
                    ))
                except Exception as e:  # noqa: BLE001 — 逐段记录失败，保留其他样本
                    logger.warning("稳健优化 段 %s~%s 视图准备失败, 该段走通用路径: %r", ws, we, e)
                    seg_views.append(None)

        rows: list[dict] = []
        best_score: float | None = None
        cancelled = False

        for idx, combo in enumerate(combos):
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break
            oos_values: list[float | None] = []
            seg_stats: list[dict] = []
            trades_total = 0
            error: str | None = None
            for wi, (ws, we) in enumerate(windows):
                bt_cfg = StrategyBacktestConfig(
                    strategy_id=cfg.strategy_id,
                    symbols=cfg.symbols,
                    start=ws,
                    end=we,
                    params={**cfg.base_params, **combo},
                    overrides=cfg.overrides,
                    **cfg.backtest_kwargs,
                )
                # 单段异常隔离: 一段失败不拖垮整组, 该组记 error 参与展示但不得冠军
                try:
                    kwargs = {"result_policy": trial_policy}
                    if seg_views is not None:
                        kwargs["prepared"] = seg_views[wi]
                    res = self.service.run(bt_cfg, cancel_event=cancel_event, **kwargs)
                except Exception as e:  # noqa: BLE001 — 逐段记录失败，保留其他样本
                    logger.warning("稳健优化 参数组 %s 段 %s~%s 回测异常: %r", combo, ws, we, e)
                    error = repr(e)
                    break
                if res.error:
                    error = res.error
                    break
                raw = res.stats.get(cfg.objective)
                oos_values.append(
                    None if raw is None else objective_value(res.stats, cfg.objective, direction)
                )
                trades_total += int(res.stats.get("n_trades") or 0)
                seg_stats.append({
                    "start": ws.isoformat(),
                    "end": we.isoformat(),
                    "objective_raw": raw,
                    "n_trades": res.stats.get("n_trades"),
                    "total_return": res.stats.get("total_return"),
                    "sharpe": res.stats.get("sharpe"),
                    "max_drawdown": res.stats.get("max_drawdown"),
                })

            if error is not None:
                rows.append({
                    "params": combo, "error": error,
                    "oos_values": oos_values, "segments": seg_stats,
                    "trades_total": trades_total, "disqualified": False,
                })
            else:
                sc = robust_score(oos_values)
                qualified = guards.trades_ok({"n_trades": trades_total}, cfg.min_trades_total)
                rows.append({
                    "params": combo,
                    "oos_values": oos_values,
                    "segments": seg_stats,
                    "trades_total": trades_total,
                    "disqualified": not qualified,
                    "disqualify_reason": None if qualified else (
                        f"K 段合计交易数 {trades_total} < {cfg.min_trades_total}"
                    ),
                    **sc,
                })
                if qualified and (best_score is None or sc["score"] > best_score):
                    best_score = sc["score"]

            if progress_cb is not None:
                progress_cb({
                    "type": "robust_optimizer_progress",
                    "done": idx + 1,
                    "total": n_total,
                    "best_score": best_score,
                })

        # 排序: 合格组按稳健分降序 → 未达标组 → 错误组 (透明垫底, 不静默剔除)
        def _tier(r: dict) -> int:
            if r.get("error"):
                return 2
            if r.get("disqualified"):
                return 1
            return 0

        def _score(r: dict) -> float:
            return float(r.get("score") or float("-inf"))

        ordered = (
            sorted([r for r in rows if _tier(r) == 0], key=_score, reverse=True)
            + sorted([r for r in rows if _tier(r) == 1], key=_score, reverse=True)
            + [r for r in rows if _tier(r) == 2]
        )
        for rank, r in enumerate(ordered, start=1):
            r["rank"] = rank

        # ---- 阶段二: Top-N 全窗 IS 细化 (仅诊断, 不改排名) ----
        # 全窗 = [S,E] 整段回测一次, 参数与阶段一完全相同 → IS 得分 vs 稳健分的差
        # 就是"样本内乐观偏差"。超集矩阵本就覆盖全窗, 直接复用 (零额外准备)。
        stage2_evaluated = 0
        top_rows: list[dict] = []
        if int(cfg.stage2_top_n) > 0 and not cancelled:
            top_rows = [
                r for r in ordered
                if not r.get("error") and not r.get("disqualified")
            ][: int(cfg.stage2_top_n)]
        for i, row in enumerate(top_rows):
            if cancel_event is not None and cancel_event.is_set():
                break
            full_cfg = StrategyBacktestConfig(
                strategy_id=cfg.strategy_id,
                symbols=cfg.symbols,
                start=cfg.start,
                end=cfg.end,
                params={**cfg.base_params, **row["params"]},
                overrides=cfg.overrides,
                **cfg.backtest_kwargs,
            )
            try:
                kwargs = {"result_policy": trial_policy}
                if prepared is not None:
                    kwargs["prepared"] = prepared
                res = self.service.run(full_cfg, cancel_event=cancel_event, **kwargs)
            except Exception as e:  # noqa: BLE001 — 逐段记录失败，保留其他样本
                logger.warning(
                    "稳健优化 阶段二 参数组 %s 全窗回测异常: %r", row["params"], e,
                )
                row["is_full"] = {"error": repr(e)}
            else:
                if res.error:
                    row["is_full"] = {"error": res.error}
                else:
                    raw = res.stats.get(cfg.objective)
                    is_norm = (
                        None if raw is None
                        else objective_value(res.stats, cfg.objective, direction)
                    )
                    row["is_full"] = {
                        "objective_raw": raw,
                        "score_norm": is_norm,
                        "n_trades": res.stats.get("n_trades"),
                        "total_return": res.stats.get("total_return"),
                    }
                    if is_norm is not None and row.get("score") is not None:
                        deg = is_norm - row["score"]
                        row["degradation"] = deg
                        row["degradation_pct"] = (
                            deg / abs(is_norm) if is_norm != 0 else None
                        )
            stage2_evaluated += 1
            if progress_cb is not None:
                progress_cb({
                    "type": "robust_optimizer_stage2",
                    "done": i + 1,
                    "total": len(top_rows),
                })

        # 矩阵生命周期到此结束 (段视图被全组合复用, 统一在此关闭)
        if seg_views is not None:
            for v in seg_views:
                if v is not None:
                    v.compute_cache.close()
        if prepared is not None:
            prepared.compute_cache.close()

        best_row = next((r for r in ordered if not r.get("error") and not r.get("disqualified")), None)
        convergence = champion_convergence(
            [r for r in ordered], cfg.k_segments, direction, cfg.objective,
        )
        # 高原判据: 冠军网格邻域的得分衰减 (阶段一数据, 零额外回测)
        plateau = neighborhood_plateau(ordered, best_row) if best_row is not None else None

        return {
            "objective": cfg.objective,
            "direction": direction,
            "k_segments": cfg.k_segments,
            "windows": [{"start": ws.isoformat(), "end": we.isoformat()} for ws, we in windows],
            "n_combinations": n_total,
            "n_completed": sum(1 for r in rows if not r.get("error")),
            "min_trades_total": cfg.min_trades_total,
            "best_params": best_row["params"] if best_row else None,
            "best_score": best_row["score"] if best_row else None,
            "best_row_detail": best_row,
            "convergence": convergence,
            "plateau": plateau,
            "stage2": {"top_n": int(cfg.stage2_top_n), "evaluated": stage2_evaluated},
            "cancelled": cancelled,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            "results": ordered,
        }
