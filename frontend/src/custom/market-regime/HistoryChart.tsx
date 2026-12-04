import { useEffect, useMemo, useRef, useState, type CSSProperties } from 'react'
import * as echarts from 'echarts'
import {
  MARKET_PHASE_COLORS, MARKET_PHASE_LABELS, MARKET_PHASE_ORDER,
  REGIME_STATE_COLORS, REGIME_STATE_LABELS, type RegimeRow, type RegimeState,
} from '@/lib/api'
import { chartTheme, type Theme } from '@/lib/theme'

export const STATE_ORDER: RegimeState[] = ['strong', 'lean_strong', 'range', 'lean_weak', 'weak']
export const REGIME_DIMENSIONS = [
  { name: '赚钱', field: 'profit_score', dark: '#eab875', light: '#996317' },
  { name: '投机', field: 'speculation_score', dark: '#c1a1f1', light: '#7f50b2' },
  { name: '抗跌', field: 'resilience_score', dark: '#62cdb0', light: '#16765f' },
  { name: '趋势', field: 'trend_score', dark: '#73c8e8', light: '#18718a' },
] as const

export const SCORE_LEVELS = [0, 30, 45, 55, 70, 100]
const VISIBLE_DAYS = 60
const CHART_FONT = 'Inter, -apple-system, BlinkMacSystemFont, sans-serif'
const scoreMetric = { name: '综合分', dark: '#8bacff', light: '#2b5bbc' }
const limitUpMetric = { name: '涨停数', dark: '#f08079', light: '#ba544e' }
const limitDownMetric = { name: '跌停数', dark: '#65bf9d', light: '#327c61' }
const heightMetric = { name: '高度', dark: '#8bacff', light: '#2b5bbc' }
const firstBoardMetric = { name: '首板', dark: '#5677a2', light: '#7595bf' }
const ge2Metric = { name: '2板+', dark: '#d6a866', light: '#a36a24' }
const promoMetric = { name: '晋级率', dark: '#6fcdb8', light: '#147d68' }
const sealMetric = { name: '封板率', dark: '#c1a1f1', light: '#7f50b2' }

const overviewMetrics = [
  { ...scoreMetric, kind: 'line', visible: true },
  { ...limitUpMetric, kind: 'bar', visible: true },
  { ...limitDownMetric, kind: 'bar', visible: true },
  ...REGIME_DIMENSIONS.map(metric => ({ ...metric, kind: 'dashed', visible: false })),
]
const phaseMetrics = [
  { ...heightMetric, kind: 'line', visible: true },
  { ...firstBoardMetric, kind: 'bar', visible: true },
  { ...ge2Metric, kind: 'bar', visible: true },
  { ...promoMetric, kind: 'line', visible: true },
  { ...sealMetric, kind: 'dashed', visible: false },
]

