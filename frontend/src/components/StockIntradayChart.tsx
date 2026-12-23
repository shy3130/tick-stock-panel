import { lazy, Suspense, useEffect, useMemo, useState, type ReactNode } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Loader2 } from 'lucide-react'
import { api, type MinuteKlineRow } from '@/lib/api'
import { chartSourceKey } from '@/lib/chartIndicatorQuery'
import { QK } from '@/lib/queryKeys'
import { cnToday, klineMinuteQueryOptions, minuteRefetchInterval } from '@/lib/kline'
import type { DailySummary } from '@/lib/intraday-chart'
import type { ChartPriceLine, ChartRenderer } from '@/lib/chart-types'

const EChartsIntraday = lazy(() => import('./EChartsIntraday').then(m => ({ default: m.EChartsIntraday })))
const LightweightIntraday = lazy(() => import('./charts/LightweightIntraday').then(m => ({ default: m.LightweightIntraday })))
const CustomIntraday = lazy(() => import('./charts/CustomChart').then(m => ({ default: m.CustomIntraday })))

interface Props {
  alignedLayout?: boolean
  customIndicators?: boolean
  strategyReview?: boolean
  symbol: string
  renderer?: ChartRenderer
  date: string | null
  height?: number
  prevClose?: number
  dailySummary?: DailySummary
  className?: string
  toolbarStart?: ReactNode
  linkedPrice?: number | null
  onPriceHover?: (price: number | null) => void
  onPriceDoubleClick?: (price: number, currentPrice: number) => void
  currentPrice?: number
  priceLines?: ChartPriceLine[]
  /** 自动刷新间隔(ms)。undefined/0 = 不轮询(默认)。个股对话框盘中实时刷新时传入。 */
  refetchIntervalMs?: number
}

