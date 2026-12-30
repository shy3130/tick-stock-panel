// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest'
import { startBacktest, stopBacktest, tryReconnect } from './backtestTask'
import { strategyResultCandidate } from '@/pages/backtest/researchCandidates'
import type { StrategyBacktestResult } from './api'

vi.mock('./taskRegistry', () => ({
  fetchRunningTask: vi.fn(), reportTaskFinished: vi.fn(), reportTaskRunning: vi.fn(),
}))

afterEach(() => {
  localStorage.clear()
  vi.unstubAllGlobals()
})

const config = {
  strategy_id: 'test', mode: 'position' as const, position_sizing: 'policy' as const,
  position_policy: 'up_custom', position_policy_params: { scale: 0.4, floor: 0, enabled: false, name: '小盘 & A+B' },
}

it('预检、事件流、重连和取消共用完整的仓位策略参数', async () => {
  const requests = vi.fn(async (_url: string, _init?: RequestInit) => ({ ok: true }))
  const streams: string[] = []
  vi.stubGlobal('fetch', requests)
  vi.stubGlobal('EventSource', class {
    constructor(url: string) { streams.push(url) }
    addEventListener() {}
    close() {}
  })
  startBacktest(config)
  await Promise.resolve()
  const qs = localStorage.getItem('backtest_reconnect')!
  const url = '/api/backtest/strategy/stream?' + qs
  expect(tryReconnect()).toBe(true)
  await Promise.resolve()
  await stopBacktest()
  expect(requests.mock.calls.map(([u]) => u)).toEqual([url, url, '/api/backtest/strategy/cancel'])
  expect(streams).toEqual([url, url])
  expect(JSON.parse(String(requests.mock.calls.at(-1)?.[1]?.body)).qs).toBe(qs)
  const query = new URLSearchParams(qs)
  expect(query.get('position_policy')).toBe(config.position_policy)
  expect(JSON.parse(query.get('position_policy_params')!)).toEqual(config.position_policy_params)
})

it('保存候选保留引擎返回的仓位策略和生效参数', () => {
  const candidate = strategyResultCandidate({ config, stats: {} } as unknown as StrategyBacktestResult)
  expect(candidate.config).toEqual(config)
})
