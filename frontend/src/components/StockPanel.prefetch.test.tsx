// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { AnimatePresence, usePresence } from 'framer-motion'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { BUILTIN_PERIODS } from '@/lib/kline-periods'
import type { IndicatorLibraryResponse } from '@/lib/custom-chart-indicators'
import { legacyChartIndicator } from '@/lib/chart-indicator-fixtures'
import { stockPreviewTasks, type PreviewPrefetch } from '@/lib/stockPreviewPrefetch'
import { StockPanel } from './StockPanel'
import { StockIntradayChart } from './StockIntradayChart'
import { StockMultiDayIntradayChart } from './StockMultiDayIntradayChart'

vi.mock('@/lib/useQuoteSubscription', () => ({ useQuoteSubscription: () => {} }))
vi.mock('@/lib/useSharedQueries', () => ({
  useCapabilities: () => ({}), useCapabilityMatrix: () => ({}), usePreferences: () => ({}),
}))
vi.mock('@/lib/useStockInfoBarLayout', () => ({ useStockInfoBarLayout: () => ({ fields: [] }) }))
vi.mock('./StockInfoBar', () => ({ StockInfoBar: () => null }))
vi.mock('./charts/LightweightDaily', () => ({
  LightweightDaily: ({ customIndicatorValues }: any) => <output>{customIndicatorValues?.times[0]}</output>,
}))
vi.mock('./charts/LightweightIntraday', () => ({
  LightweightIntraday: ({ customIndicatorValues }: any) => <output>{customIndicatorValues?.times[0]}</output>,
}))

const today = '2026-11-06'
const date = '2026-11-05'
const range = { start: '2026-05-01', end: today }
const daily = [{ date, close: 10, open: 10, high: 11, low: 9 }]
const minute = [{ ...daily[0], datetime: `${date} 09:31:00`, volume: 100, amount: 1000 }]
const chart = (id: string) => ({ period: BUILTIN_PERIODS.find(p => p.id === id)!, range, days: 1, indicators: true })
let root: Root, host: HTMLDivElement, client: QueryClient

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  host = document.createElement('div')
  root = createRoot(host)
  client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } })
  const definition = legacyChartIndicator()
  const selection = [{ id: definition.id, parameters: { N: 3 } }]
  client.setQueryData(QK.chartIndicatorLibrary, {
    library: { version: 1, definitions: [definition], views: { daily: selection, minute: selection } }, revision: '1',
  })
  vi.spyOn(api, 'klineDaily').mockImplementation(async symbol => ({ symbol, rows: daily }))
  vi.spyOn(api, 'klineMinute').mockImplementation(async symbol => ({ symbol, date, rows: minute }))
  vi.spyOn(api, 'klineMinuteRange').mockImplementation(async symbol => ({
    symbol, requested_days: 1, sessions: [{ date, rows: minute, prev_close: 10 }], asset_type: 'stock', source: 'local',
  }))
  vi.spyOn(api, 'evaluateChartIndicators').mockImplementation(async body => ({
    times: body.rows.map(r => r.time), results: [], errors: [], warnings: [], cache_hit: false, elapsed_ms: 1,
  }))
  vi.spyOn(api, 'syncMinuteSingle')
})

afterEach(() => {
  act(() => root.unmount())
  client.clear()
  vi.restoreAllMocks()
})

async function warm(view: PreviewPrefetch, neighbors = ['A', 'B', 'B']) {
  const library = client.getQueryData<IndicatorLibraryResponse>(QK.chartIndicatorLibrary)?.library
  for (const task of stockPreviewTasks(client, 'A', neighbors, { ...view, library }, range, undefined, false)) await task()
}

it('日 K 和右侧分时使用邻股自己的交易日，切入后直接显示预取的指标', async () => {
  const primary = chart('daily')
  await warm({ today, primary, side: chart('intraday') })
  expect(api.klineDaily).toHaveBeenCalledTimes(1)
  expect(api.klineMinuteRange).not.toHaveBeenCalled()
  expect(vi.mocked(api.klineMinute).mock.calls.map(call => call.slice(0, 2))).toEqual([['B', date]])
  expect(vi.mocked(api.evaluateChartIndicators).mock.calls.map(([body]) =>
    [body.symbol, body.timeframe, body.period_code, body.definitions[0].parameters[0].value],
  )).toEqual([['B', 'daily', 5, 3], ['B', 'minute', undefined, 3]])
  await act(async () => {
    root.render(<QueryClientProvider client={client}>
      <StockPanel symbol="B" renderer="lightweight" customIndicators period={primary.period} dateRange={range} hideInfoBar showIntraday={false} />
      <StockIntradayChart symbol="B" renderer="lightweight" customIndicators date={date} />
    </QueryClientProvider>)
    await import('./charts/CustomChart')
  })
  await vi.waitFor(async () => {
    await act(async () => {})
    expect([...host.querySelectorAll('output')].map(o => o.textContent)).toEqual([date, minute[0].datetime])
  })
  expect(api.evaluateChartIndicators).toHaveBeenCalledTimes(2)
  expect(api.klineDaily).toHaveBeenCalledTimes(1)
  expect(api.klineMinute).toHaveBeenCalledTimes(1)
})

