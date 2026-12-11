import { useEffect, useState, useCallback, useMemo } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { X } from 'lucide-react'
import { type KlineRow } from '@/lib/api'
import { klineDailyQueryOptions, klineMinuteQueryOptions, klineMinuteRangeQueryOptions, DEFAULT_INTRADAY_DAYS, cnToday } from '@/lib/kline'
import { useQuoteSubscription } from '@/lib/useQuoteSubscription'
import { StockInfoBar } from '@/components/StockInfoBar'
import { StockInfoBarCustomizer } from '@/components/StockInfoBarCustomizer'
import { StockDailyKChart, getDefaultRange, toOHLC } from '@/components/StockDailyKChart'
import { StockIntradayChart } from '@/components/StockIntradayChart'
import { financialMetricsQueryOptions, useFinancialMetrics, useFinancialShares } from '@/lib/useFinancials'
import { useCapabilities } from '@/lib/useSharedQueries'
import { scheduleNeighborPrefetch } from '@/lib/neighborPrefetch'
import type { ChartMarker, ChartPriceLine, ChartRange, ChartRenderer } from '@/lib/chart-types'
import { dailyChartHeight } from '@/lib/chart-layout'
import './charts/chart-comparison.css'
import { buildInfoExtColumnsParam } from '@/lib/stock-info-fields'
import { useStockInfoBarLayout } from '@/lib/useStockInfoBarLayout'

interface Props {
  customIndicators?: boolean
  symbol: string
  onAssetType?: (assetType: 'stock' | 'etf' | 'index') => void
  renderer?: ChartRenderer
  /** 详情顶栏已有名称时可隐藏报价条的重复身份；独立面板默认保留。 */
  showQuoteIdentity?: boolean
  showInfoBarCustomizer?: boolean
  /** 宿主可让信息条快捷入口共用其配置弹窗。 */
  onCustomizeInfoBar?: () => void
  height?: number
  showIntraday?: boolean
  className?: string
  /** 当用户点击蜡烛选中日期时回调（用于外部自动开启分时图）。 */
  onSelectDate?: (date: string) => void
  /** 回放等场景可控制分时日期；未传时沿用自动选择最新日的行为。 */
  selectedDate?: string | null
  /** 策略日同时用作日 K 标记和分时初始日期，点击其他蜡烛仍可联动。 */
  strategyDate?: string
  onIntradayClose?: () => void
  /** 外部传入的日期范围 */
  dateRange?: { start: string; end: string }
  markers?: ChartMarker[]
  ranges?: ChartRange[]
  priceLines?: ChartPriceLine[]
  showLimitMarkers?: boolean
  showMarkerToggle?: boolean
  /** 加监控回调 (传入后信息条显示 RadioTower 图标) */
  onMonitor?: () => void
  onPriceDoubleClick?: (price: number, currentPrice: number) => void
  /** 自选操作（传入后信息条显示 Star 图标） */
  inWatchlist?: boolean
  onAddToWatchlist?: (groupId: string | null) => void
  onRemoveFromWatchlist?: () => void
  watchlistPending?: boolean
  /** 分时图自动刷新间隔(ms)。undefined = 不轮询。个股对话框盘中实时刷新时传入。 */
  refetchIntervalMs?: number
  /** 只渲染信息条, 隐藏图表 (用于分时 tab 共享信息条) */
  infoBarOnly?: boolean
  /** 邻近预取目标 (切股导航的左右邻股): 提前拉取其日K/财务/分时缓存, 切换瞬间免 loading */
  prefetchSymbols?: string[]
  /** 多日分时周期 (分时 tab 使用): 预取邻股 klineMinuteRange 时用同一 days, 保证 queryKey 命中 */
  intradayDays?: number
  /** 日K/分时并排时日K图占宽 (默认 1:1; 弹窗内图表信息栏较宽需更多空间时传 flex-[1.4] 之类) */
  dailyKlineFlex?: string
  /** 初始可见蜡烛根数 (默认 60); 'all' = 初始适配显示全部数据 (用于全区间回放) */
  visibleBars?: number | 'all'
  /** 加入自选日 (北京时间 YYYY-MM-DD); 有值时日K主图绘制「自选」竖虚线 */
  addedDate?: string | null
}

export { getDefaultRange }

function latestDisclosed<T extends { announce_date?: string | null; period_end: string }>(records: T[] | undefined, date: string): T | undefined {
  return records?.reduce<T | undefined>((latest, record) => {
    if (!record.announce_date || record.announce_date.slice(0, 10) > date) return latest
    if (!latest || record.period_end > latest.period_end
      || (record.period_end === latest.period_end && record.announce_date > latest.announce_date!)) return record
    return latest
  }, undefined)
}

