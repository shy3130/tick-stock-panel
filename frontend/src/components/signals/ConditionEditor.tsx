import { useMemo } from 'react'
import { ArrowRight, Plus, X } from 'lucide-react'
import type { CustomSignalCondition, CustomSignalFieldGroup } from '@/lib/api'
import { GroupedFieldPicker, type FieldPickerGroup, type FieldPickerOption } from '@/components/GroupedFieldPicker'

// 多行「字段 + 运算符 + 值」条件编辑器 (受控), 从自定义信号弹窗提取共用:
//   - 自定义信号 (CustomSignalDialog): 完整形态, 含「前N日」偏移
//   - 策略设置·叠加条件 (StrategySettingsDialog): 支持字段选择 + 偏移
// 条件语义与后端 custom_signals / overlay_filter 同构: 多行 AND、字符串字段
// 仅 contains/==/!=、数值字段六种比较运算符。
export const OP_LABELS: Record<string, string> = { contains: '包含' }

export interface ConditionEditorOptions {
  fields: { key: string; label: string }[]
  groups?: CustomSignalFieldGroup[]
  stringFields: string[]
  operators?: string[]
  stringOperators?: string[]
  maxDays?: number
  /** 隐藏「前N日」偏移控件 (不需要偏移时始终当日值) */
  hideDays?: boolean
}

interface Props {
  conditions: CustomSignalCondition[]
  onChange: (next: CustomSignalCondition[]) => void
  options: ConditionEditorOptions
  /** 行数上限 (后端约束 8) */
  max?: number
  /** 条件区标题 (默认「条件（多条件为「且」关系）」); 传空串隐藏 */
  title?: string
  /** 标题行右侧追加内容 (如 AI 生成按钮), 与内置「添加条件」并排 */
  headerExtra?: React.ReactNode
  /** 允许删到 0 条 (叠加条件默认即空 = 不叠加; 自定义信号至少 1 条, 保持默认 false) */
  allowEmpty?: boolean
}

function isExtFieldKey(key: string): boolean {
  return key.startsWith('ext_')
}

function splitExtLabel(raw: string): { tableLabel: string; fieldLabel: string } {
  const idx = raw.indexOf('·')
  if (idx > 0 && idx < raw.length - 1) {
    return { tableLabel: raw.slice(0, idx).trim(), fieldLabel: raw.slice(idx + 1).trim() }
  }
  return { tableLabel: '扩展数据', fieldLabel: raw }
}

function formatTriggerLabel(key: string, fields: readonly { key: string; label: string }[]): string {
  const raw = fields.find(f => f.key === key)?.label ?? key
  if (isExtFieldKey(key) && raw.includes('·')) {
    const { tableLabel, fieldLabel } = splitExtLabel(raw)
    return `${tableLabel} · ${fieldLabel}`
  }
  return raw
}

/**
 * 将 /api/custom-signals/options 的分组整理为与策略页「条件过滤」一致的分组视图：
 * - 扩展数据字段（数值 + 字符串）按表名合并分组并置顶，带数据库图标与「扩展」标签；
 * - 内置行情/指标/因子分组紧随其后，每项显示类型标签（数值/文本）与字段 key 副标题。
 */
