/**
 * 下钻页签 · 龙虎榜 (data-hub lhb_stock, 东财 datacenter 单票聚合)。
 * 上榜记录 + 最近上榜日买卖席位TOP5 + 机构动向; 金额单位万。
 * 近30日未上榜显示空态 (非失败)。
 */
import { useQuery } from '@tanstack/react-query'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { TabEmpty, TabError, TabLoading, fmtWan } from './shared'

interface Props {
  symbol: string
  name: string | null
}

function SeatTable({ title, rows }: { title: string; rows: { name: string; buy_amt: number; sell_amt: number; net: number }[] }) {
  if (!rows?.length) return null
  return (
    <div>
      <h4 className="mb-1 text-[11px] font-semibold text-secondary">{title}</h4>
      <table className="w-full text-left text-xs">
        <thead className="text-muted">
          <tr>
            <th className="py-1 pr-2 font-normal">席位</th>
            <th className="py-1 pr-2 text-right font-normal">买入(万)</th>
            <th className="py-1 pr-2 text-right font-normal">卖出(万)</th>
            <th className="py-1 text-right font-normal">净额(万)</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r, i) => {
            const isInst = r.name.includes('机构专用')
            return (
              <tr key={i} className="border-t border-border/40">
                <td className="max-w-0 truncate py-1 pr-2" title={r.name}>
                  <span className={isInst ? 'font-medium text-accent' : ''}>{r.name}</span>
                  {isInst && <span className="ml-1 rounded bg-accent/12 px-1 text-[9px] text-accent/80">机构</span>}
                </td>
                <td className="py-1 pr-2 text-right font-mono">{fmtWan(r.buy_amt)}</td>
                <td className="py-1 pr-2 text-right font-mono">{fmtWan(r.sell_amt)}</td>
                <td className={`py-1 text-right font-mono ${r.net >= 0 ? 'text-danger' : 'text-[#2D9B65]'}`}>{fmtWan(r.net)}</td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}

export default function LhbTab({ symbol }: Props) {
  const q = useQuery({
    queryKey: QK.hubExtLhbStock(symbol),
    queryFn: () => api.hubLhbStock(symbol),
    staleTime: 60_000,
  })
  if (q.isLoading) return <TabLoading />
  const error = q.data?.error ?? q.error?.message
  const agg = q.data?.data
  if (error && !agg?.records?.length) return <TabError error={error} />
  if (!agg?.records?.length) return <TabEmpty hint="近30日无上榜记录" />

  const inst = agg.institution
  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-secondary">
        <span className="font-semibold">机构动向 (最近上榜日):</span>
        <span>买 <span className="font-mono">{fmtWan(inst?.buy_amt)}</span></span>
        <span>卖 <span className="font-mono">{fmtWan(inst?.sell_amt)}</span></span>
        <span>
          净额 <span className={`font-mono font-semibold ${(inst?.net_amt ?? 0) >= 0 ? 'text-danger' : 'text-[#2D9B65]'}`}>{fmtWan(inst?.net_amt)}</span>
        </span>
      </div>

      <section>
        <h3 className="mb-1 text-xs font-semibold text-secondary">上榜记录 (近30日)</h3>
        <table className="w-full text-left text-xs">
          <thead className="text-muted">
            <tr>
              <th className="py-1 pr-2 font-normal">日期</th>
              <th className="py-1 pr-2 font-normal">上榜原因</th>
              <th className="py-1 pr-2 text-right font-normal">龙虎榜净买(万)</th>
              <th className="py-1 text-right font-normal">上榜日换手%</th>
            </tr>
          </thead>
          <tbody>
            {agg.records.map((r, i) => (
              <tr key={`${r.date}-${i}`} className="border-t border-border/40">
                <td className="whitespace-nowrap py-1 pr-2 font-mono">{r.date}</td>
                <td className="max-w-0 truncate py-1 pr-2" title={r.reason}>{r.reason || '—'}</td>
                <td className={`py-1 pr-2 text-right font-mono ${(r.net_buy ?? 0) >= 0 ? 'text-danger' : 'text-[#2D9B65]'}`}>{fmtWan(r.net_buy)}</td>
                <td className="py-1 text-right font-mono">{r.turnover != null ? r.turnover.toFixed(2) : '—'}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </section>

      <div className="grid gap-4 lg:grid-cols-2">
        <SeatTable title={`买入席位TOP5 (${agg.records[0]?.date ?? ''})`} rows={agg.seats?.buy ?? []} />
        <SeatTable title={`卖出席位TOP5 (${agg.records[0]?.date ?? ''})`} rows={agg.seats?.sell ?? []} />
      </div>
    </div>
  )
}
