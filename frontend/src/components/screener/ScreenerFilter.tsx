import { useMemo } from 'react'
import { X, RotateCcw, Filter, Plus, Check } from 'lucide-react'
import { BOARDS, getBoardType } from '@/lib/board'
import type { ColumnConfig } from '@/lib/list-columns'
import { storage } from '@/lib/storage'
import { GroupedFieldPicker, type FieldPickerGroup } from '@/components/GroupedFieldPicker'

// ===== 筛选类型 =====

export type NumericFilterOp = '<' | '<=' | '>' | '>=' | '==' | '!='
export type StringFilterOp = 'contains' | 'not_contains' | '==' | '!='
export type FilterOp = NumericFilterOp | StringFilterOp

export type FilterFieldSource =
  | { type: 'builtin'; key: string }
  | {
      type: 'ext'
      configId: string
      fieldName: string
      fieldLabel?: string
      tableLabel?: string
      fieldType?: string
    }

export interface ScreenerCondition {
  id: string
  enabled: boolean
  field: FilterFieldSource
  op: FilterOp
  value: string
}

export interface ScreenerFilter {
  boards: string[]                // 板块快捷过滤: 空数组 = 不过滤
  excludeST: boolean              // 是否排除 ST/*ST/退市股
  conditions: ScreenerCondition[] // 自定义条件（多条为「且」关系）
}

export interface ExtFilterTableSchema {
  id: string
  label: string
  mode: string
  market_level?: boolean
  time_field?: string | null
  granularity?: 'intraday' | 'daily' | null
  columns: { name: string; type?: string; dtype?: string; label?: string }[]
}

export const defaultFilter: ScreenerFilter = {
  boards: [],
  excludeST: false,
  conditions: [],
}

// ===== 运算符定义 =====

export const NUMERIC_OPS: { value: NumericFilterOp; label: string }[] = [
  { value: '<',  label: '小于 (<)' },
  { value: '<=', label: '小于等于 (≤)' },
  { value: '>',  label: '大于 (>)' },
  { value: '>=', label: '大于等于 (≥)' },
  { value: '==', label: '等于 (=)' },
  { value: '!=', label: '不等于 (≠)' },
]

export const STRING_OPS: { value: StringFilterOp; label: string }[] = [
  { value: 'contains',     label: '包含' },
  { value: 'not_contains', label: '不包含' },
  { value: '==',           label: '等于' },
  { value: '!=',           label: '不等于' },
]

const VALID_OPS = new Set<string>([
  ...NUMERIC_OPS.map(o => o.value),
  ...STRING_OPS.map(o => o.value),
])

// ===== 内置可过滤字段（单位与展示口径严格对齐） =====

interface BuiltinFilterFieldDef {
  key: string
  label: string
  group: string
  unit?: string
  placeholder?: string
  extract: (r: any) => number | null
}

function finiteNum(v: unknown): number | null {
  if (v == null || v === '') return null
  const n = Number(v)
  return Number.isFinite(n) ? n : null
}

function scaledNum(v: unknown, factor: number): number | null {
  const n = finiteNum(v)
  return n == null ? null : n * factor
}

