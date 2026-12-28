// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { api, type MinuteGapRow, type Preferences } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { MinuteSyncConfig } from './MinuteSyncConfig'

vi.mock('@/lib/api', () => ({ api: {
  preferences: vi.fn(), dataStatus: vi.fn(), migrateMinuteToRaw: vi.fn(),
  updateMinuteSync: vi.fn(), syncMinute: vi.fn(), syncMinuteRange: vi.fn(),
  clearMinute: vi.fn(), minuteGaps: vi.fn(), syncMinuteSingle: vi.fn(), repairMinuteGaps: vi.fn(), reloadMinuteDay: vi.fn(),
} }))
vi.mock('@/components/Toast', () => ({ toast: vi.fn() }))

let host: HTMLDivElement
let root: Root
let client: QueryClient
const onJobStart = vi.fn()
const rows: MinuteGapRow[] = Array.from({ length: 24 }, (_, i) => ({
  symbol: `${String(i + 1).padStart(6, '0')}.SZ`, date: '2026-10-20',
  actual_bars: 171, expected_bars: 240, missing_bars: 69,
  first_time: '09:30', last_time: '13:49',
}))
const report = {
  status: 'ok', scanned_dates: 10, scanned_symbols: 5580, complete_dates: [],
  inactive_symbol_days: 0,
  gaps: rows, summary_by_date: [{ date: '2026-10-20', gap_symbols: 24, missing_bars: 1656, expected_bars: 240 }],
  truncated: false,
}

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.resetAllMocks()
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
  client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  const prefs = { minute_sync_enabled: false, minute_sync_days: 5, minute_sync_segment_days: 20 } as Preferences
  vi.mocked(api.preferences).mockResolvedValue(prefs)
  vi.mocked(api.dataStatus).mockResolvedValue({
    minute: { rows: 0, trading_days: 10, earliest_date: '2026-10-01', latest_date: '2026-10-20', raw_basis: false },
  } as Awaited<ReturnType<typeof api.dataStatus>>)
  vi.mocked(api.migrateMinuteToRaw).mockResolvedValue({
    status: 'ok', partitions: 10, converted_symbols: 120,
    skipped_no_daily: 0, skipped_incomplete: 0, incomplete_dates: [], failed: 0, marked: true,
  })
  vi.mocked(api.updateMinuteSync).mockResolvedValue(prefs)
  vi.mocked(api.minuteGaps).mockResolvedValue(report)
  vi.mocked(api.syncMinute).mockResolvedValue({ job_id: 'minute-job', status: 'started' })
  vi.mocked(api.syncMinuteRange).mockResolvedValue({ job_id: 'range-job', status: 'started' })
  vi.mocked(api.repairMinuteGaps).mockResolvedValue({ job_id: 'repair-job', status: 'started' })
  vi.mocked(api.reloadMinuteDay).mockResolvedValue({ job_id: 'reload-job', status: 'started' })
})

it('零成交残留单独说明, 不提供无效补拉按钮', async () => {
  vi.mocked(api.minuteGaps).mockResolvedValue({ ...report, gaps: [], summary_by_date: [], inactive_symbol_days: 2 })
  await render()
  await click('数据体检')
  expect(host.textContent).toContain('未发现分钟数据缺口')
  expect(host.textContent).toContain('另有 2 组整日零成交记录')
  expect(host.textContent).not.toContain('一键补齐')
  expect(api.repairMinuteGaps).not.toHaveBeenCalled()
})
afterEach(async () => {
  await act(async () => root.unmount())
  client.clear()
  host.remove()
})

