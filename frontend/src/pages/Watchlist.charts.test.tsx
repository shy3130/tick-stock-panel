// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { api, type KlineRow } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { useWatchlistDailyBatch } from '@/lib/useWatchlistDailyBatch'
import { Watchlist } from './Watchlist'

vi.mock('@/extensions/ExtensionSlot', () => ({ ExtensionSlot: () => null }))
const config = vi.hoisted(() => ({ days: 12, industry: false }))
vi.mock('@/lib/watchlist-columns', async importOriginal => {
  const mod = await importOriginal<typeof import('@/lib/watchlist-columns')>()
  return { ...mod, loadColumnConfig: async () => [...mod.BUILTIN_COLUMNS
    .filter(c => ['builtin:symbol', 'builtin:candle', 'builtin:intraday'].includes(c.id))
    .map(c => ({ ...c, visible: true, ...(c.id === 'builtin:candle' && { candleConfig: { days: config.days } }) })),
    ...(config.industry ? ['demo', 'other'].map(id => ({
      ...mod.createExtColumn(id, '示例', '行业'), visible: true,
      extDisplay: { displayMode: 'tag', separator: '|' },
    })) : []),
  ] }
})
vi.mock('@/lib/useSharedQueries', () => ({
  usePreferences: () => ({ data: { minute_intraday_refresh: false } }),
  useCapabilities: () => ({ data: { capabilities: { 'kline.minute.batch': {} } } }),
  useQuoteStatus: () => ({ data: { running: false } }),
}))
vi.mock('@/components/stock-table/MiniCandlestick', () => ({
  MiniCandlestick: ({ rows }: { rows: KlineRow[] }) => <output data-chart="daily" data-bars={JSON.stringify(rows)}>{rows.length}</output>,
}))
vi.mock('@/components/stock-table/MiniIntraday', () => ({
  MiniIntraday: ({ rows }: { rows: unknown[] }) => <output data-chart="minute">{rows.length}</output>,
}))

const existing = '600000.SH'
const added = '000001.SZ'
const daily = ['2026-11-03', '2026-11-04'].map(date => ({ date, open: 10, high: 11, low: 9, close: 10 }))
const minute = ['09:31', '09:32'].map(time => ({ ...daily[1], datetime: `2026-11-04T${time}:00`, volume: 1, amount: 1000 }))
const host = document.createElement('div')
let root: ReturnType<typeof createRoot>
let client: QueryClient

beforeEach(() => {
  config.days = 12
  config.industry = false
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.useFakeTimers()
  document.body.append(host)
  root = createRoot(host)
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
})

it('keeps the one-day watchlist candle and refreshes its volume when the trading day rolls over', async () => {
  config.days = 1
  vi.stubGlobal('fetch', vi.fn(async () => new Response('{}')))
  vi.spyOn(api, 'watchlistList').mockResolvedValue({ symbols: [{ symbol: existing, added_at: daily[0].date }] })
  vi.spyOn(api, 'watchlistGroups').mockResolvedValue({ groups: [] })
  const history = vi.spyOn(api, 'klineDailyBatch').mockResolvedValue({ data: { [existing]: daily } })
  vi.spyOn(api, 'klineMinuteBatch').mockResolvedValue({ data: {} })
  const quote = (date: string, volume: number) => ({
    as_of: date, elapsed_ms: 0, rows: [{ symbol: existing, asset_type: 'stock', ...daily[1], date, volume }],
  })
  vi.spyOn(api, 'watchlistEnriched').mockResolvedValue(quote(daily[1].date, 12))
  await act(async () => root.render(<MemoryRouter><QueryClientProvider client={client}><Watchlist /></QueryClientProvider></MemoryRouter>))
  await settle()
  const bars = (): KlineRow[] => JSON.parse(host.querySelector<HTMLOutputElement>('[data-chart="daily"]')!.dataset.bars!)
  expect(bars()).toEqual([{ ...daily[1], volume: 12 }])
  await act(async () => { client.setQueryData(QK.watchlistEnriched(''), quote('2026-11-05', 43)) })
  await settle()
  expect(bars()).toEqual([{ ...daily[1], date: '2026-11-05', volume: 43 }])
  expect(history).toHaveBeenCalledTimes(1)
})

async function settle() {
  for (let i = 0; i < 5; i++) await act(async () => { await vi.advanceTimersByTimeAsync(20) })
}