function makeOption(rows: RegimeRow[], mode: 'overview' | 'phase', theme: Theme): echarts.EChartsOption {
  const phase = mode === 'phase'
  const ct = chartTheme(theme)
  const dates = rows.map(row => row.date)
  const latest = rows[rows.length - 1]
  const metricNames = phase ? phaseMetrics : overviewMetrics
  const stateGridIndex = phase ? 3 : 1
  const stateYAxisIndex = phase ? 3 : 2
  const axes = Array.from({ length: stateGridIndex + 1 }, (_, i) => i)
  const plotSides = { left: 37, right: phase ? 13 : 43 }

  const line = (
    metric: { name: string; light: string; dark: string }, data: (number | null)[], index: number,
    style: Partial<echarts.LineSeriesOption> = {},
  ): echarts.LineSeriesOption => ({
    id: metric.name, name: metric.name, type: 'line', data, xAxisIndex: index, yAxisIndex: index,
    itemStyle: { color: metric[theme] }, showSymbol: rows.length === 1, symbol: 'circle', symbolSize: 6,
    lineStyle: { color: metric[theme], width: 2 }, z: 3, ...style,
  })

  const bar = (
    metric: { name: string; light: string; dark: string }, data: (number | null)[], index: number,
    { itemStyle, ...style }: Partial<echarts.BarSeriesOption> = {},
  ): echarts.BarSeriesOption => ({
    name: metric.name, type: 'bar', data, xAxisIndex: index, yAxisIndex: index,
    barMaxWidth: 12, ...style, itemStyle: { color: metric[theme], borderRadius: [2, 2, 0, 0], ...itemStyle },
  })

  const countBars: Partial<echarts.BarSeriesOption> = {
    xAxisIndex: 0, barMaxWidth: 10, barGap: '15%', barCategoryGap: '20%', itemStyle: { opacity: .72 }, z: 1,
  }

  const series: echarts.SeriesOption[] = phase ? [
    line(heightMetric, rows.map(row => row.max_consecutive), 0, { step: 'middle' }),
    bar(firstBoardMetric, rows.map(row => row.first_board ?? null), 1, { stack: 'limit-up', itemStyle: { borderRadius: 0 } }),
    bar(ge2Metric, rows.map(row => row.ge2_count ?? null), 1, { stack: 'limit-up' }),
    line(promoMetric, rows.map(row => row.promo_rate == null ? null : row.promo_rate * 100), 2),
    line(sealMetric, rows.map(row => row.seal_rate == null ? null : row.seal_rate * 100), 2,
      { lineStyle: { color: sealMetric[theme], width: 1.5, type: 'dashed' } }),
  ] : [
    line(scoreMetric, rows.map(row => row.score), 0, {
      areaStyle: {
        color: { type: 'linear', x: 0, y: 0, x2: 0, y2: 1, colorStops: [
          { offset: 0, color: `${scoreMetric[theme]}47` }, { offset: 1, color: `${scoreMetric[theme]}03` },
        ] },
      },
      markLine: {
        silent: true, symbol: 'none', label: { show: false }, lineStyle: { color: ct.crosshair, type: 'dashed', opacity: .56 },
        data: SCORE_LEVELS.slice(1, -1).map(yAxis => ({ yAxis })),
      },
      markPoint: {
        silent: true, symbol: 'circle', symbolSize: 7, label: { show: false },
        data: [{ name: '最新综合分', coord: [latest.date, latest.score] }],
      },
    }),
    bar(limitUpMetric, rows.map(row => row.limit_up ?? null), 1, countBars),
    bar(limitDownMetric, rows.map(row => row.limit_down ?? null), 1, countBars),
    ...REGIME_DIMENSIONS.map(metric => line(metric, rows.map(row => row[metric.field] ?? null), 0, {
      lineStyle: { color: metric[theme], type: 'dashed', width: 1.4 }, z: 4,
    })),
  ]

  // Use the same category scale for the strip and the plots, including after zooming.
  series.push({
    name: phase ? '阶段色带' : '状态色带', type: 'bar', xAxisIndex: stateGridIndex, yAxisIndex: stateYAxisIndex,
    barWidth: '100%', silent: true,
    data: rows.map(row => ({ value: 1, itemStyle: { color: phase
      ? (row.phase ? MARKET_PHASE_COLORS[row.phase] : ct.border)
      : REGIME_STATE_COLORS[row.state] } })),
  })

  const axisLabel = { color: ct.text, fontSize: 11, margin: 8 }
  const plotAxis = (gridIndex: number, name: string): echarts.YAXisComponentOption => ({
    type: 'value', gridIndex, position: 'left', min: 0, splitNumber: 2, minInterval: 1,
    name, nameGap: 9, nameTextStyle: { color: ct.textStrong, fontSize: 11, align: 'left', padding: [0, 0, 0, 4] },
    axisLabel, splitLine: { lineStyle: { color: ct.grid } },
  })

  const grids = phase ? [
    { top: 26, height: '20%' },
    { top: '36%', height: '20%' },
    { top: '65%', bottom: 78 },
  ] : [{ top: 28, bottom: 78 }]

  return {
    animation: false,
    textStyle: { fontFamily: CHART_FONT },
    grid: [...grids, { bottom: 53, height: 11 }].map(grid => ({ ...grid, ...plotSides })),
    legend: {
      show: false, data: metricNames.map(metric => metric.name),
      selected: Object.fromEntries(metricNames.map(metric => [metric.name, metric.visible])),
    },
    axisPointer: { link: [{ xAxisIndex: 'all' }] },
    tooltip: {
      trigger: 'axis', confine: true, renderMode: 'richText', backgroundColor: ct.tooltipBg,
      borderColor: ct.tooltipBorder, borderWidth: 1, padding: [9, 12],
      textStyle: { color: ct.tooltipText, fontSize: 12, lineHeight: 20 },
      axisPointer: { type: 'line', lineStyle: { color: ct.crosshair, type: 'dashed' } },
      formatter: params => {
        const index = (Array.isArray(params) ? params[0] : params)?.dataIndex
        const row = index == null ? undefined : rows[index]
        if (!row) return ''
        if (phase) {
          const stage = row.phase ? MARKET_PHASE_LABELS[row.phase] : '暂无阶段'
          const percent = (value: number | null | undefined) => value == null ? '—' : `${(value * 100).toFixed(1)}%`
          return [
            `${row.date}   ${stage}`,
            `高度 ${row.max_consecutive} 板   完整度 ${percent(row.ladder_completeness)}`,
            `涨停 ${row.limit_up ?? '—'} 家   首板 ${row.first_board ?? '—'}   2板+ ${row.ge2_count ?? '—'}`,
            `晋级率 ${percent(row.promo_rate)}   封板率 ${percent(row.seal_rate)}`,
          ].join('\n')
        }
        return [
          `${row.date}   ${REGIME_STATE_LABELS[row.state]}`,
          `综合分 ${row.score}`,
          `涨停 ${row.limit_up ?? '—'} 家   跌停 ${row.limit_down ?? '—'} 家`,
          `赚钱 ${row.profit_score ?? '—'}   投机 ${row.speculation_score ?? '—'}`,
          `抗跌 ${row.resilience_score ?? '—'}   趋势 ${row.trend_score ?? '—'}`,
        ].join('\n')
      },
    },
    xAxis: axes.map(gridIndex => ({
      type: 'category', gridIndex, data: dates, boundaryGap: true,
      axisLine: { show: false }, axisTick: { show: false },
      axisPointer: { show: true, label: { show: false } },
      axisLabel: {
        ...axisLabel, show: gridIndex === stateGridIndex, hideOverlap: true,
        formatter: (date: string) => date.slice(5),
      },
    })),
    yAxis: [
      ...(phase ? [
        plotAxis(0, '高度 / 板'), plotAxis(1, '涨停 / 家'),
        { ...plotAxis(2, '比率 / %'), max: 100, interval: 50 },
      ] : [
        { ...plotAxis(0, '综合分 / 100'), max: 100, interval: 25 },
        {
          ...plotAxis(0, '涨跌停 / 家'), position: 'right', splitNumber: 4, splitLine: { show: false },
          axisTick: { show: true, length: 3, lineStyle: { color: ct.crosshair } },
          nameTextStyle: { color: ct.textStrong, fontSize: 11, align: 'right', padding: [0, 4, 0, 0] },
        } satisfies echarts.YAXisComponentOption,
      ]),
      { type: 'value', gridIndex: stateGridIndex, show: false, min: 0, max: 1 },
    ],
    dataZoom: rows.length === 1 ? [] : [
      {
        type: 'slider', xAxisIndex: axes, startValue: Math.max(0, rows.length - VISIBLE_DAYS), endValue: rows.length - 1,
        ...plotSides, bottom: 6, height: 17, borderRadius: 4, brushSelect: false,
        borderColor: ct.border, backgroundColor: ct.fillSubtle, fillerColor: `${scoreMetric[theme]}28`,
        textStyle: { color: ct.text }, showDetail: false, moveHandleSize: 0,
        handleIcon: 'path://M-5 0H5V20H-5Z', handleSize: '90%',
        handleStyle: { color: ct.text, borderColor: ct.border },
        dataBackground: { lineStyle: { color: ct.crosshair }, areaStyle: { color: ct.fillSubtle } },
        selectedDataBackground: { lineStyle: { color: scoreMetric[theme], opacity: .72 }, areaStyle: { color: 'transparent' } },
      },
      { type: 'inside', xAxisIndex: axes, zoomOnMouseWheel: 'ctrl', moveOnMouseWheel: false },
    ],
    series,
  }
}

