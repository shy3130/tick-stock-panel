import { useState } from 'react'
import { Sparkles, Save, RotateCcw } from 'lucide-react'
import { api, type NaturalStrategyResult } from '@/lib/api'
import { toast } from '@/components/Toast'

const FIELD_LABELS: Record<string, string> = {
  price: '价格区间',
  market_cap_yi: '市值(亿)',
  pe_ttm: 'PE-TTM',
  change_pct: '涨跌幅',
  turnover_rate: '换手率',
  ma: '均线',
  volume_ratio: '量能',
  concepts: '概念',
  boards: '板块',
  exclude_st: '剔除ST',
  name_keywords: '名称',
  wencai_query: '问财条件',
}

const RANGE_FIELDS = ['price', 'market_cap_yi', 'change_pct', 'turnover_rate', 'volume_ratio'] as const

function setPath(obj: Record<string, any>, path: string[], value: any): Record<string, any> {
  const next = structuredClone(obj)
  let cursor = next
  for (let i = 0; i < path.length - 1; i++) {
    cursor = cursor[path[i]] ||= {}
  }
  if (value === '') delete cursor[path.at(-1)!]
  else cursor[path.at(-1)!] = value
  return next
}

function compact() {
  return 'h-8 w-full rounded-btn border border-border bg-base px-2 text-xs'
}

function NumberInput({ label, value, onChange, step = '0.01' }: { label: string; value: number | undefined; onChange: (value: number | undefined) => void; step?: string }) {
  return (
    <label className="block">
      <span className="text-[11px] text-muted">{label}</span>
      <input
        type="number"
        step={step}
        value={value ?? ''}
        onChange={e => onChange(e.target.value === '' ? undefined : Number(e.target.value))}
        className={compact()}
      />
    </label>
  )
}

