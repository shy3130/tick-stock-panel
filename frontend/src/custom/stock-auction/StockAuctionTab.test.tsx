// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { api, type ExtDataConfig } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import StockAuctionTab from './StockAuctionTab'

const chart = vi.hoisted(() => ({
  setOption: vi.fn(), resize: vi.fn(), dispose: vi.fn(), isDisposed: () => false, on: vi.fn(), off: vi.fn(),
}))
vi.mock('echarts', () => ({ init: () => chart, getInstanceByDom: () => chart }))
vi.mock('@/lib/theme', () => ({ useChartTheme: () => ({}) }))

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
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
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
  vi.unstubAllGlobals()
  vi.clearAllMocks()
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
  expect(host.querySelector('[role="img"]')).toBeNull()
  const select = host.querySelector('select')!
  expect(select.value).toBe('preferred')
  await act(async () => {
    select.value = 'secondary'
    select.dispatchEvent(new Event('change', { bubbles: true }))
  })
  await waitForText('19,533 手')
  expect(host.textContent).toContain('8.48 元')
  expect(host.querySelector('[role="img"]')).not.toBeNull()
  for (const id of ['preferred', 'secondary']) {
    for (const field of ['auction_price', 'auction_volume']) {
      expect(series).toHaveBeenCalledWith(id, field, historicalDate, [symbol], undefined, 'intraday')
    }
  }
  expect(series).toHaveBeenCalledTimes(4)
})

it('移到量柱时联动同秒原始读数，移出恢复末笔，不把缺失值补成零', async () => {
  const table = makeTable('secondary')
  table.fields.push({ name: 'auction_unmatched', dtype: 'int', label: '未匹配量（股）' })
  const values: Record<string, number[]> = {
    auction_price: [10, 10.1, 10.2, 10.3], auction_volume: [0, 30, 50, 60], auction_unmatched: [-4, 0, 11],
  }
  vi.spyOn(api, 'extDataSeries').mockImplementation(async (config_id, field) => ({
    config_id, field, date: historicalDate, items: {
      [symbol]: values[field].map((v, i): [string, number] => [`09:20:0${i}`, v]),
    },
  }))
  await render([table])
  await waitForText('末笔 09:20:03')
  const move = chart.on.mock.calls.find(([name]) => name === 'updateAxisPointer')?.[1]
  expect(move).toBeDefined()
  const readings = () => Array.from(host.querySelectorAll('dd'), el => el.textContent)
  const matchColor = () => host.querySelectorAll('dd')[2].classList
  expect(readings()).toContain('—')
  await act(async () => move({ dataIndex: 0 }))
  expect(host.querySelector('time')?.textContent).toBe('09:20:00')
  expect(readings()).toEqual(expect.arrayContaining(['10.00 元', '0 手', '-4 股']))
  expect(matchColor()).toContain('dark:text-bear')
  await act(async () => move({ dataIndex: 1 }))
  expect(readings()).toContain('0 股')
  expect(matchColor()).toContain('text-foreground')
  await act(async () => move({ dataIndex: 2 }))
  expect(readings()).toContain('+11 股')
  expect(matchColor()).toContain('dark:text-bull')
  await act(async () => move({}))
  expect(host.textContent).toContain('末笔 09:20:03')
  expect(readings()).toContain('—')
  expect(matchColor()).toContain('text-foreground')

  await act(async () => {
    host.querySelector('summary')!.click()
    await new Promise(resolve => setTimeout(resolve, 0))
  })
  const cells = host.querySelectorAll('tbody tr td:nth-child(3)')
  expect(Array.from(cells, cell => cell.textContent)).toEqual(['-4 股', '0 股', '+11 股', '—'])
  expect(cells[0].classList).toContain('dark:text-bear')
  expect(cells[2].classList).toContain('dark:text-bull')
  const matches = host.querySelectorAll('tbody tr td:nth-child(4)')
  expect(matches[0].classList).toContain('dark:text-bear')
  expect(matches[2].classList).toContain('dark:text-bull')
  expect(matches[3].classList).toContain('text-foreground')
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
