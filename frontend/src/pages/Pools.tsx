import { useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Layers, Loader2, RefreshCw } from 'lucide-react'
import { api, type PoolRow } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { toNavItems } from '@/lib/listNav'
import { StockPreviewDialog } from '@/components/StockPreviewDialog'

function fmtNum(v: number | null | undefined, digits = 2) {
  if (v == null || Number.isNaN(Number(v))) return '-'
  return Number(v).toFixed(digits)
}

function fmtPct(v: number | null | undefined) {
  if (v == null || Number.isNaN(Number(v))) return '-'
  const n = Number(v)
  return `${n >= 0 ? '+' : ''}${n.toFixed(2)}%`
}

function pctCls(v: number | null | undefined) {
  if (v == null || Number.isNaN(Number(v))) return 'text-muted'
  return Number(v) >= 0 ? 'text-bull' : 'text-bear'
}

/** 评分条: 池内自算 0-100, 单色 accent 保持安静 (强弱看数值)。 */
function ScoreBar({ score }: { score: number }) {
  return (
    <div className="flex items-center justify-end gap-1.5">
      <div className="h-1.5 w-12 overflow-hidden rounded-full bg-elevated">
        <div
          className="h-full rounded-full bg-accent transition-[width] duration-300"
          style={{ width: `${Math.max(0, Math.min(100, score))}%` }}
        />
      </div>
      <span className="w-9 text-right font-mono text-xs text-foreground">{score.toFixed(1)}</span>
    </div>
  )
}

