// @vitest-environment jsdom
import { act, useState, type ComponentProps } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { StrategyBacktestResult, StrategyBacktestTrade } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import type { TradeNavItem } from '../tradeNav'
import { TradeKlineModal } from './TradeKlineModal'
import { PicksSymbolKlineModal } from './PicksSymbolKlineModal'

let panel: Record<string, any>
vi.mock('@/components/StockPanel', () => ({ StockPanel: (props: Record<string, any>) => {
  panel = props
  return <div>
    <button onClick={() => props.onSelectDate('2026-10-12')}>选择历史日K</button>
    {props.showIntraday && <button onClick={() => props.onIntradayClose?.()}>收起分时图</button>}
  </div>
} }))
vi.mock('framer-motion', () => ({
  AnimatePresence: ({ children }: any) => children,
  motion: { div: ({ children, initial: _initial, animate: _animate, exit: _exit, transition: _transition, ...props }: any) => <div {...props}>{children}</div> },
}))

const first: StrategyBacktestTrade = {
  symbol: '600000.SH', name: '浦发银行', entry_date: '2026-09-01', exit_date: '2026-10-29',
  entry_price: 9.88, exit_price: 10.23, pnl_pct: 0.0354, pnl_amount: 350, duration: 38, exit_reason: 'signal',
}
let root: Root
let host: HTMLDivElement
let close: ReturnType<typeof vi.fn>
let client: QueryClient
beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  host = document.createElement('div'); document.body.append(host); root = createRoot(host)
  close = vi.fn()
  client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
})
afterEach(async () => { await act(async () => root.unmount()); client.clear(); host.remove() })
const render = (props: Partial<ComponentProps<typeof TradeKlineModal>> = {}) => act(async () => {
  root.render(<QueryClientProvider client={client}><TradeKlineModal trade={first} onClose={close} {...props} /></QueryClientProvider>)
})
async function click(label: string) {
  const button = [...host.querySelectorAll('button')].find(b => (b.getAttribute('aria-label') ?? b.textContent?.trim()) === label)
  expect(button).toBeTruthy()
  await act(async () => button!.click())
}

it('uses Lightweight Charts and fits the entire trade with explicit buy/sell and holding annotations', async () => {
  await render()
  expect(panel.renderer).toBe('lightweight')
  expect(panel.visibleBars).toBe('all')
  expect(panel.dateRange).toEqual({ start: '2026-07-18', end: '2026-11-18' })
  expect(panel.ranges).toEqual([expect.objectContaining({ start: '2026-09-01', end: '2026-10-29' })])
  expect(panel.markers).toEqual([
    expect.objectContaining({ date: '2026-09-01', kind: 'buy', label: '买 9.88', trade: { chartPrice: 9.88 } }),
    expect.objectContaining({ date: '2026-10-29', kind: 'sell', label: '卖 10.23', trade: { chartPrice: 10.23 } }),
  ])
  expect(panel.priceLines.map((line: any) => line.value)).toEqual([9.88, 10.23])
  expect(panel.defaultMarkerStyle).toBe('candle')
  expect(panel.showLimitMarkers).not.toBe(false)
  expect(panel.showMarkerToggle).not.toBe(false)
  expect(panel.selectedDate).toBe('2026-09-01')
  expect(host.querySelector('[role="dialog"]')?.getAttribute('aria-modal')).toBe('true')
  expect(host.querySelector('[role="dialog"] button[aria-label="关闭交易回放"]')).not.toBeNull()
})

it('uses the same candle colors and trade markers for the full symbol replay', async () => {
  const result = { config: {}, trades: [first], per_symbol_stats: [] } as unknown as StrategyBacktestResult
  await act(async () => root.render(<PicksSymbolKlineModal symbol={first.symbol} result={result}
    periodStart={first.entry_date} periodEnd={first.exit_date} onClose={close} />))
  expect(panel.renderer).toBe('lightweight')
  expect(panel.defaultMarkerStyle).toBe('candle')
  expect(panel.showLimitMarkers).not.toBe(false)
  expect(panel.showMarkerToggle).not.toBe(false)
  expect(panel.markers).toMatchObject([
    { kind: 'buy', label: '买 9.88', trade: {} }, { kind: 'sell', label: '卖 10.23', trade: {} },
  ])
})

it('aligns exchange fills from an HFQ result to the QFQ replay axes', async () => {
  client.setQueryData(QK.kline(first.symbol, '2026-07-18', '2026-11-18'), {
    symbol: first.symbol,
    rows: [
      { date: first.entry_date, close: 5, raw_close: 10 },
      { date: first.exit_date, close: 10, raw_close: 10 },
    ],
  })
  await render({ priceBasis: 'hfq', config: { matching: 'open_t+1' } })
  expect(panel.priceLines.map((line: any) => line.value)).toEqual([4.94, 10.23])
  expect(panel.priceLines[0].fills[0]).toMatchObject({ minute: '09:30', text: '买 09:30 4.94 · 原价 9.88' })
  expect(panel.markers[0]).toMatchObject({ label: '买 4.94 · 原价 9.88', trade: { chartPrice: 4.94 } })
})

