// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, expect, it, vi } from 'vitest'
import { MarketLhbPage } from './MarketLhbPage'
import extension from './extension'
import { QK } from '@/lib/queryKeys'
import { openStockPreview } from '@/extensions/stockPreview'

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })

const hubLhb = vi.hoisted(() => vi.fn())
vi.mock('@/lib/api', () => ({ api: { hubLhb } }))
vi.mock('@/extensions/stockPreview', () => ({ openStockPreview: vi.fn() }))

const payload = {
  data: {
    date: '2026-11-13',
    total_records: 2,
    stocks: [
      { code: '600519', name: '贵州茅台', reason: '日涨幅偏离值达7%', close: 100,
        change_pct: 5.2, net_buy_wan: 12000, buy_wan: 20000, sell_wan: 8000, turnover_pct: 2.1 },
      { code: '000001', name: '平安银行', reason: '日振幅值达15%', close: 10,
        change_pct: -2.3, net_buy_wan: -3000, buy_wan: 1000, sell_wan: 4000, turnover_pct: 3.2 },
    ],
  },
  error: null,
  meta: { cached: false },
}

function renderPage(data: unknown) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(QK.hubLhb, data)
  const container = document.createElement('div')
  const root = createRoot(container)
  act(() => {
    root.render(
      <QueryClientProvider client={client}>
        <MarketLhbPage />
      </QueryClientProvider>,
    )
  })
  return { container, root, client }
}

afterEach(() => {
  vi.clearAllMocks()
})

it('渲染全市场榜单并在行点击时打开个股预览', async () => {
  const { container, root, client } = renderPage(payload)
  try {
    expect(container.textContent).toContain('贵州茅台')
    expect(container.textContent).toContain('共2只')
    expect(container.textContent).toContain('日涨幅偏离值达7%')

    const row = container.querySelector('tbody tr')
    act(() => { row?.dispatchEvent(new MouseEvent('click', { bubbles: true })) })
    expect(openStockPreview).toHaveBeenCalledWith(expect.objectContaining({
      symbol: '600519.SH',
      name: '贵州茅台',
    }))
  } finally {
    act(() => root.unmount())
    client.clear()
  }
})

it('空数据时显示接口 note 原文，不造数', async () => {
  const { container, root, client } = renderPage({
    data: { date: '2026-11-14', total_records: 0, stocks: [], note: '无数据（非交易日或盘后未更新）' },
    error: null,
    meta: { cached: false },
  })
  try {
    expect(container.textContent).toContain('盘后未更新')
    expect(container.querySelector('tbody')).toBeNull()
    expect(container.textContent).not.toContain('贵州茅台')
  } finally {
    act(() => root.unmount())
    client.clear()
  }
})

it('hub-ext 扩展注册路由与侧边栏入口', () => {
  expect(extension.routes?.map(route => route.path)).toContain('/market-lhb')
  expect(extension.navigation?.some(item => item.label === '龙虎榜')).toBe(true)
})
