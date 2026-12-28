"""定时与手动共用 ETF 回测数据同步。独立于股票收盘五档和日线管道。"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from datetime import date, timedelta
from threading import Lock

from pydantic import BaseModel, ConfigDict, model_validator
from tivelo_market_cn.etf_rules import is_etf_symbol

from app.data_providers import etf_books
from app.data_providers.rate_limits import chunked, sleep_between_batches
from app.market_time import cn_now, cn_today
from app.services import etf_depth, etf_distributions, trading_day, watchlist
from app.services.diagnostics import sensitive_diagnostic
from app.services.etf_access import Config as Config
from app.services.etf_access import EtfDataError, Task, config, current_routes, direct_sources
from app.services.etf_calendar import HISTORICAL_CLOSURES
from app.services.fs_utils import atomic_write_text

log = logging.getLogger(__name__)
_write = Lock()
_running = set()


class RequestSync(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task: Task
    start: date | None = None
    end: date | None = None

    @model_validator(mode="after")
    def valid(self):
        if self.task == "history" and not (
            self.start
            and self.end
            and date(1990, 1, 1) <= self.start <= self.end <= cn_today()
            and (self.end - self.start).days < 366
        ):
            raise EtfDataError("请指定不晚于今天、最多 366 天的历史区间")
        return self


def _state(root):
    return root / "etf_minute_sync"


def _save(root, filename, model):
    folder = _state(root)
    with _write:
        folder.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            folder / (filename + ".json"), json.dumps(model, ensure_ascii=False, default=str)
        )


def configure(root, cfg):
    routes = current_routes() if cfg.allow_network else None
    if cfg.allow_network and cfg.authorized_routes is not None and cfg.authorized_routes != routes:
        raise EtfDataError("ETF 数据源已更改，请刷新并重新核对接收方和授权")
    _save(root, "config", {**cfg.model_dump(), "authorized_routes": routes})


def record_rule_check(root, as_of: date | None):
    try:
        _save(root, "rules", {"at": cn_now().isoformat(timespec="seconds"), "as_of": as_of})
    except OSError:
        log.warning("ETF 规则核对状态保存失败")


def selected(cfg):
    if cfg.symbols:
        return cfg.symbols
    return sorted(
        {row["symbol"] for row in watchlist.list_symbols() if is_etf_symbol(row["symbol"])}
    )


def status(root):
    result = {}
    for task in ("live", "actions", "history"):
        path = _state(root) / (task + ".json")
        if path.is_file():
            report = json.loads(path.read_bytes())
            # 兼容旧版可能存有第三方原始报错的状态文件，仅读取时过滤。
            report["warnings"] = [_safe_warning(w) for w in report.get("warnings", [])]
            result[task] = report
    cfg = config(root)
    rule_path = _state(root) / "rules.json"
    rules = json.loads(rule_path.read_bytes()) if rule_path.is_file() else None
    with _write:
        running = [t for r, t in _running if r == root]
    return dict(
        config=cfg.model_dump(),
        direct_sources=direct_sources(),
        routes=current_routes(),
        rules=rules,
        results=result,
        running=running,
        slots=len(etf_depth.SLOTS),
    )


def trading_dates(start, end):
    closures = trading_day.announced_weekday_closures() | HISTORICAL_CLOSURES
    covered = {d.year for d in closures}
    unknown = set(range(start.year, end.year + 1)) - covered
    if unknown:
        raise EtfDataError(f"{min(unknown)} 年缺少 ETF 交易日历，请更新市场规则或调整日期")
    for i in range((end - start).days + 1):
        d = start + timedelta(days=i)
        if d.weekday() < 5 and d not in closures:
            yield d


def _live(root, cfg, symbols, report, emit):
    batch, rpm = 60, 30
    if cfg.live_source == "route":
        from app.data_providers.capabilities import capability_gate
        from app.data_providers.capability_set import Cap, capability_hint
        from app.data_providers.rate_limits import resolve_limit
        from app.tickflow.policy import detect_capabilities

        ok, _ = capability_gate("depth5")
        if not ok:
            raise EtfDataError(capability_hint(Cap.DEPTH5_BATCH))
        limit = resolve_limit(
            detect_capabilities(), Cap.DEPTH5_BATCH, default_batch=100, default_rpm=30
        )
        batch, rpm = limit.batch, limit.rpm
    groups = {}
    missing = set(symbols)
    batches = chunked(symbols, batch)
    for i, part in enumerate(batches):
        emit("etf_live", int(i * 100 / len(batches)), f"五档快照 {i + 1}/{len(batches)}")
        sleep_between_batches(i, rpm)
        _check_current(root, cfg, "live")
        try:
            rows = etf_books.live_books(cfg.live_source, part, cfg.authorized_routes["depth5"])
            now = cn_now()
            for row in rows:
                try:
                    valid, _ = etf_depth.normalize(
                        [row], symbols=part, day=now.date(), now=now, live=True
                    )
                    for day, entries in valid.items():
                        groups.setdefault(day, {}).update(entries)
                        missing.discard(row["symbol"])
                except (ValueError, TypeError) as exc:
                    _warn(report, safe_error(exc))
        except Exception as exc:  # noqa: BLE001 — 外部插件按批隔离
            _warn(report, safe_error(exc))
    if groups:
        latest = max(row["datetime"] for entries in groups.values() for row in entries.values())
        delay = (latest - etf_depth.local_time(cn_now())).total_seconds()
        if 0 < delay <= 30:
            time.sleep(delay)
        if latest > etf_depth.local_time(cn_now()):
            raise EtfDataError("行情时间领先本机，暂停发布快照")
        report["latest"] = latest.isoformat()
    report["added"] = etf_depth.publish(root, groups, cfg.live_source)
    report["received"] = len(symbols) - len(missing)
    report["missing"] = len(missing)
    if missing:
        _warn(report, f"{len(missing)} 只缺有效快照，示例 {', '.join(sorted(missing)[:4])}")


def _matches_change(row, day):
    stamp = row.get("ex_date") or row["record_date"]
    if stamp == day:
        return True
    # 停牌折算时行情因子可能记在复牌日，核对紧邻的下一个交易日。
    if not row.get("quantity_ratio") or stamp >= day:
        return False
    if stamp.year < 2005:
        return False
    return next(trading_dates(stamp + timedelta(days=1), day), None) == day


def _actions(root, cfg, symbols, report, emit):
    import polars as pl

    changes = {}
    factors = root / "adj_factor_etf" / "all.parquet"
    if factors.is_file():
        data = (
            pl.scan_parquet(factors, glob=False)
            .filter(pl.col("symbol").is_in(symbols), pl.col("ex_factor") != 1)
            .select("symbol", pl.col("trade_date").cast(pl.Date))
            .collect()
        )
        for code, day in data.iter_rows():
            if day and day <= cn_today():
                changes.setdefault(code, set()).add(day)
    report["empty_symbols"] = []
    for i, symbol in enumerate(symbols):
        emit(
            "etf_actions",
            int(i * 100 / len(symbols)),
            f"分红与折算 {symbol} · {i + 1}/{len(symbols)}",
        )
        sleep_between_batches(i, 100)
        _check_current(root, cfg, "actions")
        try:
            events, unknown = etf_distributions.sync_history(root, symbol, cn_today())
            report["events"] += events
            rows = etf_distributions.cached_history(root, symbol) or []
            if unknown:
                dates = "、".join(str(r["record_date"]) for r in rows if r.get("unconfirmed"))
                _warn(report, f"{symbol} 有 {unknown} 笔场内日期或折算规则待核实（{dates}）")
            if not events:
                report["empty_symbols"].append(symbol)
            if any(row.get("notice_only") for row in rows):
                report["warnings"].append(f"{symbol} 数据源缺少折算，已用基金公告补齐")
            if any(row.get("cache_only") for row in rows):
                _warn(report, f"{symbol} 数据源缺少历史记录，已沿用本地缓存并合入新增事件")
            for d in sorted(changes.get(symbol, ())):
                if not any(_matches_change(row, d) for row in rows):
                    _warn(report, f"{symbol} {d} 有复权变化，未找到相应的分红或折算公告")
            report["received"] += 1
        except Exception as exc:  # noqa: BLE001 — 一个代码失败不影响其余代码
            message = safe_error(exc)
            _warn(report, message if message.startswith(symbol) else f"{symbol} {message}")
    report["missing"] = len(symbols) - report["received"]


def _safe_warning(text):
    if not isinstance(text, str) or sensitive_diagnostic(text):
        return "数据源返回异常，已隐藏可能含有凭证或地址的内容"
    return text


def safe_error(exc):
    # 第三方 ValueError 也可能携带密钥，只允许返回应用自己构造的提示。
    if isinstance(exc, EtfDataError):
        return _safe_warning(str(exc))[:180]
    return "ETF 数据处理失败，请检查数据源及文件格式"


def _check_current(root, cfg, task):
    if config(root) != cfg:
        raise EtfDataError("同步设置已更改，已停止后续请求")
    cfg.require_access(task)


def _warn(report, text):
    report["errors"] += 1
    if report["task"] == "actions" or len(report["warnings"]) < 5:
        report["warnings"].append(text)


def _history(root, cfg, symbols, request, report, emit):
    import polars as pl

    source = cfg.history_source
    fetch = None
    days = list(trading_dates(request.start, request.end))
    if not days:
        raise EtfDataError("指定范围没有交易日")
    report.update(start=str(request.start), end=str(request.end), days=len(days), missing_slots=0)
    total = len(days) * len(symbols)
    calls = 0
    consecutive_errors = 0
    gaps = []
    for i, day in enumerate(days):
        before = etf_depth.coverage(root, day, symbols)
        pending = [s for s in symbols if before[s] < len(etf_depth.SLOTS)]
        entries = {}
        emit("etf_history", int(100 * i / len(days)), f"{day} 核对五档覆盖")
        if pending and source == "archive":
            try:
                folder = root / "etf_depth5_inbox"
                path = folder / f"{day}.parquet"
                if path.is_file():
                    df = pl.read_parquet(path)
                elif path.with_suffix(".csv").is_file():
                    df = pl.read_csv(path.with_suffix(".csv"))
                else:
                    raise EtfDataError("缺少当日五档归档文件")
                rows = df.filter(pl.col("symbol").is_in(pending)).iter_rows(named=True)
                groups, _ = etf_depth.normalize(rows, symbols=pending, day=day, now=cn_now())
                entries = groups.get(day, {})
            except Exception as exc:  # noqa: BLE001
                _warn(report, f"{day} {safe_error(exc)}")
        elif pending:
            if fetch is None:
                _check_current(root, cfg, "history")
                fetch = etf_books.history_source(source, cfg.authorized_routes["depth5"])
            for j, symbol in enumerate(pending):
                emit(
                    "etf_history",
                    int(100 * (i * len(symbols) + j) / total),
                    f"补齐 {day} · {symbol}",
                )
                sleep_between_batches(calls, 24)
                _check_current(root, cfg, "history")
                calls += 1
                try:
                    rows = fetch(symbol, day)
                    groups, _ = etf_depth.normalize(rows, symbols=[symbol], day=day, now=cn_now())
                    entries.update(groups.get(day, {}))
                    consecutive_errors = 0
                except Exception as exc:  # noqa: BLE001 — 隔离插件错误并限制重试
                    _warn(report, f"{day} {symbol} {safe_error(exc)}")
                    consecutive_errors += 1
                    if consecutive_errors >= 5:
                        if entries:
                            report["added"] += etf_depth.publish(root, {day: entries}, source)
                        raise EtfDataError(
                            "历史源连续失败 5 次，已保存有效快照，请检查权限或网络后再试"
                        ) from None
        if entries:
            report["added"] += etf_depth.publish(root, {day: entries}, source)
        after = etf_depth.coverage(root, day, symbols) if entries else before
        report["received"] += sum(count > 0 for count in after.values())
        report["missing_slots"] += sum(len(etf_depth.SLOTS) - n for n in after.values())
        report["missing"] += sum(count == 0 for count in after.values())
        for symbol, n in after.items():
            if len(gaps) >= 3:
                break
            if n < len(etf_depth.SLOTS):
                gaps.append(f"{day} {symbol} 缺 {len(etf_depth.SLOTS) - n} 个时点")
    if gaps and report["received"] and len(report["warnings"]) < 5:
        report["warnings"].append("缺口示例：" + "，".join(gaps))


def _scope(symbols):
    return hashlib.sha256(",".join(symbols).encode()).hexdigest()


def sync(root, request, emit=lambda *_: None):
    cfg = config(root)
    task = request.task
    cfg.require_access(task)
    symbols = selected(cfg)
    if not symbols:
        raise EtfDataError("请指定 ETF 代码或添加自选 ETF")
    report = dict(
        task=task,
        symbols=len(symbols),
        scope=_scope(symbols),
        received=0,
        missing=0,
        events=0,
        added=0,
        errors=0,
        warnings=[],
        source=cfg.source(task),
    )
    with _write:
        if (root, task) in _running:
            raise EtfDataError("同一 ETF 同步任务正在执行")
        _running.add((root, task))
    try:
        if task == "live":
            _live(root, cfg, symbols, report, emit)
        elif task == "actions":
            _actions(root, cfg, symbols, report, emit)
        else:
            _history(root, cfg, symbols, request, report, emit)
        if not report["received"]:
            raise EtfDataError(next(iter(report["warnings"]), "没有获取到指定范围内的有效记录"))
        report["ok"] = (
            not report["errors"] and not report["missing"] and not report.get("missing_slots")
        )
        emit(
            "done", 100, f"ETF 同步完成，{report['received']} 项有数据，缺失 {report['missing']} 项"
        )
    except Exception as exc:
        report["ok"] = False
        if not report["warnings"]:
            _warn(report, safe_error(exc))
        raise
    finally:
        report["at"] = cn_now().isoformat(timespec="seconds")
        try:
            if "ok" in report:
                _save(root, task, report)
        finally:
            with _write:
                _running.discard((root, task))
    return report


def scheduled_live(repo):
    root = repo.store.data_dir
    cfg = config(root)
    if not cfg.live or not cfg.allow_network or not selected(cfg):
        return
    now = cn_now()
    if (
        not etf_depth.in_session(now)
        or now.weekday() >= 5
        or now.date() in trading_day.announced_weekday_closures()
        or trading_day.cached_verdict(now) is False
    ):
        return
    try:
        sync(root, RequestSync(task="live"))
    except ValueError as exc:
        log.warning("ETF 盘中采集未完成 %s", safe_error(exc))


def scheduled_daily(repo):
    root = repo.store.data_dir
    cfg = config(root)
    if not (cfg.actions or cfg.auto_days):
        return
    symbols = selected(cfg)
    if not symbols:
        return
    today = cn_today()
    saved = status(root)["results"]
    for task, enabled in (("actions", cfg.actions), ("history", cfg.auto_days)):
        last = saved.get(task, {})
        if not enabled or (cfg.source(task) != "archive" and not cfg.allow_network):
            continue
        try:
            if task == "actions":
                request = RequestSync(task="actions")
            else:
                end = today if cn_now().hour >= 16 else today - timedelta(days=1)
                dates = list(trading_dates(end - timedelta(days=90), end))[-cfg.auto_days :]
                request = RequestSync(task="history", start=dates[0], end=dates[-1])
            # 同日手动补过部分日期，或自选范围刚更新，仍需执行盘后任务。
            if (
                last.get("ok")
                and last.get("source") == cfg.source(task)
                and last.get("scope") == _scope(symbols)
                and last["at"][:10] == str(today)
                and last["at"][11:16] >= "16:10"
                and (
                    task == "actions"
                    or (
                        last.get("start") == str(request.start)
                        and last.get("end") == str(request.end)
                    )
                )
            ):
                continue
            sync(root, request)
        except Exception as exc:  # noqa: BLE001
            log.warning("ETF %s 自动同步未完成 %s", task, safe_error(exc))
