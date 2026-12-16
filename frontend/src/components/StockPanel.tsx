import { useEffect, useState, useCallback, useMemo, useRef, type ReactNode } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { X } from 'lucide-react'
import { api, type KlineRow, type MinuteKlineSession } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { klineDailyQueryOptions, klineMinuteQueryOptions, klineMinuteRangeQueryOptions, minuteRefetchInterval, DEFAULT_INTRADAY_DAYS, cnToday } from '@/lib/kline'
import type { ChartPeriodSpec } from '@/lib/kline-periods'
import { resampleDailyBars, sliceDailyRowsWithWarmup, type ResampledDailyRow } from '@/lib/kline-resample'
import { resampleMinuteSessions } from '@/lib/minute-resample'
import { mergeMinuteRows } from '@/lib/minuteBatchIncremental'
import { useQuoteSubscription } from '@/lib/useQuoteSubscription'
import { StockInfoBar } from '@/components/StockInfoBar'
import { StockInfoBarCustomizer } from '@/components/StockInfoBarCustomizer'
import { StockDailyKChart, getDefaultRange, toOHLC } from '@/components/StockDailyKChart'
import { StockIntradayChart } from '@/components/StockIntradayChart'
import { financialMetricsQueryOptions, useFinancialMetrics, useFinancialShares } from '@/lib/useFinancials'
import { useCapabilities, useCapabilityMatrix } from '@/lib/useSharedQueries'
import { scheduleNeighborPrefetch } from '@/lib/neighborPrefetch'
import type { ChartMarker, ChartPriceLine, ChartRange, ChartRenderer, DailyMarkerStyle, OHLC } from '@/lib/chart-types'
import { dailyChartHeight } from '@/lib/chart-layout'
import './charts/chart-comparison.css'
import { buildInfoExtColumnsParam } from '@/lib/stock-info-fields'
import { useStockInfoBarLayout } from '@/lib/useStockInfoBarLayout'

export interface StockPanelSideContext {
  selectedDate: string | null
  anchorDate?: string
  dailySummary?: OHLC
  prevClose?: number
  linkedPrice: number | null
  onPriceHover: (price: number | null) => void
  loading: boolean
}

interface SidePanel {
  id: string
  regionId?: string
  visible: boolean
  intraday: boolean
  render: (context: StockPanelSideContext) => ReactNode
}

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
  defaultMarkerStyle?: DailyMarkerStyle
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
  /** 隐藏面板自带信息条（宿主常驻报价条时启用） */
  hideInfoBar?: boolean
  /** 当前展示周期（默认日 K；支持周/月/季/年/自定义N日/分钟K） */
  period?: ChartPeriodSpec
  /** 日 K 请求是否省略预计算指标列（长历史周/月K与自定义指标下开启省流量） */
  compactDaily?: boolean
  /** 展示区间起点（底座日 K 拉取更长历史时按该起点+预热切片送指标） */
  displayStart?: string
  /** 分钟周期回看天数 */
  minuteDays?: number
  /** 插入图表工具栏标题旁的区间控制 */
  rangeControl?: ReactNode
  /** 受控切换右侧分时回调 */
  onToggleSideIntraday?: () => void
  /** 将日 K 底座最新收盘价同步给宿主（供点位提醒等取现价） */
  onLatestPrice?: (price: number | null) => void
  /** 个股详情的对照面板；缺省时沿用独立面板的分时栏。 */
  sidePanel?: SidePanel
  embedded?: boolean
  /** 两图共用的日线请求区间及分钟天数，各自仍按展示区间切片。 */
  historyDateRange?: { start: string; end: string }
  minuteQueryDays?: number
  minuteAsOf?: string
  skipMinuteAutoSync?: boolean
  focusDate?: string | null
  comparisonPrice?: number | null
  onPriceHover?: (price: number | null) => void
}

export { getDefaultRange }