export const BUILTIN_FILTER_FIELDS: BuiltinFilterFieldDef[] = [
  // 行情
  { key: 'change_pct', label: '涨跌幅', group: '行情', unit: '%', placeholder: '如 3', extract: r => scaledNum(r.change_pct, 100) },
  { key: 'close', label: '现价', group: '行情', unit: '元', placeholder: '如 20', extract: r => finiteNum(r.close) },
  { key: 'momentum_5d', label: '5日涨幅', group: '行情', unit: '%', placeholder: '如 10', extract: r => scaledNum(r.momentum_5d, 100) },
  { key: 'momentum_20d', label: '20日涨幅', group: '行情', unit: '%', placeholder: '如 20', extract: r => scaledNum(r.momentum_20d, 100) },
  { key: 'momentum_60d', label: '60日涨幅', group: '行情', unit: '%', placeholder: '如 30', extract: r => scaledNum(r.momentum_60d, 100) },
  { key: 'consecutive_limit_ups', label: '连板数', group: '行情', unit: '板', placeholder: '如 1', extract: r => finiteNum(r.consecutive_limit_ups) ?? 0 },
  // 成交与规模
  { key: 'amount', label: '成交额', group: '成交与规模', unit: '亿', placeholder: '如 5', extract: r => scaledNum(r.amount, 1e-8) },
  { key: 'turnover_rate', label: '换手率', group: '成交与规模', unit: '%', placeholder: '如 5', extract: r => finiteNum(r.turnover_rate) },
  { key: 'vol_ratio_5d', label: '量比', group: '成交与规模', placeholder: '如 1.5', extract: r => finiteNum(r.vol_ratio_5d) },
  {
    key: 'float_cap', label: '流通市值', group: '成交与规模', unit: '亿', placeholder: '如 100',
    extract: r => {
      const close = finiteNum(r.close)
      const shares = finiteNum(r.float_shares)
      return close != null && shares != null && shares > 0 ? (close * shares) / 1e8 : null
    },
  },
  {
    key: 'market_cap', label: '总市值', group: '成交与规模', unit: '亿', placeholder: '如 200',
    extract: r => {
      const close = finiteNum(r.close)
      const shares = finiteNum(r.total_shares)
      return close != null && shares != null && shares > 0 ? (close * shares) / 1e8 : null
    },
  },
  // 指标与评分
  { key: 'rsi_14', label: 'RSI14', group: '指标与评分', placeholder: '如 60', extract: r => finiteNum(r.rsi_14) },
  { key: 'score', label: '权重', group: '指标与评分', placeholder: '如 0.8', extract: r => finiteNum(r.score) },
]

const BUILTIN_FIELD_MAP = new Map(BUILTIN_FILTER_FIELDS.map(f => [f.key, f]))

const EXCLUDED_EXT_COLS = new Set(['symbol', 'code', 'date', 'available_at'])

export function isStringFieldType(fieldType?: string): boolean {
  if (!fieldType) return false
  const t = fieldType.toLowerCase()
  return ['str', 'string', 'text', 'char', 'varchar', 'utf8', 'date', 'time', 'bool', 'boolean'].some(k => t.includes(k))
}

function resolveExtColumnMeta(
  source: Extract<FilterFieldSource, { type: 'ext' }>,
  extTables?: readonly ExtFilterTableSchema[],
) {
  const table = extTables?.find(t => t.id === source.configId)
  const col = table?.columns.find(c => c.name === source.fieldName)
  return {
    tableLabel: table?.label || source.tableLabel || source.configId,
    fieldLabel: col?.label || source.fieldLabel || source.fieldName,
    fieldType: col?.dtype ?? col?.type ?? source.fieldType,
    existsInSchema: extTables ? Boolean(table && col) : true,
  }
}

export function isStringConditionField(
  field: FilterFieldSource,
  extTables?: readonly ExtFilterTableSchema[],
): boolean {
  if (field.type === 'builtin') return false
  const meta = resolveExtColumnMeta(field, extTables)
  return isStringFieldType(meta.fieldType)
}

export function filterFieldId(field: FilterFieldSource): string {
  return field.type === 'builtin'
    ? `builtin:${field.key}`
    : `ext:${field.configId}:${field.fieldName}`
}

export function filterFieldDisplayLabel(
  field: FilterFieldSource,
  extTables?: readonly ExtFilterTableSchema[],
): string {
  if (field.type === 'builtin') {
    return BUILTIN_FIELD_MAP.get(field.key)?.label ?? field.key
  }
  const meta = resolveExtColumnMeta(field, extTables)
  return `${meta.tableLabel} · ${meta.fieldLabel}`
}

export function filterFieldUnit(field: FilterFieldSource): string | undefined {
  return field.type === 'builtin' ? BUILTIN_FIELD_MAP.get(field.key)?.unit : undefined
}

export function isConditionComplete(
  c: ScreenerCondition,
  extTables?: readonly ExtFilterTableSchema[],
): boolean {
  const trimmed = c.value.trim()
  if (!trimmed) return false
  if (isStringConditionField(c.field, extTables)) return true
  return Number.isFinite(Number(trimmed))
}

export function activeConditions(
  f: ScreenerFilter,
  extTables?: readonly ExtFilterTableSchema[],
): ScreenerCondition[] {
  return f.conditions.filter(c => c.enabled && isConditionComplete(c, extTables))
}