function buildConditionPickerGroups(
  fields: readonly { key: string; label: string }[],
  groups: readonly CustomSignalFieldGroup[] | undefined,
  stringFields: readonly string[],
): FieldPickerGroup[] {
  const strSet = new Set(stringFields)
  const labelMap = new Map(fields.map(f => [f.key, f.label]))

  const normalizeEntry = (entry: string | { key: string; label: string }) =>
    typeof entry === 'string'
      ? { key: entry, label: labelMap.get(entry) ?? entry }
      : entry

  const extByTable = new Map<string, FieldPickerOption[]>()
  const extSeen = new Set<string>()
  const addExtOption = (f: { key: string; label: string }) => {
    if (extSeen.has(f.key)) return
    extSeen.add(f.key)
    const { tableLabel, fieldLabel } = splitExtLabel(f.label)
    const arr = extByTable.get(tableLabel) ?? []
    arr.push({
      id: f.key,
      label: fieldLabel,
      typeTag: strSet.has(f.key) ? '文本' : '数值',
      kind: 'ext',
    })
    extByTable.set(tableLabel, arr)
  }

  const otherGroups: FieldPickerGroup[] = []

  if (groups && groups.length > 0) {
    for (let gi = 0; gi < groups.length; gi++) {
      const g = groups[gi]
      const gKey = g.key ?? `g_${gi}`
      const isExtGroup = gKey === 'factor:扩展数据' || gKey === 'ext_string'
      const regularOptions: FieldPickerOption[] = []

      for (const rawEntry of g.fields as Array<string | { key: string; label: string }>) {
        const f = normalizeEntry(rawEntry)
        if (isExtGroup || isExtFieldKey(f.key)) {
          addExtOption(f)
        } else {
          regularOptions.push({
            id: f.key,
            label: f.label,
            sublabel: f.key !== f.label ? f.key : undefined,
            typeTag: strSet.has(f.key) ? '文本' : '数值',
            kind: 'builtin',
          })
        }
      }

      if (regularOptions.length > 0) {
        otherGroups.push({
          key: gKey,
          label: g.label,
          kind: 'builtin',
          options: regularOptions,
        })
      }
    }
  } else {
    const regularOptions: FieldPickerOption[] = []
    for (const f of fields) {
      if (isExtFieldKey(f.key)) {
        addExtOption(f)
      } else {
        regularOptions.push({
          id: f.key,
          label: f.label,
          sublabel: f.key !== f.label ? f.key : undefined,
          typeTag: strSet.has(f.key) ? '文本' : '数值',
          kind: 'builtin',
        })
      }
    }
    if (regularOptions.length > 0) {
      otherGroups.push({
        key: 'all',
        label: extByTable.size > 0 ? '内置指标' : '',
        kind: 'builtin',
        options: regularOptions,
      })
    }
  }

  const extGroups: FieldPickerGroup[] = [...extByTable.entries()].map(([tableLabel, options]) => ({
    key: `ext:${tableLabel}`,
    label: tableLabel,
    badge: '扩展',
    kind: 'ext',
    options,
  }))

  return [...extGroups, ...otherGroups]
}

