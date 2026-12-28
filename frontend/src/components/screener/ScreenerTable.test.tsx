// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { afterEach, expect, it, vi } from 'vitest'
import type { ColumnConfig, ExtColumnDisplayConfig } from '@/lib/list-columns'
import { ScreenerTable } from './ScreenerTable'

vi.mock('@/components/DimensionMembersDialog', () => ({ DimensionMembersDialog: () => null, dimensionKindForSourceField: () => null }))
vi.mock('@/lib/theme', () => ({ useTheme: () => 'dark' }))

afterEach(() => { vi.unstubAllGlobals() })

function renderSymbol(stage?: string, activeStrategy: string | null = 'example', expired = false) {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const host = document.createElement('div')
  const root = createRoot(host)
  act(() => root.render(
    <ScreenerTable
      rows={[{ symbol: '000001.SZ', name: '示例股票', strategy_stage: stage, _expired: expired }]}
      columns={[{ id: 'builtin:symbol', label: '标的', visible: true, source: { type: 'builtin', key: 'symbol' } }]}
      activeStrategy={activeStrategy} strategyIdToName={{}} symbolStrategyMap={new Map()}
      watchlistSet={new Set(['000001.SZ'])} watchlistPending={false}
      onPreview={vi.fn()} onAddToWatchlist={vi.fn()} onRemoveFromWatchlist={vi.fn()}
    />,
  ))
  const label = host.querySelector('tbody td')!.textContent
  act(() => root.unmount())
  return label
}

it('labels each current strategy result without changing the stock name', () => {
  for (const stage of ['观察', '确认']) {
    const cell = renderSymbol(stage)
    expect(cell).toContain('示例股票')
    expect(cell).toContain(stage)
  }
})

it('omits stage labels on ordinary rows, merged results and expired hits', () => {
  expect(renderSymbol()).not.toMatch(/观察|确认|undefined/)
  expect(renderSymbol('确认', null)).not.toContain('确认')
  expect(renderSymbol('观察', 'example', true)).not.toContain('观察')
})

it('扩展柱状图只按列配置分色，同名列相互独立，错误色值按方向回退', () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const host = document.createElement('div')
  const root = createRoot(host)
  const bar = (fieldName: string, label: string, config?: Partial<ExtColumnDisplayConfig>) => ({
    id: `ext:metrics:${fieldName}`, label, visible: true, source: { type: 'ext', configId: 'metrics', fieldName },
    extDisplay: { displayMode: 'text', snapshotRender: 'bar', ...config },
  } satisfies ColumnConfig)
  const columns = [
    bar('delta', '偏差值', { barColorMode: 'sign' }),
    bar('change', '变化值'),
    bar('offset', '偏差值', { barColorMode: 'single' }),
    bar('ratio', '变化率', { barColorMode: 'sign', barColors: { positive: '#ff8800', negative: 'url(#bad)' } }),
  ]
  const points: [string, number][] = [['d1', 10], ['d2', -5]]
  const extSeriesData = Object.fromEntries(columns.map(({ source }) => [
    `${source.configId}.${source.fieldName}`, { '000001.SZ': points },
  ]))
  act(() => root.render(
    <ScreenerTable
      rows={[{ symbol: '000001.SZ' }]} columns={columns}
      extSeriesData={extSeriesData}
      activeStrategy="example" strategyIdToName={{}} symbolStrategyMap={new Map()}
      watchlistSet={new Set()} watchlistPending={false}
      onPreview={vi.fn()} onAddToWatchlist={vi.fn()} onRemoveFromWatchlist={vi.fn()}
    />,
  ))
  const fills = [...host.querySelectorAll('tbody td')].map(td => [...td.querySelectorAll('rect')].map(r => r.getAttribute('fill')))
  act(() => root.unmount())
  expect(fills).toEqual([
    ['#C74040', '#2D9B65'], ['#C74040', '#2D9B65'],
    ['currentColor', 'currentColor'], ['#ff8800', '#2D9B65'],
  ])
})