export function filterActive(
  f: ScreenerFilter,
  extTables?: readonly ExtFilterTableSchema[],
): boolean {
  const hasBoard = f.boards.length > 0 && f.boards.length < BOARDS.length
  return hasBoard || f.excludeST || activeConditions(f, extTables).length > 0
}

export function countActiveFilters(
  f: ScreenerFilter,
  extTables?: readonly ExtFilterTableSchema[],
): number {
  let n = activeConditions(f, extTables).length
  if (f.boards.length > 0 && f.boards.length < BOARDS.length) n++
  if (f.excludeST) n++
  return n
}

export function hasAnyFilterConfig(f: ScreenerFilter): boolean {
  return f.boards.length > 0 || f.excludeST || f.conditions.length > 0
}

// ===== 持久化读写（防御损坏或旧版结构） =====

export function loadScreenerFilter(): ScreenerFilter {
  const raw = storage.screenerConditionFilter.get(null) as Partial<ScreenerFilter> | null
  if (!raw || typeof raw !== 'object') return { ...defaultFilter, boards: [], conditions: [] }
  const boards = Array.isArray(raw.boards)
    ? raw.boards.filter((b): b is string => typeof b === 'string' && (BOARDS as readonly string[]).includes(b))
    : []
  const excludeST = raw.excludeST === true
  const conditions: ScreenerCondition[] = Array.isArray(raw.conditions)
    ? raw.conditions
        .filter((c): c is ScreenerCondition => {
          if (!c || typeof c !== 'object') return false
          if (typeof c.id !== 'string' || !c.id) return false
          if (typeof c.op !== 'string' || !VALID_OPS.has(c.op)) return false
          if (typeof c.value !== 'string') return false
          if (!c.field || typeof c.field !== 'object') return false
          if (c.field.type === 'builtin') return typeof c.field.key === 'string' && BUILTIN_FIELD_MAP.has(c.field.key)
          if (c.field.type === 'ext') return typeof c.field.configId === 'string' && typeof c.field.fieldName === 'string'
          return false
        })
        .map(c => ({ ...c, enabled: c.enabled !== false }))
    : []
  return { boards, excludeST, conditions }
}

export function saveScreenerFilter(f: ScreenerFilter): void {
  if (!hasAnyFilterConfig(f)) {
    storage.screenerConditionFilter.remove()
    return
  }
  storage.screenerConditionFilter.set(f)
}

// ===== 扩展字段自动并入 ext_columns =====

/**
 * 将条件过滤中引用的扩展字段并入列表的 ext_columns 请求参数。
 * 即使用户未把某扩展字段加入表格展示列，添加过滤条件后也能自动拉取并即时生效；
 * 若表格列已为同一字段配置了日内取盘时刻 (@HH:MM[:SS])，直接复用避免重复拉取。
 */
export function mergeExtColumnsParam(
  baseExtColumnsParam: string,
  filter: ScreenerFilter,
  columns?: readonly ColumnConfig[],
  extTables?: readonly ExtFilterTableSchema[],
): string {
  const tokens = baseExtColumnsParam ? baseExtColumnsParam.split(',').filter(Boolean) : []
  // base key (configId.fieldName) 去重，保留 baseParam 里已带的 @HH:MM[:SS]
  const seenBase = new Set(tokens.map(t => t.split('@')[0]))

  for (const c of filter.conditions) {
    if (!c.enabled || c.field.type !== 'ext') continue
    const { configId, fieldName } = c.field
    const baseKey = `${configId}.${fieldName}`
    if (seenBase.has(baseKey)) continue
    seenBase.add(baseKey)

    const refCol = columns?.find(
      col => col.source.type === 'ext'
        && col.source.configId === configId
        && col.source.fieldName === fieldName,
    )
    const granularity = refCol?.extDisplay?.seriesGranularity
      ?? extTables?.find(t => t.id === configId)?.granularity
    const at = granularity === 'daily' ? undefined : refCol?.extDisplay?.snapshotAt?.trim()
    tokens.push(`${baseKey}${at ? `@${at}` : ''}`)
  }

  return tokens.join(',')
}