it('keeps the recorded minute and uses the completed run’s opening exit on the actual exit day', async () => {
  const trade = { ...first, entry_date: '2026-10-29T09:35:00', exit_date: '2026-10-30',
    entry_price: 31.35, exit_price: 32, exit_reason: 'max_hold' }
  await render({ trade, minuteStrategy: true, config: { entry_fill: 'close_t', exit_fill: 'open_t+1' } })
  expect(panel.priceLines.flatMap((line: any) => line.fills)).toEqual([
    { date: '2026-10-29', minute: '09:35', kind: 'buy', text: '买 09:35 31.35' },
    { date: '2026-10-30', minute: '09:30', kind: 'sell', text: '卖 09:30 32.00' },
  ])
  await click('查看卖出日')
  expect(host.querySelector('[aria-label="查看卖出日"]')?.textContent).toContain('开盘')
  expect(panel.selectedDate).toBe('2026-10-30')
})

it('does not invent intraday times for unrecorded exits or substitute the signal minute', async () => {
  const config = { entry_fill: 'open_t+1', exit_fill: 'open_t+1' }
  for (const extra of [{ exit_reason: 'stop_loss' }, { exit_reason: 'end' }, { blocked_exit_days: 1 }]) {
    await render({ trade: { ...first, ...extra }, config })
    expect(panel.priceLines[1].fills).toHaveLength(0)
    expect(host.querySelector('[aria-label="查看卖出日"]')?.textContent).toContain('时间未记录')
  }
  await render({ config: { ...config, minute_fill: true } })
  expect(panel.priceLines.flatMap((line: any) => line.fills)).toEqual([])
  await render({ config: { entry_fill: 'open_t', exit_fill: 'close_t' } })
  expect(panel.priceLines.flatMap((line: any) => line.fills.map((fill: any) => fill.minute))).toEqual(['09:30', '15:00'])
  await render({ config: { exit_fill: 'signal_next_minute' }, trade: { ...first, exit_signal_date: '2026-10-29 10:54' } })
  expect(panel.priceLines[1].fills).toEqual([])
})

it('prefers explicit execution times to the daily matching options, including auction orders', async () => {
  await render({ config: { matching: 'close_t' }, trade: { ...first, entry_fill_time: '09:30',
    exit_date: '2026-10-29 10:54:00', exit_reason: 'stop_loss' } })
  expect(panel.priceLines[0].fills[0].minute).toBe('09:30')
  expect(panel.priceLines[1].fills[0].minute).toBe('10:54')
  await render({ config: { matching: 'open_t+1' }, minuteStrategy: true })
  expect(panel.priceLines[0].fills).toEqual([])
})

it('preserves ETF three-decimal fill prices in the summary, markers and price lines', async () => {
  await render({ assetType: 'etf', trade: { ...first, symbol: '159558.SZ', entry_price: 0.817, exit_price: 0.823 } })
  expect(host.textContent).toContain('0.817')
  expect(host.textContent).toContain('0.823')
  expect(panel.priceLines.map((line: any) => line.label)).toEqual(['买入价 0.817', '卖出价 0.823'])
  expect(panel.markers[0].label).toContain('0.817')
  expect(panel.markers[1].label).toContain('0.823')
})

it('resolves price precision from metadata for older results without an asset type and keeps the callback stable', async () => {
  const trade = { ...first, symbol: '159558.SZ', entry_price: 0.817, exit_price: 0.823 }
  await render({ trade })
  const onAssetType = panel.onAssetType
  await act(async () => onAssetType('etf'))
  expect(panel.onAssetType).toBe(onAssetType)
  expect(panel.priceLines[0].label).toBe('买入价 0.817')
  await act(async () => onAssetType('etf'))
  expect(panel.onAssetType).toBe(onAssetType)
  await render({ trade: first })
  expect(panel.priceLines[0].label).toBe('买入价 9.88')
})

it('selects entry/exit days, preserves clicked history and can reopen a dismissed intraday pane', async () => {
  await render()
  await click('分时')
  expect(panel.showIntraday).toBe(true)
  expect(panel.selectedDate).toBe('2026-09-01')
  await click('查看卖出日')
  expect(panel.selectedDate).toBe('2026-10-29')
  expect(panel.showIntraday).toBe(true)
  await click('选择历史日K')
  expect(panel.selectedDate).toBe('2026-10-12')
  await click('收起分时图')
  expect(panel.showIntraday).toBe(false)
  await click('分时')
  expect(panel.showIntraday).toBe(true)
  expect(panel.selectedDate).toBe('2026-10-12')
  await click('查看买入日')
  expect(panel.selectedDate).toBe('2026-09-01')
  await act(async () => panel.onToggleSideIntraday())
  expect(panel.showIntraday).toBe(false)
  await click('查看卖出日')
  expect(panel.showIntraday).toBe(true)
  expect(host.querySelector('[aria-label="查看卖出日"]')?.getAttribute('aria-pressed')).toBe('true')
})