async function render(hasCap = true) {
  await act(async () => root.render(<MemoryRouter><QueryClientProvider client={client}>
    <MinuteSyncConfig hasCap={hasCap} onJobStart={onJobStart} />
  </QueryClientProvider></MemoryRouter>))
  await settle()
}
async function settle() {
  await act(async () => { await new Promise(r => setTimeout(r, 20)) })
}
async function click(text: string) {
  const button = [...host.querySelectorAll('button')].find(b => b.textContent?.includes(text))!
  expect(button).toBeTruthy()
  await act(async () => button.click())
  await settle()
}
async function filter(value: string) {
  const input = host.querySelector<HTMLInputElement>('input[placeholder="按代码 / 日期过滤"]')!
  expect(input).toBeTruthy()
  await fill(input, value)
}
async function fill(input: HTMLInputElement, value: string) {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, value)
    input.dispatchEvent(new Event('input', { bubbles: true }))
  })
}

it('同步设置和体检分开展示, 切换页签不丢失筛选条件', async () => {
  await render()
  const panels = host.querySelectorAll<HTMLElement>('[role="tabpanel"]')
  expect(panels).toHaveLength(2)
  expect(panels[0].hidden).toBe(false)
  expect(panels[1].hidden).toBe(true)
  await click('数据体检')
  expect(panels[0].hidden).toBe(true)
  expect(panels[1].hidden).toBe(false)
  expect(panels[1].textContent).toContain('000001.SZ')
  await filter('000001')
  await click('同步与获取')
  await click('数据体检')
  expect(host.querySelector<HTMLInputElement>('input[placeholder="按代码 / 日期过滤"]')?.value).toBe('000001')
})

it('按日重拉支持体检未列出的日期，提交精确日期和去重后的股票与 ETF 代码', async () => {
  await render()
  const form = host.querySelector('form')!
  const codes = form.querySelector<HTMLInputElement>('input[type="text"]')!
  const day = form.querySelector<HTMLInputElement>('input[type="date"]')!
  const start = form.querySelector<HTMLButtonElement>('button[type="submit"]')!
  expect(start.disabled).toBe(true)
  await fill(codes, '600000.sh，510300.SH 600000.SH')
  await fill(day, '2999-01-01')
  expect(start.disabled).toBe(true)
  await fill(day, '2024-09-06')
  expect(start.disabled).toBe(false)
  await click('开始重拉')
  expect(api.reloadMinuteDay).toHaveBeenCalledExactlyOnceWith('2024-09-06', ['600000.SH', '510300.SH'])
  expect(api.repairMinuteGaps).not.toHaveBeenCalled()
  expect(onJobStart).toHaveBeenCalledWith('reload-job')
})

it('体检行带入重拉范围，等待任务期间防重复，失败时保留填写内容', async () => {
  let reject!: (error: Error) => void
  vi.mocked(api.reloadMinuteDay).mockImplementation(() => new Promise((_, fail) => { reject = fail }))
  await render()
  await click('数据体检')
  const link = host.querySelector<HTMLButtonElement>(`[aria-label="按日重拉 ${rows[0].symbol} ${rows[0].date}"]`)!
  await act(async () => link.click())
  const form = host.querySelector('form')!
  expect(form.closest<HTMLElement>('[role="tabpanel"]')?.hidden).toBe(false)
  const codes = form.querySelector<HTMLInputElement>('input[type="text"]')!
  const day = form.querySelector<HTMLInputElement>('input[type="date"]')!
  expect(codes.value).toBe(rows[0].symbol)
  expect(day.value).toBe(rows[0].date)
  expect(api.reloadMinuteDay).not.toHaveBeenCalled()
  await fill(day, '2024-09-06')
  await click('开始重拉')
  const button = form.querySelector<HTMLButtonElement>('button[type="submit"]')!
  expect(button.disabled).toBe(true)
  await act(async () => reject(new Error('已有数据任务正在运行')))
  await settle()
  expect(button.disabled).toBe(false)
  expect(codes.value).toBe(rows[0].symbol)
  expect(form.querySelector('[role="alert"]')?.textContent).toContain('已有数据任务正在运行')
})

