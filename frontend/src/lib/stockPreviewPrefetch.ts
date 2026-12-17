import type { FetchQueryOptions, QueryClient } from '@tanstack/react-query'
import type { api, KlineDailyResponse } from './api'
import { chartSourceKey, indicatorSnapshot } from './chartIndicatorQuery'
import { resolveChartIndicators, type ChartIndicatorLibrary, type IndicatorView } from './custom-chart-indicators'
import { klineDailyQueryOptions, klineMinuteQueryOptions, klineMinuteRangeQueryOptions } from './kline'
import type { ChartPeriodSpec } from './kline-periods'
import { resampleDailyBars } from './kline-resample'
import { resampleMinuteSessions } from './minute-resample'
import { dailySource, dailyWindow, mergeMinuteSessions, minuteSource } from './previewChartData'
import { financialMetricsQueryOptions } from './useFinancials'

type Range = { start: string; end: string }
type Task = () => Promise<unknown>
type Minute = Awaited<ReturnType<typeof api.klineMinute>>
type History = Awaited<ReturnType<typeof api.klineMinuteRange>>

interface PreviewChart {
  period: ChartPeriodSpec
  range: Range
  historyRange?: Range
  days: number
  queryDays?: number
  indicators: boolean
}

export interface PreviewPrefetch {
  library?: ChartIndicatorLibrary
  primary?: PreviewChart
  side?: PreviewChart
  strategyDate?: string
  today: string
}

/** 只读图表已加载的指标方案，预取不会触发配置迁移、补齐分钟线或订阅实时行情。 */
async function prefetchIndicators(
  client: QueryClient, library: ChartIndicatorLibrary | undefined, symbol: string,
  period: ChartPeriodSpec, rows: readonly object[], source: string,
) {
  const view: IndicatorView = period.family === 'intraday' ? 'minute' : 'daily'
  if (!rows.length || !library?.views[view].some(item => item.visible !== false)) return
  const snapshot = indicatorSnapshot(
    symbol, period.family === 'daily_plus' ? 'daily' : 'minute', resolveChartIndicators(library, view),
    rows, source, period.family === 'intraday' ? undefined : period.tdxPeriodCode,
  )
  if (snapshot.body.rows.length) await client.prefetchQuery(snapshot.options)
}

/** 报价条和可见图表共用一条串行队列。每个网络请求单独排队，切股后不续发旧任务。 */
export function stockPreviewTasks(
  client: QueryClient, current: string, neighbors: string[], preview: PreviewPrefetch,
  quoteRange: Range, extColumns: string | undefined, financial: boolean,
): Task[] {
  const quotes: Task[] = [], primary: Task[] = [], secondary: Task[] = []
  // 报价条与主副图可能共用同一请求。失败也只尝试一次，不向当前股票弹出邻股错误。
  const requested = new Set<string>()
  async function prefetch(query: FetchQueryOptions) {
    const key = JSON.stringify(query.queryKey)
    if (requested.has(key)) return
    requested.add(key)
    await client.prefetchQuery({ staleTime: 30_000, ...query, meta: { quiet: true } })
  }
  for (const symbol of new Set(neighbors)) {
    if (!symbol || symbol === current) continue
    quotes.push(() => prefetch(klineDailyQueryOptions(symbol, quoteRange, extColumns)))
    let selectedDate = preview.strategyDate

    const enqueueChart = (chart: PreviewChart, side: boolean) => {
      const tasks = side ? secondary : primary
      const { period, range, days, indicators } = chart
      if (period.family === 'daily_plus') {
        const queryRange = chart.historyRange ?? range
        const native = period.id === 'daily'
        const query = klineDailyQueryOptions(symbol, queryRange, extColumns, !!chart.historyRange || !native)
        tasks.push(() => prefetch(query))
        tasks.push(async () => {
          // 读取缓存内的不可变对象和版本，与前台的数据身份完全一致。
          const state = client.getQueryState<KlineDailyResponse>(query.queryKey)
          if (!state?.data || state.status !== 'success') return
          const raw = dailyWindow(state.data.rows, queryRange, range)
          if (!side) selectedDate ??= raw.at(-1)?.date.slice(0, 10)
          if (!indicators) return
          const rows = native ? raw : resampleDailyBars(raw, period)
          const source = native && !chart.historyRange
            ? chartSourceKey(raw, state.dataUpdatedAt)
            : dailySource(state.data.rows, state.dataUpdatedAt, range, period.id)
          await prefetchIndicators(client, preview.library, symbol, period, rows, source)
        })
        return
      }

      // 日 K 旁的单日分时跟随邻股自己的最后交易日。主分时未指定策略日时走多日接口。
      const intraday = period.family === 'intraday'
      if (intraday && days === 1 && (side || preview.strategyDate)) {
        const query = () => klineMinuteQueryOptions(symbol, selectedDate, selectedDate === preview.today)
        tasks.push(async () => {
          if (selectedDate) await prefetch(query())
        })
        tasks.push(async () => {
          if (!selectedDate || !indicators) return
          const state = client.getQueryState<Minute>(query().queryKey)
          if (!state?.data || state.status !== 'success') return
          const rows = state.data.rows.filter(row => row.datetime.slice(0, 10) === selectedDate)
          await prefetchIndicators(client, preview.library, symbol, period, rows, chartSourceKey(state.data.rows, state.dataUpdatedAt, selectedDate))
        })
        return
      }

      const asOf = () => {
        const date = side && intraday ? selectedDate : preview.strategyDate
        return date && date < preview.today ? date : undefined
      }
      const history = () => klineMinuteRangeQueryOptions(symbol, chart.queryDays ?? days, asOf())
      const latest = () => klineMinuteQueryOptions(symbol, asOf(), !asOf())
      const canLoad = () => !side || !intraday || !!selectedDate
      tasks.push(async () => { if (canLoad()) await prefetch(history()) })
      tasks.push(async () => { if (canLoad()) await prefetch(latest()) })
      tasks.push(async () => {
        if (!canLoad()) return
        const historyState = client.getQueryState<History>(history().queryKey)
        const latestState = client.getQueryState<Minute>(latest().queryKey)
        if (!historyState?.data || !latestState?.data || historyState.status !== 'success' || latestState.status !== 'success') return
        const sessions = mergeMinuteSessions(historyState.data.sessions, latestState.data, days, asOf())
        if (!side) selectedDate ??= sessions.at(-1)?.date
        if (!indicators) return
        const rows = intraday ? sessions.flatMap(s => s.rows) : resampleMinuteSessions(sessions, period.multiplier)
        const source = minuteSource(historyState.data.sessions, historyState.dataUpdatedAt, latestState.data,
          latestState.dataUpdatedAt, days, asOf(), intraday ? undefined : period.multiplier)
        await prefetchIndicators(client, preview.library, symbol, period, rows, source)
      })
    }
    if (preview.primary) enqueueChart(preview.primary, false)
    if (preview.side) enqueueChart(preview.side, true)
    if (financial) secondary.push(() => prefetch(financialMetricsQueryOptions(symbol)))
  }
  return [...quotes, ...primary, ...secondary]
}
