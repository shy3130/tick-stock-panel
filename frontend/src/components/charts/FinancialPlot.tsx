import { useEffect, useRef } from 'react'
import { createChart, CandlestickSeries, LineSeries, AreaSeries, BaselineSeries, HistogramSeries, createSeriesMarkers, ColorType, CrosshairMode,
  type IChartApi, type IPaneApi, type ISeriesApi, type ISeriesMarkersPluginApi, type SeriesType, type Time, type SeriesMarker, type MouseEventParams } from 'lightweight-charts'
import { useChartTheme } from '@/lib/theme'
import { fmtBigNum } from '@/lib/format'
import { CHART_LAYOUT } from '@/lib/chart-layout'
import { formatAxisPercent } from '@/lib/intraday-scale'
import { intradayTimeLabel, timeKey, type PlotSeries, type PlotData } from '@/lib/lightweight-model'
import { axisLabelCoordinate, ChartAnnotations, type AnnotationData } from './ChartAnnotations'
import { DailyVolumeSeries } from './DailyVolumeSeries'
import { ChartTimeAxis } from './ChartTimeAxis'
import type { PlotDrawing } from '@/lib/custom-chart-indicators'

const PRICE_MARGINS = { daily: { top: 0.08, bottom: 0.06 }, intraday: { top: 0, bottom: 0 } }
const markersForView = (markers: SeriesMarker<Time>[] = [], compact: boolean) => compact
  ? markers.map(marker => marker.shape === 'arrowUp' || marker.shape === 'arrowDown' ? marker
    : { ...marker, text: '', shape: 'circle' as const, size: marker.size === 0 ? 0.5 : Math.min(marker.size ?? 0.65, 0.65) })
  : markers

interface Props {
  scope: string
  series: PlotSeries[]
  height: number
  /** 下方预留占位高度(px)，用 margin 维持父布局总高而不改变主图画布高度 */
  reservedBottomSpace?: number
  paneHeights: number[]
  lockPaneHeights?: boolean
  mainTimeAxis?: boolean
  visibleBars?: number | 'all'
  /** 日线首屏至少显示的根数，以容纳较早的标记和最新行情。 */
  minimumInitialBars?: number
  intraday?: boolean
  markers?: SeriesMarker<Time>[]
  annotations?: AnnotationData
  volumeLabels?: AnnotationData['labels']
  paneLabels?: (AnnotationData['labels'] | undefined)[]
  paneDrawings?: PlotDrawing[][]
  paneTitles?: string[]
  paneReadouts?: AnnotationData['readouts'][]
  linkedPrice?: number | null
  focusTime?: Time
  onHover?: (time: string | null) => void
  /** 十字线价格与像素比例(仅主价格 pane)，供价位命中判断使用 */
  onCrosshairMove?: (point: { time: string; price: number; pixelsPerPrice: number } | null) => void
  onSelect?: (time: string) => void
  onPriceDoubleClick?: (price: number, currentPrice: number) => void
  currentPrice?: number
  pricePrecision?: number
  /** 右侧预留空白带宽度(px)，给价位文字标签留位置 */
  rightOffsetPixels?: number
}

export function updatePlotData(series: ISeriesApi<SeriesType>, previous: PlotData[], next: PlotData[]) {
  // 相同前缀且仅尾部变化才走 update；历史修补必须完整替换，不能漏掉较早的更正。
  const tailOnly = previous.length > 0 && next.length >= previous.length && next.length <= previous.length + 1
    && previous.slice(0, -1).every((row, i) => JSON.stringify(row) === JSON.stringify(next[i]))
  if (!tailOnly) { series.setData(next); return }
  if (JSON.stringify(previous.at(-1)) !== JSON.stringify(next[previous.length - 1])) series.update(next[previous.length - 1])
  if (next.length > previous.length) series.update(next.at(-1)!)
}

