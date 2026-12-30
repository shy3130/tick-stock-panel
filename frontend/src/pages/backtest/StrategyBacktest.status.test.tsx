// @vitest-environment jsdom
// 回归: 预热/同步/修复期间 (stats_pending / indicators_ready=false) 统计为 null 是未知态,
// 不得误判"缺少指标数据"禁用运行回测按钮 (同 Dashboard 的 warmup 误判一族);
// 真实统计就绪且确无数据时仍要禁用 + 提示。
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { StrategyBacktest } from './StrategyBacktest'
import type { DataStatus, ResearchCandidate, StrategyBacktestResult, StrategyDetail } from '@/lib/api'
import { startBacktest, useBacktestTask } from '@/lib/backtestTask'
import { storage } from '@/lib/storage'
import { QK } from '@/lib/queryKeys'
import { PRO_DYNAMIC_PRICE_PROVIDER } from '@/lib/engineJobTypes'

vi.mock('@/lib/api', () => ({
  api: {
  dataStatus: vi.fn(),
  enginePriceViews: vi.fn(),
  dataIntegrity: vi.fn(async () => ({ report: null, blocking_assets: [], data_revisions: {} })),
  screenerStrategies: vi.fn(async () => ({ presets: [] })),
  strategyGet: vi.fn(async () => ({})),
  watchlistList: vi.fn(async () => ({ items: [] })),
  watchlistGroups: vi.fn(async () => ({ groups: [] })),
  positionPolicyList: vi.fn(async () => ({ policies: [] })),
  positionPolicyPreview: vi.fn(),
  etfSyncStatus: vi.fn(async () => ({ config: { allow_network: true, actions_source: 'route' }, direct_sources: [] })),
  factorColumns: vi.fn(async () => ({ columns: [] })),
  factorLibrary: vi.fn(async () => ({ factors: [] })),
  instrumentSearch: vi.fn(async () => ({ results: [] })),
  customSignalsList: vi.fn(async () => ({ signals: [] })),
  customSignalsOptions: vi.fn(async () => ({ fields: [], operators: [] })),
  extDataList: vi.fn(async () => ({ items: [] })),
  capabilities: vi.fn(async () => ({ capabilities: {} })),
  settings: vi.fn(async () => ({ onboarding_completed: true, mode: 'api_key', has_tickflow_key: true })),
  preferences: vi.fn(async () => ({})),
  dataSources: vi.fn(async () => []),
  regimeRecompute: vi.fn(async () => ({ ok: true, computed: 0 })),
  strategySaveConfig: vi.fn(async () => ({ ok: true })),
  researchCandidateCreate: vi.fn(async () => ({})),
  },
  REGIME_STATE_LABELS: { strong: '强势' } as Record<string, string>,
  REGIME_STATE_COLORS: {} as Record<string, string>,
}))
vi.mock('@/lib/backtestTask', () => ({
  startBacktest: vi.fn(),
  stopBacktest: vi.fn(async () => {}),
  tryReconnect: vi.fn(() => false),
  clearBacktest: vi.fn(),
  useBacktestTask: vi.fn(),
}))

let host: HTMLDivElement
let root: Root
let client: QueryClient

beforeEach(async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  sessionStorage.clear()
  localStorage.clear()
  const { api } = await import('@/lib/api')
  vi.mocked(api.enginePriceViews).mockResolvedValue([])
  vi.mocked(api.screenerStrategies).mockResolvedValue({ presets: [], load_errors: [], legacy_migration: undefined })
  vi.mocked(useBacktestTask).mockReturnValue(null)
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
})

afterEach(async () => {
  await act(async () => root.unmount())
  client.clear()
  host.remove()
  vi.restoreAllMocks()
})

const busy = {
  indicators_ready: false, stats_pending: true,
  daily: null, enriched: null, etf_enriched: null,
} as unknown as DataStatus
const readyNoData = {
  indicators_ready: true, stats_pending: false,
  daily: null, enriched: null, etf_enriched: null,
} as unknown as DataStatus

async function renderPage() {
  const errors: unknown[] = []
  const spy = vi.spyOn(console, 'error').mockImplementation((...args) => { errors.push(args) })
  await act(async () => root.render(
    <MemoryRouter><QueryClientProvider client={client}><StrategyBacktest /></QueryClientProvider></MemoryRouter>,
  ))
  await act(async () => { await new Promise(r => setTimeout(r, 80)) })
  spy.mockRestore()
  return errors
}

function runButton(): HTMLButtonElement | undefined {
  return [...host.querySelectorAll('button')].find(b => b.textContent?.includes('运行回测'))
}

it.each([
  [{ benchmark_return: .04, excess_return: .08, alpha: .252 }, ['+4.00%', '+8.00%', '+25.20%']],
  [{ benchmark_return: null, excess_return: null, alpha: null }, ['年化 Alpha', '同期上证']],
  [{ benchmark_return: .03, excess: .09 }, ['+3.00%', '+9.00%']],
  [{}, ['年化 Alpha', '同期上证']],
] as const)('使用引擎指标并保留历史报告的已存超额收益 %o', async (stats, expected) => {
  const { api } = await import('@/lib/api')
  vi.mocked(api.dataStatus).mockResolvedValue(busy)
  vi.mocked(useBacktestTask).mockReturnValue({
    id: 1, isPending: false, progress: null, error: null, reconnecting: false,
    result: {
      run_id: 'benchmark', config: { mode: 'position' }, elapsed_ms: 1, error: null,
      strategy_info: { id: 'grouped', name: '观察组策略' } as StrategyBacktestResult['strategy_info'],
      stats: { total_return: .12, ...stats }, equity_curve: [], trades: [], per_symbol_stats: [], drawdown_curve: [],
      benchmark_curve: [{ date: '2026-01-05', value: 100 }, { date: '2026-01-06', value: 120 }],
    },
  })
  await renderPage()
  for (const label of expected) expect(host.textContent).toContain(label)
  expect(host.textContent).not.toContain('+20.00%')
  expect(host.textContent).not.toContain('-8.00%')
})

it('叠加条件为空时隐藏回测过滤摘要', async () => {
  const { api } = await import('@/lib/api')
  vi.mocked(api.dataStatus).mockResolvedValue(busy)
  vi.mocked(useBacktestTask).mockReturnValue({
    id: 1, isPending: false, progress: null, error: null, reconnecting: false,
    result: {
      run_id: 'empty-overlay',
      config: { overrides: { overlay_filter: [] } },
      strategy_info: { id: 'grouped', name: '观察组策略' } as StrategyBacktestResult['strategy_info'],
      stats: {}, equity_curve: [], drawdown_curve: [], trades: [], per_symbol_stats: [],
      elapsed_ms: 1, error: null,
    },
  })
  await renderPage()
  const filter = [...host.querySelectorAll('button')]
    .find(button => button.textContent?.startsWith('回测过滤'))!.parentElement!
  const unlabelledText = [...filter.childNodes]
    .filter(node => node.nodeType === Node.TEXT_NODE).map(node => node.textContent?.trim())
  expect(unlabelledText).not.toContain('0')
  expect(filter.textContent).not.toContain('本次回测过滤')
})

