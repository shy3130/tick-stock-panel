/**
 * 下钻页签 · 大宗交易 (data-hub block_trade, 东财 datacenter 近20笔)。
 * 表格: 日期/成交价/收盘价/折溢价/成交量/金额/买卖营业部。
 */
import { useQuery } from '@tanstack/react-query'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { TabEmpty, TabError, TabLoading } from './shared'

interface Props {
  symbol: string
  name: string | null
}

const fmtPrice = (v: number | null | undefined) =>
  v == null || !Number.isFinite(v) || v === 0 ? '—' : v.toFixed(2)

const fmtAmt = (v: number | null | undefined) => {
  if (v == null || !Number.isFinite(v)) return '—'
  const abs = Math.abs(v)
  if (abs >= 1e8) return `${(v / 1e8).toFixed(2)}亿`
  if (abs >= 1e4) return `${(v / 1e4).toFixed(0)}万`
  return `${v.toFixed(0)}元`
}

export default function BlockTradeTab({ symbol }: Props) {
  const q = useQuery({
    queryKey: QK.hubExtBlockTrade(symbol),
    queryFn: () => api.hubBlockTrade(symbol),
    staleTime: 60_000,
  })
  if (q.isLoading) return <TabLoading />
  const error = q.data?.error ?? q.error?.message
  const rows = q.data?.data ?? []
  if (error && !rows.length) return <TabError error={error} />
  if (!rows.length) return <TabEmpty hint="近期无大宗交易记录" />

  return (
    <table className="w-full text-left text-xs">
      <thead className="text-muted">
        <tr>
          <th className="py-1.5 pr-2 font-normal">日期</th>
          <th className="py-1.5 pr-2 text-right font-normal">成交价</th>
          <th className="py-1.5 pr-2 text-right font-normal">收盘价</th>
          <th className="py-1.5 pr-2 text-right font-normal">折溢价</th>
          <th className="py-1.5 pr-2 text-right font-normal">成交量</th>
          <th className="py-1.5 pr-2 text-right font-normal">成交额</th>
          <th className="py-1.5 pr-2 font-normal">买方营业部</th>
          <th className="py-1.5 font-normal">卖方营业部</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((r, i) => (
          <tr key={`${r.date}-${i}`} className="border-t border-border/40">
            <td className="whitespace-nowrap py-1.5 pr-2 font-mono">{r.date}</td>
            <td className="py-1.5 pr-2 text-right font-mono">{fmtPrice(r.price)}</td>
            <td className="py-1.5 pr-2 text-right font-mono text-muted">{fmtPrice(r.close)}</td>
            <td className={`py-1.5 pr-2 text-right font-mono ${r.premium_pct >= 0 ? 'text-danger' : 'text-[#2D9B65]'}`}>
              {r.premium_pct != null && Number.isFinite(r.premium_pct) ? `${r.premium_pct > 0 ? '+' : ''}${r.premium_pct.toFixed(2)}%` : '—'}
            </td>
            <td className="py-1.5 pr-2 text-right font-mono">
              {r.vol != null && Number.isFinite(r.vol) ? `${(r.vol / 1e4).toFixed(1)}万股` : '—'}
            </td>
            <td className="py-1.5 pr-2 text-right font-mono">{fmtAmt(r.amount)}</td>
            <td className="max-w-[16rem] truncate py-1.5 pr-2" title={r.buyer}>{r.buyer || '—'}</td>
            <td className="max-w-[16rem] truncate py-1.5" title={r.seller}>{r.seller || '—'}</td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}
