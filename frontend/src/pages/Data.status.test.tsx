// @vitest-environment jsdom
// 回归: busy 降级期间 storage 为 null 时数据页整页崩溃
// (用户反馈桌面客户端 "Unexpected Application Error! Cannot read properties of
//  null (reading 'total_size_mb')" — 后端 /api/data/status 在预热/同步/修复期间
//  返回 storage=null, 前端 s.storage.xxx 未判空直接抛 TypeError)。
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { Data } from './Data'
import { DailyDataHealthNotice } from '@/components/data/DailyDataHealthNotice'
import type { DataStatus } from '@/lib/api'

vi.mock('@/lib/api', () => ({ api: {
  dataStatus: vi.fn(),
  dataIntegrity: vi.fn(async () => ({ report: null })),
  extendEtfHistory: vi.fn(),
  etfSyncStatus: vi.fn(), saveEtfSync: vi.fn(), runEtfSync: vi.fn(), importEtfDepth: vi.fn(),
  regimeCoverage: vi.fn(async () => ({ rows: 0, earliest_date: null, latest_date: null })),
  pipelineJobs: vi.fn(async () => ({ active_id: null, jobs: [] })),
  pipelineJob: vi.fn(async () => null),
  extDataList: vi.fn(async () => ({ items: [] })),
  dataSources: vi.fn(async () => []),
  settings: vi.fn(async () => ({ onboarding_completed: true, mode: 'api_key', has_tickflow_key: true })),
  preferences: vi.fn(async () => ({})),
  capabilities: vi.fn(async () => ({ capabilities: {} })),
  capabilityMatrix: vi.fn(async () => ({ capabilities: [] })),
  quoteStatus: vi.fn(async () => ({})),
  quoteInterval: vi.fn(async () => ({ interval: 5 })),
} }))
vi.mock('@/components/StockPreviewDialog', () => ({ StockPreviewDialog: () => null }))
vi.mock('@/components/EndpointTestDialog', () => ({ EndpointTestDialog: () => null }))

let host: HTMLDivElement
let root: Root
let client: QueryClient

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  sessionStorage.clear()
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
  vi.useRealTimers()
})

// busy 降级形态: status 非空但各统计与 storage 均为 null (冷启动缓存未热)
const busyStatus = {
  indicators_ready: false,
  stats_pending: true,
  daily: null,
  enriched: null,
  index_daily: null,
  index_enriched: null,
  etf_daily: null,
  etf_enriched: null,
  minute: null,
  adj_factor: null,
  instruments: null,
  financials: null,
  storage: null,
  next_pipeline_run: null,
  next_instruments_run: null,
  last_pipeline_run: null,
  last_instruments_run: null,
  checked_at: new Date().toISOString(),
} as unknown as DataStatus

async function renderPage() {
  const errors: unknown[] = []
  const spy = vi.spyOn(console, 'error').mockImplementation((...args) => { errors.push(args) })
  await act(async () => root.render(
    <MemoryRouter><QueryClientProvider client={client}><Data /></QueryClientProvider></MemoryRouter>,
  ))
  await act(async () => { await new Promise(r => setTimeout(r, 60)) })
  spy.mockRestore()
  return errors
}

it('从全局日K异常提示进入时直接打开修补窗口', async () => {
  const { api } = await import('@/lib/api')
  vi.mocked(api.dataStatus).mockResolvedValue(busyStatus)
  vi.mocked(api.dataIntegrity).mockResolvedValue({ report: null, blocking_assets: ['etf'] })
  await act(async () => root.render(
    <MemoryRouter initialEntries={['/data']}><QueryClientProvider client={client}>
      <DailyDataHealthNotice /><Data />
    </QueryClientProvider></MemoryRouter>,
  ))
  await act(async () => { await new Promise(r => setTimeout(r, 60)) })
  await act(async () => host.querySelector<HTMLAnchorElement>('[role="alert"] a')!.click())
  expect(host.querySelector('[role="dialog"]')?.textContent).toContain('复检待处理项')
})

it('只有 ETF 分钟时分开显示完整、部分和待核实天数', async () => {
  const { api } = await import('@/lib/api')
  vi.mocked(api.capabilities).mockResolvedValueOnce({
    label: '测试分钟源',
    capabilities: { 'kline.minute.batch': { batch: 50, rpm: 30, subscribe: null } },
  })
  vi.mocked(api.dataStatus).mockResolvedValue({
    ...busyStatus, stats_pending: false,
    etf_minute: {
      earliest_date: '2026-10-12', latest_date: '2026-10-14', trading_days: 3,
      rows: 3072, symbols_covered: 13, full_days: 0, partial_days: 1, unknown_days: 2, checked_days: 1,
    },
  })
  await renderPage()
  expect(host.textContent).toContain('ETF · 有数据的天数')
  expect(host.textContent).toContain('完整 0 日 · 部分 1 日 · 待核实 2 日')
})