export function NaturalStrategyPanel({ onSaved }: { onSaved: () => void }) {
  const [text, setText] = useState('')
  const [conditions, setConditions] = useState<Record<string, any>>({})
  const [result, setResult] = useState<NaturalStrategyResult | null>(null)
  const [busy, setBusy] = useState(false)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')

  const run = async (engine: 'local' | 'wencai' = 'local', payload?: Record<string, any>) => {
    setBusy(true); setError('')
    try {
      const data = await api.strategyNatural({ text, engine, conditions: payload ?? conditions, limit: 50 })
      setResult(data)
      setConditions(data.engine === 'local' ? data.conditions : {})
    } catch (err: any) {
      setError(err.message || '解析失败')
    } finally { setBusy(false) }
  }

  const save = async () => {
    if (!result?.strategy_code) return
    setSaving(true)
    try {
      const id = `custom_nl_${Date.now()}`
      await api.strategySaveCodeV2({
        strategy_id: id,
        code: result.strategy_code.replace('"id": "custom_nl_strategy"', `"id": "${id}"`),
        target_source: 'custom',
        mode: 'create',
        name: `NL策略 ${new Date().toLocaleTimeString()}`,
        description: text || '自然语言条件策略',
      })
      toast('策略已保存到自定义策略', 'success')
      onSaved()
    } catch (err: any) {
      toast(err.message || '保存失败', 'error')
    } finally { setSaving(false) }
  }

  const rangeInput = (field: typeof RANGE_FIELDS[number], key: string, label: string, step?: string) => (
    <NumberInput
      key={`${field}-${key}`}
      label={label}
      step={step}
      value={conditions[field]?.[key]}
      onChange={value => setConditions(prev => setPath(prev, [field, key], value))}
    />
  )

  return (
    <section className="rounded-btn border border-border bg-surface p-3 space-y-3">
      <div className="flex items-start gap-2">
        <Sparkles className="mt-2 h-4 w-4 text-accent" />
        <textarea
          value={text}
          onChange={e => setText(e.target.value)}
          rows={2}
          placeholder="用中文描述选股条件，例如：市值小于100亿且放量突破20日线"
          className="min-h-16 flex-1 rounded-btn border border-border bg-base px-3 py-2 text-xs"
        />
        <div className="flex flex-col gap-1.5">
          <button onClick={() => run('local')} disabled={busy || (!text.trim() && !Object.keys(conditions).length)}
            className="h-8 px-3 rounded-btn bg-accent text-white text-xs font-medium disabled:opacity-50">
            {busy ? '解析中…' : '生成并筛选'}
          </button>
          <button onClick={() => run('wencai')} disabled={busy || !text.trim()}
            className="h-8 px-3 rounded-btn border border-border text-xs disabled:opacity-50">
            问财
          </button>
        </div>
      </div>

      {error && <div className="rounded-btn border border-danger/30 bg-danger/10 px-2 py-1.5 text-xs text-danger">{error}</div>}

      {result && (
        <div className="space-y-3">
          <div className="flex flex-wrap items-center gap-1.5 text-xs">
            <span className="rounded-full bg-accent/10 px-2 py-0.5 text-accent">
              {result.engine === 'local' ? '本地' : '问财'} · {result.total} 只
            </span>
            {result.parsed_fields.map(field => (
              <span key={field} className="rounded-full border border-border px-2 py-0.5 text-muted">
                {FIELD_LABELS[field] ?? field}
              </span>
            ))}
          </div>

          {result.engine === 'local' && (
            <div className="rounded-btn border border-border bg-base p-2.5 space-y-2">
              <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
                {RANGE_FIELDS.map(field => conditions[field] ? (
                  <div key={field} className="space-y-1.5 rounded-btn border border-border p-2">
                    <div className="text-[11px] font-medium text-secondary">{FIELD_LABELS[field]}</div>
                    {rangeInput(field, 'min', '下限', field === 'change_pct' ? '0.1' : '0.01')}
                    {rangeInput(field, 'max', '上限', field === 'change_pct' ? '0.1' : '0.01')}
                  </div>
                ) : null)}
              </div>
              <label className="block">
                <span className="text-[11px] text-muted">概念（逗号分隔）</span>
                <input value={(conditions.concepts || []).join(',')} onChange={e => setConditions(prev => setPath(prev, ['concepts'], e.target.value ? e.target.value.split(/[,，]/) : []))} className={compact()} />
              </label>
              <div className="flex flex-wrap items-center gap-2 text-xs">
                {['主板', '创业板', '科创板', '北交所'].map(board => (
                  <button key={board} type="button" onClick={() => setConditions(prev => {
                    const values: string[] = prev.boards || []
                    const next = values.includes(board) ? values.filter(v => v !== board) : [...values, board]
                    return setPath(prev, ['boards'], next)
                  })} className={`h-7 rounded-btn border px-2 ${conditions.boards?.includes(board) ? 'border-accent bg-accent/10 text-accent' : 'text-muted'}`}>
                    {board}
                  </button>
                ))}
                <label className="flex items-center gap-1.5 text-muted">
                  <input type="checkbox" checked={conditions.exclude_st === true} onChange={e => setConditions(prev => setPath(prev, ['exclude_st'], e.target.checked))} />
                  剔除ST
                </label>
                {result.sql_conditions.length > 0 && (
                  <button onClick={() => run('local')} disabled={busy} className="ml-auto inline-flex h-7 items-center gap-1 rounded-btn border px-2 disabled:opacity-50">
                    <RotateCcw className="h-3 w-3" /> 重筛
                  </button>
                )}
                {result.strategy_code && (
                  <button onClick={save} disabled={saving} className="inline-flex h-7 items-center gap-1 rounded-btn border border-accent/40 bg-accent/10 px-2 text-accent disabled:opacity-50">
                    <Save className="h-3 w-3" /> 保存为策略
                  </button>
                )}
              </div>
            </div>
          )}

          {result.engine === 'wencai' && (
            <div className="rounded-btn border border-border bg-base px-2 py-1.5 text-xs text-muted">问财原始条件：{text}</div>
          )}

          <div className="max-h-48 overflow-auto rounded-btn border border-border">
            <table className="w-full text-left text-xs">
              <thead className="sticky top-0 bg-elevated text-secondary">
                <tr><th className="px-2 py-1.5">标的</th><th className="px-2 py-1.5">名称/信息</th></tr>
              </thead>
              <tbody>
                {result.rows.slice(0, 100).map((row, index) => (
                  <tr key={`${row.symbol ?? row['股票代码'] ?? index}-${index}`} className="border-t border-border/70">
                    <td className="px-2 py-1.5 font-mono">{row.symbol ?? row['股票代码'] ?? '-'}</td>
                    <td className="px-2 py-1.5 text-muted">{row.name ?? row['股票简称'] ?? JSON.stringify(row).slice(0, 80)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </section>
  )
}
