import { useState } from 'react'
import { useMutation, type UseQueryResult } from '@tanstack/react-query'
import { AlertTriangle, FlaskConical, RotateCcw } from 'lucide-react'
import { PositionPolicyInput, paramProblem } from '@/components/settings/PositionPolicyInput'
import { PositionPoliciesPanel } from '@/components/settings/PositionPoliciesPanel'
import { api, type PositionPolicyInfo, type PositionPolicyValues, type StrategyBacktestResult } from '@/lib/api'

const selectClass = 'w-full min-w-0 rounded-input border border-border bg-surface px-2 py-1.5 text-xs text-foreground outline-none focus:border-accent aria-invalid:border-danger'
const number = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 })
const percent = (ratio: number) => `${number.format(ratio * 100)}%`
type PolicyList = UseQueryResult<Awaited<ReturnType<typeof api.positionPolicyList>>>

export function budgetProblem(capital: number, positions: number, exposure: number) {
  if (!Number.isFinite(capital) || capital <= 0) return '初始资金必须大于 0 元。'
  if (!Number.isSafeInteger(positions) || positions < 1) return '最大持仓数须为正整数。'
  if (!(exposure > 0 && exposure <= 100)) return '最大总仓位须大于 0 且不超过 100%。'
  return null
}

export function BudgetPreview({ capital, positions, exposure, capacity, etf, sizing }: {
  capital: number
  positions: number
  exposure: number
  capacity: number
  etf: boolean
  sizing: 'equal' | 'score_weight' | 'policy'
}) {
  const slot = capital * (exposure / 100) / positions
  return (
    <div className="space-y-1.5 text-[11px] leading-4 text-secondary">
      <div aria-hidden className="h-1.5 overflow-hidden rounded-full bg-elevated">
        <div className="flex h-full gap-px" style={{ width: `${exposure * capacity / positions}%` }}>
          {Array.from({ length: capacity <= 24 ? capacity : 1 }, (_, i) => (
            <div key={i} className="flex-1 bg-accent/75" />
          ))}
        </div>
      </div>
      <div className="flex flex-wrap justify-between gap-x-2 tabular-nums">
        <span>初始总预算 <b className="font-medium text-foreground">{number.format(slot * capacity)} 元</b></span>
        <span>{etf ? '每个名额' : '单票上限'} <b className="font-medium text-foreground">{number.format(slot)} 元</b></span>
      </div>
      {capacity < positions && <p>策略最多持有 {capacity} 只，其余名额保留现金。</p>}
      {etf ? <p>同批信号按权重分配预算，挂单占用资金和名额。</p>
        : sizing === 'score_weight' ? <p>按评分分配，超过单票上限的部分保留现金。</p>
        : sizing === 'policy' ? <p>策略可缩减买入预算，实际成交还受单票上限和可用资金限制。</p>
        : null}
    </div>
  )
}

export function policyProblem(query: PolicyList, id: string, values: PositionPolicyValues) {
  if (query.isError) return '仓位策略加载失败。'
  if (!query.data) return '正在读取仓位策略…'
  const policy = query.data.policies.find(p => p.id === id)
  if (!policy) {
    if (id) return '原仓位策略已删除或无法加载，请重新选择。'
    return query.data.policies.length ? '请选择仓位策略。' : '尚无仓位策略，可从模板新建。'
  }
  for (const p of policy.params) {
    const problem = paramProblem(p, values[p.id] ?? p.default)
    if (problem) return problem
  }
  return null
}

function PolicyPreview({ policy, values, disabled, reset }: {
  policy: PositionPolicyInfo
  values: PositionPolicyValues
  disabled: boolean
  reset: () => void
}) {
  const preview = useMutation({ mutationFn: () => api.positionPolicyPreview(policy.id, values) })
  return (
    <>
      <div className="flex items-center justify-between gap-2 text-[11px]">
        <button type="button" disabled={!Object.keys(values).length} onClick={reset}
          className="inline-flex items-center gap-1 text-secondary hover:text-foreground disabled:opacity-50">
          <RotateCcw className="size-3" />恢复默认
        </button>
        <button type="button" disabled={disabled || preview.isPending} onClick={() => preview.mutate()}
          className="inline-flex items-center gap-1 rounded-btn bg-accent/10 px-2 py-1.5 text-accent hover:bg-accent/15 disabled:opacity-50">
          <FlaskConical className="size-3.5" />{preview.isPending ? '试算中…' : '试算权重'}
        </button>
      </div>
      {preview.error && <p role="alert" className="break-words text-[11px] text-danger">{preview.error.message}</p>}
      {preview.data && (
        <div role="status" className="space-y-1 rounded-input bg-elevated p-2 text-[11px] leading-4 text-secondary">
          <p>模拟样本 · {preview.data.weights.length} 只候选 · 组合回撤 5%</p>
          <p className="font-medium tabular-nums text-foreground">使用本批预算的 {percent(preview.data.budget_scale)}</p>
          <p className="tabular-nums">分配权重 {preview.data.weights.map(percent).join(' / ')}</p>
        </div>
      )}
    </>
  )
}

