import { useEffect, useMemo, useState } from 'react'
import { getInstanceByDom, type EChartsOption, type SeriesOption } from 'echarts'
import { auctionVolumeTone } from '@/lib/intraday-chart'
import { CHART_COLORS } from '@/lib/lightweight-model'
import { useChartTheme } from '@/lib/theme'
import { useECharts } from '@/pages/backtest/charts/useECharts'
import {
  AUCTION_LABELS, AUCTION_SPAN, auctionClock, auctionValue, volumeTextClass,
  type AuctionMetric, type AuctionRow, type AuctionSource,
} from './auction-data'

const TIME_AXIS_HEIGHT = 30
const LAYOUTS = [
  [{ top: 16, bottom: TIME_AXIS_HEIGHT }],
  [{ top: 16, bottom: '40%' }, { top: '65%', bottom: TIME_AXIS_HEIGHT }],
  [{ top: 16, bottom: '55%' }, { top: '50%', bottom: '32%' }, { top: '73%', bottom: TIME_AXIS_HEIGHT }],
]
const volumeTick = new Intl.NumberFormat('zh-CN', { notation: 'compact', maximumFractionDigits: 2, useGrouping: false })
const MONO = 'JetBrains Mono, monospace'
const AUCTION_DIVIDER = 5 * 60
const TIME_LABELS = new Set([0, 2 * 60, 8 * 60, AUCTION_SPAN])

function readingColor(metric: AuctionMetric, row: AuctionRow) {
  if (metric === 'price' && row.price !== undefined) return 'text-blue-700 dark:text-blue-400'
  return volumeTextClass(row, metric)
}