export function StockPanel({
  symbol,
  onAssetType,
  renderer = 'echarts',
  showQuoteIdentity = true,
  showInfoBarCustomizer = true,
  onCustomizeInfoBar,
  height = 520,
  showIntraday = true,
  className,
  onSelectDate,
  selectedDate: controlledSelectedDate,
  strategyDate,
  onIntradayClose,
  dateRange: externalDateRange,
  markers,
  ranges,
  priceLines,
  showLimitMarkers = true,
  showMarkerToggle = true,
  onMonitor,
  onPriceDoubleClick,
  inWatchlist,
  onAddToWatchlist,
  onRemoveFromWatchlist,
  watchlistPending,
  refetchIntervalMs,
  infoBarOnly = false,
  prefetchSymbols,
  intradayDays = DEFAULT_INTRADAY_DAYS,
  dailyKlineFlex = 'flex-1',
  visibleBars,
  addedDate,
  customIndicators = false,
}: Props) {
  const [linkedPrice, setLinkedPrice] = useState<number | null>(null)
  const [userDateSelection, setUserDateSelection] = useState<{ symbol: string; date: string; strategyDate?: string } | null>(null)
  const [intradayDismissed, setIntradayDismissed] = useState(false)
  const { fields } = useStockInfoBarLayout()
  const [customizerOpen, setCustomizerOpen] = useState(false)
  const extColumns = useMemo(() => buildInfoExtColumnsParam(fields), [fields])

  // 财务指标：仅当信息条配置含可见的财务字段且用户具备财务数据能力 (financial) 时才请求
  // 无能力时跳过请求, 避免后端抛 CapabilityDenied (403) 导致 free/starter 档弹错误提示
  const { data: caps } = useCapabilities()
  const hasFinancialCap = !!caps?.capabilities?.['financial']
  const hasFinanceField = useMemo(
    () => fields.some(f => f.visible && f.source.type === 'builtin'
      && ['eps', 'bps', 'roe', 'pe_ttm', 'pb', 'gross_margin', 'net_margin', 'debt_ratio', 'revenue_yoy', 'net_income_yoy'].includes(f.source.key)),
    [fields],
  )
  const financials = useFinancialMetrics(hasFinanceField && hasFinancialCap ? symbol : undefined)

  const defaultDateRange = getDefaultRange()
  const rangeStart = externalDateRange?.start ?? defaultDateRange.start
  const rangeEnd = externalDateRange?.end ?? defaultDateRange.end
  const today = cnToday()
  const historicalStrategy = !!strategyDate && strategyDate < today
  const historicalQuote = !!strategyDate && rangeEnd < today
  const needsShareHistory = historicalQuote && hasFinancialCap && fields.some(field => field.visible
    && field.source.type === 'builtin' && ['market_cap', 'float_market_cap', 'turnover'].includes(field.source.key))
  const shares = useFinancialShares(needsShareHistory ? symbol : undefined)
  const dateRange = useMemo(() => ({ start: rangeStart, end: rangeEnd }), [rangeStart, rangeEnd])
  useQuoteSubscription(symbol, rangeEnd >= today)

  // 日K查询由本组件持有 (与 StockDailyKChart 共享同一 cache key/配置, 只发一次请求)。
  // 信息条直接读 query data: 切股到已预取邻股时首帧即有数据, 配合 StockInfoBar 加载态占位,
  // 弹窗整体高度在切换瞬间不塌陷 (不抖动)。
  const kline = useQuery({ ...klineDailyQueryOptions(symbol, dateRange, extColumns), enabled: !!symbol })
  const rawRows: KlineRow[] = kline.data?.rows ?? []
  // OHLC 视图用于日期选中/昨收价推导 (与图表侧同口径)
  const rows = useMemo(() => toOHLC(rawRows), [rawRows])
  const stockInfo = kline.data?.stock_info
  const name = kline.data?.name
  useEffect(() => {
    if (kline.data?.asset_type) onAssetType?.(kline.data.asset_type)
  }, [kline.data?.asset_type, onAssetType])

  const handleDateClick = useCallback((date: string) => {
    setUserDateSelection({ symbol, date, strategyDate })
    setIntradayDismissed(false)
    onSelectDate?.(date)
  }, [symbol, strategyDate, onSelectDate])

  // 当前日K就绪后, 等可见查询空闲再串行预取邻股, 避免首屏争抢带宽。
  // 按当前视图按需预取: 日K视图只预取日K+单日分时(+财务), 不把分时tab的 minute-range
  // 和无date分钟请求混进日K切股热路径 (否则切走后还会给旧股补发无date分时与多日分时)。
  const qc = useQueryClient()
  const prefetchKey = prefetchSymbols?.join(',') ?? ''
  useEffect(() => {
    if (!symbol || !prefetchKey || !kline.isSuccess || kline.isPlaceholderData) return
    const tasks: Array<() => Promise<unknown>> = []
    for (const s of new Set(prefetchKey.split(',').filter(Boolean))) {
      if (s === symbol) continue
      let lastDate: string | undefined
      tasks.push(async () => {
        const res = await qc.fetchQuery({ ...klineDailyQueryOptions(s, dateRange, extColumns), staleTime: 30_000 })
        const date = res?.rows?.at(-1)?.date
        lastDate = date ? String(date).slice(0, 10) : undefined
      })
      if ((!infoBarOnly && showIntraday && !intradayDismissed) || (infoBarOnly && strategyDate)) {
        // 独立排队, 切股/关闭后的日K响应不会继续级联分钟请求。
        tasks.push(async () => {
          const date = strategyDate || lastDate
          if (date) await qc.prefetchQuery({ ...klineMinuteQueryOptions(s, date, !historicalStrategy), staleTime: 30_000 })
        })
      }
      if (hasFinanceField && hasFinancialCap) {
        tasks.push(() => qc.prefetchQuery(financialMetricsQueryOptions(s)))
      }
      if (infoBarOnly && !strategyDate) {
        tasks.push(() => qc.prefetchQuery({ ...klineMinuteRangeQueryOptions(s, intradayDays), staleTime: 30_000 }))
        tasks.push(() => qc.prefetchQuery({ ...klineMinuteQueryOptions(s, undefined, true), staleTime: 30_000 }))
      }
    }
    return scheduleNeighborPrefetch(qc, symbol, tasks, 200)
  }, [prefetchKey, symbol, dateRange, strategyDate, historicalStrategy, extColumns, hasFinanceField, hasFinancialCap, infoBarOnly, showIntraday, intradayDismissed, intradayDays, qc, kline.isSuccess, kline.isPlaceholderData])

  // symbol 变化时清空跨图联动悬停价; 分时选中日按 symbol 派生, 切股到已预取邻股首帧即有,
  // 不再经 useEffect 先置空再回填导致右侧分时列闪退重挂。
  useEffect(() => {
    setLinkedPrice(null)
  }, [symbol])

  const latestRowDate = showIntraday && rows.length > 0 ? rows[rows.length - 1].date : null
  const internalSelectedDate = userDateSelection?.symbol === symbol && userDateSelection.strategyDate === strategyDate
    ? userDateSelection.date : strategyDate ?? latestRowDate
  const selectedDate = controlledSelectedDate === undefined ? internalSelectedDate : controlledSelectedDate

  const selectedIdx = selectedDate ? rows.findIndex(r => r.date === selectedDate) : -1
  const selectedRow = selectedIdx >= 0 ? rows[selectedIdx] : undefined
  const prevClose = selectedIdx > 0
    ? rows[selectedIdx - 1].close
    : undefined
  const intradayColumnVisible = showIntraday && !intradayDismissed && (
    !!selectedDate || (renderer === 'lightweight' && customIndicators && kline.isPending)
  )
  const pairedCharts = renderer === 'lightweight' && customIndicators && intradayColumnVisible
  if (!symbol) return null

  // 财务指标最新一期（metrics 按 period_end 排序，取首项）
  const financialMetrics = historicalQuote
    ? latestDisclosed(financials.data?.data, rangeEnd)
    : financials.data?.data?.[0]
  const historicalShares = historicalQuote ? latestDisclosed(shares.data?.data, rangeEnd) : undefined
  const missingStrategyBar = strategyDate && rangeStart <= strategyDate && strategyDate <= rangeEnd
    && kline.isSuccess && !kline.isPlaceholderData && !rows.some(row => row.date === strategyDate)

  return (
    <div className={`${className ?? ''} ${renderer === 'lightweight' && customIndicators ? 'stock-chart-pair-container' : ''}`}>
      {missingStrategyBar && (
        <p className="pb-3 text-xs text-secondary">{strategyDate} 暂无日 K 行情</p>
      )}
      {(!missingStrategyBar || rangeEnd !== strategyDate) && <StockInfoBar
        freshness={kline.data?.quote_freshness}
        assetType={kline.data?.asset_type}
        symbol={symbol}
        showIdentity={showQuoteIdentity}
        name={name}
        stockInfo={historicalQuote ? {
          ...stockInfo,
          total_shares: historicalShares?.total_shares ?? undefined,
          float_shares: historicalShares?.float_shares ?? undefined,
        } : stockInfo}
        rows={rawRows}
        fields={fields}
        onCustomize={showInfoBarCustomizer ? onCustomizeInfoBar ?? (() => setCustomizerOpen(true)) : undefined}
        financialMetrics={financialMetrics}
        onMonitor={onMonitor}
        inWatchlist={inWatchlist}
        onAddToWatchlist={onAddToWatchlist}
        onRemoveFromWatchlist={onRemoveFromWatchlist}
        watchlistPending={watchlistPending}
        addedDate={addedDate}
      />}

      {customizerOpen && <StockInfoBarCustomizer onClose={() => setCustomizerOpen(false)} />}

      {infoBarOnly ? null : (
      <div className={pairedCharts ? 'stock-chart-pair overflow-hidden rounded-lg border border-border/70' : renderer === 'lightweight'
        ? `grid min-w-0 grid-cols-1 items-start overflow-hidden rounded-lg border border-border/70 ${showIntraday && selectedDate && !intradayDismissed ? 'xl:grid-cols-[minmax(0,1.3fr)_minmax(0,1fr)]' : ''}`
        : 'flex gap-3 items-start'}>
        <StockDailyKChart
          alignedLayout={pairedCharts}
          customIndicators={customIndicators}
          symbol={symbol}
          renderer={renderer}
          height={height}
          className={pairedCharts ? 'stock-chart-column stock-chart-column--daily min-w-0' : renderer === 'lightweight' ? 'min-w-0' : `${dailyKlineFlex} min-w-0`}
          dateRange={dateRange}
          markers={markers}
          strategyDate={strategyDate}
          ranges={ranges}
          priceLines={priceLines}
          showLimitMarkers={showLimitMarkers}
          showMarkerToggle={showMarkerToggle}
          linkedPrice={linkedPrice}
          onDateClick={handleDateClick}
          onPriceDoubleClick={onPriceDoubleClick}
          visibleBars={visibleBars ?? (renderer === 'lightweight' ? undefined : showIntraday ? 40 : 60)}
          extColumns={extColumns}
          addedDate={addedDate}
        />

        {intradayColumnVisible && (
          <div className={pairedCharts ? 'stock-chart-column stock-chart-column--minute relative min-w-0 border-border/60' : renderer === 'lightweight' ? 'relative min-w-0 border-t border-border/60 xl:border-l xl:border-t-0' : 'relative flex-1 min-w-0 border-l border-border pl-3'}>
            <button
              onClick={() => onIntradayClose ? onIntradayClose() : setIntradayDismissed(true)}
              className={renderer === 'lightweight' ? 'absolute right-2 top-2 z-10 flex h-6 w-6 items-center justify-center rounded text-muted transition-colors hover:bg-elevated hover:text-foreground' : 'absolute -left-1.5 -top-1.5 z-10 flex h-5 w-5 items-center justify-center rounded-full border border-border bg-surface text-muted shadow-sm transition-colors hover:text-foreground hover:bg-elevated'}
              title="收起分时图"
              aria-label="收起分时图"
            >
              <X className="h-3 w-3" />
            </button>
            {selectedDate ? (
              <StockIntradayChart
                alignedLayout={pairedCharts}
                customIndicators={customIndicators}
                strategyReview={!!strategyDate}
                symbol={symbol}
                renderer={renderer}
                date={selectedDate}
                height={renderer === 'lightweight' && !customIndicators ? dailyChartHeight(height, 1) : height}
                prevClose={prevClose}
                dailySummary={selectedRow}
                onPriceHover={setLinkedPrice}
                onPriceDoubleClick={onPriceDoubleClick}
                currentPrice={rows[rows.length - 1]?.close}
                priceLines={priceLines}
                refetchIntervalMs={refetchIntervalMs}
              />
            ) : (
              <div className={pairedCharts ? 'stock-chart-stack' : undefined} style={{ minHeight: height }}>
                <div className={pairedCharts ? 'stock-chart-full-state px-3 py-2 text-xs text-muted' : 'px-3 py-2 text-xs text-muted'}>
                  分时加载中…
                </div>
              </div>
            )}
          </div>
        )}
      </div>
      )}
    </div>
  )
}
