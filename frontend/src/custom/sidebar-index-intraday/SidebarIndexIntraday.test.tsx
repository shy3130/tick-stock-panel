// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { EqualWeightSetting } from './EqualWeightSetting'
import { SIDEBAR_INDEX_STORAGE_KEY, SidebarIndexIntraday } from './SidebarIndexIntraday'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { hydrateUiPrefs, setUiPref } from '@/lib/uiPrefs'
import type { FrontendSlotContextMap } from '@/extensions/types'

vi.mock('@/lib/api', () => ({
  api: {
    indexMinute: vi.fn(),
    preferences: vi.fn(),
    updateIndexIntradayEqualWeight: vi.fn(),
  },
}))

vi.mock('@/lib/uiPrefs', () => ({
  hydrateUiPrefs: vi.fn(() => Promise.resolve()),
  setUiPref: vi.fn((key: string, value: string | null) => {
    if (value === null) localStorage.removeItem(key)
    else localStorage.setItem(key, value)
  }),
}))

const INDEXES: FrontendSlotContextMap['layout.market.extra']['indexes'] = [
  {
    symbol: '000001.SH',
    name: '上证指数',
    quote: { symbol: '000001.SH', last_price: 3321.45, prev_close: 3300.0, change_pct: 0.65 },
  },
  {
    symbol: '399001.SZ',
    name: '深证成指',
    quote: { symbol: '399001.SZ', last_price: 10540.12, prev_close: 10600.0, change_pct: -0.56 },
  },
  {
    symbol: '399006.SZ',
    name: '创业板指',
    quote: { symbol: '399006.SZ', last_price: 2210.8, prev_close: 2200.0, change_pct: 0.49 },
  },
  {
    symbol: '000680.SH',
    name: '科创综指',
    quote: { symbol: '000680.SH', last_price: 1120.3, prev_close: 1120.3, change_pct: 0.0 },
  },
]

const SAMPLE_ROWS = [
  { datetime: '2026-12-08 09:30:00', open: 3305, high: 3310, low: 3302, close: 3308, volume: 12000, amount: null },
  { datetime: '2026-12-08 09:31:00', open: 3308, high: 3322, low: 3306, close: 3321.45, volume: 15000, amount: null },
]

let host: HTMLDivElement
let root: Root
let client: QueryClient

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  localStorage.clear()
  vi.clearAllMocks()
  vi.mocked(hydrateUiPrefs).mockResolvedValue(undefined)
  vi.mocked(api.preferences).mockResolvedValue({ index_intraday_equal_weight_enabled: true } as any)
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
  client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
})

afterEach(async () => {
  await act(async () => root.unmount())
  client.clear()
  host.remove()
  localStorage.clear()
})

async function renderSlot(overrides: Partial<FrontendSlotContextMap['layout.market.extra']> = {}) {
  const props: FrontendSlotContextMap['layout.market.extra'] = {
    indexes: INDEXES,
    quoteMode: 'full_market',
    realtimeEnabled: true,
    isTrading: true,
    hasMinuteCap: true,
    ...overrides,
  }
  await act(async () => root.render(
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <SidebarIndexIntraday {...props} />
      </QueryClientProvider>
    </MemoryRouter>,
  ))
}

