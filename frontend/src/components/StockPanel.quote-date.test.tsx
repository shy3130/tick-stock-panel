// @vitest-environment jsdom
import { act, type ComponentProps } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { StockPanel } from './StockPanel'

const data = vi.hoisted(() => ({ rows: [{ date: '2026-11-05', close: 10, open: 10, high: 10, low: 10 }], isLoading: false, isSuccess: true }))
vi.mock('@tanstack/react-query', () => ({
  useIsMutating: () => 0,
  useQuery: () => ({ data: data.rows.length ? data : undefined, isLoading: data.isLoading, isPending: data.isLoading, isSuccess: data.isSuccess }),
  useMutation: () => ({ mutate: vi.fn(), isPending: false }),
  useQueryClient: () => ({}),
}))
vi.mock('@/lib/useQuoteSubscription', () => ({ useQuoteSubscription: () => {} }))
vi.mock('@/lib/useSharedQueries', () => ({
  useCapabilities: () => ({ data: { capabilities: { financial: {} } } }),
  useCapabilityMatrix: () => ({ data: { capabilities: [{ id: 'minute', usable: true }] } }),
  usePreferences: () => ({}),
}))
vi.mock('@/lib/useFinancials', () => ({
  useFinancialMetrics: () => ({}), financialMetricsQueryOptions: () => ({}),
  useFinancialShares: () => ({ data: { data: [
    { period_end: '2026-09-30', announce_date: '2026-11-06', total_shares: 300 },
    { period_end: '2026-03-31', announce_date: '2026-04-16', total_shares: 100 },
    { period_end: '2026-06-30', announce_date: '2026-08-16', total_shares: 200 },
  ] } }),
}))
vi.mock('./StockInfoBar', () => ({ StockInfoBar: ({ stockInfo }: { stockInfo?: { total_shares?: number } }) => <span data-quote data-shares={stockInfo?.total_shares} /> }))
vi.mock('./StockDailyKChart', () => ({
  getDefaultRange: () => ({ start: '2026-05-06', end: '2026-11-06' }),
  toOHLC: (rows: unknown) => rows,
  StockDailyKChart: ({ onDateClick, onPriceHover, linkedPrice, height, alignedLayout }: any) => <>
    <button data-history data-height={height} data-aligned={alignedLayout} data-linked-price={linkedPrice}
      onClick={() => onDateClick('2026-11-05')}>查看历史</button>
    <button data-primary-hover onClick={() => onPriceHover?.(11)}>悬停主图</button>
  </>,
}))
vi.mock('./StockIntradayChart', () => ({ StockIntradayChart: ({ date, prevClose, height, alignedLayout, strategyReview }: {
  date: string; prevClose?: number; height?: number; alignedLayout?: boolean; strategyReview?: boolean
}) => <output data-prev-close={prevClose} data-height={height} data-aligned={alignedLayout} data-review={strategyReview}>{date}</output> }))
let root: Root
let host: HTMLDivElement
beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  data.rows = [{ date: '2026-11-05', close: 10, open: 10, high: 10, low: 10 }]
  data.isLoading = false
  data.isSuccess = true
  host = document.createElement('div'); root = createRoot(host)
})
afterEach(async () => { await act(async () => root.unmount()) })
const render = (symbol = '000985.SH', props: Partial<ComponentProps<typeof StockPanel>> = {}) => act(async () => root.render(<StockPanel symbol={symbol} {...props} />))

it('an automatically selected yesterday follows the newly published today', async () => {
  await render()
  expect(host.querySelector('output')?.textContent).toBe('2026-11-05')
  expect(host.querySelector('output')?.dataset.review).toBe('false')
  data.rows = [...data.rows, { ...data.rows[0], date: '2026-11-06' }]
  await render()
  expect(host.querySelector('output')?.textContent).toBe('2026-11-06')
})

it('uses the last disclosed share count and keeps a missing strategy session selected', async () => {
  const day = '2026-11-05'
  const range = { start: '2026-10-01', end: day }
  await render('600000.SH', { strategyDate: day, dateRange: range })
  expect(host.querySelector('[data-shares]')?.getAttribute('data-shares')).toBe('200')
  data.rows = [{ ...data.rows[0], date: '2026-11-04' }]
  await render('600000.SH', { strategyDate: day, dateRange: range })
  expect(host.textContent).toContain(day + ' 暂无日 K 行情')
  expect(host.querySelector('output')?.textContent).toBe(day)
})

it('keeps intraday at the strategy date when later candles arrive and reports a missing strategy candle', async () => {
  const day = '2026-11-05'
  const props = { strategyDate: day, dateRange: { start: '2026-10-01', end: '2026-11-10' } }
  data.rows = ['2026-11-04', day, '2026-11-09'].map((date, i) => ({ ...data.rows[0], date, close: 10 + i }))
  await render('600000.SH', props)
  expect(host.querySelector('output')?.textContent).toBe(day)
  expect(host.querySelector('output')?.getAttribute('data-prev-close')).toBe('10')
  data.rows = data.rows.filter(row => row.date !== day)
  await render('000001.SZ', props)
  expect(host.textContent).toContain(day + ' 暂无日 K 行情')
  expect(host.querySelector('[data-quote]')).not.toBeNull()
  expect(host.querySelector('output')?.textContent).toBe(day)
})

