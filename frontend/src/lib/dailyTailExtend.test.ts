import { expect, it } from 'vitest'
import { extendDailyTail } from './dailyTailExtend'

const stock = '600519.SH', etf = '159558.SZ'
const bar = { date: '2026-11-04', open: 10, high: 10, low: 10, close: 10 }
const base = { [stock]: [bar], [etf]: [{ ...bar, close: 1 }] }
const live = [
  { symbol: stock, asset_type: 'stock', date: '2026-11-05', open: 11, high: 12, low: 10, close: 12 },
  { symbol: etf, asset_type: 'etf', date: '2026-11-04', open: 1, high: 1, low: 1, close: 1 },
]

it('mixed stock/ETF dates never overwrite an earlier stock candle with today prices', () => {
  const result = extendDailyTail(base, live, { stock: '2026-11-05', etf: '2026-11-04' })
  expect(result[stock]).toEqual([bar, { date: '2026-11-05', open: 11, high: 12, low: 10, close: 12 }])
  expect(result[etf]).toHaveLength(1)
  expect(base[stock]).toEqual([bar])
})

it('uses the row date over the asset snapshot date, and tolerates legacy rows without date', () => {
  expect(extendDailyTail(base, live, { stock: '2026-11-06' })[stock].at(-1)?.date).toBe('2026-11-05')
  const legacy = live.map(({ date: _date, ...row }) => row)
  expect(extendDailyTail(base, legacy, { stock: '2026-11-05', etf: '2026-11-04' })[stock]).toHaveLength(2)
  expect(extendDailyTail(base, legacy, undefined)[stock]).toBe(base[stock])
})

it('ignores invalid prices and dates older than the last stored candle', () => {
  expect(extendDailyTail(base, [{ ...live[0], close: NaN }], { stock: '2026-11-05' })[stock]).toBe(base[stock])
  expect(extendDailyTail(base, [{ ...live[0], date: '2026-11-03' }], { stock: '2026-11-05' })[stock]).toBe(base[stock])
})

it.each([1, 2, 4, 60])('跨交易日保留最近 %i 根，成交量使用当前快照', days => {
  const rows = Array.from({ length: days }, (_, i) => ({
    ...bar, date: new Date(Date.UTC(2026, 8, i + 1)).toISOString().slice(0, 10), volume: 12,
  }))
  const quote = { ...live[0], volume: 34 }
  const next = extendDailyTail({ [stock]: rows }, [quote], undefined, false, days)[stock]
  expect(next).toHaveLength(days)
  expect(next.slice(0, -1)).toEqual(rows.slice(1))
  expect(next.at(-1)).toMatchObject({ date: quote.date, volume: 34 })
  const replace = (volume: number | null) => extendDailyTail({ [stock]: next }, [{ ...quote, volume }], undefined, false, days)[stock]
  expect(replace(59).at(-1)?.volume).toBe(59)
  expect(replace(0).at(-1)?.volume).toBe(0)
  expect(replace(null).at(-1)?.volume).toBe(34)
})

it('封板打开和次日续画均使用当前行情的异动字段，判定价与列表展示价独立', () => {
  const history = { [stock]: [{ ...bar, signal_limit_up: true, limit_down_price: 9 }] }
  const events = { signal_broken_limit_up: true, limit_down_price: null, raw_low: 8.9, raw_close: 9.5 }
  const quote = { ...live[0], date: bar.date, signal_limit_up: true, limit_down_price: 9, candle_events: events }
  const sameDay = extendDailyTail(history, [quote], undefined, true)[stock][0]
  expect(sameDay.signal_limit_up).toBeFalsy()
  expect(sameDay.signal_broken_limit_up).toBe(true)
  expect(sameDay.limit_down_price).toBeNull()
  const next = extendDailyTail(history, [{ ...quote, candle_events: { ...events, date: live[0].date, limit_down_price: 9.005 } }], undefined, true)[stock]
  expect(next[0]).toBe(history[stock][0])
  expect(next[1]).toMatchObject({ signal_broken_limit_up: true, limit_down_price: 9.005, raw_low: 8.9, raw_close: 9.5 })
})
