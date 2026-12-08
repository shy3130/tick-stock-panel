// @vitest-environment jsdom
import { afterEach, beforeEach, expect, test, vi } from 'vitest'

vi.mock('./taskRegistry', () => ({
  fetchRunningTask: vi.fn().mockResolvedValue(null),
  reportTaskFinished: vi.fn(),
  reportTaskRunning: vi.fn(),
}))

class FakeEventSource {
  onerror: (() => void) | null = null
  onmessage: (() => void) | null = null
  close = vi.fn()
  addEventListener = vi.fn()
  constructor(public url: string) {}
}

let fetchMock: ReturnType<typeof vi.fn>

beforeEach(() => {
  fetchMock = vi.fn().mockResolvedValue(new Response(null, { status: 200 }))
  vi.stubGlobal('fetch', fetchMock)
  vi.stubGlobal('EventSource', FakeEventSource)
  localStorage.clear()
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.resetModules()
})

async function startAndReadQuery(extra: Record<string, unknown>): Promise<URLSearchParams> {
  const { startBacktest } = await import('./backtestTask')
  startBacktest({ strategy_id: 's1', position_sizing: 'policy', ...extra })
  await vi.waitFor(() => expect(fetchMock).toHaveBeenCalled())
  const probeUrl = String(fetchMock.mock.calls[0][0])
  expect(probeUrl.startsWith('/api/backtest/strategy/stream?')).toBe(true)
  return new URLSearchParams(probeUrl.split('?')[1])
}

test('SSE 回测请求携带 position_policy 与非空 position_policy_params', async () => {
  const qs = await startAndReadQuery({
    position_policy: 'up_demo',
    position_policy_params: { cluster_n: 10, iso_scale: 0.6 },
  })
  expect(qs.get('position_policy')).toBe('up_demo')
  expect(JSON.parse(qs.get('position_policy_params') ?? '{}')).toEqual({ cluster_n: 10, iso_scale: 0.6 })
})

test('空的 position_policy_params 不写入查询串', async () => {
  const qs = await startAndReadQuery({ position_policy: 'up_demo', position_policy_params: {} })
  expect(qs.get('position_policy')).toBe('up_demo')
  expect(qs.has('position_policy_params')).toBe(false)
})

test('未选择仓位策略时不携带仓位策略字段', async () => {
  const qs = await startAndReadQuery({ position_sizing: 'equal' })
  expect(qs.has('position_policy')).toBe(false)
  expect(qs.has('position_policy_params')).toBe(false)
})
