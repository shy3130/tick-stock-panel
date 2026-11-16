/**
 * 全市场龙虎榜独立页 — data-hub /lhb 经平台 :3018 /api/hub 代理。
 * 缺省日期由 :3022 回退最近有数据交易日; 显式日期在 :3018 按本地交易日历回退。
 */
import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Loader2, RefreshCw } from 'lucide-react'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { cn } from '@/lib/cn'
import { PageHeader } from '@/components/PageHeader'
import { DatePicker } from '@/components/DatePicker'
import { openStockPreview } from '@/extensions/stockPreview'
import { fmtWan } from './shared'

/** 东财榜单裸码 → 详情弹窗完整 symbol; 映射与 pools_builder._to_full_symbol 同口径。 */
function fullSymbol(code: string): string {
  if (/^\d{6}\.(SH|SZ|BJ)$/i.test(code)) return code.toUpperCase()
  if (/^[569]/.test(code)) return `${code}.SH`
  if (/^[48]/.test(code)) return `${code}.BJ`
  return `${code}.SZ`
}

export function MarketLhbPage() {
  // requestedDate 是查询参数; displayDate 用上游真实日期回填, 避免缺省结果又触发第二次查询。
  const [requestedDate, setRequestedDate] = useState<string | null>(null)
  const q = useQuery({
    queryKey: requestedDate ? QK.hubLhbDate(requestedDate) : QK.hubLhb,
    queryFn: () => api.hubLhb(requestedDate ?? undefined),
    staleTime: 60_000,
  })

  const market = q.data?.data
  const displayDate = market?.date ?? requestedDate
  const stocks = useMemo(() => market?.stocks ?? [], [market])
  const navList = useMemo(
    () => stocks.map(row => ({ symbol: fullSymbol(row.code), name: row.name })),
    [stocks],
  )
  const note = market?.note
  const error = q.data?.error ?? q.error?.message

  return (
    <div className="flex min-h-full flex-col bg-base">
      <PageHeader
        title="龙虎榜"
        subtitle={stocks.length ? `${market?.date ?? ''} · 共${stocks.length}只` : '东财 datacenter · 全市场当日榜单'}
        right={
          <div className="flex items-center gap-2">
            <DatePicker
              value={displayDate ?? ''}
              onChange={setRequestedDate}
              buttonClassName="h-7 rounded-btn border border-border bg-base px-2"
            />
            <button
              type="button"
              onClick={() => q.refetch()}
              className="flex h-7 items-center gap-1 rounded-btn border border-border bg-base px-2 text-[11px] text-secondary transition-colors hover:text-foreground"
            >
              <RefreshCw className={cn('h-3 w-3', q.isFetching && 'animate-spin')} />
              刷新
            </button>
          </div>
        }
      />

      <div className="flex-1 overflow-auto p-4">
        {q.isPending && stocks.length === 0 ? (
          <div className="flex h-40 items-center justify-center gap-2 text-xs text-muted">
            <Loader2 className="h-4 w-4 animate-spin" />
            <span>取数中…</span>
          </div>
        ) : stocks.length === 0 ? (
          <div className="flex h-40 flex-col items-center justify-center gap-1 text-center">
            <span className="text-xs text-secondary">{note || error || '暂无数据'}</span>
            {error && note && <span className="text-[10px] text-muted">{error}</span>}
          </div>
        ) : (
          <div className="overflow-x-auto rounded-card border border-border bg-surface">
            <table className="w-full text-left text-xs">
              <thead className="text-muted">
                <tr>
                  <th className="px-3 py-2 font-normal">代码</th>
                  <th className="px-3 py-2 font-normal">名称</th>
                  <th className="px-3 py-2 font-normal">上榜原因</th>
                  <th className="px-3 py-2 text-right font-normal">净买额(万)</th>
                  <th className="px-3 py-2 text-right font-normal">买入额</th>
                  <th className="px-3 py-2 text-right font-normal">卖出额</th>
                  <th className="px-3 py-2 text-right font-normal">涨跌幅</th>
                </tr>
              </thead>
              <tbody>
                {stocks.map((row, index) => (
                  <tr
                    key={`${row.code}-${row.reason}-${index}`}
                    className="cursor-pointer border-t border-border/40 transition-colors hover:bg-elevated"
                    onClick={() => openStockPreview({
                      symbol: fullSymbol(row.code),
                      name: row.name,
                      navList,
                    })}
                  >
                    <td className="whitespace-nowrap px-3 py-2 font-mono text-secondary">{row.code}</td>
                    <td className="max-w-[8rem] truncate px-3 py-2 text-foreground" title={row.name}>{row.name}</td>
                    <td className="max-w-[18rem] truncate px-3 py-2 text-secondary" title={row.reason}>{row.reason || '—'}</td>
                    <td className={cn('px-3 py-2 text-right font-mono tabular-nums', row.net_buy_wan >= 0 ? 'text-bull' : 'text-bear')}>
                      {fmtWan(row.net_buy_wan)}
                    </td>
                    <td className="px-3 py-2 text-right font-mono tabular-nums">{fmtWan(row.buy_wan)}</td>
                    <td className="px-3 py-2 text-right font-mono tabular-nums">{fmtWan(row.sell_wan)}</td>
                    <td className={cn('px-3 py-2 text-right font-mono tabular-nums', row.change_pct >= 0 ? 'text-bull' : 'text-bear')}>
                      {row.change_pct >= 0 ? '+' : ''}{row.change_pct.toFixed(2)}%
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  )
}
