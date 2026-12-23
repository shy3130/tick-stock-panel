// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { api, type RegimeRow } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { Regime } from './Page'

const fixtures = vi.hoisted(() => ({
  charts: [] as { dom: HTMLElement; option: any; disposed: boolean; resize: ReturnType<typeof vi.fn>; setOption: ReturnType<typeof vi.fn> }[],
  resizes: [] as (() => void)[],
}))

vi.mock('echarts', () => ({
  init: (dom: HTMLElement) => {
    const instance = {
      dom, option: null as any, disposed: false,
      resize: vi.fn(),
      setOption: vi.fn((option: any) => {
        instance.option = { ...option, legend: { ...option.legend, selected: { ...option.legend?.selected } } }
      }),
      dispatchAction: vi.fn(({ type, name }: { type: string; name: string }) => {
        if (type === 'legendSelect' || type === 'legendUnSelect') instance.option.legend.selected[name] = type === 'legendSelect'
      }),
      dispose: () => { instance.disposed = true },
      isDisposed: () => instance.disposed,
      getDom: () => dom,
      getOption: () => instance.option,
      getZr: () => instance.disposed ? null : { on: vi.fn(), off: vi.fn() },
    }
    fixtures.charts.push(instance)
    return instance
  },
}))
vi.mock('@/components/Toast', () => ({ toast: vi.fn() }))

const rows: RegimeRow[] = ['2026-10-26', '2026-10-27', '2026-10-28', '2026-10-29', '2026-10-30'].map((date, index) => ({
  date, state: index < 2 ? 'strong' : 'weak', score: index < 2 ? 80 : 6,
  limit_up: 47, limit_down: index * 7, broken_limit: 12, max_consecutive: 5, seal_rate: .7,
  up_count: 1000, down_count: 4000, up_ratio: .2, index_pct: -.01,
  above_ma20_pct: .3, total_amount: 100000, avg_turnover: .02,
  profit_score: 0, speculation_score: 17, resilience_score: 0, trend_score: 10,
  phase: 'repair', first_board: 38, ge2_count: 9, promo_rate: .23,
  promo_pool: 39, ladder_completeness: .75,
}))

let host: HTMLDivElement
let root: Root
let client: QueryClient

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  fixtures.charts.length = 0
  fixtures.resizes.length = 0
  vi.stubGlobal('ResizeObserver', class {
    constructor(callback: ResizeObserverCallback) { fixtures.resizes.push(() => callback([], this as unknown as ResizeObserver)) }
    observe() {}
    unobserve() {}
    disconnect() {}
  })
  vi.spyOn(api, 'regimeHistory').mockResolvedValue({ rows, total: rows.length })
  vi.spyOn(api, 'regimeCoverage').mockResolvedValue({ rows: 5, earliest_date: rows[0].date, latest_date: rows[4].date })
  vi.spyOn(api, 'regimeStates').mockResolvedValue({ days: 5, distribution: [
    { state: 'strong', label: '强势', count: 2, pct: 40 }, { state: 'weak', label: '弱势', count: 3, pct: 60 },
  ] })
  vi.spyOn(api, 'regimePhases').mockResolvedValue({ segments: [], total: 0 })
  vi.spyOn(api, 'regimeMainline').mockResolvedValue({ rows: [], leaders: [], membership_note: '', filter: { min_members: 4, max_members: 600, blacklist: [], exclude_st: true } })
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
  client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
})