export function Pools() {
  const [searchParams, setSearchParams] = useSearchParams()
  const [preview, setPreview] = useState<{ symbol: string; name: string | null } | null>(null)

  const poolsQ = useQuery({ queryKey: QK.pools, queryFn: api.pools, staleTime: 300_000 })
  const pools = poolsQ.data?.pools ?? []
  const active = searchParams.get('pool') || pools[0]?.name || ''
  const rowsQ = useQuery({
    queryKey: QK.poolRows(active),
    queryFn: () => api.poolRows(active),
    enabled: !!active,
    staleTime: 300_000,
  })
  const rows: PoolRow[] = rowsQ.data?.rows ?? []

  const refresh = () => {
    poolsQ.refetch()
    rowsQ.refetch()
  }

  return (
    <div className="min-h-full bg-base p-1.5">
      <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2 overflow-hidden rounded-card border border-border bg-gradient-to-r from-surface/90 to-surface/70 px-3 py-1.5 shadow-[0_1px_3px_hsl(var(--border)/0.4)] backdrop-blur-sm">
        <div className="flex items-center gap-2">
          <Layers className="h-4 w-4 text-accent" />
          <h1 className="text-[16px] font-semibold leading-6 text-foreground">四池</h1>
          {rowsQ.data?.latest_trade_date && (
            <span className="text-[11px] text-muted">行情日 {rowsQ.data.latest_trade_date}</span>
          )}
          {poolsQ.data?.generated_at && (
            <span className="text-[11px] text-muted">池生成 {poolsQ.data.generated_at}</span>
          )}
        </div>
        <button
          onClick={refresh}
          disabled={poolsQ.isFetching || rowsQ.isFetching}
          title="重新拉取 (后端有 300s 缓存)"
          className="inline-flex items-center gap-1 rounded-btn border border-border bg-elevated px-2 py-1 text-[11px] text-secondary transition-colors hover:text-foreground disabled:opacity-50"
        >
          <RefreshCw className={`h-3 w-3 ${poolsQ.isFetching || rowsQ.isFetching ? 'animate-spin' : ''}`} />
          刷新
        </button>
      </div>

      {poolsQ.isLoading ? (
        <div className="flex items-center justify-center gap-2 py-16 text-xs text-muted">
          <Loader2 className="h-4 w-4 animate-spin" /> 加载池列表…
        </div>
      ) : pools.length === 0 ? (
        <div className="rounded-card border border-border bg-surface/60 px-4 py-10 text-center text-xs text-muted">
          暂无池数据 — 请确认 Hermes 产物 D:/hermes/trading_context/pool_codes.json 已生成
        </div>
      ) : (
        <>
          <div className="mb-1.5 flex flex-wrap gap-1">
            {pools.map(p => (
              <button
                key={p.name}
                onClick={() => setSearchParams({ pool: p.name })}
                className={`inline-flex items-center gap-1.5 rounded-md border px-3 py-1.5 text-xs transition-colors ${
                  p.name === active
                    ? 'border-accent/60 bg-accent/10 font-medium text-accent'
                    : 'border-border/60 bg-elevated/25 text-secondary hover:bg-elevated hover:text-foreground'
                }`}
              >
                {p.name}
                <span className={`rounded px-1 py-px font-mono text-[10px] ${
                  p.name === active ? 'bg-accent/20 text-accent' : 'bg-elevated text-muted'
                }`}>
                  {p.count}
                </span>
              </button>
            ))}
          </div>

          <div className="overflow-x-auto rounded-card border border-border bg-surface/60">
            {rowsQ.isLoading ? (
              <div className="flex items-center justify-center gap-2 py-16 text-xs text-muted">
                <Loader2 className="h-4 w-4 animate-spin" /> 加载「{active}」…
              </div>
            ) : rows.length === 0 ? (
              <div className="px-4 py-10 text-center text-xs text-muted">
                「{active}」暂无成员数据
              </div>
            ) : (
              <table className="w-full min-w-[760px] text-xs">
                <thead>
                  <tr className="text-[11px] text-muted">
                    <th className="px-2.5 py-2 text-left font-medium">代码</th>
                    <th className="px-2.5 py-2 text-left font-medium">名称</th>
                    <th className="px-2.5 py-2 text-right font-medium">评分</th>
                    <th className="px-2.5 py-2 text-right font-medium">入池价</th>
                    <th className="px-2.5 py-2 text-right font-medium">现价</th>
                    <th className="px-2.5 py-2 text-right font-medium">距入池%</th>
                    <th className="px-2.5 py-2 text-right font-medium">今日%</th>
                    <th className="px-2.5 py-2 text-right font-medium">连板</th>
                    <th className="px-2.5 py-2 text-left font-medium">概念</th>
                  </tr>
                </thead>
                <tbody>
                  {rows.map(r => (
                    <tr
                      key={r.symbol}
                      onClick={() => setPreview({ symbol: r.full_symbol, name: r.name })}
                      className="cursor-pointer border-t border-border/60 transition-colors hover:bg-elevated/50"
                      title="点击查看个股详情"
                    >
                      <td className="px-2.5 py-2 font-mono text-secondary">{r.symbol}</td>
                      <td className="max-w-[9rem] truncate px-2.5 py-2 font-medium text-foreground">
                        {r.name ?? '-'}
                      </td>
                      <td className="px-2.5 py-2"><ScoreBar score={r.score} /></td>
                      <td className="px-2.5 py-2 text-right font-mono text-secondary">{fmtNum(r.entry_price)}</td>
                      <td className="px-2.5 py-2 text-right font-mono text-foreground">{fmtNum(r.latest_close)}</td>
                      <td className={`px-2.5 py-2 text-right font-mono ${pctCls(r.pct_from_entry)}`}>
                        {fmtPct(r.pct_from_entry)}
                      </td>
                      <td className={`px-2.5 py-2 text-right font-mono ${pctCls(r.change_pct)}`}>
                        {fmtPct(r.change_pct)}
                      </td>
                      <td className="px-2.5 py-2 text-right font-mono">
                        {(r.consecutive_limit_ups ?? 0) >= 1
                          ? <span className="text-bull">{r.consecutive_limit_ups}</span>
                          : <span className="text-muted">-</span>}
                      </td>
                      <td className="px-2.5 py-2">
                        <div className="flex max-w-[16rem] flex-wrap gap-1">
                          {r.concepts.length === 0
                            ? <span className="text-muted">-</span>
                            : r.concepts.map(c => (
                              <span key={c} className="rounded bg-elevated px-1.5 py-0.5 text-[10px] text-secondary">
                                {c}
                              </span>
                            ))}
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
          <div className="mt-1 px-1 text-[10px] leading-relaxed text-muted/70">
            评分=平台内自算(动量0.5+质地0.3+题材热度0.2), 入池价缺记录显示 “-”; 成员/入池价以 Hermes 产物为准。
          </div>
        </>
      )}

      <StockPreviewDialog
        symbol={preview?.symbol ?? null}
        name={preview?.name ?? undefined}
        navList={toNavItems(rows.map(r => ({ symbol: r.full_symbol, name: r.name })))}
        onNavigate={(sym, n) => setPreview(prev => (prev ? { symbol: sym, name: n ?? null } : prev))}
        onClose={() => setPreview(null)}
      />
    </div>
  )
}
