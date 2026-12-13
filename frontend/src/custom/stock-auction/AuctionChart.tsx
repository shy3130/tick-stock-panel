import { useMemo } from 'react'
import type { EChartsOption, SeriesOption } from 'echarts'
import { fmtBigNum } from '@/lib/format'
import { CHART_COLORS } from '@/lib/lightweight-model'
import { useChartTheme } from '@/lib/theme'
import { useECharts } from '@/pages/backtest/charts/useECharts'
import { AUCTION_LABELS, AUCTION_SPAN, auctionClock, auctionValue, type AuctionMetric, type AuctionRow, type AuctionSource } from './auction-data'

const LAYOUTS = [
  [{ top: '8%', height: '82%' }],
  [{ top: '8%', height: '53%' }, { top: '71%', height: '19%' }],
  [{ top: '8%', height: '41%' }, { top: '58%', height: '14%' }, { top: '81%', height: '11%' }],
]

const COLORS: Record<AuctionMetric, string> = { price: CHART_COLORS.blue, match: CHART_COLORS.average, unmatched: CHART_COLORS.flat }
const AUCTION_DIVIDER = 5 * 60
const TIME_LABELS = new Set([0, 2 * 60, 8 * 60, AUCTION_SPAN])

export function AuctionChart({ rows, source }: { rows: AuctionRow[]; source: AuctionSource }) {
  const theme = useChartTheme()
  const option = useMemo<EChartsOption>(() => {
    const metrics = source.metrics.filter(metric => rows.some(row => row[metric] !== undefined))
    const byTime = new Map(rows.map(row => [row.time, row]))
    const end = Math.max(AUCTION_SPAN, rows.at(-1)?.time ?? 0)
    const series = metrics.map<SeriesOption>((metric, i) => {
      const referenceLines = metric === 'unmatched'
        ? [{ xAxis: AUCTION_DIVIDER }, { yAxis: 0, lineStyle: { type: 'solid' as const, color: theme.border } }]
        : [{ xAxis: AUCTION_DIVIDER }]
      const shared = {
        name: AUCTION_LABELS[metric], xAxisIndex: i, yAxisIndex: i, encode: { x: 0, y: 1 },
        markLine: {
          silent: true, symbol: 'none', label: { show: false },
          lineStyle: { color: theme.crosshair, type: 'dashed' as const }, data: referenceLines,
        },
      }
      if (metric === 'price') {
        const priced = rows.filter(row => row.price !== undefined)
        const latest = priced.at(-1)
        return {
          ...shared, type: 'line', step: 'end', showSymbol: false,
          lineStyle: { width: 2, color: COLORS.price }, itemStyle: { color: COLORS.price },
          areaStyle: { color: COLORS.price, opacity: 0.09, origin: 'start' },
          markPoint: latest && latest.price !== undefined ? {
            silent: true, symbol: 'circle', symbolSize: 6, label: { show: false },
            itemStyle: { color: COLORS.price, borderColor: theme.tooltipBg, borderWidth: 1 },
            data: [{ name: '末笔竞价价', coord: [latest.time, latest.price] }],
          } : undefined,
          data: rows.map(row => [row.time, row.price ?? null]),
        }
      }
      return {
        ...shared, type: 'bar', barMinWidth: 1, barMaxWidth: 4,
        data: rows.map(row => {
          const value = row[metric]
          const color = metric === 'match' || !value ? COLORS[metric] : value > 0 ? CHART_COLORS.up : CHART_COLORS.down
          return { value: [row.time, value ?? null], itemStyle: { color } }
        }),
      }
    })
    return {
      animation: false,
      grid: LAYOUTS[metrics.length - 1].map(grid => ({ ...grid, left: 19, right: 63 })),
      xAxis: metrics.map((_, i) => ({
        type: 'value', gridIndex: i, min: 0, max: end, interval: 60,
        axisLine: { show: i === metrics.length - 1, onZero: false, lineStyle: { color: theme.border } },
        axisTick: { show: false },
        axisLabel: {
          show: i === metrics.length - 1, showMaxLabel: end === AUCTION_SPAN, hideOverlap: true, color: theme.text,
          fontSize: 10, margin: 9, fontFamily: 'JetBrains Mono, monospace',
          rich: { boundary: { color: theme.textStrong, fontWeight: 'bold' } },
          formatter: (time: number) => {
            if (time === AUCTION_DIVIDER) return `{boundary|${auctionClock(time, false)}}`
            return TIME_LABELS.has(time) ? auctionClock(time, false) : ''
          },
        },
        splitLine: { lineStyle: { color: theme.grid } },
        axisPointer: { snap: true, label: { show: false }, lineStyle: { color: theme.crosshair } },
      })),
      yAxis: metrics.map((metric, i) => ({
        type: 'value', gridIndex: i, position: 'right', scale: metric === 'price',
        name: `${AUCTION_LABELS[metric]}${source.units[metric] ? ` (${source.units[metric]})` : ''}`,
        nameGap: 8, nameTextStyle: { fontSize: 11, color: theme.textStrong, align: 'left' },
        axisLine: { show: false }, axisTick: { show: false },
        splitNumber: metric === 'price' ? 4 : 2, minInterval: metric === 'price' ? 0.01 : 1,
        axisLabel: { color: theme.text, fontSize: 10, fontFamily: 'JetBrains Mono, monospace', formatter: (value: number) => metric === 'price' ? value.toFixed(2) : fmtBigNum(value) },
        splitLine: { lineStyle: { color: theme.grid } },
      })),
      axisPointer: { link: [{ xAxisIndex: 'all' }] },
      tooltip: {
        trigger: 'axis', triggerOn: 'mousemove|click', confine: true, renderMode: 'richText',
        backgroundColor: theme.tooltipBg, borderColor: theme.tooltipBorder, padding: [8, 10], borderRadius: 6,
        textStyle: {
          color: theme.tooltipText, fontSize: 12,
          rich: {
            clock: { color: theme.textStrong, fontFamily: 'JetBrains Mono, monospace', fontWeight: 'bold', lineHeight: 24 },
            metric: { color: theme.text, width: 62, lineHeight: 20 },
            reading: { color: theme.tooltipText, fontFamily: 'JetBrains Mono, monospace', align: 'right', width: 94, lineHeight: 20 },
          },
        },
        formatter: (input: unknown) => {
          const item = (Array.isArray(input) ? input[0] : input) as { axisValue?: number } | undefined
          const time = item?.axisValue
          const row = time !== undefined ? byTime.get(time) : undefined
          if (!row) return ''
          return [`{clock|${auctionClock(row.time)}}`, ...metrics.map(metric =>
            `{metric|${AUCTION_LABELS[metric]}}  {reading|${auctionValue(metric, row[metric], source.units)}}`)].join('\n')
        },
      },
      series,
    }
  }, [rows, source, theme])
  const chart = useECharts(option)
  return <div ref={chart} role="img" aria-label="集合竞价价格与数量走势" className="h-[320px] w-full sm:h-[390px]" />
}
