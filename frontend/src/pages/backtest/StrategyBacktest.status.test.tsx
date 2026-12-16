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
import type { DataStatus, StrategyBacktestResult, StrategyDetail } from '@/lib/api'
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
