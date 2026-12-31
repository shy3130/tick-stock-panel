import { describe, expect, it } from 'vitest'
import type { CapabilityRoute, ProviderField } from '@/lib/api'
import { DEFAULT_ROUTING, buildProviderRouting } from '@/lib/provider-routing'

/** 与后端能力注册表同形的路由能力 (id = 数据集名, field = 偏好字段)。 */
const CAPS: Pick<CapabilityRoute, 'id' | 'field'>[] = [
  { id: 'daily', field: 'daily_data_provider' },
  { id: 'instruments', field: 'instruments_data_provider' },
  { id: 'adj_factor', field: 'adj_factor_provider' },
  { id: 'realtime', field: 'realtime_data_provider' },
  { id: 'minute', field: 'minute_data_provider' },
  { id: 'depth5', field: 'depth5_data_provider' },
  { id: 'financial', field: 'financial_data_provider' },
  { id: 'full_minute', field: 'full_minute_data_provider' },
  { id: 'auction_process', field: 'auction_process_data_provider' },
  { id: 'auction_match', field: 'auction_match_data_provider' },
]

const ALL_FIELDS: ProviderField[] = [
  'daily_data_provider',
  'instruments_data_provider',
  'adj_factor_provider',
  'realtime_data_provider',
  'minute_data_provider',
  'depth5_data_provider',
  'financial_data_provider',
  'full_minute_data_provider',
  'auction_process_data_provider',
  'auction_match_data_provider',
]

const DEMO = 'demo_source'

describe('buildProviderRouting', () => {
  it('一键切换到仅实时源时显式重置两项竞价路由', () => {
    const routing = buildProviderRouting('other_source', ['realtime'], CAPS)
    expect(JSON.parse(JSON.stringify(routing))).toEqual({
      ...DEFAULT_ROUTING,
      realtime_data_provider: 'other_source',
      auction_process_data_provider: 'tickflow',
      auction_match_data_provider: 'tickflow',
    })
  })

  it('独立路由两项竞价能力', () => {
    const routing = buildProviderRouting(DEMO, ['auction_match'], CAPS)
    expect(routing.auction_process_data_provider).toBe('tickflow')
    expect(routing.auction_match_data_provider).toBe(DEMO)
  })

  it('接管声明过的全部能力, 包括 depth5 与 full_minute', () => {
    const routing = buildProviderRouting(
      DEMO,
      ['realtime', 'depth5', 'daily', 'minute', 'full_minute'],
      CAPS,
    )
    expect(routing.daily_data_provider).toBe(DEMO)
    expect(routing.realtime_data_provider).toBe(DEMO)
    expect(routing.minute_data_provider).toBe(DEMO)
    expect(routing.depth5_data_provider).toBe(DEMO)
    expect(routing.full_minute_data_provider).toBe(DEMO)
  })

  it('未声明的能力回落默认源, 不残留上一个数据源', () => {
    const routing = buildProviderRouting(
      DEMO,
      ['realtime', 'depth5', 'daily', 'minute', 'full_minute'],
      CAPS,
    )
    expect(routing.adj_factor_provider).toBe('tickflow')
    expect(routing.financial_data_provider).toBe('tickflow')
  })

  it('每个可路由字段都被覆盖 (防止再漏能力)', () => {
    const routing = buildProviderRouting(DEMO, [], CAPS)
    for (const field of ALL_FIELDS) {
      expect(routing[field], `missing field ${field}`).toBeDefined()
    }
  })

  it('切换源时旧源的能力全部被覆盖', () => {
    // 声明 6 项 (无 financial) 的源
    const routing = buildProviderRouting(
      DEMO,
      ['realtime', 'depth5', 'daily', 'adj_factor', 'minute', 'full_minute'],
      CAPS,
    )
    expect(routing.adj_factor_provider).toBe(DEMO)
    expect(routing.financial_data_provider).toBe('tickflow')
    expect(Object.keys(routing).sort()).toEqual([...ALL_FIELDS].sort())
  })

  it('能力矩阵未加载时 fail-closed 抛错', () => {
    expect(() => buildProviderRouting(DEMO, ['daily'], [])).toThrow(/能力矩阵未加载/)
  })

  it('不可路由能力 (field=null) 被跳过', () => {
    const routing = buildProviderRouting(DEMO, ['daily'], [
      { id: 'daily', field: 'daily_data_provider' },
      { id: 'tickflow_only', field: null },
    ])
    expect(routing.daily_data_provider).toBe(DEMO)
    expect(Object.keys(routing).sort()).toEqual([...ALL_FIELDS].sort())
  })

  it('默认路由覆盖全部字段且均为 tickflow', () => {
    expect(Object.keys(DEFAULT_ROUTING).sort()).toEqual([...ALL_FIELDS].sort())
    expect(new Set(Object.values(DEFAULT_ROUTING))).toEqual(new Set(['tickflow']))
    // 恢复默认必须带上标的维表字段, 否则保存接口只更新收到的字段, 旧维表源会被保留
    expect(DEFAULT_ROUTING.instruments_data_provider).toBe('tickflow')
  })

  it('恢复默认把标的维表重置为默认源', () => {
    // 「恢复默认」= 提交 DEFAULT_ROUTING 全量字段
    const payload = { ...DEFAULT_ROUTING }
    expect(Object.keys(payload)).toContain('instruments_data_provider')
    expect(payload.instruments_data_provider).toBe('tickflow')
  })

  it('一键套用仅声明日K的源: 维表回到默认源', () => {
    const routing = buildProviderRouting(DEMO, ['daily'], CAPS)
    expect(routing.daily_data_provider).toBe(DEMO)
    // 只声明 daily 的源不接管维表 → 维表必须回到 tickflow, 不能残留上一个数据源
    expect(routing.instruments_data_provider).toBe('tickflow')
    expect(Object.keys(routing)).toContain('instruments_data_provider')
  })

  it('声明了 instruments 的源会接管标的维表', () => {
    const routing = buildProviderRouting(DEMO, ['daily', 'instruments'], CAPS)
    expect(routing.daily_data_provider).toBe(DEMO)
    expect(routing.instruments_data_provider).toBe(DEMO)
  })
})