it('初始只显示四大指数列表且不请求分钟K；点击展开分时再点击返回4指数列表', async () => {
  // 指数详情页的普通分时缓存不能替代侧栏的等权数据。
  client.setQueryData(QK.indexMinute('000001.SH', ''), { symbol: '000001.SH', rows: SAMPLE_ROWS })
  vi.mocked(api.indexMinute).mockResolvedValue({
    symbol: '000001.SH',
    name: '上证指数',
    date: '2026-12-08',
    rows: SAMPLE_ROWS,
    equal_weight_enabled: true,
    equal_weight_rows: [
      { datetime: '2026-12-08 09:30:00', pct: 0.008 },
      { datetime: '2026-12-08 09:31:00', pct: 0.0151 },
    ],
    source: 'live',
  })

  await renderSlot()
  expect(host.textContent).toContain('上证指数')
  expect(host.textContent).toContain('深证成指')
  expect(host.textContent).toContain('创业板指')
  expect(host.textContent).toContain('科创综指')
  // 点开前 0 分钟请求
  expect(api.indexMinute).not.toHaveBeenCalled()

  // 点击上证指数 -> 切换为日内分时并按需加载黄白线
  const sseBtn = [...host.querySelectorAll<HTMLButtonElement>('button')]
    .find(b => b.textContent?.includes('上证指数'))!
  await act(async () => sseBtn.click())
  await act(async () => { await new Promise(r => setTimeout(r, 0)) })

  expect(api.indexMinute).toHaveBeenCalledExactlyOnceWith('000001.SH', undefined, { equalWeight: true })
  expect(host.textContent).not.toContain('深证成指')
  expect(host.querySelector('svg')).not.toBeNull()
  expect(host.textContent).toContain('12-08 09:31')
  expect(host.textContent).toContain('指数')
  expect(host.textContent).toContain('等权')
  expect(host.textContent).toContain('+1.51%')
  expect(host.querySelector('a[href="/indices?symbol=000001.SH"]')).not.toBeNull()
  // SAMPLE_ROWS 仅含 09:30~09:31，全天时间轴下不得铺满右端 (196)，且渲染黄白双线
  const lines = [...host.querySelectorAll('svg polyline')]
  expect(lines).toHaveLength(2)
  expect(lines[0].getAttribute('stroke')).toBe('#E0B84A')
  expect(lines[1].getAttribute('stroke')).toBe('hsl(var(--fg-primary))')
  const lastLineXs = (lines[lines.length - 1].getAttribute('points') ?? '')
    .trim().split(/\s+/).map(p => Number(p.split(',')[0]))
  expect(lastLineXs[0]).toBe(0)
  expect(lastLineXs[1]).toBeLessThan(10)

  const activeQuery = client.getQueryCache().find({ queryKey: QK.indexMinute('000001.SH', '', true), exact: true })!
  expect(activeQuery.isActive()).toBe(true)

  // 再次点击分时图 -> 返回 4 个指数列表并停用查询
  const collapseBtn = host.querySelector<HTMLButtonElement>('button[aria-label="收起上证指数分时，返回指数列表"]')!
  await act(async () => collapseBtn.click())

  expect(host.textContent).toContain('上证指数')
  expect(host.textContent).toContain('深证成指')
  expect(host.textContent).toContain('创业板指')
  expect(host.textContent).toContain('科创综指')
  expect(activeQuery.isActive()).toBe(false)
})

it('指数分时为空时不显示孤立的等权图例', async () => {
  vi.mocked(api.indexMinute).mockResolvedValue({
    symbol: '000001.SH',
    date: '2026-12-08',
    rows: [],
    equal_weight_rows: [
      { datetime: '2026-12-08 09:30:00', pct: 0.008 },
      { datetime: '2026-12-08 09:31:00', pct: 0.0151 },
    ],
  })
  await renderSlot()
  await act(async () => host.querySelector('button')!.click())
  await act(async () => { await new Promise(r => setTimeout(r, 0)) })
  expect(host.textContent).toContain('暂无日内分时')
  expect(host.textContent).not.toContain('等权')
})

it('无分钟K能力时保持普通跳转链接且不请求分钟数据', async () => {
  await renderSlot({ hasMinuteCap: false })
  const links = [...host.querySelectorAll<HTMLAnchorElement>('a[href^="/indices?symbol="]')]
  expect(links).toHaveLength(4)
  expect(host.querySelector('button')).toBeNull()
  expect(api.indexMinute).not.toHaveBeenCalled()
})

it('分时加载失败时支持重试或返回指数列表', async () => {
  vi.mocked(api.indexMinute)
    .mockRejectedValueOnce(new Error('network error'))
    .mockResolvedValueOnce({
      symbol: '399001.SZ',
      name: '深证成指',
      date: '2026-12-08',
      rows: SAMPLE_ROWS,
      source: 'live',
    })

  await renderSlot()
  const szseBtn = [...host.querySelectorAll<HTMLButtonElement>('button')]
    .find(b => b.textContent?.includes('深证成指'))!
  await act(async () => szseBtn.click())
  await act(async () => { await new Promise(r => setTimeout(r, 0)) })

  expect(host.textContent).toContain('分时读取失败')
  const retryBtn = [...host.querySelectorAll<HTMLButtonElement>('button')]
    .find(b => b.textContent?.includes('重试'))!
  await act(async () => retryBtn.click())
  await act(async () => { await new Promise(r => setTimeout(r, 0)) })

  expect(host.querySelector('svg')).not.toBeNull()

  const backBtn = host.querySelector<HTMLButtonElement>('button[aria-label^="返回四大指数列表"]')!
  await act(async () => backBtn.click())
  expect(host.textContent).toContain('科创综指')
})