export function AuctionChart({ rows, source }: { rows: AuctionRow[]; source: AuctionSource }) {
  const theme = useChartTheme()
  const [hovered, setHovered] = useState<AuctionRow>()
  const metrics = useMemo(() => source.metrics.filter(metric =>
    rows.some(row => row[metric] !== undefined)), [rows, source])
  const option = useMemo<EChartsOption>(() => {
    const end = Math.max(AUCTION_SPAN, rows.at(-1)?.time ?? 0)
    const series = metrics.map<SeriesOption>((metric, i) => {
      const shared = {
        name: AUCTION_LABELS[metric], xAxisIndex: i, yAxisIndex: i, encode: { x: 0, y: 1 },
        markLine: {
          silent: true, symbol: 'none', label: { show: false },
          lineStyle: { color: theme.crosshair, type: 'dashed' as const }, data: [{ xAxis: AUCTION_DIVIDER }],
        },
      }
      if (metric === 'price') {
        const priced = rows.filter(row => row.price !== undefined)
        const latest = priced.at(-1)
        return {
          ...shared, type: 'line', step: 'end', showSymbol: false,
          lineStyle: { width: 2, color: CHART_COLORS.blue }, itemStyle: { color: CHART_COLORS.blue },
          areaStyle: { color: CHART_COLORS.blue, opacity: 0.07, origin: 'start' },
          markPoint: latest && latest.price !== undefined ? {
            silent: true, symbol: 'circle', symbolSize: 6, label: { show: false },
            itemStyle: { color: CHART_COLORS.blue, borderColor: theme.tooltipBg, borderWidth: 1 },
            data: [{ name: '末笔竞价价格', coord: [latest.time, latest.price] }],
          } : undefined,
          data: rows.map(row => [row.time, row.price ?? null]),
        }
      }
      return {
        ...shared, type: 'bar', barMinWidth: 1, barMaxWidth: 6, barMinHeight: 2,
        data: rows.map(row => {
          const value = row[metric]
          // 最小柱高只用于非零量。买卖方向由颜色区分，读数始终取原始快照。
          if (!value) return { value: [row.time, null] }
          const color = CHART_COLORS[auctionVolumeTone(row.unmatched)]
          return { value: [row.time, Math.abs(value)], itemStyle: { color } }
        }),
      }
    })
    return {
      animation: false,
      grid: LAYOUTS[metrics.length - 1].map(grid => ({ ...grid, left: 20, right: 82 })),
      xAxis: metrics.map((_, i) => ({
        type: 'value', gridIndex: i, min: 0, max: end, interval: 60,
        axisLine: { show: true, lineStyle: { color: theme.border } },
        axisTick: { show: false },
        axisLabel: {
          show: i === metrics.length - 1, showMaxLabel: end === AUCTION_SPAN, hideOverlap: true, color: theme.text,
          fontSize: 11, margin: 9, fontFamily: MONO,
          rich: { boundary: { color: theme.textStrong, fontWeight: 'bold' } },
          formatter: (time: number) => {
            if (time === AUCTION_DIVIDER) return `{boundary|${auctionClock(time, false)}}`
            return TIME_LABELS.has(time) ? auctionClock(time, false) : ''
          },
        },
        splitLine: { lineStyle: { color: theme.grid } },
        axisPointer: {
          snap: true, lineStyle: { color: theme.text, type: 'dashed' },
          label: {
            show: i === metrics.length - 1, margin: 4, padding: [4, 6],
            backgroundColor: theme.crosshairLabelBg, fontFamily: MONO, fontSize: 11,
            formatter: ({ value }) => auctionClock(Number(value)),
          },
        },
      })),
      yAxis: metrics.map((metric, i) => {
        const axis = {
          type: 'value' as const, gridIndex: i, position: 'right' as const,
          axisLine: { show: false, onZero: false }, axisTick: { show: false },
        }
        const label = { color: theme.text, fontSize: 11, fontFamily: MONO }
        if (metric === 'price') return {
          ...axis, scale: true, splitNumber: 4, minInterval: 0.01,
          axisLabel: { ...label, formatter: (value: number) => value.toFixed(2) },
          splitLine: { lineStyle: { color: theme.grid } },
        }
        // 两层从各自的零线相向生长，数量单位与峰值可能不同，刻度独立。
        const peak = Math.max(...rows.map(row => Math.abs(row[metric] ?? 0)))
        return {
          ...axis, inverse: metric === 'unmatched', min: 0, max: peak || 1, interval: peak || 1,
          name: AUCTION_LABELS[metric], nameLocation: 'middle', nameRotate: 0, nameGap: 8,
          nameTextStyle: { fontSize: 11, color: theme.textStrong, align: 'left' },
          axisLabel: {
            ...label, showMaxLabel: peak > 0,
            formatter: (value: number) => value === 0 ? '0' : `${volumeTick.format(value)}${source.units[metric] ?? ''}`,
          },
          splitLine: { show: false },
        }
      }),
      axisPointer: { link: [{ xAxisIndex: 'all' }] },
      tooltip: { trigger: 'axis', triggerOn: 'mousemove|click', showContent: false },
      series,
    }
  }, [metrics, rows, source, theme])
  const chart = useECharts(option)
  useEffect(() => {
    const instance = chart.current && getInstanceByDom(chart.current)
    if (!instance) return
    // 各序列均按 rows 原序保留空点，光标落在任一层都能取回同秒的带符号读数。
    const onPointer = (event: unknown) => {
      const { dataIndex } = event as { dataIndex?: number }
      setHovered(typeof dataIndex === 'number' ? rows[dataIndex] : undefined)
    }
    instance.on('updateAxisPointer', onPointer)
    return () => {
      if (!instance.isDisposed()) instance.off('updateAxisPointer', onPointer)
    }
  }, [chart, rows])

  const active = hovered && rows.includes(hovered) ? hovered : undefined
  const reading = active ?? rows.at(-1)!
  return <>
    <div className="flex flex-wrap items-center gap-x-6 gap-y-2 border-b border-border/70 px-3 py-2 text-xs text-secondary [@container(min-width:30rem)]:px-4">
      <span className="shrink-0">{active ? '时间' : '末笔'} <time className="ml-1 font-mono font-medium text-foreground">{auctionClock(reading.time)}</time></span>
      <dl className="order-last grid min-w-0 basis-full gap-x-2 [@container(min-width:30rem)]:grid-flow-col [@container(min-width:30rem)]:auto-cols-fr [@container(min-width:58rem)]:order-none [@container(min-width:58rem)]:flex-1">
        {source.metrics.map(metric => <div key={metric} className="flex min-w-0 items-baseline justify-between gap-1 [@container(min-width:30rem)]:flex-col [@container(min-width:58rem)]:flex-row [@container(min-width:58rem)]:justify-start [@container(min-width:58rem)]:gap-2">
          <dt className="shrink-0" title={metric === 'unmatched' ? '正值为买方剩余，负值为卖方剩余'
            : metric === 'match' ? '颜色跟随同一时刻的未匹配量，未匹配量为零或缺失时用中性色' : undefined}>{AUCTION_LABELS[metric]}</dt>
          <dd className={`font-mono text-sm font-semibold tabular-nums [@container(min-width:58rem)]:text-[16px] ${readingColor(metric, reading)}`}>
            {auctionValue(metric, reading[metric], {})}
            {reading[metric] !== undefined && source.units[metric] && <> <span className="font-sans text-[11px] font-normal text-secondary">{source.units[metric]}</span></>}
          </dd>
        </div>)}
      </dl>
      {metrics.includes('unmatched') && <span className="ml-auto flex gap-3 text-[11px]">
        <span className="inline-flex items-center gap-1"><span aria-hidden="true" className="h-2 w-1.5 bg-bull" />买方剩余</span>
        <span className="inline-flex items-center gap-1"><span aria-hidden="true" className="h-2 w-1.5 bg-bear" />卖方剩余</span>
      </span>}
    </div>
    <div ref={chart} role="img" aria-label="集合竞价价格与数量走势"
      className="h-[280px] w-full [@container(min-width:30rem)]:h-[320px] [@container(min-width:40rem)]:h-[390px]" />
  </>
}
