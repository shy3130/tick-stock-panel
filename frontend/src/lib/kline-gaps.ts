import type { OHLC } from '@/lib/chart-types'

export interface PriceGap {
  id: string
  direction: 'up' | 'down'
  startDate: string
  prevDate: string
  low: number
  high: number
  originalLow: number
  originalHigh: number
  partiallyFilled: boolean
}

const EPS = 1e-9

function isValidGapRow(row: OHLC): boolean {
  return (
    typeof row.date === 'string'
    && Number.isFinite(row.open)
    && Number.isFinite(row.high)
    && Number.isFinite(row.low)
    && Number.isFinite(row.close)
    && row.low > 0
    && row.high >= row.low
  )
}

/**
 * 识别时间升序 K 线中的未回补跳空缺口，并随后续 K 线动态收窄部分回补后的剩余区间。
 */
export function computeUnfilledGaps(rows: readonly OHLC[], maxPerDirection = 5): PriceGap[] {
  const valid = rows.filter(isValidGapRow)
  if (valid.length < 2) return []

  const active: PriceGap[] = []
  for (let i = 1; i < valid.length; i++) {
    const prev = valid[i - 1]
    const curr = valid[i]

    for (let j = active.length - 1; j >= 0; j--) {
      const gap = active[j]
      if (gap.direction === 'up') {
        if (curr.low <= gap.low + EPS) {
          active.splice(j, 1)
        } else if (curr.low < gap.high - EPS) {
          gap.high = curr.low
          gap.partiallyFilled = true
        }
      } else {
        if (curr.high >= gap.high - EPS) {
          active.splice(j, 1)
        } else if (curr.high > gap.low + EPS) {
          gap.low = curr.high
          gap.partiallyFilled = true
        }
      }
    }

    if (curr.low > prev.high + EPS) {
      active.push({
        id: `up:${curr.date}`,
        direction: 'up',
        startDate: curr.date,
        prevDate: prev.date,
        low: prev.high,
        high: curr.low,
        originalLow: prev.high,
        originalHigh: curr.low,
        partiallyFilled: false,
      })
    } else if (curr.high < prev.low - EPS) {
      active.push({
        id: `down:${curr.date}`,
        direction: 'down',
        startDate: curr.date,
        prevDate: prev.date,
        low: curr.high,
        high: prev.low,
        originalLow: curr.high,
        originalHigh: prev.low,
        partiallyFilled: false,
      })
    }
  }

  if (maxPerDirection <= 0) return active

  const up = active.filter(g => g.direction === 'up').slice(-maxPerDirection)
  const down = active.filter(g => g.direction === 'down').slice(-maxPerDirection)
  return [...up, ...down].sort((a, b) => a.startDate.localeCompare(b.startDate))
}
