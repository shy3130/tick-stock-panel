// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { afterEach, expect, it } from 'vitest'
import { MiniIntraday } from './MiniIntraday'
import type { MinuteKlineRow } from '@/lib/api'

const BULL = '#C74040'
const BEAR = '#2D9B65'
const FLAT = '#A1A1AA'

/** n 根递增/递减/平的分钟K, close 从 start 开始每根 ±step */
function mkRows(n: number, start: number, step: number): MinuteKlineRow[] {
  return Array.from({ length: n }, (_, i) => ({
    datetime: `2026-10-19 09:${30 + i}:00`,
    open: start, high: start, low: start,
    close: start + step * i,
    volume: 100, amount: (start + step * i) * 10_000,
  }))
}

let cleanup = async () => {}
afterEach(async () => { await cleanup() })

function renderChart(props: Parameters<typeof MiniIntraday>[0]) {
  const host = document.createElement('div')
  const root = createRoot(host)
  cleanup = async () => { await act(async () => root.unmount()) }
  act(() => { root.render(<MiniIntraday {...props} />) })
  return host
}

function renderAndGetPriceStroke(props: Parameters<typeof MiniIntraday>[0]): string | null {
  const host = renderChart(props)
  // 最后一条 polyline 是价格折线 (前面是均价线, 均线恒为暖黄)
  const lines = Array.from(host.querySelectorAll('polyline'))
  return lines[lines.length - 1]?.getAttribute('stroke')
}

it('与详情图一样按累计成交额和成交股数画均价，早盘放量后尾价仍低于均价', () => {
  const rows = [
    { datetime: '2026-10-19 09:31:00', open: 10.8, high: 11, low: 10.8, close: 11, volume: 8, amount: 8720 },
    { datetime: '2026-10-19 11:30:00', open: 10, high: 10, low: 10, close: 10, volume: 1, amount: 1000 },
    { datetime: '2026-10-19 13:01:00', open: 10.6, high: 10.6, low: 10.6, close: 10.6, volume: 1, amount: 1060 },
  ]
  const host = renderChart({ rows, prevClose: 10, width: 100, height: 106 })
  // 纵轴 10–11 元，1 分钱对应 1px。累计均价 10.90 → 10.80 → 10.78，尾价 10.60。
  const [average, price] = host.querySelectorAll('polyline')
  expect(average.getAttribute('points')).toBe('0.0,13.0 50.0,23.0 100.0,25.0')
  expect(price.getAttribute('points')).toBe('0.0,3.0 50.0,103.0 100.0,43.0')
})

it('历史小图只换算均价，等价成交时黄线与价格线重合', () => {
  const rows = mkRows(3, 8, 0).map(row => ({ ...row, amount: 100000, vwap_factor: 0.8 }))
  const host = renderChart({ rows, prevClose: 7, width: 100, height: 106 })
  const [average, price] = host.querySelectorAll('polyline')
  expect(average.getAttribute('points')).toBe(price.getAttribute('points'))
})

it('历史行情缺少收盘依据时保留价格，不显示未经换算的均价', () => {
  const rows = mkRows(3, 8, 0).map(row => ({ ...row, amount: 100000, vwap_factor: null }))
  const host = renderChart({ rows, prevClose: 7, width: 100, height: 106 })
  expect(host.querySelectorAll('polyline')).toHaveLength(1)
})

it('开头无成交时保留原分钟位置，成交额缺失后停止画均价，价格线继续', () => {
  const rows = mkRows(5, 10, 0).map((row, i) => ({
    ...row, volume: i === 0 ? 0 : 1, amount: i === 0 ? 0 : i === 3 ? null : 1000,
  }))
  const host = renderChart({ rows, prevClose: 9, width: 100, height: 106 })
  const [average, price] = host.querySelectorAll('polyline')
  expect(average.getAttribute('points')).toBe('25.0,3.0 50.0,3.0')
  expect(price.getAttribute('points')?.split(' ')).toHaveLength(5)
})

it('无成交额时只画价格线，不用收盘价估算均价', () => {
  const rows = mkRows(3, 10, 0.1).map(row => ({ ...row, amount: null }))
  const host = renderChart({ rows, prevClose: 10 })
  expect(host.querySelectorAll('polyline')).toHaveLength(1)
  expect(host.querySelector('polyline')?.getAttribute('stroke')).toBe(BULL)
})

it('线过昨收基准线涂红 — 即便冻结的 changePct 为负 (盘中穿越昨收场景)', () => {
  // 3 根 close 6.90→7.00→7.03, 昨收 6.97: 线在基准线上方 → 红;
  // 行数据快照 changePct=-0.043 (002469.SZ 2026-10-19 案例) 不得再抢占着色
  const stroke = renderAndGetPriceStroke({ rows: [6.9, 7.0, 7.03].map((c, i) => ({ ...mkRows(1, c, 0)[0], close: c, datetime: `09:3${i}` })), prevClose: 6.97, changePct: -0.043 })
  expect(stroke).toBe(BULL)
})

