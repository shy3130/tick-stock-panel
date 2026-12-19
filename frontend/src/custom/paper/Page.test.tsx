// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { api, type PaperCompareRow } from '@/lib/api'
import { Paper } from './Page'

const chart = vi.hoisted(() => ({ setOption: vi.fn(), dispose: vi.fn(), resize: vi.fn() }))
vi.mock('echarts', () => ({ init: () => chart }))
vi.mock('@/lib/useSharedQueries', () => ({ useQuoteStatus: () => ({ data: { is_trading_hours: true } }) }))
vi.mock('@/lib/theme', async original => ({
  ...await original<typeof import('@/lib/theme')>(),
  useChartTheme: () => ({ text: '#666' }),
}))
vi.mock('./StrategyExecutionPanel', () => ({ StrategyExecutionPanel: () => null }))
vi.mock('./executionClient', () => ({ executionListKey: ['bindings'], executionApi: { list: async () => ({ bindings: [] }) } }))
vi.mock('@/lib/api', () => ({ api: {
  paperCompare: vi.fn(), paperOverview: vi.fn(), paperNav: vi.fn(), instrumentNames: async () => ({ names: {} }),
  paperOrders: async () => ({ orders: [] }), paperTrades: vi.fn(async () => ({ fills: [] })),
  paperStats: async () => ({}), paperRounds: async () => ({ rounds: [] }),
  paperAutoRules: async () => ({ rules: [] }), backtestCandidates: async () => ({ items: [] }),
} }))

let host: HTMLDivElement
let root: Root
let qc: QueryClient
const point = { date: '2026-11-18', nav: 990, cash: 990, mv: 0, benchmark_close: 4000 }
const row: PaperCompareRow = {
  account: 'a', name: '账户甲', status: 'active', fees: { commission_pct: 0, stamp_tax_pct: 0, slippage_bps: 0 },
  total: 990, initial_cash: 1000, cash: 990, market_value: 0, pnl_pct: -1, total_pnl: -10,
  nav: [point], rounds: 0, realized_pnl: 0, win_rate: 0, profit_loss_ratio: null, avg_holding_days: 0, max_drawdown: 0,
}
beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
  qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  vi.mocked(api.paperCompare).mockResolvedValue({ accounts: [row] })
  vi.mocked(api.paperOverview).mockResolvedValue({ initialized: true, account_id: 'a', cash: 980, total: 980, initial_cash: 1000, total_pnl: -20, estimating: true })
  vi.mocked(api.paperNav).mockResolvedValue({ nav: [point] })
})
afterEach(async () => {
  await act(async () => root.unmount())
  qc.clear()
  host.remove()
  vi.unstubAllGlobals()
  vi.clearAllMocks()
})
async function flush() { await act(async () => { await new Promise(resolve => setTimeout(resolve, 15)) }) }
it('shows the T+0 label only for holdings eligible for same-day sale', async () => {
  const holding = {
    asset_type: 'etf', qty: 100, avg_cost: 1.005, last_price: 1.005, market_value: 100.5, pnl: 0, pnl_pct: 0,
  }
  vi.mocked(api.paperOverview).mockResolvedValue({
    initialized: true, account_id: 'a', total: 1000, cash: 799, initial_cash: 1000, total_pnl: 0,
    holdings: [
      { ...holding, symbol: '518880.SH', available_qty: 100, sell_lag_sessions: 0 },
      { ...holding, symbol: '588000.SH', available_qty: 0, sell_lag_sessions: 1 },
    ],
  })
  await expand()
  const cells = Array.from(host.querySelectorAll('td'))
  const labels = cells.filter(cell => cell.firstChild?.nodeType === Node.TEXT_NODE)
  expect(labels.find(cell => cell.textContent?.startsWith('518880.SH'))?.textContent).toContain('T+0')
  expect(labels.find(cell => cell.textContent?.startsWith('588000.SH'))?.textContent).toBe('588000.SH')
  expect(host.textContent).not.toContain('可卖(T+1)')
})

async function expand() {
  await act(async () => root.render(<QueryClientProvider client={qc}><Paper /></QueryClientProvider>))
  await flush()
  await act(async () => host.querySelector('tbody tr')!.dispatchEvent(new MouseEvent('click', { bubbles: true })))
  await flush()
}

it('shows the only settlement, shares the live valuation and refreshes the expanded account', async () => {
  await expand()
  const [option, update] = chart.setOption.mock.calls.at(-1)!
  expect(option.series[0].showSymbol).toBe(true)
  expect(option.series[0].itemStyle.color).toBe(option.series[0].lineStyle.color)
  expect(update.notMerge).toBe(true)
  expect(host.querySelector('tbody tr')!.textContent).toContain('-2.00%')
  expect(host.textContent).toContain('盘中估算')
  vi.mocked(api.paperOverview).mockResolvedValue({ initialized: true, account_id: 'a', initial_cash: 1000, total: 1030, total_pnl: 30 })
  await act(async () => [...host.querySelectorAll('button')].find(b => b.textContent === '刷新')!.click())
  await flush()
  expect(api.paperOverview).toHaveBeenCalledTimes(2)
  expect(host.querySelector('tbody tr')!.textContent).toContain('+3.00%')
})