it('ExtensionSlot 未挂载扩展时优雅回退至 fallback，挂载扩展后接管渲染', async () => {
  vi.resetModules()
  const registry = await import('@/extensions/registry')
  const { ExtensionSlot: Slot } = await import('@/extensions/ExtensionSlot')
  registry.finalizeFrontendExtensions(new Set(['/']))

  await act(async () => root.render(
    <Slot
      name="layout.market.extra"
      context={{
        indexes: INDEXES,
        quoteMode: 'full_market',
        realtimeEnabled: false,
        isTrading: false,
        hasMinuteCap: false,
      }}
      fallback={<div data-testid="fallback-indices">默认四指数</div>}
    />,
  ))
  expect(host.querySelector('[data-testid="fallback-indices"]')?.textContent).toBe('默认四指数')

  vi.resetModules()
  const registry2 = await import('@/extensions/registry')
  const { ExtensionSlot: Slot2 } = await import('@/extensions/ExtensionSlot')
  await registry2.loadFrontendExtensions({
    sidebarIndexIntraday: () => import('./extension'),
  })
  registry2.finalizeFrontendExtensions(new Set(['/']))

  await act(async () => root.render(
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <Slot2
          name="layout.market.extra"
          context={{
            indexes: INDEXES,
            quoteMode: 'full_market',
            realtimeEnabled: false,
            isTrading: false,
            hasMinuteCap: true,
          }}
          fallback={<div data-testid="fallback-indices">默认四指数</div>}
        />
      </QueryClientProvider>
    </MemoryRouter>,
  ))
  expect(host.querySelector('[data-testid="fallback-indices"]')).toBeNull()
  expect(host.textContent).toContain('上证指数')
  expect(api.indexMinute).not.toHaveBeenCalled()
})

it('关闭等权计算开关时不传 equalWeight 且只画单条指数线', async () => {
  vi.mocked(api.preferences).mockResolvedValue({ index_intraday_equal_weight_enabled: false } as any)
  vi.mocked(api.indexMinute).mockResolvedValue({
    symbol: '000001.SH',
    name: '上证指数',
    date: '2026-12-08',
    rows: SAMPLE_ROWS,
    source: 'live',
  })

  await renderSlot()
  await act(async () => { await new Promise(r => setTimeout(r, 0)) })
  const sseBtn = [...host.querySelectorAll<HTMLButtonElement>('button')]
    .find(b => b.textContent?.includes('上证指数'))!
  await act(async () => sseBtn.click())
  await act(async () => { await new Promise(r => setTimeout(r, 0)) })

  expect(api.indexMinute).toHaveBeenCalledExactlyOnceWith('000001.SH', undefined, undefined)
  expect(host.querySelectorAll('svg polyline')).toHaveLength(1)
  expect(host.textContent).not.toContain('等权')
})

it('设置开关组件可切换 index_intraday_equal_weight_enabled 并保存', async () => {
  vi.mocked(api.preferences).mockResolvedValue({ index_intraday_equal_weight_enabled: true } as any)
  vi.mocked(api.updateIndexIntradayEqualWeight).mockResolvedValue({ index_intraday_equal_weight_enabled: false })
  const invalidateSpy = vi.spyOn(client, 'invalidateQueries')

  await act(async () => root.render(
    <QueryClientProvider client={client}>
      <EqualWeightSetting />
    </QueryClientProvider>,
  ))
  await act(async () => { await new Promise(r => setTimeout(r, 0)) })

  const sw = host.querySelector<HTMLButtonElement>('button[role="switch"]')!
  expect(sw.getAttribute('aria-checked')).toBe('true')

  await act(async () => sw.click())
  await act(async () => { await new Promise(r => setTimeout(r, 0)) })

  expect(api.updateIndexIntradayEqualWeight).toHaveBeenCalledExactlyOnceWith(false)
  expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: QK.preferences })
  expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['index-minute'] })
})

