/**
 * 打板情绪页 — data-hub /limit_up 经平台 :3018 /api/hub/limit_up 代理。
 * 四池: 涨停 zt / 炸板 zb / 跌停 dt / 昨涨停 yzt + 情绪速算 (炸板率/最高板/连板梯队)。
 * 口径: 剔 ST (12-28: 东财四池 44 只 = 同花顺 44 只; fuyao limit_up_pool 53 只是含 ST 口径)。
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

/** 东财裸码 → 详情弹窗完整 symbol (同 MarketLhbPage 口径)。 */
function fullSymbol(code: string): string {
  if (/^\d{6}\.(SH|SZ|BJ)$/i.test(code)) return code.toUpperCase()
  if (/^[569]/.test(code)) return `${code}.SH`
  if (/^[48]/.test(code)) return `${code}.BJ`
  return `${code}.SZ`
}

type Pool = 'zt' | 'zb' | 'dt' | 'yzt'

const POOL_TABS: { id: Pool; label: string }[] = [
  { id: 'zt', label: '涨停' },
  { id: 'zb', label: '炸板' },
  { id: 'dt', label: '跌停' },
  { id: 'yzt', label: '昨涨停' },
]

export function MarketLimitUpPage() {
  const [requestedDate, setRequestedDate] = useState<string | null>(null)
  const [pool, setPool] = useState<Pool>('zt')
  const q = useQuery({
    queryKey: requestedDate ? QK.hubLimitUpDate(requestedDate) : QK.hubLimitUp,
    queryFn: () => api.hubLimitUp(requestedDate ?? undefined),
    staleTime: 60_000,
  })

  const d = q.data?.data
  const sentiment = d?.sentiment
  const rows = useMemo(() => (d ? d[pool] ?? [] : []), [d, pool])
  const navList = useMemo(
    () => rows.map(row => ({ symbol: fullSymbol(row.code), name: row.name })),
    [rows],
  )
  const error = q.data?.error ?? q.error?.message
  const ladder = sentiment?.ladder ?? {}

  return (
    <div className="flex min-h-full flex-col bg-base">
      <PageHeader
        title="打板情绪"
        subtitle={
          sentiment
            ? `涨停 ${sentiment.zt_count} · 炸板 ${sentiment.zb_count} · 跌停 ${sentiment.dt_count} · 炸板率 ${sentiment.break_rate}% · 最高 ${sentiment.max_height} 板`
            : 'data-hub limit_up 域 · 东财四池 + 同花顺涨停原因 (剔 ST)'
        }
        right={
          <div className="flex items-center gap-2">
            <DatePicker
              value={requestedDate ?? ''}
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

      <div className="flex items-center gap-2 px-4 pt-2">
        {POOL_TABS.map(tab => (
          <button
            key={tab.id}
            type="button"
            onClick={() => setPool(tab.id)}
            className={cn(
              'h-7 rounded-btn border px-2 text-[11px] transition-colors',
              pool === tab.id
                ? 'border-border bg-elevated text-foreground'
                : 'border-border/40 bg-base text-secondary hover:text-foreground',
            )}
          >
            {tab.label} {d ? (d[tab.id] ?? []).length : ''}
          </button>
        ))}
        <div className="flex-1" />
        <div className="flex items-center gap-1 text-[11px] text-secondary">
          {Object.entries(ladder).map(([h, n]) => (
            <span key={h} className="rounded-btn border border-border/40 bg-base px-1.5">
              {h}板 {n}
            </span>
          ))}
        </div>
      </div>

      <div className="flex-1 overflow-auto p-4">
        {q.isPending && rows.length === 0 ? (
          <div className="flex h-40 items-center justify-center gap-2 text-xs text-muted">
            <Loader2 className="h-4 w-4 animate-spin" />
            <span>取数中…</span>
          </div>
        ) : rows.length === 0 ? (
          <div className="flex h-40 flex-col items-center justify-center gap-1 text-center">
            <span className="text-xs text-secondary">{error || '暂无数据 (非交易日或上游未更新)'}</span>
          </div>
        ) : (
          <div className="overflow-x-auto rounded-card border border-border bg-surface">
            <table className="w-full text-left text-xs">
              <thead className="text-muted">
                <tr>
                  <th className="px-3 py-2 font-normal">代码</th>
                  <th className="px-3 py-2 font-normal">名称</th>
                  <th className="px-3 py-2 text-right font-normal">涨幅</th>
                  <th className="px-3 py-2 text-right font-normal">板数</th>
                  <th className="px-3 py-2 font-normal">原因 / 行业</th>
                  <th className="px-3 py-2 font-normal">板型 / 状态</th>
                  <th className="px-3 py-2 font-normal">首封</th>
                  <th className="px-3 py-2 text-right font-normal">封单额(亿)</th>
                  <th className="px-3 py-2 text-right font-normal">炸板</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((row, index) => (
                  <tr
                    key={`${row.code}-${index}`}
                    className="cursor-pointer border-t border-border/40 transition-colors hover:bg-elevated"
                    onClick={() => openStockPreview({
                      symbol: fullSymbol(row.code),
                      name: row.name,
                      navList,
                    })}
                  >
                    <td className="whitespace-nowrap px-3 py-2 font-mono text-secondary">{row.code}</td>
                    <td className="max-w-[8rem] truncate px-3 py-2 text-foreground" title={row.name}>{row.name}</td>
                    <td
                      className={cn(
                        'px-3 py-2 text-right font-mono tabular-nums',
                        (row.pct ?? 0) >= 0 ? 'text-bull' : 'text-bear',
                      )}
                    >
                      {(row.pct ?? 0) >= 0 ? '+' : ''}{(row.pct ?? 0).toFixed(2)}%
                    </td>
                    <td className="px-3 py-2 text-right font-mono tabular-nums">
                      {row.limit_days ?? row.dt_days ?? row.y_limit_days ?? '—'}
                    </td>
                    <td className="max-w-[18rem] truncate px-3 py-2 text-secondary" title={row.reason || row.industry}>
                      {row.reason || row.industry || '—'}
                    </td>
                    <td className="px-3 py-2 text-secondary">{row.board_type || row.zt_stat || '—'}</td>
                    <td className="whitespace-nowrap px-3 py-2 font-mono text-secondary">
                      {row.first_seal || '—'}
                    </td>
                    <td className="px-3 py-2 text-right font-mono tabular-nums">
                      {row.seal_fund ? (row.seal_fund / 1e8).toFixed(2) : '—'}
                    </td>
                    <td className="px-3 py-2 text-right font-mono tabular-nums">{row.break_times ?? '—'}</td>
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
