// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, expect, it } from 'vitest'
import { buildInfoExtColumnsParam, mergeInfoFields, type ColumnConfig } from '@/lib/stock-info-fields'
import { createComputedColumn } from '@/lib/list-columns'
import { StockInfoBar } from './StockInfoBar'
import { renderComputedCell } from './stock-table/primitives'

let cleanup = async () => {}
afterEach(async () => cleanup())

it('信息条与列表共用合成模板、隐藏列的显示规则及涨跌色，缺值不补零', () => {
  const position: ColumnConfig = {
    id: 'ext:sample:position', source: { type: 'ext', configId: 'sample', fieldName: 'position' },
    label: '名次', visible: false,
  }
  const delta: ColumnConfig = {
    id: 'ext:sample:delta', source: { type: 'ext', configId: 'sample', fieldName: 'delta' },
    label: '名次变化', visible: false,
    displayRule: { expression: '-x', color: 'sign', format: { positive: '↑{n}', negative: '↓{n}' } },
  }
  const combined: ColumnConfig = {
    ...createComputedColumn([], '排名'),
    computedConfig: { template: '{pos} {change}', parts: [
      { alias: 'pos', columnId: position.id, source: position.source },
      { alias: 'change', columnId: delta.id, source: delta.source },
    ] },
  }
  const fields = mergeInfoFields([position, delta, combined])
  expect(buildInfoExtColumnsParam(fields)).toBe('sample.position,sample.delta')
  const rows = [{ date: '2026-12-15', open: 50, high: 51, low: 49, close: 50.29 }]
  for (const [raw, text, color] of [[-38, '↑38', 'text-bull'], [7, '↓7', 'text-bear'], [0, '0', ''], [null, '—', '']] as const) {
    const ext = { sample__position: 213, sample__delta: raw }
    const host = document.createElement('div')
    host.innerHTML = renderToStaticMarkup(<>
      <StockInfoBar symbol="601689.SH" rows={rows} fields={fields} stockInfo={{ ext }} />
      <table><tbody><tr>{renderComputedCell(ext, combined, fields)}</tr></tbody></table>
    </>)
    const info = host.firstElementChild!
    const cell = host.querySelector('td')!
    expect(info.textContent).toContain(`排名 213 ${text}`)
    expect(info.textContent).not.toContain('名次变化')
    expect([...info.querySelectorAll('span')].find(s => s.innerHTML === cell.innerHTML)).toBeDefined()
    expect(cell.lastElementChild?.className).toBe(color)
  }
})

it('信息条显示规则可单独使用，合成列按配置读取内置字段和财报', () => {
  const fields: ColumnConfig[] = [
    { id: 'builtin:open', source: { type: 'builtin', key: 'open' }, visible: true, label: '开盘',
      displayRule: { expression: 'x*2', format: { positive: '+{n}' } } },
    { ...createComputedColumn([], '对比'), computedConfig: {
      template: '{a} / {b}', parts: [
        { alias: 'a', columnId: 'builtin:open', source: { type: 'builtin', key: 'open' } },
        { alias: 'b', columnId: 'builtin:eps', source: { type: 'builtin', key: 'eps' } },
      ],
    } },
  ]
  const host = document.createElement('div')
  host.innerHTML = renderToStaticMarkup(<StockInfoBar symbol="600000.SH" fields={fields}
    rows={[{ date: '2026-12-15', open: 5, high: 5, low: 5, close: 5 }]}
    financialMetrics={{ period_end: '2026-09-30', eps_basic: 0.5 }} />)
  expect(host.textContent).toContain('开盘 +10')
  expect(host.textContent).toContain('对比 +10 / 0.50')
})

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
