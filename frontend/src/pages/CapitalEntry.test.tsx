// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { CapitalEntry } from './CapitalEntry'

const fixtures = vi.hoisted(() => ({
  scan: {
    as_of: '2026-12-17',
    price_basis: 'daily_close',
    criteria_version: 1,
    data_note: '按最新日线收盘数据计算（2026-12-17）',
    counts: { confirmed: 1, watch: 1, vetoed: 1 },
    total: 3,
    watch_pool: ['600000.SH'],
    rows: [
      {
        symbol: '600000.SH', name: '确认股', date: '2026-12-17', close: 10.5,
        change_pct: 0.05, dist_60d_high: 0, vol_ratio: 2, amount_ratio: 2.1,
        close_position: 0.8, above_ma20: true, above_ma60: true,
        status: 'confirmed', status_label: '确认入场', score: 90,
        flags: [], in_pool: true, main_net_inflow_5d: null,
      },
      {
        symbol: '000001.SZ', name: '起量股', date: '2026-12-17', close: 12,
        change_pct: 0.02, dist_60d_high: 0.015, vol_ratio: 1.5, amount_ratio: 1.4,
        close_position: 0.7, above_ma20: true, above_ma60: true,
        status: 'watch', status_label: '疑似起量', score: 74,
        flags: [], in_pool: false, main_net_inflow_5d: null,
      },
      {
        symbol: '300001.SZ', name: '风险股', date: '2026-12-17', close: 8,
        change_pct: -0.01, dist_60d_high: 0.04, vol_ratio: 6, amount_ratio: 6,
        close_position: 0.2, above_ma20: true, above_ma60: false,
        status: 'vetoed', status_label: '否决', score: 25,
        flags: ['量比>5（一日游）'], in_pool: false, main_net_inflow_5d: null,
      },
    ],
  },
  history: {
    symbol: '600000.SH', name: '确认股', as_of: '2026-12-17', criteria_version: 1,
    rows: [{
      symbol: '600000.SH', name: '确认股', date: '2026-12-16', close: 10,
      change_pct: 0.03, dist_60d_high: 0.01, vol_ratio: 1.8, amount_ratio: 1.9,
      close_position: 0.75, above_ma20: true, above_ma60: true,
      status: 'watch', status_label: '疑似起量', score: 70,
      flags: [], in_pool: true, main_net_inflow_5d: null,
    }],
  },
}))

vi.mock('@/lib/api', () => ({
  api: {
    capitalEntryScan: async () => fixtures.scan,
    capitalEntryWatchPool: async () => ({ symbols: ['600000.SH'] }),
    saveCapitalEntryWatchPool: async (symbols: string[]) => ({ symbols }),
    capitalEntryHistory: async () => fixtures.history,
  },
}))
vi.mock('@/lib/useSharedQueries', () => ({
  useQuoteStatus: () => ({ data: { is_trading_hours: false } }),
}))
vi.mock('@/lib/kline', () => ({
  klineDateRange: () => ({ start: '2026-06-01', end: '2026-12-17' }),
}))
vi.mock('@/components/StockDailyKChart', () => ({
  StockDailyKChart: ({ symbol }: { symbol: string }) => <div data-chart={symbol} />,
}))
vi.mock('@/extensions/stockPreview', () => ({
  openStockPreview: vi.fn(() => true),
}))

let host: HTMLDivElement
let root: Root
let client: QueryClient

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
  client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity, gcTime: Infinity } } })
})

afterEach(async () => {
  await act(async () => root.unmount())
  client.clear()
  host.remove()
})

async function settle() {
  for (let i = 0; i < 5; i++) {
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })
  }
}

async function render() {
  await act(async () => {
    root.render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <CapitalEntry />
        </MemoryRouter>
      </QueryClientProvider>,
    )
  })
  await settle()
}

it('renders status groups and the latest data date', async () => {
  await render()
  expect(host.textContent).toContain('资金起量监控')
  expect(host.textContent).toContain('2026-12-17')
  expect(host.textContent).toContain('确认股')
  expect(host.textContent).toContain('起量股')
  expect(host.textContent).toContain('风险股')
  expect(host.textContent).toContain('量比>5（一日游）')
})

it('opens the detail drawer with K chart and signal history on row click', async () => {
  await render()
  const row = host.querySelector('tr[aria-label="查看 确认股 详情"]')
  expect(row).not.toBeNull()
  await act(async () => {
    row!.dispatchEvent(new MouseEvent('click', { bubbles: true }))
  })
  await settle()
  expect(host.querySelector('[data-chart="600000.SH"]')).not.toBeNull()
  expect(host.textContent).toContain('信号历史')
  expect(host.textContent).toContain('2026-12-16')
})
