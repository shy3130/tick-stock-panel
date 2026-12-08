import { expect, test } from 'vitest'
import type { StrategyBacktestResult } from '@/lib/api'
import { strategyResultCandidate } from './researchCandidates'

function result(config: Record<string, unknown>): StrategyBacktestResult {
  return {
    config,
    stats: { total_return: 0.1 },
    strategy_info: { id: 's1', name: '示例策略' },
    elapsed_ms: 12,
  } as unknown as StrategyBacktestResult
}

test('保存回测候选时保留 position_policy 与 position_policy_params', () => {
  const candidate = strategyResultCandidate(
    result({
      strategy_id: 's1',
      position_sizing: 'policy',
      position_policy: 'up_demo',
      position_policy_params: { cluster_n: 10 },
    }),
  )
  expect(candidate.config).toMatchObject({
    position_sizing: 'policy',
    position_policy: 'up_demo',
    position_policy_params: { cluster_n: 10 },
  })
})

test('未使用仓位策略时候选配置不出现这两个字段', () => {
  const candidate = strategyResultCandidate(result({ strategy_id: 's1', position_sizing: 'equal' }))
  expect(candidate.config).not.toHaveProperty('position_policy')
  expect(candidate.config).not.toHaveProperty('position_policy_params')
})
