// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { expect, it } from 'vitest'
import { finalizeFrontendExtensions } from '@/extensions/registry'
import type { CapabilityMatrix, CapabilityRoute, DataSourcesResponse } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { SettingsDataSourcesPanel } from './DataSources'

const tickflow = { name: 'tickflow', display: 'TickFlow', kind: 'builtin', available: true, status: 'ok' } as const

function capability(id: string, label: string, tf_tier: string, tf_available = false): CapabilityRoute {
  return {
    id, label, tf_tier, tf_available, usable: tf_available, desc: '', field: null,
    default: 'tickflow', current: 'tickflow', effective: 'tickflow',
    current_display: 'TickFlow', effective_display: 'TickFlow',
    candidates: tf_available ? [tickflow] : [], pending: [],
  }
}

it('marks plugin-only auction capabilities as unsupported without changing ordinary TickFlow tiers', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  finalizeFrontendExtensions(new Set())
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } })
  client.setQueryData<CapabilityMatrix>(QK.capabilityMatrix, {
    tickflow_tier: 'starter',
    capabilities: [
      capability('daily', '日K', 'none', true),
      capability('minute', '分钟K', 'pro'),
      capability('auction_process', '竞价过程', 'never'),
      capability('auction_match', '竞价撮合', 'never'),
    ],
  })
  client.setQueryData<DataSourcesResponse>(QK.dataSources, {
    builtin: [{ name: 'tickflow', display_name: 'TickFlow', datasets: ['daily', 'minute'] }],
    plugins: [], custom: [], errors: [], config_dir: '',
  })
  client.setQueryData(QK.preferences, {})
  client.setQueryData(QK.capabilities, { label: 'Starter', capabilities: {} })
  client.setQueryData(QK.settings, {})
  const node = document.createElement('div')
  const root = createRoot(node)

  try {
    await act(async () => root.render(<QueryClientProvider client={client}>
      <SettingsDataSourcesPanel />
    </QueryClientProvider>))
    const detail = [...node.querySelectorAll('section')].find(section => section.querySelector('h2')?.textContent === 'TickFlow')
    expect(detail?.textContent).toContain('竞价过程不提供')
    expect(detail?.textContent).toContain('竞价撮合不提供')
    expect(detail?.textContent).toContain('日K全档位可用')
    expect(detail?.textContent).toContain('分钟Kpro+未解锁')
    const titles = [...node.querySelectorAll('[title]')].map(element => element.getAttribute('title'))
    expect(titles.some(title => title?.includes('never'))).toBe(false)
    const lockedChips = [...node.querySelectorAll('svg.lucide-lock')].map(icon => icon.parentElement?.textContent)
    expect(lockedChips).toContain('分钟')
    expect(lockedChips).not.toContain('auction_process')
    expect(lockedChips).not.toContain('auction_match')
  } finally {
    await act(async () => root.unmount())
    client.clear()
  }
})
