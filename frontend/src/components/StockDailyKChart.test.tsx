// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { KlineRow } from '@/lib/api'
import { DEFAULT_STOCK_PREVIEW_PERIODS, findPeriodSpec } from '@/lib/kline-periods'
import { StockDailyKChart } from './StockDailyKChart'

const fixture = vi.hoisted(() => ({ rows: [
  { date: '2026-11-03', open: 10, high: 11, low: 10, close: 11, volume: 100, signal_limit_up: true, consecutive_limit_ups: 3 },
  { date: '2026-11-04', open: 11, high: 12, low: 10, close: 10.5, volume: 100, signal_limit_up: true, signal_broken_limit_up: true },
  { date: '2026-11-05', open: 10.5, high: 11, low: 10, close: 10.8, volume: 100 },
  { date: '2026-11-06', open: 10.2, high: 11.88, low: 9.72, close: 9.72, volume: 100, signal_limit_down: true, signal_broken_limit_up: true },
] as KlineRow[] }))
vi.mock('@tanstack/react-query', () => ({ useQuery: () => ({ data: fixture, isLoading: false, isError: false }) }))
vi.mock('@/lib/kline', async importOriginal => ({
  ...await importOriginal<typeof import('@/lib/kline')>(), klineDailyQueryOptions: vi.fn(() => ({})),
}))
vi.mock('./charts/LightweightDaily', () => ({ LightweightDaily: (props: any) => <output>{JSON.stringify(props)}</output> }))
vi.mock('./EChartsCandlestick', () => ({ EChartsCandlestick: (props: any) => <output>{JSON.stringify(props)}</output> }))
vi.mock('./charts/CustomChart', () => ({ CustomDaily: (props: any) => <output>{JSON.stringify(props)}</output> }))

let host: HTMLDivElement, root: Root
const originalRows = fixture.rows
beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  localStorage.clear()
  fixture.rows = originalRows
  host = document.createElement('div'); document.body.append(host); root = createRoot(host)
})
afterEach(async () => { await act(async () => root.unmount()); host.remove(); localStorage.clear() })
const props = () => JSON.parse(host.querySelector('output')!.textContent!)
const render = async (extra: Partial<Parameters<typeof StockDailyKChart>[0]> = {}) => act(async () => {
  root.render(<StockDailyKChart symbol="605365.SH" renderer="lightweight" {...extra} />)
})

it('moves volume comparison controls out of the custom daily toolbar while preserving legacy callers and preferences', async () => {
  localStorage.setItem('stock_volume_compare', JSON.stringify({ enabled: false, days: 7 }))
  await render({ customIndicators: true })
  expect([...host.querySelectorAll('button[aria-pressed]')].map(button => button.textContent)).toEqual(['缺口', '异动'])
  expect(host.querySelector('[aria-label="开启量能对比"]')).toBeNull()
  expect(host.querySelector('[aria-label="量能对比周期"]')).toBeNull()
  expect(props().volumeCompare).toBeUndefined()
  expect(props().activeIndicators).toBeUndefined()
  await render()
  expect(props().volumeCompare).toEqual({ enabled: false, days: 7 })
  expect(host.querySelector('[aria-label="开启量能对比"]')).not.toBeNull()
  expect((host.querySelector('[aria-label="量能对比周期"]') as HTMLSelectElement).value).toBe('7')
})

it('identifies limit events from existing signals, prioritizing a limit-down close over a broken limit-up', async () => {
  await render({ markers: [{ date: '2026-11-05', kind: 'buy', label: '策略买点' }] })
  expect((host.querySelector('[aria-label="异动显示方式"]') as HTMLSelectElement).value).toBe('label')
  expect(props().markerStyle).toBe('label')
  expect(props().markers).toEqual([
    expect.objectContaining({ label: '策略买点' }),
    expect.objectContaining({ date: '2026-11-03', event: 'limit_up', label: '3', color: '#FACC15' }),
    expect.objectContaining({ date: '2026-11-04', event: 'broken_limit_up', label: '炸', color: '#8B5CF6' }),
    expect.objectContaining({ date: '2026-11-06', event: 'limit_down', kind: 'sell', above: false, label: '跌', color: '#22D3EE' }),
  ])
  expect(props().markers[0].event).toBeUndefined()
})

