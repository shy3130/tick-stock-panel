"""两级拉取 (fanout) — 「目录 → 逐条目明细」接口的声明式配方。

适用面: 数据源只提供「类别清单」+「单类别成员」两个端点, 没有一次返回
「成员 → 所属类别」全量映射的接口 (同花顺概念/行业、多数板块类 API)。

通用拉取是单请求 + 字段名映射, 表达不了这种形态; 与其按 config_id 硬编码
特例, 不如把「第二级怎么发、结果怎么拼」写进 PullConfig.fanout —— 配置本身
即配方, 在「数据」页展开扩展表 → 拉取 就能看到全貌, 也便于照抄接入自有源
(见 docs/custom-data-source.md)。

fanout 配方字段:
  url                第二级请求地址 (与 pull.url 同走标识头 + auth 鉴权)
  param              第二级请求的查询参数名, 取值为第一级条目的 id_field
  id_field           第一级条目中作为第二级参数的字段
  label_field        第一级条目中作展示名的字段 (可选, 缺省用 id_field; 仅用于告警)
  items_path         第二级响应里成员数组的 dot-path (留空 = 响应本身即数组)
  member_id_field    成员对象里取标的代码的字段
  member_label_field 成员对象里取标的名称的字段 (可选)
  symbol_col         输出列名: 标的代码
  name_col           输出列名: 标的名称
  value_col          输出列名: 拼接后的类别
  separator          多类别拼接符 (概念用 ";", 行业层级用 "-")
  concurrency        并发上限 (可选, 默认 8)
  retries            单条目失败重试次数 (可选, 默认 1; 用尽进失败补拉)
  page_param         第二级翻页页码参数名 (可选; 配置后成分股按页拉全,
                     服务端单页上限强制 100/页的接口如东财 clist 必须)
  page_size_param    第二级每页条数参数名 (可选, 与 page_size 一起发送)
  page_size          第二级每页条数值 (>0 时同时用作短页判停)
  max_pages          第二级单条目翻页安全阀
  total_path         第二级响应里总条数的 dot-path (如 "data.total"):
                     拉够 total 即停, 末页恰好满页时免去一次空页请求

产出: 行方向由「类别 → 成员」反转为「成员 → 类别清单」, 与单请求路径的
行结构一致, 下游 rows_to_parquet / 分析页零改动。

串行限流: PullConfig.min_interval_s > 0 时, 两级所有相邻请求间隔 ≥ 该值
 (按 IP 风控的匿名源需要, 如东财 1.2s/请求), 且并发强制钳为 1。

限流语义 (429): 服务端按分钟配额限流, 短退避重试必败 — 429 单独走
30s+抖动 的配额窗口退避 (对齐 ext_pull 回填路径); 主轮结束后对失败条目
再做最多 _REPLENISH_ROUNDS 轮补拉 (每轮前同样退避), 跨过配额窗口后
大概率补齐。轮次用尽仍失败的条目记 warning 跳过 — snapshot 为覆盖式
写入, 稍后重新执行即可整体重试, 语义与回填「可续补」一致。
"""
from __future__ import annotations

import asyncio
import logging
import math
import random
import time
from typing import Any

from app.services.ext_data import ExtConfig
from app.services.ext_pull import _extract_rows   # 模块级: 翻页空页提取共用

logger = logging.getLogger(__name__)

_DEFAULT_CONCURRENCY = 8
_DEFAULT_RETRIES = 1
# 429 退避: 等一个分钟级配额窗口再试 (对齐 ext_pull._BACKFILL_429_WAIT_S)
_RATE_LIMIT_WAIT_S = 30.0
_RATE_LIMIT_JITTER_S = 10.0   # 抖动打散并发重试的惊群
_REPLENISH_ROUNDS = 3         # 主轮后对失败条目的补拉轮次上限
_sleep = asyncio.sleep        # 测试注入点: 替换后可消除真实等待

_REQUIRED_KEYS = (
    "url", "param", "id_field", "items_path", "member_id_field",
    "symbol_col", "name_col", "value_col",
)


def clean_label(value: Any) -> str:
    """类别名归一: 剔除 None / NaN / 字符串 "nan" 等占位值。"""
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return ""
    text = str(value).strip()
    return "" if text.casefold() in {"nan", "none", "null"} else text


def _raise_on_envelope_error(data: Any) -> None:
    """常见信封 {code, message, data}: code 非 0 时抛出带服务端文案的错误。"""
    if isinstance(data, dict):
        code = data.get("code")
        if code not in (0, None, "0"):
            raise ValueError(f"接口返回错误 code={code}: {data.get('message', '')}")