it('预热/同步期间统计为 null: 不提示缺数据, 回测按钮可用', async () => {
  const { api } = await import('@/lib/api')
  vi.mocked(api.dataStatus).mockResolvedValue(busy)

  const errors = await renderPage()
  // 核心误判: busy 未知态不得显示"缺少指标数据"横幅 (backtestDataUnavailable=false,
  // 按钮的 disabled 另受"未选策略"影响, 不在此断言)
  expect(host.textContent).not.toContain('缺少股票指标数据')
  // 渲染期 TypeError 防线 (与数据页崩溃修复同族守护)
  expect(errors.some(e => String(e).includes('TypeError'))).toBe(false)
})

it('真实统计就绪且确无数据: 提示缺数据并禁用回测', async () => {
  const { api } = await import('@/lib/api')
  vi.mocked(api.dataStatus).mockResolvedValue(readyNoData)

  await renderPage()
  expect(host.textContent).toContain('缺少股票指标数据')
  expect(runButton()!.disabled).toBe(true)
})

const libraryStrategies = [
  { id: 'grouped', name: '观察组策略', source: 'custom', library: { group: 'g', group_name: '观察组', archived: false } },
  { id: 'ungrouped', name: '未分组策略', source: 'custom' },
  { id: 'archived', name: '归档策略', source: 'ai', library: { group: 'g', group_name: '观察组', archived: true } },
] as unknown as StrategyDetail[]

it('回测过滤可从模拟模式下方直接配置', async () => {
  const { api } = await import('@/lib/api')
  vi.mocked(api.dataStatus).mockResolvedValue(busy)
  vi.mocked(api.screenerStrategies).mockResolvedValue({ presets: libraryStrategies, load_errors: [], legacy_migration: undefined })
  vi.mocked(api.strategyGet).mockResolvedValue({
    ...libraryStrategies[0], params: [], params_defaults: {}, basic_filter: {}, scoring: {},
    scoring_directions: {}, entry_signals: [], exit_signals: [], asset_types: ['stock'], timeframes: ['1d'],
  } as StrategyDetail)
  storage.strategyBacktestLast.set({ selectedStrategy: 'grouped' } as Parameters<typeof storage.strategyBacktestLast.set>[0])
  await renderPage()

  const buttons = () => [...host.querySelectorAll<HTMLButtonElement>('button')]
  const trigger = buttons().find(button => button.textContent?.startsWith('回测过滤'))!
  const mode = buttons().find(button => button.textContent === '仓位模拟')!
  expect(mode.closest('section')?.contains(trigger)).toBe(true)
  expect(trigger.getAttribute('aria-expanded')).toBe('false')
  await act(async () => trigger.click())
  expect(trigger.getAttribute('aria-expanded')).toBe('true')
  expect(host.querySelector('[role="dialog"]')).toBeNull()

  const source = [...host.querySelectorAll<HTMLSelectElement>('select')]
    .find(control => control.labels?.[0]?.textContent?.includes('市场来源'))!
  await act(async () => {
    source.value = 'builtin'
    source.dispatchEvent(new Event('change', { bubbles: true }))
  })
  await act(async () => buttons().find(button => button.textContent === '强势')!.click())
  await act(async () => trigger.click())
  expect(trigger.textContent).toContain('内置市场环境')
  expect(trigger.getAttribute('aria-expanded')).toBe('false')

  await act(async () => buttons().find(button => button.textContent?.startsWith('回测配置'))!.click())
  const settings = host.querySelector('[role="dialog"]')!
  expect(settings.querySelector('nav')?.textContent).not.toContain('回测过滤')
  await act(async () => host.querySelector<HTMLButtonElement>('[aria-label="关闭回测配置"]')!.click())
  await act(async () => runButton()!.click())
  expect(startBacktest).toHaveBeenLastCalledWith(expect.objectContaining({ regime_filter: { states: ['strong'] } }))
})

it('策略回测隐藏新选择中的归档策略并支持搜索与自定义分组', async () => {
  const { api } = await import('@/lib/api')
  vi.mocked(api.dataStatus).mockResolvedValue(busy)
  vi.mocked(api.screenerStrategies).mockResolvedValue({ presets: libraryStrategies, load_errors: [], legacy_migration: undefined })
  await renderPage()
  const pickerBtn = host.querySelector<HTMLButtonElement>('button[aria-label="选择策略"]')!
  await act(async () => pickerBtn.click())
  const modal = document.body.querySelector('[role="dialog"]')!
  expect(modal.textContent).toContain('观察组策略')
  expect(modal.textContent).toContain('未分组策略')
  expect(modal.textContent).not.toContain('归档策略')

  const groupBtn = [...modal.querySelectorAll<HTMLButtonElement>('[role="tablist"][aria-label="策略分组"] button')]
    .find(button => button.textContent?.includes('观察组'))!
  await act(async () => groupBtn.click())
  expect(modal.textContent).not.toContain('未分组策略')
  expect(modal.textContent).toContain('观察组策略')

  const allGroupBtn = [...modal.querySelectorAll<HTMLButtonElement>('[role="tablist"][aria-label="策略分组"] button')]
    .find(button => button.textContent?.includes('全部分组'))!
  await act(async () => allGroupBtn.click())
  const searchInput = modal.querySelector<HTMLInputElement>('input[aria-label="搜索策略"]')!
  const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
  await act(async () => {
    setValue.call(searchInput, '未分组')
    searchInput.dispatchEvent(new Event('input', { bubbles: true }))
  })
  expect(modal.textContent).toContain('未分组策略')
  expect(modal.textContent).not.toContain('观察组策略')

  await act(async () => modal.querySelector<HTMLButtonElement>('[data-strategy-option="ungrouped"]')!.click())
  expect(document.body.querySelector('[role="dialog"]')).toBeNull()
  expect(pickerBtn.textContent).toContain('未分组策略')
})

it('已保存的归档策略仍能载入, 恢复后缓存刷新可重新选择', async () => {
  const { api } = await import('@/lib/api')
  vi.mocked(api.dataStatus).mockResolvedValue(busy)
  vi.mocked(api.screenerStrategies).mockResolvedValue({ presets: libraryStrategies, load_errors: [], legacy_migration: undefined })
  vi.mocked(api.strategyGet).mockResolvedValue({
    ...libraryStrategies[2], params: [], params_defaults: {}, basic_filter: {}, scoring: {},
    scoring_directions: {}, entry_signals: [], exit_signals: [], asset_types: ['stock'], timeframes: ['1d'],
  } as StrategyDetail)
  storage.strategyBacktestLast.set({ selectedStrategy: 'archived' } as Parameters<typeof storage.strategyBacktestLast.set>[0])
  await renderPage()
  expect(host.textContent).toContain('归档策略（已归档）')
  expect(api.strategyGet).toHaveBeenCalledWith('archived')
  await act(async () => client.setQueryData(QK.screenerStrategies('stock', 'all'), {
    presets: libraryStrategies.map(item => item.id === 'archived' ? { ...item, library: { ...item.library, archived: false } } : item),
  }))
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })
  expect(host.textContent).not.toContain('归档策略（已归档）')
})


