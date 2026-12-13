import { useMemo, useState } from 'react'
import type { SeriesMarker, Time } from 'lightweight-charts'
import { isCandleBullish, isFlatBearishCandle, type ChartMarker, type DailyChartProps, type OHLC } from '@/lib/chart-types'
import { SUB_CHART_META, volMaN, volumeRatioAt, volumeRatioLabels, volumeRatioReadout } from '@/lib/chart-indicators'
import { CHART_COLORS as C, chartBarTime, lineData, validChartRows, type PlotSeries } from '@/lib/lightweight-model'
import { fmtVolume, fmtPct, pricePrecision, priceReadoutColorClass } from '@/lib/format'
import { CHART_LAYOUT, plotPaneHeights } from '@/lib/chart-layout'
import { useTheme, type Theme } from '@/lib/theme'
import { EVENT_COLORS, eventBodyColor } from '@/lib/daily-candle-events'
import { FinancialPlot } from './FinancialPlot'
import { TRADE_COLORS, type AnnotationData, type AnnotationPriceZone } from './ChartAnnotations'
import { indicatorPaneDrawings, indicatorPlotSeries, indicatorReadouts } from '@/lib/custom-chart-indicators'
import { computeUnfilledGaps } from '@/lib/kline-gaps'

const fields = {
  macd: [['macd_dif', 'DIF', 'yellow'], ['macd_dea', 'DEA', 'purple']],
  rsi: [['rsi_6', 'RSI6', 'yellow'], ['rsi_14', 'RSI14', 'blue'], ['rsi_24', 'RSI24', 'purple']],
  kdj: [['kdj_k', 'K', 'yellow'], ['kdj_d', 'D', 'blue'], ['kdj_j', 'J', 'purple']],
} as const
const LINE_COLORS = {
  yellow: { dark: '#FACC15', light: '#A16207' },
  blue: { dark: '#3B82F6', light: '#2563EB' },
  purple: { dark: '#8B5CF6', light: '#7C3AED' },
  gray: { dark: '#A1A1AA', light: '#71717A' },
  orange: { dark: '#F97316', light: '#C2410C' },
  pink: { dark: '#D58BDD', light: '#A21CAF' },
  cyan: { dark: '#22D3EE', light: '#0E7490' },
  up: { dark: C.up, light: C.up },
  down: { dark: C.down, light: '#15803D' },
} as const
const GAP_COLORS = {
  up: {
    dark: { fillColor: 'rgba(239, 68, 68, 0.15)' },
    light: { fillColor: 'rgba(220, 38, 38, 0.12)' },
  },
  down: {
    dark: { fillColor: 'rgba(52, 211, 153, 0.20)' },
    light: { fillColor: 'rgba(16, 185, 129, 0.16)' },
  },
} as const
const maFields = [['ma5', 'gray'], ['ma10', 'blue'], ['ma20', 'orange'], ['ma60', 'purple']] as const
const maWindows = [5, 10, 20, 60] as const
const bollFields = [['boll_upper', '上轨', 'pink'], ['ma20', '中轨', 'orange'], ['boll_lower', '下轨', 'cyan']] as const

const price = (v: number | null | undefined, digits = 2) => v != null && Number.isFinite(v)
  ? (Number(v.toFixed(digits)) === 0 ? 0 : v).toFixed(digits) : '—'
const volume = (v: number | null | undefined) => v != null && Number.isFinite(v) && v >= 0 ? fmtVolume(v) : '—'
type EventMarker = ChartMarker & { event: NonNullable<ChartMarker['event']> }
const isEvent = (marker: ChartMarker): marker is EventMarker => marker.event === 'limit_up' || marker.event === 'broken_limit_up' || marker.event === 'limit_down' || marker.event === 'limit_down_recovery'
const EVENT_PRIORITY = { limit_down: 3, broken_limit_up: 2, limit_up: 1, limit_down_recovery: 0 } as const
const eventTextColor = (event: EventMarker, row: OHLC, theme: Theme) => event.event === 'limit_down_recovery'
  ? EVENT_COLORS.limit_down_recovery[row.close > row.open ? 'bullLabel' : 'label'][theme]
  : event.event === 'limit_down' ? EVENT_COLORS.limit_down.label[theme] : eventBodyColor(event.event, row, theme)