/** 生效条件引用的扩展字段是否尚未出现在当前结果行上（例如刚选完扩展字段、后端投影尚在返回中）。 */
export function hasPendingFilterExtData(
  rows: readonly Record<string, any>[],
  filter: ScreenerFilter,
  extTables?: readonly ExtFilterTableSchema[],
): boolean {
  if (rows.length === 0) return false
  const sample = rows[0]
  for (const c of activeConditions(filter, extTables)) {
    if (c.field.type !== 'ext') continue
    if (extTables) {
      const meta = resolveExtColumnMeta(c.field, extTables)
      if (!meta.existsInSchema) continue
    }
    const colKey = `${c.field.configId}__${c.field.fieldName}`
    if (!(colKey in sample)) return true
  }
  return false
}

// ===== 过滤执行（缺失值严格 fail-closed，绝不兜底成 0） =====

function matchCondition(
  row: Record<string, any>,
  c: ScreenerCondition,
  extTables?: readonly ExtFilterTableSchema[],
): boolean {
  const isStr = isStringConditionField(c.field, extTables)
  if (isStr) {
    const raw = c.field.type === 'ext' ? row[`${c.field.configId}__${c.field.fieldName}`] : null
    if (raw == null) return false
    const text = String(raw)
    const target = c.value.trim()
    switch (c.op) {
      case 'contains':     return text.toLowerCase().includes(target.toLowerCase())
      case 'not_contains': return !text.toLowerCase().includes(target.toLowerCase())
      case '==':           return text === target
      case '!=':           return text !== target
      default:             return false
    }
  }

  const val = c.field.type === 'builtin'
    ? (BUILTIN_FIELD_MAP.get(c.field.key)?.extract(row) ?? null)
    : finiteNum(row[`${c.field.configId}__${c.field.fieldName}`])

  // 缺失/非有限值一律不通过，避免未上榜标的在「人气 < 100」里被误当成 0
  if (val == null) return false
  const target = Number(c.value.trim())
  if (!Number.isFinite(target)) return true

  switch (c.op) {
    case '<':  return val < target
    case '<=': return val <= target
    case '>':  return val > target
    case '>=': return val >= target
    case '==': return val === target
    case '!=': return val !== target
    default:   return false
  }
}

export function applyFilter<T extends Record<string, any>>(
  rows: T[],
  f: ScreenerFilter,
  extTables?: readonly ExtFilterTableSchema[],
): T[] {
  const active = activeConditions(f, extTables)
  const filterBoard = f.boards.length > 0 && f.boards.length < BOARDS.length
  if (!filterBoard && !f.excludeST && active.length === 0) return rows

  return rows.filter(r => {
    if (filterBoard) {
      const board = getBoardType(r.symbol)
      if (!board || !f.boards.includes(board)) return false
    }
    if (f.excludeST && /ST|退/i.test(String(r.name ?? ''))) return false
    for (const cond of active) {
      if (!matchCondition(r, cond, extTables)) return false
    }
    return true
  })
}

// ===== 字段选择弹窗（复用共享 GroupedFieldPicker） =====

interface FieldOption {
  id: string
  label: string
  sublabel?: string
  source: FilterFieldSource
  isString: boolean
  unit?: string
}

interface FieldGroup {
  key: string
  label: string
  badge?: string
  kind: 'ext' | 'builtin'
  options: FieldOption[]
}