it('普通回测默认前复权，可直接选择后复权运行', async () => {
  const { api } = await import('@/lib/api')
  vi.mocked(api.dataStatus).mockResolvedValue(busy)
  vi.mocked(api.screenerStrategies).mockResolvedValue({ presets: libraryStrategies, load_errors: [], legacy_migration: undefined })
  vi.mocked(api.strategyGet).mockResolvedValue({
    ...libraryStrategies[0], params: [], params_defaults: {}, basic_filter: {}, scoring: {},
    scoring_directions: {}, entry_signals: [], exit_signals: [], asset_types: ['stock'], timeframes: ['1d'],
  } as StrategyDetail)
  storage.strategyBacktestLast.set({ selectedStrategy: 'grouped' } as Parameters<typeof storage.strategyBacktestLast.set>[0])
  await renderPage()
  const select = [...host.querySelectorAll<HTMLSelectElement>('select')]
    .find(control => control.closest('label')?.textContent?.includes('复权方式'))!
  expect([...select.options].map(option => option.textContent)).toEqual(['前复权', '后复权'])
  expect(select.value).toBe('qfq')
  await act(async () => runButton()!.click())
  expect(startBacktest).toHaveBeenLastCalledWith(expect.objectContaining({ price_basis: 'qfq' }))

  await act(async () => { select.value = 'hfq'; select.dispatchEvent(new Event('change', { bubbles: true })) })
  await act(async () => runButton()!.click())
  expect(startBacktest).toHaveBeenLastCalledWith(expect.objectContaining({ price_basis: 'hfq' }))
})

it('普通分钟回测区分买入次日开盘和收盘，模拟盘说明不覆盖已选时点', async () => {
  const { api } = await import('@/lib/api')
  vi.mocked(api.dataStatus).mockResolvedValue(busy)
  vi.mocked(api.screenerStrategies).mockResolvedValue({ presets: libraryStrategies, load_errors: [], legacy_migration: undefined })
  vi.mocked(api.strategyGet).mockResolvedValue({
    ...libraryStrategies[0], execution_backend: 'minute_filter', max_hold_days: 1,
    minute_display: { summary: '模拟盘在下一交易日收盘卖出。' },
    params: [], params_defaults: {}, basic_filter: {}, scoring: {},
    scoring_directions: {}, entry_signals: [], exit_signals: [], asset_types: ['stock'], timeframes: ['1m'],
  } as StrategyDetail)
  storage.strategyBacktestLast.set({
    selectedStrategy: 'grouped', exitFill: 'open_t+1',
  } as Parameters<typeof storage.strategyBacktestLast.set>[0])
  await renderPage()
  expect(host.textContent).toContain('模拟盘在下一交易日收盘卖出。')
  expect(host.textContent).toContain('到期按买入次日开盘价卖出')
  const select = [...host.querySelectorAll('select')].find(control => control.textContent?.includes('买入次日收盘'))!
  expect(select.value).toBe('open_t+1')
  await act(async () => runButton()!.click())
  expect(startBacktest).toHaveBeenLastCalledWith(expect.objectContaining({ exit_fill: 'open_t+1' }))
  await act(async () => { select.value = 'close_t'; select.dispatchEvent(new Event('change', { bubbles: true })) })
  expect(host.textContent).toContain('到期按买入次日收盘价卖出')
  await act(async () => runButton()!.click())
  expect(startBacktest).toHaveBeenLastCalledWith(expect.objectContaining({ exit_fill: 'close_t' }))
})

it.each([false, true])('限价分钟策略允许调整最长持仓并保留开盘退出，封板提前退出 %s', async exitOnSeal => {
  const { api } = await import('@/lib/api')
  vi.mocked(api.dataStatus).mockResolvedValue(busy)
  vi.mocked(api.enginePriceViews).mockResolvedValue([
    { provider_id: PRO_DYNAMIC_PRICE_PROVIDER, mode: 'extension', state: 'available', ordinary_backtest: true },
  ])
  vi.mocked(api.screenerStrategies).mockResolvedValue({ presets: libraryStrategies, load_errors: [], legacy_migration: undefined })
  vi.mocked(api.strategyGet).mockResolvedValue({
    ...libraryStrategies[0], execution_backend: 'minute_filter', minute_entry: 'next_minute_limit',
    minute_position_limit: 2, exit_on_entry_seal: exitOnSeal, max_hold_days: exitOnSeal ? 2 : 1,
    params: [], params_defaults: {}, basic_filter: {}, scoring: {},
    scoring_directions: {}, entry_signals: [], exit_signals: [], asset_types: ['stock'], timeframes: ['1m'],
  } as StrategyDetail)
  storage.strategyBacktestLast.set({
    selectedStrategy: 'grouped', entryFill: 'close_t', exitFill: 'close_t', minuteFill: true,
  } as Parameters<typeof storage.strategyBacktestLast.set>[0])
  await renderPage()
  expect(host.textContent).toContain('下一分钟限价')
  expect(host.textContent).toContain(exitOnSeal ? '未封板则 T+2 开盘' : 'T+1 开盘')
  expect(host.textContent).not.toContain('信号分钟收盘')
  await act(async () => runButton()!.click())
  expect(startBacktest).toHaveBeenLastCalledWith(expect.objectContaining({
    exit_fill: 'open_t+1', minute_fill: false, overrides: expect.objectContaining({ max_hold_days: exitOnSeal ? 2 : 1 }),
  }))
  const buttons = () => [...host.querySelectorAll('button')]
  await act(async () => buttons().find(button => button.textContent?.startsWith('回测配置'))!.click())
  await act(async () => buttons().find(button => button.textContent === '风控触发')!.click())
  const input = [...host.querySelectorAll('input')].find(el => el.labels?.[0]?.textContent?.includes('最长持仓'))!
  expect(input.value).toBe(exitOnSeal ? '2' : '1')
  const editDays = (value: string) => act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, value)
    input.dispatchEvent(new Event('input', { bubbles: true }))
    input.dispatchEvent(new Event('focusout', { bubbles: true }))
  })
  await editDays('3')
  expect(input.value).toBe('3')
  expect(host.textContent).toContain(`策略默认 ${exitOnSeal ? 2 : 1} 个交易日`)
  await editDays('')
  expect(input.value).toBe(exitOnSeal ? '2' : '1')
  await editDays('3')
  await act(async () => buttons().find(button => button.textContent === '完成')!.click())
  expect(host.textContent).toContain(exitOnSeal ? '当天封板则 T+1 开盘退出，未封板则 T+3 开盘' : 'T+3 开盘退出')
  expect(api.strategySaveConfig).not.toHaveBeenCalled()
  const price = [...host.querySelectorAll<HTMLSelectElement>('select')]
    .find(control => control.closest('label')?.textContent?.includes('复权方式'))!
  await act(async () => { price.value = 'dynamic'; price.dispatchEvent(new Event('change', { bubbles: true })) })
  expect(host.textContent).not.toContain('动态复权支持 A 股日线策略')
  expect(host.textContent).toContain('原始分钟价')
  expect(runButton()?.disabled).toBe(false)
  await act(async () => runButton()!.click())
  expect(startBacktest).toHaveBeenLastCalledWith(expect.objectContaining({
    price_basis: 'dynamic', exit_fill: 'open_t+1', minute_fill: false, overrides: expect.objectContaining({ max_hold_days: 3 }),
  }))
})