# ── 串行限流 (PullConfig.min_interval_s) ─────────────────────────────
class _Pacer:
    """保证相邻两次请求间隔 ≥ interval 的串行限流器。

    间隔按「请求发起时刻」计: 上一次请求耗时超过间隔时不再额外等待。
    同一拉取共用一个实例; min_interval_s > 0 时并发被钳为 1, 无并发竞争。
    """

    def __init__(self, interval_s: float) -> None:
        self.interval = max(0.0, float(interval_s or 0))
        self._last: float | None = None

    async def wait(self) -> None:
        if self.interval <= 0:
            return
        now = time.monotonic()
        if self._last is not None:
            remain = self.interval - (now - self._last)
            if remain > 0:
                await _sleep(remain)
        self._last = time.monotonic()


def _extract_total(data: Any, path: str | None) -> int | None:
    """按 dot-path 取响应里的总条数 (如 data.total); 缺失/非法返回 None。"""
    if not path:
        return None
    current = data
    for key in path.split("."):
        if not isinstance(current, dict) or key not in current:
            return None
        current = current[key]
    try:
        return int(current)
    except (TypeError, ValueError):
        return None


def _extract_rows_or_empty(data: Any, path: str) -> list[dict]:
    """翻页专用提取: 空页/越界页 (data:null 或缺路径) 视为空页而非错误。

    total 停止判据失效时 (服务端不给 total / 值异常) 会翻到越界页,
    此处兜底终止翻页, 不让单个空页拖垮整个条目。
    """
    try:
        return _extract_rows(data, path)
    except ValueError:
        return []


async def fetch_fanout_rows(config: ExtConfig, target_date=None) -> list[dict]:
    from app.services.ext_pull import _pull_client_scope

    async with _pull_client_scope():
        return await _fetch_fanout_rows(config, target_date)


