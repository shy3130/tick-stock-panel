import { describe, expect, it } from 'vitest'
import {
  BUILTIN_PERIODS,
  DEFAULT_STOCK_PREVIEW_PERIODS,
  buildCustomPeriodDef,
  defaultDateRangeForPeriod,
  findPeriodSpec,
  listPeriodSpecs,
  minuteLookbackDaysForPeriod,
  normalizeStockPreviewPeriods,
  rangePresetsForPeriod,
  resolveSidePanel,
} from './kline-periods'

describe('kline-periods', () => {
  it('正常化空/缺失/损坏配置时回到极简默认并过滤非法项', () => {
    expect(normalizeStockPreviewPeriods()).toEqual(DEFAULT_STOCK_PREVIEW_PERIODS)
    expect(normalizeStockPreviewPeriods({
      default_period: 'nonexistent',
      pinned: [],
      menu: ['daily', 'weekly', 'unknown'],
      custom: [
        { id: 'custom:1d', unit: 'day', multiplier: 1, label: '1日' },
        { id: 'custom:15m', unit: 'minute', multiplier: 15, label: '15分' },
        { id: 'custom:3d', unit: 'day', multiplier: 3, label: '三日' },
      ],
      side_intraday: 'invalid' as any,
    })).toEqual({
      default_period: 'daily',
      pinned: ['daily', 'intraday'],
      menu: ['weekly'],
      custom: [{ id: 'custom:3d', unit: 'day', multiplier: 3, label: '三日' }],
      side_intraday: 'daily_only',
      side_panel: 'intraday',
      side_indicator_mode: 'compact',
      side_auto_pairs: {},
    })
  })

  it('按主图周期解析自动配对，并避开同周期和不可用的分钟数据', () => {
    const config = normalizeStockPreviewPeriods({
      side_panel: 'auto',
      custom: [{ id: 'custom:3d', unit: 'day', multiplier: 3, label: '三日' }],
      side_auto_pairs: { monthly: 'custom:3d', daily: 'daily', m60: 'missing' },
    })
    const resolve = (main: string, minuteUsable = true) =>
      resolveSidePanel(config, findPeriodSpec(config, main), [], minuteUsable)
    expect(config.side_auto_pairs).toEqual({ monthly: 'custom:3d' })
    expect(resolve('daily')).toBe('intraday')
    expect(resolve('daily', false)).toBe('weekly')
    expect(resolve('weekly')).toBe('daily')
    expect(resolve('yearly')).toBe('weekly')
    expect(resolve('monthly')).toBe('custom:3d')
    expect(resolve('m60')).toBe('m15')
    expect(resolve('m5')).toBe('intraday')
    expect(resolve('custom:3d')).toBe('daily')
  })

  it('保留未安装扩展的偏好，显示分时兜底，并避免固定周期与主图重复', () => {
    const config = normalizeStockPreviewPeriods({ side_panel: 'extension:research', side_indicator_mode: 'custom' })
    const main = findPeriodSpec(config, 'daily')
    expect(config.side_indicator_mode).toBe('custom')
    expect(resolveSidePanel(config, main, [], true)).toBe('intraday')
    expect(resolveSidePanel(config, main, ['research'], true)).toBe('extension:research')
    expect(resolveSidePanel({ ...config, side_panel: 'daily' }, main, [], true)).toBe('intraday')
    expect(normalizeStockPreviewPeriods({ side_panel: 'custom:99d' }).side_panel).toBe('intraday')
  })

  it('pinned 与 menu 去重，自定义周期可通过 findPeriodSpec / listPeriodSpecs 解析', () => {
    const cfg = normalizeStockPreviewPeriods({
      default_period: 'custom:3d',
      pinned: ['daily', 'weekly', 'daily'],
      menu: ['weekly', 'custom:3d', 'm60'],
      custom: [{ id: 'custom:3d', unit: 'day', multiplier: 3, label: '3日' }],
      side_intraday: 'always',
    })
    expect(cfg.pinned).toEqual(['daily', 'weekly'])
    expect(cfg.menu).toEqual(['custom:3d', 'm60'])
    const spec = findPeriodSpec(cfg, 'custom:3d')
    expect(spec.tdxPeriodCode).toBe(9)
    expect(spec.requiresMinuteCap).toBe(false)
    expect(listPeriodSpecs(cfg).length).toBe(BUILTIN_PERIODS.length + 1)
    const temp = { id: 'custom:7d', unit: 'day' as const, multiplier: 7, label: '7日' }
    expect(findPeriodSpec(cfg, 'custom:7d', temp).label).toBe('7日')
    expect(findPeriodSpec(cfg, 'missing', temp).id).toBe('daily')
  })

  it('校验自定义周期边界（日 2~120、分 2~240 且不重复内置分钟）', () => {
    expect(buildCustomPeriodDef('day', 1)).toHaveProperty('error')
    expect(buildCustomPeriodDef('day', 121)).toHaveProperty('error')
    expect(buildCustomPeriodDef('minute', 15)).toHaveProperty('error')
    expect(buildCustomPeriodDef('minute', 241)).toHaveProperty('error')
    expect(buildCustomPeriodDef('day', 3)).toEqual({
      id: 'custom:3d',
      unit: 'day',
      multiplier: 3,
      label: '3日',
    })
    expect(buildCustomPeriodDef('minute', 90, '90分线')).toEqual({
      id: 'custom:90m',
      unit: 'minute',
      multiplier: 90,
      label: '90分线',
    })
  })

  it('各周期默认拉取区间与自然年起点对齐（自定义 N 日防漂移）', () => {
    const cfg = normalizeStockPreviewPeriods({
      custom: [{ id: 'custom:3d', unit: 'day', multiplier: 3, label: '3日' }],
    })
    const daily = findPeriodSpec(cfg, 'daily')
    const weekly = findPeriodSpec(cfg, 'weekly')
    const monthly = findPeriodSpec(cfg, 'monthly')
    const custom3d = findPeriodSpec(cfg, 'custom:3d')

    expect(defaultDateRangeForPeriod(daily, '2026-12-09', 60)).toEqual({ start: '2026-06-09', end: '2026-12-09' })
    expect(defaultDateRangeForPeriod(weekly, '2026-12-09', 60)).toEqual({ start: '2021-12-09', end: '2026-12-09' })
    expect(defaultDateRangeForPeriod(monthly, '2026-12-09', 60)).toEqual({ start: '2011-12-09', end: '2026-12-09' })
    const multiRange = defaultDateRangeForPeriod(custom3d, '2026-12-09', 60)
    expect(multiRange.start.endsWith('-01-01')).toBe(true)
    expect(multiRange.end).toBe('2026-12-09')

    expect(rangePresetsForPeriod(weekly).map(p => p.label)).toEqual(['1年', '3年', '5年'])
    const m1 = findPeriodSpec(cfg, 'm1')
    expect(m1.label).toBe('1分')
    expect(m1.tdxPeriodCode).toBe(0)
    expect(minuteLookbackDaysForPeriod(m1, null)).toBe(5)
    expect(minuteLookbackDaysForPeriod(m1, 3)).toBe(3)
    expect(minuteLookbackDaysForPeriod(findPeriodSpec(cfg, 'm15'), 5)).toBe(5)
    expect(minuteLookbackDaysForPeriod(findPeriodSpec(cfg, 'm60'), null)).toBe(20)
  })
})