export function FinancialPlot(props: Props) {
  const host = useRef<HTMLDivElement>(null)
  const chartRef = useRef<IChartApi | null>(null)
  const seriesRef = useRef(new Map<string, { api: ISeriesApi<SeriesType>; data: PlotData[]; pane: number; type: PlotSeries['type']; scale?: string }>())
  const propsRef = useRef(props); propsRef.current = props
  const minBarSpacing = props.intraday || props.minimumInitialBars ? 0.01 : 0.5
  const scopeRef = useRef<string | null>(null)
  const focusRef = useRef<string | null>(null)
  const initialRange = useRef({ pending: false, frame: 0 })
  const markerRef = useRef<ISeriesMarkersPluginApi<Time> | null>(null)
  const annotationRef = useRef(new ChartAnnotations())
  const attachedMain = useRef<ISeriesApi<SeriesType> | null>(null)
  const leftAnnotation = useRef(new ChartAnnotations())
  const attachedLeft = useRef<ISeriesApi<SeriesType> | null>(null)
  const paneAnnotations = useRef(new Map<number, { api: ISeriesApi<SeriesType>; annotation: ChartAnnotations; volume: boolean }>())
  const ct = useChartTheme()
  const themeRef = useRef(ct); themeRef.current = ct
  const compactRef = useRef(false)
  const timeAxis = useRef(new ChartTimeAxis())
  const axisPane = useRef<IPaneApi<Time> | null>(null)

  useEffect(() => {
    if (!host.current) return
    const theme = themeRef.current
    const chart = createChart(host.current, {
      autoSize: true,
      handleScale: !propsRef.current.intraday,
      handleScroll: !propsRef.current.intraday,
      layout: { background: { type: ColorType.Solid, color: 'transparent' }, textColor: theme.text,
        // 归属声明与链接统一放在设置的关于页，避免每个画布重复显示角标。
        fontFamily: 'JetBrains Mono, monospace', fontSize: 11, attributionLogo: false,
        panes: { separatorColor: theme.border, separatorHoverColor: theme.crosshair, enableResize: !propsRef.current.intraday && !propsRef.current.lockPaneHeights } },
      grid: { vertLines: { visible: false }, horzLines: { color: theme.grid } },
      crosshair: { mode: CrosshairMode.Normal,
        vertLine: { color: theme.crosshair, labelBackgroundColor: theme.crosshairLabelBg },
        horzLine: { color: theme.crosshair, labelBackgroundColor: theme.crosshairLabelBg } },
      rightPriceScale: { borderVisible: false, minimumWidth: 58, entireTextOnly: !!propsRef.current.intraday,
        scaleMargins: propsRef.current.intraday ? PRICE_MARGINS.intraday : PRICE_MARGINS.daily },
      timeScale: { visible: !propsRef.current.mainTimeAxis, borderColor: theme.border, minimumHeight: CHART_LAYOUT.timeAxis,
        // 右侧像素留白与 fixRightEdge 互斥: 固定右缘会钳制 rightOffset。
        rightOffset: 0, fixLeftEdge: true, fixRightEdge: !propsRef.current.intraday && !propsRef.current.rightOffsetPixels,
        timeVisible: !!propsRef.current.intraday,
        ...(propsRef.current.rightOffsetPixels ? { rightOffsetPixels: propsRef.current.rightOffsetPixels } : {}),
        lockVisibleTimeRangeOnResize: propsRef.current.visibleBars !== undefined,
        // 多日分时或跨度较长的策略复盘在窄屏也要能完整适配。
        minBarSpacing: propsRef.current.intraday || propsRef.current.minimumInitialBars ? 0.01 : 0.5,
        tickMarkFormatter: (time: Time, kind: number) => {
          const key = timeKey(time)
          return typeof time === 'number' && kind >= 3 ? intradayTimeLabel(time).slice(11)
            : typeof time === 'number' ? key.slice(5, 16)
              : key.slice(5, 10)
        } },
      localization: { locale: 'zh-CN', timeFormatter: (time: Time) => propsRef.current.intraday ? intradayTimeLabel(time) : timeKey(time) },
    })
    chartRef.current = chart
    let frame = 0, resizeFrame = 0
    const hover = (event: MouseEventParams<Time>) => {
      cancelAnimationFrame(frame)
      frame = requestAnimationFrame(() => {
        if (propsRef.current.intraday) {
          const y = event.paneIndex === 0 ? event.point?.y : undefined
          annotationRef.current.setHoverY(y); leftAnnotation.current.setHoverY(y)
        }
        const time = event.time != null ? timeKey(event.time) : null
        if (propsRef.current.mainTimeAxis) timeAxis.current.setHoverTime(event.time)
        propsRef.current.onHover?.(time)
        const reportCrosshair = propsRef.current.onCrosshairMove
        if (reportCrosshair) {
          const primarySpec = propsRef.current.series.find(s => s.pane === 0 && s.visible !== false && s.priceScaleId !== 'left')
          const primary = primarySpec && seriesRef.current.get(primarySpec.id)
          const point = event.point
          if (event.paneIndex === 0 && point && time && primary) {
            const price = primary.api.coordinateToPrice(point.y)
            const upper = primary.api.coordinateToPrice(1)
            const lower = primary.api.coordinateToPrice(0)
            const step = upper != null && lower != null ? upper - lower : null
            reportCrosshair(price != null && Number.isFinite(price) && step != null && Number.isFinite(step) && step !== 0
              ? { time, price, pixelsPerPrice: Math.abs(step) } : null)
          } else reportCrosshair(null)
        }
      })
    }
    const select = (event: MouseEventParams<Time>) => {
      if (event.paneIndex === 0 && event.time != null) propsRef.current.onSelect?.(timeKey(event.time))
    }
    let lastDoubleClickAt = -Infinity
    const triggerPriceDoubleClick = (y: number) => {
      if (!propsRef.current.onPriceDoubleClick) return
      const now = performance.now()
      if (now - lastDoubleClickAt < 250) return
      const primarySpec = propsRef.current.series.find(s => s.pane === 0 && s.visible !== false && s.priceScaleId !== 'left')
      const primary = primarySpec && seriesRef.current.get(primarySpec.id)
      const price = primary?.api.coordinateToPrice(y)
      const current = propsRef.current.currentPrice
      if (price != null && Number.isFinite(price) && price > 0 && current != null && current > 0) {
        lastDoubleClickAt = now
        propsRef.current.onPriceDoubleClick(price, current)
      }
    }
    const doubleClick = (event: MouseEventParams<Time>) => {
      if (event.paneIndex !== 0 || !event.point || event.point.x > chart.timeScale().width()) return
      triggerPriceDoubleClick(event.point.y)
    }
    // TradingView lightweight-charts 桌面端按 mousedown/mouseup 间隔与 <5px 位移手算双击，
    // 触控板或轻微移动鼠标时易吞掉事件；监听容器原生 dblclick 并严格限定在 Pane 0 主图区兜底。
    const containerEl = host.current
    const nativeDoubleClick = (event: MouseEvent) => {
      if (event.button !== 0 || !propsRef.current.onPriceDoubleClick) return
      const primarySpec = propsRef.current.series.find(s => s.pane === 0 && s.visible !== false && s.priceScaleId !== 'left')
      const primary = primarySpec && seriesRef.current.get(primarySpec.id)
      if (!primary) return
      const rect = containerEl.getBoundingClientRect()
      const plotWidth = chart.timeScale().width()
      const paneHeight = primary.api.getPane().getHeight()
      if (rect.width <= 0 || rect.height <= 0 || plotWidth <= 0 || paneHeight <= 0) return
      const leftWidth = typeof chart.priceScale === 'function' ? (chart.priceScale('left', 0)?.width?.() ?? 0) : 0
      const localX = event.clientX - rect.left - leftWidth
      const localY = event.clientY - rect.top
      if (localX < 0 || localX > plotWidth || localY < 0 || localY > paneHeight) return
      triggerPriceDoubleClick(localY)
    }
    const zoom = () => {
      const range = chart.timeScale().getVisibleLogicalRange()
      const compact = !!range && range.to - range.from > 60
      compactRef.current = compact
      annotationRef.current.setCompact(compact)
      paneAnnotations.current.forEach(item => item.annotation.setCompact(compact))
      markerRef.current?.setMarkers(markersForView(propsRef.current.markers, compact))
    }
    const resize = () => {
      if (!propsRef.current.intraday) return
      cancelAnimationFrame(resizeFrame)
      resizeFrame = requestAnimationFrame(() => {
        if (chartRef.current === chart && propsRef.current.intraday) chart.timeScale().fitContent()
      })
    }
    chart.subscribeCrosshairMove(hover); chart.subscribeClick(select); chart.subscribeDblClick(doubleClick)
    containerEl.addEventListener('dblclick', nativeDoubleClick)
    chart.timeScale().subscribeVisibleLogicalRangeChange(zoom)
    chart.timeScale().subscribeSizeChange(resize)
    return () => {
      cancelAnimationFrame(frame)
      cancelAnimationFrame(resizeFrame)
      cancelAnimationFrame(initialRange.current.frame)
      initialRange.current.pending = false
      containerEl.removeEventListener('dblclick', nativeDoubleClick)
      chart.unsubscribeCrosshairMove(hover); chart.unsubscribeClick(select); chart.unsubscribeDblClick(doubleClick)
      chart.timeScale().unsubscribeVisibleLogicalRangeChange(zoom)
      chart.timeScale().unsubscribeSizeChange(resize)
      markerRef.current?.detach(); markerRef.current = null
      chart.remove(); chartRef.current = null; seriesRef.current.clear(); scopeRef.current = null
      paneAnnotations.current.clear(); attachedMain.current = null; attachedLeft.current = null
      axisPane.current = null
    }
  }, [])

  useEffect(() => {
    const chart = chartRef.current
    if (!chart) return
    chart.applyOptions({ layout: { textColor: ct.text, panes: { separatorColor: ct.border } },
      grid: { horzLines: { color: ct.grid, visible: !propsRef.current.annotations?.gridTicks } }, timeScale: { borderColor: ct.border },
      crosshair: { vertLine: { color: ct.crosshair, labelBackgroundColor: ct.crosshairLabelBg }, horzLine: { color: ct.crosshair, labelBackgroundColor: ct.crosshairLabelBg } } })
  }, [ct])

  useEffect(() => {
    const intraday = !!props.intraday
    // 分时固定完整时段；不能锁到最后一根实值，否则尚未到达的时段会被挤到左侧。
    chartRef.current?.applyOptions({
      handleScale: !intraday, handleScroll: !intraday,
      layout: { panes: { enableResize: !intraday && !props.lockPaneHeights } },
      rightPriceScale: { ...(intraday ? { autoScale: true } : {}), entireTextOnly: intraday,
        scaleMargins: intraday ? PRICE_MARGINS.intraday : PRICE_MARGINS.daily },
      timeScale: { visible: !props.mainTimeAxis, timeVisible: intraday || props.series.some(s => typeof s.data[0]?.time === 'number'), fixRightEdge: !intraday && !props.rightOffsetPixels, rightOffset: 0,
        minBarSpacing, lockVisibleTimeRangeOnResize: props.visibleBars !== undefined },
    })
  }, [props.intraday, props.visibleBars, props.lockPaneHeights, props.mainTimeAxis, minBarSpacing])

  useEffect(() => {
    const chart = chartRef.current
    if (!chart) return
    const reset = scopeRef.current !== props.scope
    const initializeView = reset || initialRange.current.pending
    const paneChanged = !!props.mainTimeAxis !== !!axisPane.current || props.series.some(spec => {
      const old = seriesRef.current.get(spec.id)
      return old && (old.pane !== spec.pane || old.type !== spec.type || old.scale !== spec.priceScaleId)
    })
    chart.applyOptions({
      leftPriceScale: { visible: props.series.some(s => s.priceScaleId === 'left'), borderVisible: false, minimumWidth: 64,
        autoScale: true, alignLabels: false, scaleMargins: PRICE_MARGINS.intraday },
      rightPriceScale: { alignLabels: !props.annotations?.axisTicks },
      grid: { horzLines: { visible: !props.annotations?.gridTicks } },
    })
    // 原生移除空 pane 会重排索引；拓扑变化时统一重建系列，图表实例与视口仍保留。
    const view = initializeView || props.intraday ? null : chart.timeScale().getVisibleLogicalRange()
    if (reset || paneChanged) {
      if (reset) timeAxis.current.setHoverTime(undefined)
      markerRef.current?.detach(); markerRef.current = null
      for (const { api } of [...seriesRef.current.values()].reverse()) chart.removeSeries(api)
      seriesRef.current.clear()
      paneAnnotations.current.clear()
    }
    if (props.mainTimeAxis && !axisPane.current) {
      // 保留主 pane，清空／重建指标时横轴和主图的位置不随空 pane 删除而变化。
      const main = chart.panes()[0] ?? chart.addPane(true)
      main.setPreserveEmptyPane(true)
      axisPane.current = chart.addPane(true)
      axisPane.current.attachPrimitive(timeAxis.current)
    } else if (!props.mainTimeAxis && axisPane.current) {
      chart.removePane(axisPane.current.paneIndex())
      axisPane.current = null
      chart.panes()[0]?.setPreserveEmptyPane(false)
    }
    const wanted = new Set(props.series.map(s => s.id))
    for (const [id, item] of [...seriesRef.current].reverse()) if (!wanted.has(id)) {
      if (id === props.series[0]?.id) { markerRef.current?.detach(); markerRef.current = null }
      chart.removeSeries(item.api); seriesRef.current.delete(id)
    }
    // 均量线与成交量柱共享价格轴，不能用最后一条曲线的边距覆盖标注留白。
    const volumePanes = new Set(props.series.filter(s => s.id === 'volume' || s.type === 'Volume').map(s => s.pane))
    for (const spec of props.series) {
      const options = { ...(spec.color ? { color: spec.color } : {}), lineWidth: spec.lineWidth ?? 1, lineVisible: spec.lineVisible ?? true,
        lineStyle: spec.lineStyle ?? 0, pointMarkersVisible: spec.pointMarkersVisible ?? false, lastValueVisible: false, priceLineVisible: false,
        ...(spec.priceScaleId ? { priceScaleId: spec.priceScaleId, lineVisible: false } : {}),
        crosshairMarkerVisible: false, visible: spec.visible ?? true,
        priceFormat: spec.priceFormat === 'volume' ? { type: 'custom' as const, formatter: fmtBigNum, minMove: 1 }
          : props.intraday && spec.pane === 0 ? {
            type: 'custom' as const, minMove: 10 ** -(props.pricePrecision ?? 2),
            formatter: spec.priceFormat === 'percent' ? formatAxisPercent : (value: number) => value.toFixed(props.pricePrecision ?? 2),
            tickmarksFormatter: (values: number[]) => {
              if (spec.axisTicks || propsRef.current.annotations?.axisTicks) return values.map(() => '')
              const main = propsRef.current.series.find(s => s.pane === 0 && s.visible !== false && s.priceScaleId !== 'left')
              const api = main && seriesRef.current.get(main.id)?.api
              const anchors = (propsRef.current.annotations?.priceLines ?? []).filter(line => line.axisLabel)
                .map(line => axisLabelCoordinate(api, line.value)).filter((y): y is NonNullable<typeof y> => y != null)
              return values.map(value => {
                const y = api?.priceToCoordinate(value)
                // 价签附近的普通刻度整项隐藏，避免被遮成半截数字。
                return y != null && anchors.some(anchor => Math.abs(anchor - y) < 20) ? '' : value.toFixed(propsRef.current.pricePrecision ?? 2)
              })
            },
          } : { type: 'price' as const, precision: spec.precision ?? (spec.pane === 0 ? props.pricePrecision : undefined) ?? 2,
            minMove: 10 ** -(spec.precision ?? (spec.pane === 0 ? props.pricePrecision : undefined) ?? 2) },
        ...(spec.type === 'Area' ? { lineColor: spec.color, topColor: `${spec.color}${props.intraday ? '52' : '28'}`,
          bottomColor: `${spec.color}${props.intraday ? '05' : '02'}` } : {}),
        ...(spec.type === 'Baseline' ? { baseValue: { type: 'price' as const, price: spec.baseValue! },
          // 固定到价格 pane；按曲线极值定位渐变会在全日高于昨收时产生绿色矩形。
          topLineColor: spec.color, bottomLineColor: spec.color, relativeGradient: false,
          topFillColor1: 'rgba(199,64,64,0.32)', topFillColor2: 'rgba(199,64,64,0.02)',
          bottomFillColor1: 'rgba(45,155,101,0.02)', bottomFillColor2: 'rgba(45,155,101,0.32)' } : {}),
        ...(spec.type === 'Candlestick' ? { upColor: '#C74040', downColor: '#2D9B65', borderVisible: false, wickUpColor: '#C74040', wickDownColor: '#2D9B65' } : {}),
        ...(spec.range ? { autoscaleInfoProvider: () => ({ priceRange: { minValue: spec.range!.min, maxValue: spec.range!.max } }) } : { autoscaleInfoProvider: undefined }),
      }
      let item = seriesRef.current.get(spec.id)
      if (!item) {
        const definition = spec.type === 'Candlestick' ? CandlestickSeries : spec.type === 'Area' ? AreaSeries : spec.type === 'Baseline' ? BaselineSeries : spec.type === 'Histogram' ? HistogramSeries : LineSeries
        const pane = spec.pane + (props.mainTimeAxis && spec.pane > 0 ? 1 : 0)
        const api = (spec.type === 'Volume' ? chart.addCustomSeries(new DailyVolumeSeries(), options, pane)
          : chart.addSeries(definition, options, pane)) as ISeriesApi<SeriesType>
        item = { api, data: [], pane: spec.pane, type: spec.type, scale: spec.priceScaleId }; seriesRef.current.set(spec.id, item)
        api.setData(spec.data)
      } else {
        item.api.applyOptions(options)
        updatePlotData(item.api, item.data, spec.data)
      }
      item.data = spec.data
      if (spec.pane > 0) item.api.priceScale().applyOptions({
        invertScale: !!spec.invertScale,
        entireTextOnly: !!props.intraday,
        scaleMargins: volumePanes.has(spec.pane)
          ? { top: props.intraday ? 0.22 : props.paneLabels?.[spec.pane]?.length ? 0.38 : 0.3, bottom: 0 }
          : { top: 0.28, bottom: 0.08 },
      })
      // 编辑器预览将独立副图放到第 0 个 pane。
      else if (spec.invertScale != null) item.api.priceScale().applyOptions({ invertScale: spec.invertScale })
    }
    const primarySpec = props.series.find(s => s.pane === 0 && s.visible !== false && s.priceScaleId !== 'left')
    const primary = primarySpec && seriesRef.current.get(primarySpec.id)?.api
    if (primary) {
      if (attachedMain.current !== primary) { primary.attachPrimitive(annotationRef.current); attachedMain.current = primary }
      if (props.markers && !markerRef.current) markerRef.current = createSeriesMarkers(primary, [])
    }
    const leftSpec = props.series.find(s => s.priceScaleId === 'left')
    const left = leftSpec && seriesRef.current.get(leftSpec.id)?.api
    if (left && attachedLeft.current !== left) { left.attachPrimitive(leftAnnotation.current); attachedLeft.current = left }
    for (const pane of new Set(props.series.map(s => s.pane).filter(p => p > 0))) {
      const spec = props.series.find(s => s.pane === pane)!
      const api = seriesRef.current.get(spec.id)!.api
      if (paneAnnotations.current.get(pane)?.api !== api) {
        const annotation = new ChartAnnotations(); api.attachPrimitive(annotation)
        paneAnnotations.current.set(pane, { api, annotation, volume: spec.id === 'volume' || spec.type === 'Volume' })
      }
    }
    // 原先最底部的 28px 横轴挪到主图下面，含上方 1px 分隔线；主副图高度保持不变。
    const heights = props.mainTimeAxis
      ? [props.paneHeights[0], CHART_LAYOUT.timeAxis - CHART_LAYOUT.separator, ...props.paneHeights.slice(1)] : props.paneHeights
    heights.forEach((value, i) => chart.panes()[i]?.setStretchFactor(value))
    if (props.intraday) chart.timeScale().fitContent()
    else if (initializeView) {
      const count = Math.max(...props.series.map(s => s.data.length), 0)
      if (props.visibleBars === 'all') chart.timeScale().fitContent()
      else if (count > 0) {
        // 默认每格约 12 px；宽窗不画粗柱，窄窗也保留可读的实体和间隔。
        const preferredBars = props.visibleBars ?? Math.max(32, Math.min(90, Math.round(chart.timeScale().width() / 12)))
        const bars = Math.max(preferredBars, props.minimumInitialBars ?? 0)
        const offsetPixels = props.rightOffsetPixels
        if (offsetPixels && chart.timeScale().width() > offsetPixels) {
          // 右侧像素留白按比例换算成额外的空白 bar，保证标签带出现后可见蜡烛数不变。
          const visible = Math.min(count, bars)
          const extra = offsetPixels * visible / (chart.timeScale().width() - offsetPixels)
          // 先设标签带，再更新可视区间，避免旧的蜡烛间距覆盖刚算出的偏移。
          chart.timeScale().applyOptions({ rightOffsetPixels: offsetPixels })
          chart.timeScale().setVisibleLogicalRange({ from: count - visible, to: count - 1 + extra })
        } else {
          chart.timeScale().setVisibleLogicalRange({ from: Math.max(0, count - bars), to: count - 1 })
        }
        if (typeof props.visibleBars === 'number') {
          // 原生图表在下一帧应用范围。期间更新指标时继续使用初始范围。
          const initial = initialRange.current
          initial.pending = true
          cancelAnimationFrame(initial.frame)
          initial.frame = requestAnimationFrame(() => { initial.pending = false })
        }
      }
    } else if (view) chart.timeScale().setVisibleLogicalRange(view)
    if (reset) props.onHover?.(null)
    scopeRef.current = props.scope
  }, [props.scope, props.series, props.paneHeights, props.intraday, props.visibleBars, props.minimumInitialBars, props.pricePrecision, props.mainTimeAxis, props.paneLabels])

  useEffect(() => {
    const scale = chartRef.current?.timeScale()
    if (!scale || props.focusTime == null) {
      focusRef.current = null
      return
    }
    const key = `${props.scope}:${timeKey(props.focusTime)}`
    if (focusRef.current === key) return
    const index = scale.timeToIndex(props.focusTime, false)
    const range = scale.getVisibleLogicalRange()
    if (index == null || !range) return
    focusRef.current = key
    if (range.from <= index && index <= range.to) return
    const width = Math.max(1, range.to - range.from)
    const last = Math.max(0, ...props.series.map(series => series.data.length - 1))
    const from = Math.max(0, Math.min(index - width / 2, last - width))
    scale.setVisibleLogicalRange({ from, to: Math.min(last, from + width) })
  }, [props.focusTime, props.scope, props.series])

  useEffect(() => {
    if (props.mainTimeAxis) {
      const minuteTimes = props.series.some(s => typeof s.data[0]?.time === 'number')
      timeAxis.current.update(props.series.flatMap(series => series.data.map(row => row.time)), !!props.intraday || minuteTimes, ct)
    }
  }, [props.mainTimeAxis, props.series, props.intraday, ct])

  useEffect(() => {
    const lines = [...(props.annotations?.priceLines ?? [])]
    if (props.linkedPrice != null) lines.push({ value: props.linkedPrice, color: ct.crosshair })
    annotationRef.current.update({ ...props.annotations, dates: props.annotations?.dates ?? [], priceLines: lines, textColor: ct.text, gridColor: ct.grid,
      precision: props.pricePrecision })
    leftAnnotation.current.update({ dates: [], axisTicks: props.series.find(s => s.priceScaleId === 'left')?.axisTicks, textColor: ct.text })
    paneAnnotations.current.forEach((item, pane) => item.annotation.update({ dates: [],
      labels: props.paneLabels?.[pane] ?? (item.volume ? props.volumeLabels : undefined), drawings: props.paneDrawings?.[pane], title: props.paneTitles?.[pane], readouts: props.paneReadouts?.[pane], textColor: ct.text }))
    markerRef.current?.setMarkers(markersForView(props.markers, compactRef.current))
  }, [props.annotations, props.markers, props.volumeLabels, props.paneLabels, props.paneDrawings, props.paneTitles, props.paneReadouts, props.linkedPrice, props.series, props.pricePrecision, ct])

  return <div ref={host} role="group" aria-label={props.intraday ? '分时价格与成交量图' : '日 K 与技术指标图'} data-chart-engine="lightweight" className="w-full min-w-0" style={{ height: props.height, marginBottom: props.reservedBottomSpace || undefined }} />
}