it('storage 为 null 时不崩, 存储卡片降级为占位', async () => {
  const { api } = await import('@/lib/api')
  vi.mocked(api.dataStatus).mockResolvedValue(busyStatus)

  const errors = await renderPage()
  // 渲染期 TypeError 会被 React 记为 console.error("The above error occurred ...")
  const crashed = errors.some(e => String(e).includes('total_size_mb'))
  expect(crashed).toBe(false)
  expect(host.textContent).toContain('存储')
  expect(host.textContent).toContain('—')  // 总大小降级占位
  // 各 storage 数值区降级显示, 不出现 NaN/undefined
  expect(host.textContent).not.toContain('undefined')
  // busy 期间统计 null = 未知 (非"无数据"): 同步按钮不进首装引导呼吸态
  expect(host.querySelector('.animate-breath-sync')).toBeNull()
})

it('非 busy 的空库 (stats_pending=false + 统计 null) 判为无数据, 显示首装引导', async () => {
  const { api } = await import('@/lib/api')
  // 后端空表返回 null (而非 rows:0) — 曾被误当"未知"导致真空库引导永不出现
  vi.mocked(api.dataStatus).mockResolvedValue({
    ...busyStatus,
    indicators_ready: true,
    stats_pending: false,
  })

  await renderPage()
  expect(host.querySelector('.animate-breath-sync')).not.toBeNull()
})

it('统计后台刷新时每 2 秒重查, 完成后恢复正常轮询间隔', async () => {
  vi.useFakeTimers()
  const { api } = await import('@/lib/api')
  vi.mocked(api.dataStatus).mockClear().mockResolvedValueOnce({
    ...busyStatus, indicators_ready: true,
  }).mockResolvedValue({
    ...busyStatus, indicators_ready: true, stats_pending: false,
  })
  await act(async () => root.render(
    <MemoryRouter><QueryClientProvider client={client}><Data /></QueryClientProvider></MemoryRouter>,
  ))
  await act(async () => { await vi.advanceTimersByTimeAsync(2_002) })
  expect(api.dataStatus).toHaveBeenCalledTimes(2)
  await act(async () => { await vi.advanceTimersByTimeAsync(5_000) })
  expect(api.dataStatus).toHaveBeenCalledTimes(2)
})

it('空库也能单独获取 ETF 历史，区分时长、起点、全部历史和失败重试', async () => {
  const { api } = await import('@/lib/api')
  vi.mocked(api.dataStatus).mockResolvedValue({ ...busyStatus, stats_pending: false })
  vi.mocked(api.capabilities).mockResolvedValue({
    label: '测试源', capabilities: { 'kline.daily.batch': { batch: 50, rpm: 30, subscribe: null } },
  })
  vi.mocked(api.extendEtfHistory).mockRejectedValue(new Error('同步繁忙'))
  await renderPage()
  const click = async (button: HTMLButtonElement) => {
    expect(button).toBeTruthy()
    await act(async () => button.click())
    await act(async () => { await new Promise(r => setTimeout(r, 25)) })
  }
  await click(host.querySelector('button[aria-label="获取 ETF 日K历史"]')!)
  const byText = (label: string) => [...host.querySelectorAll('button')].find(b => b.textContent === label)!
  expect(host.textContent).toContain('尚无 ETF')
  await click(byText('获取 ETF 日K'))
  expect(api.extendEtfHistory).toHaveBeenLastCalledWith({ unit: 'year', value: 1 })
  expect(host.textContent).toContain('同步繁忙')
  await click(byText('指定起点'))
  await click(byText('获取 ETF 日K'))
  expect(api.extendEtfHistory).toHaveBeenLastCalledWith({ start_date: expect.stringMatching(/^\d{4}-\d{2}-\d{2}$/) })
  await click(byText('全部历史'))
  await click(byText('获取 ETF 日K'))
  expect(api.extendEtfHistory).toHaveBeenLastCalledWith({ full_history: true })

  vi.spyOn(window, 'scrollTo').mockImplementation(() => {})
  vi.mocked(api.extendEtfHistory).mockResolvedValueOnce({ status: 'started', job_id: 'etf-test' })
  vi.mocked(api.pipelineJob).mockResolvedValueOnce({
    id: 'etf-test', stage: 'done', status: 'succeeded', progress: 100, stage_pct: 100,
    started_at: null, finished_at: null, duration_s: 1, log: [], error: null,
    result: { asset_type: 'etf', daily_days: 2160, universe_size: 1200, symbols_covered: 1100, earliest_after: '2016-02-16' },
  })
  vi.mocked(api.dataStatus).mockClear()
  await click(byText('获取 ETF 日K'))
  expect(api.pipelineJob).toHaveBeenCalledWith('etf-test')
  await act(async () => { await new Promise(r => setTimeout(r, 300)) }) // 弹窗退出动画
  expect(host.querySelector('[role="dialog"]')).toBeNull()
  expect(host.textContent).toContain('2016-02-16')
  expect(host.textContent).toContain('1100 只')
  expect(api.dataStatus).toHaveBeenCalled()
})