export function ConditionEditor({ conditions, onChange, options, max = 8, title, headerExtra, allowEmpty = false }: Props) {
  const {
    fields, groups, stringFields,
    operators = ['>', '>=', '<', '<=', '==', '!='],
    stringOperators = ['contains', '==', '!='],
    maxDays = 60, hideDays = false,
  } = options

  const pickerGroups = useMemo(
    () => buildConditionPickerGroups(fields, groups, stringFields),
    [fields, groups, stringFields],
  )

  const updateCond = (idx: number, patch: Partial<CustomSignalCondition>) =>
    onChange(conditions.map((c, i) => i === idx ? { ...c, ...patch } : c))
  // 切换左字段时若跨越 数值↔字符串 类型, 运算符/右值语义不再成立, 一并复位
  const changeLeft = (idx: number, left: string) =>
    onChange(conditions.map((c, i) => {
      if (i !== idx) return c
      const wasStr = stringFields.includes(c.left)
      const isStr = stringFields.includes(left)
      if (wasStr === isStr) return { ...c, left }
      return isStr
        ? { ...c, left, op: 'contains', right: '', rightDays: 0 }
        : { ...c, left, op: '>', right: '0', rightDays: 0 }
    }))
  const addCond = () =>
    onChange([...conditions, { left: 'close', op: '>', right: '0', leftDays: 0, rightDays: 0 }])
  const removeCond = (idx: number) => onChange(conditions.filter((_, i) => i !== idx))

  return (
    <div className="space-y-2">
      {title !== '' && (
        <div className="flex items-center justify-between gap-2">
          <span className="text-[11px] text-muted">{title ?? '条件（多条件为「且」关系）'}</span>
          <div className="flex items-center gap-2 shrink-0">
            {headerExtra}
            <button
              onClick={addCond}
              disabled={conditions.length >= max}
              className="inline-flex items-center gap-1 text-[11px] text-accent hover:text-accent/80 cursor-pointer disabled:opacity-40"
            >
              <Plus className="h-3 w-3" />添加条件
            </button>
          </div>
        </div>
      )}
      <div className="space-y-2 rounded-card border border-border/70 bg-base/50 p-3">
        {conditions.length === 0 && (
          <div className="text-[11px] text-muted/70 py-1.5">无条件 — 不叠加过滤</div>
        )}
        {conditions.map((c, i) => {
          const isStr = stringFields.includes(c.left)
          const condOps = isStr ? stringOperators : operators
          return (
            <div key={i} className="flex flex-wrap items-center gap-1.5">
              <span className="text-[10px] text-muted/60 w-5 text-right shrink-0">{i === 0 ? '当' : '且'}</span>

              {/* 左操作数: 前N日 + 字段(弹出选择) */}
              {!hideDays && <DaysInput value={c.leftDays ?? 0} max={maxDays} onChange={v => updateCond(i, { leftDays: v })} />}
              <GroupedFieldPicker
                selectedId={c.left}
                selectedLabel={formatTriggerLabel(c.left, fields)}
                selectedIsExt={isExtFieldKey(c.left)}
                groups={pickerGroups}
                onSelect={v => changeLeft(i, v)}
                title="选择字段"
                searchPlaceholder="搜索扩展表、指标或因子名，如 人气 / 概念 / 涨幅…"
                triggerClassName="min-w-[120px] max-w-[220px]"
              />

              {/* 运算符: 字符串字段为 包含/等于/不等于 */}
              <select value={c.op} onChange={e => updateCond(i, { op: e.target.value })} className="w-11 h-7 px-0.5 rounded bg-base border border-border text-[11px] font-mono text-foreground text-center focus:outline-none focus:border-accent/50">
                {condOps.map(op => <option key={op} value={op}>{OP_LABELS[op] ?? op}</option>)}
              </select>

              {/* 右操作数: 字符串字段为文本字面量; 其余为 前N日(仅字段) + 字段/常量(弹出选择) */}
              {isStr ? (
                <input type="text" value={c.right} onChange={e => updateCond(i, { right: e.target.value })}
                  placeholder="概念/行业名, 如 AI" maxLength={64}
                  className="flex-1 min-w-0 h-7 px-1.5 rounded bg-base border border-border text-[11px] text-foreground focus:outline-none focus:border-accent/50" />
              ) : (
                <RightValueInput
                  cond={c}
                  fields={fields}
                  pickerGroups={pickerGroups}
                  maxDays={maxDays}
                  hideDays={hideDays}
                  onChangeRight={v => updateCond(i, { right: v })}
                  onChangeDays={v => updateCond(i, { rightDays: v })}
                />
              )}

              {(conditions.length > 1 || allowEmpty) && (
                <button onClick={() => removeCond(i)} aria-label="删除条件" className="p-1 rounded text-muted hover:text-danger hover:bg-danger/10 cursor-pointer">
                  <X className="h-3 w-3" />
                </button>
              )}
            </div>
          )
        })}
      </div>
    </div>
  )
}

// ── 日期偏移控件: "最新" / "前N日" ───────────────────────