export function PositionPolicyPicker({ query, id, values, problem, onSelect, onChange }: {
  query: PolicyList
  id: string
  values: PositionPolicyValues
  problem: string | null
  onSelect: (id: string) => void
  onChange: (values: PositionPolicyValues) => void
}) {
  const [manage, setManage] = useState(false)
  const policies = query.data?.policies ?? []
  const policy = policies.find(p => p.id === id)
  return (
    <div className="space-y-2 border-t border-border/60 pt-2">
      <div className="flex items-center justify-between text-xs">
        <span className="font-medium text-foreground">仓位策略</span>
        <button type="button" className="text-accent hover:underline" onClick={() => setManage(true)}>新建 / 管理</button>
      </div>
      <select aria-label="仓位策略" disabled={!policies.length} value={policy?.id ?? ''} onChange={e => onSelect(e.target.value)} className={selectClass}>
        <option value="">选择仓位策略…</option>
        {policies.map(p => <option key={p.id} value={p.id}>{p.label}</option>)}
      </select>
      {policy && <>
        {policy.description && <p className="break-words text-[11px] leading-4 text-secondary">{policy.description}</p>}
        {policy.params.map(p => (
          <PositionPolicyInput key={p.id} param={p} value={values[p.id] ?? p.default} onChange={v => onChange({ ...values, [p.id]: v })} />
        ))}
      </>}
      {problem && (
        <div role="status" className={`text-[11px] ${id || query.isError ? 'text-danger' : 'text-secondary'}`}>
          {problem}
          {query.isError && <button className="ml-1 text-accent" type="button" onClick={() => void query.refetch()}>重试</button>}
        </div>
      )}
      {policy && <PolicyPreview key={JSON.stringify([id, values, query.dataUpdatedAt])} policy={policy} values={values}
        disabled={!!problem} reset={() => onChange({})} />}
      {manage && <PositionPoliciesPanel onClose={() => setManage(false)} onSelect={next => { onSelect(next); setManage(false) }} />}
    </div>
  )
}

export function PositionResult({ result }: { result: StrategyBacktestResult }) {
  const cfg = result.config
  if (!cfg?.position_sizing || cfg.mode === 'full' || result.stats?.mode === 'full') return null
  const info = result.strategy_info
  const custom = cfg.position_sizing === 'policy'
  const label = custom ? info?.position_policy_label || cfg.position_policy || '自定义策略'
    : cfg.position_sizing === 'score_weight' ? '评分加权' : '等权买入'
  const calls = result.stats?.execution?.position_policy_calls
  const fallback = result.stats?.execution?.position_policy_fallback
  const values = custom ? Object.entries(cfg.position_policy_params ?? {}).map(([key, value]) => {
    const name = info?.position_policy_param_labels?.[key] || key
    if (typeof value === 'boolean') return `${name} ${value ? '开' : '关'}`
    const label = name.replace(/[（(]%[)）]$/, '')
    return `${label} ${value}${label === name ? '' : '%'}`
  }) : []
  return (
    <div className="mt-2 space-y-1 break-words text-xs leading-5 text-secondary">
      <div className="flex flex-wrap items-baseline gap-x-3">
        <span className="font-medium text-foreground">本次仓位 · {label}</span>
        {cfg.max_positions != null && <span>最多 {cfg.max_positions} 只</span>}
        {cfg.max_exposure_pct != null && <span>总仓位上限 {percent(cfg.max_exposure_pct)}</span>}
        {custom && calls != null && <span>{calls === 0 ? '未触发仓位策略' : `调用 ${calls} 批${fallback ? '' : '，无回退'}`}</span>}
      </div>
      {values.length > 0 && <p>{values.join(' · ')}</p>}
      {custom && !cfg.position_policy && <p className="text-warning">这份旧结果缺少仓位策略编号，请重新选择策略并回测。</p>}
      {!!fallback && <p role="alert" className="flex items-center gap-1 text-danger">
        <AlertTriangle className="size-3.5 shrink-0" />仓位策略执行异常，{fallback} 批已回退等权。
      </p>}
    </div>
  )
}