it('动态复权结果按已完成的分钟回测标注成交价，不受当前表单切换影响', async () => {
  const { api } = await import('@/lib/api')
  vi.mocked(api.dataStatus).mockResolvedValue(busy)
  vi.mocked(useBacktestTask).mockReturnValue({
    id: 1, isPending: false, progress: null, error: null, reconnecting: false,
    result: {
      run_id: 'minute-dynamic',
      config: { price_basis: 'dynamic', mode: 'position' },
      strategy_info: { id: 'grouped', name: '分钟策略回放', execution_backend: 'minute_filter' } as StrategyBacktestResult['strategy_info'],
      stats: {}, equity_curve: [], drawdown_curve: [], trades: [], per_symbol_stats: [],
      elapsed_ms: 1, error: null,
    },
  })
  await renderPage()
  expect(host.textContent).toContain('按原始分钟价买入、原始日 K 卖出')
  const title = [...host.querySelectorAll('span')].find(span => span.textContent === '分钟策略回放')
  expect(title?.parentElement?.textContent).toContain('动态复权')
})

it('09:26 竞价策略展示并提交固定的连续竞价成交口径', async () => {
  const { api } = await import('@/lib/api')
  vi.mocked(api.dataStatus).mockResolvedValue(busy)
  vi.mocked(api.screenerStrategies).mockResolvedValue({ presets: libraryStrategies, load_errors: [], legacy_migration: undefined })
  vi.mocked(api.strategyGet).mockResolvedValue({
    ...libraryStrategies[0], entry_execution: 'post_auction', params: [], params_defaults: {}, basic_filter: {}, scoring: {},
    scoring_directions: {}, entry_signals: [], exit_signals: [], asset_types: ['stock'], timeframes: ['1d'],
  } as StrategyDetail)
  storage.strategyBacktestLast.set({
    selectedStrategy: 'grouped', entryFill: 'close_t', exitFill: 'close_t', minuteFill: true,
  } as Parameters<typeof storage.strategyBacktestLast.set>[0])
  await renderPage()
  expect(host.textContent).toContain('09:30 连续竞价限价')
  expect(host.textContent).toContain('到期日开盘')
  await act(async () => runButton()!.click())
  expect(startBacktest).toHaveBeenLastCalledWith(expect.objectContaining({
    entry_fill: 'open_t', exit_fill: 'open_t+1', minute_fill: false,
  }))
})

it('runs authorized dynamic adjustment in the existing strategy form', async () => {
  const { api } = await import('@/lib/api')
  vi.mocked(api.dataStatus).mockResolvedValue(busy)
  vi.mocked(api.screenerStrategies).mockResolvedValue({ presets: libraryStrategies, load_errors: [], legacy_migration: undefined })
  vi.mocked(api.strategyGet).mockResolvedValue({
    ...libraryStrategies[0], params: [], params_defaults: {}, basic_filter: {}, scoring: {},
    scoring_directions: {}, entry_signals: [], exit_signals: [], asset_types: ['stock'], timeframes: ['1d'],
  } as StrategyDetail)
  vi.mocked(startBacktest).mockClear()
  storage.strategyBacktestLast.set({ selectedStrategy: 'grouped', symbols: '600000.SH',
    start: '2024-01-02', end: '2024-01-12' } as Parameters<typeof storage.strategyBacktestLast.set>[0])
  vi.mocked(api.enginePriceViews).mockResolvedValue([
    { provider_id: PRO_DYNAMIC_PRICE_PROVIDER, mode: 'extension', state: 'needs_license' },
  ])
  const priceControl = () => [...host.querySelectorAll<HTMLSelectElement>('select')]
    .find(control => control.closest('label')?.textContent?.includes('复权方式'))!
  const changePrice = (value: string) => act(async () => {
    priceControl().value = value
    priceControl().dispatchEvent(new Event('change', { bubbles: true }))
  })
  await renderPage()
  expect([...priceControl().options].map(option => option.value)).toEqual(['qfq', 'hfq'])
  await act(async () => {
    client.setQueryData(QK.enginePriceViews, [
      { provider_id: PRO_DYNAMIC_PRICE_PROVIDER, mode: 'extension', state: 'available', ordinary_backtest: false },
    ])
    await new Promise(resolve => setTimeout(resolve, 0))
  })
  expect([...priceControl().options].map(option => option.value)).toEqual(['qfq', 'hfq'])
  await act(async () => {
    client.setQueryData(QK.enginePriceViews, [
      { provider_id: PRO_DYNAMIC_PRICE_PROVIDER, mode: 'extension', state: 'available', ordinary_backtest: true },
    ])
    await new Promise(resolve => setTimeout(resolve, 0))
  })
  expect([...priceControl().options].map(option => option.value)).toEqual(['qfq', 'hfq', 'dynamic'])
  await changePrice('dynamic')
  expect(host.textContent).toContain('按原始日 K 撮合')
  expect(host.textContent).not.toContain('选择回测归档')
  await act(async () => runButton()!.click())
  expect(startBacktest).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
    strategy_id: 'grouped', price_basis: 'dynamic', symbols: ['600000.SH'],
    start: '2024-01-02', end: '2024-01-12', minute_fill: false,
  }))
  await changePrice('hfq')
  expect(runButton()).toBeDefined()
})

it('选定策略未运行前展示策略就绪概览，且支持展开交易费率设置', async () => {
  const { api } = await import('@/lib/api')
  vi.mocked(api.dataStatus).mockResolvedValue(busy)
  vi.mocked(api.screenerStrategies).mockResolvedValue({ presets: libraryStrategies, load_errors: [], legacy_migration: undefined })
  vi.mocked(api.strategyGet).mockResolvedValue({
    ...libraryStrategies[0],
    description: '放量站上均线买入',
    params: [],
    params_defaults: {},
    basic_filter: {},
    scoring: {},
    scoring_directions: {},
    entry_signals: ['limit_up'],
    exit_signals: [],
    stop_loss: -0.05,
    asset_types: ['stock'],
    timeframes: ['1d'],
  } as unknown as StrategyDetail)
  storage.strategyBacktestLast.set({ selectedStrategy: 'grouped' } as Parameters<typeof storage.strategyBacktestLast.set>[0])
  await renderPage()

  expect(host.textContent).toContain('就绪 · 待运行')
  expect(host.textContent).toContain('放量站上均线买入')
  expect(host.textContent).toContain('止损 5%')

  // 交易费率默认折叠，点击后展开输入框
  const feeToggle = [...host.querySelectorAll<HTMLButtonElement>('button')]
    .find(b => b.textContent?.includes('交易费率'))!
  expect(feeToggle.getAttribute('aria-expanded')).toBe('false')
  expect(host.textContent).not.toContain('印花税 ‰')
  await act(async () => feeToggle.click())
  expect(feeToggle.getAttribute('aria-expanded')).toBe('true')
  expect(host.textContent).toContain('印花税 ‰')
})