async def _fetch_fanout_rows(config: ExtConfig, target_date=None) -> list[dict]:
    """执行两级拉取并反转为「成员 → 类别清单」行。"""
    from app.services.ext_pull import (
        _append_query_params,
        _request_json,
        _status_code,
    )

    pull = config.pull
    if pull is None:
        raise ValueError("拉取未配置")
    fanout = pull.fanout or {}
    missing = [k for k in _REQUIRED_KEYS if not fanout.get(k)]
    if missing:
        raise ValueError(f"fanout 配方缺少必填项: {', '.join(missing)}")

    # ── 串行限流: min_interval_s > 0 时强制单并发 (按 IP 风控的源,
    #    并发请求会被整批拒绝, 间隔限速与并发互斥) ──
    pacer = _Pacer(getattr(pull, "min_interval_s", 0) or 0)
    concurrency = int(fanout.get("concurrency") or _DEFAULT_CONCURRENCY)
    if pacer.interval > 0:
        concurrency = 1

    async def _fetch_catalog(pull_obj, config_id_str, target_date_obj, pacer_obj) -> list[dict]:
        """第一级: 类别清单。配置 page_param 时按页拉全, 否则单请求。"""
        if not pull_obj.page_param:
            data = await _request_json(pull_obj, config_id_str, target_date_obj)
            _raise_on_envelope_error(data)
            return _extract_rows(data, pull_obj.response_path)
        collected: list[dict] = []
        total: int | None = None
        page = max(1, int(getattr(pull_obj, "page_start", 1) or 1))
        for _ in range(pull_obj.max_pages):
            await pacer_obj.wait()
            extra: dict[str, str] = {pull_obj.page_param: str(page)}
            if pull_obj.page_size_param and pull_obj.page_size > 0:
                extra[pull_obj.page_size_param] = str(pull_obj.page_size)
            data = await _request_json(
                pull_obj, config_id_str, target_date_obj, extra_params=extra
            )
            _raise_on_envelope_error(data)
            if total is None:
                total = _extract_total(data, getattr(pull_obj, "total_path", None))
            page_rows = _extract_rows_or_empty(data, pull_obj.response_path)
            if not page_rows:
                break
            collected.extend(page_rows)
            if total is not None and len(collected) >= total:
                break
            if pull_obj.page_size > 0 and len(page_rows) < pull_obj.page_size:
                break   # 短页 = 最后一页
            page += 1
        else:
            logger.warning(
                "fanout 目录翻页达到 max_pages=%d, 结果可能不完整", pull_obj.max_pages
            )
        return collected

    # ---- 第一级: 类别清单 ----
    items = await _fetch_catalog(pull, config.id, target_date, pacer)

    id_field = fanout["id_field"]
    label_field = fanout.get("label_field") or id_field
    entries: list[dict] = []
    seen_ids: set[str] = set()
    for it in items:
        if not isinstance(it, dict):
            continue
        key = str(it.get(id_field) or "").strip()
        # 跨页去重: 目录翻页期间服务端数据变动可能让同一条目出现在相邻页
        if key and key not in seen_ids:
            seen_ids.add(key)
            entries.append(it)
    if not entries:
        raise ValueError(f"第一级返回 0 个可用条目 (id_field={id_field})")

    # ---- 第二级: 逐条目成员 (并发 + 单条目重试 + 429 配额窗口退避) ----
    raw_retries = fanout.get("retries")
    retries = int(_DEFAULT_RETRIES if raw_retries is None else raw_retries)
    sem = asyncio.Semaphore(max(1, concurrency))
    rate_limited = [False]

    # 第二级翻页配方 (全部可选: 不配置 = 单请求, 历史行为不变)
    f_page_param = fanout.get("page_param") or None
    f_page_size_param = fanout.get("page_size_param") or None
    f_page_size = int(fanout.get("page_size") or 0)
    f_max_pages = max(1, int(fanout.get("max_pages") or 20))
    f_total_path = fanout.get("total_path") or None

    async def _rate_limit_backoff() -> None:
        rate_limited[0] = True
        await _sleep(_RATE_LIMIT_WAIT_S + random.uniform(0, _RATE_LIMIT_JITTER_S))

    async def _members(entry: dict) -> list[dict] | None:
        member_base = _append_query_params(
            fanout["url"], {fanout["param"]: str(entry[id_field]).strip()}
        )
        async with sem:
            for attempt in range(retries + 1):
                try:
                    if not f_page_param:
                        await pacer.wait()
                        data = await _request_json(
                            pull, config.id, None, url_override=member_base
                        )
                        _raise_on_envelope_error(data)
                        return _extract_rows(data, fanout.get("items_path") or "")
                    # 分页拉全: pz 被服务端钳到单页上限的接口按 pn 翻页
                    rows: list[dict] = []
                    total: int | None = None
                    page = 1
                    for _ in range(f_max_pages):
                        await pacer.wait()
                        url = _append_query_params(
                            member_base,
                            {
                                f_page_param: str(page),
                                **({f_page_size_param: str(f_page_size)}
                                   if f_page_size_param and f_page_size > 0 else {}),
                            },
                        )
                        data = await _request_json(
                            pull, config.id, None, url_override=url
                        )
                        _raise_on_envelope_error(data)
                        if total is None:
                            total = _extract_total(data, f_total_path)
                        page_rows = _extract_rows_or_empty(
                            data, fanout.get("items_path") or ""
                        )
                        if not page_rows:
                            break
                        rows.extend(page_rows)
                        if total is not None and len(rows) >= total:
                            break
                        if f_page_size > 0 and len(page_rows) < f_page_size:
                            break   # 短页 = 最后一页
                        page += 1
                    else:
                        logger.warning(
                            "fanout 第二级翻页达到 max_pages=%d, 条目 %s 结果可能不完整",
                            f_max_pages, entry.get(label_field) or entry.get(id_field),
                        )
                    return rows
                except Exception as e:  # noqa: BLE001 — 单条目失败: 重试后进补拉轮
                    if attempt == retries:
                        return None
                    if _status_code(e) == 429:
                        await _rate_limit_backoff()
                    else:
                        await _sleep(0.5)
        return None

    # 主轮 + 失败补拉轮: 429 类失败跨过配额窗口后大概率可补齐
    results: dict[int, list[dict]] = {}
    pending = list(enumerate(entries))
    for round_no in range(_REPLENISH_ROUNDS + 1):
        if not pending:
            break
        if round_no > 0:
            await _rate_limit_backoff()
            logger.info(
                "fanout 补拉第 %d/%d 轮: 剩余 %d 个条目",
                round_no, _REPLENISH_ROUNDS, len(pending),
            )
        members_list = await asyncio.gather(*(_members(e) for _, e in pending))
        still: list[tuple[int, dict]] = []
        for slot, members in zip(pending, members_list, strict=True):
            if members is None:
                still.append(slot)
            else:
                results[slot[0]] = members
        pending = still

    # ---- 反转聚合: 成员 → 类别清单 (顺序跟随目录顺序, 保证拼接结果稳定) ----
    m_id = fanout["member_id_field"]
    m_name = fanout.get("member_label_field")
    agg: dict[str, dict] = {}
    for idx in sorted(results):
        label = clean_label(entries[idx].get(label_field))
        for m in results[idx]:
            if not isinstance(m, dict):
                continue
            sym = str(m.get(m_id) or "").strip()
            if not sym:
                continue
            row = agg.get(sym)
            if row is None:
                row = {
                    fanout["symbol_col"]: sym,
                    fanout["name_col"]: (m.get(m_name) or "") if m_name else "",
                    fanout["value_col"]: [],
                }
                agg[sym] = row
            if label and label not in row[fanout["value_col"]]:
                row[fanout["value_col"]].append(label)

    failed = [
        str(e.get(label_field) or e.get(id_field) or "") for _, e in pending
    ]
    if failed:
        logger.warning(
            "fanout 第二级失败 %d/%d (重试与 %d 轮补拉后仍失败, 已跳过): %s",
            len(failed), len(entries), _REPLENISH_ROUNDS, "、".join(failed[:5]),
        )
    if not agg:
        hint = " (疑似限流 429, 稍后重新执行即可重试全部条目)" if rate_limited[0] else ""
        raise ValueError(f"fanout 全部条目第二级拉取失败{hint}")

    separator = fanout.get("separator") or ";"
    return [
        {**row, fanout["value_col"]: separator.join(row[fanout["value_col"]])}
        for row in agg.values()
    ]
