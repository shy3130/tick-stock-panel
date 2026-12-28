import { lazy, Suspense, useCallback, useMemo, useState, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { PanelRightClose, PanelRightOpen } from 'lucide-react'
import { type KlineRow } from '@/lib/api'
import { klineDailyQueryOptions, klineDateRange } from '@/lib/kline'
import type { ChartPeriodSpec } from '@/lib/kline-periods'
import { mapDateToPeriodBar, type ResampledDailyRow } from '@/lib/kline-resample'
import { storage } from '@/lib/storage'
import type { ChartMarker, ChartPriceLine, ChartRange, ChartRenderer, DailyMarkerStyle, OHLC, VolumeCompareConfig } from '@/lib/chart-types'
import { DEFAULT_VOLUME_COMPARE, normalizeVolumeCompare, OVERLAY_INDICATORS, SUB_CHART_META } from '@/lib/chart-indicators'
import { CHART_LAYOUT, dailyChartHeight } from '@/lib/chart-layout'
import { dailyCandleEvent, EVENT_COLORS } from '@/lib/daily-candle-events'

const EChartsCandlestick = lazy(() => import('./EChartsCandlestick').then(m => ({ default: m.EChartsCandlestick })))
const LightweightDaily = lazy(() => import('./charts/LightweightDaily').then(m => ({ default: m.LightweightDaily })))
const CustomDaily = lazy(() => import('./charts/CustomChart').then(m => ({ default: m.CustomDaily })))

const SUB_INFO_H = 16
const SUB_GAP = 4
const COMPACT_VOLUME_COMPARE: VolumeCompareConfig = { enabled: false, days: 1 }

interface Props {
  alignedLayout?: boolean
  customIndicators?: boolean
  symbol: string
  renderer?: ChartRenderer
  height?: number
  className?: string
  dateRange?: { start: string; end: string }
  markers?: ChartMarker[]
  strategyDate?: string
  ranges?: ChartRange[]
  priceLines?: ChartPriceLine[]
  showLimitMarkers?: boolean
  /** 只在用户还没选择过异动显示方式时生效。 */
  defaultMarkerStyle?: DailyMarkerStyle
  showIndicatorControls?: boolean
  showMarkerToggle?: boolean
  showMA?: boolean
  showInfoBar?: boolean
  /** 初始可见蜡烛根数; 'all' = 适配显示全部数据 */
  visibleBars?: number | 'all'
  linkedPrice?: number | null
  onPriceHover?: (price: number | null) => void
  focusDate?: string | null
  isSidePanel?: boolean
  onDateClick?: (date: string) => void
  onPriceDoubleClick?: (price: number, currentPrice: number) => void
  /** 扩展数据列参数（逗号分隔 config_id.field_name），透传给 klineDaily 接口 */
  extColumns?: string
  /** 加入自选日 (北京时间 YYYY-MM-DD); 有值时日K主图绘制「自选」竖虚线 */
  addedDate?: string | null
  /** 当前展示周期配置 (默认日 K) */
  period?: ChartPeriodSpec
  /** 外部提供的已重采样行情行 (传入时优先用于画图与指标求值，避免重复查日 K) */
  externalRows?: ResampledDailyRow[]
  /** 外部行情加载/错误态同步 (搭配 externalRows 使用) */
  externalState?: { isLoading?: boolean; isError?: boolean; errorMessage?: string; revision?: number; indicatorSource?: string; stockInfo?: Props['stockInfoOverride']; assetType?: 'stock' | 'etf' | 'index' }
  stockInfoOverride?: { name?: string; total_shares?: number; float_shares?: number; ext?: Record<string, unknown> }
  /** 日 K 请求是否省略预计算指标列 */
  compactDaily?: boolean
  /** 区间控制浮层按钮（插入工具栏标题旁） */
  rangeControl?: ReactNode
  /** 是否显示右侧分时切换按钮 */
  showSideIntradayToggle?: boolean
  sideIntradayVisible?: boolean
  onToggleSideIntraday?: () => void
}

function isValidRow(r: any): boolean {
  return r && r.date != null && r.open != null && r.close != null
}

export function toOHLC(rows: ResampledDailyRow[]): OHLC[] {
  return rows
    .filter(isValidRow)
    .map(r => ({
      date: typeof r.date === 'string'
        ? (r.date.length > 10 ? r.date.slice(0, 19).replace('T', ' ') : r.date.slice(0, 10))
        : String(r.date),
      open: Number(r.open),
      high: Number(r.high),
      low: Number(r.low),
      close: Number(r.close),
      volume: Number(r.volume ?? 0),
      barStartDate: r.bar_start_date,
      barEndDate: r.bar_end_date,
      barCount: r.bar_count,
      turnover_rate: r.turnover_rate ?? null,
      ma5: r.ma5 != null ? Number(r.ma5) : null,
      ma10: r.ma10 != null ? Number(r.ma10) : null,
      ma20: r.ma20 != null ? Number(r.ma20) : null,
      ma60: r.ma60 != null ? Number(r.ma60) : null,
      macd_dif: r.macd_dif != null ? Number(r.macd_dif) : null,
      macd_dea: r.macd_dea != null ? Number(r.macd_dea) : null,
      macd_hist: r.macd_hist != null ? Number(r.macd_hist) : null,
      rsi_6: r.rsi_6 != null ? Number(r.rsi_6) : null,
      rsi_14: r.rsi_14 != null ? Number(r.rsi_14) : null,
      rsi_24: r.rsi_24 != null ? Number(r.rsi_24) : null,
      kdj_k: r.kdj_k != null ? Number(r.kdj_k) : null,
      kdj_d: r.kdj_d != null ? Number(r.kdj_d) : null,
      kdj_j: r.kdj_j != null ? Number(r.kdj_j) : null,
      boll_upper: r.boll_upper != null ? Number(r.boll_upper) : null,
      boll_lower: r.boll_lower != null ? Number(r.boll_lower) : null,
    }))
}

function buildLimitMarkers(rows: KlineRow[], includeLimitDown: boolean): ChartMarker[] {
  const markers: ChartMarker[] = []
  for (const r of rows) {
    const event = dailyCandleEvent(r, includeLimitDown)
    if (!event) continue
    const date = typeof r.date === 'string' ? r.date.slice(0, 10) : String(r.date)
    const color = EVENT_COLORS[event].body.dark
    if (event === 'limit_down') {
      markers.push({ date, kind: 'sell', above: false, color, label: '跌', event })
    } else if (event === 'broken_limit_up') {
      markers.push({ date, kind: 'neutral', above: true, color, label: '炸', event })
    } else if (event === 'limit_up') {
      const boards: number = r.consecutive_limit_ups ?? 1
      markers.push({ date, kind: 'buy', above: true, color, label: boards <= 1 ? '板' : String(boards), event })
    } else {
      markers.push({ date, kind: 'neutral', above: false, color, label: '翘', event })
    }
  }
  return markers
}

export function getDefaultRange(): { start: string; end: string } {
  return klineDateRange()
}

/** 工具栏小胶囊开关（指标与标注开关共用一套尺寸/关闭态样式，激活色由调用方给字面量）。 */
function ChartPill({
  active, label, activeClass, title, onClick,
}: {
  active: boolean
  label: string
  activeClass: string
  title?: string
  onClick: () => void
}) {
  return (
    <button
      type="button"
      aria-pressed={active}
      onClick={onClick}
      title={title}
      className={`px-2 py-0.5 rounded text-[11px] font-mono cursor-pointer transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 ${
        active ? activeClass : 'bg-elevated text-secondary hover:text-foreground'
      }`}
    >
      {label}
    </button>
  )
}

export function StockDailyKChart({
  alignedLayout = false,
  symbol,
  renderer = 'echarts',
  height = 520,
  className,
  dateRange: externalDateRange,
  markers,
  strategyDate,
  ranges,
  priceLines,
  showLimitMarkers = true,
  defaultMarkerStyle = 'label',
  showIndicatorControls = true,
  showMarkerToggle = true,
  showMA = true,
  customIndicators = false,
  showInfoBar = true,
  visibleBars,
  linkedPrice,
  onPriceHover,
  focusDate,
  isSidePanel = false,
  onDateClick,
  onPriceDoubleClick,
  extColumns,
  addedDate,
  period,
  externalRows,
  externalState,
  compactDaily = false,
  rangeControl,
  showSideIntradayToggle = false,
  sideIntradayVisible = false,
  onToggleSideIntraday,
}: Props) {
  const [activeIndicators, setActiveIndicators] = useState<string[]>(['vol'])
  const [showEvents, setShowEvents] = useState(true)
  const [markerStyle, setMarkerStyle] = useState<DailyMarkerStyle>(() => {
    const saved = storage.stockDailyMarkerStyle.get(defaultMarkerStyle)
    return saved === 'candle' ? 'candle' : 'label'
  })
  // 加入自选日标注（与「异动」标记相互独立）
  const [showAddedMark, setShowAddedMark] = useState(true)
  const gapPreference = isSidePanel ? storage.stockPreviewSideShowGaps : storage.stockDailyShowGaps
  const [showGaps, setShowGaps] = useState(() => gapPreference.get(false) === true)
  const [volumeCompare, setVolumeCompare] = useState<VolumeCompareConfig>(() =>
    normalizeVolumeCompare(storage.stockVolumeCompare.get(DEFAULT_VOLUME_COMPARE)),
  )
  const dateRange = externalDateRange ?? getDefaultRange()
  const isNativeDaily = !period || (period.unit === 'day' && period.multiplier === 1)
  const isMinutePeriod = period?.family === 'minute'

  // 查询配置统一来自 klineDailyQueryOptions, 与 StockPanel 信息条/邻近预取共享同一 cache key (只发一次请求)
  const kline = useQuery({
    ...klineDailyQueryOptions(symbol, dateRange, extColumns, compactDaily),
    enabled: !!symbol && !externalRows,
  })

  const rawRows: ResampledDailyRow[] = externalRows ?? kline.data?.rows ?? []
  const rows = useMemo(() => toOHLC(rawRows), [rawRows])
  const stockInfo = externalState?.stockInfo ?? kline.data?.stock_info
  const assetType = externalState?.assetType ?? kline.data?.asset_type
  // “异动”只控制行情事件。回测传入的买卖箭头在两种显示方式下都应保留。
  const visibleMarkers = useMemo(() => {
    if (!showLimitMarkers || !showEvents || !isNativeDaily) return markers ?? []
    return [...(markers ?? []), ...buildLimitMarkers(rawRows, renderer === 'lightweight')]
  }, [markers, showLimitMarkers, showEvents, isNativeDaily, rawRows, renderer])
  const mappedStrategyDate = useMemo(
    () => (isMinutePeriod ? undefined : isNativeDaily ? strategyDate : mapDateToPeriodBar(rawRows, strategyDate)),
    [isMinutePeriod, isNativeDaily, rawRows, strategyDate],
  )
  const mappedAddedDate = useMemo(
    () => (isMinutePeriod ? null : isNativeDaily ? addedDate : mapDateToPeriodBar(rawRows, addedDate) ?? addedDate),
    [isMinutePeriod, isNativeDaily, rawRows, addedDate],
  )

  const toggleIndicator = useCallback((key: string) => {
    setActiveIndicators(prev => prev.includes(key) ? prev.filter(k => k !== key) : [...prev, key])
  }, [])

  const updateVolumeCompare = useCallback((patch: Partial<VolumeCompareConfig>) => {
    setVolumeCompare(prev => {
      const next = normalizeVolumeCompare({ ...prev, ...patch })
      storage.stockVolumeCompare.set(next)
      return next
    })
  }, [])

  const updateMarkerStyle = (style: DailyMarkerStyle) => {
    setMarkerStyle(style)
    storage.stockDailyMarkerStyle.set(style)
  }

  const toggleGaps = useCallback(() => {
    const next = !showGaps
    gapPreference.set(next)
    setShowGaps(next)
  }, [gapPreference, showGaps])

  const customChart = renderer === 'lightweight' && customIndicators
  const activeSubDefs = (customChart ? [] : activeIndicators)
    .map(key => SUB_CHART_META.find(s => s.key === key))
    .filter((d): d is typeof SUB_CHART_META[number] => !!d)
  let subExtraH = 0
  activeSubDefs.forEach(def => { subExtraH += SUB_INFO_H + def.height })
  if (activeSubDefs.length > 0) subExtraH += activeSubDefs.length * SUB_GAP + 14
  const chartHeight = renderer === 'lightweight' ? dailyChartHeight(height, activeSubDefs.length) : height + subExtraH
  const Chart = customChart ? CustomDaily : renderer === 'lightweight' ? LightweightDaily : EChartsCandlestick
  const loadingState = externalRows ? !!externalState?.isLoading : kline.isLoading
  const errorState = externalRows ? !!externalState?.isError : kline.isError
  const dataRevision = externalRows ? externalState?.revision : kline.dataUpdatedAt
  const toolbarTitle = period?.label ?? '日 K'
  const toggleLabel = sideIntradayVisible ? '收起分时图' : '展开分时图'

  if (!symbol) return null

  return (
    <div className={className} style={{ minHeight: chartHeight }}>
      {showIndicatorControls && (rows.length > 0 || customChart || rangeControl) && (
        <div className={renderer === 'lightweight' ? `flex min-h-10 flex-wrap items-center gap-1 border-b border-border/50 bg-elevated/20 px-3 py-1.5 ${alignedLayout ? '' : 'xl:h-10 xl:flex-nowrap xl:py-0'}` : 'flex items-center gap-1.5 px-1 pb-0.5'}>
          {renderer === 'lightweight' && !rangeControl && <span className="mr-1.5 shrink-0 text-xs font-semibold text-foreground">{toolbarTitle}</span>}
          {rangeControl}
          {!customChart && !isSidePanel && SUB_CHART_META.map(ind => (
            <ChartPill
              key={ind.key}
              active={activeIndicators.includes(ind.key)}
              label={ind.label}
              activeClass="bg-accent/20 text-accent"
              onClick={() => toggleIndicator(ind.key)}
            />
          ))}
          {!customChart && !isSidePanel && OVERLAY_INDICATORS.map(ind => (
            <ChartPill
              key={ind.key}
              active={activeIndicators.includes(ind.key)}
              label={ind.label}
              activeClass="bg-accent/20 text-accent"
              onClick={() => toggleIndicator(ind.key)}
            />
          ))}
          {!customChart && !isSidePanel && activeIndicators.includes('vol') && (
            <div className="ml-0.5 flex h-5 items-center gap-1.5 border-l border-border/70 pl-2">
              <span className="text-[10px] text-muted">量比</span>
              <button
                type="button"
                role="switch"
                aria-checked={volumeCompare.enabled}
                aria-label="开启量能对比"
                title={volumeCompare.enabled ? '关闭量能对比' : '开启量能对比'}
                onClick={() => updateVolumeCompare({ enabled: !volumeCompare.enabled })}
                className={`relative h-3.5 w-6 shrink-0 rounded-full transition-colors ${
                  volumeCompare.enabled ? 'bg-accent' : 'bg-elevated'
                }`}
              >
                <span className={`absolute left-0 top-0.5 h-2.5 w-2.5 rounded-full bg-white transition-transform ${
                  volumeCompare.enabled ? 'translate-x-3' : 'translate-x-0.5'
                }`} />
              </button>
              <select
                aria-label="量能对比周期"
                value={volumeCompare.days}
                disabled={!volumeCompare.enabled}
                onChange={event => updateVolumeCompare({ days: Number(event.target.value) })}
                className="h-5 rounded border border-border bg-base px-1 text-[10px] text-secondary outline-none disabled:opacity-40"
              >
                {Array.from({ length: 20 }, (_, index) => index + 1).map(days => (
                  <option key={days} value={days}>前{days}日均量</option>
                ))}
              </select>
            </div>
          )}
          {/* 标注开关 + 右侧分时开关统一右对齐 */}
          <div className="ml-auto flex items-center gap-1.5">
            {showMarkerToggle && renderer === 'lightweight' && (
              <ChartPill
                active={showGaps}
                label="缺口"
                activeClass="text-[#FB7185] bg-[#FB7185]/12"
                title={showGaps ? '隐藏未回补跳空缺口（已开启，切股自动保持）' : '显示未回补跳空缺口（开启后切股自动保持）'}
                onClick={toggleGaps}
              />
            )}
            {showMarkerToggle && showLimitMarkers && isNativeDaily && (
              <div className="flex items-center gap-1">
                <ChartPill
                  active={showEvents}
                  label="异动"
                  activeClass="text-[#FACC15] bg-[#FACC15]/10"
                  onClick={() => setShowEvents(v => !v)}
                />
                {renderer === 'lightweight' && <select
                  aria-label="异动显示方式"
                  title="文字：显示板/炸/跌/翘标记；颜色：涨停为黄，跌停为青蓝；炸板收阳为玫紫、收阴为蓝紫；翘板收阳为薄荷青、收阴为钢蓝。开收同价沿用对应收阴色，影线保留原涨跌色。"
                  value={markerStyle}
                  disabled={!showEvents}
                  onChange={event => updateMarkerStyle(event.target.value as DailyMarkerStyle)}
                  className="h-5 w-[74px] rounded border border-border bg-base px-1 text-[10px] text-secondary outline-none focus-visible:ring-2 focus-visible:ring-accent/60 disabled:opacity-40"
                >
                  <option value="label">文字</option>
                  <option value="candle">颜色</option>
                </select>}
              </div>
            )}
            {/* 激活色与图表里的 ADDED_DATE_COLOR 一致; Tailwind 只认字面量类名, 故写死色值 */}
            {showMarkerToggle && mappedAddedDate && (
              <ChartPill
                active={showAddedMark}
                label="自选"
                activeClass="text-[#3B82F6] bg-[#3B82F6]/10"
                title={showAddedMark ? '隐藏K线上的加入自选日标注' : '显示K线上的加入自选日标注'}
                onClick={() => setShowAddedMark(v => !v)}
              />
            )}
            {showSideIntradayToggle && onToggleSideIntraday && (
              <button
                type="button"
                aria-pressed={sideIntradayVisible}
                aria-label={toggleLabel}
                title={toggleLabel}
                onClick={onToggleSideIntraday}
                className={`inline-flex h-5 items-center gap-1 rounded px-2 text-[11px] transition-colors cursor-pointer ${
                  sideIntradayVisible
                    ? 'bg-accent/15 text-accent font-medium'
                    : 'bg-elevated text-secondary hover:text-foreground'
                }`}
              >
                {sideIntradayVisible ? <PanelRightClose className="h-3 w-3" /> : <PanelRightOpen className="h-3 w-3" />}
                <span>分时</span>
              </button>
            )}
          </div>
        </div>
      )}
      <div className={alignedLayout ? 'stock-chart-body' : undefined}>
      {loadingState && <div className="stock-chart-full-state text-sm text-muted py-4">加载中…</div>}
      {errorState && <div className="text-sm text-danger py-2">{externalState?.errorMessage || '行情加载失败'}</div>}
      {!loadingState && !errorState && rawRows.length > 0 && rows.length === 0 && (
        <div className="text-sm text-danger py-2">数据格式异常，请刷新页面</div>
      )}
      {!loadingState && !errorState && rawRows.length === 0 && isSidePanel && (
        <div className="stock-chart-full-state px-3 py-4 text-xs text-muted">暂无该周期的行情数据</div>
      )}
      {(rows.length > 0 || customChart) && (
        <Suspense fallback={<div className="stock-chart-full-state flex items-center justify-center text-xs text-muted" style={{ height }}>正在加载图表…</div>}>
        {alignedLayout && isSidePanel && !customChart && <div aria-hidden="true" className="stock-chart-indicator-spacer" />}
        <Chart
          alignedLayout={alignedLayout}
          mainTimeAxis={isSidePanel && !customChart}
          data={rows}
          timeMode={isMinutePeriod ? 'minute' : 'daily'}
          periodCode={period?.tdxPeriodCode}
          deriveMovingAverages={isSidePanel && !customChart}
          {...(customChart
            ? {
                indicatorRows: rawRows,
                indicatorRevision: dataRevision,
                indicatorSource: externalState?.indicatorSource,
                periodLabel: toolbarTitle,
              }
            : { activeIndicators, showMA, volumeCompare: isSidePanel ? COMPACT_VOLUME_COMPARE : volumeCompare })}
          markers={visibleMarkers}
          strategyDate={mappedStrategyDate}
          ranges={ranges}
          priceLines={priceLines}
          height={chartHeight - (renderer === 'lightweight' ? CHART_LAYOUT.toolbar : 22)}
          showInfoBar={showInfoBar}
          markerStyle={renderer === 'lightweight' ? markerStyle : undefined}
          {...(renderer === 'lightweight' ? { showGaps } : {})}
          stockInfo={stockInfo}
          assetType={assetType}
          symbol={symbol}
          linkedPrice={linkedPrice}
          onPriceHover={onPriceHover}
          focusDate={focusDate}
          onDateClick={onDateClick}
          onPriceDoubleClick={onPriceDoubleClick}
          visibleBars={visibleBars ?? (renderer === 'lightweight' ? undefined : 60)}
          addedDate={showAddedMark ? mappedAddedDate : null}
        />
        </Suspense>
      )}
      </div>
    </div>
  )
}