function DaysInput({ value, max, onChange }: { value: number; max: number; onChange: (v: number) => void }) {
  if (!value) {
    return (
      <button
        type="button"
        onClick={() => onChange(1)}
        title="点击切换为「前N日」(取 N 个交易日前的值)"
        className="h-7 px-2 rounded bg-base border border-border text-[11px] text-muted hover:text-accent hover:border-accent/50 transition-colors shrink-0 cursor-pointer"
      >
        最新
      </button>
    )
  }
  return (
    <div className="flex items-center h-7 rounded bg-base border border-border focus-within:border-accent/50 transition-colors shrink-0">
      <span className="pl-1.5 text-[11px] text-muted select-none">前</span>
      <input
        type="number"
        min={1}
        max={max}
        value={value}
        onChange={e => {
          const raw = e.target.value
          if (raw === '') { onChange(0); return }
          const n = Math.max(1, Math.min(max, parseInt(raw) || 1))
          onChange(n)
        }}
        title={`前 ${value} 个交易日的值`}
        className="w-7 h-full px-0 text-[11px] font-mono text-foreground text-center bg-transparent focus:outline-none [appearance:textfield] [&::-webkit-inner-spin-button]:appearance-none"
      />
      <button
        type="button"
        onClick={() => onChange(0)}
        title="切回「最新」"
        className="pr-1.5 pl-0.5 text-[11px] text-muted hover:text-accent transition-colors cursor-pointer"
      >
        日
      </button>
    </div>
  )
}

// ── 右操作数: 字段(弹出) / 常量 切换 ─────────────────────

function RightValueInput({ cond, fields, pickerGroups, maxDays, hideDays, onChangeRight, onChangeDays }: {
  cond: CustomSignalCondition
  fields: { key: string; label: string }[]
  pickerGroups: readonly FieldPickerGroup[]
  maxDays: number
  hideDays?: boolean
  onChangeRight: (v: string) => void
  onChangeDays: (v: number) => void
}) {
  // 右值可为字段引用或数字常量; 迁移的历史信号 (如残月) 常量是 number — 后端
  // isinstance(int,float) 一直合法, 前端判断必须先排除非字符串再 startsWith
  const right = cond.right
  const isField = typeof right === 'string' && right.startsWith('field:')
  const fieldValue = typeof right === 'string' ? right.slice(6) : ''
  const numValue = typeof right === 'string' ? right : String(right)

  return (
    <div className="flex items-center gap-1 flex-1 min-w-0">
      {isField ? (
        <>
          {!hideDays && <DaysInput value={cond.rightDays ?? 0} max={maxDays} onChange={onChangeDays} />}
          <GroupedFieldPicker
            selectedId={fieldValue}
            selectedLabel={formatTriggerLabel(fieldValue, fields)}
            selectedIsExt={isExtFieldKey(fieldValue)}
            groups={pickerGroups}
            onSelect={v => onChangeRight(`field:${v}`)}
            title="选择字段"
            searchPlaceholder="搜索扩展表、指标或因子名，如 人气 / 概念 / 涨幅…"
            triggerClassName="min-w-[110px] max-w-[200px]"
          />
          <button onClick={() => onChangeRight('0')} title="切换为数字" className="p-0.5 rounded text-muted hover:text-accent cursor-pointer shrink-0">
            <ArrowRight className="h-3 w-3 rotate-90" />
          </button>
        </>
      ) : (
        <>
          {/* 常量无前N日概念, 占位保持与字段模式对齐 */}
          {!hideDays && <div className="shrink-0" style={{ width: 44 }} />}
          <input type="number" value={numValue} onChange={e => onChangeRight(e.target.value)} step="any"
            className="flex-1 min-w-0 h-7 px-1.5 rounded bg-base border border-border text-[11px] font-mono text-foreground text-center focus:outline-none focus:border-accent/50" />
          <button onClick={() => onChangeRight('field:close')} title="切换为字段" className="p-0.5 rounded text-muted hover:text-accent cursor-pointer shrink-0">
            <ArrowRight className="h-3 w-3 -rotate-90" />
          </button>
        </>
      )}
    </div>
  )
}
