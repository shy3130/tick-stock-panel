// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { api, type ExtDataConfig } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import StockAuctionTab from './StockAuctionTab'

vi.mock('./AuctionChart', () => ({ AuctionChart: () => <div data-testid="auction-chart" /> }))

const symbol = '600000.SH'
const historicalDate = '2026-12-04'

function makeTable(id: string): ExtDataConfig {
  return {
    id, label: id, mode: 'timeseries', created_at: '', updated_at: '', date_range: ['2026-12-01', '2026-12-07'],
    pull: { url: '', method: 'GET', response_path: '', schedule_minutes: 10, enabled: false, time_field: 'ts' },
    fields: [
      { name: 'auction_price', dtype: 'float', label: '竞价价（元）' },
      { name: 'auction_volume', dtype: 'int', label: '匹配量（手）' },
    ],
  }
}

let host: HTMLDivElement, root: Root, client: QueryClient

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(QK.stockAuctionBindings, {
    watchlist: null,
    screener: { enabled: true, configId: 'preferred', priceField: 'auction_price', matchField: 'auction_volume' },
  })
})

afterEach(async () => {
  await act(async () => root.unmount())
  client.clear()
  host.remove()
  vi.restoreAllMocks()
})

async function waitForText(text: string) {
  for (let i = 0; i < 20 && !host.textContent?.includes(text); i += 1) {
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 10)) })
  }
  expect(host.textContent).toContain(text)
}

async function render(tables: ExtDataConfig[]) {
  client.setQueryData(QK.extData, { items: tables })
  await act(async () => root.render(<QueryClientProvider client={client}>
    <StockAuctionTab symbol={symbol} name={null} strategyDate={historicalDate} />
  </QueryClientProvider>))
}

it('策略日缺档时保留该日期，手动切换来源仍只读取同一天、同一只股票', async () => {
  const series = vi.spyOn(api, 'extDataSeries').mockImplementation(async (config_id, field, date) => {
    const items: Record<string, [string, number][]> = {}
    if (config_id !== 'preferred') items[symbol] = [['09:25:00', field === 'auction_price' ? 8.48 : 19533]]
    return { config_id, field, date: date ?? null, items }
  })
  await render([makeTable('secondary'), makeTable('preferred')])
  await waitForText(`${historicalDate} 此标的暂无竞价快照`)
  expect(host.querySelector('[data-testid="auction-chart"]')).toBeNull()
  const select = host.querySelector('select')!
  expect(select.value).toBe('preferred')
  await act(async () => {
    select.value = 'secondary'
    select.dispatchEvent(new Event('change', { bubbles: true }))
  })
  await waitForText('19,533 手')
  expect(host.textContent).toContain('8.48 元')
  expect(host.querySelector('[data-testid="auction-chart"]')).not.toBeNull()
  for (const id of ['preferred', 'secondary']) {
    for (const field of ['auction_price', 'auction_volume']) {
      expect(series).toHaveBeenCalledWith(id, field, historicalDate, [symbol], undefined, 'intraday')
    }
  }
  expect(series).toHaveBeenCalledTimes(4)
})

it('读取失败显示重试入口，重试成功后显示快照', async () => {
  const series = vi.spyOn(api, 'extDataSeries').mockRejectedValue(new Error('读表失败'))
  await render([makeTable('preferred')])
  await waitForText('竞价快照加载失败')
  const alert = host.querySelector('[role="alert"]')!
  series.mockImplementation(async (config_id, field) => ({ config_id, field, date: historicalDate, items: { [symbol]: [['09:25:00', 8.48]] } }))
  await act(async () => alert.querySelector('button')!.click())
  await waitForText('末笔 09:25:00')
  expect(host.querySelector('[role="alert"]')).toBeNull()
})