function buildFieldGroups(extTables: readonly ExtFilterTableSchema[]): FieldGroup[] {
  const groups: FieldGroup[] = []

  // 1. 扩展数据表（排除市场级表和主键/日期/时间列）
  for (const table of extTables) {
    if (table.market_level) continue
    const options: FieldOption[] = []
    for (const col of table.columns) {
      if (EXCLUDED_EXT_COLS.has(col.name)) continue
      if (table.time_field && col.name === table.time_field) continue
      const ftype = col.dtype ?? col.type
      const label = col.label || col.name
      options.push({
        id: `ext:${table.id}:${col.name}`,
        label,
        sublabel: label !== col.name ? col.name : undefined,
        source: {
          type: 'ext',
          configId: table.id,
          fieldName: col.name,
          fieldLabel: label,
          tableLabel: table.label,
          fieldType: ftype,
        },
        isString: isStringFieldType(ftype),
      })
    }
    if (options.length > 0) {
      groups.push({
        key: `ext:${table.id}`,
        label: table.label,
        badge: table.mode === 'snapshot' ? '快照' : '时序',
        kind: 'ext',
        options,
      })
    }
  }

  // 2. 常用内置指标
  const byGroup = new Map<string, FieldOption[]>()
  for (const f of BUILTIN_FILTER_FIELDS) {
    const arr = byGroup.get(f.group) ?? []
    arr.push({
      id: `builtin:${f.key}`,
      label: f.unit ? `${f.label} (${f.unit})` : f.label,
      source: { type: 'builtin', key: f.key },
      isString: false,
      unit: f.unit,
    })
    byGroup.set(f.group, arr)
  }
  for (const [groupLabel, options] of byGroup) {
    groups.push({
      key: `builtin:${groupLabel}`,
      label: groupLabel,
      kind: 'builtin',
      options,
    })
  }

  return groups
}

function defaultNewField(groups: readonly FieldGroup[]): FilterFieldSource {
  // 优先默认选中首个数值型扩展字段（如人气排名），其次首个扩展字段，最后回退涨跌幅
  const extGroups = groups.filter(g => g.kind === 'ext')
  for (const g of extGroups) {
    const numOpt = g.options.find(o => !o.isString)
    if (numOpt) return numOpt.source
  }
  if (extGroups[0]?.options[0]) return extGroups[0].options[0].source
  return { type: 'builtin', key: 'change_pct' }
}

function genConditionId(): string {
  return `cf_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 7)}`
}

function toPickerGroups(groups: readonly FieldGroup[]): FieldPickerGroup[] {
  return groups.map(g => ({
    key: g.key,
    label: g.label,
    badge: g.badge,
    kind: g.kind,
    options: g.options.map(opt => ({
      id: opt.id,
      label: opt.label,
      sublabel: opt.sublabel,
      typeTag: opt.isString ? '文本' : '数值',
      kind: g.kind,
    })),
  }))
}

function ConditionFieldPicker({
  value,
  groups,
  pickerGroups,
  extTables,
  onChange,
}: {
  value: FilterFieldSource
  groups: readonly FieldGroup[]
  pickerGroups: readonly FieldPickerGroup[]
  extTables?: readonly ExtFilterTableSchema[]
  onChange: (next: FilterFieldSource) => void
}) {
  const sourceById = useMemo(() => {
    const map = new Map<string, FilterFieldSource>()
    for (const g of groups) {
      for (const opt of g.options) map.set(opt.id, opt.source)
    }
    return map
  }, [groups])

  return (
    <GroupedFieldPicker
      selectedId={filterFieldId(value)}
      selectedLabel={filterFieldDisplayLabel(value, extTables)}
      selectedIsExt={value.type === 'ext'}
      groups={pickerGroups}
      title="选择过滤字段"
      onSelect={id => {
        const next = sourceById.get(id)
        if (next) onChange(next)
      }}
    />
  )
}

// ===== 条件过滤面板 =====

