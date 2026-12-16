import { cnToday, klineDateRange } from '@/lib/kline'
import type { StockPreviewPeriodsPref } from '@/lib/api'

export type PeriodFamily = 'intraday' | 'minute' | 'daily_plus'
export type SideIntradayMode = 'daily_only' | 'always' | 'off'
export type PeriodUnit = 'intraday' | 'minute' | 'day' | 'week' | 'month' | 'quarter' | 'year'

export type CustomPeriodDef = StockPreviewPeriodsPref['custom'][number]
export type StockPreviewPeriodsConfig = Required<StockPreviewPeriodsPref>

export interface ChartPeriodSpec {
  id: string
  label: string
  family: PeriodFamily
  unit: PeriodUnit
  multiplier: number
  /** 通达信 PERIOD 编号: 0=1分, 1=5分, 2=15分, 3=30分, 4=60分, 5=日, 6=周, 7=月, 8=多分钟, 9=多日, 10=季, 11=年 */
  tdxPeriodCode: number
  requiresMinuteCap: boolean
  builtin: boolean
}

export interface RangePreset {
  label: string
  months: number
}

export const BUILTIN_PERIODS: readonly ChartPeriodSpec[] = [
  { id: 'daily', label: '日', family: 'daily_plus', unit: 'day', multiplier: 1, tdxPeriodCode: 5, requiresMinuteCap: false, builtin: true },
  { id: 'intraday', label: '分时', family: 'intraday', unit: 'intraday', multiplier: 1, tdxPeriodCode: 0, requiresMinuteCap: true, builtin: true },
  { id: 'weekly', label: '周', family: 'daily_plus', unit: 'week', multiplier: 1, tdxPeriodCode: 6, requiresMinuteCap: false, builtin: true },
  { id: 'monthly', label: '月', family: 'daily_plus', unit: 'month', multiplier: 1, tdxPeriodCode: 7, requiresMinuteCap: false, builtin: true },
  { id: 'quarterly', label: '季', family: 'daily_plus', unit: 'quarter', multiplier: 1, tdxPeriodCode: 10, requiresMinuteCap: false, builtin: true },
  { id: 'yearly', label: '年', family: 'daily_plus', unit: 'year', multiplier: 1, tdxPeriodCode: 11, requiresMinuteCap: false, builtin: true },
  { id: 'm1', label: '1分', family: 'minute', unit: 'minute', multiplier: 1, tdxPeriodCode: 0, requiresMinuteCap: true, builtin: true },
  { id: 'm5', label: '5分', family: 'minute', unit: 'minute', multiplier: 5, tdxPeriodCode: 1, requiresMinuteCap: true, builtin: true },
  { id: 'm15', label: '15分', family: 'minute', unit: 'minute', multiplier: 15, tdxPeriodCode: 2, requiresMinuteCap: true, builtin: true },
  { id: 'm30', label: '30分', family: 'minute', unit: 'minute', multiplier: 30, tdxPeriodCode: 3, requiresMinuteCap: true, builtin: true },
  { id: 'm60', label: '60分', family: 'minute', unit: 'minute', multiplier: 60, tdxPeriodCode: 4, requiresMinuteCap: true, builtin: true },
]

export const DEFAULT_STOCK_PREVIEW_PERIODS: StockPreviewPeriodsConfig = {
  default_period: 'daily',
  pinned: ['daily', 'intraday'],
  menu: ['weekly', 'monthly', 'm15', 'm60'],
  custom: [],
  side_intraday: 'daily_only',
  side_panel: 'intraday',
  side_indicator_mode: 'compact',
  side_auto_pairs: {},
}

const BUILTIN_MAP = new Map(BUILTIN_PERIODS.map(p => [p.id, p]))
const BUILTIN_MINUTE_MULTIPLIERS = new Set([5, 15, 30, 60])
const EXTENSION_PANEL_ID = /^extension:[a-z0-9]+(?:[._-][a-z0-9]+)*$/

