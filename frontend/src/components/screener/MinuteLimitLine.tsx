import { useEffect, useState } from 'react'

/** The service sends exchange-local, end-labelled minute timestamps without an offset. */
export function MinuteLimitLine({ row }: { row: Record<string, unknown> }) {
  const { last_datetime: trigger, valid_until: until, limit_price: price, signal_price: signal, volume_ratio: ratio } = row
  const due = typeof until === 'string' ? Date.parse(until + '+08:00') : NaN
  const [, refresh] = useState(0)
  useEffect(() => {
    const delay = due - Date.now()
    if (!(delay > 0 && delay <= 60_000)) return
    const timer = window.setTimeout(() => refresh(n => n + 1), delay)
    return () => window.clearTimeout(timer)
  }, [due])
  if (typeof trigger !== 'string' || typeof until !== 'string' || !Number.isFinite(due)
      || typeof price !== 'number' || !Number.isFinite(price) || price <= 0) return null

  const expired = Date.now() >= due
  const detail = [
    trigger.slice(0, 10), typeof signal === 'number' && '信号价 ' + signal.toFixed(2),
    typeof ratio === 'number' && '同分钟量比 ' + ratio.toFixed(2) + ' 倍', '限价为未复权价格',
  ].filter(Boolean).join(' · ')
  return (
    <div className="mt-1 whitespace-nowrap text-xs tabular-nums text-secondary" title={detail}>
      {trigger.slice(11, 16)} 触发 · <span className="font-medium text-foreground">限价 {price.toFixed(2)}</span>
      {' · '}{until.slice(11, 16)} {expired ? '已过期' : '到期'}
    </div>
  )
}