export function FilterPanel({
  value,
  onChange,
  onClose,
  onReset,
  extTables = [],
  extSchemaLoading = false,
  extSchemaError = false,
  extDataLoading = false,
}: {
  value: ScreenerFilter
  onChange: (f: ScreenerFilter) => void
  onClose: () => void
  onReset: () => void
  extTables?: readonly ExtFilterTableSchema[]
  extSchemaLoading?: boolean
  extSchemaError?: boolean
  extDataLoading?: boolean
}) {
  const groups = useMemo(() => buildFieldGroups(extTables), [extTables])
  const pickerGroups = useMemo(() => toPickerGroups(groups), [groups])
  const activeCount = countActiveFilters(value, extTables)
  const hasAny = hasAnyFilterConfig(value)

  const toggleBoard = (board: string) => {
    const next = value.boards.includes(board)
      ? value.boards.filter(b => b !== board)
      : [...value.boards, board]
    onChange({ ...value, boards: next })
  }

  const addCondition = () => {
    const field = defaultNewField(groups)
    const isStr = isStringConditionField(field, extTables)
    const next: ScreenerCondition = {
      id: genConditionId(),
      enabled: true,
      field,
      op: isStr ? 'contains' : '<',
      value: '',
    }
    onChange({ ...value, conditions: [...value.conditions, next] })
  }

  const updateCondition = (id: string, patch: Partial<ScreenerCondition>) => {
    onChange({
      ...value,
      conditions: value.conditions.map(c => (c.id === id ? { ...c, ...patch } : c)),
    })
  }

  const changeConditionField = (id: string, nextField: FilterFieldSource) => {
    onChange({
      ...value,
      conditions: value.conditions.map(c => {
        if (c.id !== id) return c
        const wasStr = isStringConditionField(c.field, extTables)
        const nowStr = isStringConditionField(nextField, extTables)
        if (wasStr === nowStr) return { ...c, field: nextField }
        return {
          ...c,
          field: nextField,
          op: nowStr ? 'contains' : '<',
          value: '',
        }
      }),
    })
  }

  const removeCondition = (id: string) => {
    onChange({
      ...value,
      conditions: value.conditions.filter(c => c.id !== id),
    })
  }

  return (
    <div className="rounded-card border border-accent/30 bg-accent/[0.03] p-4 space-y-3">
      {/* 标题栏 */}
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Filter className="h-3.5 w-3.5 text-accent" />
          <span className="text-xs font-medium text-accent">条件过滤</span>
          {activeCount > 0 && (
            <span className="bg-accent/15 text-accent rounded-full px-1.5 h-4 inline-flex items-center text-[10px] font-bold leading-none">
              {activeCount}
            </span>
          )}
          {extDataLoading && (
            <span className="inline-flex items-center gap-1 text-[11px] text-muted">
              <span className="h-2.5 w-2.5 rounded-full border border-accent/40 border-t-accent animate-spin" />
              拉取扩展字段…
            </span>
          )}
        </div>
        <div className="flex items-center gap-1.5">
          <button
            type="button"
            onClick={addCondition}
            className="inline-flex items-center gap-1 px-2 h-6 rounded-btn text-[11px] font-medium
              border border-accent/35 bg-accent/10 text-accent hover:bg-accent/20 transition-colors cursor-pointer"
          >
            <Plus className="h-3 w-3" />
            添加条件
          </button>
          {hasAny && (
            <button
              type="button"
              onClick={onReset}
              title="清空全部过滤条件"
              className="inline-flex items-center gap-1 px-1.5 h-6 rounded text-[11px]
                text-muted hover:text-danger hover:bg-danger/10 transition-colors cursor-pointer"
            >
              <RotateCcw className="h-3 w-3" />
              清空
            </button>
          )}
          <button
            type="button"
            onClick={onClose}
            title="收起条件过滤"
            className="p-1 rounded text-secondary hover:text-foreground hover:bg-elevated transition-colors cursor-pointer"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      </div>

      {/* 板块 + ST 快捷过滤 */}
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="text-[11px] text-secondary shrink-0 w-10">市场</span>
        {BOARDS.map(board => {
          const active = value.boards.includes(board)
          return (
            <button
              key={board}
              type="button"
              onClick={() => toggleBoard(board)}
              className={`px-2 py-0.5 rounded text-[11px] transition-colors cursor-pointer ${
                active
                  ? 'bg-accent/15 text-accent'
                  : 'bg-elevated text-secondary hover:text-foreground hover:bg-elevated/80'
              }`}
            >
              {board}
            </button>
          )
        })}
        <span className="w-px h-4 bg-border mx-1" />
        <button
          type="button"
          onClick={() => onChange({ ...value, excludeST: !value.excludeST })}
          className={`px-2 py-0.5 rounded text-[11px] transition-colors cursor-pointer ${
            value.excludeST
              ? 'bg-accent/15 text-accent'
              : 'bg-elevated text-secondary hover:text-foreground hover:bg-elevated/80'
          }`}
        >
          排除ST
        </button>
      </div>

      {/* 自定义条件列表（扩展数据 + 内置指标，多条为且关系） */}
      <div className="space-y-2 rounded-btn border border-border/70 bg-base/50 p-3">
        {value.conditions.length === 0 ? (
          <div className="flex flex-wrap items-center justify-between gap-2 py-0.5">
            <span className="text-[11px] text-muted">
              暂无自定义条件 — 可添加扩展数据或指标过滤（例如：通达信人气 小于 100、所属概念 包含 算力）
            </span>
            <button
              type="button"
              onClick={addCondition}
              className="inline-flex items-center gap-1 text-[11px] text-accent hover:text-accent/80 cursor-pointer shrink-0"
            >
              <Plus className="h-3 w-3" />
              添加第一条条件
            </button>
          </div>
        ) : (
          value.conditions.map((c, i) => {
            const isStr = isStringConditionField(c.field, extTables)
            const ops = isStr ? STRING_OPS : NUMERIC_OPS
            const unit = filterFieldUnit(c.field)
            const builtinPlaceholder = c.field.type === 'builtin'
              ? BUILTIN_FIELD_MAP.get(c.field.key)?.placeholder
              : undefined
            const dimmed = !c.enabled
            return (
              <div
                key={c.id}
                className={`flex flex-wrap items-center gap-1.5 transition-opacity ${dimmed ? 'opacity-50' : ''}`}
              >
                <span className="text-[10px] text-muted/70 w-5 text-right shrink-0">{i === 0 ? '当' : '且'}</span>
                <button
                  type="button"
                  onClick={() => updateCondition(c.id, { enabled: !c.enabled })}
                  aria-pressed={c.enabled}
                  title={c.enabled ? '点击暂停此条件' : '点击启用此条件'}
                  className={`inline-flex items-center justify-center h-4 w-4 rounded border transition-colors shrink-0 cursor-pointer ${
                    c.enabled
                      ? 'border-accent bg-accent text-white'
                      : 'border-border bg-base text-transparent hover:border-accent/50'
                  }`}
                >
                  <Check className="h-2.5 w-2.5" />
                </button>

                <ConditionFieldPicker
                  value={c.field}
                  groups={groups}
                  pickerGroups={pickerGroups}
                  extTables={extTables}
                  onChange={nextField => changeConditionField(c.id, nextField)}
                />

                <select
                  aria-label={`条件 ${i + 1} 运算符`}
                  value={c.op}
                  onChange={e => updateCondition(c.id, { op: e.target.value as FilterOp })}
                  className="h-7 px-1.5 rounded-btn bg-base border border-border text-[11px] text-foreground focus:outline-none focus:border-accent/50 cursor-pointer"
                >
                  {ops.map(op => (
                    <option key={op.value} value={op.value}>{op.label}</option>
                  ))}
                </select>

                <div className="flex items-center gap-1">
                  <input
                    aria-label={`条件 ${i + 1} 比较值`}
                    type={isStr ? 'text' : 'number'}
                    step={isStr ? undefined : 'any'}
                    value={c.value}
                    onChange={e => updateCondition(c.id, { value: e.target.value })}
                    placeholder={isStr ? '输入关键词，如 AI' : (builtinPlaceholder ?? '如 100')}
                    className={`${isStr ? 'w-36' : 'w-24 font-mono text-center'} h-7 px-2 rounded-btn bg-base border border-border text-[11px] text-foreground focus:outline-none focus:border-accent/50`}
                  />
                  {unit && <span className="text-[10px] text-muted shrink-0">{unit}</span>}
                </div>

                <button
                  type="button"
                  onClick={() => removeCondition(c.id)}
                  aria-label="删除条件"
                  title="删除条件"
                  className="p-1 rounded text-muted hover:text-danger hover:bg-danger/10 transition-colors cursor-pointer"
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              </div>
            )
          })
        )}
      </div>

      {/* 底部提示 */}
      <div className="flex flex-wrap items-center justify-between gap-2 text-[10px] text-muted/75 pl-0.5">
        <span>
          多条件为「且」关系，输入即生效 · 仅过滤当前列表显示与批量加自选（缺失值不通过；需同步回测/监控请在策略设置 → 叠加条件配置）
        </span>
        {extSchemaLoading && <span>正在读取扩展数据字段…</span>}
        {extSchemaError && <span className="text-danger/80">扩展表字段读取失败，内置字段仍可使用</span>}
      </div>
    </div>
  )
}