it('页签支持方向键切换并把键盘焦点移到选中项', async () => {
  await render()
  const tabs = host.querySelectorAll<HTMLButtonElement>('[role="tab"]')
  await act(async () => {
    tabs[0].focus()
    tabs[0].dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }))
  })
  expect(tabs[1].getAttribute('aria-selected')).toBe('true')
  expect(document.activeElement).toBe(tabs[1])
  await act(async () => tabs[1].dispatchEvent(new KeyboardEvent('keydown', { key: 'Home', bubbles: true })))
  expect(tabs[0].getAttribute('aria-selected')).toBe('true')
  expect(document.activeElement).toBe(tabs[0])
})

it('无匹配记录时保留搜索框和真实缺口状态, 可清除筛选', async () => {
  await render()
  await click('数据体检')
  await filter('不存在')
  expect(host.querySelector('input')).not.toBeNull()
  expect(host.textContent).toContain('没有匹配的缺口记录')
  expect(host.textContent).toContain('24 条缺口')
  expect(host.textContent).not.toContain('未发现分钟数据缺口')
  await filter('')
  expect(host.textContent).toContain('000001.SZ')
})

it('分页限制单页记录, 刷新后记录减少仍能显示有效页', async () => {
  await render()
  await click('数据体检')
  expect(host.textContent).toContain('000010.SZ')
  expect(host.textContent).not.toContain('000011.SZ')
  await click('下一页')
  await click('下一页')
  expect(host.textContent).toContain('000024.SZ')
  await act(async () => { client.setQueryData(QK.minuteGaps, { ...report, gaps: rows.slice(0, 1) }) })
  await settle()
  expect(host.textContent).toContain('000001.SZ')
})

it('手动获取仍使用分段天数并通知任务, 清空必须经过二次确认', async () => {
  await render()
  await click('单次获取 20 天')
  expect(api.syncMinute).toHaveBeenCalledWith(20, true)
  expect(onJobStart).toHaveBeenCalledWith('minute-job')
  await click('清空分钟K数据')
  expect(api.clearMinute).not.toHaveBeenCalled()
  expect(host.textContent).toContain('确认清空分钟K数据？')
  await click('取消')
  expect(api.clearMinute).not.toHaveBeenCalled()
})

it('按日期范围拉取校验起止日期，同一天也可启动独立任务', async () => {
  await render()
  const form = host.querySelector('form[aria-labelledby$="-range-title"]')!
  const start = form.querySelector<HTMLInputElement>('[name="start_date"]')!
  const end = form.querySelector<HTMLInputElement>('[name="end_date"]')!
  const submit = form.querySelector<HTMLButtonElement>('button[type="submit"]')!
  expect(submit.disabled).toBe(true)
  await fill(start, '2024-09-06')
  await fill(end, '2024-09-05')
  expect(submit.disabled).toBe(true)
  expect(form.textContent).toContain('结束日期须在开始日期当天或之后')
  await fill(end, '2999-01-01')
  expect(submit.disabled).toBe(true)
  await fill(end, '2024-09-06')
  expect(submit.disabled).toBe(false)
  await click('拉取所选范围')
  expect(api.syncMinuteRange).toHaveBeenCalledExactlyOnceWith('2024-09-06', '2024-09-06')
  expect(api.syncMinute).not.toHaveBeenCalled()
  expect(api.updateMinuteSync).not.toHaveBeenCalled()
  expect(onJobStart).toHaveBeenCalledExactlyOnceWith('range-job')
})

it('按日期范围拉取遇到任务冲突时保留输入，便于重试', async () => {
  vi.mocked(api.syncMinuteRange).mockRejectedValueOnce(new Error('已有数据任务正在运行，请等待完成后再试'))
  await render()
  const form = host.querySelector('form[aria-labelledby$="-range-title"]')!
  const start = form.querySelector<HTMLInputElement>('[name="start_date"]')!
  const end = form.querySelector<HTMLInputElement>('[name="end_date"]')!
  await fill(start, '2024-09-02')
  await fill(end, '2024-09-06')
  await click('拉取所选范围')
  expect(form.querySelector('[role="alert"]')?.textContent).toContain('已有数据任务正在运行')
  expect(start.value).toBe('2024-09-02')
  expect(end.value).toBe('2024-09-06')
  await click('拉取所选范围')
  expect(api.syncMinuteRange).toHaveBeenLastCalledWith('2024-09-02', '2024-09-06')
  expect(onJobStart).toHaveBeenCalledExactlyOnceWith('range-job')
})