export function HistoryChart({ rows, mode, theme, visible, selectedDate, onSelectDate }: {
  rows: RegimeRow[]
  mode: 'overview' | 'phase'
  theme: Theme
  visible: boolean
  selectedDate?: string | null
  onSelectDate?: (date: string) => void
}) {
  const phase = mode === 'phase'
  const metrics = phase ? phaseMetrics : overviewMetrics
  const [visibleMetrics, setVisibleMetrics] = useState(() => new Set(metrics.filter(metric => metric.visible).map(metric => metric.name)))
  const host = useRef<HTMLDivElement>(null)
  const instance = useRef<echarts.ECharts | null>(null)
  const applied = useRef<{ option: echarts.EChartsOption; range: string; selectedDate?: string | null } | null>(null)
  const option = useMemo(() => makeOption(rows, mode, theme), [rows, mode, theme])
  const range = `${rows[0].date}:${rows[rows.length - 1].date}:${rows.length}`

  useEffect(() => {
    const el = host.current
    if (!el) return
    const resize = () => { if (!el.closest('[hidden]')) instance.current?.resize() }
    const observer = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(resize) : null
    observer?.observe(el)
    if (!observer) window.addEventListener('resize', resize)
    return () => {
      observer?.disconnect()
      if (!observer) window.removeEventListener('resize', resize)
      instance.current?.dispose()
      instance.current = null
      applied.current = null
    }
  }, [])

  useEffect(() => {
    if (!visible || !host.current) return
    const chart = instance.current ?? (instance.current = echarts.init(host.current, undefined, { renderer: 'canvas' }))
    const previous = applied.current
    if (previous?.option !== option) {
      // Keep the visible dates when a theme change or refresh only changes the presentation or values.
      const zoom = previous?.range === range
        ? (chart.getOption().dataZoom as { start?: number; end?: number }[] | undefined)?.[0]
        : undefined
      chart.setOption({ ...option, legend: {
        ...option.legend, selected: Object.fromEntries(metrics.map(metric => [metric.name, visibleMetrics.has(metric.name)])),
      } }, { notMerge: true })
      if (zoom?.start != null && zoom.end != null) chart.dispatchAction({ type: 'dataZoom', dataZoomIndex: 0, start: zoom.start, end: zoom.end })
    }
    if (phase && (selectedDate || previous?.selectedDate) && (previous?.option !== option || previous?.selectedDate !== selectedDate)) {
      chart.setOption({ series: [{ id: heightMetric.name, type: 'line', markLine: {
        silent: true, symbol: 'none', label: { show: false }, lineStyle: { color: heightMetric[theme], type: 'dashed' },
        data: selectedDate ? [{ xAxis: selectedDate }] : [],
      } }] })
    }
    applied.current = { option, range, selectedDate }
    chart.resize()
  }, [option, range, phase, metrics, theme, visible, selectedDate, visibleMetrics])

  useEffect(() => {
    const chart = instance.current
    if (!visible || !chart || !onSelectDate) return
    const zr = chart.getZr()
    const onClick = ({ offsetX, offsetY }: { offsetX: number; offsetY: number }) => {
      if (!chart.containPixel({ gridIndex: 'all' }, [offsetX, offsetY])) return
      const index = Math.round(chart.convertFromPixel({ xAxisIndex: 0 }, offsetX) as number)
      if (rows[index]) onSelectDate(rows[index].date)
    }
    zr.on('click', onClick)
    return () => { if (!chart.isDisposed()) zr.off('click', onClick) }
  }, [rows, visible, onSelectDate])

  return (
    <>
      <div className={`regime-chart-keys${phase ? '' : ' regime-overview-keys'}`} role="group" aria-label="图表指标">
        {metrics.map(metric => {
          const active = visibleMetrics.has(metric.name)
          return <button key={metric.name} type="button" aria-pressed={active} onClick={() => {
            const next = new Set(visibleMetrics)
            if (active) next.delete(metric.name)
            else next.add(metric.name)
            setVisibleMetrics(next)
            instance.current?.dispatchAction({ type: active ? 'legendUnSelect' : 'legendSelect', name: metric.name })
          }}>
            <i aria-hidden="true" className={`regime-key-mark regime-key-${metric.kind}`} style={{ '--series-color': metric[theme] } as CSSProperties} />
            {metric.name}
          </button>
        })}
      </div>
      <div className="regime-chart-field">
        <div ref={host} className={`regime-chart${phase ? ' regime-phase-chart' : ''}`} role="img"
          aria-label={phase ? '情绪周期高度、宽度与晋级率历史趋势图' : '环境综合分、四维指标与涨跌停历史趋势图'} />
      </div>
      <div className="regime-chart-footer">
        <div className="regime-legend" role="group" aria-label={phase ? '情绪阶段图例' : '环境状态图例'}>
          {phase ? MARKET_PHASE_ORDER.map(item => (
            <span key={item}><i style={{ backgroundColor: MARKET_PHASE_COLORS[item] }} />{MARKET_PHASE_LABELS[item]}</span>
          )) : STATE_ORDER.map(item => (
            <span key={item}><i style={{ backgroundColor: REGIME_STATE_COLORS[item] }} />{REGIME_STATE_LABELS[item]}</span>
          ))}
        </div>
        {rows.length > 1 && <span className="regime-chart-range">{rows[0].date} 至 {rows[rows.length - 1].date}</span>}
      </div>
    </>
  )
}
