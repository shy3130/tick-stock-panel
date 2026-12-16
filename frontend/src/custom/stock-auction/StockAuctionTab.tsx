import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { ChevronDown, ChevronRight, LoaderCircle, RefreshCw } from 'lucide-react'
import { DatePicker } from '@/components/DatePicker'
import type { StockPreviewSidePanelContext, StockPreviewTabContext } from '@/extensions/types'
import { api } from '@/lib/api'
import { getAuctionConfig, useAuctionSeriesQuery } from '@/lib/intraday-auction'
import { cnToday } from '@/lib/kline'
import { QK } from '@/lib/queryKeys'
import { loadScreenerColumnConfig } from '@/lib/screener-columns'
import { loadColumnConfig } from '@/lib/watchlist-columns'
import { AuctionChart } from './AuctionChart'
import { AUCTION_LABELS, auctionClock, auctionRows, auctionSources, auctionValue, type AuctionMetric } from './auction-data'

const METRIC_MARKERS: Record<AuctionMetric, string> = {
  price: 'bg-accent',
  match: 'bg-warning',
  unmatched: 'bg-muted',
}

async function loadBindings() {
  const [watchlist, screener] = await Promise.all([loadColumnConfig(), loadScreenerColumnConfig()])
  return { watchlist: getAuctionConfig(watchlist), screener: getAuctionConfig(screener) }
}

function AuctionStatus({ message, loading, retry }: { message: string; loading?: boolean; retry?: () => void }) {
  return <div role={retry ? 'alert' : 'status'} className="flex min-h-48 flex-col items-center justify-center gap-3 px-5 py-8 text-center text-sm text-secondary">
    {loading && <LoaderCircle aria-hidden="true" className="h-5 w-5 animate-spin motion-reduce:animate-none" />}
    <span>{message}</span>
    {retry && <button type="button" onClick={retry} className="rounded-btn border border-border bg-elevated px-3 py-1.5 text-xs text-foreground hover:bg-base focus-visible:ring-2 focus-visible:ring-accent/60">重试</button>}
  </div>
}

type Props = StockPreviewTabContext & Partial<Pick<StockPreviewSidePanelContext, 'selectedDate' | 'compact'>>