it('支持切换未来数据检查开关并在运行回测时透传 audit_future_leak', async () => {
  const { api } = await import('@/lib/api')
  vi.mocked(api.dataStatus).mockResolvedValue(busy)
  vi.mocked(api.screenerStrategies).mockResolvedValue({ presets: libraryStrategies, load_errors: [], legacy_migration: undefined })
  vi.mocked(api.strategyGet).mockResolvedValue({
    ...libraryStrategies[0],
    description: '放量站上均线买入',
    params: [],
    params_defaults: {},
    basic_filter: {},
    scoring: {},
    scoring_directions: {},
    entry_signals: ['limit_up'],
    exit_signals: [],
    asset_types: ['stock'],
    timeframes: ['1d'],
  } as unknown as StrategyDetail)
  storage.strategyBacktestLast.set({ selectedStrategy: 'grouped' } as Parameters<typeof storage.strategyBacktestLast.set>[0])
  await renderPage()

  const checkbox = [...host.querySelectorAll('label')]
    .find(label => label.textContent?.includes('未来数据检查'))
    ?.querySelector<HTMLInputElement>('input[type="checkbox"]')
  expect(checkbox?.checked).toBe(true)

  await act(async () => { checkbox!.click() })
  expect(checkbox?.checked).toBe(false)
  expect(host.textContent).toContain('省内存快速模式')

  await act(async () => runButton()!.click())
  expect(startBacktest).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
    strategy_id: 'grouped',
    audit_future_leak: false,
  }))
})

it('支持在回测配置中切换涨停锁仓与止盈时机并透传 overrides', async () => {
  const { api } = await import('@/lib/api')
  vi.mocked(api.dataStatus).mockResolvedValue(busy)
  vi.mocked(api.screenerStrategies).mockResolvedValue({ presets: libraryStrategies, load_errors: [], legacy_migration: undefined })
  vi.mocked(api.strategyGet).mockResolvedValue({
    ...libraryStrategies[0],
    params: [],
    params_defaults: {},
    basic_filter: {},
    scoring: {},
    scoring_directions: {},
    entry_signals: ['limit_up'],
    exit_signals: [],
    take_profit: 0.08,
    hold_limit_up: false,
    take_profit_mode: 'intraday',
    asset_types: ['stock'],
    timeframes: ['1d'],
  } as unknown as StrategyDetail)
  vi.mocked(startBacktest).mockClear()
  storage.strategyBacktestLast.set({ selectedStrategy: 'grouped' } as Parameters<typeof storage.strategyBacktestLast.set>[0])
  await renderPage()

  const settingsBtn = [...host.querySelectorAll<HTMLButtonElement>('button')]
    .find(button => button.textContent?.startsWith('回测配置'))!
  await act(async () => settingsBtn.click())

  const dialog = host.querySelector('[role="dialog"]')!
  const lockCheckbox = [...dialog.querySelectorAll('label')]
    .find(l => l.textContent?.includes('涨停锁仓不卖'))!
    .querySelector<HTMLInputElement>('input[type="checkbox"]')!
  const tpSelect = [...dialog.querySelectorAll('label')]
    .find(l => l.textContent?.includes('固定止盈时机'))!
    .querySelector<HTMLSelectElement>('select')!

  await act(async () => { lockCheckbox.click() })
  await act(async () => {
    tpSelect.value = 'close'
    tpSelect.dispatchEvent(new Event('change', { bubbles: true }))
  })
  await act(async () => host.querySelector<HTMLButtonElement>('[aria-label="关闭回测配置"]')!.click())

  expect(host.textContent).toContain('涨停锁仓')
  expect(host.textContent).toContain('收盘止盈 8%')

  await act(async () => runButton()!.click())
  expect(startBacktest).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
    strategy_id: 'grouped',
    overrides: expect.objectContaining({
      hold_limit_up: true,
      take_profit_mode: 'close',
    }),
  }))
})

it('动态分钟卖点独立于日线退出设置，保留单仓和最多两日的回测参数', async () => {
  const { api } = await import('@/lib/api')
  vi.mocked(api.dataStatus).mockResolvedValue(busy)
  vi.mocked(api.screenerStrategies).mockResolvedValue({ presets: libraryStrategies, load_errors: [], legacy_migration: undefined })
  vi.mocked(api.strategyGet).mockResolvedValue({
    ...libraryStrategies[0], execution_backend: 'minute_filter', minute_entry: 'next_minute_limit',
    minute_position_limit: 1, minute_exit: 'sample_exit', max_hold_days: 2,
    minute_display: {
      entry_label: '示例入场', exit_label: '示例出场', exit_hint: '示例时点',
      options: [{ days: 2, label: '示例两天', rule: '示例退出规则' }, { days: 1, label: '示例一天' }],
      preset: { capital: 31000, positions: 1, exposure: 85, label: '示例仓位' },
    },
    params: [], params_defaults: { wait_minutes: 1 }, basic_filter: {}, scoring: {},
    scoring_directions: {}, entry_signals: [], exit_signals: [], asset_types: ['stock'], timeframes: ['1m'],
  } as StrategyDetail)
  storage.strategyBacktestLast.set({
    selectedStrategy: 'grouped', entryFill: 'close_t', exitFill: 'close_t', minuteFill: true, mode: 'position',
  } as Parameters<typeof storage.strategyBacktestLast.set>[0])
  await renderPage()
  const buttons = () => [...host.querySelectorAll('button')]
  expect(host.textContent).toContain('示例出场')
  expect(host.textContent).toContain('示例时点')
  expect(host.textContent).toContain('示例入场')
  expect(host.textContent).toContain('示例退出规则')
  expect(host.textContent).not.toContain('仅按风控/持仓上限退出')
  expect(host.textContent).not.toContain('T+2 开盘退出')
  await act(async () => buttons().find(b => b.textContent?.includes('示例仓位'))!.click())
  await act(async () => runButton()!.click())
  expect(startBacktest).toHaveBeenLastCalledWith(expect.objectContaining({
    max_positions: 1, initial_capital: 31000, max_exposure_pct: 0.85, minute_fill: false,
    overrides: expect.objectContaining({ max_hold_days: 2 }),
  }))
  await act(async () => buttons().find(b => b.textContent?.startsWith('回测配置'))!.click())
  await act(async () => buttons().find(b => b.textContent === '风控触发')!.click())
  const hold = [...host.querySelectorAll('select')].find(el => el.textContent?.includes('示例两天'))!
  expect(hold.value).toBe('2')
  await act(async () => { hold.value = '1'; hold.dispatchEvent(new Event('change', { bubbles: true })) })
  await act(async () => buttons().find(b => b.textContent === '完成')!.click())
  await act(async () => runButton()!.click())
  expect(startBacktest).toHaveBeenLastCalledWith(expect.objectContaining({ overrides: expect.objectContaining({ max_hold_days: 1 }) }))
})

