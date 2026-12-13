import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it } from 'vitest'
import type { ExtDataConfig } from '@/lib/api'
import { ExtDataStatCard } from './ExtDataStatCard'

const timeseries: ExtDataConfig = {
  id: 'opening_auction', label: '集合竞价', mode: 'timeseries', fields: [],
  created_at: '', updated_at: '', date_range: ['2025-12-08', '2026-12-11'],
  latest_sync_date: '2026-06-01 09:30:00',
}

function renderCard(config: ExtDataConfig) {
  return renderToStaticMarkup(
    <QueryClientProvider client={new QueryClient()}>
      <ExtDataStatCard config={config} onDelete={() => {}} deleting={false} />
    </QueryClientProvider>,
  )
}

it('shows the first and last data dates even when the last write is for an earlier day', () => {
  const card = renderCard(timeseries)
  expect(card).toContain('起始日期')
  expect(card).toContain('dateTime="2025-12-08"')
  expect(card).toContain('截至日期')
  expect(card).toContain('dateTime="2026-12-11"')
  expect(card).not.toContain(timeseries.latest_sync_date)
})

it('shows one date when a time series only has one partition', () => {
  const card = renderCard({ ...timeseries, date_range: ['2026-12-11', '2026-12-11'] })
  expect(card).toContain('数据日期')
  expect(card.match(/<time\b/g)).toHaveLength(1)
})

it('shows an empty state when a time series has no history', () => {
  const card = renderCard({ ...timeseries, date_range: null, latest_sync_date: null })
  expect(card).toContain('暂无历史数据')
  expect(card).not.toContain('<time')
})

it('keeps the existing timestamp for snapshots and older responses without date ranges', () => {
  for (const config of [{ ...timeseries, mode: 'snapshot' as const }, { ...timeseries, date_range: undefined }]) {
    const card = renderCard(config)
    expect(card).toContain(timeseries.latest_sync_date)
    expect(card).not.toContain('起始日期')
  }
})
