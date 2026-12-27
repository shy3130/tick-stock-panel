// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { expect, it, vi } from 'vitest'
import { api, type MinuteKlineSession } from '@/lib/api'
import { StockMultiDayIntradayChart } from './StockMultiDayIntradayChart'
import { toast } from './Toast'

vi.mock('./Toast', () => ({ toast: vi.fn() }))
vi.mock('./EChartsMultiDayIntraday', () => ({
  EChartsMultiDayIntraday: ({ sessions }: { sessions: MinuteKlineSession[] }) => <output>已展示 {sessions.length} 日</output>,
}))

it.each([
  { status: 400, detail: '指数分钟K不支持落库同步', attempts: 1 },
  { status: 403, detail: '需要数据源支持分钟 K，请在「设置 → 数据源」中配置', attempts: 1 },
  { status: 429, detail: '请求过于频繁', attempts: 1 },
  { status: 502, detail: '分钟数据源连接中断', attempts: 2 },
])('补齐失败 $status 时每次请求只提示一次，仅临时故障自动重试', async ({ status, detail, attempts }) => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.useFakeTimers()
  vi.mocked(toast).mockClear()
  const symbol = '600255.SH'
  vi.spyOn(api, 'klineMinuteRange').mockResolvedValue({
    symbol, asset_type: 'stock', requested_days: 10, sessions: [], source: 'none',
  })
  vi.spyOn(api, 'klineMinute').mockResolvedValue({ symbol, date: null, rows: [], source: 'none' })
  const sync = vi.spyOn(globalThis, 'fetch').mockImplementation(async () => {
    await new Promise(resolve => setTimeout(resolve, 10))
    return Response.json({ detail }, { status })
  })
  const client = new QueryClient()
  const host = document.createElement('div')
  const root = createRoot(host)

  try {
    await act(async () => root.render(<QueryClientProvider client={client}>
      <StockMultiDayIntradayChart symbol={symbol} days={10} />
    </QueryClientProvider>))
    // 分别提交本地查询、请求中和响应后的状态，覆盖两次自动请求的窗口。
    await act(async () => { await vi.advanceTimersByTimeAsync(1) })
    for (let i = 0; i < 2; i++) {
      await act(async () => { await vi.advanceTimersByTimeAsync(1) })
      await act(async () => { await vi.advanceTimersByTimeAsync(10) })
    }
    expect(host.textContent).toContain(detail)
    expect(sync).toHaveBeenCalledTimes(attempts)
    expect(toast).toHaveBeenCalledTimes(attempts)
    expect(toast).toHaveBeenCalledWith(detail, 'error')
    const retry = host.querySelector('button')!
    expect(retry.textContent).toContain('获取近 10 日')
    await act(async () => retry.click())
    expect(sync).toHaveBeenCalledTimes(attempts + 1)
  } finally {
    await act(async () => root.unmount())
    client.clear()
    vi.restoreAllMocks()
    vi.useRealTimers()
  }
})

it.each([5, 4])('等本地多日数据返回 %s 日后才判断是否补齐', async storedDays => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const symbol = '600255.SH'
  const dates = ['2026-12-03', '2026-12-04', '2026-12-07', '2026-12-08', '2026-12-09']
  const sessions = dates.map(date => ({ date, prev_close: 10, rows: [
    { datetime: `${date}T09:30:00`, open: 10, high: 10, low: 10, close: 10, volume: 100, amount: 1000 },
  ] }))
  type History = Awaited<ReturnType<typeof api.klineMinuteRange>>
  let finishHistory!: (data: History) => void
  const history = new Promise<History>(resolve => { finishHistory = resolve })
  vi.spyOn(api, 'klineMinuteRange').mockReturnValue(history)
  vi.spyOn(api, 'klineMinute').mockResolvedValue({ symbol, ...sessions[4], asset_type: 'stock', source: 'live' })
  const sync = vi.spyOn(api, 'syncMinuteSingle').mockResolvedValue({ status: 'ok', symbol, rows: 0 })
  const client = new QueryClient()
  const host = document.createElement('div')
  const root = createRoot(host)

  try {
    await act(async () => root.render(<QueryClientProvider client={client}>
      <StockMultiDayIntradayChart symbol={symbol} days={5} />
    </QueryClientProvider>))
    await vi.waitFor(async () => {
      await act(async () => {})
      expect(host.querySelector('output')?.textContent).toBe('已展示 1 日')
    })
    expect(sync).not.toHaveBeenCalled()

    await act(async () => finishHistory({
      symbol, asset_type: 'stock', requested_days: 5, sessions: sessions.slice(-storedDays), source: 'local',
    }))
    await vi.waitFor(async () => {
      await act(async () => {})
      expect(host.querySelector('output')?.textContent).toBe(`已展示 ${storedDays} 日`)
      expect(sync).toHaveBeenCalledTimes(storedDays === 5 ? 0 : 1)
    })
  } finally {
    await act(async () => root.unmount())
    client.clear()
    vi.restoreAllMocks()
  }
})
