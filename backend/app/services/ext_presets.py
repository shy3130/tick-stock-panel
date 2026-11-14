"""内置扩展数据预设 — 概念/行业 (东财匿名板块协议, 零凭据)。

设计原则:
  - 出厂即写【完整可用的拉取配置】(URL / 两级请求配方), 不是空壳。
    这样「数据」页展开表 → 拉取 就能看到一份真实可跑的配方, 照抄即可接入
    自有源; 也免去"点获取按钮才拉"的隐藏路径。
  - 扩展数据通用逻辑零改动 (ExtConfig / fetch_and_ingest / API / 前端均不动):
    概念/行业所需的「目录 → 逐条目」形态由 PullConfig.fanout 声明式表达,
    通用引擎 (ext_fanout) 执行, 无按 id 的特例分支。
  - 「只播种一次」: 预设仅在首次安装 (ext_data 下无播种标记) 时创建;
    之后缺失 = 用户删除过, 重启不复活 (用户可能已接自有概念/行业源,
    复活会叠加每日重复拉取)。标记独立于表目录, 删表不会误清。
  - 「已存在则跳过」: 绝不覆盖用户已有配置与数据, 老用户零影响。
  - 出厂值变更时定向迁移: 仅当现有配置的 pull 精确命中历代出厂值时整体替换,
    用户自定义过的一律不碰 (见 _RETIRED_FACTORY_PULLS)。迁移不受播种标记
    限制 — 存活表的出厂配方升级必须继续送达。
  - 拉取失败只记 warning, 不阻断启动 (保持「没数据也能跑」)。

数据来源 (东方财富 push2 匿名板块接口, 免费、无鉴权、无 Key):
  - 板块目录: /api/qt/clist/get?fs=m:90+t:3 (概念) / m:90+t:2 (行业),
    f12=板块代码 (BKxxxx), f14=板块名
  - 板块成分: 同端点 fs=b:{BK代码}, f12=股票代码, f14=股票名
  接口方向为「板块→股票」, fanout 反转为「股票→板块名清单」。
  服务端单页上限 100 条 (pz>100 被钳到 100), 目录与成分股均按 pn 翻页拉全。
  限流铁律: 全链路串行 (concurrency=1) + 每请求 ≥1.2s, 禁止并发 —
  东财 IP 风控实测, 并发或无间隔会整批被拒。
  必带头: Referer: https://quote.eastmoney.com/ 与常规浏览器 UA。

接入点: app.main.lifespan → ensure_builtin_presets(store.data_dir)
"""
from __future__ import annotations

import logging
from pathlib import Path

from app.services.ext_data import (
    ExtConfig,
    ExtConfigStore,
    ExtField,
    PullConfig,
)
from app.services.fs_utils import atomic_write_text

logger = logging.getLogger(__name__)

# 东方财富 push2 匿名板块接口 (信封 {rc, data:{total, diff:[...]}})
_EM_BASE = "https://push2.eastmoney.com/api/qt/clist/get"
_EM_CATALOG_FS_CONCEPT = "m:90+t:3"   # 概念板块目录
_EM_CATALOG_FS_INDUSTRY = "m:90+t:2"  # 行业板块目录
# 必带头: Referer 缺失会被风控拒; UA 用常规浏览器值
_EM_HEADERS = {
    "Referer": "https://quote.eastmoney.com/",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
}
# 单页上限实测 100 (pz>100 被服务端钳到 100), 目录与成分股统一按页翻全
_EM_PAGE_SIZE = 100
# 单条目翻页安全阀: 最大板块 (融资融券 ~3900 只) 约 40 页
_EM_MAX_PAGES = 80
# 限流铁律: 串行 + 每请求最小间隔 (秒)。东财按 IP 风控, 并发/无间隔整批被拒
_EM_MIN_INTERVAL_S = 1.2
_EM_TIMEOUT_S = 30

_PRESET_IDS = ("ext_gn_ths", "ext_hy_ths")

# 播种标记: 出厂预设只在标记缺失 (首次安装/老库首次升级到播种机制) 时创建。
_SEED_MARKER = ".builtin_presets_seeded"

# ---------------------------------------------------------------------------
# 预设定义: 字段结构 + 完整拉取配方
# ---------------------------------------------------------------------------

def _catalog_url(fs: str) -> str:
    """板块目录请求: 第 1 页参数直接写入 URL, 翻页由引擎按 page_param 追加。"""
    return (
        f"{_EM_BASE}?pn=1&pz={_EM_PAGE_SIZE}&po=0&np=1&fltt=2&invt=2"
        f"&fid=f12&fs={fs}&fields=f12,f14"
    )

def _members_url() -> str:
    """成分股请求模板: fs 参数由 fanout 逐条目覆写为 b:{BK代码}。"""
    return f"{_EM_BASE}?pn=1&pz={_EM_PAGE_SIZE}&po=0&np=1&fltt=2&invt=2&fid=f12&fields=f12,f14"