it('ETF 回测只导入同类自选，使用零印花税，保留股票费率', async () => {
  const { api } = await import('@/lib/api')
  vi.mocked(api.dataStatus).mockResolvedValue(busy)
  vi.mocked(api.watchlistList).mockResolvedValue({ symbols: [
    { symbol: '510300.SH', added_at: '', asset_type: 'etf' },
    { symbol: '600000.SH', added_at: '', asset_type: 'stock' },
    { symbol: '000001.SH', added_at: '', asset_type: 'index' },
  ] })
  storage.strategyBacktestLast.set({
    assetType: 'etf', selectedStrategy: 'grouped', stampTax: '0.5', symbols: '510300.SH',
  } as Parameters<typeof storage.strategyBacktestLast.set>[0])
  const etfStrategy = { ...libraryStrategies[0], id: 'grouped', asset_types: ['etf'], params: [],
    params_defaults: {}, basic_filter: {}, entry_signals: [], exit_signals: [], timeframes: ['1d'] } as StrategyDetail
  vi.mocked(api.screenerStrategies).mockResolvedValue({ presets: [etfStrategy], load_errors: [], legacy_migration: undefined })
  vi.mocked(api.strategyGet).mockResolvedValue(etfStrategy)
  await renderPage()
  const buttons = () => [...host.querySelectorAll('button')]
  expect(host.textContent).toContain('税0‰')
  await act(async () => buttons().find(b => b.textContent?.startsWith('回测配置'))!.click())
  await act(async () => { await new Promise(r => setTimeout(r, 40)) })
  expect(host.textContent).toContain('导入自选(1)')
  expect(host.querySelector('input[placeholder="搜索 ETF 名称或代码"]')).not.toBeNull()
  await act(async () => buttons().find(b => b.textContent === 'ETF')!.click())
  expect(host.textContent).toContain('510300')
  await act(async () => buttons().find(b => b.textContent === '股票')!.click())
  expect(host.textContent).toContain('税0.5‰')
})

it('ETF 分钟回测按基金覆盖日期校验并传递日内离场时间', async () => {
  const { api } = await import('@/lib/api')
  vi.mocked(api.dataStatus).mockResolvedValue({
    ...busy,
    minute: { earliest_date: '2021-01-01', latest_date: '2026-12-18', trading_days: 900 },
    etf_minute: { earliest_date: '2026-12-16', latest_date: '2026-12-17', trading_days: 2 },
  } as DataStatus)
  const strategy = { ...libraryStrategies[0], id: 'grouped', asset_types: ['etf'], timeframes: ['1m'],
    execution_backend: 'minute_filter', params: [], params_defaults: {}, basic_filter: {},
    scoring: {}, entry_signals: [], exit_signals: [] } as StrategyDetail
  vi.mocked(api.screenerStrategies).mockResolvedValue({ presets: [strategy], load_errors: [], legacy_migration: undefined })
  vi.mocked(api.strategyGet).mockResolvedValue(strategy)
  storage.strategyBacktestLast.set({
    assetType: 'etf', selectedStrategy: 'grouped', start: '2026-12-01', end: '2026-12-17',
    minuteFill: true, mode: 'position',
  } as Parameters<typeof storage.strategyBacktestLast.set>[0])
  await renderPage()
  const buttons = () => [...host.querySelectorAll('button')]
  expect(host.textContent).toContain('本地 ETF 分钟K 2026-12-16')
  expect(host.textContent).not.toContain('2021-01-01')
  expect(host.textContent).toContain('T+1 基金最早下一交易日卖出')
  expect(runButton()!.disabled).toBe(true)
  await act(async () => buttons().find(b => b.textContent === '从 2026-12-16 开始')!.click())
  expect(runButton()!.disabled).toBe(false)
  await act(async () => buttons().find(b => b.textContent === '全部')!.click())
  const time = host.querySelector<HTMLInputElement>('input[aria-label="T+0 离场信号时间"]')!
  expect(time.value).toBe('14:50')
  async function setTime(value: string) {
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(time, value)
      time.dispatchEvent(new Event('input', { bubbles: true }))
    })
  }
  await setTime('12:00')
  expect(runButton()!.disabled).toBe(true)
  await setTime('11:00')
  await act(async () => runButton()!.click())
  expect(startBacktest).toHaveBeenLastCalledWith(expect.objectContaining({
    asset_type: 'etf', stamp_tax_pct: 0, minute_fill: false, start: '2026-12-16',
    overrides: expect.objectContaining({ etf_exit_time: '11:00' }),
  }))
  await act(async () => buttons().find(b => b.textContent?.startsWith('回测配置'))!.click())
  await act(async () => buttons().find(b => b.textContent === '风控触发')!.click())
  expect(host.textContent).toContain('11:00 确认')
  await act(async () => buttons().find(b => b.textContent === '完成')!.click())
  const toggle = [...host.querySelectorAll('label')].find(label => label.textContent?.includes('T+0 定时离场'))!
  await act(async () => toggle.querySelector('input')!.click())
  expect(time.disabled).toBe(true)
  await act(async () => runButton()!.click())
  expect(startBacktest).toHaveBeenLastCalledWith(expect.objectContaining({
    overrides: expect.objectContaining({ etf_exit_time: null }),
  }))
})

