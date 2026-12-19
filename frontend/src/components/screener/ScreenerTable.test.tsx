// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { afterEach, expect, it, vi } from 'vitest'
import { ScreenerTable } from './ScreenerTable'

vi.mock('@/components/DimensionMembersDialog', () => ({ DimensionMembersDialog: () => null }))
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
