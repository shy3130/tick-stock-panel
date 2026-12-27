import { renderToStaticMarkup } from 'react-dom/server'
import * as echarts from 'echarts'
import { expect, it, vi } from 'vitest'
import { CHART_COLORS } from '@/lib/lightweight-model'
import { useECharts } from '@/pages/backtest/charts/useECharts'
import { AuctionChart } from './AuctionChart'
import type { AuctionRow, AuctionSource } from './auction-data'

vi.mock('@/pages/backtest/charts/useECharts', () => ({ useECharts: vi.fn() }))

const source: AuctionSource = {
  id: 'test', label: '竞价', latestDate: null, config: { enabled: true },
  metrics: ['price', 'unmatched', 'match'], units: { price: '元', match: '手', unmatched: '股' },
}

function renderChart(rows: AuctionRow[]) {
  renderToStaticMarkup(<AuctionChart rows={rows} source={source} />)
  return vi.mocked(useECharts).mock.lastCall![0]!
}

it('未匹配量按绝对值从顶部倒挂，匹配量从底部向上，两层独立缩放并与价格按秒对齐', () => {
  const option = renderChart([
    { time: 0, price: 9.5, match: 10000, unmatched: 12 },
    { time: 300, price: 9.6, match: 20000, unmatched: -12 },
    { time: 634, price: 9.7, match: 30000 },
  ])
  expect(option.series).toMatchObject([
    { type: 'line' },
    { name: '未匹配量', type: 'bar', data: [
      { value: [0, 12], itemStyle: { color: CHART_COLORS.up } },
      { value: [300, 12], itemStyle: { color: CHART_COLORS.down } },
      { value: [634, null] },
    ] },
    { name: '匹配量', type: 'bar', data: [
      { value: [0, 10000], itemStyle: { color: CHART_COLORS.up } },
      { value: [300, 20000], itemStyle: { color: CHART_COLORS.down } },
      { value: [634, 30000], itemStyle: { color: CHART_COLORS.flat } },
    ] },
  ])
  const chart = echarts.init(null, undefined, { renderer: 'svg', ssr: true, width: 350, height: 320 })
  try {
    chart.setOption(option)
    const y = (yAxisIndex: number, value: number) => chart.convertToPixel({ yAxisIndex }, value)
    expect(y(1, 12)).toBeGreaterThan(y(1, 0))
    expect(y(2, 30000)).toBeLessThan(y(2, 0))
    expect(y(1, 12)).toBeLessThan(y(2, 30000))
    const x = (xAxisIndex: number) => chart.convertToPixel({ xAxisIndex }, 300)
    expect(x(0)).toBe(x(1))
    expect(x(1)).toBe(x(2))
  } finally {
    chart.dispose()
  }
})

it('未匹配量为零或缺失时匹配柱用中性色，不沿用上一笔的方向', () => {
  const option = renderChart([
    { time: 0, price: 10, match: 8, unmatched: -5 },
    { time: 3, price: 10.1, match: 12, unmatched: 0 },
    { time: 6, price: 10.2, match: 15 },
  ])
  expect(option.series).toMatchObject([{}, {}, { name: '匹配量', data: [
    { itemStyle: { color: CHART_COLORS.down } },
    { itemStyle: { color: CHART_COLORS.flat } },
    { itemStyle: { color: CHART_COLORS.flat } },
  ] }])
})

it('只有未匹配量时仍然倒挂，小量柱不把零值或缺失画成有量', () => {
  const option = renderChart([
    { time: 0, price: 10, unmatched: 0 },
    { time: 3, price: 10, unmatched: -4 },
    { time: 6, price: 10, unmatched: 11 },
    { time: 9, price: 10 },
  ])
  expect(option.yAxis).toMatchObject([{}, { inverse: true, min: 0, max: 11 }])
  expect(option.series).toMatchObject([{ type: 'line' }, { name: '未匹配量', barMinHeight: 2, data: [
    { value: [0, null] }, { value: [3, 4] }, { value: [6, 11] }, { value: [9, null] },
  ] }])
})

it('仅有匹配量时不留空层，只有价格时仍可查看走势', () => {
  const matched = renderChart([{ time: 0, price: 10, match: 120 }])
  expect(matched.grid).toHaveLength(2)
  expect(matched.series).toMatchObject([{ type: 'line' }, { name: '匹配量', yAxisIndex: 1 }])
  const price = renderChart([{ time: 0, price: 10 }])
  expect(price.grid).toHaveLength(1)
  expect(price.series).toMatchObject([{ type: 'line' }])
})