it('identifies missing benchmark days, preserves real gaps and labels estimates', async () => {
  vi.mocked(api.paperNav).mockResolvedValue({ nav: [
    point, { ...point, date: '2026-11-19', benchmark_close: undefined, estimated_symbols: ['600000.SH'] },
    { ...point, date: '2026-11-20', benchmark_close: 4040 },
  ] })
  await expand()
  const [account, benchmark] = chart.setOption.mock.calls.at(-1)![0].series
  expect(account.markPoint.data[0]).toEqual({ name: '2026-11-19', coord: ['2026-11-19', 100] })
  expect(benchmark.data).toEqual([100, null, 101])
  expect(benchmark.connectNulls).toBe(false)
  expect(host.textContent).toContain('沪深300 缺 1 日')
  expect(host.textContent).toContain('前收估算 1 日')
})

it('switches accounts without keeping the previous curve or aligning different starting dates', async () => {
  const next = { ...point, date: '2026-11-19', nav: 970 }
  vi.mocked(api.paperCompare).mockResolvedValue({ accounts: [
    row, { ...row, account: 'b', name: '账户乙', pnl_pct: -3, nav: [next] },
  ] })
  vi.mocked(api.paperNav).mockImplementation(async id => ({ nav: [id === 'a' ? point : next] }))
  vi.mocked(api.paperOverview).mockImplementation(async id => ({
    initialized: true, account_id: id, total: id === 'a' ? 990 : 970, initial_cash: 1000,
  }))
  await expand()
  const comparison = chart.setOption.mock.calls.find(([opt]) => opt.series[0]?.id === 'a')![0]
  expect(comparison.series.map((s: { data: unknown }) => s.data)).toEqual([[1, null], [null, 1]])
  expect(host.textContent).toContain('2026-11-18 收盘')
  await act(async () => host.querySelector<HTMLButtonElement>('[aria-label="展开账户乙"]')!.click())
  await flush()
  expect(api.paperNav).toHaveBeenLastCalledWith('b')
  expect(host.textContent).not.toContain('2026-11-18 收盘')
  expect(host.textContent).toContain('2026-11-19 收盘')
  const details = chart.setOption.mock.calls.filter(([opt]) => opt.series[0].name === '虚拟账户')
  expect(details.at(-1)![0].xAxis.data).toEqual([next.date])
})

it('anchors the benchmark on the first common day and keeps the curve if a refresh fails', async () => {
  vi.mocked(api.paperNav).mockResolvedValueOnce({ nav: [
    { ...point, nav: 1000, benchmark_close: undefined }, { ...point, date: '2026-11-19' },
  ] }).mockRejectedValueOnce(new Error('offline'))
  await expand()
  expect(chart.setOption.mock.calls.at(-1)![0].series[1].data).toEqual([null, 99])
  await act(async () => [...host.querySelectorAll('button')].find(b => b.textContent === '刷新')!.click())
  await flush()
  expect(host.textContent).toContain('净值刷新失败')
  expect(host.textContent).toContain('2026-11-19 收盘')
})

it('distinguishes empty from failed history and retries without closing the account', async () => {
  vi.mocked(api.paperNav).mockRejectedValueOnce(new Error('offline')).mockResolvedValue({ nav: [] })
  await expand()
  expect(host.textContent).toContain('净值加载失败')
  expect(host.textContent).not.toContain('暂无定版净值')
  await act(async () => [...host.querySelectorAll('button')].find(b => b.textContent === '重试')!.click())
  await flush()
  expect(host.textContent).toContain('暂无定版净值')
})

it('区分可用现金、应收红利、发放与实际折算份额', async () => {
  vi.mocked(api.paperOverview).mockResolvedValue({
    initialized: true, account_id: 'a', cash: 700, receivable: 350.46, total: 1050.46, initial_cash: 1000,
  })
  const action = { symbol: '159399.SZ', order_id: null, ts: '', asset_type: 'etf', side: 'corp_action' as const }
  vi.mocked(api.paperTrades).mockResolvedValueOnce({ fills: [
    { ...action, date: '2026-12-16', seq: 1, kind: 'corp_action', dividend: 350.46, payment_date: '2026-12-18', factor: 1 },
    { ...action, date: '2026-12-18', seq: 2, kind: 'dividend_payment', cash_delta: 350.46 },
    { ...action, symbol: '510100.SH', date: '2025-03-10', seq: 3, kind: 'corp_action', qty_before: 43200, qty_after: 21479, factor: 0.49719902 },
  ] })
  await expand()
  expect(host.textContent).toContain('另有应收红利 350.46 元')
  await act(async () => [...host.querySelectorAll('button')].find(b => b.textContent?.startsWith('成交台账'))!.click())
  await flush()
  expect(host.textContent).toContain('350.46 元，2026-12-18 发放')
  expect(host.textContent).toContain('红利到账 350.46 元')
  expect(host.textContent).toContain('43200 → 21479')
})
