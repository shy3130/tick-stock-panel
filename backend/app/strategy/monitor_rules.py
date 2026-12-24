"""监控规则 — 统一的 MonitorRule 模型,覆盖策略/个股信号/个股价格/市场异动四类。

职责:
  - 从 data/user_data/monitor_rules/*.json 加载规则定义
  - 校验规则字段合法性
  - 提供 CRUD (load_all / save_one / delete_one)

不知道: 行情评估引擎、API、告警落盘。纯函数 + 文件存储。

设计 (镜像 custom_signals.py 的写法):
  - 一对象一文件 + glob 全扫 + 全量重写
  - 字段白名单复用 custom_signals.ALLOWED_FIELDS (阈值条件) + 信号列清单 (布尔条件)
  - id 正则与 custom_signals 一致,保证可纳入同一索引体系
"""
from __future__ import annotations

import math
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from app.definitions import JsonDefinitionStore
from app.strategy.custom_signals import ALLOWED_FIELDS
from app.strategy.intraday_signals import uses_intraday_signals

# ── 常量 ────────────────────────────────────────────────
ID_RE = re.compile(r"^[a-z0-9_]{1,40}$")
RULE_TYPES = {"strategy", "signal", "price", "market", "ladder", "sector", "abnormal", "volume_delta", "date"}
SCOPES = {"symbols", "all", "sector", "watchlist_group"}
LOGICS = {"and", "or"}
DIRECTIONS = {"entry", "exit", "both"}
STRATEGY_NOTIFY_EVENTS = {"buy_signal", "sell_signal", "pool_entry", "pool_exit"}
SEVERITIES = {"info", "warn", "critical"}
OPS = {">", ">=", "<", "<=", "==", "!="}
# ladder 规则: 封单监控的指标 (量=手, 额=元)
LADDER_METRICS = {"sealed_vol", "sealed_amount"}
# ladder 规则: 方向 (up=涨停炸板预警, down=跌停翘板预警)
LADDER_DIRECTIONS = {"up", "down"}
SECTOR_KINDS = {"index", "concept", "industry"}
SECTOR_TRIGGERS = {"change_pct", "momentum"}
SECTOR_WINDOWS = {1, 3, 5, 10, 15}
# abnormal 规则 (异动边缘): 接近度方向 / 关注窗口
ABNORMAL_DIRECTIONS = {"up", "down", "both"}
ABNORMAL_WINDOWS = {"any", "3d", "10d", "30d"}
# volume_delta 规则 (轮询放量): 阈值口径 (手数 / 成交额)
VD_METRICS = {"volume", "amount"}
# 监控规则条件专属字段: 仅监控行情评估期注入的运行时列 (公共白名单
# ALLOWED_FIELDS 同时服务日线信号/叠加条件/策略筛选, 那些路径没有该列,
# 引用会校验通过但运行期缺列 → 不进公共白名单, 只在这里放行)。
MONITOR_ONLY_FIELDS = frozenset({
    "vwap_dev",  # 价均偏离: 现价(raw_close)/当日累计VWAP - 1, 仅股票实时快照注入
})

# volume_delta 基础过滤默认值 (与策略 DEFAULT_BASIC_FILTER 核心子集对齐:
# 价格 3-300 元, 总市值 >=10 亿, 当日成交额 >=2000 万, 剔除 ST)
VD_BASIC_FILTER_DEFAULTS: dict = {
    "price_min": 3,
    "price_max": 300,
    "market_cap_min": 10e8,
    "float_cap_min": None,
    "float_cap_max": None,
    "amount_min": 0.2e8,
    "exclude_st": True,
}

# 布尔信号列前缀 (op=truth 时 field 取这些)
_SIGNAL_PREFIXES = ("signal_", "csg_")


# ── 持久化 (镜像 custom_signals.py) ─────────────────────
# ── 持久化 (统一契约 Store, 收口见 app/definitions.py) ────
# _RULE_STORE 在 normalize 定义之后构造 (见下), 此处函数体按调用期解析。


def load_all(data_dir: Path) -> list[dict]:
    """读取全部监控规则。损坏的文件被跳过。"""
    return _RULE_STORE.load_all(data_dir)


