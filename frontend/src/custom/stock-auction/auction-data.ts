import type { ExtDataConfig } from '@/lib/api'
import type { MiniIntradayAuctionSeries } from '@/components/stock-table/MiniIntraday'
import { auctionVolumeTone } from '@/lib/intraday-chart'
import type { IntradayAuctionConfig } from '@/lib/list-columns'

// 读数、图层和明细统一按竞价图从上到下的顺序排列。
const METRICS = ['price', 'unmatched', 'match'] as const
export type AuctionMetric = typeof METRICS[number]
export type AuctionRow = { time: number } & Partial<Record<AuctionMetric, number>>
export const AUCTION_LABELS: Record<AuctionMetric, string> = { price: '竞价价格', match: '匹配量', unmatched: '未匹配量' }

export interface AuctionSource {
  id: string
  label: string
  latestDate: string | null
  config: IntradayAuctionConfig
  metrics: AuctionMetric[]
  units: Partial<Record<AuctionMetric, string>>
}

function latestDate(table: ExtDataConfig) {
  // latest_sync_date 是文件写入时间，历史回填时可能与交易日不同。
  return table.date_range?.at(-1) ?? table.plate?.date ?? null
}

function sourceFor(table: ExtDataConfig, config: IntradayAuctionConfig): AuctionSource {
  const fields = { price: config.priceField, match: config.matchField, unmatched: config.unmatchedField }
  const metrics = METRICS.filter(metric => !!fields[metric])
  const units: AuctionSource['units'] = {}
  for (const metric of metrics) {
    const label = table.fields.find(field => field.name === fields[metric])?.label
    const unit = label?.match(/[（(]\s*(元|手|股)[），),\s]/)?.[1]
    if (unit) units[metric] = unit
  }
  return { id: table.id, label: table.label, latestDate: latestDate(table), config, metrics, units }
}

export function auctionSources(tables: ExtDataConfig[], bindings: (IntradayAuctionConfig | null)[]): AuctionSource[] {
  const eligible = tables.filter(table => table.mode === 'timeseries' && !table.market_level && table.pull?.time_field)
  const sources = new Map<string, AuctionSource>()
  for (const config of bindings) {
    if (!config?.enabled || !config.configId || !config.priceField || sources.has(config.configId)) continue
    const table = eligible.find(item => item.id === config.configId)
    if (table) sources.set(table.id, sourceFor(table, config))
  }

  eligible.sort((a, b) => (latestDate(b) ?? '').localeCompare(latestDate(a) ?? '')
    || (b.plate?.plates ?? 0) - (a.plate?.plates ?? 0)
    || a.label.localeCompare(b.label, 'zh-CN'))
  for (const table of eligible) {
    if (sources.has(table.id)) continue
    const numbers = new Set(table.fields.filter(field => field.dtype === 'float' || field.dtype === 'int').map(field => field.name))
    const auction = numbers.has('auction_price') || numbers.has('auction_unmatched')
    // 通达信表同时有过程盘和正式盘字段，过程价格只与过程匹配量成对读取。
    const process = auction && numbers.has('series_price') && numbers.has('series_volume')
    if (!process && !numbers.has('auction_price')) continue
    sources.set(table.id, sourceFor(table, {
      enabled: true,
      configId: table.id,
      priceField: process ? 'series_price' : 'auction_price',
      matchField: process ? 'series_volume' : numbers.has('auction_volume') ? 'auction_volume' : undefined,
      unmatchedField: numbers.has('auction_unmatched') ? 'auction_unmatched' : undefined,
    }))
  }
  return [...sources.values()]
}

export const AUCTION_START = 9 * 3600 + 15 * 60
export const AUCTION_SPAN = 10 * 60

export function auctionRows(series?: MiniIntradayAuctionSeries): AuctionRow[] {
  const rows = new Map<number, AuctionRow>()
  for (const metric of METRICS) {
    for (const [clock, value] of series?.[metric] ?? []) {
      const parts = /^(\d{1,2}):([0-5]\d)(?::([0-5]\d))?$/.exec(clock)
      if (!parts || !Number.isFinite(value) || (metric === 'price' && value <= 0) || (metric === 'match' && value < 0)) continue
      const time = Number(parts[1]) * 3600 + Number(parts[2]) * 60 + Number(parts[3] ?? 0) - AUCTION_START
      // 有的数据源在 09:25 撮合后的同一分钟内才落下定型值，保留它的实际时间。
      if (time < 0 || time >= AUCTION_SPAN + 60) continue
      const row = rows.get(time) ?? { time }
      row[metric] = value
      rows.set(time, row)
    }
  }
  return [...rows.values()].sort((a, b) => a.time - b.time)
}

export function auctionClock(time: number, seconds = true): string {
  const total = AUCTION_START + time
  const h = Math.floor(total / 3600)
  const m = Math.floor(total / 60) % 60
  const s = total % 60
  const items = seconds ? [h, m, s] : [h, m]
  return items.map(value => String(value).padStart(2, '0')).join(':')
}

const quantityFormat = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 })

const VOLUME_TEXT = {
  up: 'text-red-700 dark:text-bull',
  down: 'text-green-700 dark:text-bear',
  flat: 'text-foreground',
}

export function volumeTextClass(row: AuctionRow, metric: AuctionMetric): string {
  if (row[metric] === undefined) return 'text-muted'
  return metric === 'price' ? '' : VOLUME_TEXT[auctionVolumeTone(row.unmatched)]
}

export function auctionValue(metric: AuctionMetric, value: number | undefined, units: AuctionSource['units']): string {
  if (value === undefined) return '—'
  const number = metric === 'price' ? value.toFixed(2) : quantityFormat.format(value)
  return `${metric === 'unmatched' && value > 0 ? '+' : ''}${number}${units[metric] ? ` ${units[metric]}` : ''}`
}