def _fanout_recipe(value_col: str, separator: str) -> dict:
    """概念/行业共用的两级配方 (东财形态): 差别只在值列名与拼接符。"""
    return {
        "url": _members_url(),
        # 第二级参数名是 fs: 目录条目的 f12 (BKxxxx) 覆写为 b:BKxxxx
        "param": "fs",
        "id_field": "f12",
        "label_field": "f14",
        "items_path": "data.diff",
        "member_id_field": "f12",
        "member_label_field": "f14",
        "symbol_col": "股票代码",
        "name_col": "股票简称",
        "value_col": value_col,
        "separator": separator,
        "concurrency": 1,           # 限流铁律: 串行
        "retries": 1,
        # 成分股翻页 (服务端 pz 钳 100/页, 大板块按 pn 拉全)
        "page_param": "pn",
        "page_size_param": "pz",
        "page_size": _EM_PAGE_SIZE,
        "max_pages": _EM_MAX_PAGES,
        # 翻页终止判据: 拉够 data.total 即停, 免一次空页请求
        "total_path": "data.total",
    }

def _pull_config(fs: str) -> PullConfig:
    """目录拉取配置基座: 翻页 + 串行限流 + 零鉴权 (fanout 由 preset 覆写)。"""
    return PullConfig(
        url=_catalog_url(fs),
        method="GET",
        headers=dict(_EM_HEADERS),
        response_path="data.diff",
        timeout_seconds=_EM_TIMEOUT_S,
        schedule_minutes=1440,
        enabled=True,
        # 目录翻页 (概念 550+/页 100 → 6 页; 行业 ~500 → 5 页)
        page_param="pn",
        page_size_param="pz",
        page_size=_EM_PAGE_SIZE,
        max_pages=_EM_MAX_PAGES,
        total_path="data.total",
        min_interval_s=_EM_MIN_INTERVAL_S,
        fanout=None,  # 由 preset 设置具体概念/行业配方
    )

def _concept_preset() -> ExtConfig:
    """扩展概念 (ext_gn_ths)。

    两级拉取: 板块目录 (m:90+t:3) → 逐板块成分股, 反转为
    「股票 → 所属概念」, 多个概念以分号拼接。
    输出 schema: 股票代码 / 股票简称 / 所属概念 / symbol / code
    """
    pull = _pull_config(_EM_CATALOG_FS_CONCEPT)
    pull.fanout = _fanout_recipe(value_col="所属概念", separator=";")
    return ExtConfig(
        id="ext_gn_ths",
        label="扩展概念",
        mode="snapshot",
        fields=[
            ExtField("symbol", "string", "标的代码"),
            ExtField("code", "string", "代码"),
            ExtField("股票代码", "string", "股票代码"),
            ExtField("股票简称", "string", "股票简称"),
            ExtField("所属概念", "string", "所属概念"),
        ],
        description="东财概念板块分类 (东方财富匿名接口, 零凭据; 拉取配方见「拉取」页, 可照抄接自有源)",
        symbol_map={"type": "mapped", "col": "股票代码"},
        code_map={"type": "computed", "from": "symbol", "method": "strip_exchange"},
        pull=pull,
    )

def _industry_preset() -> ExtConfig:
    """扩展行业 (ext_hy_ths)。

    东财行业板块为扁平清单, 无一/二/三级层级路径, 单级粒度。
    值列沿用历史列名「所属同花顺行业」— 下游 (偏好/告警/监控) 已按该列名
    引用, 换源不改列名以免破坏既有配置与历史数据; 现内容为东财行业板块。
    """
    pull = _pull_config(_EM_CATALOG_FS_INDUSTRY)
    pull.fanout = _fanout_recipe(value_col="所属同花顺行业", separator="-")
    return ExtConfig(
        id="ext_hy_ths",
        label="扩展行业",
        mode="snapshot",
        fields=[
            ExtField("symbol", "string", "标的代码"),
            ExtField("code", "string", "代码"),
            ExtField("股票代码", "string", "股票代码"),
            ExtField("股票简称", "string", "股票简称"),
            ExtField("所属同花顺行业", "string", "所属同花顺行业"),
        ],
        description=(
            "东财行业板块分类 (东方财富匿名接口, 扁平板块无层级; 拉取配方见「拉取」页; "
            "值列为历史列名, 现内容为东财行业)"
        ),
        symbol_map={"type": "mapped", "col": "股票代码"},
        code_map={"type": "computed", "from": "symbol", "method": "strip_exchange"},
        pull=pull,
    )

def _presets() -> list[ExtConfig]:
    return [_concept_preset(), _industry_preset()]