export function buildCustomPeriodDef(
  unit: 'day' | 'minute',
  multiplier: number,
  label?: string,
): CustomPeriodDef | { error: string } {
  if (!Number.isSafeInteger(multiplier)) {
    return { error: '周期倍数必须为整数' }
  }
  if (unit === 'day' && (multiplier < 2 || multiplier > 120)) {
    return { error: '自定义日周期必须在 2~120 交易日之间' }
  }
  if (unit === 'minute') {
    if (multiplier < 2 || multiplier > 240) {
      return { error: '自定义分钟周期必须在 2~240 分钟之间' }
    }
    if (BUILTIN_MINUTE_MULTIPLIERS.has(multiplier)) {
      return { error: `${multiplier}分已为内置周期，请直接在周期管理中启用` }
    }
  }
  const id = `custom:${multiplier}${unit === 'day' ? 'd' : 'm'}`
  const defaultLabel = unit === 'day' ? `${multiplier}日` : `${multiplier}分`
  const cleanedLabel = (label ?? '').trim() || defaultLabel
  if (cleanedLabel.length > 16) {
    return { error: '周期名称不能超过 16 个字符' }
  }
  return { id, unit, multiplier, label: cleanedLabel }
}

export function customDefToSpec(def: CustomPeriodDef): ChartPeriodSpec {
  const isDay = def.unit === 'day'
  return {
    id: def.id,
    label: def.label,
    family: isDay ? 'daily_plus' : 'minute',
    unit: isDay ? 'day' : 'minute',
    multiplier: def.multiplier,
    tdxPeriodCode: isDay ? 9 : 8,
    requiresMinuteCap: !isDay,
    builtin: false,
  }
}

export function normalizeStockPreviewPeriods(
  raw?: Partial<StockPreviewPeriodsConfig> | null,
): StockPreviewPeriodsConfig {
  if (!raw || typeof raw !== 'object') {
    return {
      ...DEFAULT_STOCK_PREVIEW_PERIODS,
      pinned: [...DEFAULT_STOCK_PREVIEW_PERIODS.pinned],
      menu: [...DEFAULT_STOCK_PREVIEW_PERIODS.menu],
      custom: [],
      side_auto_pairs: {},
    }
  }

  const custom: CustomPeriodDef[] = []
  const customIds = new Set<string>()
  if (Array.isArray(raw.custom)) {
    for (const item of raw.custom.slice(0, 12)) {
      if (!item || (item.unit !== 'day' && item.unit !== 'minute')) continue
      const built = buildCustomPeriodDef(item.unit, item.multiplier, typeof item.label === 'string' ? item.label : undefined)
      if ('error' in built || customIds.has(built.id)) continue
      customIds.add(built.id)
      custom.push(built)
    }
  }

  const valid = new Set<string>([...BUILTIN_MAP.keys(), ...customIds])
  const dedup = (arr: unknown, fallback: string[], allowEmpty: boolean, maxLen: number): string[] => {
    if (!Array.isArray(arr)) return [...fallback]
    const seen = new Set<string>()
    const out: string[] = []
    for (const id of arr) {
      if (typeof id !== 'string' || !valid.has(id) || seen.has(id)) continue
      seen.add(id)
      out.push(id)
      if (out.length >= maxLen) break
    }
    if (!allowEmpty && out.length === 0) return [...fallback]
    return out
  }

  const pinned = dedup(raw.pinned, DEFAULT_STOCK_PREVIEW_PERIODS.pinned, false, 12)
  const pinnedSet = new Set(pinned)
  const menu = dedup(raw.menu, DEFAULT_STOCK_PREVIEW_PERIODS.menu, true, 24).filter(id => !pinnedSet.has(id))
  const defaultPeriod = typeof raw.default_period === 'string' && valid.has(raw.default_period)
    ? raw.default_period
    : DEFAULT_STOCK_PREVIEW_PERIODS.default_period
  const sideIntraday: SideIntradayMode = raw.side_intraday === 'always' || raw.side_intraday === 'off'
    ? raw.side_intraday
    : 'daily_only'
  const sidePanel = typeof raw.side_panel === 'string'
    && (raw.side_panel === 'auto' || valid.has(raw.side_panel) || EXTENSION_PANEL_ID.test(raw.side_panel))
    ? raw.side_panel : 'intraday'
  const sideAutoPairs = Object.fromEntries(
    Object.entries(raw.side_auto_pairs ?? {}).filter(([from, to]) =>
      from !== 'intraday' && from !== to && valid.has(from) && valid.has(to)),
  )

  return {
    default_period: defaultPeriod,
    pinned,
    menu,
    custom,
    side_intraday: sideIntraday,
    side_panel: sidePanel,
    side_indicator_mode: raw.side_indicator_mode === 'custom' ? 'custom' : 'compact',
    side_auto_pairs: sideAutoPairs,
  }
}