it('filters the current group by asset or exact industry without changing memberships or fetching again', async () => {
  config.industry = true
  const rows = [
    { symbol: existing, asset_type: 'stock', demo__行业: '银行|金融|银行' },
    { symbol: added, asset_type: 'stock', demo__行业: '银行服务', other__行业: '银行' },
    { symbol: '510300.SH', asset_type: 'etf', demo__行业: '银行' },
    { symbol: '000001.SH', asset_type: 'index' },
  ].map(r => ({ ...r, close: 10 }))
  const payload = { rows, as_of: null, elapsed_ms: 0 }
  vi.stubGlobal('fetch', vi.fn(async () => new Response('{}')))
  vi.spyOn(api, 'watchlistList').mockResolvedValue({
    symbols: rows.map(r => ({ symbol: r.symbol, added_at: '', group_ids: r.symbol === added ? ['g'] : [] })),
  })
  vi.spyOn(api, 'watchlistGroups').mockResolvedValue({ groups: [{ id: 'g', name: '示例组', color: 'sky' }] })
  const request = vi.spyOn(api, 'watchlistEnriched').mockResolvedValue(payload)
  vi.spyOn(api, 'klineDailyBatch').mockResolvedValue({ data: {} })
  vi.spyOn(api, 'klineMinuteBatch').mockResolvedValue({ data: {} })
  await act(async () => root.render(<MemoryRouter><QueryClientProvider client={client}><Watchlist /></QueryClientProvider></MemoryRouter>))
  await settle()
  request.mockClear()
  const symbols = () => [...host.querySelectorAll('tbody tr')].map(tr => tr.textContent?.match(/\d{6}\.[A-Z]{2}/)?.[0])
  const category = (label: string) => [...host.querySelectorAll<HTMLButtonElement>('[aria-label="自选分类"] button')]
    .find(b => b.textContent?.includes(label))
  expect(category('股票')?.textContent).toContain('2')
  const industry = host.querySelector<HTMLSelectElement>('[aria-label="按行业筛选"]')!
  const banks = [...industry.options].filter(o => o.text.startsWith('银行 '))
  expect(banks.map(o => o.text)).toEqual(['银行 · 行业 (demo) (1)', '银行 · 行业 (other) (1)'])
  await act(async () => {
    industry.value = banks[0].value
    industry.dispatchEvent(new Event('change', { bubbles: true }))
  })
  expect(symbols()).toEqual([existing])
  const key = QK.watchlistEnriched('demo.行业,other.行业')
  await act(async () => {
    client.setQueryData(key, {
      ...payload, rows: rows.map(r => ({ ...r, demo__行业: null })),
    })
  })
  await settle()
  expect(host.textContent).toContain('没有符合条件的标的')
  await act(async () => client.setQueryData(key, payload))
  await settle()
  expect(symbols()).toEqual([existing])
  await act(async () => category('指数')!.click())
  expect(symbols()).toEqual(['000001.SH'])
  await act(async () => category('ETF')!.click())
  expect(symbols()).toEqual(['510300.SH'])
  await act(async () => host.querySelector<HTMLButtonElement>('[aria-label="重置全部筛选"]')!.click())
  expect(symbols()).toHaveLength(4)
  await act(async () => category('指数')!.click())
  const group = [...host.querySelectorAll<HTMLButtonElement>('[role="tab"]')].find(b => b.textContent?.includes('示例组'))
  await act(async () => group!.click())
  expect(symbols()).toEqual([added])
  expect(industry.textContent).not.toContain('金融')
  expect(request).not.toHaveBeenCalled()
})

afterEach(async () => {
  await act(async () => root.unmount())
  client.clear()
  host.remove()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

it.each([1, 65])('loads both charts after a quick add to %i existing rows while enriched is delayed and polling is off', async count => {
  const entries = Array.from({ length: count }, (_, i) => `${600000 + i}.SH`)
  const list = () => ({ symbols: entries.map(symbol => ({ symbol, added_at: '2026-11-04' })) })
  const enriched = () => ({ rows: entries.map(symbol => ({ symbol, asset_type: 'stock', close: 10 })), as_of: null, elapsed_ms: 0 })
  let release!: () => void
  const blocked = new Promise<void>(resolve => { release = resolve })
  vi.stubGlobal('fetch', vi.fn(async () => new Response('{}')))
  vi.spyOn(api, 'watchlistList').mockImplementation(async () => list())
  vi.spyOn(api, 'watchlistGroups').mockResolvedValue({ groups: [] })
  vi.spyOn(api, 'watchlistEnriched').mockImplementation(async () => {
    if (entries.includes(added)) await blocked
    return enriched()
  })
  vi.spyOn(api, 'watchlistAdd').mockImplementation(async symbol => { entries.push(symbol); return list() })
  vi.spyOn(api, 'instrumentSearch').mockResolvedValue({ results: [{ symbol: added, name: '新股', code: '000001' }] })
  const dailyRequest = vi.spyOn(api, 'klineDailyBatch').mockImplementation(async symbols => ({ data: Object.fromEntries(symbols.map(s => [s, daily])) }))
  vi.spyOn(api, 'klineMinuteBatch').mockImplementation(async symbols => ({ data: Object.fromEntries(symbols.map(s => [s, minute])) }))
  const counts = (symbol: string) => {
    const row = Array.from(host.querySelectorAll('tbody tr')).find(tr => tr.textContent?.includes(symbol))
    return Array.from(row?.querySelectorAll('output[data-chart]') ?? [], el => el.textContent)
  }
  await act(async () => root.render(<MemoryRouter><QueryClientProvider client={client}><Watchlist /></QueryClientProvider></MemoryRouter>))
  await settle()
  expect(counts(existing)).toEqual(['2', '2'])
  dailyRequest.mockClear()
  const input = host.querySelector<HTMLInputElement>('input[placeholder="搜索…"]')!
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, '000001')
    input.dispatchEvent(new Event('input', { bubbles: true }))
  })
  await settle()
  const add = host.querySelector<HTMLButtonElement>(`button[aria-label="快速加入自选 ${added}"]`)!
  await act(async () => add.click())
  await settle()
  await act(async () => release())
  await settle()
  expect(counts(added)).toEqual(['2', '2'])
  expect(counts(existing)).toEqual(['2', '2'])
  expect(dailyRequest.mock.calls.map(([symbols]) => symbols)).toEqual([[added]])
})

