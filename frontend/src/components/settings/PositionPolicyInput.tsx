import type { PositionPolicyParam, PositionPolicyValues } from '@/lib/api'

const field = 'w-full min-w-0 rounded-input border border-border bg-surface px-2 py-1.5 text-xs text-foreground outline-none focus:border-accent aria-invalid:border-danger'

function options(param: PositionPolicyParam) {
  return (param.options ?? []).map(o => typeof o === 'string'
    ? { label: o, value: o } : { label: o.label ?? o.value, value: o.value ?? o.label })
}

export function paramProblem(p: PositionPolicyParam, value: PositionPolicyValues[string]) {
  const name = p.label || p.id
  if (p.type === 'bool' && !['true', 'false', '1', '0'].includes(String(value).toLowerCase())) return `请重新设置${name}。`
  if (p.type === 'select' && p.options?.length && !options(p).some(o => o.value === value)) return `请重新选择${name}。`
  if (p.type && p.type !== 'float' && p.type !== 'int') return null
  const n = Number(value)
  if (String(value).trim() === '' || typeof value === 'boolean' || !Number.isFinite(n)) return `请填写${name}。`
  if (p.type === 'int' && !Number.isInteger(n)) return `${name}须为整数。`
  if (p.min != null && n < p.min) return `${name}不能小于 ${p.min}。`
  if (p.max != null && n > p.max) return `${name}不能大于 ${p.max}。`
  return null
}

export function PositionPolicyInput({ param: p, value, onChange }: {
  param: PositionPolicyParam
  value: PositionPolicyValues[string]
  onChange: (value: PositionPolicyValues[string]) => void
}) {
  const name = p.label || p.id
  const range = p.min != null && p.max != null ? `${p.min} – ${p.max}`
    : p.min != null ? `≥ ${p.min}` : p.max != null ? `≤ ${p.max}` : ''
  const props = { 'aria-label': name, 'aria-invalid': !!paramProblem(p, value), className: field }
  const isText = p.type === 'string' || p.type === 'date' || p.type === 'select'
  return (
    <label className="flex items-center justify-between gap-2 text-xs text-secondary">
      <span className="min-w-0 break-words">{name}
        {(range || p.unit) && <span className="mt-0.5 block text-[11px] tabular-nums text-muted">{range} {p.unit}</span>}
      </span>
      {p.type === 'bool' ? (
        <input type="checkbox" aria-label={name} checked={['true', '1'].includes(String(value).toLowerCase())}
          onChange={e => onChange(e.target.checked)} />
      ) : (
        <span className={isText ? 'w-1/2 shrink-0' : 'w-24 shrink-0'}>
          {p.type === 'select' && p.options?.length ? (
            <select {...props} value={String(value)} onChange={e => onChange(e.target.value)}>
              {options(p).map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
            </select>
          ) : isText ? (
            <input {...props} type={p.type === 'date' ? 'date' : 'text'} value={String(value ?? '')} onChange={e => onChange(e.target.value)} />
          ) : (
            <input {...props} type="number" min={p.min} max={p.max} step={p.step ?? (p.type === 'int' ? 1 : 'any')}
              value={typeof value === 'boolean' ? '' : value ?? ''} onChange={e => onChange(e.target.value === '' ? '' : e.target.valueAsNumber)} />
          )}
        </span>
      )}
    </label>
  )
}