const EMPTY_ROWS: KlineRow[] = []
const MINUTE_UNAVAILABLE = '分钟数据暂不可用，请前往「设置 → 数据源」配置。'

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
  defaultMarkerStyle,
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
  hideInfoBar = false,
  period,
  compactDaily = false,
  displayStart,
  minuteDays = 20,
  rangeControl,
  onToggleSideIntraday,
  onLatestPrice,
  sidePanel,
  embedded = false,
  historyDateRange,
  minuteQueryDays = minuteDays,
  minuteAsOf: explicitMinuteAsOf,
  skipMinuteAutoSync = false,
  focusDate,
  comparisonPrice,
  onPriceHover,
}: Props) {
  const [linkedPrice, setLinkedPrice] = useState<number | null>(null)
  const [hover, setHover] = useState<{ scope: string; from: 'primary' | 'side'; price: number } | null>(null)
  const [userDateSelection, setUserDateSelection] = useState<{ symbol: string; date: string; strategyDate?: string } | null>(null)
  const [intradayDismissed, setIntradayDismissed] = useState(false)
  const { fields } = useStockInfoBarLayout()
  const [customizerOpen, setCustomizerOpen] = useState(false)
  const extColumns = useMemo(() => buildInfoExtColumnsParam(fields), [fields])

  // 财务指标：仅当信息条配置含可见的财务字段且用户具备财务数据能力 (financial) 时才请求
  // 无能力时跳过请求, 避免后端抛 CapabilityDenied (403) 导致 free/starter 档弹错误提示
  const { data: caps } = useCapabilities()
  const { data: matrix } = useCapabilityMatrix()
  const hasFinancialCap = !!caps?.capabilities?.['financial']
  const minuteCap = matrix?.capabilities?.find(c => c.id === 'minute')
  const minuteUsable = minuteCap ? !!minuteCap.usable : true
  const hasFinanceField = useMemo(
    () => fields.some(f => f.visible && f.source.type === 'builtin'
      && ['eps', 'bps', 'roe', 'pe_ttm', 'pb', 'gross_margin', 'net_margin', 'debt_ratio', 'revenue_yoy', 'net_income_yoy'].includes(f.source.key)),
    [fields],
  )
  const financials = useFinancialMetrics(!hideInfoBar && hasFinanceField && hasFinancialCap ? symbol : undefined)

  const defaultDateRange = getDefaultRange()
  const rangeStart = externalDateRange?.start ?? defaultDateRange.start
  const rangeEnd = externalDateRange?.end ?? defaultDateRange.end
  const today = cnToday()
  const historicalStrategy = !!strategyDate && strategyDate < today
  const historicalQuote = !!strategyDate && rangeEnd < today
  const needsShareHistory = !hideInfoBar && historicalQuote && hasFinancialCap && fields.some(field => field.visible
    && field.source.type === 'builtin' && ['market_cap', 'float_market_cap', 'turnover'].includes(field.source.key))
  const shares = useFinancialShares(needsShareHistory ? symbol : undefined)
  const dateRange = useMemo(() => ({ start: rangeStart, end: rangeEnd }), [rangeStart, rangeEnd])
  useQuoteSubscription(symbol, !hideInfoBar && rangeEnd >= today)

  const isMinutePeriod = period?.family === 'minute'
  const isNativeDaily = !period || (period.unit === 'day' && period.multiplier === 1)
  const legacyIntraday = showIntraday && !sidePanel && !embedded
  const queryRange = historyDateRange ?? dateRange

  // 日K查询由本组件持有 (与 StockDailyKChart 共享同一 cache key/配置, 只发一次请求)。
  // 信息条直接读 query data: 切股到已预取邻股时首帧即有数据, 配合 StockInfoBar 加载态占位,
  // 弹窗整体高度在切换瞬间不塌陷 (不抖动)。
  const kline = useQuery({
    ...klineDailyQueryOptions(symbol, queryRange, extColumns, compactDaily),
    enabled: !!symbol && (!isMinutePeriod || legacyIntraday),
  })
  const sourceRows = kline.data?.rows ?? EMPTY_ROWS
  const rawRows = useMemo(() => queryRange.start === rangeStart && queryRange.end === rangeEnd
    ? sourceRows
    : sourceRows.filter(row => rangeStart <= row.date.slice(0, 10) && row.date.slice(0, 10) <= rangeEnd),
  [sourceRows, queryRange.start, queryRange.end, rangeStart, rangeEnd])
  // OHLC 视图用于日期选中/昨收价推导 (与图表侧同口径)
  const rows = useMemo(() => toOHLC(rawRows), [rawRows])
  const stockInfo = kline.data?.stock_info
  const name = kline.data?.name
  useEffect(() => {
    if (kline.data?.asset_type) onAssetType?.(kline.data.asset_type)
  }, [kline.data?.asset_type, onAssetType])
  useEffect(() => {
    if (!onLatestPrice) return
    const last = rawRows.at(-1)
    onLatestPrice(typeof last?.close === 'number' && Number.isFinite(last.close) ? last.close : null)
  }, [rawRows, onLatestPrice])

  // 分钟 K 周期数据管道（复用多日分钟存储 + 实时最新分钟线 + 自动补齐）
  const minuteAsOf = explicitMinuteAsOf ?? (historicalStrategy ? strategyDate : undefined)
  const minuteHistory = useQuery({
    ...klineMinuteRangeQueryOptions(symbol, minuteQueryDays, minuteAsOf),
    enabled: !!symbol && isMinutePeriod && !infoBarOnly && minuteUsable,
  })
  const minuteLatest = useQuery({
    ...klineMinuteQueryOptions(symbol, minuteAsOf, !minuteAsOf),
    enabled: !!symbol && isMinutePeriod && !infoBarOnly && minuteUsable,
    refetchInterval: minuteRefetchInterval(minuteAsOf ? undefined : refetchIntervalMs),
  })
  const qc = useQueryClient()
  const autoSyncRef = useRef<string | null>(null)
  const autoSyncFailsRef = useRef<Map<string, number>>(new Map())
  const syncMinute = useMutation({
    mutationFn: () => api.syncMinuteSingle(symbol, minuteQueryDays),
    onSuccess: async () => {
      await Promise.all([
        qc.invalidateQueries({ queryKey: ['kline-minute-range', symbol] }),
        qc.invalidateQueries({ queryKey: ['kline-minute', symbol] }),
        qc.resetQueries({ queryKey: QK.minuteBatch() }),
      ])
    },
    onError: () => {
      const failKey = `${symbol}:${minuteQueryDays}`
      autoSyncFailsRef.current.set(failKey, (autoSyncFailsRef.current.get(failKey) ?? 0) + 1)
      autoSyncRef.current = null
    },
  })
  const isMinuteIndex = minuteHistory.data?.asset_type === 'index' || minuteLatest.data?.asset_type === 'index'
  const minuteSessions = useMemo(() => {
    if (!isMinutePeriod) return []
    const byDate = new Map<string, MinuteKlineSession>()
    for (const session of minuteHistory.data?.sessions ?? []) {
      if (!minuteAsOf || session.date <= minuteAsOf) byDate.set(session.date, session)
    }
    const latestDate = minuteLatest.data?.date
    const latestRows = minuteLatest.data?.rows ?? []
    if (latestDate && (!minuteAsOf || latestDate === minuteAsOf) && latestRows.length > 0) {
      const existing = byDate.get(latestDate)
      const existingTail = existing?.rows.at(-1)?.datetime
      if (!existingTail || existingTail <= latestRows.at(-1)!.datetime) {
        byDate.set(latestDate, {
          date: latestDate,
          prev_close: minuteLatest.data?.prev_close ?? existing?.prev_close ?? null,
          rows: existing ? mergeMinuteRows(existing.rows, latestRows) : latestRows,
        })
      }
    }
    return Array.from(byDate.values()).sort((a, b) => a.date.localeCompare(b.date)).slice(-minuteDays)
  }, [isMinutePeriod, minuteHistory.data?.sessions, minuteLatest.data, minuteAsOf, minuteDays])

  const localMinuteCount = minuteHistory.data?.sessions?.length ?? 0
  const minuteLoading = isMinutePeriod && minuteSessions.length === 0 && (minuteHistory.isLoading || minuteLatest.isLoading)
  useEffect(() => {
    if (!symbol || !isMinutePeriod || !minuteUsable || minuteAsOf || isMinuteIndex || infoBarOnly || skipMinuteAutoSync) return
    if (!minuteHistory.isSuccess || minuteHistory.isPlaceholderData || minuteLoading || localMinuteCount >= minuteQueryDays) return
    if (syncMinute.isPending) return
    const key = `${symbol}:${minuteQueryDays}`
    if (autoSyncRef.current === key || (autoSyncFailsRef.current.get(key) ?? 0) >= 2) return
    autoSyncRef.current = key
    syncMinute.mutate()
  }, [symbol, isMinutePeriod, minuteUsable, minuteAsOf, isMinuteIndex, infoBarOnly, skipMinuteAutoSync, minuteHistory.isSuccess, minuteHistory.isPlaceholderData, minuteLoading, localMinuteCount, minuteQueryDays, syncMinute.isPending])

  const resampledRows = useMemo<ResampledDailyRow[] | undefined>(() => {
    if (isMinutePeriod) {
      return resampleMinuteSessions(minuteSessions, period!.multiplier) as unknown as ResampledDailyRow[]
    }
    if (!period || isNativeDaily) {
      if (displayStart && rawRows.length > 0) {
        return sliceDailyRowsWithWarmup(rawRows, displayStart) as ResampledDailyRow[]
      }
      if (historyDateRange) return rawRows
      return undefined
    }
    return resampleDailyBars(rawRows, period)
  }, [isMinutePeriod, isNativeDaily, minuteSessions, period, rawRows, displayStart, historyDateRange])

  const handleDateClick = useCallback((date: string) => {
    setUserDateSelection({ symbol, date: date.slice(0, 10), strategyDate })
    if (!onToggleSideIntraday) setIntradayDismissed(false)
    onSelectDate?.(date)
  }, [symbol, strategyDate, onSelectDate, onToggleSideIntraday])

  // 当前日K就绪后, 等可见查询空闲再串行预取邻股, 避免首屏争抢带宽。
  // 按当前视图按需预取: 日K视图只预取日K+单日分时(+财务), 不把分时tab的 minute-range
  // 和无date分钟请求混进日K切股热路径 (否则切走后还会给旧股补发无date分时与多日分时)。
  const prefetchKey = prefetchSymbols?.join(',') ?? ''
  const prefetchSideMinute = !!sidePanel?.visible && sidePanel.intraday && minuteUsable
  useEffect(() => {
    if (!symbol || !prefetchKey || !kline.isSuccess || kline.isPlaceholderData) return
    const tasks: Array<() => Promise<unknown>> = []
    const singleStrategyDay = !!strategyDate && intradayDays === 1
    for (const s of new Set(prefetchKey.split(',').filter(Boolean))) {
      if (s === symbol) continue
      let lastDate: string | undefined
      tasks.push(async () => {
        const res = await qc.fetchQuery({ ...klineDailyQueryOptions(s, queryRange, extColumns, compactDaily), staleTime: 30_000 })
        const date = res?.rows?.at(-1)?.date
        lastDate = date ? String(date).slice(0, 10) : undefined
      })
      if ((!infoBarOnly && ((legacyIntraday && !intradayDismissed) || prefetchSideMinute)) || (infoBarOnly && singleStrategyDay)) {
        // 独立排队, 切股/关闭后的日K响应不会继续级联分钟请求。
        tasks.push(async () => {
          const date = strategyDate || lastDate
          if (date) await qc.prefetchQuery({ ...klineMinuteQueryOptions(s, date, !historicalStrategy), staleTime: 30_000 })
        })
      }
      if (!hideInfoBar && hasFinanceField && hasFinancialCap) {
        tasks.push(() => qc.prefetchQuery(financialMetricsQueryOptions(s)))
      }
      if ((infoBarOnly && !singleStrategyDay) || isMinutePeriod) {
        const asOf = historicalStrategy ? strategyDate : undefined
        const rangeDays = isMinutePeriod ? minuteQueryDays : intradayDays
        tasks.push(() => qc.prefetchQuery({ ...klineMinuteRangeQueryOptions(s, rangeDays, asOf), staleTime: 30_000 }))
        tasks.push(() => qc.prefetchQuery({ ...klineMinuteQueryOptions(s, asOf, !asOf), staleTime: 30_000 }))
      }
    }
    return scheduleNeighborPrefetch(qc, symbol, tasks, 200)
  }, [prefetchKey, symbol, queryRange, strategyDate, historicalStrategy, extColumns, compactDaily, hideInfoBar, hasFinanceField, hasFinancialCap, infoBarOnly, legacyIntraday, prefetchSideMinute, intradayDismissed, intradayDays, isMinutePeriod, minuteQueryDays, qc, kline.isSuccess, kline.isPlaceholderData])

  // symbol 变化时清空跨图联动悬停价; 分时选中日按 symbol 派生, 切股到已预取邻股首帧即有,
  // 不再经 useEffect 先置空再回填导致右侧分时列闪退重挂。
  useEffect(() => {
    setLinkedPrice(null)
  }, [symbol])

  const latestRowDate = sidePanel && isMinutePeriod
    ? minuteSessions.at(-1)?.date ?? null
    : (showIntraday || sidePanel) ? rows.at(-1)?.date ?? null : null
  const manuallySelectedDate = userDateSelection?.symbol === symbol && userDateSelection.strategyDate === strategyDate
    ? userDateSelection.date : undefined
  const anchorDate = manuallySelectedDate ?? strategyDate
  const internalSelectedDate = anchorDate ?? latestRowDate
  const selectedDate = controlledSelectedDate === undefined
    ? (internalSelectedDate && !isNativeDaily && resampledRows
      ? (resampledRows.find(r => r.date === internalSelectedDate)?.bar_end_date ?? internalSelectedDate)
      : internalSelectedDate)
    : controlledSelectedDate

  const selectedIdx = selectedDate ? rows.findIndex(r => r.date === selectedDate) : -1
  const selectedRow = selectedIdx >= 0 ? rows[selectedIdx] : undefined
  const prevClose = selectedIdx > 0
    ? rows[selectedIdx - 1].close
    : undefined
  const intradayColumnVisible = legacyIntraday && (onToggleSideIntraday ? true : !intradayDismissed) && (
    !!selectedDate || (renderer === 'lightweight' && customIndicators && kline.isPending)
  )
  const sideVisible = !!sidePanel?.visible
  const pairedCharts = renderer === 'lightweight' && customIndicators && (sideVisible || intradayColumnVisible)
  const hoverScope = `${symbol}:${period?.id ?? ''}:${sideVisible ? sidePanel?.id : ''}:${selectedDate ?? ''}:${rangeStart}:${rangeEnd}`
  useEffect(() => {
    setHover(prev => prev?.scope === hoverScope ? prev : null)
  }, [hoverScope])
  const sendHover = useCallback((from: 'primary' | 'side', price: number | null) => {
    setHover(prev => {
      if (price == null || !Number.isFinite(price)) return prev?.from === from ? null : prev
      if (prev?.scope === hoverScope && prev.from === from && prev.price === price) return prev
      return { scope: hoverScope, from, price }
    })
  }, [hoverScope])
  const primaryHover = useCallback((price: number | null) => sendHover('primary', price), [sendHover])
  const sideHover = useCallback((price: number | null) => sendHover('side', price), [sendHover])
  const activeHover = sideVisible && hover?.scope === hoverScope ? hover : null
  if (!symbol) return null

  // 财务指标最新一期（metrics 按 period_end 排序，取首项）
  const financialMetrics = historicalQuote
    ? latestDisclosed(financials.data?.data, rangeEnd)
    : financials.data?.data?.[0]
  const historicalShares = historicalQuote ? latestDisclosed(shares.data?.data, rangeEnd) : undefined
  const missingStrategyBar = strategyDate && rangeStart <= strategyDate && strategyDate <= rangeEnd
    && kline.isSuccess && !kline.isPlaceholderData && !rows.some(row => row.date === strategyDate)
  const minuteError = minuteSessions.length === 0 ? (minuteHistory.error ?? minuteLatest.error) : null
  const chart = (
    <StockDailyKChart
      alignedLayout={pairedCharts || embedded}
      customIndicators={customIndicators}
      isSidePanel={embedded}
      symbol={symbol}
      renderer={renderer}
      height={height}
      className={embedded ? 'stock-chart-stack min-w-0' : pairedCharts ? 'stock-chart-column stock-chart-column--daily min-w-0' : renderer === 'lightweight' ? 'min-w-0' : `${dailyKlineFlex} min-w-0`}
      dateRange={dateRange}
      markers={markers}
      strategyDate={strategyDate}
      ranges={ranges}
      priceLines={priceLines}
      showLimitMarkers={showLimitMarkers}
      defaultMarkerStyle={defaultMarkerStyle}
      showMarkerToggle={showMarkerToggle}
      linkedPrice={sidePanel ? (activeHover?.from === 'side' ? activeHover.price : null) : comparisonPrice ?? linkedPrice}
      onPriceHover={sideVisible ? primaryHover : onPriceHover}
      focusDate={focusDate}
      onDateClick={!embedded && (!isMinutePeriod || sidePanel) ? handleDateClick : undefined}
      onPriceDoubleClick={onPriceDoubleClick}
      visibleBars={visibleBars ?? (renderer === 'lightweight' ? undefined : showIntraday ? 40 : 60)}
      extColumns={extColumns}
      addedDate={addedDate}
      period={period}
      externalRows={resampledRows}
      externalState={resampledRows ? {
        isLoading: isMinutePeriod ? minuteLoading : kline.isLoading,
        isError: isMinutePeriod ? !!minuteError || !minuteUsable : kline.isError,
        errorMessage: isMinutePeriod ? !minuteUsable ? MINUTE_UNAVAILABLE
          : minuteError instanceof Error ? minuteError.message : '分钟数据加载失败' : undefined,
        revision: isMinutePeriod ? Math.max(minuteHistory.dataUpdatedAt, minuteLatest.dataUpdatedAt) : kline.dataUpdatedAt,
        stockInfo,
        assetType: isMinutePeriod ? (minuteHistory.data?.asset_type ?? minuteLatest.data?.asset_type ?? kline.data?.asset_type) : kline.data?.asset_type,
      } : undefined}
      compactDaily={compactDaily}
      rangeControl={rangeControl}
      showSideIntradayToggle={renderer === 'lightweight' && !embedded && !sidePanel && (!!onToggleSideIntraday || legacyIntraday)}
      sideIntradayVisible={intradayColumnVisible}
      onToggleSideIntraday={onToggleSideIntraday ?? (() => setIntradayDismissed(v => !v))}
    />
  )

  return (
    <div className={`${className ?? ''} ${renderer === 'lightweight' && customIndicators && !embedded ? 'stock-chart-pair-container' : ''} ${sidePanel ? 'stock-chart-pair-container--preview' : ''} ${embedded ? 'stock-chart-contents' : ''}`}>
      {!hideInfoBar && missingStrategyBar && (
        <p className="pb-3 text-xs text-secondary">{strategyDate} 暂无日 K 行情</p>
      )}
      {!hideInfoBar && (!missingStrategyBar || rangeEnd !== strategyDate) && <StockInfoBar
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

      {infoBarOnly ? null : embedded ? chart : isMinutePeriod && !minuteUsable && !sidePanel ? (
        <div className="flex min-h-64 flex-col items-center justify-center gap-2 rounded-lg border border-border/70 bg-elevated/20 px-4 py-8 text-center text-xs text-secondary">
          <span>当前分钟数据源未启用或暂不支持分钟 K，请前往「设置 → 数据源」配置支持分钟数据的插件。</span>
        </div>
      ) : (
      <div className={pairedCharts ? `stock-chart-pair rounded-lg border border-border/70 ${sidePanel ? 'stock-chart-pair--preview' : 'overflow-hidden'} ${sidePanel && !sidePanel.intraday ? 'stock-chart-pair--equal' : ''}` : renderer === 'lightweight'
        ? `grid min-w-0 grid-cols-1 items-start overflow-hidden rounded-lg border border-border/70 ${intradayColumnVisible ? 'xl:grid-cols-[minmax(0,1.3fr)_minmax(0,1fr)]' : ''}`
        : 'flex gap-3 items-start'}>
        {chart}

        {sideVisible && sidePanel && (
          <section id={sidePanel.regionId} aria-label="右侧副面板" className="stock-chart-column stock-chart-column--minute min-w-0 border-border/60">
            {sidePanel.render({
              selectedDate,
              anchorDate,
              dailySummary: selectedRow,
              prevClose,
              linkedPrice: activeHover?.from === 'primary' ? activeHover.price : null,
              onPriceHover: sideHover,
              loading: isMinutePeriod ? minuteLoading : kline.isPending,
            })}
          </section>
        )}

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
                strategyReview={!!strategyDate || controlledSelectedDate != null}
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