export default function StockAuctionTab({ symbol, strategyDate, selectedDate: linkedDate, compact }: Props) {
  const [sourceId, setSourceId] = useState<string>()
  const [selection, setSelection] = useState<{ value: string; anchor?: string }>()
  const [detailsOpen, setDetailsOpen] = useState(false)
  const tables = useQuery({ queryKey: QK.extData, queryFn: api.extDataList, staleTime: 30_000 })
  const bindings = useQuery({ queryKey: QK.stockAuctionBindings, queryFn: loadBindings, staleTime: 30_000 })
  const sources = useMemo(() => {
    const watchlist = bindings.data?.watchlist ?? null
    const screener = bindings.data?.screener ?? null
    return auctionSources(tables.data?.items ?? [], strategyDate ? [screener, watchlist] : [watchlist, screener])
  }, [tables.data, bindings.data, strategyDate])
  const source = sources.find(item => item.id === sourceId) ?? sources[0]
  const today = cnToday()
  const anchor = linkedDate ?? strategyDate
  const selectedDate = selection?.anchor === anchor ? selection?.value : undefined
  const date = selectedDate ?? anchor ?? source?.latestDate ?? today
  const symbols = useMemo(() => [symbol], [symbol])
  const quotes = useAuctionSeriesQuery(bindings.isPending ? null : source?.config ?? null, symbols, date)
  const series = quotes.data?.[symbol]
  const rows = useMemo(() => auctionRows(series), [series])
  const last = rows.at(-1)
  const hasUnmatched = rows.some(row => row.unmatched !== undefined)

  if (tables.isPending || bindings.isPending) return <AuctionStatus message="正在读取竞价扩展表…" loading />
  if (tables.isError && !tables.data) return <AuctionStatus message="竞价扩展表加载失败" retry={() => void tables.refetch()} />
  if (!source) return <AuctionStatus message="暂无可用的竞价时序表。可在列表的分时列设置中绑定竞价扩展表。" />

  return <section aria-label="集合竞价" className={`min-w-0 overflow-hidden bg-surface ${compact ? '' : 'rounded-card border border-border'}`}>
    <div className="flex flex-wrap items-center gap-x-3 gap-y-2 border-b border-border/70 bg-elevated/35 px-3 py-2.5 sm:px-4">
      <label className="flex min-w-0 basis-full items-center gap-2 text-xs text-secondary sm:basis-auto">
        <span className="shrink-0">扩展表</span>
        <span className="relative min-w-0 w-full sm:max-w-80">
          <select value={source.id} onChange={event => setSourceId(event.target.value)} title={source.label}
            className="h-8 w-full appearance-none truncate rounded-input border border-border bg-elevated pl-2.5 pr-8 text-xs text-foreground transition-colors hover:border-accent/50 focus-visible:border-accent focus-visible:outline-none">
            {sources.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}
          </select>
          <ChevronDown aria-hidden="true" className="pointer-events-none absolute right-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-secondary" />
        </span>
      </label>
      <div role="group" aria-label="竞价交易日期" className="flex shrink-0 items-center gap-2">
        <span className="text-xs text-secondary">交易日</span>
        <DatePicker value={date} today={today} max={today} onChange={value => setSelection({ value, anchor })} align="left" buttonClassName="h-8" />
      </div>
      <button type="button" aria-label="刷新竞价数据" title="刷新竞价数据" disabled={quotes.isFetching || tables.isFetching}
        onClick={() => { void tables.refetch(); void quotes.refetch() }}
        className="ml-auto inline-flex h-8 shrink-0 items-center gap-1.5 rounded-btn px-2.5 text-xs text-secondary transition-colors hover:bg-elevated hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 disabled:opacity-50">
        <RefreshCw aria-hidden="true" className="h-3.5 w-3.5" />刷新
      </button>
    </div>
    {last ? <>
      <div className="flex flex-col border-b border-border/70 bg-base/45 sm:flex-row sm:items-stretch">
        <dl className="grid min-w-0 flex-1 auto-cols-fr grid-flow-col divide-x divide-border/70">
          {source.metrics.map(metric => {
            const value = last[metric]
            return <div key={metric} className="min-w-0 px-2.5 py-2.5 sm:px-4 sm:py-3">
              <dt className="flex items-center gap-1.5 text-xs text-secondary" title={metric === 'unmatched' ? '正值为买方剩余，负值为卖方剩余' : undefined}>
                <span aria-hidden="true" className={`h-1.5 w-1.5 shrink-0 rounded-full ${METRIC_MARKERS[metric]}`} />
                {AUCTION_LABELS[metric]}
              </dt>
              <dd className={`mt-1 font-mono leading-tight tabular-nums [overflow-wrap:anywhere] ${metric === 'price' ? 'text-lg font-semibold text-blue-700 dark:text-blue-400 sm:text-xl' : 'text-sm font-medium text-foreground sm:text-lg'}`}>
                {auctionValue(metric, value, {})}
                {value !== undefined && source.units[metric] && <> <span className="font-sans text-[11px] font-normal text-secondary">{source.units[metric]}</span></>}
              </dd>
            </div>
          })}
        </dl>
        <div className="flex shrink-0 items-baseline justify-between gap-x-3 border-t border-border/70 px-3 py-1.5 text-[11px] text-secondary sm:flex-col sm:items-end sm:justify-center sm:border-l sm:border-t-0 sm:px-4 sm:py-3">
          <span>末笔 <time className="ml-1 font-mono font-medium text-foreground">{auctionClock(last.time)}</time></span>
          <span><span className="font-mono tabular-nums">{rows.length}</span> 笔快照</span>
        </div>
      </div>
      {quotes.isError && <p role="status" className="bg-elevated/30 px-3 py-2 text-xs text-secondary sm:px-4">刷新失败，当前显示上次读取的数据。</p>}
      <AuctionChart rows={rows} source={source} />
      <details className="group border-t border-border/70" onToggle={event => setDetailsOpen(event.currentTarget.open)}>
        <summary className="flex min-h-10 cursor-pointer list-none flex-wrap items-center justify-between gap-x-3 gap-y-1 px-3 py-2 text-xs text-secondary transition-colors hover:bg-elevated/50 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/60 sm:px-4 [&::-webkit-details-marker]:hidden">
          <span className="flex items-center gap-1.5 font-medium"><ChevronRight aria-hidden="true" className="h-3.5 w-3.5 motion-safe:transition-transform group-open:rotate-90" />逐笔明细</span>
          {hasUnmatched && <span className="flex items-center gap-3 text-[11px]">
            <span className="inline-flex items-center gap-1"><span aria-hidden="true" className="h-1.5 w-1.5 rounded-full bg-bull" />买方剩余</span>
            <span className="inline-flex items-center gap-1"><span aria-hidden="true" className="h-1.5 w-1.5 rounded-full bg-bear" />卖方剩余</span>
          </span>}
        </summary>
        {detailsOpen && <div className="max-h-56 overflow-auto">
          <table aria-label="竞价逐笔明细" className="w-full border-t border-border/70 text-right text-xs tabular-nums">
            <thead className="sticky top-0 bg-elevated text-secondary"><tr>
              <th scope="col" className="px-2.5 py-2 text-left font-medium sm:px-4">时间</th>
              {source.metrics.map(metric => <th key={metric} scope="col" className="whitespace-nowrap px-2.5 py-2 font-medium sm:px-4">{AUCTION_LABELS[metric]}</th>)}
            </tr></thead>
            <tbody>{rows.map(row => <tr key={row.time} className="border-t border-border/45 font-mono even:bg-base/35 hover:bg-elevated/55">
              <td className="px-2.5 py-1.5 text-left text-secondary sm:px-4">{auctionClock(row.time)}</td>
              {source.metrics.map(metric => <td key={metric} className="whitespace-nowrap px-2.5 py-1.5 sm:px-4">{auctionValue(metric, row[metric], source.units)}</td>)}
            </tr>)}</tbody>
          </table>
        </div>}
      </details>
    </> : quotes.isPending ? <AuctionStatus message="正在读取竞价快照…" loading />
      : quotes.isError ? <AuctionStatus message="竞价快照加载失败" retry={() => void quotes.refetch()} />
      : <AuctionStatus message={`${date} 此标的暂无竞价快照，可切换日期或扩展表。`} />}
  </section>
}
