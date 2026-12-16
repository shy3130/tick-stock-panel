# 页面插件开发指南 (Page Pack SDK v1)

页面插件是运行时加载的单文件 ES 模块，例如 `extension.js`。在「设置 → 导入与备份」上传并刷新后，插件可注册完整页面，也可挂载到个股详情等受控插槽。完整页面支持在菜单设置里排序和隐藏。宿主无需重新构建。

## 快速开始

```bash
cp -r frontend/page-pack-template my-pack && cd my-pack
pnpm install && pnpm build      # → dist/extension.js
```

打开宿主「设置 → 导入与备份」→ 选择 `dist/extension.js` → 预览页面标识（字母/数字/下划线）、确认来源及同名替换 → 导入并校验 → 刷新页面。

### 导入源码或产物

单文件 `.tsx` 或项目内源码页面也可从统一入口导入。当前部署须能解析源码依赖并找到 esbuild；源码编译成功后产物仍按 Page Pack v1 契约校验。源码清单中的受控插槽由项目构建加载，导入为页面包时只保留能挂载的页面能力。现成 `extension.js` 用同一入口预览，刷新后验证页面与菜单。[统一导入的兼容范围](./extension-packages.md#导入与管理)

## 产物契约 (apiVersion 1)

产物必须 `export default` 一个清单对象：

```tsx
const extension = {
  id: 'demo.hello',            // 带命名空间且全局唯一; 冲突时整个包被拒
  apiVersion: 1 as const,
  // routes + navigation 与 slots 至少提供一个；支持纯插槽扩展（不占侧栏菜单）
  routes: [{
    id: 'hello',
    path: '/demo-hello',       // 非根绝对路径、静态(不支持 :param/通配), 不得覆盖核心或已有页面
    mount: (el, ctx) => {      // 渲染进容器; 返回清理函数(可选)
      const root = createRoot(el)
      root.render(<HelloPage />)
      return () => root.unmount()
    },
  }],
  navigation: [{
    id: 'hello', routeId: 'hello', label: '页面插件演示', icon: 'Sparkles',
  }],
  slots: [{                    // 可选：免重建挂载到宿主开放插槽（如 abnormal.auction.extra / stock-preview.tabs）
    name: 'abnormal.auction.extra',
    id: 'hello-card',
    order: 20,
    mount: (el, ctx, props) => {
      el.textContent = '运行时插槽卡片'
      return {
        update: (_nextProps) => {}, // 可选：插槽 props 变化时就地更新
        unmount: () => { el.textContent = '' },
      }
    },
  }],
}
export default extension
```

校验与冲突规则由宿主注册表统一执行（与源码级扩展 `frontend/src/custom/` 同一机制）；上传时即时试载校验，启动时再次校验，失败会停用该包并在面板显示原因。

### 给个股详情添加运行时插槽

下面的例子只注册副面板。将代码保存为 `demo_stock_panel.js`，通过「设置 → 导入与备份」上传并刷新。打开个股详情的 K 线视图，在顶栏「副面板」选择「日期对照」。点选另一根主图蜡烛时，示例会更新参考交易日。

```js
export default {
  id: 'demo.stock-panel',
  apiVersion: 1,
  slots: [{
    name: 'stock-preview.side-panels',
    id: 'demo-stock-date',
    label: '日期对照',
    mount(el, _ctx, props) {
      const readout = document.createElement('p')
      readout.style.padding = '12px'
      el.appendChild(readout)

      function update(nextProps) {
        const { symbol, name, selectedDate, linkedPrice } = nextProps
        const stock = name ? `${name} ${symbol}` : symbol
        const price = linkedPrice == null ? '' : ` · 主图价 ${linkedPrice}`
        readout.textContent = `${stock} · ${selectedDate ?? '等待主图行情'}${price}`
      }

      update(props)
      return {
        update,
        unmount() {
          readout.remove()
        },
      }
    },
  }],
}
```

`mount(el, ctx, props)` 接收插槽容器、宿主能力桥和当前个股参数。提供 `update(nextProps)` 可在联动日期或悬停价格变化时原地更新。省略 `update` 时，宿主调用清理函数后重新挂载。异步行情请求按 `symbol` 和 `selectedDate` 管理，悬停价格变化时只更新显示。

`stock-preview.tabs` 和 `stock-preview.footer` 也支持相同的 `mount` 写法。顶部标签与副面板要求提供非空 `label`，底部插槽在内置图表视图下方显示。查看[三个插槽的入参和挂载时机](secondary-development.md#个股详情扩展契约)。

纯插槽包的使用入口在个股详情，安装列表以包 ID 显示。包含 `stock-preview.side-panels` 的包需要支持该插槽的宿主。若需兼容早期宿主，可发布仅注册顶部标签的版本。导入校验或刷新后找不到入口时，可在「已安装扩展」查看错误。

## 能力桥 ctx

页面插件**自包含**（React 等依赖由模板打进产物，与宿主不共享模块实例），宿主能力经 `ctx` 暴露：

| 能力 | 说明 |
| --- | --- |
| `ctx.api` | 宿主完整 API 封装（同源 fetch、自动携带登录态、统一错误处理；含 `extDataList`/`extDataRows`/`extDataSeries`/`extDataCollectors` 与跨扩展调用 `extensionRequest(extId, path)`） |
| `ctx.QK` | 集中查询键（若你自行使用 TanStack Query 可作 key 规范） |
| `ctx.cn` | 样式类合并工具（clsx + tailwind-merge） |
| `ctx.format` | 数值/日期格式化工具集 |
| `ctx.ui?.openStockPreview(options)` | 打开宿主个股详情，复用日K、分时、自选、监控等原有操作 |
| `ctx.ui?.closeStockPreview()` | 关闭公共个股详情弹窗 |

**禁止** import 宿主内部模块（`@/lib/...` 等别名在产物构建中不可解析）；数据请求一律经 `ctx.api`，不得自行拼后端 URL 绕过封装。

### 调用个股详情

运行时页面不需要自己挂图表组件，也不把宿主图表引擎打进页面包。在 `mount(el, ctx)` 中使用能力桥：

```ts
const items = [
  { symbol: '159558.SZ', name: '半导体设备ETF易方达' },
  { symbol: '605365.SH', name: '立达信' },
]

button.onclick = () => {
  const opened = ctx.ui?.openStockPreview({
    symbol: items[0].symbol,
    name: items[0].name,
    navList: items,
  })
  // false：参数无效；undefined：旧宿主尚未提供 ui 能力。
  if (!opened) status.textContent = '请检查完整代码，并确认宿主支持个股详情调用'
}
// 需要主动关闭时：ctx.ui?.closeStockPreview()
```

`symbol` 必填，使用六位数字加 `.SH`、`.SZ` 或 `.BJ` 的完整代码，股票、ETF、指数复用宿主的资产路由；不会按数字猜市场或资产类型。首尾空白和大小写会归一化。
`name` 可省略或为 `null`。`navList` 可省略；传入当前列表后，标的在列表中且至少有两个有效标的时，启用原来的前后切股按钮和方向键。
列表会复制、过滤无效项并按代码去重，保留调用方顺序。

公共入口在当前窗口复用一个弹窗，连续调用更新当前标的，不叠加弹窗；未传入新列表时不沿用上一次列表。
关闭仍使用原来的退出动画和查询清理，宿主路由切换或退出应用外壳会清空请求；不会新增独立行情缓存、轮询或后台任务。
`ui` 是 v1 的可选新增能力，旧页面包无需修改；新页面在旧宿主运行时应先检测 `ctx.ui`。

源码扩展（随宿主构建或通过源码导入编译）可使用公开入口：

```tsx
import { openStockPreview, closeStockPreview } from '@/extensions/stockPreview'

<button onClick={() => openStockPreview({ symbol: '159558.SZ' })}>查看详情</button>
```

该公开模块只转发到宿主能力桥，不携带独立弹窗状态；源码编译为自包含页面后仍打开宿主弹窗。
宿主尚未提供该能力时，公开函数返回 `false`，关闭函数可安全调用。
手工维护的 Page Pack 工程继续使用 `ctx.ui`，不要导入宿主内部组件或复制其查询逻辑。

## 图标白名单

`navigation[].icon` 按名称解析，白名单：`Activity BarChart3 Bell BookOpen Brain Calendar Database Globe LineChart PieChart Shield Sparkles Star Table TrendingUp Zap`（缺省 `Sparkles`）。需要扩充时在 `frontend/src/extensions/runtime.tsx` 的 `ICON_ALLOWLIST` 增补。

## 约束与边界

- **样式**：宿主 Tailwind 按需编译，任意类名不保证存在——布局关键样式用内联样式；主题色用宿主 CSS 变量（如 `var(--accent)`）。
- **路由集成**：页面挂在宿主路由容器内（`/你的路径` 可直达、可刷新），但包内不共享宿主 Router 上下文——需要跳转宿主页面时用 `window.location` 或自行包 `MemoryRouter`。
- **生效方式**：上传/启停后**刷新页面生效**（挂载发生在启动引导窗口），不做热插拔。
- **大小**：上限 5MB/包；自包含 React 后典型产物 60–150KB（minify + 可自行加 brotli/gzip 由后端协商）。
- **安全**：页面插件是任意代码，与登录会话同权运行——只上传自己或可信来源的产物；这是单用户产品的既定边界，第三方插件沙箱不在 v1 范围。
- **版本**：宿主升级破坏契约时提升 `apiVersion` 并保留旧版兼容期；产物内 `apiVersion` 不匹配会被明确拒绝。

## 与其他扩展方式的取舍

| 方式 | 适用 | 见 |
| --- | --- | --- |
| 页面插件（运行时产物） | 免重建挂载、独立分发 | 本文档 |
| 源码级扩展 `frontend/src/custom/<ns>/extension.tsx` | 随宿主一起构建维护、可用全部核心模块 | `docs/secondary-development.md` §3 |
| 声明式分析页面（零代码） | 扩展数据 + 模板化列表/分组页 | 设置 → 页面管理 → 扩展页面 |

配套后台扩展可使用 [前后端完整包](extension-packages.md)；单独上传 JS/TSX 只导入前端页面。

## 交给 AI 开发

给出页面路由、要读取的数据、表格列和预期操作。请 AI 先从 `frontend/page-pack-template/src/extension.tsx` 复制最小清单，使用 SDK 暴露的 `ctx`，再打包及检查唯一 ID、路由冲突、读取权限、返回清理函数和刷新后的导航。需要宿主局部插槽时，从 [源码扩展契约](./secondary-development.md#3-前端扩展规范)开始。
