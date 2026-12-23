import type { api, KlineRow, MinuteKlineSession } from './api'
import { chartSourceKey } from './chartIndicatorQuery'
import { mergeMinuteRows } from './minuteBatchIncremental'

type MinuteData = Awaited<ReturnType<typeof api.klineMinute>>
type DateRange = { start: string; end: string }

export function dailyWindow(rows: KlineRow[], queryRange: DateRange, range: DateRange) {
  return queryRange.start === range.start && queryRange.end === range.end
    ? rows
    : rows.filter(row => range.start <= row.date.slice(0, 10) && row.date.slice(0, 10) <= range.end)
}

export function dailySource(rows: KlineRow[], revision: number, range: DateRange, periodId: string, displayStart?: string) {
  return chartSourceKey(rows, revision, range.start, range.end, periodId, displayStart)
}

export function minuteSource(
  sessions: MinuteKlineSession[] | undefined, historyRevision: number,
  latest: MinuteData | undefined, latestRevision: number,
  days: number, asOf?: string, multiplier?: number,
) {
  return chartSourceKey(sessions, historyRevision, latest, latestRevision, days, asOf, multiplier)
}

/** 分钟 K、多日分时和邻股预取必须按同一规则合并本地历史和最新分时。 */
export function mergeMinuteSessions(
  sessions: MinuteKlineSession[] | undefined, latest: MinuteData | undefined, days: number, asOf?: string,
) {
  const byDate = new Map<string, MinuteKlineSession>()
  for (const session of sessions ?? []) {
    if (!asOf || session.date <= asOf) byDate.set(session.date, session)
  }
  const date = latest?.date
  if (date && (!asOf || date === asOf) && latest.rows.length) {
    const existing = byDate.get(date)
    // 补齐落盘后，短缓存中的实时序列可能比本地历史尾部更旧。
    const tail = existing?.rows.at(-1)?.datetime
    if (!tail || tail <= latest.rows.at(-1)!.datetime) {
      byDate.set(date, {
        date, prev_close: latest.prev_close ?? existing?.prev_close ?? null,
        rows: existing ? mergeMinuteRows(existing.rows, latest.rows) : latest.rows,
      })
    }
  }
  return Array.from(byDate.values()).sort((a, b) => a.date.localeCompare(b.date)).slice(-days)
}
