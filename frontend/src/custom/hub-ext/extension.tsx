/**
 * 个股下钻页 · data-hub 扩展数据页签 (2026-11-16)。
 * 经已开放插槽 stock-preview.tabs 追加 6 个页签 (契约 apiVersion 1):
 * 组件选中时才挂载 = 惰性取数, 弹窗内切股保留页签 (核心侧行为)。
 * 数据链: 前端 → :3018 /api/hub/* 代理 → data-hub :3022 /api/hub/* → data_hub 域函数。
 */
import { lazy } from 'react'
import type { FrontendExtension } from '@/extensions/types'
import { Landmark } from 'lucide-react'

const MoneyFlowTab = lazy(() => import('./MoneyFlowTab'))
const LhbTab = lazy(() => import('./LhbTab'))
const MarginTab = lazy(() => import('./MarginTab'))
const BlockTradeTab = lazy(() => import('./BlockTradeTab'))
const LockupTab = lazy(() => import('./LockupTab'))
const ReportsTab = lazy(() => import('./ReportsTab'))
const MarketLhbPage = lazy(() => import('./MarketLhbPage').then(m => ({ default: m.MarketLhbPage })))
const MarketLimitUpPage = lazy(() => import('./MarketLimitUpPage').then(m => ({ default: m.MarketLimitUpPage })))

const extension: FrontendExtension = {
  id: 'official.hub-ext',
  apiVersion: 1,
  routes: [
    { id: 'market-lhb', path: '/market-lhb', component: MarketLhbPage },
    { id: 'market-limit-up', path: '/market-limit-up', component: MarketLimitUpPage },
  ],
  navigation: [
    { id: 'market-lhb', routeId: 'market-lhb', label: '龙虎榜', icon: Landmark },
    { id: 'market-limit-up', routeId: 'market-limit-up', label: '打板情绪', icon: Landmark },
  ],
  slots: [
    { name: 'stock-preview.tabs', id: 'hub-ext.money-flow', label: '资金流', order: 110, component: MoneyFlowTab },
    { name: 'stock-preview.tabs', id: 'hub-ext.lhb', label: '龙虎榜', order: 111, component: LhbTab },
    { name: 'stock-preview.tabs', id: 'hub-ext.margin', label: '融资融券', order: 112, component: MarginTab },
    { name: 'stock-preview.tabs', id: 'hub-ext.block-trade', label: '大宗交易', order: 113, component: BlockTradeTab },
    { name: 'stock-preview.tabs', id: 'hub-ext.lockup', label: '解禁', order: 114, component: LockupTab },
    { name: 'stock-preview.tabs', id: 'hub-ext.reports', label: '研报', order: 115, component: ReportsTab },
  ],
}

export default extension