it('线在昨收基准线下方涂绿 — 即便冻结的 changePct 为正', () => {
  const stroke = renderAndGetPriceStroke({ rows: mkRows(3, 7.0, -0.05), prevClose: 6.97, changePct: 0.05 })
  expect(stroke).toBe(BEAR)
})

it('正好压在基准线上涂灰 (与详情图三态一致)', () => {
  const stroke = renderAndGetPriceStroke({ rows: mkRows(3, 6.97, 0), prevClose: 6.97 })
  expect(stroke).toBe(FLAT)
})

it('无 prevClose 时基准线由 changePct 反算, 着色仍看线的位置', () => {
  // close=10.3, changePct=+3% → 基准 = 10.3/1.03 = 10.0, 线在上方 → 红
  const rows = mkRows(3, 10.1, 0.1) // 10.1, 10.2, 10.3
  const stroke = renderAndGetPriceStroke({ rows, changePct: 0.03 })
  expect(stroke).toBe(BULL)
})

it('数据不足两根时渲染占位空 SVG', () => {
  const host = document.createElement('div')
  const root = createRoot(host)
  cleanup = async () => { await act(async () => root.unmount()) }
  act(() => { root.render(<MiniIntraday rows={[]} prevClose={6.97} />) })
  expect(host.querySelectorAll('polyline')).toHaveLength(0)
  expect(host.querySelector('svg')).not.toBeNull()
})

it('timeline=full_day 时按全天 240 分钟实际位置留白，且量柱同比例对齐', () => {
  const host = document.createElement('div')
  const root = createRoot(host)
  cleanup = async () => { await act(async () => root.unmount()) }
  const morningRows: MinuteKlineRow[] = [
    { datetime: '2026-12-08 09:30:00', open: 10, high: 10, low: 10, close: 10.0, volume: 100, amount: 100000 },
    { datetime: '2026-12-08 10:30:00', open: 10.2, high: 10.2, low: 10.2, close: 10.2, volume: 200, amount: 204000 },
  ]
  act(() => {
    root.render(<MiniIntraday rows={morningRows} prevClose={10} width={240} height={80} volume timeline="full_day" />)
  })
  const lines = Array.from(host.querySelectorAll('polyline'))
  const xs = (lines[lines.length - 1].getAttribute('points') ?? '')
    .trim().split(/\s+/).map(p => Number(p.split(',')[0]))
  // 09:30 -> x=0; 10:30 (开盘后60分钟/240分钟 = 25%) -> x=60 (不到右端 240)
  expect(xs[0]).toBe(0)
  expect(xs[1]).toBe(60)
  const bars = Array.from(host.querySelectorAll('rect')).filter(r => r.getAttribute('opacity') === '0.4')
  expect(bars.length).toBeGreaterThanOrEqual(1)
  for (const bar of bars) {
    expect(Number(bar.getAttribute('x'))).toBeLessThan(70)
  }
})

it('传 comparisonRows 时渲染白线主折线与等权黄线；showAvgLine=false 时隐藏内部均线', () => {
  const host = document.createElement('div')
  const root = createRoot(host)
  cleanup = async () => { await act(async () => root.unmount()) }
  const rows: MinuteKlineRow[] = [
    { datetime: '2026-12-08 09:30:00', open: 10, high: 10, low: 10, close: 10.1, volume: 100, amount: 1000 },
    { datetime: '2026-12-08 10:30:00', open: 10.2, high: 10.2, low: 10.2, close: 10.2, volume: 200, amount: 2000 },
  ]

  act(() => {
    root.render(
      <MiniIntraday
        rows={rows}
        prevClose={10}
        width={240}
        height={80}
        timeline="full_day"
        comparisonRows={[
          { datetime: '2026-12-08 09:30:00', pct: 0.015 },
          { datetime: '2026-12-08 10:30:00', pct: 0.03 },
        ]}
      />,
    )
  })
  const dualLines = Array.from(host.querySelectorAll('polyline'))
  expect(dualLines).toHaveLength(2)
  expect(dualLines[0].getAttribute('stroke')).toBe('#E0B84A')
  expect(dualLines[1].getAttribute('stroke')).toBe('hsl(var(--fg-primary))')

  // 无对比线且 showAvgLine=false 时仅保留 1 条主线
  act(() => {
    root.render(
      <MiniIntraday
        rows={rows}
        prevClose={10}
        width={240}
        height={80}
        timeline="full_day"
        showAvgLine={false}
      />,
    )
  })
  const singleLines = Array.from(host.querySelectorAll('polyline'))
  expect(singleLines).toHaveLength(1)
  expect(singleLines[0].getAttribute('stroke')).toBe(BULL)
})
