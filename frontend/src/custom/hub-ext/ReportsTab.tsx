/**
 * 下钻页签 · 研报 (data-hub reports max_pages=1, 东财 reportapi)。
 * 列表: 发布日期/机构/评级/EPS预测/标题。上游无目标价字段 → 不渲染该列 (不造数)。
 */
import { useQuery } from '@tanstack/react-query'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { TabEmpty, TabError, TabLoading } from './shared'

interface Props {
  symbol: string
  name: string | null
}

export default function ReportsTab({ symbol }: Props) {
  const q = useQuery({
    queryKey: QK.hubExtReports(symbol),
    queryFn: () => api.hubReports(symbol),
    staleTime: 60_000,
  })
  if (q.isLoading) return <TabLoading />
  const error = q.data?.error ?? q.error?.message
  const rows = q.data?.data ?? []
  if (error && !rows.length) return <TabError error={error} />
  if (!rows.length) return <TabEmpty hint="暂无研报覆盖 (小盘/次新/ST 常无机构覆盖)" />

  return (
    <table className="w-full text-left text-xs">
      <thead className="text-muted">
        <tr>
          <th className="py-1.5 pr-2 font-normal">日期</th>
          <th className="py-1.5 pr-2 font-normal">机构</th>
          <th className="py-1.5 pr-2 font-normal">评级</th>
          <th className="py-1.5 pr-2 text-right font-normal">本年EPS预测</th>
          <th className="py-1.5 font-normal">标题</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((r, i) => (
          <tr key={i} className="border-t border-border/40 align-top">
            <td className="whitespace-nowrap py-1.5 pr-2 font-mono">{(r.publishDate ?? '').slice(0, 10) || '—'}</td>
            <td className="whitespace-nowrap py-1.5 pr-2">{r.orgSName || '—'}</td>
            <td className="whitespace-nowrap py-1.5 pr-2">{r.emRatingName || r.sRatingName || '—'}</td>
            <td className="py-1.5 pr-2 text-right font-mono">
              {r.predictThisYearEps != null && Number.isFinite(r.predictThisYearEps) ? r.predictThisYearEps.toFixed(2) : '—'}
            </td>
            <td className="py-1.5">{r.title || '—'}</td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}