it.each([
  ['bearish recovery', { open: 4.75, signal_limit_down_recovery: false }, 'limit_down_recovery'],
  ['bullish recovery', { open: 4.6, signal_limit_down_recovery: true }, 'limit_down_recovery'],
  ['doji recovery', { open: 4.7 }, 'limit_down_recovery'],
  ['no custom signal', { signal_limit_down_recovery: undefined }, 'limit_down_recovery'],
  ['not touching the raw limit', { raw_low: 9.01 }, undefined],
  ['still at the raw limit', { raw_close: 9.005 }, undefined],
  ['no-limit day overrides old signal', { limit_down_price: null, signal_limit_down_recovery: true }, undefined],
  ['invalid raw price', { raw_low: NaN, signal_limit_down_recovery: true }, undefined],
  ['missing raw price', { raw_close: undefined }, undefined],
  ['legacy recovery signal', { raw_low: undefined, raw_close: undefined, limit_down_price: undefined, signal_limit_down_recovery: true }, 'limit_down_recovery'],
  ['legacy absent signal', { raw_low: undefined, raw_close: undefined, limit_down_price: undefined }, undefined],
  ['sealed limit-down wins', { signal_limit_down: true }, 'limit_down'],
  ['broken limit-up wins a two-sided touch', { signal_broken_limit_up: true }, 'broken_limit_up'],
  ['sealed limit-up wins', { signal_limit_up: true }, 'limit_up'],
] as [string, Partial<KlineRow>, string | undefined][])('identifies %s from raw limit metadata without changing signal definitions', async (_name, patch, event) => {
  const row: KlineRow = { date: '2026-11-05', open: 4.75, high: 5, low: 4.5, close: 4.7, volume: 100,
    raw_low: 9, raw_close: 9.4, limit_down_price: 9.005, ...patch }
  fixture.rows = [row]
  await render()
  expect(props().markers.map((marker: { event?: string }) => marker.event)).toEqual(event ? [event] : [])
  expect(fixture.rows[0]).toEqual(row)
  await render({ renderer: 'echarts' })
  expect(props().markers.some((marker: { event?: string }) => marker.event === 'limit_down_recovery')).toBe(false)
  await render({ showLimitMarkers: false })
  expect(props().markers).toEqual([])
})

it('persists the style independently of the existing marker on/off switch', async () => {
  await render()
  const select = host.querySelector('[aria-label="异动显示方式"]') as HTMLSelectElement
  expect([...select.options].map(option => [option.value, option.text])).toEqual([['label', '文字'], ['candle', '颜色']])
  await act(async () => { select.value = 'candle'; select.dispatchEvent(new Event('change', { bubbles: true })) })
  expect(props().markerStyle).toBe('candle')
  expect(JSON.parse(localStorage.getItem('stock_daily_marker_style')!)).toBe('candle')
  const toggle = [...host.querySelectorAll('button')].find(button => button.textContent === '异动')!
  await act(async () => toggle.click())
  expect(props().markers).toEqual([])
  expect(select.disabled).toBe(true)
  await act(async () => toggle.click())
  expect(props().markers).toContainEqual(expect.objectContaining({ event: 'limit_up' }))
  await act(async () => root.unmount())
  root = createRoot(host)
  await render()
  expect(props().markerStyle).toBe('candle')
})

it('defaults replay to colored events and keeps same-day fills visible when events are hidden', async () => {
  const markers = [
    { date: '2026-11-03', kind: 'buy' as const, label: '买 10.80' },
    { date: '2026-11-04', kind: 'sell' as const, label: '卖 11.00' },
  ]
  await render({ defaultMarkerStyle: 'candle', markers })
  expect(props().markerStyle).toBe('candle')
  expect(localStorage.getItem('stock_daily_marker_style')).toBeNull()
  expect(props().markers).toContainEqual(expect.objectContaining({ date: markers[0].date, event: 'limit_up' }))
  const toggle = [...host.querySelectorAll('button')].find(button => button.textContent === '异动')!
  await act(async () => toggle.click())
  expect(props().markers).toEqual(markers)
  expect(props().showMarkers).not.toBe(false)
  await act(async () => toggle.click())
  expect(props().markers).toContainEqual(expect.objectContaining({ date: markers[1].date, event: 'broken_limit_up' }))
})

it('respects the stock detail text preference in a replay with a candle default', async () => {
  localStorage.setItem('stock_daily_marker_style', JSON.stringify('label'))
  await render({ defaultMarkerStyle: 'candle' })
  expect(props().markerStyle).toBe('label')
})