it('ETF 五档与分红保存范围后再手动补齐，提示真实分钟缺口', async () => {
  const { api } = await import('@/lib/api')
  vi.mocked(api.dataStatus).mockResolvedValue({ ...busyStatus, stats_pending: false })
  const original = {
    config: { symbols: [] as string[], live: false, actions: false, live_source: 'route' as const, history_source: 'route' as const, auto_days: 0,
      actions_source: 'route' as const, allow_network: false, rule_sync: false },
    routes: { depth5: 'fixture-depth', adj_factor: 'fixture-events' },
    direct_sources: [], rules: { at: '2026-12-18T16:05:00', as_of: null },
    results: { actions: {
      task: 'actions' as const, at: '2026-12-18T16:10:00', ok: false, received: 9, missing: 0, added: 0,
      events: 14, empty_symbols: ['513050.SH'], warnings: Array.from({ length: 8 }, (_, i) => `待核实记录 ${i}`),
    } }, running: [], slots: 239,
  }
  vi.mocked(api.etfSyncStatus).mockResolvedValue(original)
  vi.mocked(api.saveEtfSync).mockImplementation(async config => ({
    ...original, config, results: { history: { task: 'history', ok: false, received: 2, missing: 0, events: 0,
      at: '2026-12-18T16:10:00', added: 5, missing_slots: 473, warnings: [] } },
  }))
  vi.mocked(api.runEtfSync).mockRejectedValue(new Error('当前五档插件不支持历史查询'))
  await renderPage()
  const click = async (item: HTMLElement) => {
    expect(item).toBeTruthy()
    await act(async () => item.click())
    await act(async () => { await new Promise(r => setTimeout(r, 30)) })
  }
  const button = (label: string) => [...host.querySelectorAll('button')].find(b => b.textContent === label)!
  await click(host.querySelector('button[aria-label="获取 ETF 日K历史"]')!)
  await click(button('五档与分红'))
  expect(host.textContent).toContain('上次核对未完成，继续使用本地规则')
  expect(host.textContent).toContain('fixture-depth')
  expect(host.textContent).toContain('fixture-events')
  expect(host.textContent).toContain('数据源未返回事件（1 只）513050.SH')
  expect(button('采集一次五档').disabled).toBe(true)
  expect(button('同步分红与折算').disabled).toBe(true)
  expect(host.textContent).not.toContain('腾讯行情')
  expect(host.textContent).not.toContain('天天基金')
  const more = [...host.querySelectorAll('summary')].find(el => el.textContent === '查看其余 3 条提示')!
  await click(more)
  expect(more.parentElement!.textContent).toContain('待核实记录 7')
  const codes = host.querySelector<HTMLInputElement>('[aria-label="ETF 代码"]')!
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(codes, '518880，159920')
    codes.dispatchEvent(new Event('input', { bubbles: true }))
  })
  const label = [...host.querySelectorAll('label')].find(n => n.textContent?.includes('每天同步分红'))!
  await click(label.querySelector('input')!)
  const consent = [...host.querySelectorAll('label')].find(n => n.textContent?.includes('已核对授权'))!
  await click(consent.querySelector('input')!)
  expect(button('补齐五档').disabled).toBe(true)
  await click(button('保存同步设置'))
  expect(api.saveEtfSync).toHaveBeenCalledWith({ ...original.config, symbols: ['518880', '159920'], actions: true, allow_network: true, authorized_routes: original.routes })
  expect(host.textContent).toContain('473 个分钟时点未覆盖')
  await click(button('补齐五档'))
  expect(api.runEtfSync).toHaveBeenCalledWith('history', expect.any(String), expect.any(String))
  expect(host.textContent).toContain('当前五档插件不支持历史查询')
})
