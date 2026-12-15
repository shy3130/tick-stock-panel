import { useEffect, useMemo, useRef } from 'react'
import * as echarts from 'echarts'
import type { EChartsOption } from 'echarts'
import { useChartTheme } from '@/lib/theme'
import type { KronosBacktestWindow } from '@/lib/api'

const ACTUAL = '#38BDF8'
const PRED = '#F59E0B'

export function BacktestWindowChart({ window, height = 280 }: {
  window: KronosBacktestWindow
  height?: number
}) {
  const containerRef = useRef<HTMLDivElement>(null)
  const theme = useChartTheme()

  const option = useMemo<EChartsOption>(() => {
    const labels = window.actual.map(bar => bar.t.slice(0, 10))
    return {
      animation: false,
      backgroundColor: 'transparent',
      legend: {
        top: 0,
        left: 4,
        itemWidth: 10,
        itemHeight: 8,
        textStyle: { color: theme.text, fontSize: 10 },
        data: ['实际收盘', '预测收盘'],
      },
      tooltip: {
        trigger: 'axis',
        backgroundColor: theme.tooltipBg,
        borderColor: theme.tooltipBorder,
        textStyle: { color: theme.tooltipText, fontSize: 11 },
        valueFormatter: (value: unknown) => (typeof value === 'number' ? value.toFixed(2) : '—'),
      },
      grid: { left: 50, right: 12, top: 28, bottom: 24 },
      xAxis: {
        type: 'category',
        data: labels,
        axisLabel: { color: theme.text, fontSize: 10 },
        axisLine: { lineStyle: { color: theme.border } },
        axisTick: { show: false },
      },
      yAxis: {
        scale: true,
        axisLabel: { color: theme.text, fontSize: 10 },
        splitLine: { lineStyle: { color: theme.grid } },
        axisLine: { show: false },
      },
      series: [
        {
          name: '实际收盘',
          type: 'line',
          data: window.actual.map(bar => bar.close),
          symbol: 'circle',
          symbolSize: 4,
          lineStyle: { color: ACTUAL, width: 2 },
          itemStyle: { color: ACTUAL },
        },
        {
          name: '预测收盘',
          type: 'line',
          data: window.forecast.map(bar => bar.close),
          symbol: 'circle',
          symbolSize: 4,
          lineStyle: { color: PRED, width: 2, type: 'dashed' },
          itemStyle: { color: PRED },
        },
      ],
    }
  }, [window, theme])

  useEffect(() => {
    const el = containerRef.current
    if (!el) return
    const chart = echarts.init(el, undefined, { renderer: 'canvas' })
    chart.setOption(option, true)
    const observer = new ResizeObserver(() => chart.resize())
    observer.observe(el)
    return () => {
      observer.disconnect()
      chart.dispose()
    }
  }, [option])

  return <div ref={containerRef} style={{ height, width: '100%' }} />
}
