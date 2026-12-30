// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, expect, it, vi } from 'vitest'
import { MarketLimitUpPage } from './MarketLimitUpPage'
import extension from './extension'
import { QK } from '@/lib/queryKeys'
import { openStockPreview } from '@/extensions/stockPreview'

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })

const hubLimitUp = vi.hoisted(() => vi.fn())
vi.mock('@/lib/api', () => ({ api: { hubLimitUp } }))
vi.mock('@/extensions/stockPreview', () => ({ openStockPreview: vi.fn() }))

const payload = {
  data: {
    zt: [
      { code: '600135', name: '乐凯胶片', pct: 10.0, limit_days: 1, reason: '影像材料+TAC膜+锂电隔膜',
        board_type: '一字板', first_seal: '09:25:00', seal_fund: 363_000_000, break_times: 0 },
      { code: '002212', name: '天融信', pct: 10.0, limit_days: 3, reason: '后量子密码+网络安全',
        board_type: 'T字板', first_seal: '09:31:00', seal_fund: 120_000_000, break_times: 1 },
    ],
    zb: [{ code: '000837', name: '秦川机床', pct: 6.5, break_times: 2 }],
    dt: [],
    yzt: [],
    sentiment: { zt_count: 44, zb_count: 16, dt_count: 46, break_rate: 26.7, max_height: 3, ladder: { 1: 38, 2: 5, 3: 1 } },
  },
  error: null,
  meta: { cached: false },
}

function renderPage(data: unknown) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(QK.hubLimitUp, data)
  const container = document.createElement('div')
  const root = createRoot(container)
  act(() => {
    root.render(
      <QueryClientProvider client={client}>
        <MarketLimitUpPage />
      </QueryClientProvider>,
    )
  })
  return { container, root, client }
}

afterEach(() => {
  vi.clearAllMocks()
})

it('渲染涨停池、情绪速算并在行点击时打开个股预览', async () => {
  const { container, root, client } = renderPage(payload)
  try {
    expect(container.textContent).toContain('乐凯胶片')
    expect(container.textContent).toContain('涨停 44')
    expect(container.textContent).toContain('炸板率 26.7%')
    expect(container.textContent).toContain('3板 1')
    expect(container.textContent).toContain('影像材料')

    const row = container.querySelector('tbody tr')
    act(() => { row?.dispatchEvent(new MouseEvent('click', { bubbles: true })) })
    expect(openStockPreview).toHaveBeenCalledWith(expect.objectContaining({
      symbol: '600135.SH',
      name: '乐凯胶片',
    }))
  } finally {
    act(() => root.unmount())
    client.clear()
  }
})

it('空数据时显示接口 error 原文，不造数', async () => {
  const { container, root, client } = renderPage({
    data: { zt: [], zb: [], dt: [], yzt: [], sentiment: null },
    error: null,
    meta: { cached: false },
  })
  try {
    expect(container.textContent).toContain('暂无数据')
    expect(container.querySelector('tbody')).toBeNull()
    expect(container.textContent).not.toContain('乐凯胶片')
  } finally {
    act(() => root.unmount())
    client.clear()
  }
})

it('hub-ext 扩展注册打板情绪路由与侧边栏入口', async () => {
  expect(extension.routes?.map(route => route.path)).toContain('/market-limit-up')
  expect(extension.navigation?.some(item => item.label === '打板情绪')).toBe(true)
})