export function LightweightDaily({ data, assetType, symbol = '', height = 480, activeIndicators = [], showMA = true, showInfoBar = true,
  markers = [], ranges, priceLines, showMarkers = true, markerStyle = 'label', showGaps = false, volumeCompare = { enabled: true, days: 1 }, addedDate, strategyDate,
  linkedPrice, onPriceHover, focusDate, deriveMovingAverages = false, onDateClick, onPriceDoubleClick, visibleBars, stockInfo,
  customIndicatorValues, customVolumeCompare, alignedLayout = false, mainTimeAxis = false, reservedBottomSpace, timeMode = 'daily', periodCode }: DailyChartProps) {
  const rows = useMemo(() => {
    const valid = validChartRows(data, timeMode)
    if (!deriveMovingAverages) return valid
    const sums = maWindows.map(() => 0)
    return valid.map((row, index) => {
      const averaged = { ...row }
      maWindows.forEach((window, slot) => {
        sums[slot] += row.close
        if (index >= window) sums[slot] -= valid[index - window].close
        averaged[maFields[slot][0]] = index >= window - 1 ? sums[slot] / window : null
      })
      return averaged
    })
  }, [data, timeMode, deriveMovingAverages])
  const strategyIndex = useMemo(() => strategyDate ? rows.findIndex(row => row.date === strategyDate) : -1, [rows, strategyDate])
  const markedDate = strategyIndex >= 0 ? strategyDate : undefined
  const minimumInitialBars = strategyIndex >= 0 ? rows.length - Math.max(0, strategyIndex - 1) : undefined
  const precision = pricePrecision(assetType)
  const theme = useTheme()
  const color = (key: keyof typeof LINE_COLORS) => LINE_COLORS[key][theme]
  const volumeMAs = useMemo(() => ({ 5: volMaN(rows, 5), 10: volMaN(rows, 10) }), [rows])
  // 完整区间的截止日改变时重新适配，同一交易日的实时更新保留用户视口。
  const fitEnd = visibleBars === 'all' ? rows.at(-1)?.date ?? '' : ''
  const scope = `${symbol}:${timeMode}:${periodCode ?? ''}:${rows[0]?.date ?? ''}:${fitEnd}:${visibleBars ?? ''}:${markedDate ?? ''}:${ranges?.map(range => `${range.start}:${range.end}`).join(';') ?? ''}`
  const [hover, setHover] = useState<{ scope: string; time: string } | null>(null)
  const matchHover = (rowDate: string, hoverTime: string) => timeMode === 'minute' ? rowDate.slice(0, 16) === hoverTime.slice(0, 16) : rowDate === hoverTime
  const index = hover?.scope === scope ? rows.findIndex(d => matchHover(d.date, hover.time)) : -1
  const focusedIndex = useMemo(() => !focusDate ? -1 : rows.findIndex(row => {
    const date = row.date.slice(0, 10)
    return (row.barStartDate ?? date) <= focusDate && focusDate <= (row.barEndDate ?? date)
  }), [focusDate, rows])
  const focusedBar = rows[focusedIndex]?.date
  const i = index >= 0 ? index : focusedIndex >= 0 ? focusedIndex : rows.length - 1
  const current = rows[i], previous = rows[i - 1]
  const events = useMemo(() => {
    const result = new Map<string, EventMarker>()
    for (const marker of markers) if (isEvent(marker)) {
      const existing = result.get(marker.date)
      if (!existing || EVENT_PRIORITY[marker.event] > EVENT_PRIORITY[existing.event]) result.set(marker.date, marker)
    }
    return result
  }, [markers])
  const currentEvent = showMarkers && markerStyle === 'candle' && current ? events.get(current.date) : undefined
  const selected = useMemo(() => activeIndicators.filter(key => SUB_CHART_META.some(d => d.key === key)), [activeIndicators])
  const customSubs = customIndicatorValues?.results.filter(r => r.pane === 'sub') ?? []
  const customMain = indicatorReadouts(customIndicatorValues, current?.date, 'main')
  const model = useMemo(() => {
    const barTime = (d: string) => chartBarTime(d, timeMode)
    const series: PlotSeries[] = [{ id: 'price', type: 'Candlestick', pane: 0, data: rows.map((r, idx) => {
      const event = showMarkers && markerStyle === 'candle' ? events.get(r.date) : undefined
      const flatBear = !event && isFlatBearishCandle(r, rows[idx - 1]?.close)
      return { time: barTime(r.date), open: r.open, high: r.high, low: r.low, close: r.close,
        ...(event ? { color: eventBodyColor(event.event, r, theme) } : flatBear ? { color: C.down, wickColor: C.down } : {}),
      }
    }) }]
    const addLine = (id: string, values: ReturnType<typeof lineData>, color: string, pane = 0,
      options: Pick<PlotSeries, 'range' | 'precision' | 'priceFormat'> = {}) => {
      series.push({ id, type: 'Line', pane, data: values, color, ...options })
    }
    if (showMA) for (const [key, token] of maFields) addLine(key, lineData(rows, key, timeMode), color(token))
    if (activeIndicators.includes('boll')) for (const [key, , token] of bollFields) addLine(`boll:${key}`, lineData(rows, key, timeMode), color(token))
    selected.forEach((key, offset) => {
      const pane = offset + 1
      if (key === 'vol') {
        series.push({ id: 'volume', type: 'Volume', pane, priceFormat: 'volume', data: rows.map((r, idx) => ({
          time: barTime(r.date), value: r.volume ?? 0,
          color: isCandleBullish(r, rows[idx - 1]?.close) ? 'rgba(199,64,64,0.55)' : 'rgba(45,155,101,0.55)',
        })) })
        for (const [n, token] of [[5, 'yellow'], [10, 'purple']] as const) {
          const ma = volumeMAs[n]
          addLine(`vol${n}`, rows.map((r, i) => ma[i] == null ? { time: barTime(r.date) } : { time: barTime(r.date), value: ma[i]! }), color(token), pane, { priceFormat: 'volume' })
        }
      } else {
        const lines = fields[key as keyof typeof fields]
        for (const [field, label, token] of lines) addLine(label, lineData(rows, field, timeMode), color(token), pane,
          { range: key === 'rsi' ? { min: 0, max: 100 } : undefined, precision: key === 'macd' ? 3 : 1 })
        if (key === 'macd') series.push({ id: 'macd_hist', type: 'Histogram', pane, precision: 3, data: rows.map(r => r.macd_hist == null || !Number.isFinite(r.macd_hist) ? { time: barTime(r.date) } : {
          time: barTime(r.date), value: r.macd_hist, color: `${color(r.macd_hist >= 0 ? 'up' : 'down')}99`,
        }) })
      }
    })
    series.push(...indicatorPlotSeries(customIndicatorValues, timeMode, selected.length + 1, timeMode === 'minute'))
    return series
  }, [rows, timeMode, showMA, selected, activeIndicators, events, markerStyle, showMarkers, theme, volumeMAs, customIndicatorValues])
  const plotHeight = Math.max(260, height - (showInfoBar ? CHART_LAYOUT.readout : 0))
  const paneHeights = useMemo(() => plotPaneHeights(plotHeight, selected.length + customSubs.length), [plotHeight, selected.length, customSubs.length])
  const chartMarkers = useMemo<SeriesMarker<Time>[]>(() => showMarkers ? markers
    .filter(m => !m.trade && rows.some(r => r.date === m.date) && !(isEvent(m) && markerStyle === 'candle'))
    .sort((a, b) => a.date.localeCompare(b.date)).map(m => {
      const appearance: Pick<SeriesMarker<Time>, 'shape' | 'size'> = isEvent(m)
        ? { shape: 'circle', size: 0 }
        : { shape: m.kind === 'neutral' ? 'circle' : m.kind === 'buy' ? 'arrowUp' : 'arrowDown' }
      return {
        time: chartBarTime(m.date, timeMode), position: m.above || (m.kind === 'sell' && m.event !== 'limit_down' && m.event !== 'limit_down_recovery') ? 'aboveBar' : 'belowBar',
        color: isEvent(m) && (!m.color || m.color === EVENT_COLORS[m.event].body.dark)
          ? EVENT_COLORS[m.event].label[theme] : m.color ?? (m.kind === 'buy' ? C.up : m.kind === 'sell' ? C.down : '#F59E0B'),
        text: m.label ?? '', ...appearance,
      }
    }) : [], [markers, showMarkers, rows, markerStyle, theme, timeMode])
  const paneDrawings = useMemo(() => indicatorPaneDrawings(customIndicatorValues, timeMode, selected.length + 1, timeMode === 'minute'), [customIndicatorValues, timeMode, selected.length])
  const unfilledGaps = useMemo(
    () => (showGaps ? computeUnfilledGaps(rows) : []),
    [rows, showGaps],
  )
  const annotations = useMemo(() => {
    const addedRow = addedDate && timeMode === 'daily' ? rows.filter(r => r.date <= addedDate).at(-1) : null
    const dates = rows.map(r => r.date)
    const tradeMarkers: NonNullable<AnnotationData['tradeMarkers']> = []
    if (showMarkers) for (const { date, kind, label, trade } of markers) {
      if (!trade || kind === 'neutral' || !label) continue
      const row = rows.find(r => r.date === date)
      if (!row) continue
      const event = events.get(date)
      tradeMarkers.push({
        time: chartBarTime(date, timeMode), kind, text: label, price: trade.chartPrice,
        wick: kind === 'buy' ? row.low : row.high,
        besideEvent: markerStyle === 'label' && !!event && !!event.above === (kind === 'sell'),
        ...TRADE_COLORS[kind][theme],
      })
    }
    const verticals = []
    if (markedDate) {
      const label = addedRow?.date === markedDate ? '策略日 · 自选' : '策略日'
      verticals.push({ time: chartBarTime(markedDate, timeMode), label, color: C.purple })
    }
    if (addedRow && addedRow.date !== markedDate) {
      verticals.push({ time: chartBarTime(addedRow.date, timeMode), label: '自选', color: C.blue })
    }
    if (focusedBar && focusedBar !== markedDate && focusedBar !== addedRow?.date) {
      verticals.push({ time: chartBarTime(focusedBar, timeMode), label: focusDate?.slice(5) ?? '', color: C.blue })
    }
    const priceZones: AnnotationPriceZone[] = unfilledGaps.map(gap => ({
      startDate: gap.startDate,
      low: gap.low,
      high: gap.high,
      ...GAP_COLORS[gap.direction][theme],
    }))
    return { dates, ranges, priceLines, tradeMarkers, ...(priceZones.length ? { priceZones } : {}), drawings: paneDrawings[0], verticals }
  }, [rows, ranges, priceLines, addedDate, markedDate, focusedBar, focusDate, paneDrawings, timeMode, unfilledGaps, theme,
    showMarkers, markers, events, markerStyle])
  const volumeLabels = useMemo(() => selected.includes('vol') && volumeCompare.enabled ? rows.flatMap((row, idx) => {
    const ratio = volumeRatioAt(rows, idx, volumeCompare.days)
    return ratio == null ? [] : [{ time: chartBarTime(row.date, timeMode), value: row.volume ?? 0, text: `${ratio.toFixed(1)}x` }]
  }) : [], [rows, selected, volumeCompare.enabled, volumeCompare.days, timeMode])
  const paneTitles = useMemo(() => ['', ...selected.map(key => SUB_CHART_META.find(d => d.key === key)!.label), ...customSubs.map(d => d.name)], [selected, customIndicatorValues])
  const paneLabels = useMemo(() => [undefined, ...selected.map(() => undefined), ...customSubs.map(indicator => {
    const settings = customVolumeCompare?.[indicator.id]
    return settings ? volumeRatioLabels(rows, customIndicatorValues!.times, indicator, settings, timeMode) : undefined
  })], [selected, rows, customIndicatorValues, customVolumeCompare, timeMode])
  const paneReadouts = useMemo(() => [[], ...selected.map(key => {
    const result: NonNullable<AnnotationData['readouts']> = []
    if (key === 'vol') {
      result.push({ text: `量 ${volume(current?.volume)}`, color: current ? color(isCandleBullish(current, previous?.close) ? 'up' : 'down') : undefined })
      for (const [n, token] of [[5, 'yellow'], [10, 'purple']] as const) result.push({ text: `VOL${n} ${volume(volumeMAs[n][i])}`, color: color(token) })
      if (volumeCompare.enabled) {
        const ratio = volumeRatioAt(rows, i, volumeCompare.days)
        result.push({ text: `量比 ${ratio == null ? '—' : `${ratio.toFixed(2)}x`}` })
      }
    } else {
      for (const [field, label, token] of fields[key as keyof typeof fields]) result.push({ text: `${label} ${price(current?.[field], key === 'macd' ? 3 : 1)}`, color: color(token) })
      if (key === 'macd') result.push({ text: `MACD ${price(current?.macd_hist, 3)}`,
        color: current?.macd_hist == null || !Number.isFinite(current.macd_hist) ? undefined : color(current.macd_hist >= 0 ? 'up' : 'down') })
    }
    return result
  }), ...indicatorReadouts(customIndicatorValues, current?.date).map((items, index) => {
    const settings = customVolumeCompare?.[customSubs[index]?.id]
    if (settings && customSubs[index]?.outputs.some(o => o.style === 'volume' && !o.hidden)) {
      return [...items, ...volumeRatioReadout(rows, i, settings)]
    }
    return items
  })], [selected, current, rows, i, volumeCompare.days, volumeCompare.enabled, theme, volumeMAs, customIndicatorValues, customVolumeCompare])
  const change = previous?.close ? current.close / previous.close - 1 : null
  const turnover = current?.turnover_rate != null && Number.isFinite(current.turnover_rate)
    ? current.turnover_rate / 100
    : (stockInfo?.float_shares && current?.volume != null ? current.volume * 100 / stockInfo.float_shares : null)
  const dateDisplay = current
    ? (current.barStartDate && current.barEndDate && current.barStartDate !== current.barEndDate
      ? `${current.barStartDate} ~ ${current.barEndDate}${current.barCount ? ` (${current.barCount}日)` : ''}`
      : (timeMode === 'minute' ? current.date.slice(5, 16) : current.date))
    : '—'

  return <div className={`min-w-0 ${alignedLayout ? 'stock-chart-contents' : ''}`} data-testid="lightweight-daily">
    {showInfoBar && <div className={`min-h-16 border-b border-border/50 px-3 py-2 text-[11px] font-mono tabular-nums ${alignedLayout || customMain.length ? '' : 'xl:h-16'}`}>
      <div className="flex min-h-5 flex-wrap items-center gap-x-3 gap-y-1">
        <span className="font-medium text-foreground">{dateDisplay}</span>
        {currentEvent && <span style={{ color: eventTextColor(currentEvent, current, theme) }} title="阴阳按收盘价与开盘价判断，影线保留原来的涨跌色">
          {currentEvent.event === 'limit_down' ? '跌停' : currentEvent.event === 'broken_limit_up' || currentEvent.event === 'limit_down_recovery'
            ? `${currentEvent.event === 'broken_limit_up' ? '炸板' : '翘板'} · ${current.close > current.open ? '收阳' : current.close < current.open ? '收阴' : '开收同价'}`
            : currentEvent.label && /^\d+$/.test(currentEvent.label) ? `${currentEvent.label}连板` : '涨停'}
        </span>}
        {([['开', current?.open], ['高', current?.high], ['低', current?.low], ['收', current?.close]] as const).map(([name, value]) =>
          <span key={name} className="text-muted">
            {name} <span className={priceReadoutColorClass(value, previous?.close)}>{price(value, precision)}</span>
          </span>)}
        {change != null && <span style={{ color: change >= 0 ? C.up : C.down }}>{fmtPct(change)}</span>}
        {turnover != null && <span className="text-muted">换手 {fmtPct(turnover)}</span>}
      </div>
      <div className="mt-1 flex min-h-4 flex-wrap gap-x-4 gap-y-1 text-[10px]">
        {showMA && maFields.map(([field, token]) => <span key={field} style={{ color: color(token) }}>{field.toUpperCase()} {price(current?.[field], precision)}</span>)}
        {activeIndicators.includes('boll') && <span className="inline-flex flex-wrap gap-x-3" aria-label="BOLL 读数">
          <span className="text-muted">BOLL</span>
          {bollFields.map(([field, label, token]) => <span key={field} style={{ color: color(token) }}>{`${label} ${price(current?.[field], precision)}`}</span>)}
        </span>}
        {customMain.flat().map((item, index) => <span key={index} style={{ color: item.color }}>{item.text}</span>)}
        {index >= 0 && previous && <span className="text-secondary">至今 <span style={{ color: rows.at(-1)!.close >= previous.close ? C.up : C.down }}>{fmtPct(rows.at(-1)!.close / previous.close - 1)}</span> · 周期 {rows.length - index}</span>}
      </div>
    </div>}
    <FinancialPlot scope={scope} series={model} height={plotHeight} reservedBottomSpace={reservedBottomSpace} paneHeights={paneHeights} pricePrecision={precision} lockPaneHeights={alignedLayout} mainTimeAxis={mainTimeAxis}
      markers={chartMarkers} annotations={annotations} volumeLabels={volumeLabels} paneLabels={paneLabels} paneTitles={paneTitles} paneReadouts={paneReadouts} paneDrawings={paneDrawings}
      linkedPrice={linkedPrice} visibleBars={visibleBars} minimumInitialBars={minimumInitialBars} currentPrice={rows.at(-1)?.close}
      focusTime={focusedBar ? chartBarTime(focusedBar, timeMode) : undefined}
      onHover={time => {
        setHover(time ? { scope, time } : null)
        if (onPriceHover) onPriceHover(time ? rows.find(row => matchHover(row.date, time))?.close ?? null : null)
      }} onSelect={onDateClick} onPriceDoubleClick={onPriceDoubleClick} />
  </div>
}
