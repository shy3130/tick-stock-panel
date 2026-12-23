// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { Screener } from './Screener'
import { api, type KlineRow } from '@/lib/api'
import { toast } from '@/components/Toast'
import { useQuoteStream } from '@/lib/useQuoteStream'
import { QK } from '@/lib/queryKeys'
import { storage } from '@/lib/storage'

const state = vi.hoisted(() => ({
  pool: ['minute', 'daily'],
  groups: [] as { id: string; name: string }[],
  groupById: {} as Record<string, string>,
  removeFromPool: vi.fn<(id: string, successMessage?: string) => Promise<void>>(),
  prune: vi.fn(),
  builderSaved: null as null | ((id: string, researchOnly?: boolean) => Promise<void>),
  showCandle: false,
  prefs: { screener_auto_run: false },
}))
vi.mock('@/lib/api', async importOriginal => {
  const original = await importOriginal<typeof import('@/lib/api')>()
  return { ...original, api: { ...original.api,
    screenerTradingDates: vi.fn(), screenerStrategies: vi.fn(), strategyList: vi.fn(), screenerCachedSummary: vi.fn(), screenerCachedResult: vi.fn(), screenerCached: vi.fn(),
    screenerRunPreset: vi.fn(), screenerRunAll: vi.fn(), klineDailyBatch: vi.fn(),
    screenerColumnProfiles: vi.fn(), screenerResultExt: vi.fn(),
    strategyGet: vi.fn(async (id: string) => ({
      id, name: id === 'daily' ? '日线策略' : '分钟策略', source: 'custom', description: '', tags: [],
      execution_backend: id === 'daily' ? 'polars_expr' : 'minute_filter', asset_types: ['stock'],
      timeframes: [id === 'daily' ? '1d' : '1m'], version: '1', basic_filter: {}, params: [],
      params_defaults: {}, scoring: {}, scoring_directions: {}, entry_signals: [], exit_signals: [],
      minute_exit_trigger_supported_signals: [], stop_loss: null, take_profit: null, trailing_stop: null,
      trailing_take_profit_activate: null, trailing_take_profit_drawdown: null, max_hold_days: null,
      order_by: 'score', descending: true, limit: 50,
    })),
    strategySaveConfig: vi.fn(async () => ({ ok: true })),
    customSignalsOptions: vi.fn(async () => ({ fields: [], groups: [], stringFields: [] })),
    customSignalsList: vi.fn(async () => ({ signals: [] })),
    factorColumns: vi.fn(async () => ({ columns: [] })),
    extDataSchemaAll: vi.fn(async () => ({ items: [] })),
    watchlistList: vi.fn(async () => ({ symbols: [] })),
    monitorRulesList: vi.fn(async () => ({ rules: [] })),
    minuteRefreshStatus: vi.fn(async () => ({ enabled: false, running: false })),
  } }
})
vi.mock('@/lib/useSharedQueries', () => ({
  usePreferences: () => ({ data: state.prefs }),
  useCapabilities: () => ({ data: { capabilities: {} } }),
  useQuoteStatus: () => ({ data: { running: false, is_trading_hours: false } }),
}))
vi.mock('@/lib/useDataVersions', () => ({ useDataVersions: () => {} }))
vi.mock('@/lib/useStrategyPool', () => ({ useStrategyPool: () => ({
  pool: state.pool,
  groups: state.groups,
  groupNames: new Map(state.groups.map(g => [g.id, g.name])),
  metaMap: new Map(state.pool.map(id => [id, { group: state.groupById[id] ?? null, archived: false, archived_at: null, added_at: '2026-01-01T00:00:00' }])),
  archivedIds: [],
  isLoading: false,
  isError: false,
  addToPool: vi.fn(), removeFromPool: state.removeFromPool, reorderPool: vi.fn(),
  archiveStrategy: vi.fn(), unarchiveStrategy: vi.fn(), discardRecord: vi.fn(),
  setStrategyGroup: vi.fn(), createGroup: vi.fn(), renameGroup: vi.fn(),
  reorderGroups: vi.fn(), deleteGroup: vi.fn(),
  handleStrategyDeleted: vi.fn(),
  prune: state.prune, isInPool: (id: string) => state.pool.includes(id),
}) }))
vi.mock('@/lib/useSharedMutations', () => ({ useWatchlistBatchAdd: () => ({ mutate: vi.fn(), isPending: false }) }))
vi.mock('@/components/ListColumnCustomizer', () => ({ ListColumnCustomizer: () => null }))
vi.mock('@/components/screener/StrategyBuilderDialog', () => ({ StrategyBuilderDialog: (props: { onSavedId: typeof state.builderSaved }) => {
  state.builderSaved = props.onSavedId
  return null
} }))
vi.mock('@/components/StockPreviewDialog', () => ({ StockPreviewDialog: () => null }))
vi.mock('@/components/screener/ScreenerTable', () => ({
  ScreenerTable: ({ rows, klineData }: { rows: { symbol: string; close?: number; change_pct?: number; rank__bid?: number }[]; klineData: Record<string, KlineRow[]> }) => (
    <output data-candles={JSON.stringify(klineData)} data-bid={rows[0]?.rank__bid}>{rows.map(row => `${row.symbol} ${row.close ?? ''} ${row.change_pct ?? ''}`).join(',')}</output>
  ),
}))
vi.mock('@/components/Toast', () => ({ toast: vi.fn() }))

class MockQuoteSource extends EventTarget {
  static current: MockQuoteSource

  constructor() {
    super()
    MockQuoteSource.current = this
  }

  close() {}

  emit(event: string, revision: string) {
    this.dispatchEvent(new MessageEvent(event, { data: JSON.stringify({ revision }) }))
  }
}

function QuoteStream({ enabled }: { enabled: boolean }) {
  useQuoteStream(enabled, undefined)
  return null
}

let host: HTMLDivElement
let root: Root
let client: QueryClient
const day = '2026-11-06'
const errorMessage = '策略参数已变化，请重新计算'

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.useFakeTimers()
  vi.setSystemTime(new Date(day + 'T10:00:00+08:00'))
  vi.clearAllMocks()
  state.showCandle = false
  state.pool = ['minute', 'daily']
  state.groups = []
  state.groupById = {}
  state.removeFromPool.mockReset().mockResolvedValue(undefined)
  state.prefs.screener_auto_run = false
  localStorage.clear()
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} unobserve() {} })
  vi.stubGlobal('fetch', vi.fn(() => { throw new Error('Unexpected network request in Screener test') }))
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
  client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  vi.mocked(api.screenerColumnProfiles).mockImplementation(async () => ({
    revision: '1', bindings: {}, profiles: [], columns: state.showCandle ? [{
      id: 'builtin:candle', visible: true, source: { type: 'builtin', key: 'candle' }, label: '日K',
      candleConfig: { days: 2, eventColors: true },
    }] : null,
  }))
  vi.mocked(api.screenerTradingDates).mockResolvedValue({ available_dates: ['2026-11-04', day], holiday_dates: ['2026-10-01'] })
  vi.mocked(api.screenerStrategies).mockResolvedValue({ presets: [
    { id: 'minute', name: '分钟策略', source: 'custom', asset_types: ['stock'], timeframes: ['1m'] },
    { id: 'daily', name: '日线策略', source: 'custom', asset_types: ['stock'], timeframes: ['1d'] },
  ] } as any)
  vi.mocked(api.screenerCachedSummary).mockResolvedValue({ as_of: day, results: {
    minute: { as_of: day, total: 5 }, daily: { as_of: day, total: 1 },
  }, today_ever_counts: {}, minute_pending: [] } as any)
  vi.mocked(api.screenerCachedResult).mockResolvedValue({ result: {
    as_of: day, strategy: 'daily', total: 1, rows: [{ symbol: '000001.SZ', score: 1 }], elapsed_ms: 0,
  }, strategy_ids_by_symbol: {}, today_ever_rows: null } as any)
  vi.mocked(api.screenerRunPreset).mockRejectedValue(new Error(errorMessage))
})