def load_one(data_dir: Path, rule_id: str) -> dict | None:
    return _RULE_STORE.load_one(data_dir, rule_id)


def save_one(data_dir: Path, rule: dict) -> None:
    _RULE_STORE.save_one(data_dir, rule)


def delete_one(data_dir: Path, rule_id: str) -> bool:
    return _RULE_STORE.delete_one(data_dir, rule_id)


# ── 校验 ────────────────────────────────────────────────
def _is_signal_field(field: str) -> bool:
    """判断 field 是否为布尔信号列 (signal_ / csg_ 前缀)。"""
    return any(field.startswith(p) for p in _SIGNAL_PREFIXES)


def date_rule_in_window(remind_date: str, lead_days: int, today: str) -> bool:
    """提醒窗口 [remind_date - lead_days, remind_date] 是否包含 today (均 YYYY-MM-DD)。

    只判自然日历窗口; 是否在交易时段由调用方决定。到期落在休市/节假日不会顺延,
    需 lead_days 覆盖 (交易日历口径待 issue 定夺)。非法输入一律返回 False (fail-safe)。
    """
    try:
        remind = date.fromisoformat(remind_date)
        today_d = date.fromisoformat(today)
        lead = max(0, int(lead_days or 0))
    except (ValueError, TypeError):
        return False
    start = remind - timedelta(days=lead)
    return start <= today_d <= remind


