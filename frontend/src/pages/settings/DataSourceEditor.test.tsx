// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { expect, test, vi } from 'vitest'
import type { CustomSourceConfig } from '@/lib/api'
import { DataSourceEditor } from './DataSourceEditor'

const api = vi.hoisted(() => ({
  saveDataSource: vi.fn(),
  dataSource: vi.fn(),
  testDataSource: vi.fn(),
}))
vi.mock('@/lib/api', () => ({ api }))
vi.mock('@/components/Toast', () => ({ toast: vi.fn() }))

test('selects and saves the factor profile independently from daily bars', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const factorProfile = 'cn.equity.ex-factor.events.v1'
  const initial: CustomSourceConfig = {
    name: 'dividends', display_name: '事件源', auth: { type: 'none' },
    datasets: {
      daily: { url: '/bars', method: 'GET', response_path: 'rows', field_map: {}, asset_type_param: 'kind',
        research_profile: 'cn.equity.regular.raw.lot100.v1' },
      adj_factor: { url: '/events', method: 'GET', response_path: 'rows', asset_type_param: 'asset',
        field_map: { code: 'symbol', date: 'trade_date', ratio: 'ex_factor', status: 'event_status' } },
    },
  }
  api.saveDataSource.mockResolvedValue({})
  api.dataSource.mockImplementation(async () => api.saveDataSource.mock.lastCall?.[0] ?? initial)
  const node = document.createElement('div')
  const root = createRoot(node)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const onSaved = vi.fn()
  try {
    await act(async () => root.render(<QueryClientProvider client={client}>
      <DataSourceEditor existingName={initial.name} initial={initial} activeName=""
        onActivate={vi.fn()} onCancel={vi.fn()} onSaved={onSaved} />
    </QueryClientProvider>))
    const buttons = () => [...node.querySelectorAll('button')]
    await act(async () => buttons().find(b => b.textContent?.startsWith('除权因子'))!.click())
    const select = await vi.waitFor(() => {
      const field = node.querySelector<HTMLSelectElement>('select[aria-label="除权因子研究口径"]')
      expect(field).toBeTruthy()
      return field!
    })
    expect(select.value).toBe('')
    await act(async () => {
      select.value = factorProfile
      select.dispatchEvent(new Event('change', { bubbles: true }))
    })
    await act(async () => buttons().find(b => b.textContent === '保存')!.click())
    await vi.waitFor(() => expect(onSaved).toHaveBeenCalledOnce())
    const saved: CustomSourceConfig = api.saveDataSource.mock.lastCall![0]
    expect(saved.datasets.daily).toEqual(initial.datasets.daily)
    expect(saved.datasets.adj_factor).toEqual({ ...initial.datasets.adj_factor, research_profile: factorProfile })
  } finally {
    await act(async () => root.unmount())
    client.clear()
  }
})

function setInputValue(input: HTMLInputElement, value: string) {
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, value)
  input.dispatchEvent(new Event('input', { bubbles: true }))
}

function setSelectValue(select: HTMLSelectElement, value: string) {
  select.value = value
  select.dispatchEvent(new Event('change', { bubbles: true }))
}