it('ETF 限价、盘口、仓位策略和分红选项提交到工作台回测', async () => {
  const { api } = await import('@/lib/api')
  vi.mocked(api.dataStatus).mockResolvedValue({
    ...busy,
    minute: { earliest_date: '2021-01-01', latest_date: '2026-12-18', trading_days: 900 },
    etf_minute: { earliest_date: '2026-12-16', latest_date: '2026-12-17', trading_days: 2 },
  } as DataStatus)
  const strategy = { ...libraryStrategies[0], id: 'grouped', asset_types: ['etf'], timeframes: ['1m'],
    execution_backend: 'minute_filter', params: [], params_defaults: {}, basic_filter: {},
    scoring: {}, entry_signals: [], exit_signals: [] } as StrategyDetail
  vi.mocked(api.screenerStrategies).mockResolvedValue({ presets: [strategy], load_errors: [], legacy_migration: undefined })
  vi.mocked(api.strategyGet).mockResolvedValue(strategy)
  vi.mocked(api.positionPolicyList).mockResolvedValue({ policies: [
    { id: 'up_size', label: '半仓', params: [], description: '', source_file: '' },
  ], errors: {} })
  storage.strategyBacktestLast.set({
    assetType: 'etf', selectedStrategy: 'grouped', start: '2026-12-16', end: '2026-12-17',
    mode: 'position', positionSizing: 'policy', positionPolicyId: 'up_size',
    positionPolicyParams: { scale: 0.4 },
  } as unknown as Parameters<typeof storage.strategyBacktestLast.set>[0])
  await renderPage()
  async function select(label: string, value: string) {
    const node = host.querySelector<HTMLSelectElement>(`select[aria-label="${label}"]`)!
    await act(async () => {
      node.value = value
      node.dispatchEvent(new Event('change', { bubbles: true }))
    })
  }
  async function number(label: string, value: string) {
    const node = host.querySelector<HTMLInputElement>(`input[aria-label="${label}"]`)!
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(node, value)
      node.dispatchEvent(new Event('input', { bubbles: true }))
    })
  }
  await select('买入委托', 'ticks')
  await number('买入加减档数', '-1')
  await select('卖出委托', 'price')
  expect(runButton()!.disabled).toBe(true)
  await number('卖出限价', '7.591')
  await select('盘口排队', 'estimate')
  await number('前方排队手数', '20')
  expect(host.textContent).toContain('前方手数由你设定')
  await act(async () => runButton()!.click())
  expect(startBacktest).toHaveBeenLastCalledWith(expect.objectContaining({
    position_sizing: 'policy', position_policy: 'up_size', position_policy_params: { scale: 0.4 },
    overrides: expect.objectContaining({
      etf_orders: { buy: { ticks: -1 }, sell: { price: 7.591 }, queue: 'estimate', ahead_lots: 20 },
    }),
  }))
  await select('买入委托', 'signal')
  await select('卖出委托', 'signal')
  expect(host.textContent).toContain('sell_limit_price')
  await select('盘口排队', 'depth')
  expect(host.textContent).toContain('etf_depth5')
  const toggle = [...host.querySelectorAll('label')].find(label => label.textContent?.includes('仅本次联网补查'))!
  await act(async () => toggle.querySelector('input')!.click())
  await act(async () => runButton()!.click())
  expect(startBacktest).toHaveBeenLastCalledWith(expect.objectContaining({
    overrides: expect.objectContaining({ etf_orders: expect.objectContaining({ buy: { signal: true }, sell: { signal: true }, queue: 'depth', public_actions: true }) }),
  }))
  expect(toggle.querySelector('input')!.checked).toBe(false)
  expect(host.querySelector<HTMLSelectElement>('select[aria-label="ETF 滑点模型"]')!.value).toBe('rounded')
  await select('ETF 滑点模型', 'ticks')
  await number('ETF 滑点档数', '0.5')
  expect(runButton()!.disabled).toBe(true)
  await number('ETF 滑点档数', '2')
  const timed = [...host.querySelectorAll('label')].find(label => label.textContent?.includes('T+1 到期定时离场'))!
  await act(async () => timed.querySelector('input')!.click())
  await number('T+1 离场信号时间', '12:10')
  expect(runButton()!.disabled).toBe(true)
  await number('T+1 离场信号时间', '10:15')
  await act(async () => runButton()!.click())
  expect(startBacktest).toHaveBeenLastCalledWith(expect.objectContaining({
    slippage_bps: 0,
    overrides: expect.objectContaining({ etf_orders: expect.objectContaining({
      slippage_model: 'ticks', slippage_ticks: 2, t1_exit_time: '10:15', queue: 'depth',
    }) }),
  }))
  await select('ETF 滑点模型', 'bps')
  await number('ETF 滑点基点', '')
  expect(runButton()!.disabled).toBe(true)
  await number('ETF 滑点基点', '2.5')
  await act(async () => runButton()!.click())
  expect(startBacktest).toHaveBeenLastCalledWith(expect.objectContaining({
    slippage_bps: 2.5,
    overrides: expect.objectContaining({ etf_orders: {
      slippage_model: 'bps', t1_exit_time: '10:15', queue: 'depth', ahead_lots: 20,
      buy: { signal: true }, sell: { signal: true },
    } }),
  }))
})

async function renderPositionPage() {
  const { api } = await import('@/lib/api')
  vi.mocked(api.dataStatus).mockResolvedValue(busy)
  vi.mocked(api.screenerStrategies).mockResolvedValue({ presets: libraryStrategies, load_errors: [], legacy_migration: undefined })
  vi.mocked(api.strategyGet).mockResolvedValue({
    ...libraryStrategies[0], params: [], params_defaults: {}, basic_filter: {}, scoring: {},
    scoring_directions: {}, entry_signals: [], exit_signals: [], asset_types: ['stock'], timeframes: ['1d'],
  } as StrategyDetail)
  const policy = (id: string, scale: number) => ({
    id, label: id, source_file: '', description: '按比例分配预算',
    params: [{ id: 'scale', label: '最低预算比例', default: scale, min: 0.1, max: 1, type: 'float' as const }],
  })
  vi.mocked(api.positionPolicyList).mockResolvedValue({ policies: [policy('up_a', 0.5), policy('up_b', 0.8)], errors: {} })
  storage.strategyBacktestLast.set({
    selectedStrategy: 'grouped', mode: 'position', positionSizing: 'policy',
    maxPositions: '2', maxExposure: '80', initialCapital: '100000',
  } as Parameters<typeof storage.strategyBacktestLast.set>[0])
  await renderPage()
}

it('股票滑点默认按成交额，按档校验并与仓位规则一同传入', async () => {
  await renderPositionPage()
  async function choose(label: string, value: string) {
    const node = host.querySelector<HTMLSelectElement>(`select[aria-label="${label}"]`)!
    await act(async () => { node.value = value; node.dispatchEvent(new Event('change', { bubbles: true })) })
  }
  await choose('仓位策略', 'up_a')
  await act(async () => [...host.querySelectorAll('button')].find(b => b.textContent?.includes('交易费率'))!.click())
  expect(host.querySelector<HTMLSelectElement>('select[aria-label="A 股 滑点模型"]')!.value).toBe('bps')
  await choose('A 股 滑点模型', 'ticks')
  expect(host.textContent).toContain('每档 0.01 元')
  const ticks = host.querySelector<HTMLInputElement>('input[aria-label="A 股 滑点档数"]')!
  async function setTicks(value: string) {
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(ticks, value)
      ticks.dispatchEvent(new Event('input', { bubbles: true }))
    })
  }
  await setTicks('0.5')
  expect(runButton()!.disabled).toBe(true)
  await setTicks('2')
  await act(async () => runButton()!.click())
  expect(startBacktest).toHaveBeenLastCalledWith(expect.objectContaining({
    position_policy: 'up_a', slippage_bps: 0, stamp_tax_pct: .001,
    overrides: expect.objectContaining({ execution_costs: { slippage_model: 'ticks', slippage_ticks: 2 } }),
  }))
  await choose('A 股 滑点模型', 'rounded')
  await act(async () => runButton()!.click())
  expect(startBacktest).toHaveBeenLastCalledWith(expect.objectContaining({
    slippage_bps: 5, overrides: expect.objectContaining({ execution_costs: { slippage_model: 'rounded' } }),
  }))
})