def validate(rule: dict) -> None:
    """校验一条监控规则,非法则抛 ValueError (含中文信息)。"""
    rid = rule.get("id", "")
    if not isinstance(rid, str) or not ID_RE.match(rid):
        raise ValueError(f"规则 id 非法 (仅小写字母数字下划线, 1-40字符): {rid!r}")
    if not isinstance(rule.get("name"), str) or not rule["name"].strip():
        raise ValueError("规则 name 不能为空")
    if rule.get("type") not in RULE_TYPES:
        raise ValueError(f"type 必须是 {RULE_TYPES} 之一")

    # 指数规则: 仅 signal/price + symbols 作用域 + 不含分时信号
    # (指数无涨跌停/策略/封单语义; 无本地分钟K, 分时信号会静默不触发)
    if rule.get("asset_type") == "index":
        if rule.get("type") not in ("signal", "price"):
            raise ValueError("指数监控仅支持 signal/price 类型 (无涨跌停/策略/封单语义)")
        if rule.get("scope") != "symbols":
            raise ValueError("指数监控仅支持指定标的 (scope=symbols)")
        if uses_intraday_signals(rule):
            raise ValueError("指数无本地分钟K数据, 不支持分时信号条件")

    # 策略类型: 需要 strategy_id + direction,conditions 可空
    if rule.get("type") == "strategy":
        if not rule.get("strategy_id"):
            raise ValueError("策略类型规则必须指定 strategy_id")
        if rule.get("direction", "entry") not in DIRECTIONS:
            raise ValueError(f"direction 必须是 {DIRECTIONS} 之一")
        notify_events = rule.get("notify_events")
        if not isinstance(notify_events, list) or not notify_events:
            raise ValueError("策略类型规则至少选择一个通知事件")
        invalid_events = set(notify_events) - STRATEGY_NOTIFY_EVENTS
        if invalid_events:
            raise ValueError(f"notify_events 包含非法事件: {sorted(invalid_events)}")
        score_min = rule.get("score_min")
        score_max = rule.get("score_max")
        for label, value in (("评分下限", score_min), ("评分上限", score_max)):
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"{label}必须是 0 到 100 之间的数字")
            if value < 0 or value > 100:
                raise ValueError(f"{label}必须是 0 到 100 之间的数字")
        if score_min is not None and score_max is not None and score_min > score_max:
            raise ValueError("评分下限不能大于评分上限")
    elif rule.get("type") == "ladder":
        # 连板梯队封单监控: 需 metric + threshold + direction(up/down), 不用 conditions
        if rule.get("metric", "sealed_vol") not in LADDER_METRICS:
            raise ValueError(f"metric 必须是 {LADDER_METRICS} 之一")
        if rule.get("direction", "up") not in LADDER_DIRECTIONS:
            raise ValueError(f"direction 必须是 {LADDER_DIRECTIONS} 之一 (up=涨停炸板, down=跌停翘板)")
        thr = rule.get("threshold")
        if not isinstance(thr, (int, float)) or thr < 0:
            raise ValueError("threshold 必须是非负数字 (封单 ≤ 此值时报警)")
    elif rule.get("type") == "sector":
        kind = rule.get("sector_kind")
        if kind not in SECTOR_KINDS:
            raise ValueError(f"sector_kind 必须是 {SECTOR_KINDS} 之一")
        targets = rule.get("sector_targets")
        if not isinstance(targets, list) or not targets:
            raise ValueError("板块监控至少选择一个监控对象")
        if len(targets) > 20:
            raise ValueError("板块监控对象最多 20 个")
        for target in targets:
            if not isinstance(target, dict) or not target.get("key") or not target.get("name"):
                raise ValueError("板块监控对象格式错误")
            if target.get("kind") != kind:
                raise ValueError("板块监控对象类型必须一致")
        if rule.get("sector_trigger") not in SECTOR_TRIGGERS:
            raise ValueError(f"sector_trigger 必须是 {SECTOR_TRIGGERS} 之一")
        if rule.get("direction") not in LADDER_DIRECTIONS:
            raise ValueError("板块监控 direction 必须是 up 或 down")
        threshold_pct = rule.get("threshold_pct")
        if not isinstance(threshold_pct, (int, float)) or not 0 < threshold_pct <= 20:
            raise ValueError("板块监控阈值必须大于 0 且不超过 20%")
        if rule.get("sector_trigger") == "momentum" and rule.get("window_minutes") not in SECTOR_WINDOWS:
            raise ValueError(f"板块异动窗口必须是 {sorted(SECTOR_WINDOWS)} 分钟之一")
    elif rule.get("type") == "abnormal":
        # 异动边缘监控: threshold_pct = 接近度阈值% (|偏离值|/规则阈值), 不用 conditions
        if rule.get("asset_type", "stock") != "stock":
            raise ValueError("异动监控仅支持个股 (偏离值仅对个股计算)")
        if rule.get("direction", "both") not in ABNORMAL_DIRECTIONS:
            raise ValueError(f"异动监控 direction 必须是 {ABNORMAL_DIRECTIONS} 之一")
        if rule.get("abnormal_window", "any") not in ABNORMAL_WINDOWS:
            raise ValueError(f"异动监控窗口必须是 {sorted(ABNORMAL_WINDOWS)} 之一")
        threshold_pct = rule.get("threshold_pct")
        if not isinstance(threshold_pct, (int, float)) or not 1 <= threshold_pct <= 150:
            raise ValueError("异动接近度阈值必须是 1 到 150 之间的百分比数字")
    elif rule.get("type") == "volume_delta":
        # 轮询放量监控: 相邻两次全市场快照的成交量/成交额差值, 不用 conditions
        if rule.get("asset_type", "stock") != "stock":
            raise ValueError("轮询放量监控仅支持个股 (依赖全市场股票快照)")
        if rule.get("scope", "all") == "sector":
            raise ValueError("轮询放量监控不支持板块作用域")
        if rule.get("metric", "volume") not in VD_METRICS:
            raise ValueError(f"metric 必须是 {VD_METRICS} 之一 (volume=手数, amount=金额)")
        if rule.get("metric", "volume") == "amount":
            thr = rule.get("threshold_amount")
            if isinstance(thr, bool) or not isinstance(thr, (int, float)) or not math.isfinite(thr) or thr < 1:
                raise ValueError("threshold_amount 必须是 >=1 的数字 (单轮成交额增量, 单位元)")
        else:
            thr = rule.get("threshold_volume")
            if isinstance(thr, bool) or not isinstance(thr, (int, float)) or not math.isfinite(thr) or thr < 1:
                raise ValueError("threshold_volume 必须是 >=1 的数字 (单轮成交量增量, 单位手)")
        bf = rule.get("basic_filter")
        if bf is not None:
            if not isinstance(bf, dict):
                raise ValueError("basic_filter 必须是对象")
            for key, value in bf.items():
                if key == "exclude_st":
                    if not isinstance(value, bool):
                        raise ValueError("basic_filter.exclude_st 必须是布尔值")
                elif key in ("price_min", "price_max", "market_cap_min", "float_cap_min",
                             "float_cap_max", "amount_min"):
                    if value is not None and (
                        isinstance(value, bool) or not isinstance(value, (int, float))
                        or not math.isfinite(value) or value <= 0
                    ):
                        raise ValueError(f"basic_filter.{key} 必须是正数字或 null")
                else:
                    raise ValueError(f"basic_filter 不支持字段: {key}")
    elif rule.get("type") == "date":
        # 日期提醒: 纯日历, 锚定标的 (scope=symbols) 避免无对象的空提醒
        remind = rule.get("remind_date")
        if not isinstance(remind, str) or not remind.strip():
            raise ValueError("日期提醒规则必须指定 remind_date")
        try:
            date.fromisoformat(remind.strip())
        except ValueError:
            raise ValueError(f"remind_date 必须是 YYYY-MM-DD 日期: {remind!r}") from None
        lead = rule.get("lead_days", 0)
        if isinstance(lead, bool) or not isinstance(lead, int) or lead < 0:
            raise ValueError("lead_days 必须是非负整数 (提前提醒天数)")
        if rule.get("conditions"):
            raise ValueError("日期提醒规则不支持行情 conditions")
    else:
        # 信号/价格/市场类型: 需要 conditions
        conds = rule.get("conditions")
        if not isinstance(conds, list) or len(conds) == 0:
            raise ValueError("conditions 不能为空")
        if len(conds) > 8:
            raise ValueError("conditions 最多 8 条")
        if rule.get("logic", "and") not in LOGICS:
            raise ValueError(f"logic 必须是 {LOGICS} 之一")
        for i, c in enumerate(conds):
            if not isinstance(c, dict):
                raise ValueError(f"第 {i+1} 个条件格式错误")
            field = c.get("field", "")
            op = c.get("op", "")
            if op == "truth":
                # 布尔信号: field 必须是 signal_/csg_ 前缀
                if not _is_signal_field(field):
                    raise ValueError(f"第 {i+1} 个条件: op=truth 时 field 必须是信号列 (signal_/csg_ 前缀): {field!r}")
            elif op in OPS:
                # 阈值比较: field 必须在白名单 (公共列 ∪ 监控专属运行时列), 需要 value
                if field not in ALLOWED_FIELDS and field not in MONITOR_ONLY_FIELDS:
                    raise ValueError(f"第 {i+1} 个条件: 阈值字段 {field!r} 不在白名单")
                if not isinstance(c.get("value"), (int, float)):
                    raise ValueError(f"第 {i+1} 个条件: value 必须是数字")
                if field == "vwap_dev" and rule.get("asset_type", "stock") != "stock":
                    raise ValueError("价均偏离(vwap_dev) 仅支持个股 (由股票实时快照注入, ETF/指数无该列)")
            else:
                raise ValueError(f"第 {i+1} 个条件: op {op!r} 非法 (应为 truth 或 {OPS})")
        # 边沿触发: 条件从不满足→满足的跳变时告警一次 (回落再进入才再发),
        # 替代 cooldown 轮询复读。仅条件类规则支持。
        if not isinstance(rule.get("edge_trigger", False), bool):
            raise ValueError("edge_trigger 必须是布尔值")

    # scope 校验
    if rule.get("scope", "symbols") not in SCOPES:
        raise ValueError(f"scope 必须是 {SCOPES} 之一")
    if rule.get("scope") == "symbols":
        syms = rule.get("symbols")
        if not isinstance(syms, list) or len(syms) == 0:
            raise ValueError("scope=symbols 时 symbols 不能为空")
    if rule.get("scope") == "watchlist_group":
        # 动态绑定自选分组: 评估时实时解析成员 (分组后续增删自动生效)。
        # 分组存在性由 API 层在保存时校验 (strategy 层不依赖 services)。
        gid = rule.get("group_id")
        if not isinstance(gid, str) or not gid.strip():
            raise ValueError("scope=watchlist_group 时必须选择自选分组")
        if rule.get("asset_type", "stock") != "stock":
            raise ValueError("自选分组作用域仅支持个股")
    if uses_intraday_signals(rule) and rule.get("scope") != "symbols":
        raise ValueError("分时穿越信号仅支持指定标的")
    # sector 作用域的板块 JOIN 尚未实现: _apply_scope 目前会退化为「全市场」,
    # 一条本意针对某板块的规则会对全市场每只命中都触发(告警风暴)。在板块 JOIN
    # 落地前, 拒绝创建 sector 规则(fail-closed), 避免用户建出会刷屏的规则。
    if rule.get("scope") == "sector":
        raise ValueError("scope=sector 暂未支持(板块 JOIN 未实现),请改用 scope=symbols 指定标的或 scope=all")

    # 其余枚举
    if rule.get("severity", "info") not in SEVERITIES:
        raise ValueError(f"severity 必须是 {SEVERITIES} 之一")
    cd = rule.get("cooldown_seconds", 3600)
    if not isinstance(cd, int) or cd < 0:
        raise ValueError("cooldown_seconds 必须是非负整数")