it('explicit history selection survives a live update, then resets on symbol change', async () => {
  await render()
  await act(async () => host.querySelector<HTMLButtonElement>('[data-history]')!.click())
  data.rows = [...data.rows, { ...data.rows[0], date: '2026-11-06' }]
  await render()
  expect(host.querySelector('output')?.textContent).toBe('2026-11-05')
  await render('159558.SZ')
  expect(host.querySelector('output')?.textContent).toBe('2026-11-06')
})

it('keeps a replay-selected date on live updates and never uses a later close as its previous close', async () => {
  data.rows = [...data.rows, { ...data.rows[0], date: '2026-11-06', close: 12 }]
  await render('600000.SH', { selectedDate: '2026-11-05' })
  expect(host.querySelector('output')?.dataset.review).toBe('true')
  expect(host.querySelector('output')?.textContent).toBe('2026-11-05')
  expect(host.querySelector('output')?.getAttribute('data-prev-close')).toBeNull()
  await render('600000.SH', { selectedDate: '2026-11-06' })
  expect(host.querySelector('output')?.getAttribute('data-prev-close')).toBe('10')
  data.rows = [...data.rows, { ...data.rows[0], date: '2026-11-09', close: 13 }]
  await render('600000.SH', { selectedDate: '2026-11-06' })
  expect(host.querySelector('output')?.textContent).toBe('2026-11-06')
})

it('a controlled intraday close leaves visibility to the caller so the pane can reopen', async () => {
  const onIntradayClose = vi.fn()
  await render('600000.SH', { selectedDate: '2026-11-05', onIntradayClose })
  await act(async () => host.querySelector<HTMLButtonElement>('[aria-label="收起分时图"]')!.click())
  expect(onIntradayClose).toHaveBeenCalledOnce()
  await render('600000.SH', { selectedDate: '2026-11-05', onIntradayClose, showIntraday: false })
  expect(host.querySelector('output')).toBeNull()
  await render('600000.SH', { selectedDate: '2026-11-05', onIntradayClose, showIntraday: true })
  expect(host.querySelector('output')?.textContent).toBe('2026-11-05')
})

it('shares the custom chart base height and releases alignment when the minute column closes', async () => {
  await render('A', { renderer: 'lightweight', customIndicators: true, height: 420 })
  expect(host.querySelector('output')?.getAttribute('data-height')).toBe('420')
  expect(host.querySelector('[data-history]')?.getAttribute('data-aligned')).toBe('true')
  expect(host.querySelector('output')?.getAttribute('data-aligned')).toBe('true')
  await act(async () => host.querySelector<HTMLButtonElement>('[aria-label="收起分时图"]')!.click())
  expect(host.querySelector('[data-history]')?.getAttribute('data-aligned')).toBe('false')
})

it('keeps paired chart alignment reserved while daily data is loading for a switched stock', async () => {
  data.rows = []
  data.isLoading = true
  data.isSuccess = false
  await render('600519.SH', { renderer: 'lightweight', customIndicators: true, height: 420 })
  expect(host.querySelector('[data-history]')?.getAttribute('data-aligned')).toBe('true')
  expect(host.textContent).toContain('分时加载中…')
})

it('links the selected trading day and hover price in both directions without carrying either to another symbol', async () => {
  data.rows = [...data.rows, { ...data.rows[0], date: '2026-11-06', close: 12 }]
  const props: Partial<ComponentProps<typeof StockPanel>> = {
    renderer: 'lightweight',
    customIndicators: true,
    sidePanel: {
      id: 'research',
      visible: true,
      intraday: false,
      render: context => <button data-comparison data-date={context.selectedDate} data-linked-price={context.linkedPrice}
        onClick={() => context.onPriceHover(15)}>悬停副图</button>,
    },
  }
  await render('600000.SH', props)
  const side = () => host.querySelector<HTMLButtonElement>('[data-comparison]')!
  const main = () => host.querySelector<HTMLButtonElement>('[data-history]')!
  expect(side().dataset.date).toBe('2026-11-06')
  act(() => main().click())
  expect(side().dataset.date).toBe('2026-11-05')
  act(() => host.querySelector<HTMLButtonElement>('[data-primary-hover]')!.click())
  expect(side().dataset.linkedPrice).toBe('11')
  act(() => side().click())
  expect(main().dataset.linkedPrice).toBe('15')
  await render('000001.SZ', props)
  expect(side().dataset.date).toBe('2026-11-06')
  expect(main().dataset.linkedPrice).toBeUndefined()
})
