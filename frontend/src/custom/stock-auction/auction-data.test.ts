import { expect, it } from 'vitest'
import type { ExtDataConfig, ExtDataField } from '@/lib/api'
import { auctionRows, auctionSources } from './auction-data'

function table(id: string, fields: ExtDataField[], changes: Partial<ExtDataConfig> = {}): ExtDataConfig {
  return {
    id, label: id, mode: 'timeseries', fields, created_at: '', updated_at: '',
    latest_sync_date: '2026-12-07 20:00:00', date_range: ['2026-12-03', '2026-12-04'],
    pull: { url: '', method: 'GET', schedule_minutes: 10, enabled: false, response_path: '', time_field: 'ts' },
    ...changes,
  }
}

const field = (name: string, label = name): ExtDataField => ({ name, label, dtype: 'float' })

it('沿用已绑定字段，自动识别过程盘和常见竞价字段，跳过无时间列的表', () => {
  const auctionFields = [field('auction_price', '竞价价格(元)'), field('auction_volume', '竞价量(手)')]
  const rows = auctionSources([
    table('preview', auctionFields, { pull: null }),
    table('snapshot', auctionFields, { mode: 'snapshot' }),
    table('tdx', [...auctionFields, field('series_price'), field('series_volume', '竞价过程匹配量（手）'), field('auction_unmatched')]),
    table('ordinary', [field('series_price'), field('series_volume')]),
    table('auction', auctionFields),
    table('bound', [field('p'), field('m', '买卖匹配量(股)')]),
  ], [{ enabled: true, configId: 'bound', priceField: 'p', matchField: 'm' }])
  expect(rows.map(row => row.id)).toEqual(['bound', 'auction', 'tdx'])
  expect(rows[0]).toMatchObject({ config: { priceField: 'p', matchField: 'm' }, metrics: ['price', 'match'], units: { match: '股' } })
  expect(rows[1]).toMatchObject({
    latestDate: '2026-12-04', config: { priceField: 'auction_price', matchField: 'auction_volume' }, units: { price: '元', match: '手' },
  })
  expect(rows[2]).toMatchObject({
    config: { priceField: 'series_price', matchField: 'series_volume', unmatchedField: 'auction_unmatched' },
    metrics: ['price', 'unmatched', 'match'],
  })
})

it('按秒对齐同一张表的价格和数量，缺失留空，保留 09:25 分钟内的归档', () => {
  expect(auctionRows({
    price: [['09:25:34', 9.5], ['09:15:01', 0], ['09:20:00', 9.3], ['09:26:00', 9.7], ['09:19:60', 9.99]],
    match: [['09:20:00', 0], ['09:21:30', 100], ['09:25:34', 120], ['09:26:00', 200]],
    unmatched: [['09:21:30', -34], ['09:20:00', 12], ['09:25:34', Number.NaN]],
  })).toEqual([
    { time: 300, price: 9.3, match: 0, unmatched: 12 },
    { time: 390, match: 100, unmatched: -34 },
    { time: 634, price: 9.5, match: 120 },
  ])
})