def get_preset(config_id: str) -> ExtConfig | None:
    """按 id 取预设定义 (供 API 层校验 id 合法性)。"""
    for c in _presets():
        if c.id == config_id:
            return c
    return None

# 历代出厂 pull 配方指纹 — 命中即视为未改过的出厂值, 整体替换为当前配方;
# 用户自己填过 URL 的不动。url_host 为子串匹配 (旧付费代理的域名, 不随路径
# 变化), 命中时无论是否带 fanout 都替换 (旧带 fanout 的配方已整体退役);
# url 为精确匹配, 仅对无 fanout 的旧空壳配方生效。
_RETIRED_FACTORY_PULLS: dict[str, tuple[dict, ...]] = {
    "ext_gn_ths": (
        # 换东财源之前的自维护种子源
        {"url": "https://shy313.com/api/plugins/market_flow/exports/ths-concepts"},
        # 更早的付费代理配方 (aicubes 同花顺接口, 含目录与两级 fanout) —
        # 已整体退役换成本地东财匿名源: 零凭据零 Key, 重新拉取即可
        {"url_host": "aicubes.cn"},
    ),
    "ext_hy_ths": (
        {"url": "https://shy313.com/api/plugins/market_flow/exports/ths-industries"},
        {"url_host": "aicubes.cn"},
    ),
}
# 出厂 description 前缀 (历代文案) — 命中则同步为当前文案, 用户自定义描述不动
_FACTORY_DESC_PREFIXES = (
    "同花顺概念分类",
    "同花顺行业分类",
)

def _is_retired_factory_pull(config_id: str, pull: PullConfig | None) -> bool:
    """现有 pull 是否为历代出厂值 (不含当前配方), 需要补齐/替换为当前配方。

    True 的情形:
      - pull 为 None / 空 URL: 出厂空壳 (首次换源之前的形态)
      - URL 命中 url_host 子串指纹: 旧付费代理源 (含带 fanout 的完整旧配方)
      - URL 精确命中且未带 fanout: 历代出厂种子源
    用户自定义过 URL 的配置一律 False (绝不覆盖)。
    """
    if pull is None:
        return True
    url = (pull.url or "").strip()
    if not url:
        return True   # 空 URL 的空壳配置: 由出厂空壳演进而来, 需补齐
    for retired in _RETIRED_FACTORY_PULLS.get(config_id, ()):
        host = retired.get("url_host")
        if host and host in url:
            return True
        if url == retired.get("url") and not pull.fanout:
            return True
    return False

async def ensure_builtin_presets(data_dir: Path) -> None:
    """启动时: 首次安装创建预设配置, 并把历代出厂空壳/旧配方补齐为当前配方。

    安全保证:
      - 创建仅发生在播种标记缺失时 (全新数据目录, 或老库首次升级到本机制);
        已播种后预设缺失 = 用户删除过, 绝不复活 (用户可能已接自有源,
        复活会叠加每日 700+ 次成分股调用)
      - 已存在且是用户自定义配置 → 跳过, 绝不覆盖用户数据
      - 仅当 pull 为空 / 命中历代出厂配方指纹时, 用当前完整配方替换
        (配方迁移不受播种标记限制, 存活表的出厂配方升级必须送达)
      - description 仅当命中出厂前缀时同步, 用户自定义描述不动
      - 只写 config.json (不拉数据), 失败只记 warning 不阻断启动

    数据获取: 由拉取调度器按 schedule_minutes 执行, 或用户在数据页点「拉取 → 执行」。
    """
    store = ExtConfigStore(data_dir)
    marker = data_dir / "ext_data" / _SEED_MARKER
    first_install = not marker.exists()
    for config in _presets():
        try:
            existing = store.get(config.id)
            if existing is None:
                if first_install:
                    store.upsert(config)
                    logger.info("内置扩展表 %s 配置已就绪 (含出厂拉取配方)", config.id)
                continue  # 已播种后缺失 = 用户删除过, 不复活

            changed = False
            if _is_retired_factory_pull(config.id, existing.pull):
                existing.pull = config.pull
                changed = True
            if not (existing.description or "").strip() or \
                    (existing.description or "").startswith(_FACTORY_DESC_PREFIXES):
                if existing.description != config.description:
                    existing.description = config.description
                    changed = True

            if changed:
                store.upsert(existing)
                logger.info("内置扩展表 %s 出厂配方已更新为当前版本", config.id)
        except Exception as e:  # noqa: BLE001 — 启动契约: 预设写入失败不阻断
            logger.warning("内置扩展表 %s 配置写入失败 (不影响启动): %s", config.id, e)
    if first_install:
        # 先建配置后落标记: 中途失败下次启动幂等重试 (已建的命中「已存在跳过」)
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(marker, "")
        except Exception as e:  # noqa: BLE001 — 启动契约: 标记失败不阻断
            logger.warning("内置预设播种标记写入失败 (下次启动会重试创建): %s", e)