def normalize(rule: dict) -> dict:
    """补全默认字段,返回规范化后的规则 (不校验)。"""
    r = dict(rule)
    r.setdefault("enabled", True)
    r.setdefault("asset_type", "stock")
    # 边沿触发仅条件类规则 (signal/price/market) 有意义, 其余类型一律落回 False
    if r.get("type") not in ("signal", "price", "market"):
        r["edge_trigger"] = False
    else:
        r.setdefault("edge_trigger", False)
    # sector/abnormal 默认全市场 (sector 随后强制 all; abnormal 支持指定标的)
    r.setdefault("scope", "all" if r.get("type") in {"sector", "abnormal", "volume_delta"} else "symbols")
    r.setdefault("symbols", [])
    r.setdefault("group_id", None)
    # watchlist_group 作用域: 成员动态来自分组, symbols 不参与; 其他作用域清掉残留 group_id
    if r.get("scope") == "watchlist_group":
        r["symbols"] = []
    else:
        r["group_id"] = None
    r.setdefault("sector", None)
    r.setdefault("sector_kind", None)
    r.setdefault("sector_targets", [])
    r.setdefault("sector_trigger", "change_pct")
    r.setdefault("threshold_pct", 70.0 if r.get("type") == "abnormal" else 1.0)
    r.setdefault("window_minutes", 5)
    r.setdefault("strategy_id", None)
    # direction 默认值: ladder/sector 用 "up", abnormal 用 "both", 其余用 "entry"
    r.setdefault(
        "direction",
        "up" if r.get("type") in {"ladder", "sector"} else "both" if r.get("type") == "abnormal" else "entry",
    )
    if r.get("type") == "strategy":
        r.setdefault("score_min", None)
        r.setdefault("score_max", None)
        if r.get("notify_events") is None:
            # 兼容统一监控上线后的旧规则: 当时实际行为是同时通知进入和移出。
            r["notify_events"] = ["pool_entry", "pool_exit"]
        else:
            r["notify_events"] = list(dict.fromkeys(r["notify_events"]))
    else:
        r.pop("notify_events", None)
        r.pop("score_min", None)
        r.pop("score_max", None)
    r.setdefault("conditions", [])
    # ladder 专属默认字段
    r.setdefault("metric", "sealed_vol")
    r.setdefault("threshold", 0)
    # volume_delta 专属默认字段 (轮询放量): 冷却期默认 300s 而非 3600s --
    # 持续放量会连续多轮达标, 1 小时只提醒一次太迟钝。
    if r.get("type") == "volume_delta":
        if r.get("cooldown_seconds") is None:
            r["cooldown_seconds"] = 300
        r["metric"] = r["metric"] if r.get("metric") in VD_METRICS else "volume"
        r.setdefault("threshold_volume", 9000)
        r.setdefault("threshold_amount", 1e6)
        r["basic_filter"] = {**VD_BASIC_FILTER_DEFAULTS, **(r.get("basic_filter") or {})}
    if r.get("type") == "sector":
        r["scope"] = "all"
        r["symbols"] = []
        r["group_id"] = None
    # date 专属默认字段 (日期提醒): 纯日历窗口, 无行情条件, 每天至多一次
    if r.get("type") == "date":
        r["conditions"] = []
        r.setdefault("remind_date", None)
        r["lead_days"] = int(r.get("lead_days") or 0)
        r["cooldown_seconds"] = 86400
    # abnormal 专属默认字段 (异动边缘监控)
    r.setdefault("abnormal_window", "any")
    r.setdefault("logic", "and")
    r.setdefault("cooldown_seconds", 3600)
    r.setdefault("severity", "info")
    r.setdefault("message", "")
    r.setdefault("webhook_url", "")
    r.setdefault("webhook_enabled", False)
    # webhook_channels: 命中时推送的外部渠道。
    # 向后兼容: 老规则只有 webhook_enabled 布尔 (当时勾选即飞书+企业微信双推),
    # 这里把 webhook_enabled=True 但未带 webhook_channels 的老规则迁移为 ['feishu','wecom'],
    # 还原其当时的实际行为, 用户无感知。
    if r.get("webhook_channels") is None:
        r["webhook_channels"] = ["feishu", "wecom"] if r.get("webhook_enabled") else []
    else:
        # 防御性过滤, 只保留合法渠道 (含多飞书 ID feishu:<slug>)
        from app.services.preferences import clean_push_channels

        r["webhook_channels"] = clean_push_channels(r["webhook_channels"])
    r.setdefault("created_at", datetime.now(timezone.utc).isoformat())
    return r


