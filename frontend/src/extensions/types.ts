import type { ComponentType, ReactNode } from 'react'
import type { LucideIcon } from 'lucide-react'
import type { IndexQuote, PluginDataSourceItem } from '@/lib/api'
import type { BrandIconProps } from '@/components/BrandIcons'
import type { NavItem } from '@/lib/listNav'

export const FRONTEND_EXTENSION_API_VERSION = 1 as const

export interface StockPreviewTabContext {
  symbol: string
  name: string | null
  /** 从策略结果进入时的交易日。 */
  strategyDate?: string
}

export interface StockPreviewSidePanelContext extends StockPreviewTabContext {
  apiVersion: typeof FRONTEND_EXTENSION_API_VERSION
  selectedDate: string | null
  linkedPrice: number | null
  onPriceHover: (price: number | null) => void
  height: number
  compact: true
}

export interface FrontendSlotContextMap {
  'settings.data-sources.toolbar': {
    refresh: () => void
    selectSource: (name: string) => void
  }
  'settings.data-sources.detail-actions': {
    plugin: PluginDataSourceItem
    refresh: () => void
  }
  'layout.navigation.extra': {
    collapsed: boolean
    pathname: string
  }
  /** 侧栏头部快捷行 (数据源/AI 配置行下方) — 扩展注册快捷入口行, 行内自带顶部发丝线 */
  'layout.header.quick': Record<string, never>
  /** 侧栏「实时行情」指数区 (四大指数列表与按需分时切换) */
  'layout.market.extra': {
    indexes: Array<{
      symbol: string
      name: string
      quote: IndexQuote | null
    }>
    quoteMode: 'none' | 'watchlist' | 'full_market'
    realtimeEnabled: boolean
    isTrading: boolean
    hasMinuteCap: boolean
  }
  /** 设置→系统「界面」区尾部 — 扩展注册系统级开关行 (样式与核心 ToggleRow 同款) */
  'settings.system.section': Record<string, never>
  /** 个股详情顶部标签，选中时在主内容区挂载组件 */
  'stock-preview.tabs': StockPreviewTabContext
  'stock-preview.side-panels': StockPreviewSidePanelContext
  /** 个股详情对话框底部扩展区 (日K/分时图表下方) */
  'stock-preview.footer': {
    symbol: string
    name: string | null
    view: 'daily' | 'intraday'
    periodId?: string
  }
  /** 自选页工具栏扩展区 (按钮行末尾) */
  'watchlist.toolbar': {
    /** 当前筛选/排序后视图中的标的 */
    symbols: string[]
    viewMode: 'table' | 'card'
    selectedGroup: string
    /** 刷新自选增强数据 (扩展修改数据后调用) */
    refresh: () => void
  }
  /** 异动监控 → 竞价异动页扩展区 (盘前风向标下方) */
  'abnormal.auction.extra': {
    onOpenStock: (symbol: string, name?: string, navList?: NavItem[]) => void
  }
}

export type FrontendSlotName = keyof FrontendSlotContextMap

export type FrontendSlotRegistration<K extends FrontendSlotName = FrontendSlotName> = K extends FrontendSlotName ? {
  name: K
  id: string
  order?: number
  component: ComponentType<FrontendSlotContextMap[K]>
} & (K extends 'stock-preview.tabs' | 'stock-preview.side-panels' ? { label: string } : unknown) : never

export interface FrontendExtensionRoute {
  id: string
  path: `/${string}`
  component: ComponentType
}

export interface FrontendExtensionNavigation {
  id: string
  routeId: string
  label: string
  /** lucide 图标或侧栏品牌图标族 (BrandIcons) — 与 Layout NavIcon 同口径 */
  icon: LucideIcon | ((props: BrandIconProps) => ReactNode)
  order?: number
  badge?: string
}

export interface FrontendExtension {
  id: string
  apiVersion: typeof FRONTEND_EXTENSION_API_VERSION
  routes?: FrontendExtensionRoute[]
  navigation?: FrontendExtensionNavigation[]
  slots?: FrontendSlotRegistration[]
}

export interface FrontendExtensionModule {
  default: FrontendExtension
}

export interface FrontendExtensionLoadError {
  source: string
  extensionId?: string
  error: string
}