afterEach(async () => {
  await act(async () => root.unmount())
  client.clear()
  host.remove()
  vi.clearAllTimers()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

async function tick() {
  await act(async () => { await vi.advanceTimersByTimeAsync(20) })
}

async function render(realtimeEnabled?: boolean) {
  await act(async () => root.render(
    <MemoryRouter><QueryClientProvider client={client}>
      {realtimeEnabled !== undefined && <QuoteStream enabled={realtimeEnabled} />}
      <Screener />
    </QueryClientProvider></MemoryRouter>,
  ))
  await tick()
}

it('refreshes the complete daily and minute library before adding a saved minute strategy', async () => {
  const all = (await api.screenerStrategies(undefined, 'all')).presets
  vi.mocked(api.screenerStrategies).mockImplementation(async (_asset, timeframe = '1d') => ({
    presets: timeframe === 'all' ? all : all.filter(item => item.timeframes.includes('1d')),
    load_errors: [], legacy_migration: undefined,
  }))
  await render()
  await act(async () => { await state.builderSaved!('minute', false) })
  expect(api.screenerStrategies).toHaveBeenLastCalledWith(undefined, 'all')
  expect(api.screenerRunAll).not.toHaveBeenCalled()
})

async function clickCard(name: string) {
  const button = [...host.querySelectorAll('button')].find(el => el.textContent?.includes(name))
  expect(button).toBeTruthy()
  await act(async () => button!.click())
  await tick()
}

it('requests only the selected columns on the first run and does not reload profiles per card', async () => {
  const ext = (fieldName: string) => ({
    id: 'ext:rank:' + fieldName, label: fieldName, visible: true,
    source: { type: 'ext' as const, configId: 'rank', fieldName },
  })
  vi.mocked(api.screenerColumnProfiles).mockResolvedValueOnce({
    revision: '1', columns: [ext('daily')], bindings: { minute: 'auction' },
    profiles: [{ id: 'auction', name: '竞价专用', columns: [ext('bid')] }],
  })
  vi.mocked(api.screenerRunPreset).mockResolvedValueOnce({
    strategy: 'minute', as_of: day, total: 1, elapsed_ms: 0, rows: [{ symbol: 'A', rank__bid: 1 }],
  })
  await render()
  await clickCard('日线策略')
  expect(api.screenerCachedResult).toHaveBeenLastCalledWith('daily', 'rank.daily', false, day, undefined)
  await clickCard('分钟策略')
  expect(api.screenerRunPreset).toHaveBeenCalledWith('minute', undefined, day, 'rank.bid', 'stock', '1m', true)
  expect(host.querySelector('[title="列表配置"]')?.textContent).toContain('竞价专用')
  await clickCard('日线策略')
  expect(host.querySelector('[title="列表配置"]')?.textContent).toContain('全局默认')
  expect(api.screenerColumnProfiles).toHaveBeenCalledTimes(1)
  expect(api.screenerRunPreset).toHaveBeenCalledTimes(1)
  expect(api.screenerResultExt).not.toHaveBeenCalled()
  expect(api.screenerRunAll).not.toHaveBeenCalled()
})

it('reuses an in-flight preference read on a quick click, and projects changed fields without rescanning', async () => {
  const bid = (snapshotAt: string) => ({
    id: 'ext:rank:bid', label: '竞价', visible: true,
    source: { type: 'ext' as const, configId: 'rank', fieldName: 'bid' },
    extDisplay: { displayMode: 'text' as const, snapshotAt },
  })
  const dataAt = (time: string) => ({
    revision: time, columns: [], bindings: { minute: 'auction' },
    profiles: [{ id: 'auction', name: '竞价专用', columns: [bid(time)] }],
  })
  let ready!: (value: ReturnType<typeof dataAt>) => void
  vi.mocked(api.screenerColumnProfiles).mockImplementationOnce(() => new Promise(resolve => { ready = resolve }))
  vi.mocked(api.screenerRunPreset).mockResolvedValueOnce({
    strategy: 'minute', as_of: day, total: 1, elapsed_ms: 0, rows: [{ symbol: 'A', rank__bid: 10 }],
  })
  await render()
  await clickCard('分钟策略')
  expect(api.screenerRunPreset).not.toHaveBeenCalled()
  expect(host.textContent).toContain('正在读取列方案')
  await act(async () => ready(dataAt('09:20')))
  await tick()
  expect(api.screenerColumnProfiles).toHaveBeenCalledTimes(1)
  expect(api.screenerRunPreset).toHaveBeenCalledWith('minute', undefined, day, 'rank.bid@09:20', 'stock', '1m', true)
  expect(host.querySelector('output')?.dataset.bid).toBe('10')

  let finish!: (value: Awaited<ReturnType<typeof api.screenerResultExt>>) => void
  vi.mocked(api.screenerResultExt).mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
  client.setQueryData(QK.screenerColumnProfiles, dataAt('09:25'))
  await tick()
  expect(api.screenerResultExt).toHaveBeenCalledWith(['A'], day, 'rank.bid@09:25')
  expect(host.querySelector('output')?.dataset.bid).toBeUndefined()
  await act(async () => finish({ values: { A: { rank__bid: 20 } } }))
  await tick()
  expect(host.querySelector('output')?.dataset.bid).toBe('20')
  client.setQueryData(QK.screenerColumnProfiles, dataAt('09:20'))
  await tick()
  expect(host.querySelector('output')?.dataset.bid).toBe('10')
  expect(api.screenerResultExt).toHaveBeenCalledTimes(1)
  expect(api.screenerRunPreset).toHaveBeenCalledTimes(1)
  expect(api.screenerRunAll).not.toHaveBeenCalled()
})

it('uses local defaults on read failure and retries without overwriting any profiles', async () => {
  vi.mocked(api.screenerColumnProfiles).mockRejectedValueOnce(new Error('offline'))
  localStorage.setItem('screener_result_columns', JSON.stringify([{
    id: 'ext:local:n', visible: true, label: '本地字段', source: { type: 'ext', configId: 'local', fieldName: 'n' },
  }]))
  await render()
  await clickCard('日线策略')
  expect(api.screenerCachedResult).toHaveBeenLastCalledWith('daily', 'local.n', false, day, undefined)
  await clickCard('列方案读取失败，重试')
  expect(api.screenerColumnProfiles).toHaveBeenCalledTimes(2)
  expect(host.querySelector('[title="列表配置"]')?.textContent).toContain('全局默认')
  expect(api.screenerRunPreset).not.toHaveBeenCalled()
})

it('uses a bound ETF layout even with zero hits and does not request a second time for layout changes', async () => {
  const library = await api.screenerStrategies()
  vi.mocked(api.screenerStrategies).mockResolvedValue({
    ...library, presets: library.presets.map(s => ({ ...s, asset_types: ['stock', 'etf'] })),
  })
  const columns = ['z', 'a'].map(fieldName => ({
    id: 'ext:fund:' + fieldName, visible: true, label: fieldName, source: { type: 'ext' as const, configId: 'fund', fieldName },
  }))
  const snapshot = {
    revision: '1', columns: [], profiles: [{ id: 'p', name: '基金', columns }], bindings: { daily: 'p' },
  }
  vi.mocked(api.screenerColumnProfiles).mockResolvedValueOnce(snapshot)
  vi.mocked(api.screenerRunPreset).mockResolvedValueOnce({
    strategy: 'daily', as_of: day, total: 0, elapsed_ms: 0, rows: [],
  })
  await render()
  await clickCard('ETF')
  await clickCard('日线策略')
  expect(api.screenerRunPreset).toHaveBeenCalledWith('daily', undefined, day, 'fund.a,fund.z', 'etf', '1d', true)
  expect(host.querySelector('[title="列表配置"]')?.textContent).toContain('基金')
  expect(host.textContent).toContain('无命中')
  client.setQueryData(QK.screenerColumnProfiles, {
    ...snapshot, profiles: [{ id: 'p', name: '基金量价', columns: [...columns].reverse() }],
  })
  await tick()
  expect(host.querySelector('[title="列表配置"]')?.textContent).toContain('基金量价')
  expect(api.screenerRunPreset).toHaveBeenCalledTimes(1)
  expect(api.screenerCachedResult).not.toHaveBeenCalled()
  expect(api.screenerResultExt).not.toHaveBeenCalled()
})

async function openStrategySettings(name: string) {
  const card = [...host.querySelectorAll('button')].find(el => el.textContent?.includes(name))!.parentElement!
  await act(async () => card.querySelector<HTMLButtonElement>('button[title="策略设置"]')!.click())
  await tick()
}

function settingsRemoveButton(name: string) {
  return host.querySelector<HTMLButtonElement>(`[role="dialog"] header button[aria-label="将「${name}」移出已选策略"]`)
}

it('offers removal in the settings header and clears the results only after the saved pool changes', async () => {
  await render()
  await clickCard('日线策略')
  expect(host.textContent).not.toContain('移出已选')
  await openStrategySettings('日线策略')
  const remove = settingsRemoveButton('日线策略')!

  // 写入失败时池快照不变，当前结果保留，按钮可重试。
  await act(async () => remove.click())
  expect(state.removeFromPool).not.toHaveBeenCalled()
  await clickCard('确认移出')
  expect(remove.disabled).toBe(false)
  expect(host.querySelector('output')?.textContent).toContain('000001.SZ')

  let finish!: () => void
  state.removeFromPool.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
  await act(async () => remove.click())
  expect(state.removeFromPool).toHaveBeenCalledTimes(1)
  await clickCard('确认移出')
  expect(remove.disabled).toBe(true)
  await act(async () => remove.click())
  expect(state.removeFromPool.mock.calls.map(([id]) => id)).toEqual(['daily', 'daily'])
  state.pool = ['minute']
  await act(async () => finish())
  await render()
  expect(settingsRemoveButton('日线策略')).toBeNull()
  expect(host.querySelector('[role="dialog"] header')?.textContent).toContain('日线策略')
  expect(host.querySelector('output')).toBeNull()
  expect(host.textContent).toContain('分钟策略')
  expect(host.textContent).toContain('点击策略卡片查看策略结果')
  await clickCard('保存设置')
  expect(api.strategySaveConfig).toHaveBeenCalledWith('daily', expect.objectContaining({ name: '日线策略' }))
  expect(api.screenerRunPreset).not.toHaveBeenCalled()
  expect(host.querySelector('[role="dialog"]')).toBeNull()
})

it('removes the configured strategy while another result is open and preserves settings opened during the request', async () => {
  let finishScan!: (value: Awaited<ReturnType<typeof api.screenerRunPreset>>) => void
  vi.mocked(api.screenerRunPreset).mockImplementationOnce(() => new Promise(resolve => { finishScan = resolve }))
  let finishRemoval!: () => void
  state.removeFromPool.mockImplementationOnce(() => new Promise(resolve => { finishRemoval = resolve }))
  await render()
  await clickCard('分钟策略')
  await clickCard('日线策略')
  await openStrategySettings('分钟策略')
  await act(async () => settingsRemoveButton('分钟策略')!.click())
  await clickCard('确认移出')
  expect(state.removeFromPool.mock.calls.map(([id]) => id)).toEqual(['minute'])
  await act(async () => host.querySelector<HTMLButtonElement>('[role="dialog"] header button[aria-label="关闭"]')!.click())
  await openStrategySettings('日线策略')
  expect(settingsRemoveButton('日线策略')?.disabled).toBe(false)
  state.pool = ['daily']
  await act(async () => finishRemoval())
  await render()
  await act(async () => finishScan({ strategy: 'minute', as_of: day, total: 1, elapsed_ms: 1, rows: [{ symbol: 'OLD' }] }))
  await tick()
  expect(settingsRemoveButton('日线策略')?.disabled).toBe(false)
  expect(host.querySelector('output')?.textContent).toContain('000001.SZ')
  expect(host.textContent).not.toContain('OLD')
})

it('dismisses an unsubmitted confirmation when selection changes from elsewhere', async () => {
  await render()
  await openStrategySettings('日线策略')
  await act(async () => settingsRemoveButton('日线策略')!.click())
  expect(host.textContent).toContain('确认移出')
  state.pool = ['minute']
  await render()
  expect(host.textContent).not.toContain('确认移出')
  state.pool = ['minute', 'daily']
  await render()
  expect(host.textContent).not.toContain('确认移出')
  expect(settingsRemoveButton('日线策略')).toBeTruthy()
  expect(state.removeFromPool).not.toHaveBeenCalled()
})

const candleSymbol = '000001.SZ'
const sealed: KlineRow = { date: day, open: 10, high: 11, low: 9.9, close: 11, volume: 10, signal_limit_up: true }
function displayedCandles(): KlineRow[] {
  return JSON.parse(host.querySelector('output')?.dataset.candles ?? '{}')[candleSymbol] ?? []
}

async function selectHistoricalDay() {
  await clickCard(day)
  const button = [...document.body.querySelectorAll('button')].find(el => el.textContent === '4' && !el.disabled)!
  await act(async () => button.click())
  await tick()
}

function dateArrow(label: '上一个交易日' | '下一个交易日') {
  return host.querySelector<HTMLButtonElement>(`button[aria-label="${label}"]`)!
}

function latestTradingDayButton() {
  return host.querySelector<HTMLButtonElement>('button[aria-label="回到最新交易日"]')!
}

async function groupedPool() {
  state.groups = [{ id: 'a', name: '甲组' }, { id: 'b', name: '乙组' }]
  state.groupById = { minute: 'a', daily: 'a', second: 'b', other: 'b' }
  state.pool = ['minute', 'daily', 'second', 'other', 'loose']
  storage.screenerPoolGroupTab.set('a')
  const library = await api.screenerStrategies()
  const [minute, daily] = library.presets
  vi.mocked(api.screenerStrategies).mockResolvedValue({ ...library, presets: [
    minute, daily, { ...daily, id: 'second', name: '另一日线' },
    { ...minute, id: 'other', name: '另一分钟' }, { ...daily, id: 'loose', name: '独立策略' },
  ] })
  vi.mocked(api.screenerCachedSummary).mockImplementation(async (_, date) => ({
    as_of: date!, results: {}, today_ever_counts: {}, updated_at: null,
  }))
  vi.mocked(api.screenerRunAll).mockImplementation(async (date = day, ids = []) => ({
    as_of: date, results: Object.fromEntries(ids.map(id => [id, { as_of: date, total: 1 }])),
  }))
}

async function chooseGroup(name: string) {
  const tab = [...host.querySelectorAll<HTMLButtonElement>('[role="tab"]')].find(t => t.textContent?.startsWith(name))
  await act(async () => tab!.click())
  await tick()
  await tick()
}

it('scans only the selected group on entry and date changes, including minute and ungrouped strategies', async () => {
  await groupedPool()
  state.prefs.screener_auto_run = true
  const batch = vi.mocked(api.screenerRunAll)
  const submitted = () => batch.mock.calls.flatMap(([, ids]) => ids!).sort()
  await render()
  await tick()
  expect(submitted()).toEqual(['daily', 'minute'])
  batch.mockClear()
  await chooseGroup('乙组')
  expect(submitted()).toEqual(['other', 'second'])
  batch.mockClear()
  await selectHistoricalDay()
  await tick()
  expect(submitted()).toEqual(['other', 'second'])
  expect(batch).toHaveBeenCalledWith('2026-11-04', ['other'], 'stock', '1m', true)
  expect(batch).toHaveBeenCalledWith('2026-11-04', ['second'], 'stock', '1d', true)
  expect(api.screenerCachedSummary).toHaveBeenLastCalledWith(undefined, '2026-11-04', 'second,other')
  batch.mockClear()
  await chooseGroup('未分组')
  expect(submitted()).toEqual(['loose'])
  batch.mockClear()
  await chooseGroup('乙组')
  expect(submitted()).not.toContain('other')
  await chooseGroup('全部')
  batch.mockClear()
  await act(async () => dateArrow('下一个交易日').click())
  await tick()
  await tick()
  expect(submitted()).toEqual([...state.pool].sort())
})

it('shows an empty group at zero only when checked in the library and hides it on uncheck', async () => {
  state.groups = [{ id: 'zero', name: '观察组' }, { id: 'other', name: '备用组' }]
  state.pool = []
  vi.mocked(api.strategyList).mockResolvedValue({ strategies: [] })
  await render()
  const tabs = () => host.querySelector('[aria-label="策略分组"]')?.textContent
  expect(tabs()).not.toContain('观察组')
  const library = [...host.querySelectorAll('button')].find(b => b.textContent?.startsWith('策略库'))!
  await act(async () => library.click())
  const checkbox = document.querySelector<HTMLInputElement>('[aria-label="在策略页显示空分组：观察组"]')!
  expect(checkbox.disabled).toBe(false)
  await act(async () => checkbox.click())
  expect(tabs()).toContain('观察组0')
  expect(tabs()).not.toContain('备用组')
  expect(storage.screenerVisibleEmptyGroups.get([])).toEqual(['zero'])
  await act(async () => checkbox.click())
  expect(tabs()).not.toContain('观察组')
  expect(storage.screenerVisibleEmptyGroups.get([])).toEqual([])
  expect(api.screenerRunAll).not.toHaveBeenCalled()
})

it('keeps a saved zero-count group active through date changes without querying or scanning other groups', async () => {
  await groupedPool()
  state.groups.push({ id: 'zero', name: '观察组' })
  state.prefs.screener_auto_run = true
  storage.screenerVisibleEmptyGroups.set(['zero'])
  storage.screenerPoolGroupTab.set('zero')
  await render()
  await selectHistoricalDay()
  await tick()
  expect(host.querySelector('[role="tab"][aria-selected="true"]')?.textContent).toBe('观察组0')
  expect(host.textContent).toContain('本组暂无已选策略')
  expect(api.screenerRunAll).not.toHaveBeenCalled()
  expect(api.screenerRunPreset).not.toHaveBeenCalled()
  expect(api.screenerCachedSummary).not.toHaveBeenCalled()
  expect(api.screenerCached).not.toHaveBeenCalled()
  await chooseGroup('甲组')
  expect(api.screenerRunAll).toHaveBeenCalledWith('2026-11-04', ['daily'], 'stock', '1d', true)
})

it('keeps an empty timeframe in the selected group instead of running the whole pool', async () => {
  await groupedPool()
  storage.screenerPoolGroupTab.set('none')
  state.prefs.screener_auto_run = true
  await render()
  await tick()
  vi.mocked(api.screenerRunAll).mockClear()
  await clickCard('分钟')
  await selectHistoricalDay()
  await tick()
  expect(host.textContent).toContain('当前周期下没有策略')
  expect(api.screenerRunAll).not.toHaveBeenCalled()
  expect(api.screenerCachedSummary).not.toHaveBeenCalledWith(undefined, '2026-11-04', undefined)
  await clickCard('日线')
  expect(api.screenerRunAll).toHaveBeenCalledWith('2026-11-04', ['loose'], 'stock', '1d', true)
})

it('uses a cached group member without computing missing strategies from other groups', async () => {
  await groupedPool()
  state.prefs.screener_auto_run = true
  vi.mocked(api.screenerCachedSummary).mockResolvedValue({
    as_of: day, results: { daily: { as_of: day, total: 1 } }, today_ever_counts: {}, updated_at: null,
  })
  await render()
  await tick()
  await clickCard('日线策略')
  expect(api.screenerRunAll).toHaveBeenCalledTimes(1)
  expect(api.screenerRunAll).toHaveBeenCalledWith(day, ['minute'], 'stock', '1m', true)
  expect(api.screenerCachedResult).toHaveBeenCalledWith('daily', undefined, false, day, 'minute,daily')
  expect(api.screenerRunPreset).not.toHaveBeenCalled()
})

it('does not carry a pending batch into another group on a new date', async () => {
  await groupedPool()
  state.prefs.screener_auto_run = true
  const batch = vi.mocked(api.screenerRunAll)
  batch.mockImplementationOnce(async (date, ids) => ({
    as_of: date!, results: {}, pending: ids, task_id: 'previous-task',
  }))
  await render()
  await tick()
  await chooseGroup('乙组')
  batch.mockClear()
  await selectHistoricalDay()
  await tick()
  expect(batch.mock.calls.flatMap(([, ids]) => ids!).sort()).toEqual(['other', 'second'])
  expect(api.screenerCachedSummary).not.toHaveBeenCalledWith('previous-task', '2026-11-04', expect.anything())
})

it.each(['minute', 'daily'])('does not reopen a hidden %s card when stepping to another date', async id => {
  await groupedPool()
  vi.mocked(api.screenerRunPreset).mockResolvedValue({
    strategy: id, as_of: day, total: 1, rows: [{ symbol: 'OLD' }], elapsed_ms: 1,
  })
  await render()
  await clickCard(id === 'daily' ? '日线策略' : '分钟策略')
  expect(host.querySelector('output')?.textContent).toContain('OLD')
  await chooseGroup('乙组')
  expect(host.querySelector('output')).toBeNull()
  await selectHistoricalDay()
  expect(api.screenerRunPreset).toHaveBeenCalledTimes(1)
  expect(api.screenerRunAll).not.toHaveBeenCalled()
})

it('limits cached results, totals and failures to the current group', async () => {
  await groupedPool()
  state.prefs.screener_auto_run = true
  vi.mocked(api.screenerRunAll).mockImplementation(async (date, ids) => ({
    as_of: date!, results: {}, errors: ids?.includes('daily') ? { daily: '甲组出错' } : undefined,
  }))
  vi.mocked(api.screenerCached).mockResolvedValue({
    as_of: day, updated_at: null, today_ever_rows: null, today_ever_matched: null,
    results: { daily: { total: 1, as_of: day, rows: [{ symbol: 'AAA' }] },
      second: { total: 1, as_of: day, rows: [{ symbol: 'BBB' }] } },
  })
  await render()
  await tick()
  expect(host.textContent).toContain('甲组出错')
  await act(async () => host.querySelector<HTMLButtonElement>('button[title*="策略个股"]')!.click())
  await tick()
  expect(host.querySelector('output')?.textContent).toContain('AAA')
  expect(host.querySelector('output')?.textContent).not.toContain('BBB')
  await chooseGroup('乙组')
  expect(api.screenerCached).toHaveBeenLastCalledWith(undefined, false, day, 'second,other')
  expect(host.querySelector('output')?.textContent).toContain('BBB')
  expect(host.querySelector('output')?.textContent).not.toContain('AAA')
  expect(host.textContent).not.toContain('甲组出错')
  expect(host.textContent).toContain('2 策略')
})

it('steps through available trading days and updates the open strategy without opening the calendar', async () => {
  const first = '2026-09-30'
  const middle = '2026-10-08'
  const last = '2026-10-12'
  vi.mocked(api.screenerTradingDates).mockResolvedValue({
    available_dates: [first, middle, last],
    holiday_dates: ['2026-10-01', '2026-10-02', '2026-10-05', '2026-10-06', '2026-10-07'],
  })
  vi.mocked(api.screenerRunPreset).mockImplementation(async (id, _pool, date) => ({
    strategy: id, as_of: date!, total: 1, elapsed_ms: 0, rows: [{ symbol: date!, score: 1 }],
  }))
  await render()
  await clickCard('分钟策略')
  const previous = dateArrow('上一个交易日')
  const next = dateArrow('下一个交易日')
  const picker = host.querySelector<HTMLButtonElement>('[aria-label="策略日期"] button[aria-expanded]')!
  expect(picker.textContent).toBe(last)
  expect(next.disabled).toBe(true)
  // 10 月 9 日本地缺行情，10、11 日是周末。再往前跨过国庆休市。
  for (const [button, target] of [[previous, middle], [previous, first], [previous, first], [next, middle], [next, last]] as const) {
    await act(async () => button.click())
    await tick()
    expect(picker.textContent).toBe(target)
    expect(picker.getAttribute('aria-expanded')).toBe('false')
    expect(host.querySelector('output')?.textContent).toContain(target)
    expect(previous.disabled).toBe(target === first)
    expect(next.disabled).toBe(target === last)
  }
  expect(vi.mocked(api.screenerRunPreset).mock.calls.map(call => call[2])).toEqual([last, middle, first, middle, last])
  expect(api.screenerTradingDates).toHaveBeenCalledTimes(1)
})

it('returns the open strategy directly to the newest available session after its calendar updates', async () => {
  const first = '2026-11-02'
  const previousLatest = '2026-11-04'
  vi.setSystemTime(new Date('2026-11-08T10:00:00+08:00')) // 周日
  vi.mocked(api.screenerTradingDates).mockResolvedValue({ available_dates: [first, previousLatest], holiday_dates: [] })
  vi.mocked(api.screenerRunPreset).mockImplementation(async (id, _pool, date) => ({
    strategy: id, as_of: date!, total: 1, elapsed_ms: 0, rows: [{ symbol: date!, score: 1 }],
  }))
  await render()
  expect(latestTradingDayButton().disabled).toBe(true)
  await clickCard('分钟策略')
  await act(async () => dateArrow('上一个交易日').click())
  await tick()

  await act(async () => {
    client.setQueryData(QK.screenerTradingDates('stock'), { available_dates: [first, previousLatest, day], holiday_dates: [] })
  })
  await tick()
  expect(host.querySelector('output')?.textContent).toContain(first)
  const latest = latestTradingDayButton()
  expect(latest.disabled).toBe(false)
  expect(latest.textContent).toBe('')
  expect(latest.querySelector('svg[aria-hidden="true"]')).not.toBeNull()
  expect(latest.title).toBe(`回到最新交易日（${day}）`)
  await act(async () => latest.click())
  await tick()
  expect(host.querySelector('time')?.textContent).toBe(day)
  expect(host.querySelector('output')?.textContent).toContain(day)
  expect(latestTradingDayButton().disabled).toBe(true)
  expect(vi.mocked(api.screenerRunPreset).mock.calls.map(call => call[2])).toEqual([previousLatest, first, day])
})

it('disables weekends, weekday holidays and data gaps across month boundaries without changing the strategy date', async () => {
  await render()
  await clickCard(day)
  const button = (date: string) => document.body.querySelector<HTMLButtonElement>(`button[aria-label^="${date}"]`)!
  expect(button('2026-10-31').disabled).toBe(true)
  expect(button('2026-11-01').title).toBe('休市')
  expect(button('2026-11-05').title).toBe('无本地股票行情')
  expect(button('2026-11-05').disabled).toBe(true)
  expect(button('2026-11-09').title).toBe('未来日期')
  expect(button('2026-11-04').disabled).toBe(false)
  await act(async () => document.body.querySelector<HTMLButtonElement>('[aria-label="上个月"]')!.click())
  expect(button('2026-10-01').title).toBe('休市')
  expect(button('2026-10-01').disabled).toBe(true)
  await act(async () => button('2026-10-01').click())
  expect(host.textContent).toContain(day)
  expect(api.screenerRunPreset).not.toHaveBeenCalled()
  expect(api.screenerCachedSummary).toHaveBeenCalledTimes(1)
})

it('uses the available sessions for each asset and retries a failed calendar without running a strategy', async () => {
  vi.mocked(api.screenerTradingDates).mockResolvedValueOnce({ available_dates: ['2026-11-04', day], holiday_dates: [] })
    .mockRejectedValueOnce(new Error('offline'))
    .mockResolvedValueOnce({ available_dates: ['2026-11-03'], holiday_dates: [] })
  await render()
  await clickCard('ETF')
  expect(host.textContent).toContain('交易日读取失败')
  await clickCard('交易日读取失败，重试')
  expect(host.textContent).toContain('2026-11-03')
  expect(api.screenerTradingDates).toHaveBeenLastCalledWith('etf')
  expect(latestTradingDayButton().disabled).toBe(true)
  expect(dateArrow('上一个交易日').disabled).toBe(true)
  expect(dateArrow('下一个交易日').disabled).toBe(true)
  await clickCard('2026-11-03')
  expect(document.body.querySelector<HTMLButtonElement>(`[aria-label="${day}，无本地 ETF 行情"]`)?.disabled).toBe(true)
  expect(api.screenerRunPreset).not.toHaveBeenCalled()
  expect(api.screenerRunAll).not.toHaveBeenCalled()
})

it('shows an empty calendar and sends no calculation when there are no available sessions', async () => {
  state.prefs.screener_auto_run = true
  vi.mocked(api.screenerTradingDates).mockResolvedValue({ available_dates: [], holiday_dates: [] })
  await render()
  expect(latestTradingDayButton().disabled).toBe(true)
  expect(dateArrow('上一个交易日').disabled).toBe(true)
  expect(dateArrow('下一个交易日').disabled).toBe(true)
  await clickCard('暂无可选交易日')
  const days = document.body.querySelectorAll<HTMLButtonElement>('button[aria-label^="2026-"]')
  expect(days).toHaveLength(42)
  expect([...days].every(button => button.disabled)).toBe(true)
  expect(api.screenerCachedSummary).not.toHaveBeenCalled()
  expect(api.screenerRunAll).not.toHaveBeenCalled()
})

it('keeps a late stock result out of an ETF card on the same trading day', async () => {
  const library = await api.screenerStrategies()
  vi.mocked(api.screenerStrategies).mockResolvedValue({
    ...library, presets: library.presets.map(s => ({ ...s, asset_types: ['stock', 'etf'] })),
  })
  vi.mocked(api.screenerCachedSummary).mockResolvedValue({
    as_of: day, results: {}, today_ever_counts: {}, updated_at: null,
  })
  let finish!: (value: Awaited<ReturnType<typeof api.screenerRunPreset>>) => void
  vi.mocked(api.screenerRunPreset).mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
  await render()
  await clickCard('日线策略')
  await clickCard('ETF')
  await act(async () => finish({ strategy: 'daily', as_of: day, total: 876, elapsed_ms: 0, rows: [] }))
  await tick()
  expect(host.textContent).toContain(day)
  expect(host.textContent).toContain('日线策略')
  expect(host.textContent).not.toContain('876')
})

it('keeps a previous trading day out of the historical view while and after its candles load', async () => {
  state.showCandle = true
  const earlier = '2026-11-04'
  const historical = { ...sealed, date: earlier, close: 10.1, signal_limit_up: false }
  let release!: () => void
  const pending = new Promise<void>(resolve => { release = resolve })
  vi.mocked(api.klineDailyBatch).mockImplementation(async (_symbols, _days, _events, window) => {
    if (window?.asOf === earlier) await pending
    // 旧服务忽略 as_of 时，也不能把随后交易日的颜色带进当前结果。
    return { data: { [candleSymbol]: window?.asOf === earlier ? [historical, sealed] : [sealed] } }
  })
  vi.mocked(api.screenerRunPreset).mockResolvedValue({
    as_of: earlier, strategy: 'daily', total: 1, elapsed_ms: 0,
    rows: [{ symbol: candleSymbol, score: 1, ...sealed, candle_events: sealed }],
  })
  await render()
  await clickCard('日线策略')
  await tick()
  expect(displayedCandles()).toEqual([sealed])

  await selectHistoricalDay()
  await clickCard('日线策略')
  await tick()
  expect(host.querySelector('output')?.textContent).toContain(candleSymbol)
  expect(displayedCandles()).toEqual([])
  expect(api.klineDailyBatch).toHaveBeenLastCalledWith([candleSymbol], 2, true, { asOf: earlier })
  await act(async () => release())
  await tick()
  expect(displayedCandles()).toEqual([historical])
})

it('keeps the selected historical date when an earlier batch run returns late', async () => {
  state.pool = ['daily']
  state.prefs.screener_auto_run = true
  vi.mocked(api.screenerCachedSummary).mockResolvedValue({
    as_of: null, results: {}, today_ever_counts: {}, updated_at: null,
  })
  let release!: () => void
  const pending = new Promise<void>(resolve => { release = resolve })
  vi.mocked(api.screenerRunAll).mockImplementation(async date => {
    if (date === day) await pending
    return { as_of: date!, results: { daily: { as_of: date!, total: 1 } } }
  })
  await render()
  await tick()
  expect(api.screenerRunAll).toHaveBeenCalledWith(day, ['daily'], 'stock', '1d', true)
  await selectHistoricalDay()
  await act(async () => release())
  await tick()
  expect(host.textContent).toContain('2026-11-04')
  expect(api.screenerRunAll).toHaveBeenLastCalledWith('2026-11-04', ['daily'], 'stock', '1d', true)
})

it.each([false, true])('shows each failed strategy and reason once across progress updates (initial failure: %s)', async (earlyFailure) => {
  state.pool = ['daily', 'slow', 'slower']
  state.prefs.screener_auto_run = true
  const library = await api.screenerStrategies()
  const [, daily] = library.presets
  vi.mocked(api.screenerStrategies).mockResolvedValue({ ...library, presets: [
    daily, { ...daily, id: 'slow', name: '慢策略' }, { ...daily, id: 'slower', name: '较慢策略' },
  ] })
  const taskId = 'batch-task'
  const errors = { daily: '成交量字段类型不一致' }
  const initialTask = {
    id: taskId, pending: earlyFailure ? ['slow', 'slower'] : state.pool,
    errors: earlyFailure ? errors : {}, error: null, complete: false,
  }
  const summary = { as_of: day, results: {}, today_ever_counts: {}, updated_at: null }
  vi.mocked(api.screenerCachedSummary).mockImplementation(async (id, date) => ({
    ...summary, as_of: date ?? day, task: id === taskId ? initialTask : undefined,
  }))
  vi.mocked(api.screenerRunAll).mockImplementation(async date => date === day
    ? { as_of: day, results: {}, task_id: taskId, pending: initialTask.pending, errors: initialTask.errors }
    : { as_of: date ?? null, results: {}, task_id: 'new-task', errors: {}, complete: true })

  await render()
  await tick()
  expect(api.screenerCachedSummary).toHaveBeenCalledWith(taskId, day, undefined)
  expect(host.querySelectorAll('[role="alert"]')).toHaveLength(earlyFailure ? 1 : 0)

  for (const pending of [['slower'], []]) {
    await act(async () => {
      client.setQueryData(QK.screenerSummaryForDate(day, taskId), {
        ...summary, task: { ...initialTask, pending, errors, complete: pending.length === 0 },
      })
    })
    await tick()
    const alert = host.querySelector('[role="alert"]')
    expect(alert?.textContent).toContain(day)
    expect(alert?.textContent).toContain('日线策略')
    expect(alert?.textContent?.match(/成交量字段类型不一致/g)).toHaveLength(1)
    expect(toast).not.toHaveBeenCalled()
  }

  await selectHistoricalDay()
  await tick()
  expect(host.textContent).not.toContain(errors.daily)
})

it.each(['1d', '1m'] as const)('preserves progress and retries across batches with %s first', async first => {
  state.prefs.screener_auto_run = true
  const summary = { as_of: day, results: {}, today_ever_counts: {}, updated_at: null }
  // Daily runs start first when the summary is already available.
  if (first === '1d') client.setQueryData(QK.screenerSummaryForDate(day), summary)
  const id = first === '1d' ? 'daily' : 'minute'
  const other = first === '1d' ? 'minute' : 'daily'
  const errors = { daily: '历史不足', minute: '缺少开盘价' }
  vi.mocked(api.screenerCachedSummary).mockImplementation(async task => ({
    ...summary, task: task ? { id: task, pending: [id], errors: {}, error: null, complete: false } : undefined,
  }))
  vi.mocked(api.screenerRunAll).mockImplementation(async (_date, _ids, _asset, tf) => tf === first
    ? { as_of: day, results: {}, pending: [id], task_id: 'first-task' }
    : { as_of: day, results: {}, errors: { [other]: errors[other] }, complete: true })
  await render()
  await tick()
  expect(vi.mocked(api.screenerRunAll).mock.calls.map(args => args[3])).toEqual([first])
  await act(async () => {
    client.setQueryData(QK.screenerSummaryForDate(day, 'first-task'), {
      ...summary, task: { id: 'first-task', pending: [], errors: { [id]: errors[id] }, error: null, complete: true },
    })
  })
  await tick()
  await tick()
  expect(api.screenerRunAll).toHaveBeenCalledTimes(2)
  expect(host.querySelector('[role="alert"]')?.textContent).toContain('历史不足')
  expect(host.querySelector('[role="alert"]')?.textContent).toContain('缺少开盘价')
  expect(toast).not.toHaveBeenCalled()
  vi.mocked(api.screenerRunPreset).mockResolvedValueOnce({
    as_of: day, strategy: 'minute', total: 0, elapsed_ms: 1, rows: [],
  })
  await act(async () => host.querySelector<HTMLButtonElement>('[aria-label="重试分钟策略"]')!.click())
  await tick()
  expect(host.textContent).not.toContain('缺少开盘价')
  expect(host.querySelector('[role="alert"]')?.textContent).toContain('历史不足')
  vi.mocked(api.screenerRunPreset).mockResolvedValueOnce({
    as_of: day, strategy: 'daily', total: 0, elapsed_ms: 1, rows: [],
  })
  await clickCard('日线策略')
  expect(host.querySelector('[role="alert"]')).toBeNull()
  expect(api.screenerRunPreset).toHaveBeenCalledTimes(2)
})

it('keeps a picked date across data updates and recalculates a daily detail evicted after its summary was read', async () => {
  const earlier = '2026-11-04'
  vi.mocked(api.screenerCachedSummary).mockImplementation(async (_task, date) => ({
    as_of: date!, results: { daily: { as_of: date!, total: 1 } }, today_ever_counts: {}, updated_at: null,
  }))
  vi.mocked(api.screenerCachedResult).mockResolvedValue({
    result: null, today_ever_rows: null, strategy_ids_by_symbol: {}, updated_at: null,
  })
  vi.mocked(api.screenerRunPreset).mockResolvedValue({
    as_of: earlier, strategy: 'daily', total: 1, elapsed_ms: 1, rows: [{ symbol: candleSymbol, close: 8.8 }],
  })
  await render()
  await selectHistoricalDay()
  await clickCard('日线策略')
  expect(host.querySelector('output')?.textContent).toContain(candleSymbol + ' 8.8')
  vi.setSystemTime(new Date('2026-11-09T10:00:00+08:00'))
  vi.mocked(api.screenerTradingDates).mockResolvedValue({ available_dates: [earlier, day, '2026-11-09'], holiday_dates: [] })
  await act(async () => { await client.invalidateQueries({ queryKey: QK.screenerTradingDates('stock') }) })
  await tick()
  expect(host.querySelector('time')?.textContent).toBe(earlier)
  expect(api.screenerRunPreset).toHaveBeenCalledTimes(1)
})

it('uses the selected historical session for minute candidates and rejects a different result day', async () => {
  const earlier = '2026-11-04'
  vi.mocked(api.screenerRunPreset).mockResolvedValueOnce({
    as_of: day, strategy: 'minute', total: 1, elapsed_ms: 0, rows: [{ symbol: 'WRONG' }],
  }).mockResolvedValueOnce({
    as_of: earlier, strategy: 'minute', total: 1, elapsed_ms: 0, rows: [{ symbol: candleSymbol, close: 9.1 }],
  })
  await render()
  await selectHistoricalDay()
  await clickCard('分钟策略')
  expect(api.screenerRunPreset).toHaveBeenLastCalledWith('minute', undefined, earlier, undefined, 'stock', '1m', true)
  expect(host.textContent).not.toContain('WRONG')
  expect(host.textContent).toContain(`所选日期为 ${earlier}`)
  await clickCard('分钟策略')
  expect(host.querySelector('output')?.textContent).toContain(candleSymbol + ' 9.1')
})

it('updates a minute strategy from sealed to broken with daily OHLCV, without reloading history or rerunning the strategy', async () => {
  state.showCandle = true
  vi.stubGlobal('EventSource', MockQuoteSource)
  const minuteDate = day
  const initial = { ...sealed, date: minuteDate }
  let latest = initial
  vi.mocked(api.klineDailyBatch).mockImplementation(async (_symbols, _days, _events, window) =>
    ({ data: { [candleSymbol]: [window?.latestOnly ? latest : initial] } }))
  vi.mocked(api.screenerRunPreset).mockResolvedValue({
    as_of: minuteDate, strategy: 'minute', total: 1, elapsed_ms: 0,
    rows: [{ symbol: candleSymbol, score: 1, open: 10.98, high: 11, low: 10.97, close: 11, volume: 2 }],
  })
  await render(true)
  await clickCard('分钟策略')
  await tick()
  expect(displayedCandles().at(-1)).toMatchObject(initial)
  latest = { ...initial, close: 10.7, high: 11, signal_limit_up: false, signal_broken_limit_up: true, volume: 45 }
  await act(async () => MockQuoteSource.current.emit('quotes_updated', 'opened'))
  await tick()
  expect(displayedCandles().at(-1)).toMatchObject(latest)
  expect(api.klineDailyBatch).toHaveBeenLastCalledWith([candleSymbol], 1, true, { asOf: minuteDate, latestOnly: true })
  expect(vi.mocked(api.klineDailyBatch).mock.calls.filter(call => !call[3]?.latestOnly)).toEqual([[[candleSymbol], 2, true, { asOf: minuteDate }]])
  expect(api.screenerRunPreset).toHaveBeenCalledTimes(1)
})

it('clears a failed minute run when opening a counted daily card, without recalculating the cached strategy', async () => {
  await render()
  await clickCard('分钟策略')
  expect(host.textContent).toContain(errorMessage)

  await clickCard('日线策略')

  expect(api.screenerCachedResult).toHaveBeenCalledWith('daily', undefined, false, day, undefined)
  expect(host.textContent).toContain('000001.SZ')
  expect(host.textContent).not.toContain(errorMessage)
  expect(api.screenerRunPreset).toHaveBeenCalledTimes(1)
  expect(api.screenerRunAll).not.toHaveBeenCalled()
  expect(fetch).not.toHaveBeenCalled()
})

it('still displays a genuine error from the currently selected strategy', async () => {
  await render()
  await clickCard('分钟策略')
  expect(host.textContent).toContain(errorMessage)
  expect(api.screenerRunPreset).toHaveBeenCalledWith('minute', undefined, day, undefined, 'stock', '1m', true)
})

it('does not attach a late failure from the previous card to the cached strategy now being viewed', async () => {
  let rejectRun!: (error: Error) => void
  vi.mocked(api.screenerRunPreset).mockImplementationOnce(() => new Promise((_resolve, reject) => { rejectRun = reject }))
  await render()
  await clickCard('分钟策略')
  await clickCard('日线策略')

  await act(async () => rejectRun(new Error(errorMessage)))
  await tick()

  expect(host.textContent).toContain('000001.SZ')
  expect(host.textContent).not.toContain(errorMessage)
  expect(api.screenerRunPreset).toHaveBeenCalledTimes(1)
})

it.each(['single', 'all'] as const)('refreshes %s strategy prices on ordinary quote events', async (view) => {
  vi.stubGlobal('EventSource', MockQuoteSource)
  const row = { symbol: '000001.SZ', close: 10, change_pct: 0.01, score: 1 }
  const daily = { as_of: day, strategy: 'daily', total: 1, elapsed_ms: 0 }
  const result = () => ({ ...daily, rows: [{ ...row }] })
  vi.mocked(api.screenerCachedResult).mockImplementation(async () => ({
    result: result(), strategy_ids_by_symbol: {}, today_ever_rows: null, updated_at: null,
  }))
  vi.mocked(api.screenerCached).mockImplementation(async () => ({
    as_of: day, results: { daily: result() }, today_ever_matched: null, today_ever_rows: null, updated_at: null,
  }))

  await render(false)
  if (view === 'single') {
    await clickCard('日线策略')
  } else {
    const allButton = host.querySelector<HTMLButtonElement>('button[title="显示全部策略个股"]')!
    await act(async () => allButton.click())
    await tick()
  }
  expect(host.querySelector('output')?.textContent).toBe('000001.SZ 10 0.01')
  vi.mocked(api.screenerCachedSummary).mockClear()

  row.close = 11
  row.change_pct = 0.02
  await act(async () => MockQuoteSource.current.emit('quotes_updated', 'disabled'))
  await tick()
  expect(host.querySelector('output')?.textContent).toBe('000001.SZ 10 0.01')

  await render(true)
  await act(async () => MockQuoteSource.current.emit('quotes_updated', 'next'))
  await tick()
  expect(host.querySelector('output')?.textContent).toBe('000001.SZ 11 0.02')
  expect(api.screenerCachedSummary).not.toHaveBeenCalled()
  expect(api.screenerRunPreset).not.toHaveBeenCalled()
  expect(api.screenerRunAll).not.toHaveBeenCalled()

  row.close = 12
  await act(async () => {
    MockQuoteSource.current.emit('quotes_updated', 'second')
    MockQuoteSource.current.emit('strategy_results_updated', 'monitor')
  })
  await tick()
  expect(host.querySelector('output')?.textContent).toBe('000001.SZ 11 0.02')
  await act(async () => { await vi.advanceTimersByTimeAsync(6_000) })
  expect(host.querySelector('output')?.textContent).toBe('000001.SZ 12 0.02')
  expect(api.screenerCachedSummary).toHaveBeenCalledTimes(1)
})

it('loads referenced ext_columns automatically and filters strategy rows via condition filter', async () => {
  vi.mocked(api.extDataSchemaAll).mockResolvedValue({
    items: [{
      id: 'ext_tdxrq', label: '通达信人气', mode: 'timeseries', market_level: false, granularity: 'daily',
      columns: [
        { name: 'symbol', type: 'VARCHAR', label: '代码' },
        { name: 'rank', type: 'BIGINT', label: '人气排名' },
      ],
    }],
  })
  vi.mocked(api.screenerCachedSummary).mockResolvedValue({
    as_of: day, results: { daily: { as_of: day, total: 3 } }, today_ever_counts: {}, minute_pending: [],
  } as any)
  vi.mocked(api.screenerCachedResult).mockImplementation(async (_sid, extCols) => {
    const withExt = extCols?.includes('ext_tdxrq.rank')
    return {
      result: {
        as_of: day, strategy: 'daily', total: 3, elapsed_ms: 1,
        rows: [
          { symbol: '300750.SZ', score: 3, ...(withExt ? { ext_tdxrq__rank: 28 } : {}) },
          { symbol: '000001.SZ', score: 2, ...(withExt ? { ext_tdxrq__rank: 260 } : {}) },
          { symbol: '600000.SH', score: 1, ...(withExt ? { ext_tdxrq__rank: null } : {}) },
        ],
      },
      strategy_ids_by_symbol: {}, today_ever_rows: null, updated_at: null,
    } as any
  })

  await render()
  await clickCard('日线策略')
  expect(host.querySelector('output')?.textContent).toContain('300750.SZ')
  expect(host.querySelector('output')?.textContent).toContain('000001.SZ')
  expect(host.querySelector('output')?.textContent).toContain('600000.SH')

  // 打开条件过滤面板 → 添加条件 (默认选通达信人气 · 人气排名 < ) → 输入 100
  const filterBtn = [...host.querySelectorAll('button')].find(el => el.textContent?.includes('条件过滤'))!
  await act(async () => filterBtn.click())
  await tick()

  const addBtn = [...host.querySelectorAll('button')].find(el => el.textContent?.includes('添加条件'))!
  await act(async () => addBtn.click())
  await tick()

  expect(api.screenerCachedResult).toHaveBeenLastCalledWith('daily', 'ext_tdxrq.rank', false, day, undefined)

  const input = host.querySelector<HTMLInputElement>('input[aria-label="条件 1 比较值"]')!
  await act(async () => {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
    setter.call(input, '100')
    input.dispatchEvent(new Event('input', { bubbles: true }))
  })
  await tick()

  // 仅保留人气排名 < 100 的 300750.SZ (260 与 null 均被排除)
  expect(host.querySelector('output')?.textContent).toBe('300750.SZ  ')
})