it.each(['weekly', 'm5', 'intraday'])('%s 重采样或合并行情后复用邻股指标，不触发数据补齐', async id => {
  const primary = chart(id)
  await warm({ today, primary })
  expect(api.evaluateChartIndicators).toHaveBeenCalledTimes(1)
  expect(api.syncMinuteSingle).not.toHaveBeenCalled()
  await act(async () => root.render(<QueryClientProvider client={client}>
    {id === 'intraday' ? <StockMultiDayIntradayChart symbol="B" renderer="lightweight" days={1} customIndicators />
      : <StockPanel symbol="B" renderer="lightweight" customIndicators compactDaily period={primary.period}
          dateRange={range} minuteDays={1} hideInfoBar showIntraday={false} />}
  </QueryClientProvider>))
  await vi.waitFor(async () => {
    await act(async () => {})
    expect(host.querySelector('output')?.textContent).toContain(date)
  })
  expect(api.evaluateChartIndicators).toHaveBeenCalledTimes(1)
})

it('指标全部隐藏或没有邻股时不发送指标请求', async () => {
  const view = { today, primary: chart('daily') }
  expect(stockPreviewTasks(client, 'A', ['A'], view, range, undefined, false)).toHaveLength(0)
  client.setQueryData(QK.chartIndicatorLibrary, { library: { views: { daily: [{ visible: false }] } } })
  await warm(view)
  expect(api.evaluateChartIndicators).not.toHaveBeenCalled()
})

it('预取失败只尝试一次，不泄漏到当前股票，另一侧仍可预取', async () => {
  vi.mocked(api.klineDaily).mockRejectedValueOnce(new Error('该股暂无行情'))
  await warm({ today, primary: chart('daily'), side: chart('intraday') }, ['B', 'C'])
  expect(vi.mocked(api.klineDaily).mock.calls.map(args => [args[0], args.at(-1)])).toEqual([['B', true], ['C', true]])
  expect(vi.mocked(api.klineMinute).mock.calls.map(args => args[0])).toEqual(['C'])
  expect(vi.mocked(api.evaluateChartIndicators).mock.calls.map(([body]) => body.symbol)).toEqual(['C', 'C'])
})

it('预取命中时不重复请求，行情刷新后按新版本重新计算', async () => {
  const view = { today, primary: chart('daily') }
  await warm(view)
  await warm(view)
  expect(api.evaluateChartIndicators).toHaveBeenCalledTimes(1)
  await client.invalidateQueries({ queryKey: ['kline', 'B'] })
  vi.mocked(api.klineDaily).mockResolvedValueOnce({ symbol: 'B', rows: [{ ...daily[0], close: 11 }] })
  await warm(view)
  expect(vi.mocked(api.evaluateChartIndicators).mock.calls.map(([body]) => body.rows[0].close)).toEqual([10, 11])
})

it('策略复盘只预取指定交易日的分时，跳过实时和多日查询', async () => {
  await warm({ today, primary: chart('intraday'), strategyDate: date })
  expect(vi.mocked(api.klineMinute).mock.calls[0].slice(0, 3)).toEqual(['B', date, false])
  expect(api.klineMinuteRange).not.toHaveBeenCalled()
  expect(api.syncMinuteSingle).not.toHaveBeenCalled()
})

it('弹窗退出动画期间不启动队列中尚未发出的预取', async () => {
  function Quote() {
    const [present] = usePresence()
    return <div data-present={present}>
      <StockPanel symbol="A" infoBarOnly dateRange={range} prefetchSymbols={['B']}
        prefetchView={{ today, primary: chart('daily') }} />
    </div>
  }
  client.setQueryData(QK.kline('A', range.start, range.end), { symbol: 'A', rows: daily })
  const render = (open: boolean) => act(async () => root.render(<QueryClientProvider client={client}>
    <AnimatePresence>{open && <Quote key="quote" />}</AnimatePresence>
  </QueryClientProvider>))
  await render(true)
  await render(false)
  expect(host.querySelector('[data-present="false"]')).not.toBeNull()
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 250)) })
  expect(api.klineDaily).not.toHaveBeenCalled()
})
