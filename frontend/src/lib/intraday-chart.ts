import type { MinuteKlineRow, PriceLimitInfo } from '@/lib/api'
import { roundPriceToTick } from '@/lib/format'

export type DailySummary = { date: string; open: number | null; high: number; low: number; close: number }

/** 竞价两层量柱都用未匹配量判断买卖方向，零值或缺失时保持中性。 */
export function auctionVolumeTone(unmatched: number | undefined) {
  if (!unmatched) return 'flat'
  return unmatched > 0 ? 'up' : 'down'
}

/** 仅汇总实际收到的分钟，不将缺失开盘价或成交额伪装为真实值。 */
export function summarizeMinutes(data: MinuteKlineRow[]): MinuteKlineRow | null {
  if (!data.length) return null
  return {
    datetime: data[0].datetime,
    open: data[0].open,
    high: Math.max(...data.map(row => row.high)),
    low: Math.min(...data.map(row => row.low)),
    close: data[data.length - 1].close,
    volume: data.reduce((total, row) => total + row.volume, 0),
    amount: data.every(row => row.amount != null && Number.isFinite(row.amount))
      ? data.reduce((total, row) => total + row.amount!, 0) : null,
  }
}

/** 从 datetime 串取 HH:MM。契约: 分钟K datetime 已在后端入口统一为北京墙钟, 前端不做时区换算。 */
export function formatMinuteTime(datetime: string): string {
  const match = datetime.match(/(\d{2}):(\d{2})/)
  if (!match) return datetime.slice(11, 16)
  return `${match[1]}:${match[2]}`
}

export function computeIntradayAverage(data: MinuteKlineRow[], assetType?: 'stock' | 'etf' | 'index'): (number | null)[] {
  // 指数成交额 / 成交股数是成分股价格口径，不能作为指数点位均线。
  if (assetType === 'index') return data.map(() => null)
  const result: (number | null)[] = []
  let amount = 0
  let volume = 0
  let canAverage = true
  for (const row of data) {
    // 仅换算均价的分子，保留行情栏展示的原成交额。旧服务和同口径行情不带比例。
    const { vwap_factor: factor = 1 } = row
    if (typeof row.amount === 'number' && Number.isFinite(row.amount)
      && factor != null && Number.isFinite(factor) && factor > 0) {
      amount += row.amount * factor
    } else {
      canAverage = false
    }
    volume += row.volume * 100
    result.push(canAverage && volume > 0 ? amount / volume : null)
  }
  return result
}

function generateFullDayTimes(): string[] {
  const times: string[] = []
  for (let hour = 9; hour <= 11; hour++) {
    const startMinute = hour === 9 ? 30 : 0
    const endMinute = hour === 11 ? 30 : 59
    for (let minute = startMinute; minute <= endMinute; minute++) {
      times.push(`${String(hour).padStart(2, '0')}:${String(minute).padStart(2, '0')}`)
    }
  }
  for (let hour = 13; hour <= 15; hour++) {
    const endMinute = hour === 15 ? 0 : 59
    for (let minute = 0; minute <= endMinute; minute++) {
      times.push(`${String(hour).padStart(2, '0')}:${String(minute).padStart(2, '0')}`)
    }
  }
  return times
}

export const FULL_DAY_TIMES = generateFullDayTimes()

function isValidPrice(v: number | null | undefined): v is number {
  return typeof v === 'number' && Number.isFinite(v) && v > 0
}

export function getLimitPrices(prevClose: number, priceLimit?: PriceLimitInfo, assetType?: string): {
  limitUp: number      // 涨停价 (四舍五入)
  limitDown: number    // 跌停价 (四舍五入)
  upPct: number        // 实际涨停幅度 (如 9.97)
  downPct: number      // 实际跌停幅度 (如 -9.97)
} {
  const pct = priceLimit && Number.isFinite(priceLimit.rate) ? priceLimit.rate : 0.10
  const rawUp = prevClose * (1 + pct)
  const rawDown = prevClose * (1 - pct)
  // 权威价格优先; 兜底按 ETF 0.001 元、股票 0.01 元的报价单位取整。
  const limitUp = isValidPrice(priceLimit?.limit_up)
    ? priceLimit.limit_up
    : roundPriceToTick(rawUp, assetType)
  const limitDown = isValidPrice(priceLimit?.limit_down)
    ? priceLimit.limit_down
    : roundPriceToTick(rawDown, assetType)
  const upPct = (limitUp - prevClose) / prevClose * 100
  const downPct = (limitDown - prevClose) / prevClose * 100
  return { limitUp, limitDown, upPct, downPct }
}