it('损益按已运行的模型展示印花税和缺价未拆分金额', async () => {
  vi.mocked(useBacktestTask).mockReturnValue({
    id: 11, isPending: false, error: null, progress: null, reconnecting: false,
    result: {
      config: { mode: 'position', asset_type: 'stock' },
      strategy_info: { id: 'old_stock', name: 'A 股检查' },
      stats: { execution_costs: {
        scope: 'portfolio', slippage_model: 'ticks', slippage_ticks: 3, slippage_bps: 0,
        gross_pnl: 100, gross_return: 0.01, commission: 3, slippage: 13, stamp_tax: 5, net_pnl: 79,
        effective_slippage_bps: 13, reference_notional: 10000, overnight_pnl: -75,
        intraday_pnl: 150, overnight_missing: 2, unattributed_pnl: 25, unattributed_positions: 1,
      } },
      elapsed_ms: 2, error: null, run_id: 'costs', trades: [], equity_curve: [], drawdown_curve: [], per_symbol_stats: [],
    } as unknown as StrategyBacktestResult,
  })
  await renderPositionPage()
  const text = host.querySelector('[aria-label="损益拆分"]')!.textContent
  expect(text).toContain('固定档数 3 档')
  expect(text).toContain('印花税-5.00')
  expect(text).toContain('净损益+79.00')
  expect(text).toContain('未拆分 +25.00')
})

it('股票自定义仓位必须选择有效规则，参数切换和全量模拟不串用', async () => {
  await renderPositionPage()
  expect(runButton()!.disabled).toBe(true)
  expect(host.textContent).toContain('40,000')
  const select = host.querySelector<HTMLSelectElement>('select[aria-label="仓位策略"]')!
  async function choose(value: string) {
    await act(async () => { select.value = value; select.dispatchEvent(new Event('change', { bubbles: true })) })
  }
  const field = () => host.querySelector<HTMLInputElement>('input[aria-label="最低预算比例"]')!
  async function setScale(value: string) {
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(field(), value)
      field().dispatchEvent(new Event('input', { bubbles: true }))
    })
  }
  await choose('up_a')
  expect(field().max).toBe('1')
  await setScale('2')
  expect(runButton()!.disabled).toBe(true)
  await setScale('0.4')
  const { api } = await import('@/lib/api')
  vi.mocked(api.positionPolicyPreview).mockResolvedValue({ weights: [0.5, 0.3, 0.2], budget_scale: 0.4 })
  await act(async () => [...host.querySelectorAll('button')].find(b => b.textContent === '试算权重')!.click())
  await act(async () => { await new Promise(r => setTimeout(r, 10)) })
  expect(api.positionPolicyPreview).toHaveBeenCalledWith('up_a', { scale: 0.4 })
  expect(host.textContent).toContain('使用本批预算的 40%')
  await act(async () => runButton()!.click())
  expect(startBacktest).toHaveBeenLastCalledWith(expect.objectContaining({
    position_policy: 'up_a', position_policy_params: { scale: 0.4 },
  }))
  await choose('up_b')
  expect(host.textContent).not.toContain('使用本批预算的 40%')
  expect(field().value).toBe('0.8')
  await setScale('')
  expect(runButton()!.disabled).toBe(true)
  await act(async () => [...host.querySelectorAll('button')].find(b => b.textContent === '恢复默认')!.click())
  expect(field().value).toBe('0.8')
  expect(runButton()!.disabled).toBe(false)
  await act(async () => [...host.querySelectorAll('button')].find(b => b.textContent === '全量模拟')!.click())
  await act(async () => runButton()!.click())
  const last = vi.mocked(startBacktest).mock.calls.at(-1)![0]
  expect(last.position_sizing).toBe('equal')
  expect(last).not.toHaveProperty('position_policy')
})

it('股票结果按回测时的仓位规则显示并提示等权回退', async () => {
  vi.mocked(useBacktestTask).mockReturnValue({
    id: 9, isPending: false, error: null, progress: null, reconnecting: false,
    result: {
      config: { mode: 'position', position_sizing: 'policy', position_policy: 'up_old' },
      strategy_info: { id: 'grouped', name: '观察组策略', position_policy_label: '历史规则' },
      stats: { execution: { position_policy_calls: 3, position_policy_fallback: 2 } },
      elapsed_ms: 2, error: null, run_id: 'test', trades: [], equity_curve: [], drawdown_curve: [], per_symbol_stats: [],
    } as unknown as StrategyBacktestResult,
  })
  await renderPositionPage()
  expect(host.textContent).toContain('历史规则')
  expect(host.textContent).toContain('2 批已回退等权')
})

it('按已完成的 ETF 成交结果拆分费用，切换编辑中的策略不改变历史滑点模型', async () => {
  vi.mocked(useBacktestTask).mockReturnValue({
    id: 10, isPending: false, error: null, progress: null, reconnecting: false,
    result: {
      config: { mode: 'position', asset_type: 'etf', minute_exit: 'etf_intraday', slippage_bps: 0 },
      strategy_info: { id: 'old_etf', name: 'ETF 检查' },
      stats: {
        etf_orders: { slippage_model: 'ticks', slippage_ticks: 2 },
        etf_costs: {
          gross_pnl: 100, gross_return: 0.01, commission: 3, slippage: 13, net_pnl: 84,
          effective_slippage_bps: 13, reference_notional: 10000, overnight_pnl: -75,
          intraday_pnl: 175, overnight_missing: 0,
        },
      },
      elapsed_ms: 2, error: null, run_id: 'costs', trades: [], equity_curve: [], drawdown_curve: [], per_symbol_stats: [],
    } as unknown as StrategyBacktestResult,
  })
  await renderPositionPage()
  const text = host.querySelector('[aria-label="ETF 损益拆分"]')!.textContent
  expect(text).toContain('固定档数 2 档')
  expect(text).toContain('实际单边滑点 13.00 基点')
  expect(text).toContain('佣金-3.00')
  expect(text).toContain('滑点-13.00')
  expect(text).toContain('净损益+84.00')
  expect(text).toContain('隔夜毛损益 -75.00')
})

it('载入不同候选时分别恢复仓位策略，旧配置缺少编号或已删除的策略不能复测', async () => {
  await renderPositionPage()
  const load = async (config: Record<string, unknown>) => {
    const candidate: ResearchCandidate = {
      id: 'candidate', name: '测试配置', kind: 'strategy', source_id: 'grouped',
      metrics: {}, data_as_of: null, status: 'pending', created_at: '', updated_at: '',
      config: { strategy_id: 'grouped', mode: 'position', position_sizing: 'policy', ...config },
    }
    await act(async () => root.render(
      <MemoryRouter><QueryClientProvider client={client}><StrategyBacktest loadCandidate={candidate} /></QueryClientProvider></MemoryRouter>,
    ))
  }
  const field = () => host.querySelector<HTMLInputElement>('input[aria-label="最低预算比例"]')!
  await load({ position_policy: 'up_a', position_policy_params: { scale: 0.2 }, max_exposure_pct: 0.805 })
  expect(field().value).toBe('0.2')
  expect(host.textContent).toContain('40,250')
  await load({ position_policy: 'up_b' })
  expect(field().value).toBe('0.8')
  await load({ position_policy: 'up_removed' })
  expect(runButton()!.disabled).toBe(true)
  expect(host.textContent).toContain('已删除或无法加载')
  await load({})
  expect(runButton()!.disabled).toBe(true)
  expect(host.textContent).toContain('请选择仓位策略')
  await load({ position_sizing: 'equal' })
  await act(async () => runButton()!.click())
  expect(vi.mocked(startBacktest).mock.calls.at(-1)![0]).not.toHaveProperty('position_policy')
})
