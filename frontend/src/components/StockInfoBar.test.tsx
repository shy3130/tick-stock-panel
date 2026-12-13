// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { afterEach, expect, it } from 'vitest'
import { StockInfoBar } from './StockInfoBar'

let cleanup = async () => {}
afterEach(async () => cleanup())

it('详情报价及开高低按资产精度显示, 涨跌幅仍为两位', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const host = document.createElement('div')
  const root = createRoot(host)
  cleanup = async () => { await act(async () => root.unmount()) }
  const props = { symbol: '159558.SZ',
    rows: [{ date: '2026-11-04', open: 0.750, high: 0.755, low: 0.747, close: 0.752 },
      { date: '2026-11-05', open: 0.751, high: 0.828, low: 0.747, close: 0.827 }],
    fields: ['open', 'high', 'low'].map(key => ({ id: `builtin:${key}`, source: { type: 'builtin' as const, key }, label: key, visible: true })),
  }
  await act(async () => root.render(<StockInfoBar {...props} assetType="etf" />))
  for (const value of ['0.827', '+0.075', '+9.97%', '0.751', '0.828', '0.747']) expect(host.textContent).toContain(value)
  await act(async () => root.render(<StockInfoBar {...props} assetType="stock" />))
  expect(host.textContent).toContain('0.83')
  expect(host.textContent).not.toContain('0.827')
})

it('历史回看时 PE/PB 按不复权原始价计算且 PE 提示非严格 TTM 口径', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const host = document.createElement('div')
  const root = createRoot(host)
  cleanup = async () => { await act(async () => root.unmount()) }
  await act(async () => root.render(
    <StockInfoBar
      symbol="600000.SH"
      freshness={{ state: 'historical', as_of: '2025-05-06' } as any}
      rows={[{ date: '2025-05-06', open: 5, high: 5, low: 5, close: 5, raw_close: 10 }]}
      financialMetrics={{ symbol: '600000.SH', period_end: '2025-03-31', eps_basic: 0.5, bps: 2.5 } as any}
      fields={[
        { id: 'builtin:pe_ttm', source: { type: 'builtin', key: 'pe_ttm' }, label: 'PE', visible: true },
        { id: 'builtin:pb', source: { type: 'builtin', key: 'pb' }, label: 'PB', visible: true },
      ]}
    />,
  ))
  // 10 / 0.5 = 20.00, 10 / 2.5 = 4.00 (而非前复权 close=5 算出的 10.00 / 2.00)
  expect(host.textContent).toContain('PE 20.00')
  expect(host.textContent).toContain('PB 4.00')
  const peSpan = [...host.querySelectorAll('span')].find(el => el.textContent?.includes('PE 20.00'))
  expect(peSpan?.getAttribute('title')).toContain('非严格 TTM')
})
