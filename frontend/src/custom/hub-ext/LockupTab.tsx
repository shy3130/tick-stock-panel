/**
 * 下钻页签 · 解禁 (data-hub lockup forward_days=90, 东财 RPT_LIFT_STAGE)。
 * 主表=未来90天待解禁 (日期/类型/股数/占比); 历史解禁附后。
 */
import { useQuery } from '@tanstack/react-query'
import { api, type HubLockupData } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { TabEmpty, TabError, TabLoading, fmtShares } from './shared'

interface Props {
  symbol: string
  name: string | null
}

function LockupTable({ rows }: { rows: NonNullable<HubLockupData['upcoming']> }) {
  return (
    <table className="w-full text-left text-xs">
      <thead className="text-muted">
        <tr>
          <th className="py-1.5 pr-2 font-normal">解禁日期</th>
          <th className="py-1.5 pr-2 font-normal">限售类型</th>
          <th className="py-1.5 pr-2 text-right font-normal">解禁股数</th>
          <th className="py-1.5 text-right font-normal">占比%</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((r, i) => (
          <tr key={`${r.date}-${i}`} className="border-t border-border/40">
            <td className="whitespace-nowrap py-1.5 pr-2 font-mono">{r.date}</td>
            <td className="max-w-0 truncate py-1.5 pr-2" title={r.type}>{r.type || '—'}</td>
            <td className="py-1.5 pr-2 text-right font-mono">{fmtShares(r.shares)}</td>
            <td className="py-1.5 text-right font-mono">
              {r.ratio != null && Number.isFinite(r.ratio) ? r.ratio.toFixed(2) : '—'}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

export default function LockupTab({ symbol }: Props) {
  const q = useQuery({
    queryKey: QK.hubExtLockup(symbol),
    queryFn: () => api.hubLockup(symbol),
    staleTime: 60_000,
  })
  if (q.isLoading) return <TabLoading />
  const error = q.data?.error ?? q.error?.message
  const data = q.data?.data
  const upcoming = data?.upcoming ?? []
  const history = data?.history ?? []
  if (error && !upcoming.length && !history.length) return <TabError error={error} />
  if (!upcoming.length && !history.length) return <TabEmpty hint="无解禁记录" />

  return (
    <div className="flex flex-col gap-4">
      <section>
        <h3 className="mb-1 text-xs font-semibold text-secondary">未来90天待解禁 ({upcoming.length} 批)</h3>
        {upcoming.length ? <LockupTable rows={upcoming} /> : <div className="py-2 text-xs text-muted">未来90天无解禁</div>}
      </section>
      {history.length > 0 && (
        <section>
          <h3 className="mb-1 text-xs font-semibold text-muted">历史解禁 ({history.length} 批)</h3>
          <LockupTable rows={history} />
        </section>
      )}
    </div>
  )
}
