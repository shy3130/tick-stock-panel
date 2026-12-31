# 代码二次开发与 AI 扩展指南

本文面向需要在当前仓库中二次开发的维护者、团队和 AI 编码代理。目标不是禁止修改源码，而是让新增页面、业务规则和定制逻辑尽量通过稳定边界接入，使后续合并上游版本时冲突更少、风险可验证。

修改任何代码前，仍须先完整阅读根目录的 [`CONTRIBUTING.md`](../CONTRIBUTING.md)。金融数据口径、缓存、并发、数据源和测试要求以该文档为准。

外部 AI 调用已有 TSP、使用工作台助手或制作可导入文件时，可从 [AI 接入指南](ai-integration.md)和[统一导入](extension-packages.md)开始。本文集中说明仓库内的扩展与兼容验证。

## 1. 文档状态

本文同时描述现有能力和后续按需建设的代码扩展契约。两者不能混用：

| 状态 | 含义 |
| --- | --- |
| 已可用 | 当前仓库中已经存在，可以在确认调用链后直接复用 |
| 按需扩展 | 尚未实现；出现真实用例后才能增加，不能提前假设 API 存在 |

当前已可用的主要扩展能力：

- 自定义、AI 和叠加策略目录：`data/strategies/`。策略与信号已全面去内置化——无内置策略目录，新装环境策略库为空（默认信号定义由种子自动种入；旧版本升级用户自动补回原内置策略、失效策略文件自动迁移归档）。策略参数类型支持 `float/int/bool/select/date/string`；每策略可配「叠加条件」（`overlay_filter`，存于策略 override）：字段+运算符+值的多行 AND 硬过滤，选股/回测/监控三处一致生效，不改策略代码。
- 数据源 Provider 与 `plugin.yaml` 机制：详见 [`plugin-development.md`](plugin-development.md)。
- 扩展数据与声明式分析页面：适合不需要自定义 React 交互的页面。
- 前端源码扩展注册：`frontend/src/custom/<namespace>/extension.tsx`，支持静态页面、导航和已开放插槽。
- 自定义图表指标支持明文公式和 `tick-chart-indicators` v1 JSON，服务从 TSP 行情入口取得数据并返回绘图结果。[用户指南](custom-chart-indicators.md) · [模块接口与兼容性](custom-chart-indicators-integration.md)
- 后端源码扩展注册：`backend/app/custom/<module>.py`，支持 FastAPI 路由、启动钩子、通知格式化器和扩展数据采集器（`ExtCollector`）。
- 核心 AI 工具调用（已实现）：`app.services.ai_provider.generate_ai_text_with_tools` 接收调用方的工具 schema 与异步执行回调，统一支持 OpenAI Chat Completions / Responses 与 Codex CLI 结构化输出。策略迭代与可选 AI 助手共用核心适配；核心不依赖 `app.custom.assistant`，其他扩展可传入自己的工具，无需注册进助手目录。接入示例见下文「复用核心 AI 工具调用」。
- 外部后端扩展包及配套页面安装：`data/extensions/<id>/versions/<version>/`，复用现有注册契约，静态预览、重启生效、失败保留旧版本。入口为「设置 → 导入与备份」，见 [统一导入与外部后端扩展包](extension-packages.md)。
- 当前前端插槽（11 个，context 契约见下文 §3.2；源码扩展与运行时 Page Pack 均可挂载）：`layout.navigation.extra`、`layout.header.quick`、`layout.market.extra`、`settings.system.section`、`settings.data-sources.toolbar`、`settings.data-sources.detail-actions`、`stock-preview.tabs`、`stock-preview.side-panels`、`stock-preview.footer`、`watchlist.toolbar`、`abnormal.auction.extra`。
- 当前后端继承点：`NotificationFormatter`、`ExtCollector`（经 `registrar.register_ext_collector(collector_id, collector)` 注册，通过 `ExtCollectorContext.market` 只读行情门面与 `ExtCollectorContext.params` 接收 `PullConfig.collector_params`，支持 `params_schema` / `default_fields` 在「新建扩展数据 → 扩展采集器」界面零代码派生多张表，复用 `ext_data` 存储、查询与 `PullScheduler` 固定时刻/间隔制交易日调度；示例见 `backend/app/custom/auction_scan`）。
- 个股详情公共入口（已实现）：源码扩展通过 `@/extensions/stockPreview` 的 `openStockPreview` / `closeStockPreview` 调用；运行时页面通过 `ctx.ui` 调用相同能力。复用原弹窗、查询和列表切股，不要求每个扩展自行挂载图表。
- 自定义仓位策略（`PositionSizingPolicy`，已实现）：`data/user_data/position_policies/*.py`，在「设置 → 定义目录 → 仓位策略」创建（表单 META + 只写一个 `def compute(ctx)` 函数，模板起步）。契约见 `app/backtest/position_sizing.py`：ctx 只含当日及以前信息（候选评分/近 60 日收益/已平仓快照/组合状态/参数），输出 weights + budget_scale，引擎侧单仓上限/现金/敞口钳制不变。保存/备份导入均过「AST 安全校验 → 结构解析 → 合成冒烟」三关；回测在「买入权重 → 自定义策略」选用，引用失效 400 拒绝、运行期异常当日回退等权并计入统计。
- 因子平台与策略线的既有桥接（已实现，二开时直接复用、勿重复实现）：因子库一键生成单因子排名策略（`GenerateFactorStrategyDialog` → `custom_factor_*`）；策略触发器引用因子条件信号（`AddFactorSignalDialog`，`csg_f_*`）；自定义信号 AI 提示词含因子分组（`custom_signals_ai.py`）；策略回测因子归因（`strategy.py` 的 `factor_attribution`，覆盖 `meta.scoring` 非空的策略）。
- 旧策略包格式与接口（兼容保留）：按依赖闭包打包策略 `.py` + 引用的自定义信号/因子定义 + 用户调参（叠加策略含子策略）。`app/services/strategy_bundle.py` 只保留兼容入口，实际实现统一位于 `app/services/resource_bundle.py`；新旧接口共用依赖闭包、ZIP 安全校验、打包与资源预检，旧导入复用 `config_backup.apply_archive` 的校验/逐条写盘/冒烟管线，缺失依赖在旧预览中只作预警。包内仅允许策略/调参/信号/因子四类，其他路径 400 拒绝。API：`GET /api/strategies/{id}/bundle`、`POST /api/strategies/bundle/inspect|apply`；当前页面入口使用下述统一资源传输。
- 统一资源传输（已实现）：策略、因子、信号页各使用一个 `ResourceTransferButton` 图标，进入「设置 → 导入与备份」；`kind` 透传资源选择上下文，依赖统一展示并自动携带，批量导出复用 `ResourceTransferDialog`。多文件识别后优先选择同类型原始项，没有此类型原始项时允许从混合包提取该类型定义；确认冲突后只提交所选项及其依赖。`StrategyExportButton` 与弹窗共用 `downloadResourceBundle`，单个策略和批量导出均下载 ZIP，包含所需因子、信号与已保存调参。处理期间禁用关闭，关闭后重开重置临时状态。服务层 `app/services/resource_bundle.py` 统一收集多资源依赖闭包，复用备份路径/原子写与定义编译；新包格式 `tick-resource-bundle` v1，兼容旧策略包。预览通过 `registry.isolated_registry()` 在请求上下文副本内检查同包因子，不向实时线程泄漏定义；新导入链路预检后整批提交，写入/注册/重载失败回滚，区别于旧备份接口的逐条容错语义。API 位于 `/api/definitions/resources`，详见 [策略文档](strategy.md#资源导入与批量导出)。
- 模拟盘「绑定即评估」（已实现，`app/strategy/paper_watch.py`）：账户绑定策略（自动跟单规则 `match_kind=strategy`）即自动进入实时评估循环——引擎内存态注入合成规则（`paper_watch:{strategy_id}`，不落盘、不进监控页），事件照常喂 `paper_auto.on_rule_events`。同步幂等且与真监控规则去重（同策略已有启用中的监控规则则不注入，避免重复事件）；`set_rules` 是全量覆盖，故监控规则任何保存后都会重注入。合成规则的信号是沙盒信号：只驱动模拟盘下单，不进 SSE 告警/系统通知/webhook/留痕（`quote_service` 按 `is_paper_watch_event` 分流）。

尚未实现、只能在真实需求出现后增加的能力：

- 更多页面局部插槽。
- 候选过滤、评分、风控和回测成本等后端业务策略接口（仓位 `PositionSizingPolicy` 已实现，见上）。
- 配置 schema 迁移注册表。

AI 在开始任务前必须通过代码搜索确认能力是否已经实现。找不到定义和测试时，应把示例视为设计规范，不得虚构导入路径或调用结果。

## 外部数据源包安装（已实现）

外置 Provider 源码包、版本状态与加载生命周期由原数据源加载器统一管理；上传/安装/版本管理 API 由 `app/custom/source_packages` 扩展注册。前端新增 `settings.data-sources.toolbar` 和 `settings.data-sources.detail-actions` 插槽，复用现有卡片、Key 和能力路由。完整契约及边界见 [外部数据源插件安装](external-data-source-packages.md)。

## 2. 二次开发分级

按升级风险从低到高选择实现方式：

| 级别 | 实现方式 | 适用场景 | 升级风险 |
| --- | --- | --- | --- |
| L1 | 配置、策略文件、扩展数据 | 已有契约能够完成需求 | 最低 |
| L2 | 前端插槽、路由注册；后端策略接口、注册替换 | 新页面、局部 UI、可替换业务规则 | 较低 |
| L3 | 直接修改核心源码 | 核心流程本身必须变化，现有扩展点无法表达 | 最高 |

选择原则：

1. 先确认现有功能能否复用，禁止平行实现第二套数据、策略、缓存或请求逻辑。
2. 只在存在真实二开需求的位置增加扩展点，不为未来可能出现的需求预埋通用框架。
3. 插槽或接口无法表达核心行为变化时，可以修改源码；必须缩小改动范围并补回归测试。
4. 不为了避开一次冲突复制完整页面、服务或引擎。复制会把一次显式冲突变成长期的隐式分叉。

## 3. 前端扩展规范

### 3.1 何时使用插槽

插槽适合在既有页面中增加局部内容：

- 操作按钮或工具栏命令。
- 筛选条件或表单字段。
- 表格列和详情面板。
- 个股详情、策略详情中的附加标签页。
- 设置页面中的独立配置区。

新增完整页面时应使用路由和导航注册，不要把整页塞入某个插槽。改变核心页面的数据流、状态模型或主要布局时，应直接修改核心代码并按 L3 管理。

### 3.2 当前插槽契约

核心页面通过已经实现的 `ExtensionSlot` 提供受控上下文：

```tsx
<ExtensionSlot
  name="stock-preview.footer"
  context={{ symbol, name: name ?? null, view: 'daily', periodId: 'daily' }}
/>
```

二开模块通过默认导出的注册清单接入，不修改核心文件：

```tsx
import type { FrontendExtension } from '@/extensions/types'

function NavigationExtra({ collapsed }: { collapsed: boolean; pathname: string }) {
  return collapsed ? null : <div>二开内容</div>
}

const extension: FrontendExtension = {
  id: 'company.navigation',
  apiVersion: 1,
  slots: [{
    name: 'layout.navigation.extra',
    id: 'company-summary',
    order: 100,
    component: NavigationExtra,
  }],
}

export default extension
```

插槽设计必须满足：

- 扩展清单的 `id` 全局唯一。注册项 `id` 在同名插槽内唯一，升级时保持稳定。
- 注册清单声明 `apiVersion: 1`。组件收到的字段由对应插槽的 context 类型定义。
- 只暴露完成该插槽职责所需的数据和操作，不传递整个页面状态。
- 插槽通过公开回调修改状态，不直接访问父组件内部 store 或缓存。
- 单个扩展渲染失败应由错误边界隔离，并显示可定位的扩展 ID。
- 注册顺序确定，使用 `order` 后再按 `id` 排序，避免加载顺序导致界面漂移。
- 插槽内容必须遵守项目现有设计系统、响应式和可访问性要求。

当前开放：

```text
layout.navigation.extra
layout.header.quick
layout.market.extra
settings.system.section
settings.data-sources.toolbar
settings.data-sources.detail-actions
stock-preview.tabs
stock-preview.side-panels
stock-preview.footer
watchlist.toolbar
abnormal.auction.extra
```

各插槽的组件参数定义在 [FrontendSlotContextMap](../frontend/src/extensions/types.ts)。

- `layout.navigation.extra`：`{ collapsed, pathname }`，侧边栏导航底部。
- `stock-preview.tabs`、`stock-preview.side-panels`、`stock-preview.footer` 见 [个股详情扩展契约](#个股详情扩展契约)。
- `watchlist.toolbar`：`{ symbols, viewMode, selectedGroup, refresh }`，自选页工具栏末尾；`symbols` 为当前筛选视图中的标的，`refresh` 在扩展修改数据后调用以刷新自选增强数据。适合批量操作入口：自定义分析、导出、组合计算等。
- `layout.header.quick`：无 context，侧栏头部「数据源 / AI 配置」行下方的快捷入口行，与核心数据入口 chip 同排（每行两个半宽 chip，行内自带顶部发丝线）。适合注册全局快捷方式。
- `layout.market.extra`：`{ indexes, quoteMode, realtimeEnabled, isTrading, hasMinuteCap }`，侧栏底部「实时行情」指数展示区（默认降级为四只核心指数链接列表）。适合接入按需展开的指数分时等市场摘要小组件；扩展需按 `hasMinuteCap` 门控并仅在用户展开后按需加载分钟 K。
- `settings.system.section`：无 context，「设置 → 系统」界面设置区尾部追加系统级设置行；样式应与核心设置行同款。
- `settings.data-sources.toolbar`：`{ refresh, selectSource }`，数据源页头部工具栏右侧；`refresh` 刷新数据源清单，`selectSource(name)` 选中数据源并打开其详情。适合「安装 / 管理外部数据源包」类入口，完整契约见 [外部数据源插件安装](external-data-source-packages.md)。
- `settings.data-sources.detail-actions`：`{ plugin, refresh }`，数据源插件详情页头部与主体配置区之间；`plugin` 为当前插件信息，`refresh` 在扩展修改后刷新。完整契约见 [外部数据源插件安装](external-data-source-packages.md)。

新增插槽前必须有真实用例，并同时定义 context 类型、异常隔离和测试；不能只在类型表中预留名字。

#### 个股详情扩展契约

| 插槽 | 入口与用途 | 挂载时机 |
| --- | --- | --- |
| `stock-preview.tabs` | 顶栏标签，适合全宽研究页 | 选中时挂载，离开时卸载。弹窗内切股会保留标签选中状态，为新证券重新挂载组件。重新打开时使用默认主周期。 |
| `stock-preview.side-panels` | K 线视图顶栏的「副面板」菜单，适合与主图并排对照 | 选中并展开时挂载。收起副面板、切到其他内容或离开 K 线视图时卸载。切股会为新证券重新挂载。 |
| `stock-preview.footer` | 内置 K 线或分时视图底部，适合简短摘要和入口 | 在内置视图中按注册顺序显示所有注册项，切股或切周期时更新 props。切到扩展标签时卸载。 |

三个插槽都接收证券完整代码 `symbol: string` 和简称 `name: string | null`。顶部标签与副面板还接收可选的 `strategyDate?: string`，表示策略结果的交易日。底部插槽另外接收 `view: 'daily' | 'intraday'` 和可选的 `periodId?: string`。`daily` 涵盖所有 K 线周期，具体周期从 `periodId` 读取，例如 `m15` 或 `weekly`。

副面板专有字段由 [StockPreviewSidePanelContext](../frontend/src/extensions/types.ts) 定义。

| 字段 | 含义 |
| --- | --- |
| `apiVersion: 1` | 副面板上下文版本。顶部标签和底部插槽使用各自的参数类型。 |
| `selectedDate: string \| null` | 北京时间交易日，格式为 `YYYY-MM-DD`。优先使用主图点选日期，其次为策略日，再其次是主图最新交易日。行情还未就绪且无策略日时可为 `null`。 |
| `linkedPrice: number \| null` | 主图悬停的价格，用于副面板的横向参考线。光标离开时为 `null`。 |
| `onPriceHover(price: number \| null)` | 将副面板的悬停价格传回主图，离开时传 `null`。 |
| `height: number`、`compact: true` | 宿主建议的像素高度和紧凑布局提示。副面板按实际容器宽度排版。 |

顶部标签和副面板的 `label` 必须非空。同一组件可用相同的 `id` 和 `label` 注册到两个插槽。列表按 `order` 升序排列，省略时为 100，同序按 `id` 排列。`id` 由小写字母和数字组成，可用点、下划线或连字符分隔。副面板的默认选择按该槽位的 `id` 保存，发布升级时应保持它稳定。

#### 给个股详情添加一个标签

在源码扩展 `frontend/src/custom/<namespace>/extension.tsx` 的 `slots` 数组加入以下注册项，把 `StockResearchTab` 换成自己的 React 组件。也可复制[完整示例](../frontend/src/custom/_template/extension.tsx.example)到该路径并重新构建，从个股详情顶栏打开「个股研究」。

```tsx
{
  name: 'stock-preview.tabs',
  id: 'company-stock-research',
  label: '个股研究',
  order: 100,
  component: StockResearchTab,
}
```

#### 给个股详情添加一个副面板

将同一个组件再注册到 `stock-preview.side-panels`。组件以 `StockPreviewTabContext` 为公共参数，并将它需要的副面板字段声明为可选。[源码模板](../frontend/src/custom/_template/extension.tsx.example)演示了同一组件如何同时挂在两个位置。

```tsx
{
  name: 'stock-preview.side-panels',
  id: 'company-stock-research',
  label: '个股研究',
  order: 100,
  component: StockResearchTab,
}
```

重新构建后打开个股详情的 K 线视图，在顶栏「副面板」的下拉菜单中选择「个股研究」。收起时也可以直接选择，选择后会展开。运行时包可参考 [Page Pack 个股详情插槽示例](page-sdk.md#给个股详情添加运行时插槽)，通过「设置 → 导入与备份」上传。

副面板偏好写入 `stock_preview_periods` 并随偏好备份。`side_intraday` 决定默认展开方式，默认仅在日 K 展开。`side_panel` 接受周期 ID、`auto` 或 `extension:<插槽实现 ID>`，默认为 `intraday`。以上例为准，保存值为 `extension:company-stock-research`。`side_indicator_mode` 支持 `compact`（默认均线和成交量）和 `custom`（自定义指标）。`side_auto_pairs` 可提供主副周期 ID 映射，缺省时使用内置规则。扩展暂时缺失时显示分时，保存的扩展 ID 在重新安装后可继续使用。

验收时点选主图蜡烛、切股、收起再展开，并在窄窗口查看布局。扩展按当前 `symbol` 和 `selectedDate` 请求自己的数据，处理缺省日期和空结果，离开时清理监听器及定时器。宿主会在对应插槽内显示渲染失败的扩展 ID。

### 3.3 当前路由与导航契约

完整页面通过注册表接入：

```tsx
const extension: FrontendExtension = {
  id: 'company.risk',
  apiVersion: 1,
  routes: [
    { id: 'company-risk', path: '/company/risk', component: CompanyRiskPage },
  ],
  navigation: [
    {
      id: 'company-risk',
      routeId: 'company-risk',
      label: '风险分析',
      icon: ShieldCheck,
      order: 500,
    },
  ],
}
```

路由注册与菜单注册已经解耦：页面可以存在但不显示在菜单中；菜单只能引用同一扩展内的已注册路由。首版只支持静态绝对路径。扩展路由不得覆盖核心或其他扩展路径，冲突时只禁用该扩展并输出明确错误。

用户可在「设置 → 页面管理 → 菜单与页面」将内置、分析及扩展导航归入一级分类，扩展清单仍沿用上面的 v1 契约，无需声明 `parentId` 或修改路由。宿主用实际路由路径作为页面 ID（声明式分析页统一为 `/analysis/<id>`），显示名称和图标仍来自原注册项。

设置始终位于侧栏底部固定入口；宿主读取旧布局时忽略已有的 `/settings` 页面引用，保留其他页面的顺序和归属。

侧栏与菜单管理页共用[默认分组](../frontend/src/lib/navLayout.ts)。只按指定的内置页面和官方扩展路径归类，不能按 EXT 标签把所有扩展自动移入分类。无布局和排序时按默认顺序排列。读取已保存的布局或 `nav_order` 时，先兼容旧路径和排序，再按各组首个成员的位置归类。跳过 `nav_hidden` 中的页面、离线记录和已分组页面，侧栏显示时仍过滤隐藏或停用的页面。读取时不写回偏好。

已有分类时，顶层的指数、因子和项目自带 EXT 仍按同一规则归类。按侧栏顺序查找去掉首尾空白后名称相同的第一个分类，保留其 ID、位置和已有成员，按原顺序追加符合条件的页面。若没有同名组且默认 ID 已被改名的分类占用，跳过该类。手动移回顶层、解散分类或恢复平铺后，对应顶层页面可带 `keep_top_level: true`，阻止再次自动归类。移入分类后清除此标记。旧版平铺记录没有保存操作历史，无法区分只做排序和曾解散全部分类。

布局持久化字段为 `preferences.nav_layout`：`{v: 1, items: [...]}`，顶层项为 `{type: 'page', id: '/path'}` 或 `{type: 'group', id: 'group:<id>', label, children: [{type: 'page', id: '/path'}]}`。分类不能嵌套，看板固定在顶层首位，同一页面不能重复；保存接口为 `PUT /api/settings/preferences/nav-layout`，提交 `nav_layout` 和可选的 `nav_hidden`。归属、顺序与隐藏项统一原子保存，并同步平铺 `nav_order` 供旧版本回退；更高布局版本拒绝覆盖。无新布局时兼容原有 `nav_order`、`nav_hidden` 和分析页裸 ID。暂时不可用的页面引用保留在配置中，侧栏只显示已注册且可见的页面；新建的空分类保留显示，包含页面但其全部隐藏或不可用的分类暂不显示。

完整前端模板位于 [`frontend/src/custom/_template/extension.tsx.example`](../frontend/src/custom/_template/extension.tsx.example)。

较大的页面应让 `extension.tsx` 只保留路由、导航与轻量组件，使用 `React.lazy(() => import('./Page').then(m => ({ default: m.Page })))` 注册页面组件；路由宿主已有 `Suspense`。源码模块并发加载、按路径排序注册，冲突处理顺序不变。运行时页面插件清单与各脚本均有加载超时，单个脚本失败只禁用该扩展；契约仍为 v1。

### 3.4 前端禁止事项

- 不直接在多个组件中拼接后端 URL，统一使用 `frontend/src/lib/api.ts` 或未来公开客户端。
- 不自行创建与现有 TanStack Query 重复的缓存；查询键仍由 `queryKeys.ts` 集中管理。
- 不用插槽绕过权限、数据口径或表单校验。
- 不通过 DOM 查询、全局事件或 monkey patch 修改核心组件。
- 不把整个核心页面复制到二开目录后长期独立维护。

### 3.5 调用宿主个股详情

```tsx
import { openStockPreview } from '@/extensions/stockPreview'

function StockLink() {
  return <button onClick={() => openStockPreview({
    symbol: '159558.SZ',
    navList: [{ symbol: '159558.SZ' }, { symbol: '605365.SH' }],
  })}>查看详情</button>
}
```

`symbol` 使用完整交易所后缀；`name` 与 `navList` 可选，返回 `boolean` 表示请求是否接受。
运行时 JS/TSX 页面包改用 `ctx.ui?.openStockPreview(...)`，关闭方法为 `ctx.ui?.closeStockPreview()`。
通过源码导入编译的扩展也可保留上述公开 import，入口会转发给宿主，不会把另一套弹窗状态编入产物。

这是新增公共前端能力：消费方按 L2 使用，宿主通过 `Layout` 单点挂载 `StockPreviewHost` 作最小接线，不新增后端 API 或插槽注册系统。
连续调用复用当前窗口的公共弹窗，宿主换页或退出应用外壳清空请求；日K、分时、键盘切股和关闭清理沿用既有组件。
已有页面自己的 `StockPreviewDialog` 调用不迁移，原查询键、缓存、数据源路由和用户数据不变。
契约与旧宿主能力检测见 [Page Pack SDK](page-sdk.md#调用个股详情)。

## 4. 后端扩展规范

### 4.1 使用小粒度继承

后端允许二开类继承稳定、职责单一的抽象基类，再通过注册表或依赖注入接入。不要继承并覆盖大型编排服务。

二次开发可使用以下已实现的接入点。

- `NotificationFormatter` 在监控规则完成评估后统一调整通知文案，沿用现有事件结构和触发语义。
- `FeishuCardFormatter` 仅处理已勾选飞书渠道的监控告警。由 `registrar.register_feishu_card_formatter(implementation_id, formatter)` 注册，在投递线程中调用。`format_card(event, context)` 接收告警和含 `data_dir` 的只读上下文，返回飞书卡片字典或 `None`。第一个返回卡片的扩展决定排版。全体跳过或格式化失败时沿用默认飞书文案。
- 自定义仓位策略通过用户定义中的 `compute(ctx)` 函数按建仓日计算资金权重和预算。契约见 `app/backtest/position_sizing.py`。

下列是可能适合的小粒度接口，但目前没有实现，不能直接导入：

- `CandidateFilter`：候选池过滤。
- `ScoringPolicy`：评分计算。
- `RiskPolicy`：风险约束。
- `StrategyProvider`：策略发现。
- `MonitorConditionEvaluator`：自定义监控条件。
- `BacktestCostModel`：手续费和滑点模型。

不适合作为公共继承点的核心类：

- `StrategyEngine`。
- `BacktestEngine`。
- `ScreenerService`。
- `StrategyMonitorService`。
- `DataStore` 和仓库实现。
- FastAPI 主应用及生命周期函数。

这些类管理流程、缓存、并发或生命周期。覆盖其中的内部方法会让上游调整执行顺序后产生难以发现的语义错误。

### 4.2 当前基类与注册契约

后端模块从 `app.extensions` 导入稳定契约：

```python
from app.extensions import (
    BACKEND_EXTENSION_API_VERSION,
    BackendExtensionRegistrar,
    NotificationFormatContext,
    NotificationFormatter,
)

EXTENSION_ID = 'company.notice'
EXTENSION_API_VERSION = BACKEND_EXTENSION_API_VERSION


class CompanyNotificationFormatter(NotificationFormatter):
    def format_message(self, event: dict, context: NotificationFormatContext) -> str:
        return f"[公司规则] {event.get('message', '')}".strip()


def setup(registrar: BackendExtensionRegistrar) -> None:
    registrar.register_notification_formatter(
        'company.notification',
        CompanyNotificationFormatter(),
    )
```

同一个 `setup` 可以通过 `registrar.include_router(router)` 注册独立 FastAPI 路由。核心路由冲突、重复 ID 或契约版本不匹配时，该扩展整体不注册，不留下半注册状态。

核心数据层初始化完成后，可选的 `startup(context: ExtensionContext)` 会收到数据目录和只读仓库协议。启动钩子失败只记录错误，不阻止主程序启动。

完整后端模板位于 [`backend/app/custom/_template.py.example`](../backend/app/custom/_template.py.example)。

### 4.3 后端契约要求

- 上下文优先使用不可变 `dataclass` 或 `Protocol`，不向扩展暴露整个 `app.state`。
- 抽象方法参数、返回值、单位、空值和异常行为必须有文档及契约测试。
- 注册 ID 全局唯一；重复注册默认拒绝，不允许静默覆盖官方实现。
- 默认实现必须存在。没有启用二开实现时，核心行为与当前版本一致。
- 单个可选实现加载失败时应禁用自身；金融结果无法可靠计算时必须 fail-closed。
- 注册表在启动完成后冻结，实时线程中不得动态替换实现。
- 破坏性契约变化必须提升 `api_version`，旧版本至少保留一个大版本的兼容期。

### 4.4 继承与组合的边界

继承只用于表达稳定的“是一种策略实现”关系。需要同时组合过滤、评分、通知等能力时，分别注册多个小实现，不创建拥有大量可选方法的万能基类。

优先组合的场景：

- 一个服务需要多个独立规则。
- 行为需要按资产类型或运行上下文选择。
- 扩展只需要装饰默认结果，而不是完全替换算法。
- 依赖缓存、仓库或通知服务，需要通过明确构造参数注入。

### 4.5 复用核心 AI 工具调用

其他扩展通过已有公共函数调用 AI 工具循环，不需要启用 AI 助手扩展：

```python
from app.services.ai_provider import generate_ai_text_with_tools, supports_ai_tools

async def execute_tool(name: str, args: dict) -> dict:
    # 调用方负责校验参数、限制可用工具及处理权限和动作确认。
    if name != "lookup_local_status":
        return {"ok": False, "error": "未知工具"}
    return {"ok": True, "result": {"status": "ready"}}

async def query_status() -> list[dict]:
    if not supports_ai_tools():
        raise RuntimeError("当前 AI 接入不支持工具调用")
    return await generate_ai_text_with_tools(
        [{"role": "user", "content": "查询本地状态"}],
        [{"type": "function", "function": {
            "name": "lookup_local_status",
            "description": "读取扩展的本地状态",
            "parameters": {"type": "object", "properties": {}},
        }}],
        execute_tool=execute_tool,
        max_rounds=4,
    )
```

返回值为完整消息列表，保留 `assistant.tool_calls`、`tool_call_id` 与工具返回值；最后一条消息不保证是正文（轮次预算用尽时可能停在工具结果），调用方须检查是否得到最终答案。`supports_ai_tools` 只描述当前适配器的协议能力，模型或 CLI 不兼容时仍会明确报错。工具实际执行始终交给注入的回调；该接口不会替扩展授权动作，也不会自动发布策略或把无效工具响应当成成功。

### 4.6 源码部署使用独立的本机策略库

默认不加载外部代码。源码部署可将 `TSP_STRATEGY_LIBRARY` 指向项目目录以外、由当前用户独占维护的绝对路径。设为空字符串可显式关闭。也可使用 `app.strategy_library.library_config()` 返回的当前工作区专属配置文件，内容为只含 `root` 字段的 JSON 对象。配置应保存在用户配置目录，权限设为仅本人读写。

- `data/strategies/custom/` 中的策略沿用原有安全检查和策略 ID。行情、用户参数和运行记录仍由 TSP 管理。主进程和回测子进程共用目录解析函数。
- `backend/app/custom/` 使用后端扩展约定。它有完整的 Python 权限，仅放本人审查过的代码。禁止将下载或导入目录指定为策略库。可选的 `_strategy_provider.py` 属于本机源码适配接口，不能通过上传接口安装。修改扩展需重启进程。
- 本机策略的源码下载与策略包导出关闭。包含这类子策略的组合也不能导出。个人配置备份和历史回测仍属于本机数据。
- 运行 `python3 scripts/check_distribution.py --sources frontend/dist` 检查源码与已构建的静态资源。也可传入待发布的 ZIP 或 wheel。构建机可通过 `TSP_DISTRIBUTION_RULES` 指定独立的保护规则文件。使用工作区配置时，检查器还会读取库根目录的 `protection.json`。规则包含 `tokens`、`paths`、`blobs` 三个数组，分别保存敏感标记、路径和 Git 对象指纹。规则和本机策略库都不能加入版本控制或镜像。
- 桌面打包阶段关闭外部发现，并检查实际模块来源。未配置本机规则的全新构建机仅检查目录边界、链接与压缩包结构。发布前在持有保护规则的机器上再检查一次。

## 5. 直接修改源码

扩展点不是限制。核心流程必须变化时允许直接修改源码，但要把升级成本显式管理。

### 5.1 修改要求

- 一个提交只包含一个二开目的，不混入格式化、依赖升级和无关重构。
- 优先新增独立模块，再对核心入口做最小接线。
- 修改公共契约时同时更新后端模型、前端类型、调用方和测试。
- 修改数据写入时列出持久化、内存缓存、版本、SSE 和前端查询失效链路。
- 保留旧配置和旧数据读取能力；必须迁移时提供幂等迁移和回滚说明。
- 在 PR 描述中标记被修改的核心热点及未来合并上游时的复核点。

### 5.2 高冲突热点

以下文件集中管理启动、路由或公共契约，直接修改时需要重点复核：

```text
backend/app/main.py
backend/app/strategy/engine.py
backend/app/backtest/engine.py
frontend/src/router.tsx
frontend/src/components/Layout.tsx
frontend/src/lib/api.ts
frontend/src/lib/queryKeys.ts
```

高冲突不代表禁止修改，而是要求改动更小、测试更完整。若多个二开需求反复修改同一热点，应把共同接线能力提升为正式插槽或策略接口。

## 6. AI 开发工作流

AI 必须按以下顺序工作：

1. 完整阅读 `AGENTS.md`、`CONTRIBUTING.md` 和本文。
2. 检查 `git status`，保留工作区已有修改。
3. 搜索目标调用链、相邻实现、现有扩展点和测试。
4. 明确需求属于 L1、L2 还是 L3，并说明选择依据。
5. 判断目标插槽或后端基类是否真实存在，不依据本文示例虚构代码。
6. 写出最小改动计划和完成标准。
7. 先补能证明行为的测试，再实施必要改动。
8. 执行对应验证矩阵，检查最终 diff 和兼容性。

### 扩展数据与供应商接入

TSP 现有外置数据源继续使用 `plugin.yaml` 和原有 Provider 接口。AI 可参考[数据源开发](plugin-development.md)、[声明式数据源](custom-data-source.md)和[外置插件安装](external-data-source-packages.md)，根据供应商的字段、单位、时间和分页规则生成配置，再用设置页面试拉和原接口核对结果。

独立数据引擎使用 `tivelo-data` 库或命令行采集、发布和读取数据。已有 TSP 数据源与独立引擎可分别接入同一家供应商，凭据沿用各自的配置入口。扩展表可先按原工作台方式写入，再按需固定为历史研究输入。[数据引擎接口和示例](../packages/tivelo-data/README.md) · [同源双端示例](../examples/dual-host-data-source/README.md)

独立回测通过 `tivelo-backtest` 接收准备好的数据和策略。接入前复权或后复权时，应明确数据价格口径、因子和锚点，并用固定样本核对回测结果。

当前源码锁定 Tivelo Backtest 0.1.0a9。日线候选的文本排序由引擎统一处理。TSP 按策略净值区间读取上证指数收盘价，调用引擎的 `SimResult.attach_benchmark` 获取基准曲线和统计结果，页面和导出直接读取 `stats`。

分钟回测使用 `tivelo_backtest.legacy.minute_strategy.run_minute_backtest`。TSP 提供逐日行情、选股回调、市场规则、限价参数和证据记录。引擎控制历史窗口、确认成交、执行仓位或全量模拟。动态复权把同一个已授权的价格视图传给引擎，盘中使用原价，历史价格按交易日换算。

本地联合开发时，使用与 TSP 后端操作系统和处理器架构匹配的引擎 wheel。标准 CPython 3.11 至 3.14 可复用同一份 `cp311-abi3` 安装包。在 `backend` 目录同步依赖，再用 `uv pip install --no-deps --python .venv <wheel 路径>` 安装本机构建，执行 `uv pip check --python .venv` 检查依赖。运行时使用 `uv run --no-sync`，避免覆盖本机构建。通过回测报告中的 `runtime.tivelo_backtest` 核对实际版本。TSP 运行时不依赖引擎源码目录。

使用已发布版本时，按[部署指南](deployment.md)同步。新增 Python 版本支持时，先验证引擎安装包、后端依赖和回测，再调整 `requires-python`、启动器支持范围和持续集成测试。

从工作台的管理会话提交引擎研究任务时，AI 可先读取 `GET /api/engine-jobs/schema`，再调用 `POST /api/engine-jobs/preview` 检查输入，最后通过 `POST /api/engine-jobs` 提交。任务状态和结果通过相同前缀的任务接口读取。归档研究通过价格视图指定口径，使用已授权的动态复权视图时须提供匹配的归档和快照。[引擎研究使用说明](engine-platform/workbench-research-jobs.md#使用现有归档切换价格口径)

普通策略回测通过 `price_basis="dynamic"` 调用启用且已授权的 Tivelo Pro 0.1.0a2 或更高版本，使用工作台保存的原始日线和除权数据。[动态复权使用流程](engine-platform/workbench-research-jobs.md#动态复权扩展)

测试数据源时同时覆盖正常数据、空响应、来源失败和单位转换。真实凭据由用户通过现有配置填写，示例和测试使用脱敏数据。

### 6.1 可直接使用的任务模板

```text
请在 Tick Stock Panel 当前仓库中实现：[具体需求]。

开始前完整阅读 AGENTS.md、CONTRIBUTING.md 和
docs/secondary-development.md，并先检查 git status、真实调用链和现有测试。

约束：
1. 先判断现有功能能否复用，并将方案归类为 L1/L2/L3。
2. 前端优先使用已经存在的受控插槽、路由或导航注册；后端优先使用已经存在的
   小粒度抽象基类和注册机制。必须用搜索和测试证明接口真实存在，不能根据设计文档
   虚构 API。
3. 若扩展点尚未实现，先说明最小可行方案；只有该需求确实需要时才新增扩展点。
4. 允许直接修改源码，但保持改动最小，不复制完整页面或核心服务。
5. 复用现有 API、数据仓库、缓存、查询键、组件和领域口径，不创建第二套逻辑。
6. 保持历史配置和数据兼容，扩展失败不能破坏未启用扩展的主流程。
7. 不覆盖已有修改，不提交、不推送，除非我单独确认。

完成后请列出：
- 方案分级及原因；
- 修改文件和关键契约；
- 对缓存、数据、API 和升级兼容性的影响；
- 实际执行的测试、构建和结果；
- 仍需人工确认的风险。
```

### 6.2 让 AI 设计扩展点的模板

```text
请只设计并评审以下二次开发需求的扩展边界，暂不修改代码：[具体需求]。

请基于当前仓库真实调用链回答：
1. 现有能力是否已经可以实现；
2. 前端应使用局部插槽、路由注册还是直接改源码；
3. 后端应使用哪个小粒度策略接口，为什么不继承大型核心服务；
4. 最小 context/Protocol 应包含哪些字段；
5. 默认实现、失败隔离、契约版本和测试如何设计；
6. 哪些抽象属于当前不需要的过度设计。

不要假设本文中的目标 API 已经实现，请给出代码证据和文件位置。
```

## 7. 验证矩阵

除 `CONTRIBUTING.md` 的通用要求外，二开还应按接入方式验证：

| 改动 | 最低验证 |
| --- | --- |
| 前端插槽 | 无注册、单注册、多注册排序、异常隔离、窄屏、前端构建 |
| 路由/导航注册 | 路径冲突、隐藏页面、无权限、直接刷新、未知路由 |
| 后端策略实现 | 默认实现、二开实现、重复 ID、版本不兼容、加载失败隔离 |
| 配置或契约变化 | 旧字段缺失、未知字段、更高版本拒写、迁移幂等 |
| 直接修改核心 | 受影响模块完整回归、缓存失效、历史配置、前后端联调 |

常用命令：

```bash
cd backend
uv run --frozen pytest tests/path/to/test_x.py -q
uv run --frozen ruff check app/path.py tests/path.py

cd ../frontend
pnpm build

cd ..
git diff --check
git status --short --branch
```

不得把“扩展已加载”当作业务验证。测试必须断言真实过滤结果、评分、路由输出、界面状态或失败隔离行为。

## 8. 版本与升级约定

- 二开分支应记录开始开发时的上游 Git Tag 或 commit，不能只写“基于 v0.x”。
- 正式发布使用不可变 Tag；二开升级优先合并 Tag，而不是持续变化的开发分支头。
- 公共插槽和后端扩展接口使用独立的 `api_version`，不要直接等同应用版本。
- 同一 `api_version` 内只做向后兼容的字段新增；删除、改名或改变语义必须提升主版本。
- 废弃字段先标记并保留兼容读取，至少跨一个大版本后再移除。
- 升级后必须重新运行二开契约测试，不能只依赖 Git 显示“无冲突”。

直接修改核心源码的二开分支可在升级前运行只读预检：

```bash
python3 scripts/upgrade_check.py <目标Tag或分支>
```

脚本不会执行 merge、修改索引或工作区。它会报告共同基线、双方修改的同一文件以及 Git 三方预演可识别的文本冲突。未提交内容不会进入预演，因此正式评估前应先提交到临时二开分支。

### 8.1 安装包升级保护（非 Git 用户）

桌面安装包与 Docker 镜像的发布携带程序文件清单（`app/upgrade_manifest.json`，构建时生成）。macOS 的清单覆盖 `TSP.app/Contents/Resources` 中的程序资源，包括扩展源码、策略提示词和前端文件。后端每次启动会扫描程序目录并与清单对比，把用户「修改/新增」的程序文件备份到 `data/upgrade_guard/snapshots/`。**自动快照只保留最近一次成功备份**：先完整写入新副本，再原子更新状态指向新副本，最后删除旧副本。复制、报告生成或状态写入失败时保留上一份完整备份，不推进版本记录，可修复问题后重新扫描。旧版 `live/` 目录会在首次成功备份后迁入此机制。

检测到版本变化（上次运行版本 ≠ 当前版本）时生成升级对比报告，在「设置 → 系统设置 → 升级保护」展示：

- **可恢复**：用户改过、新版没动 → 升级时被覆盖，可一键恢复；
- **需手工合并**：用户与新版都改过 → 用户版本归档在 `data/upgrade_guard/reports/<报告>/files/`，磁盘上是新版文件，对照手动合并；
- **已一致**：新版内容与用户修改后的内容相同；
- **新增文件可恢复**：用户新建的文件新版没有（如更换 Docker 镜像）。

守卫不自动合并代码（自动改写程序文件风险不可控）。修改程序文件后重启或点「重新扫描」即可刷新常备备份；源码运行（无清单）时功能自动停用，Git 工作流仍以 `upgrade_check.py` 预检为准。

升级报告及其文件归档也只保留最近一份，新报告和快照成功提交后清理更早的自动归档；普通重扫或点击「知道了」不会删除最近一份升级归档。中断写入遗留的自动副本会在下一次成功扫描后清理，清理失败时接口会报错并保留已提交的完整快照，之后可重扫。此保留策略仅作用于 `data/upgrade_guard/`，不清理手动导出的配置 ZIP 或其他备份目录。

## 9. 完成检查表

- [ ] 已确认需求属于 L1、L2 或 L3。
- [ ] 已证明使用的插槽、基类和注册 API 在当前代码中真实存在。
- [ ] 没有复制已有数据读取、缓存、API 客户端或完整核心页面。
- [ ] 前端扩展只获得必要 context，后端没有继承大型编排服务。
- [ ] 默认实现和未启用二开时的行为保持不变。
- [ ] 重复注册、加载失败、版本不兼容和空数据均有明确行为。
- [ ] 历史配置、策略和用户数据仍可读取。
- [ ] 已执行适用的测试、构建、Ruff 和 `git diff --check`。
- [ ] 最终说明包含升级风险和未来合并上游时的复核点。

## 10. 后续扩展原则

统一注册基础设施已经完成。后续只按真实业务需求增加能力：

1. 页面需要局部定制时，在真实位置增加一个类型化插槽及测试。
2. 后端业务规则需要替换时，从该调用链提取一个小粒度接口、默认实现和契约测试。
3. 不继承大型编排服务，不暴露整个 `app.state`，不复制核心流程。
4. 只有出现需要持久化的二开配置后，再增加 schema 迁移注册表。
5. 需要升级直接修改源码的分支时，使用 `scripts/upgrade_check.py` 预检，再执行真实合并和回归。

这种顺序遵循 KISS 和 YAGNI：先解决已经存在的升级冲突，不提前建设完整插件平台，也不阻止开发者在必要时直接修改源码。
