import type { KlineRow } from '@/lib/api'
import type { ChartPeriodSpec } from '@/lib/kline-periods'

export interface ResampledDailyRow extends KlineRow {
  bar_start_date?: string
  bar_end_date?: string
  bar_count?: number
  prev_close?: number | null
}

function normalizeDate(raw: unknown): string | null {
  if (typeof raw !== 'string') return null
  const s = raw.slice(0, 10)
  return /^\d{4}-\d{2}-\d{2}$/.test(s) ? s : null
}

function isValidBar(row: KlineRow): boolean {
  const open = Number(row.open)
  const high = Number(row.high)
  const low = Number(row.low)
  const close = Number(row.close)
  return Number.isFinite(open) && Number.isFinite(high) && Number.isFinite(low) && Number.isFinite(close) && close > 0
}

function isoWeekKey(dateStr: string): string {
  const [y, m, d] = dateStr.split('-').map(Number)
  const utc = new Date(Date.UTC(y, m - 1, d))
  const dayNum = utc.getUTCDay() || 7
  utc.setUTCDate(utc.getUTCDate() + 4 - dayNum)
  const weekYear = utc.getUTCFullYear()
  const yearStart = new Date(Date.UTC(weekYear, 0, 1))
  const weekNo = Math.ceil(((utc.getTime() - yearStart.getTime()) / 86_400_000 + 1) / 7)
  return `${weekYear}-W${String(weekNo).padStart(2, '0')}`
}

function quarterKey(dateStr: string): string {
  const year = dateStr.slice(0, 4)
  const month = Number(dateStr.slice(5, 7))
  return `${year}-Q${Math.floor((month - 1) / 3) + 1}`
}

function sumOptional(values: Array<number | null | undefined>): number | undefined {
  let hasAny = false
  let total = 0
  for (const v of values) {
    if (typeof v === 'number' && Number.isFinite(v)) {
      hasAny = true
      total += v
    }
  }
  return hasAny ? total : undefined
}

export function sortAndDedupeDailyRows(rows: KlineRow[]): KlineRow[] {
  const byDate = new Map<string, KlineRow>()
  for (const row of rows) {
    const date = normalizeDate(row.date)
    if (!date || !isValidBar(row)) continue
    byDate.set(date, { ...row, date })
  }
  return Array.from(byDate.values()).sort((a, b) => a.date.localeCompare(b.date))
}

export function resampleDailyBars(rows: KlineRow[], spec: ChartPeriodSpec): ResampledDailyRow[] {
  const clean = sortAndDedupeDailyRows(rows)
  if (clean.length === 0) return []
  if (spec.unit === 'day' && spec.multiplier <= 1) {
    return clean.map((row, idx) => {
      const prevClose = idx > 0 ? Number(clean[idx - 1].close) : null
      const close = Number(row.close)
      return {
        ...row,
        bar_start_date: row.date,
        bar_end_date: row.date,
        bar_count: 1,
        prev_close: prevClose,
        change_pct: prevClose && prevClose > 0 ? (close - prevClose) / prevClose : undefined,
      }
    })
  }

  const groups: KlineRow[][] = []
  let currentKey = ''
  let currentYear = ''
  let yearIndex = 0

  for (const row of clean) {
    const date = row.date
    const year = date.slice(0, 4)
    if (year !== currentYear) {
      currentYear = year
      yearIndex = 0
    } else {
      yearIndex += 1
    }

    let key = date
    if (spec.unit === 'week') key = isoWeekKey(date)
    else if (spec.unit === 'month') key = date.slice(0, 7)
    else if (spec.unit === 'quarter') key = quarterKey(date)
    else if (spec.unit === 'year') key = year
    else if (spec.unit === 'day') {
      const bucket = Math.floor(yearIndex / spec.multiplier)
      key = `${year}:${bucket}`
    }

    if (groups.length === 0 || key !== currentKey) {
      currentKey = key
      groups.push([row])
    } else {
      groups[groups.length - 1].push(row)
    }
  }

  const out: ResampledDailyRow[] = []
  for (const bucket of groups) {
    const first = bucket[0]
    const last = bucket[bucket.length - 1]
    const open = Number(first.open)
    let high = -Infinity
    let low = Infinity
    for (const item of bucket) {
      const h = Number(item.high)
      const l = Number(item.low)
      if (Number.isFinite(h) && h > high) high = h
      if (Number.isFinite(l) && l < low) low = l
    }
    const close = Number(last.close)
    const prevClose = out.length > 0 ? Number(out[out.length - 1].close) : null
    const volume = sumOptional(bucket.map(r => r.volume))
    const amount = sumOptional(bucket.map(r => r.amount))
    const turnoverRate = sumOptional(bucket.map(r => r.turnover_rate))

    out.push({
      ...last,
      date: last.date,
      open,
      high: Number.isFinite(high) ? high : close,
      low: Number.isFinite(low) ? low : close,
      close,
      volume: volume ?? 0,
      amount,
      turnover_rate: turnoverRate,
      ma5: undefined,
      ma10: undefined,
      ma20: undefined,
      ma60: undefined,
      macd_dif: undefined,
      macd_dea: undefined,
      macd_hist: undefined,
      rsi_6: undefined,
      rsi_14: undefined,
      rsi_24: undefined,
      kdj_k: undefined,
      kdj_d: undefined,
      kdj_j: undefined,
      boll_upper: undefined,
      boll_lower: undefined,
      bar_start_date: first.date,
      bar_end_date: last.date,
      bar_count: bucket.length,
      prev_close: prevClose,
      change_pct: prevClose && prevClose > 0 ? (close - prevClose) / prevClose : undefined,
    })
  }
  return out
}

export function sliceDailyRowsWithWarmup(
  rows: KlineRow[],
  displayStart: string,
  warmupBars = 250,
): KlineRow[] {
  const clean = sortAndDedupeDailyRows(rows)
  if (!displayStart || clean.length === 0) return clean
  const firstIdx = clean.findIndex(r => r.date >= displayStart)
  if (firstIdx <= 0) return clean
  const startIdx = Math.max(0, firstIdx - Math.max(0, warmupBars))
  return clean.slice(startIdx)
}

export function mapDateToPeriodBar(
  rows: ResampledDailyRow[],
  targetDate?: string | null,
): string | undefined {
  if (!targetDate || rows.length === 0) return undefined
  const hit = rows.find(row => {
    const start = row.bar_start_date ?? row.date
    const end = row.bar_end_date ?? row.date
    return start <= targetDate && targetDate <= end
  })
  return hit?.date
}