it('无分钟能力时禁用拉取和补齐, 仍能查看本地体检结果', async () => {
  await render(false)
  expect([...host.querySelectorAll('button')].find(b => b.textContent?.includes('单次获取'))?.disabled).toBe(true)
  expect(host.querySelector<HTMLInputElement>('input[name="start_date"]')?.disabled).toBe(true)
  await click('数据体检')
  const repairs = [...host.querySelectorAll('button')].filter(b => b.textContent?.includes('尝试补齐'))
  expect(repairs.length).toBeGreaterThan(0)
  expect(repairs.every(b => b.disabled)).toBe(true)
  expect([...host.querySelectorAll('button')].find(b => b.textContent?.includes('一键补齐'))?.disabled).toBe(true)
})

it('一键补齐覆盖当前筛选的全部分页, 保留同一标的不同交易日', async () => {
  const repeated = rows.map((r, i) => ({ ...r, symbol: rows[i % 12].symbol, date: i < 12 ? '2026-10-20' : '2026-10-21' }))
  vi.mocked(api.minuteGaps).mockResolvedValue({ ...report, gaps: repeated })
  await render()
  await click('数据体检')
  await click('一键补齐')
  expect(api.repairMinuteGaps).toHaveBeenCalledTimes(1)
  expect(api.repairMinuteGaps).toHaveBeenCalledWith(repeated.map(({ symbol, date }) => ({ symbol, date })))
  expect(api.syncMinuteSingle).not.toHaveBeenCalled()
  expect(onJobStart).toHaveBeenCalledWith('repair-job')
})

it('单行补齐只提交该标的和交易日', async () => {
  await render()
  await click('数据体检')
  await click('下一页')
  await click('尝试补齐')
  expect(api.repairMinuteGaps).toHaveBeenCalledWith([{ symbol: rows[10].symbol, date: rows[10].date }])
  expect(onJobStart).toHaveBeenCalledWith('repair-job')
})

it('一键补齐遵守代码筛选, 无匹配项时不能发起任务', async () => {
  await render()
  await click('数据体检')
  await filter('不存在')
  expect([...host.querySelectorAll('button')].find(b => b.textContent?.includes('一键补齐'))?.disabled).toBe(true)
  await filter('000001')
  await click('一键补齐')
  expect(api.repairMinuteGaps).toHaveBeenCalledWith([{ symbol: '000001.SZ', date: '2026-10-20' }])
})

it('批量启动期间禁用重复操作, 失败后显示原因并恢复按钮', async () => {
  let reject!: (error: Error) => void
  vi.mocked(api.repairMinuteGaps).mockImplementation(() => new Promise((_, fail) => { reject = fail }))
  await render()
  await click('数据体检')
  await click('一键补齐')
  const repairs = [...host.querySelectorAll('button')].filter(b => b.textContent?.includes('尝试补齐'))
  expect(repairs.every(b => b.disabled)).toBe(true)
  await act(async () => reject(new Error('已有数据任务正在运行')))
  await settle()
  expect(host.querySelector('[role="alert"]')?.textContent).toContain('已有数据任务正在运行')
  expect([...host.querySelectorAll('button')].find(b => b.textContent?.includes('一键补齐'))?.disabled).toBe(false)
  expect(onJobStart).not.toHaveBeenCalled()
})

it('体检加载时显示扫描进度', async () => {
  vi.mocked(api.minuteGaps).mockImplementationOnce(() => new Promise(() => {}))
  await render()
  await click('数据体检')
  expect(host.textContent).toContain('正在扫描分钟分区')
})

