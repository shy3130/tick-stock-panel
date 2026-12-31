// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { expect, it, vi } from 'vitest'
import { finalizeFrontendExtensions } from '@/extensions/registry'
import type { CapabilityMatrix, CapabilityRoute, DataSourcesResponse, PluginDataSourceItem } from '@/lib/api'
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

it.each([
  { state: 'serving', selected: true, available: true, chip: '正在提供', detail: '服务中' },
  { state: 'missing key', selected: true, available: false, chip: '当前无法提供', detail: '未就绪' },
  { state: 'reset', selected: false, available: true, chip: '已适配', detail: '已适配' },
])('shows actual auction service status on the card and details after $state', async ({ selected, available, chip, detail }) => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  finalizeFrontendExtensions(new Set())
  const demo: PluginDataSourceItem = {
    name: 'demo_source', display_name: 'DemoTest', datasets: ['auction_process', 'auction_match'],
    origin: 'external', runtime: 'none', available, status: available ? '已就绪' : '待配置 API Key',
    description: '', install_hint: '', api_key_env: 'SYNTHETIC_TEST_KEY',
  }
  const legacy: PluginDataSourceItem = {
    name: 'legacy_source', display_name: 'LegacyTest', datasets: ['realtime'],
    runtime: 'none', available: true, status: '已就绪', description: '', install_hint: '',
  }
  const candidate = { name: demo.name, display: demo.display_name, kind: 'plugin' as const,
    available, status: demo.status }
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } })
  client.setQueryData<CapabilityMatrix>(QK.capabilityMatrix, {
    capabilities: [
      { ...capability('auction_process', '竞价过程', 'never'), field: 'auction_process_data_provider',
        current: selected ? demo.name : 'tickflow', effective: selected ? demo.name : 'tickflow',
        usable: selected && available, candidates: available ? [candidate] : [], pending: available ? [] : [candidate] },
      { ...capability('auction_match', '竞价撮合', 'never'), field: 'auction_match_data_provider',
        current: selected ? demo.name : 'tickflow', effective: selected ? demo.name : 'tickflow',
        usable: selected && available, candidates: available ? [candidate] : [], pending: available ? [] : [candidate] },
      { ...capability('realtime', '实时行情', 'starter'), field: 'realtime_data_provider',
        effective: legacy.name, usable: true,
        candidates: [{ name: legacy.name, display: legacy.display_name, kind: 'plugin', available: true, status: legacy.status }] },
    ],
  })
  client.setQueryData<DataSourcesResponse>(QK.dataSources, {
    builtin: [], plugins: [demo, legacy], custom: [], errors: [], config_dir: '',
  })
  client.setQueryData(QK.preferences, {})
  client.setQueryData(QK.capabilities, { capabilities: {} })
  client.setQueryData(QK.settings, {})
  const node = document.createElement('div')
  const root = createRoot(node)
  try {
    await act(async () => root.render(<QueryClientProvider client={client}>
      <SettingsDataSourcesPanel />
    </QueryClientProvider>))
    const demoLabel = [...node.querySelectorAll('span.flex-1')].find(element => element.textContent === demo.display_name)
    const card = demoLabel?.parentElement?.parentElement
    expect(card?.querySelector(`[title="${chip}「竞价过程」"]`)?.textContent).toBe('竞价过程')
    expect(card?.querySelector(`[title="${chip}「竞价撮合」"]`)?.textContent).toBe('竞价撮合')
    expect(card?.textContent?.includes('服务中 2 项能力')).toBe(selected && available)
    expect(node.textContent).toContain('服务中 1 项能力')

    await act(async () => card?.click())
    await vi.waitFor(() => {
      const panel = [...node.querySelectorAll('section')].find(section => section.querySelector('h3')?.textContent === demo.display_name)
      expect(panel?.textContent).toContain(`竞价过程${detail}`)
      expect(panel?.textContent).toContain(`竞价撮合${detail}`)
    })
  } finally {
    await act(async () => root.unmount())
    client.clear()
  }
})
