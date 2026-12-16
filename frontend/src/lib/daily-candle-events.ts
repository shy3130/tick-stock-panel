import type { KlineRow } from './api'
import type { ChartMarker } from './chart-types'
import type { Theme } from './theme'

export type DailyCandleEvent = NonNullable<ChartMarker['event']>

export const EVENT_LABELS = {
  limit_up: '涨停', limit_down: '跌停', broken_limit_up: '炸板', limit_down_recovery: '翘板',
} as const

export const EVENT_COLORS = {
  limit_up: { body: { dark: '#FACC15', light: '#CA8A04' }, label: { dark: '#FACC15', light: '#A16207' } },
  limit_down: { body: { dark: '#22D3EE', light: '#0891B2' }, label: { dark: '#67E8F9', light: '#0E7490' } },
  limit_down_recovery: { body: { dark: '#60A5FA', light: '#2563EB' }, bullBody: { dark: '#2DD4BF', light: '#0D9488' },
    label: { dark: '#93C5FD', light: '#1D4ED8' }, bullLabel: { dark: '#5EEAD4', light: '#0F766E' } },
  broken_limit_up: { body: { dark: '#8B5CF6', light: '#7C3AED' }, bullBody: { dark: '#E879F9', light: '#C026D3' },
    label: { dark: '#A78BFA', light: '#7C3AED' } },
} as const

export function dailyCandleEvent(row: KlineRow, includeLimitDown = true): DailyCandleEvent | undefined {
  if (includeLimitDown && row.signal_limit_down) return 'limit_down'
  if (row.signal_broken_limit_up) return 'broken_limit_up'
  if (row.signal_limit_up) return 'limit_up'
  if (!includeLimitDown) return

  // 引擎判定价与未复权价格配对。旧行情缺少判定价字段时沿用翘板信号。
  const { raw_low: low, raw_close: close, limit_down_price: limit } = row
  if (limit === undefined) return row.signal_limit_down_recovery === true ? 'limit_down_recovery' : undefined
  if (low != null && close != null && limit != null && Number.isFinite(low) && Number.isFinite(close)
    && Number.isFinite(limit) && low > 0 && limit > 0 && low <= limit && close > limit) return 'limit_down_recovery'
}

export function eventBodyColor(event: DailyCandleEvent, row: Pick<KlineRow, 'open' | 'close'>, theme: Theme): string {
  if ((event === 'broken_limit_up' || event === 'limit_down_recovery') && row.close > row.open) {
    return EVENT_COLORS[event].bullBody[theme]
  }
  return EVENT_COLORS[event].body[theme]
}