afterEach(async () => {
  await act(async () => root.unmount())
  client.clear()
  host.remove()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

async function settle() { await act(async () => { await new Promise(resolve => setTimeout(resolve, 20)) }) }
async function render() {
  await act(async () => root.render(<QueryClientProvider client={client}><Regime /></QueryClientProvider>))
  await settle()
}
async function click(text: string) {
  const button = [...document.querySelectorAll<HTMLButtonElement>('button')].find(el => el.textContent?.trim() === text)
  expect(button).toBeTruthy()
  await act(async () => button!.click())
  await settle()
}
const panel = () => host.querySelector<HTMLElement>('[role="tabpanel"]:not([hidden])')!
const trendChart = () => fixtures.charts.find(chart => chart.option?.series?.some((series: any) => series.name === '综合分') && !chart.disposed)!

it('当前状态与分布直接显示真实数值, 切换范围同步刷新原有查询', async () => {
  await render()
  expect(panel().querySelector('[aria-label="综合分 6，满分 100"]')).not.toBeNull()
  const distribution = panel().querySelector('[aria-label="历史环境状态分布"]')!
  expect(distribution.textContent).toContain('2 天40.0%')
  expect(distribution.textContent).toContain('3 天60.0%')
  const bars = [...distribution.querySelectorAll<HTMLElement>('.regime-distribution-bar > span')]
  expect(bars.map(bar => bar.style.width)).toEqual(['40%', '0%', '0%', '0%', '60%'])
  await click('2年')
  expect(api.regimeHistory).toHaveBeenLastCalledWith(undefined, undefined, 500)
  expect(api.regimeStates).toHaveBeenLastCalledWith(500)
})

it('键盘切换页签后保留图例选择和图表窗口', async () => {
  await render()
  const chart = trendChart()
  await click('赚钱')
  const writes = chart.setOption.mock.calls.length
  const overview = host.querySelector<HTMLButtonElement>('#regime-tab-regime')!
  await act(async () => overview.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true })))
  await settle()
  expect(panel().id).toBe('regime-panel-phase')
  expect(document.activeElement?.id).toBe('regime-tab-phase')
  await act(async () => document.activeElement?.dispatchEvent(new KeyboardEvent('keydown', { key: 'Home', bubbles: true })))
  await settle()
  expect(panel().id).toBe('regime-panel-regime')
  expect(chart.setOption).toHaveBeenCalledTimes(writes)
  expect(chart.option.legend.selected.赚钱).toBe(true)
  expect([...panel().querySelectorAll('button[aria-pressed="true"]')].some(button => button.textContent === '赚钱')).toBe(true)
})

it('阶段和主线统计跟随主图的真实交易日范围, 不混入全部历史', async () => {
  const older = { ...rows[0], date: '2025-10-24' }
  vi.mocked(api.regimeHistory).mockImplementation(async (_start, _end, limit) => ({
    rows: limit === 500 ? [older, ...rows] : rows, total: limit === 500 ? 6 : 5,
  }))
  await render()
  expect(api.regimePhases).toHaveBeenLastCalledWith('2026-10-26', '2026-10-30')
  expect(api.regimeMainline).toHaveBeenLastCalledWith('2026-10-26', '2026-10-30', 10, 'concept')
  await click('2年')
  expect(api.regimePhases).toHaveBeenLastCalledWith('2025-10-24', '2026-10-30')
  expect(api.regimeMainline).toHaveBeenLastCalledWith('2025-10-24', '2026-10-30', 10, 'concept')
  expect(vi.mocked(api.regimePhases).mock.calls.every(([start, end]) => start != null && end != null)).toBe(true)
})

it('自定义范围仍按交易日提交, 日历展开可收回', async () => {
  await render()
  await click('自定义')
  const input = document.querySelector<HTMLInputElement>('[aria-label="自定义交易日天数"]')!
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, '90')
    input.dispatchEvent(new Event('input', { bubbles: true }))
  })
  await click('应用')
  expect(api.regimeHistory).toHaveBeenLastCalledWith(undefined, undefined, 90)
  expect(api.regimeStates).toHaveBeenLastCalledWith(90)
  await click('展开全部月份')
  expect(panel().querySelector('[aria-controls="regime-calendar"]')?.getAttribute('aria-expanded')).toBe('true')
  await click('收起月份')
  expect(panel().querySelector('[aria-controls="regime-calendar"]')?.getAttribute('aria-expanded')).toBe('false')
})

it('综合分与涨跌停同图同日对照，左右轴分别显示分数和家数', async () => {
  await render()
  const option = trendChart().option
  expect(option.yAxis[0]).toMatchObject({ gridIndex: 0, min: 0, max: 100, position: 'left' })
  expect(option.yAxis[1]).toMatchObject({ gridIndex: 0, min: 0, position: 'right' })
  const series = option.series as { name: string; data: number[]; yAxisIndex: number }[]
  expect(series.find(item => item.name === '综合分')).toMatchObject({ type: 'line', data: rows.map(row => row.score), xAxisIndex: 0, yAxisIndex: 0 })
  expect(series.find(item => item.name === '涨停数')).toMatchObject({ type: 'bar', data: rows.map(row => row.limit_up), xAxisIndex: 0, yAxisIndex: 1 })
  expect(series.find(item => item.name === '跌停数')).toMatchObject({ type: 'bar', data: rows.map(row => row.limit_down), xAxisIndex: 0, yAxisIndex: 1 })
  for (const name of ['赚钱', '投机', '抗跌', '趋势']) expect(series.find(item => item.name === name)?.yAxisIndex).toBe(0)
  expect(option.xAxis.map((axis: { data: string[] }) => axis.data)).toEqual(Array(2).fill(rows.map(row => row.date)))
  expect(series.find(item => item.name === '状态色带')).toMatchObject({ xAxisIndex: 1, yAxisIndex: 2 })
  const tooltip = option.tooltip.formatter([{ dataIndex: 0 }])
  expect(tooltip).toContain('综合分 80')
  expect(tooltip).toContain('涨停 47 家   跌停 0 家')
})