it('展开指数分时会持久化并在重新挂载后保持展开，收起后清除持久化', async () => {
  vi.mocked(api.indexMinute).mockResolvedValue({
    symbol: '000001.SH',
    name: '上证指数',
    date: '2026-12-08',
    rows: SAMPLE_ROWS,
    source: 'live',
  })

  await renderSlot()
  const sseBtn = [...host.querySelectorAll<HTMLButtonElement>('button')]
    .find(b => b.textContent?.includes('上证指数'))!
  await act(async () => sseBtn.click())
  await act(async () => { await new Promise(r => setTimeout(r, 0)) })

  expect(setUiPref).toHaveBeenCalledWith(SIDEBAR_INDEX_STORAGE_KEY, '000001.SH')
  expect(localStorage.getItem(SIDEBAR_INDEX_STORAGE_KEY)).toBe('000001.SH')

  // 模拟刷新页面：先经历能力未就绪 (hasMinuteCap=false) 再就绪 (hasMinuteCap=true)，不丢失持久化
  await act(async () => root.unmount())
  root = createRoot(host)
  vi.mocked(api.indexMinute).mockClear()

  await renderSlot({ hasMinuteCap: false })
  expect(host.querySelector('a[href="/indices?symbol=000001.SH"]')).not.toBeNull()
  expect(api.indexMinute).not.toHaveBeenCalled()
  expect(localStorage.getItem(SIDEBAR_INDEX_STORAGE_KEY)).toBe('000001.SH')

  await renderSlot({ hasMinuteCap: true })
  await act(async () => { await new Promise(r => setTimeout(r, 0)) })
  expect(host.textContent).not.toContain('深证成指')
  expect(host.querySelector('svg')).not.toBeNull()

  // 收起后清除持久化，再重挂回到 4 指数列表且 0 分钟请求
  const collapseBtn = host.querySelector<HTMLButtonElement>('button[aria-label="收起上证指数分时，返回指数列表"]')!
  await act(async () => collapseBtn.click())
  expect(setUiPref).toHaveBeenLastCalledWith(SIDEBAR_INDEX_STORAGE_KEY, null)
  expect(localStorage.getItem(SIDEBAR_INDEX_STORAGE_KEY)).toBeNull()

  await act(async () => root.unmount())
  root = createRoot(host)
  vi.mocked(api.indexMinute).mockClear()
  await renderSlot()
  expect(host.textContent).toContain('深证成指')
  expect(api.indexMinute).not.toHaveBeenCalled()
})

it('换端口首次挂载经 hydrateUiPrefs 回填后自动恢复展开，若用户已先点击则不被覆盖', async () => {
  vi.mocked(api.indexMinute).mockResolvedValue({
    symbol: '399006.SZ',
    name: '创业板指',
    date: '2026-12-08',
    rows: SAMPLE_ROWS,
    source: 'live',
  })

  let resolveHydrate!: () => void
  vi.mocked(hydrateUiPrefs).mockImplementationOnce(() => new Promise<void>(resolve => {
    resolveHydrate = () => {
      localStorage.setItem(SIDEBAR_INDEX_STORAGE_KEY, '399006.SZ')
      resolve()
    }
  }))

  await renderSlot()
  expect(host.textContent).toContain('深证成指')

  await act(async () => {
    resolveHydrate()
    await new Promise(r => setTimeout(r, 0))
  })
  expect(host.textContent).toContain('创业板指')
  expect(host.textContent).not.toContain('深证成指')

  // 若用户在 hydrate 完成前已手动展开其他指数，hydrate 不得覆盖用户选择
  await act(async () => root.unmount())
  localStorage.clear()
  root = createRoot(host)
  let resolveHydrate2!: () => void
  vi.mocked(hydrateUiPrefs).mockImplementationOnce(() => new Promise<void>(resolve => {
    resolveHydrate2 = () => {
      localStorage.setItem(SIDEBAR_INDEX_STORAGE_KEY, '399006.SZ')
      resolve()
    }
  }))
  vi.mocked(api.indexMinute).mockResolvedValue({
    symbol: '000001.SH',
    name: '上证指数',
    date: '2026-12-08',
    rows: SAMPLE_ROWS,
    source: 'live',
  })

  await renderSlot()
  const sseBtn = [...host.querySelectorAll<HTMLButtonElement>('button')]
    .find(b => b.textContent?.includes('上证指数'))!
  await act(async () => sseBtn.click())
  await act(async () => {
    resolveHydrate2()
    await new Promise(r => setTimeout(r, 0))
  })
  expect(host.textContent).toContain('上证指数')
  expect(host.textContent).not.toContain('创业板指')
})

it('本地存有无效标的代码时回退 4 指数列表且不发分钟请求', async () => {
  localStorage.setItem(SIDEBAR_INDEX_STORAGE_KEY, 'INVALID.XX')
  await renderSlot()
  expect(host.textContent).toContain('上证指数')
  expect(host.textContent).toContain('深证成指')
  expect(api.indexMinute).not.toHaveBeenCalled()
})