it('resets the selected date when navigating another trade of the same symbol while retaining intraday mode', async () => {
  const second = { ...first, entry_date: '2026-10-15', exit_date: '2026-11-05' }
  const items: TradeNavItem[] = [first, second].map((trade, i) => ({ key: String(i), rowIdx: i, trade }))
  function Harness() {
    const [current, setCurrent] = useState(items[0])
    return <TradeKlineModal trade={current.trade} navItems={items} currentKey={current.key}
      onNavigate={setCurrent} onClose={close} />
  }
  await act(async () => root.render(<QueryClientProvider client={client}><Harness /></QueryClientProvider>))
  await click('选择历史日K')
  await act(async () => host.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true })))
  expect(panel.selectedDate).toBe('2026-10-15')
  expect(panel.showIntraday).toBe(true)
  expect(panel.markers.map((marker: any) => marker.date)).toEqual(['2026-10-15', '2026-11-05'])
  await act(async () => host.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowLeft', bubbles: true })))
  expect(panel.selectedDate).toBe('2026-09-01')
})

it('keeps both directions on a same-day trade and merges coincident price lines', async () => {
  await render({ assetType: 'etf', trade: {
    ...first, symbol: '512890.SH', entry_date: '2026-11-05 10:03', exit_date: '2026-11-05 14:20',
    entry_price: 1.237, exit_price: 1.237, duration: 0,
  } })
  expect(host.textContent).toContain('10:03')
  expect(host.textContent).toContain('14:20')
  expect(panel.markers.map((marker: any) => marker.kind)).toEqual(['buy', 'sell'])
  expect(panel.priceLines).toHaveLength(1)
  expect(panel.priceLines[0].label).toBe('买卖价 1.237')
  expect(panel.priceLines[0].fills.map((fill: any) => fill.text)).toEqual(['买 10:03 1.237', '卖 14:20 1.237'])
})

it('closes with Escape or its labeled button, and starts a reopened trade at the entry day', async () => {
  await render()
  await click('选择历史日K')
  await act(async () => document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })))
  expect(close).toHaveBeenCalledOnce()
  await click('关闭交易回放')
  expect(close).toHaveBeenCalledTimes(2)
  await render({ trade: null })
  expect(host.querySelector('[role="dialog"]')).toBeNull()
  await render()
  expect(panel.selectedDate).toBe('2026-09-01')
  expect(panel.showIntraday).toBe(false)
})

it('keeps the auction execution time and maps it to the opening point, then shows every partial sale', async () => {
  client.setQueryData(QK.kline(first.symbol, '2026-07-18', '2026-11-18'), {
    symbol: first.symbol,
    rows: [
      { date: first.entry_date, close: 10, raw_close: 10 },
      { date: first.exit_date, close: 10, raw_close: 10 },
    ],
  })
  const leg = { date: first.exit_date, time: '09:25', price: first.exit_price, shares: 100, value: 1020 }
  await render({ trade: { ...first, exit_fill_time: '09:25', exit_fills: [leg] }, minuteStrategy: true })
  expect(host.textContent).toContain('09:25 竞价卖出')
  expect(panel.priceLines[1].fills[0]).toMatchObject({ minute: '09:30', text: expect.stringContaining('09:25') })
  await render({ trade: { ...first, exit_fill_time: '14:52', exit_fills: [
    { ...leg, time: '14:51' }, { ...leg, time: '14:52', shares: 200 },
  ] }, minuteStrategy: true })
  expect(host.textContent).toContain('14:52 全部卖完')
  expect(panel.priceLines[1].fills.map((f: { minute: string }) => f.minute)).toEqual(['14:51', '14:52'])
})

it('keeps every sell fill readable even when price markers overlap and opens the correct day', async () => {
  const fills = Array.from({ length: 5 }, (_, i) => ({
    date: i === 0 ? '2026-10-28' : first.exit_date, time: `14:5${i + 1}`,
    price: first.exit_price, shares: i === 2 ? 200 : 100, value: 1020,
  }))
  await render({ trade: { ...first, exit_fills: fills, exit_fill_time: '14:55' }, minuteStrategy: true })
  const buttons = host.querySelectorAll('[aria-label="分笔卖出"] button')
  expect(buttons).toHaveLength(5)
  expect(buttons[0].textContent).toContain('10-28 14:51')
  expect(buttons[2].textContent).toContain('10.23 × 200 股')
  await act(async () => (buttons[0] as HTMLButtonElement).click())
  expect(panel.selectedDate).toBe('2026-10-28')
  expect(panel.showIntraday).toBe(true)
  await render({ trade: first })
  expect(host.querySelector('[aria-label="分笔卖出"]')).toBeNull()
})