it('情绪周期按板数、家数和比率分区，缺失晋级率保持断点', async () => {
  vi.mocked(api.regimeHistory).mockResolvedValue({ rows: [{ ...rows[0], promo_rate: null }, ...rows.slice(1)], total: 5 })
  await render()
  await click('情绪周期')
  const chart = fixtures.charts.find(item => item.dom.getAttribute('aria-label') === '情绪周期高度、宽度与晋级率历史趋势图')!
  expect(chart.option.series.find((series: { name: string }) => series.name === '高度')).toMatchObject({ yAxisIndex: 0 })
  expect(chart.option.series.find((series: { name: string }) => series.name === '首板')).toMatchObject({ yAxisIndex: 1, stack: 'limit-up' })
  expect(chart.option.series.find((series: { name: string }) => series.name === '晋级率')).toMatchObject({ yAxisIndex: 2, data: [null, 23, 23, 23, 23] })
})

it('情绪周期回看按数据里的交易日移动，并可回到最新', async () => {
  await render()
  await click('情绪周期')
  const previous = panel().querySelector<HTMLButtonElement>('button[aria-label="上一个交易日"]')!
  const date = () => panel().querySelector('.regime-date-stepper time')?.textContent
  expect(date()).toBe(rows[4].date)
  await act(async () => previous.click())
  expect(date()).toBe(rows[3].date)
  await click('回到最新')
  expect(date()).toBe(rows[4].date)
})

it('容器尺寸变化触发图表重排, 空数据后重新挂载不引用已销毁实例', async () => {
  await render()
  const chart = trendChart()
  const before = chart.resize.mock.calls.length
  await act(async () => fixtures.resizes.forEach(resize => resize()))
  expect(chart.resize.mock.calls.length).toBeGreaterThan(before)
  await act(async () => client.setQueryData(QK.regimeHistory({ limit: 250 }), { rows: [], total: 0 }))
  await settle()
  expect(chart.disposed).toBe(true)
  await act(async () => client.setQueryData(QK.regimeHistory({ limit: 250 }), { rows, total: rows.length }))
  await settle()
  expect(trendChart()).not.toBe(chart)
  expect(panel().querySelector('[aria-label="综合分 6，满分 100"]')).not.toBeNull()
})

it('情绪周期卡片只展示客观阶段特征, 不含仓位或操作建议', async () => {
  await render()
  await click('情绪周期')
  const card = panel().querySelector('[aria-label="当前情绪阶段"]')!
  expect(card.textContent).toContain('各项梯队指标处于常规震荡区间')
  for (const word of ['试仓', '持股', '兑现', '不追高', '轻仓', '防守']) {
    expect(card.textContent).not.toContain(word)
  }
})

it('旧数据缺少最新阶段时给出缺失说明, 不默认显示修复阶段', async () => {
  vi.mocked(api.regimeHistory).mockResolvedValue({ rows: rows.map((row, index) => ({ ...row, phase: index === 4 ? null : row.phase })), total: 5 })
  await render()
  await click('情绪周期')
  expect(panel().textContent).toContain('最新交易日暂无情绪阶段数据')
  expect(panel().querySelector('[aria-label="当前情绪阶段"]')).toBeNull()
})

it.each(['loading', 'empty', 'error'] as const)('加载状态 %s 有明确反馈与恢复入口', async state => {
  if (state === 'loading') vi.mocked(api.regimeHistory).mockImplementation(() => new Promise(() => {}))
  if (state === 'empty') vi.mocked(api.regimeHistory).mockResolvedValue({ rows: [], total: 0 })
  if (state === 'error') vi.mocked(api.regimeHistory).mockRejectedValue(new Error('离线'))
  await render()
  if (state === 'loading') expect(panel().querySelector('[role="status"]')?.getAttribute('aria-label')).toBe('正在加载市场环境')
  if (state === 'empty') expect(panel().textContent).toContain('暂无环境数据')
  if (state === 'error') {
    expect(panel().querySelector('[role="alert"]')?.textContent).toContain('环境数据加载失败')
    vi.mocked(api.regimeHistory).mockResolvedValue({ rows, total: 5 })
    await click('重新加载')
    expect(panel().querySelector('[aria-label="综合分 6，满分 100"]')).not.toBeNull()
  }
})