it('falls back from a saved arrow preference to text labels without discarding candle preferences', async () => {
  localStorage.setItem('stock_daily_marker_style', JSON.stringify('arrow'))
  await render()
  expect(props().markerStyle).toBe('label')
  expect((host.querySelector('[aria-label="异动显示方式"]') as HTMLSelectElement).value).toBe('label')
  expect(host.querySelector('option[value="arrow"]')).toBeNull()
})

it('rejects unknown saved styles and leaves legacy ECharts consumers on their existing behavior', async () => {
  localStorage.setItem('stock_daily_marker_style', JSON.stringify('unsupported'))
  await render()
  expect(props().markerStyle).toBe('label')
  await render({ renderer: 'echarts' })
  expect(host.querySelector('[aria-label="异动显示方式"]')).toBeNull()
  expect(props().markerStyle).toBeUndefined()
  expect(props().markers.some((marker: { event?: string }) => marker.event === 'limit_down')).toBe(false)
  expect(props().markers).toContainEqual(expect.objectContaining({ date: '2026-11-06', event: 'broken_limit_up' }))
})

it('hides the style selector wherever the existing event toggle is unavailable', async () => {
  await render({ showMarkerToggle: false })
  expect(host.querySelector('[aria-label="异动显示方式"]')).toBeNull()
  await render({ showLimitMarkers: false })
  expect(host.querySelector('[aria-label="异动显示方式"]')).toBeNull()
})

it('缺口开关默认关闭，开启后持久化并在切股、周K及分钟周期下保持', async () => {
  await render({ symbol: '605365.SH' })
  const gapButton = () => [...host.querySelectorAll('button')].find(button => button.textContent === '缺口')
  expect(gapButton()?.getAttribute('aria-pressed')).toBe('false')
  expect(props().showGaps).toBe(false)

  await act(async () => gapButton()!.click())
  expect(gapButton()?.getAttribute('aria-pressed')).toBe('true')
  expect(props().showGaps).toBe(true)
  expect(JSON.parse(localStorage.getItem('stock_daily_show_gaps')!)).toBe(true)

  // 卸载重开并切换到其他个股（模拟切股与重开弹窗），缺口开关仍保持打开
  await act(async () => root.unmount())
  root = createRoot(host)
  await render({
    symbol: '000001.SZ',
    period: { id: 'weekly', label: '周', family: 'daily_plus', unit: 'week', multiplier: 1, tdxPeriodCode: 6, requiresMinuteCap: false, builtin: true },
  })
  expect(gapButton()?.getAttribute('aria-pressed')).toBe('true')
  expect(props().showGaps).toBe(true)

  // 切换到分钟周期时同样保留缺口开关与叠加传递
  await render({
    symbol: '000001.SZ',
    period: { id: 'm5', label: '5分', family: 'minute', unit: 'minute', multiplier: 5, tdxPeriodCode: 1, requiresMinuteCap: true, builtin: true },
  })
  expect(gapButton()?.getAttribute('aria-pressed')).toBe('true')
  expect(props().showGaps).toBe(true)
})

it('主图与副图各自控制缺口，并独立记住切周期和重开后的状态', async () => {
  localStorage.setItem('stock_daily_show_gaps', 'true')
  const renderPair = (sidePeriod: string) => act(async () => {
    root.render(<>
      <StockDailyKChart symbol="605365.SH" renderer="lightweight" />
      <StockDailyKChart key={sidePeriod} symbol="605365.SH" renderer="lightweight" isSidePanel
        period={findPeriodSpec(DEFAULT_STOCK_PREVIEW_PERIODS, sidePeriod)} showLimitMarkers={false} />
    </>)
  })
  const buttons = () => [...host.querySelectorAll('button')].filter(button => button.textContent === '缺口')
  const states = () => buttons().map(button => button.getAttribute('aria-pressed'))
  await renderPair('m15')
  expect(states()).toEqual(['true', 'false'])
  await act(async () => buttons()[1].click())
  expect(states()).toEqual(['true', 'true'])
  await act(async () => buttons()[0].click())
  expect(states()).toEqual(['false', 'true'])
  await renderPair('weekly')
  expect(states()).toEqual(['false', 'true'])
  await act(async () => root.unmount())
  root = createRoot(host)
  await renderPair('m15')
  expect(states()).toEqual(['false', 'true'])
})