# normalize 定义之后才能作为读取归一器引用 (P1b 统一契约 Store)
_RULE_STORE = JsonDefinitionStore(
    "user_data/monitor_rules", label="monitor rule", normalize=normalize
)


# 策略监控自动迁移的规则 id 前缀 (固定, 保证幂等)
STRATEGY_RULE_PREFIX = "mr_strategy_"


def strategy_rule_id(strategy_id: str) -> str:
    """策略监控规则 id = mr_strategy_{strategy_id}。"""
    return f"{STRATEGY_RULE_PREFIX}{strategy_id}"


def migrate_strategy_monitors(data_dir: Path, strategy_ids: list[str], strategy_names: dict[str, str]) -> list[dict]:
    """把 preferences.strategy_monitor_ids 里的策略,同步生成/更新 type=strategy 规则。

    幂等: 已存在的策略规则会被更新 (方向/名称),不会重复创建。
    已从 strategy_ids 移除的策略, 其规则会被停用 (enabled=False) 而非删除 (保留历史触发记录的关联)。

    Args:
        data_dir: 数据目录
        strategy_ids: 当前监控池中的策略 id 列表
        strategy_names: {strategy_id: 策略名} 用于规则显示名
    Returns:
        本次生成/更新的规则列表
    """
    desired = set(strategy_ids)
    existing = load_all(data_dir)
    # 已存在的策略规则 {strategy_id: rule}
    existing_strategy_rules: dict[str, dict] = {}
    for r in existing:
        rid = r.get("id", "")
        if rid.startswith(STRATEGY_RULE_PREFIX):
            sid = rid[len(STRATEGY_RULE_PREFIX):]
            if sid:
                existing_strategy_rules[sid] = r

    touched: list[dict] = []
    # 1. 为当前监控池的策略 upsert 规则
    for sid in desired:
        rule_id = strategy_rule_id(sid)
        name = strategy_names.get(sid, sid)
        rule = existing_strategy_rules.get(sid)
        if rule is None:
            rule = normalize({
                "id": rule_id,
                "name": f"策略监控 · {name}",
                "type": "strategy",
                "scope": "all",
                "strategy_id": sid,
                "direction": "entry",
                "notify_events": ["pool_entry", "pool_exit"],
                "conditions": [],
                "cooldown_seconds": 3600,
                "enabled": True,
            })
        else:
            rule = dict(rule)
            rule["enabled"] = True
            rule["strategy_id"] = sid
            rule["name"] = f"策略监控 · {name}"
            rule.setdefault("scope", "all")
            rule.setdefault("direction", "entry")
        save_one(data_dir, rule)
        touched.append(rule)

    # 2. 不在监控池的策略 → 停用其规则 (不删除)
    for sid, rule in existing_strategy_rules.items():
        if sid not in desired and rule.get("enabled") is not False:
            rule = dict(rule)
            rule["enabled"] = False
            save_one(data_dir, rule)

    return touched