export function resolveSidePanel(
  config: StockPreviewPeriodsConfig,
  primary: ChartPeriodSpec,
  extensionIds: readonly string[],
  minuteUsable: boolean,
): string {
  const selected = config.side_panel
  if (selected.startsWith('extension:')) {
    return extensionIds.includes(selected.slice('extension:'.length)) ? selected : 'intraday'
  }
  if (selected !== 'auto' && selected !== primary.id) return selected

  let paired: string
  if (primary.family === 'minute') paired = primary.multiplier >= 30 ? 'm15' : 'intraday'
  else if (primary.id === 'daily') paired = 'intraday'
  else if (primary.unit === 'week' || primary.unit === 'day') paired = 'daily'
  else paired = 'weekly'

  for (const id of [config.side_auto_pairs[primary.id], paired, 'intraday', 'daily', 'weekly']) {
    if (id && id !== primary.id && (minuteUsable || !findPeriodSpec(config, id).requiresMinuteCap)) return id
  }
  return 'daily'
}

export function listPeriodSpecs(config: StockPreviewPeriodsConfig): ChartPeriodSpec[] {
  return [...BUILTIN_PERIODS, ...config.custom.map(customDefToSpec)]
}

export function findPeriodSpec(
  config: StockPreviewPeriodsConfig,
  id: string,
  tempCustom?: CustomPeriodDef | null,
): ChartPeriodSpec {
  const builtin = BUILTIN_MAP.get(id)
  if (builtin) return builtin
  const custom = config.custom.find(c => c.id === id)
  if (custom) return customDefToSpec(custom)
  if (tempCustom?.id === id) return customDefToSpec(tempCustom)
  return BUILTIN_PERIODS[0]
}

export function rangePresetsForPeriod(spec: ChartPeriodSpec): RangePreset[] {
  if (spec.unit === 'day' && spec.multiplier === 1) {
    return [
      { label: '半年', months: 6 },
      { label: '1年', months: 12 },
      { label: '3年', months: 36 },
    ]
  }
  if (spec.unit === 'day' && spec.multiplier > 1) {
    return [
      { label: '1年', months: 12 },
      { label: '3年', months: 36 },
      { label: '5年', months: 60 },
    ]
  }
  if (spec.unit === 'week') {
    return [
      { label: '1年', months: 12 },
      { label: '3年', months: 36 },
      { label: '5年', months: 60 },
    ]
  }
  return [
    { label: '5年', months: 60 },
    { label: '10年', months: 120 },
    { label: '15年', months: 180 },
  ]
}

export function defaultDateRangeForPeriod(
  spec: ChartPeriodSpec,
  today = cnToday(),
  visibleBars = 60,
  strategyDate?: string,
): { start: string; end: string } {
  let months = 6
  if (spec.unit === 'week') months = 60
  else if (spec.unit === 'month' || spec.unit === 'quarter' || spec.unit === 'year') months = 180
  else if (spec.unit === 'day' && spec.multiplier > 1) {
    months = Math.min(120, Math.max(24, Math.ceil((visibleBars * spec.multiplier * 2.5) / 21)))
  }

  let range = klineDateRange(months, today)
  if (spec.unit === 'day' && spec.multiplier > 1) {
    // 自定义 N 日按自然年首个交易日重置分桶，起点对齐到年份首日，避免切换区间导致历史分桶漂移。
    range = { start: `${range.start.slice(0, 4)}-01-01`, end: range.end }
  }
  if (strategyDate && strategyDate <= range.start) {
    const buffered = klineDateRange(1, strategyDate).start
    range = {
      start: spec.unit === 'day' && spec.multiplier > 1 ? `${buffered.slice(0, 4)}-01-01` : buffered,
      end: range.end,
    }
  }
  return range
}

export function minuteLookbackDaysForPeriod(spec: ChartPeriodSpec, maxHistoryDays: number | null): number {
  const desired = spec.multiplier <= 1 ? 5 : spec.multiplier <= 5 ? 10 : 20
  if (maxHistoryDays == null) return desired
  return Math.max(1, Math.min(desired, maxHistoryDays))
}