it('体检覆盖失败和空结果状态', async () => {
  vi.mocked(api.minuteGaps).mockResolvedValueOnce({ ...report, gaps: [], summary_by_date: [] })
  await render()
  await click('数据体检')
  expect(host.textContent).toContain('未发现分钟数据缺口')
  vi.mocked(api.minuteGaps).mockRejectedValueOnce(new Error('无法读取分钟分区'))
  await click('重新体检')
  expect(host.textContent).toContain('体检失败')
  expect(host.textContent).toContain('无法读取分钟分区')
})

it('旧版前复权库展示迁移入口，未收敛与已完成分别给出清晰提示', async () => {
  vi.mocked(api.migrateMinuteToRaw).mockResolvedValueOnce({
    status: 'ok', partitions: 10, converted_symbols: 80,
    skipped_no_daily: 1, skipped_incomplete: 1, incomplete_dates: ['2025-08-25'], failed: 0, marked: false,
  })
  await render()
  expect(host.textContent).toContain('旧版前复权')
  expect(host.textContent).toContain('迁为原始价')
  await click('迁为原始价')
  expect(api.migrateMinuteToRaw).toHaveBeenCalledTimes(1)
  expect(host.textContent).toContain('暂未打上原始基准标记')
  expect(host.textContent).toContain('2025-08-25')

  vi.mocked(api.dataStatus).mockResolvedValue({
    minute: { rows: 0, trading_days: 10, earliest_date: '2026-10-01', latest_date: '2026-10-20', raw_basis: true },
  } as Awaited<ReturnType<typeof api.dataStatus>>)
  await click('迁为原始价')
  expect(host.textContent).toContain('已完成迁移')
  expect(host.textContent).toContain('原始价基准')
  expect(host.textContent).toContain('原始价存储（读取时自动复权）')
  expect([...host.querySelectorAll('button')].some(b => b.textContent?.includes('迁为原始价'))).toBe(false)
})

it('单独展示和清空 ETF 分钟K，需明确切换资产', async () => {
  vi.mocked(api.dataStatus).mockResolvedValue({
    minute: null,
    etf_minute: { rows: 0, trading_days: 2, earliest_date: '2026-10-19', latest_date: '2026-10-20', raw_basis: true },
  } as Awaited<ReturnType<typeof api.dataStatus>>)
  await render()
  expect(host.textContent).toContain('ETF 分钟 K 覆盖')
  await click('清空分钟K数据')
  const choices = host.querySelectorAll<HTMLInputElement>('input[name="clear-minute"]')
  expect(choices[0].checked).toBe(true)
  await act(async () => choices[1].click())
  expect(api.clearMinute).not.toHaveBeenCalled()
  await click('确认清空')
  expect(api.clearMinute).toHaveBeenCalledExactlyOnceWith('etf')
})

it('ETF 体检与股票隔离，补拉传入 ETF 类型', async () => {
  const etf = { ...rows[0], symbol: '518880.SH', actual_bars: 240, covered_bars: 239, missing_bars: 1 }
  vi.mocked(api.minuteGaps).mockImplementation(async params =>
    params?.asset_type === 'etf' ? { ...report, gaps: [etf] } : report)
  await render()
  await click('数据体检')
  await click('ETF 体检')
  expect(api.minuteGaps).toHaveBeenLastCalledWith({ limit: 2000, asset_type: 'etf' })
  expect(host.textContent).toContain('518880.SH')
  expect(host.textContent).toContain('239/240')
  expect(host.textContent).not.toContain('000001.SZ')
  await click('一键补齐')
  expect(api.repairMinuteGaps).toHaveBeenCalledWith([{ symbol: etf.symbol, date: etf.date }], 'etf')
  await click('股票体检')
  expect(host.textContent).toContain('000001.SZ')
  expect(host.textContent).not.toContain('518880.SH')
})
