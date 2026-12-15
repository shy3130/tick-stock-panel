import { useEffect, useMemo, useRef } from 'react'
import * as echarts from 'echarts'
import type { ECharts, EChartsOption } from 'echarts'
import { useChartTheme } from '@/lib/theme'
import type { KronosBar, KronosTimeframe } from '@/lib/api'

/**
 * Kronos 预测图 —— 历史 K 线 + 未来 K 线 + 成交量。
 *
 * 不改造 shared AnalysisKChart: 预测段需要独立配色、边界线和“预测”标签,
 * 且本页只消费 Kronos 的 OHLCV, 用独立 ECharts 配置隔离影响面。
 */

const BULL = '#C74040'
const BEAR = '#2D9B65'
const PRED_BULL = '#E8A317'
const PRED_BEAR = '#8B5CF6'
const PRED_LINE = '#F59E0B'

interface Props {
  history: KronosBar[]
  forecast: KronosBar[]
  timeframe: KronosTimeframe
  height?: number
  className?: string
}

function timeLabel(t: string, timeframe: KronosTimeframe): string {
  if (timeframe === '1M') return t.slice(0, 7)
  if (timeframe === '1d') return t.slice(0, 10)
  return t.slice(5, 16).replace('T', ' ')
}

function fmtAmount(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return '—'
  if (Math.abs(value) >= 1e8) return `${(value / 1e8).toFixed(2)} 亿`
  if (Math.abs(value) >= 1e4) return `${(value / 1e4).toFixed(2)} 万`
  return value.toFixed(0)
}