export function StockIntradayChart({
  alignedLayout = false,
  symbol,
  renderer = 'echarts',
  customIndicators = false,
  strategyReview = false,
  date,
  height = 520,
  prevClose,
  dailySummary,
  className,
  toolbarStart,
  linkedPrice,
  onPriceHover,
  onPriceDoubleClick,
  currentPrice,
  priceLines,
  refetchIntervalMs,
}: Props) {
  const qc = useQueryClient()
  const [minuteDismissed, setMinuteDismissed] = useState(false)
  const historical = !!date && date < cnToday()
  const reviewingHistory = strategyReview && historical

  const minute = useQuery({
    // 轮询上下文 (个股详情) 传 live: 当日盘中后端直接实时拉取最新K,
    // 避免读到分钟增量落盘的上一轮本地分区; 历史日期后端自行忽略 live。
    ...klineMinuteQueryOptions(symbol, date ?? undefined, !historical && refetchIntervalMs != null),
    enabled: !!symbol && !!date,
    refetchInterval: historical ? false : minuteRefetchInterval(refetchIntervalMs),
  })

  const fetchMinute = useMutation({
    mutationFn: () => api.syncMinuteSingle(symbol),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['kline-minute', symbol] })
      qc.invalidateQueries({ queryKey: QK.klineMinute(symbol, date ?? '') })
      qc.resetQueries({ queryKey: QK.minuteBatch() })
      setMinuteDismissed(false)
    },
  })

  const minuteRows: MinuteKlineRow[] = useMemo(
    () => minute.data?.rows.filter(row => row.datetime.slice(0, 10) === date) ?? [],
    [minute.data?.rows, date],
  )
  // source=none 表示本地无数据且 TickFlow 也拉不到 (停牌/复牌延迟/非交易日)
  // 此时不弹"是否获取"询问窗, 只做静态提示, 避免误导用户去拉明知拉不到的数据
  const sourceIsNone = minute.data?.source === 'none'
  // 指数分钟K无本地存储且不支持落库获取 (后端 sync_minute_single 显式拒绝), 不显示获取按钮
  const isIndex = minute.data?.asset_type === 'index'
  const customChart = renderer === 'lightweight' && customIndicators
  const Chart = customChart ? CustomIntraday : renderer === 'lightweight' ? LightweightIntraday : EChartsIntraday
  const chartHeight = renderer === 'lightweight' && !customChart && minute.data?.source === 'local_partial' ? Math.max(260, height - 32) : height
  const partialNotice = minute.data?.source === 'local_partial' ? (
    <div className={`${customChart ? '' : 'mb-1'} flex flex-wrap items-center gap-2 rounded border border-warning/30 bg-warning/5 px-2 py-1 text-[10px] text-warning`}>
      <span>该日分钟数据不完整：{minute.data.covered_bars ?? minute.data.actual ?? minuteRows.length}/{minute.data.expected ?? 240} 根</span>
      {reviewingHistory ? <span>可在数据页补齐该交易日</span> : <button type="button" onClick={() => fetchMinute.mutate()} disabled={fetchMinute.isPending}
        className="ml-auto shrink-0 rounded border border-warning/40 px-1.5 py-0.5 hover:bg-warning/10 disabled:opacity-50">
        {fetchMinute.isPending ? '补齐中…' : '尝试补齐'}
      </button>}
    </div>
  ) : undefined

  useEffect(() => {
    setMinuteDismissed(false)
    onPriceHover?.(null)
  }, [date, onPriceHover])

  if (!symbol || !date) return null

  return (
    <div className={`${className ?? ''} ${alignedLayout ? 'stock-chart-stack' : ''}`} style={{ height: renderer === 'lightweight' && minuteRows.length > 0 ? undefined : height, minHeight: height, flexShrink: 0 }}>
      {minuteRows.length === 0 && toolbarStart && (
        <div className="flex min-h-10 items-center border-b border-border/50 bg-elevated/20 px-3 py-1.5">{toolbarStart}</div>
      )}
      {minuteRows.length === 0 && <div className={alignedLayout ? `${toolbarStart ? 'stock-chart-body' : 'stock-chart-full-state'} h-full` : 'h-full'}>
      {minute.isLoading && <div className="text-xs text-muted py-2">分时加载中…</div>}
      {!minute.isLoading && minuteRows.length === 0 && (
        <>
          {reviewingHistory ? (
            <div className="flex h-full flex-col items-center justify-center gap-2 text-xs text-secondary">
              <span>{date} {minute.isError ? '分时加载失败' : '暂无分时数据'}</span>
              <button type="button" className="rounded-btn px-2 py-1 text-accent hover:bg-elevated"
                disabled={minute.isFetching} onClick={() => void minute.refetch()}>重新加载</button>
            </div>
          ) : fetchMinute.isPending ? (
            <div className="flex items-center justify-center h-full gap-2 text-xs text-accent">
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
              <span>正在获取分钟K数据…</span>
            </div>
          ) : isIndex ? (
            // 指数: 分钟K仅支持实时读取, 无落库获取入口
            <div className="flex items-center justify-center h-full text-xs text-muted">指数暂无分钟数据</div>
          ) : sourceIsNone ? (
            // 数据源确认无此日分钟数据 (停牌/复牌延迟等): 静态提示 + 保留重试
            <div className="flex flex-col items-center justify-center h-full gap-3">
              <div className="text-xs text-muted">该日暂无分钟数据（数据源未提供）</div>
              <button
                onClick={() => fetchMinute.mutate()}
                className="px-4 py-1.5 rounded-btn bg-elevated text-secondary text-xs font-medium hover:bg-elevated/80 transition-colors duration-150"
              >
                重新获取
              </button>
            </div>
          ) : minuteDismissed ? (
            <div className="flex flex-col items-center justify-center h-full gap-3">
              <div className="text-xs text-muted">暂无分钟数据</div>
              <button
                onClick={() => setMinuteDismissed(false)}
                className="px-4 py-1.5 rounded-btn bg-accent/90 text-white text-xs font-medium hover:bg-accent transition-colors duration-150"
              >
                获取分钟K
              </button>
            </div>
          ) : (
            <div className="flex flex-col items-center justify-center h-full gap-4">
              <div className="text-sm text-foreground">是否立即获取最近5日分钟K？</div>
              <div className="flex items-center gap-3">
                <button
                  onClick={() => fetchMinute.mutate()}
                  className="px-4 py-1.5 rounded-btn bg-accent/90 text-white text-xs font-medium hover:bg-accent transition-colors duration-150"
                >
                  确定
                </button>
                <button
                  onClick={() => setMinuteDismissed(true)}
                  className="px-4 py-1.5 rounded-btn bg-elevated text-secondary text-xs hover:bg-elevated/80 transition-colors duration-150"
                >
                  取消
                </button>
              </div>
            </div>
          )}
        </>
      )}
      </div>}
      {minuteRows.length > 0 && (
        <div className={alignedLayout ? 'stock-chart-stack' : undefined}>
          {!customChart && partialNotice}
          <Suspense fallback={<>
            {toolbarStart && <div className="flex min-h-10 items-center border-b border-border/50 bg-elevated/20 px-3 py-1.5">{toolbarStart}</div>}
            <div className="px-3 py-4 text-xs text-muted">正在加载图表…</div>
          </>}>
          <Chart
            alignedLayout={alignedLayout}
            {...(customChart ? { chartNotice: partialNotice } : {})}
            {...(customChart ? { indicatorSource: chartSourceKey(minute.data?.rows, minute.dataUpdatedAt, date ?? undefined) } : {})}
            assetType={minute.data?.asset_type}
            symbol={symbol}
            data={minuteRows}
            height={chartHeight}
            prevClose={minute.data?.prev_close ?? prevClose}
            dailySummary={dailySummary}
            date={date}
            priceLimit={minute.data?.price_limit ?? undefined}
            onPriceHover={onPriceHover}
            linkedPrice={linkedPrice}
            toolbarStart={toolbarStart}
            onPriceDoubleClick={onPriceDoubleClick}
            currentPrice={currentPrice}
            priceLines={priceLines}
          />
          </Suspense>
        </div>
      )}
    </div>
  )
}
