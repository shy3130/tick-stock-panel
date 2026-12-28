// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { expect, it, vi } from 'vitest'
import { api, type FactorLibraryItem } from '@/lib/api'
import { FactorLibrary } from './FactorLibrary'

it('数据就绪筛选与生命周期独立，旧版缺字段保留未知状态', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const host = document.createElement('div')
  const root = createRoot(host)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const factors = [
    { id: 'roe_latest', label: '净资产收益率', data_ready: false, data_hint: '缺少财务数据', status: null },
    { id: 'uf_ready', label: '动量', data_ready: true, status: 'watch' },
    { id: 'old', label: '旧因子', status: null },
  ].map(item => ({ ...item, group: '测试', kind: 'base', asset_types: ['stock'] })) as FactorLibraryItem[]
  const fetch = vi.spyOn(api, 'factorLibrary').mockResolvedValue({ factors })
  try {
    await act(async () => root.render(
      <QueryClientProvider client={client}><FactorLibrary onInspect={vi.fn()} /></QueryClientProvider>,
    ))
    await act(async () => { await new Promise(r => setTimeout(r, 20)) })
    expect(host.textContent).toContain('数据状态未知')
    expect(host.textContent).toContain('缺少财务数据')
    const select = host.querySelector<HTMLSelectElement>('select[aria-label="数据就绪状态"]')!
    const choose = (value: string) => act(() => {
      select.value = value
      select.dispatchEvent(new Event('change', { bubbles: true }))
    })
    await choose('missing')
    expect(host.textContent).toContain('净资产收益率')
    expect(host.textContent).not.toContain('动量')
    expect(host.textContent).not.toContain('旧因子')
    await choose('ready')
    expect(host.textContent).toContain('动量')
    expect(host.textContent).not.toContain('净资产收益率')
    const lifecycle = host.querySelector<HTMLSelectElement>('select[aria-label="生命周期状态"]')!
    await act(() => {
      lifecycle.value = 'builtin'
      lifecycle.dispatchEvent(new Event('change', { bubbles: true }))
    })
    expect(host.textContent).not.toContain('动量')
    await choose('missing')
    expect(host.textContent).toContain('净资产收益率')
  } finally {
    act(() => root.unmount())
    client.clear()
    fetch.mockRestore()
  }
})