export function KronosChart({ history, forecast, timeframe, height = 500, className }: Props) {
  const containerRef = useRef<HTMLDivElement>(null)
  const chartRef = useRef<ECharts | null>(null)
  const theme = useChartTheme()

  const model = useMemo(() => {
    const visibleHistory = history.slice(-180)
    const bars = [...visibleHistory, ...forecast]
    const labels = bars.map(bar => timeLabel(bar.t, timeframe))
    const boundary = visibleHistory.length - 1
    const histLabels = visibleHistory.map(bar => timeLabel(bar.t, timeframe))

    const candleData = bars.map(bar => [bar.open, bar.close, bar.low, bar.high])
    const volumeData = bars.map((bar, index) => ({
      value: bar.volume,
      itemStyle: {
        color: index > boundary
          ? (bar.close >= bar.open ? 'rgba(232,163,23,0.65)' : 'rgba(139,92,246,0.65)')
          : (bar.close >= bar.open ? 'rgba(199,64,64,0.65)' : 'rgba(45,155,101,0.65)'),
      },
    }))
    const forecastLine = bars.map((bar, index) => (index > boundary ? bar.close : null))
    return { visibleHistory, bars, labels, histLabels, boundary, candleData, volumeData, forecastLine }
  }, [history, forecast, timeframe])

  const option = useMemo<EChartsOption>(() => {
    const axisLabel = { color: theme.text, fontSize: 10 }
    const splitLine = { lineStyle: { color: theme.grid } }
    const boundaryLabel = model.histLabels[model.boundary]
    const zoomStart = Math.max(0, 100 - (120 / Math.max(model.bars.length, 1)) * 100)

    return {
      animation: false,
      backgroundColor: 'transparent',
      legend: {
        top: 0,
        left: 8,
        itemWidth: 10,
        itemHeight: 8,
        textStyle: { color: theme.text, fontSize: 10 },
        data: ['历史 K', '预测 K', '预测收盘', '成交量'],
      },
      tooltip: {
        trigger: 'axis',
        axisPointer: { type: 'cross', crossStyle: { color: theme.crosshair } },
        backgroundColor: theme.tooltipBg,
        borderColor: theme.tooltipBorder,
        textStyle: { color: theme.tooltipText, fontSize: 11 },
        formatter: (params: unknown) => {
          const list = Array.isArray(params) ? params : [params]
          const first = list[0] as { dataIndex?: number } | undefined
          const index = first?.dataIndex
          if (index == null) return ''
          const bar = model.bars[index]
          if (!bar) return ''
          const predicted = index > model.boundary
          const color = bar.close >= bar.open ? (predicted ? PRED_BULL : BULL) : (predicted ? PRED_BEAR : BEAR)
          const tag = predicted ? '预测' : '历史'
          return [
            `<div style="font-size:10px;color:${theme.text};margin-bottom:4px">${tag} · ${bar.t}</div>`,
            `<div style="font-family:monospace;line-height:1.65">`,
            `开 <span style="color:${color}">${bar.open.toFixed(2)}</span>　`,
            `高 <span style="color:${color}">${bar.high.toFixed(2)}</span><br/>`,
            `低 <span style="color:${color}">${bar.low.toFixed(2)}</span>　`,
            `收 <span style="color:${color}">${bar.close.toFixed(2)}</span><br/>`,
            `量 ${fmtAmount(bar.volume)}　额 ${fmtAmount(bar.amount)}`,
            `</div>`,
          ].join('')
        },
      },
      axisPointer: { link: [{ xAxisIndex: 'all' }] },
      grid: [
        { left: 56, right: 16, top: 26, height: '62%' },
        { left: 56, right: 16, top: '76%', height: '15%' },
      ],
      xAxis: [
        {
          type: 'category',
          data: model.labels,
          boundaryGap: true,
          axisLine: { lineStyle: { color: theme.border } },
          axisLabel,
          axisTick: { show: false },
          splitLine: { show: false },
        },
        {
          type: 'category',
          gridIndex: 1,
          data: model.labels,
          boundaryGap: true,
          axisLine: { lineStyle: { color: theme.border } },
          axisLabel: { show: false },
          axisTick: { show: false },
          splitLine: { show: false },
        },
      ],
      yAxis: [
        {
          scale: true,
          axisLabel,
          splitLine,
          axisLine: { show: false },
        },
        {
          gridIndex: 1,
          scale: true,
          axisLabel: { ...axisLabel, formatter: (value: number) => fmtAmount(value) },
          splitLine,
          axisLine: { show: false },
        },
      ],
      dataZoom: [
        { type: 'inside', xAxisIndex: [0, 1], start: zoomStart, end: 100 },
        {
          type: 'slider', xAxisIndex: [0, 1], start: zoomStart, end: 100,
          bottom: 2, height: 16,
          borderColor: theme.border,
          fillerColor: theme.zoomFill,
          handleStyle: { color: theme.text },
          textStyle: { color: theme.text, fontSize: 10 },
          dataBackground: { lineStyle: { color: theme.grid }, areaStyle: { color: theme.fillSubtle } },
        },
      ],
      series: [
        {
          name: '历史 K',
          type: 'candlestick',
          data: model.candleData.map((item, index) => (index <= model.boundary ? item : '-')) as any,
          itemStyle: { color: BULL, color0: BEAR, borderColor: BULL, borderColor0: BEAR },
          markLine: model.boundary >= 0 ? {
            symbol: 'none',
            silent: true,
            label: { show: false },
            lineStyle: { color: PRED_LINE, type: 'dashed', width: 1 },
            data: [{ xAxis: boundaryLabel }],
          } : undefined,
        },
        {
          name: '预测 K',
          type: 'candlestick',
          data: model.candleData.map((item, index) => (index > model.boundary ? item : '-')) as any,
          itemStyle: {
            color: PRED_BULL, color0: PRED_BEAR,
            borderColor: PRED_BULL, borderColor0: PRED_BEAR,
            borderWidth: 1,
          },
        },
        {
          name: '预测收盘',
          type: 'line',
          data: model.forecastLine,
          connectNulls: false,
          symbol: 'circle',
          symbolSize: 3,
          smooth: false,
          lineStyle: { color: PRED_LINE, width: 1, type: 'dashed' },
          itemStyle: { color: PRED_LINE },
        },
        {
          name: '成交量',
          type: 'bar',
          xAxisIndex: 1,
          yAxisIndex: 1,
          data: model.volumeData,
          barMaxWidth: 10,
        },
      ],
    }
  }, [model, theme])

  useEffect(() => {
    const el = containerRef.current
    if (!el) return
    const chart = echarts.init(el, undefined, { renderer: 'canvas' })
    chartRef.current = chart
    chart.setOption(option, true)
    const observer = new ResizeObserver(() => chart.resize())
    observer.observe(el)
    return () => {
      observer.disconnect()
      chart.dispose()
      chartRef.current = null
    }
  }, [option])

  return <div ref={containerRef} className={className} style={{ height, width: '100%' }} />
}