it('fills the latest daily scope after an older request finishes and retries empty results on explicit refresh', async () => {
  let release!: () => void
  const blocked = new Promise<void>(resolve => { release = resolve })
  const request = vi.spyOn(api, 'klineDailyBatch')
    .mockImplementationOnce(async () => { await blocked; return { data: { [existing]: daily } } })
    .mockResolvedValueOnce({ data: {} })
    .mockImplementation(async symbols => ({ data: Object.fromEntries(symbols.map(s => [s, daily])) }))
  function Probe({ symbols, events }: { symbols: string[]; events: boolean }) {
    const query = useWatchlistDailyBatch(symbols, 12, true, events)
    return <output>{symbols.map(symbol => query.data?.data[symbol]?.length ?? '-').join(',')}</output>
  }
  async function render(symbols: string[], events = false) {
    await act(async () => root.render(<QueryClientProvider client={client}><Probe symbols={symbols} events={events} /></QueryClientProvider>))
    await settle()
  }
  await render([existing])
  await render([existing, added])
  expect(request).toHaveBeenCalledTimes(1)
  await act(async () => release())
  await settle()
  await render([existing, added])
  expect(host.textContent).toBe('2,0')
  expect(request.mock.calls.map(([symbols]) => symbols)).toEqual([[existing], [added]])
  await act(async () => { await client.invalidateQueries({ queryKey: QK.watchlistKlineBatch(12) }) })
  await settle()
  expect(host.textContent).toBe('2,2')
  expect(request).toHaveBeenLastCalledWith([existing, added], 12, false, undefined)
  request.mockClear()
  await render([existing, added], true)
  expect(request.mock.calls).toEqual([[[existing, added], 12, true, undefined]])
  await render([existing, added])
  expect(request).toHaveBeenCalledTimes(1)
})

it('keeps one stock across sorting, refreshes and group cards when an older backend returns duplicates', async () => {
  const target = '600327.SH'
  const entries = [{ symbol: target, added_at: '2026-11-04' }, { symbol: existing, added_at: '2026-11-04' }]
  const targetRow = { symbol: target, name: '大东方', asset_type: 'stock', close: 6.53 }
  const otherRow = { symbol: existing, name: '测试股', asset_type: 'stock', close: 10 }
  const payload = { rows: [targetRow, { ...targetRow }, otherRow], as_of: null, elapsed_ms: 0 }
  vi.stubGlobal('fetch', vi.fn(async () => new Response('{}')))
  vi.spyOn(api, 'watchlistList').mockResolvedValue({ symbols: entries })
  vi.spyOn(api, 'watchlistGroups').mockResolvedValue({ groups: [] })
  vi.spyOn(api, 'watchlistEnriched').mockResolvedValue(payload)
  vi.spyOn(api, 'klineDailyBatch').mockResolvedValue({ data: {} })
  vi.spyOn(api, 'klineMinuteBatch').mockResolvedValue({ data: {} })
  await act(async () => root.render(<MemoryRouter><QueryClientProvider client={client}><Watchlist /></QueryClientProvider></MemoryRouter>))
  await settle()
  for (let i = 0; i < 4; i++) {
    expect(host.querySelectorAll('tbody tr')).toHaveLength(2)
    const heading = [...host.querySelectorAll('th')].find(el => el.textContent?.includes('代码'))!
    await act(async () => heading.click())
    await settle()
  }
  await act(async () => client.setQueryData(QK.watchlistEnriched(''), {
    ...payload, rows: [otherRow, { ...targetRow, close: 6.6 }, { ...targetRow, close: 6.6 }],
  }))
  await settle()
  expect(host.querySelectorAll('tbody tr')).toHaveLength(2)
  const grouped = host.querySelector<HTMLButtonElement>('button[aria-label="分组卡片视图"]')!
  await act(async () => grouped.click())
  await settle()
  expect(host.querySelectorAll('button[aria-label^="快速加入自选"]')).toHaveLength(0)
  expect([...host.querySelectorAll('button')].filter(el => el.textContent?.includes(target))).toHaveLength(1)
})