test('adds extended instrument and adj_factor mappings, saves, reopens and tests them', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  api.saveDataSource.mockReset()
  api.dataSource.mockReset()
  api.testDataSource.mockReset()
  const initial: CustomSourceConfig = {
    name: 'mapped_source', display_name: '映射源', auth: { type: 'none' },
    datasets: {
      instruments: { url: 'http://example.test/instruments', method: 'GET', response_path: 'data', field_map: {} },
      adj_factor: { url: 'http://example.test/adj_factor', method: 'GET', response_path: 'data', field_map: {} },
    },
  }
  let saved: CustomSourceConfig | null = null
  api.saveDataSource.mockImplementation(async (cfg: CustomSourceConfig) => { saved = cfg; return {} })
  api.dataSource.mockImplementation(async () => saved ?? initial)
  api.testDataSource.mockResolvedValue({ rows: 1, columns: ['symbol', 'total_shares', 'dividend'] })

  const node = document.createElement('div')
  const root = createRoot(node)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const onSaved = vi.fn()
  try {
    await act(async () => root.render(<QueryClientProvider client={client}>
      <DataSourceEditor existingName={initial.name} initial={initial} activeName=""
        onActivate={vi.fn()} onCancel={vi.fn()} onSaved={onSaved} />
    </QueryClientProvider>))
    const buttons = () => [...node.querySelectorAll('button')]
    const targetSelect = (option: string) =>
      [...node.querySelectorAll<HTMLSelectElement>('select')]
        .find(s => [...s.options].some(o => o.value === option))!

    // 个股维表: 下拉补齐后端字段, 新增 total_shares / float_shares 映射
    await act(async () => buttons().find(b => b.textContent?.startsWith('个股维表'))!.click())
    await act(async () => buttons().find(b => b.textContent?.includes('添加映射'))!.click())
    const instSelect = targetSelect('total_shares')
    expect([...instSelect.options].map(o => o.value)).toEqual(expect.arrayContaining([
      'symbol', 'name', 'code', 'exchange', 'region', 'type',
      'listing_date', 'total_shares', 'float_shares', 'tick_size', 'limit_up', 'limit_down', 'limit_date',
    ]))
    await act(async () => setSelectValue(instSelect, 'total_shares'))
    let srcInputs = [...node.querySelectorAll<HTMLInputElement>('input[placeholder="外部字段名"]')]
    await act(async () => setInputValue(srcInputs[srcInputs.length - 1], 'tshare'))
    await act(async () => buttons().find(b => b.textContent?.includes('添加映射'))!.click())
    const selectsAfterAdd = [...node.querySelectorAll<HTMLSelectElement>('select')]
      .filter(s => [...s.options].some(o => o.value === 'float_shares'))
    await act(async () => setSelectValue(selectsAfterAdd[selectsAfterAdd.length - 1], 'float_shares'))
    srcInputs = [...node.querySelectorAll<HTMLInputElement>('input[placeholder="外部字段名"]')]
    await act(async () => setInputValue(srcInputs[srcInputs.length - 1], 'fshare'))

    await act(async () => buttons().find(b => b.textContent?.includes('添加映射'))!.click())
    const dateSelect = [...node.querySelectorAll<HTMLSelectElement>('select')]
      .filter(s => [...s.options].some(o => o.value === 'limit_date')).at(-1)!
    await act(async () => setSelectValue(dateSelect, 'limit_date'))
    const dateInput = dateSelect.parentElement!.querySelector<HTMLInputElement>('input[placeholder="外部字段名"]')!
    await act(async () => setInputValue(dateInput, 'as_of'))

    // 除权因子: 下拉补齐 dividend / bonus 等明细(自动预填三行, 新行在最后)
    await act(async () => buttons().find(b => b.textContent?.startsWith('除权因子'))!.click())
    await act(async () => buttons().find(b => b.textContent?.includes('添加映射'))!.click())
    const adjSelects = [...node.querySelectorAll<HTMLSelectElement>('select')]
      .filter(s => [...s.options].some(o => o.value === 'dividend'))
    const adjSelect = adjSelects[adjSelects.length - 1]
    expect([...adjSelect.options].map(o => o.value)).toEqual(expect.arrayContaining([
      'symbol', 'trade_date', 'ex_factor', 'event_status',
      'dividend', 'bonus', 'allot', 'allot_price', 'prev_close',
    ]))
    await act(async () => setSelectValue(adjSelect, 'dividend'))
    const adjRowInput = adjSelect.parentElement!.querySelector<HTMLInputElement>(
      'input[placeholder="外部字段名"]',
    )!
    await act(async () => setInputValue(adjRowInput, 'div'))

    await act(async () => buttons().find(b => b.textContent === '保存')!.click())
    await vi.waitFor(() => expect(onSaved).toHaveBeenCalledOnce())
    expect(saved!.datasets.instruments.field_map).toEqual({ tshare: 'total_shares', fshare: 'float_shares', as_of: 'limit_date' })
    expect(saved!.datasets.adj_factor.field_map).toEqual({ div: 'dividend' })

    // 重开: 重新挂载并从后端拉配置, 已保存映射仍显示且可试拉
    await act(async () => root.unmount())
    const reopened = createRoot(node)
    api.testDataSource.mockClear()
    await act(async () => reopened.render(<QueryClientProvider client={client}>
      <DataSourceEditor existingName={initial.name} activeName=""
        onActivate={vi.fn()} onCancel={vi.fn()} onSaved={vi.fn()} />
    </QueryClientProvider>))
    await vi.waitFor(() => expect(api.dataSource).toHaveBeenCalled())
    await act(async () => [...node.querySelectorAll('button')]
      .find(b => b.textContent?.startsWith('个股维表'))!.click())
    await vi.waitFor(() => {
      const inputs = [...node.querySelectorAll<HTMLInputElement>('input[placeholder="外部字段名"]')]
      expect(inputs.map(i => i.value)).toEqual(expect.arrayContaining(['tshare', 'fshare', 'as_of']))
    })
    await act(async () => [...node.querySelectorAll('button')]
      .find(b => b.textContent?.startsWith('除权因子'))!.click())
    await vi.waitFor(() => {
      const inputs = [...node.querySelectorAll<HTMLInputElement>('input[placeholder="外部字段名"]')]
      expect(inputs.map(i => i.value)).toEqual(['div'])
    })
    const testButton = [...node.querySelectorAll('button')].find(b => b.textContent === '测试')!
    await act(async () => testButton.click())
    await vi.waitFor(() => expect(api.testDataSource).toHaveBeenCalled())
    const testConfig = api.testDataSource.mock.calls[0][3] as CustomSourceConfig
    expect(testConfig.datasets.adj_factor.field_map).toEqual({ div: 'dividend' })
    await act(async () => reopened.unmount())
  } finally {
    await act(async () => root.unmount())
    client.clear()
  }
})
