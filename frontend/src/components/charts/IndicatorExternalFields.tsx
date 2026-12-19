import { useQuery } from '@tanstack/react-query'
import { Database, Plus, Trash2 } from 'lucide-react'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import type { ChartIndicatorDefinition, IndicatorExternalField } from '@/lib/custom-chart-indicators'

const CONTROL = 'mt-1 h-9 w-full min-w-0 rounded-btn border border-border bg-base px-2 text-base text-foreground outline-none focus:border-accent disabled:opacity-50 sm:h-8 sm:text-xs'
const LIMIT = 8

type Props = {
  definition: ChartIndicatorDefinition
  onChange: (patch: Partial<ChartIndicatorDefinition>) => void
}

export function IndicatorExternalFields({ definition, onChange }: Props) {
  const refs = definition.external_fields ?? []
  const query = useQuery({
    queryKey: QK.extData, queryFn: api.extDataList, enabled: refs.length > 0,
    staleTime: 30_000, retry: 1,
  })
  const tables = (query.data?.items ?? []).filter(t => t.mode === 'timeseries').map(t => ({
    ...t, fields: t.fields.filter(f => f.dtype === 'int' || f.dtype === 'float'),
  })).filter(t => t.fields.length > 0)

  const add = () => {
    const names = new Set([...refs.map(r => r.alias), ...definition.parameters.map(p => p.name),
      ...definition.outputs.map(o => o.key)].map(name => name.toUpperCase()))
    let n = 1
    while (names.has(`EXT${n}`)) n++
    onChange({ external_fields: [...refs, { alias: `EXT${n}`, config_id: '', field: '' }] })
  }
  const update = (index: number, next?: IndicatorExternalField) => {
    const before = refs[index]
    const patch: Partial<ChartIndicatorDefinition> = {
      external_fields: refs.flatMap((r, i) => i !== index ? [r] : next ? [next] : []),
    }
    // 只自动填写空输出或直接引用。用户写的复合公式与源码保持原文。
    if (definition.syntax !== 'tdx') {
      const blank = definition.outputs.findIndex(o => !o.formula.trim())
      const direct = definition.outputs.findIndex(o => !!before.alias && o.formula === before.alias)
      const target = direct >= 0 ? direct : next?.field && (!before.field || !before.alias) ? blank : -1
      if (target >= 0) {
        const labelOf = (ref: IndicatorExternalField) =>
          tables.find(t => t.id === ref.config_id)?.fields.find(f => f.name === ref.field)?.label || ref.field
        patch.outputs = definition.outputs.map((o, i) => i !== target ? o : {
          ...o, formula: next?.alias ?? '',
          label: o.label === labelOf(before).slice(0, 24) || o.label === `曲线${i + 1}`
            ? (next?.field ? labelOf(next).slice(0, 24) : `曲线${i + 1}`) : o.label,
        })
      }
    }
    onChange(patch)
  }

  return <section aria-label="扩展字段" className="mb-4 shrink-0 border-b border-border/60 pb-3 text-xs text-secondary">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h3 className="inline-flex items-center gap-1.5 font-medium text-foreground"><Database className="h-3.5 w-3.5" />扩展字段</h3>
      <button type="button" disabled={refs.length >= LIMIT} onClick={add}
        className="inline-flex min-h-8 items-center gap-1 rounded-btn border border-border px-2 text-foreground hover:bg-elevated disabled:opacity-50 sm:min-h-7">
        <Plus className="h-3.5 w-3.5" />引用扩展字段
      </button>
    </div>
    {refs.length > 0 && <>
      <p className="mt-1 leading-5">日 K 每天取最后一笔有效值，缺失留空。公式中使用变量，例如 <code>MA({refs[0].alias || 'EXT1'},5)</code>。</p>
      {query.isLoading && <p role="status">正在读取扩展表…</p>}
      {query.isError && <p role="alert" className="text-danger">读取扩展表失败 <button type="button" className="underline" onClick={() => void query.refetch()}>重试</button></p>}
      {query.isSuccess && !tables.length && <p role="status">暂无可用字段，请先接入含数值字段的时序扩展表。</p>}
      {refs.map((ref, i) => {
        const table = tables.find(t => t.id === ref.config_id)
        const missing = query.isSuccess && ((ref.config_id && !table) || (ref.field && !table?.fields.some(f => f.name === ref.field)))
        return <div key={i} className="mt-2 grid grid-cols-[minmax(0,1fr)_2rem] items-end gap-2 rounded-btn border border-border bg-surface p-2 sm:grid-cols-[minmax(5rem,0.72fr)_minmax(0,1.3fr)_minmax(0,1fr)_2rem]">
          <label className="min-w-0">变量<input aria-label={`扩展变量${i + 1}`} value={ref.alias} maxLength={24}
            onChange={e => update(i, { ...ref, alias: e.target.value })} className={`${CONTROL} font-mono`} /></label>
          <label className="col-span-2 min-w-0 sm:col-span-1">扩展表<select aria-label={`扩展表${i + 1}`} value={ref.config_id} className={CONTROL}
            disabled={!tables.length} title={ref.config_id} onChange={e => update(i, { ...ref, config_id: e.target.value, field: '' })}>
            <option value="" disabled>选择时序表</option>
            {ref.config_id && !table && <option value={ref.config_id}>{ref.config_id}</option>}
            {tables.map(t => <option key={t.id} value={t.id}>{t.label || t.id}{t.market_level ? '（全市场）' : ''}</option>)}
          </select></label>
          <label className="col-span-2 min-w-0 sm:col-span-1">数值字段<select aria-label={`数值字段${i + 1}`} value={ref.field} disabled={!table} className={CONTROL}
            title={ref.field} onChange={e => update(i, { ...ref, field: e.target.value })}>
            <option value="" disabled>选择字段</option>
            {ref.field && !table?.fields.some(f => f.name === ref.field) && <option value={ref.field}>{ref.field}</option>}
            {table?.fields.map(f => <option key={f.name} value={f.name}>{f.label || f.name}</option>)}
          </select></label>
          <button type="button" aria-label={`移除扩展字段${i + 1}`} title="移除扩展字段" onClick={() => update(i)}
            className="col-start-2 row-start-1 flex h-8 items-center justify-center rounded-btn hover:bg-elevated hover:text-danger sm:col-start-4">
            <Trash2 className="h-3.5 w-3.5" />
          </button>
          {missing && <p role="alert" className="col-span-full text-danger">原表或字段已不可用，请重新选择。</p>}
        </div>
      })}
    </>}
  </section>
}
