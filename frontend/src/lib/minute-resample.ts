import type { MinuteKlineRow, MinuteKlineSession } from '@/lib/api'

export interface ResampledMinuteBar {
  date: string
  open: number
  high: number
  low: number
  close: number
  volume: number
  amount?: number
  prev_close?: number | null
  bar_start_time: string
  bar_end_time: string
  bar_count: number
}

function hhmmFromDatetime(dt: string): string | null {
  if (dt.length < 16) return null
  return dt.slice(11, 16)
}

function formatOffsetToTime(sessionBaseMinutes: number, offsetMinutes: number): string {
  const total = sessionBaseMinutes + offsetMinutes
  const hh = Math.floor(total / 60)
  const mm = total % 60
  return `${String(hh).padStart(2, '0')}:${String(mm).padStart(2, '0')}:00`
}

const MORNING_START = 9 * 60 + 30
const MORNING_END = 11 * 60 + 30
const AFTERNOON_START = 13 * 60
const AFTERNOON_END = 15 * 60

function sessionMinutesOffset(hhmm: string): { half: 'AM' | 'PM'; offset: number } | null {
  const [hh, mm] = hhmm.split(':').map(Number)
  if (!Number.isFinite(hh) || !Number.isFinite(mm)) return null
  const total = hh * 60 + mm
  if (total >= MORNING_START && total <= MORNING_END) {
    return { half: 'AM', offset: total - MORNING_START }
  }
  if (total >= AFTERNOON_START && total <= AFTERNOON_END) {
    return { half: 'PM', offset: total - AFTERNOON_START }
  }
  return null
}

/**
 * 计算 A 股连续竞价分钟所属桶位:
 * - 上午段: 09:30~11:30 (120 分钟), 09:30 归入首桶;
 * - 下午段: 13:00~15:00 (120 分钟), 13:00 归入下午首桶;
 * - 午休前后严格隔离, 不跨段合并。
 */
function bucketSlot(
  day: string,
  hhmm: string,
  minutes: number,
): { key: string; endDatetime: string } | null {
  const parsed = sessionMinutesOffset(hhmm)
  if (!parsed) return null
  const bucketOffset = parsed.offset === 0 ? 1 : parsed.offset
  const bucketIdx = Math.floor((bucketOffset - 1) / minutes)
  const endOffset = Math.min(120, (bucketIdx + 1) * minutes)
  const baseMinutes = parsed.half === 'AM' ? MORNING_START : AFTERNOON_START
  const endTime = formatOffsetToTime(baseMinutes, endOffset)
  return { key: `${day}:${parsed.half}:${bucketIdx}`, endDatetime: `${day} ${endTime}` }
}

function buildResampledBar(endDatetime: string, rows: MinuteKlineRow[]): ResampledMinuteBar {
  const first = rows[0]
  const last = rows[rows.length - 1]
  let high = -Infinity
  let low = Infinity
  let volume = 0
  let amount = 0
  let hasAmount = false
  for (const row of rows) {
    if (row.high > high) high = row.high
    if (row.low < low) low = row.low
    if (Number.isFinite(row.volume) && row.volume >= 0) volume += row.volume
    if (typeof row.amount === 'number' && Number.isFinite(row.amount) && row.amount >= 0) {
      hasAmount = true
      amount += row.amount
    }
  }
  return {
    date: endDatetime,
    open: (first.open != null && Number.isFinite(first.open) && first.open > 0) ? first.open : first.close,
    high: Number.isFinite(high) ? high : last.close,
    low: Number.isFinite(low) ? low : last.close,
    close: last.close,
    volume,
    ...(hasAmount ? { amount } : {}),
    bar_start_time: first.datetime,
    bar_end_time: last.datetime,
    bar_count: rows.length,
  }
}

function isValidMinuteRow(row: MinuteKlineRow): boolean {
  return (
    typeof row.datetime === 'string'
    && (row.open == null || (Number.isFinite(row.open) && row.open > 0))
    && Number.isFinite(row.high)
    && row.high > 0
    && Number.isFinite(row.low)
    && row.low > 0
    && Number.isFinite(row.close)
    && row.close > 0
  )
}

export function resampleMinuteSessions(
  sessions: MinuteKlineSession[],
  minutes: number,
): ResampledMinuteBar[] {
  const period = Math.max(1, Math.floor(minutes))
  const sortedSessions = [...sessions].sort((a, b) => a.date.localeCompare(b.date))
  const result: ResampledMinuteBar[] = []
  const buckets = new Map<string, { endDatetime: string; rows: MinuteKlineRow[] }>()

  for (const session of sortedSessions) {
    const dedup = new Map<string, MinuteKlineRow>()
    for (const row of session.rows) {
      if (!isValidMinuteRow(row)) continue
      const rowDay = row.datetime.slice(0, 10)
      if (rowDay !== session.date) continue
      const normalizedDt = `${row.datetime.slice(0, 16).replace('T', ' ')}:00`
      dedup.set(normalizedDt, { ...row, datetime: normalizedDt })
    }
    const rows = Array.from(dedup.values()).sort((a, b) => a.datetime.localeCompare(b.datetime))
    for (const row of rows) {
      const hhmm = hhmmFromDatetime(row.datetime)
      if (!hhmm) continue
      if (period === 1) {
        if (!sessionMinutesOffset(hhmm)) continue
        result.push(buildResampledBar(row.datetime, [row]))
        continue
      }
      const slot = bucketSlot(session.date, hhmm, period)
      if (!slot) continue
      let entry = buckets.get(slot.key)
      if (!entry) {
        entry = { endDatetime: slot.endDatetime, rows: [] }
        buckets.set(slot.key, entry)
      }
      entry.rows.push(row)
    }
  }

  for (const { endDatetime, rows } of buckets.values()) {
    if (rows.length === 0) continue
    result.push(buildResampledBar(endDatetime, rows))
  }
  const sorted = result.sort((a, b) => a.date.localeCompare(b.date))
  const sessionPrevClose = new Map(sortedSessions.map(s => [s.date, s.prev_close ?? null]))
  for (let i = 0; i < sorted.length; i++) {
    sorted[i].prev_close = i === 0
      ? (sessionPrevClose.get(sorted[0].date.slice(0, 10)) ?? null)
      : sorted[i - 1].close
  }
  return sorted
}
