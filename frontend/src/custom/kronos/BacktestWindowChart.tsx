import { useMemo } from 'react'
import type { EChartsOption } from 'echarts'
import { useChartTheme } from '@/lib/theme'
import { useECharts } from '@/pages/backtest/charts/useECharts'
import type { KronosBacktestWindow } from '@/lib/api'

const ACTUAL = '#38BDF8'
const PRED = '#F59E0B'

export function BacktestWindowChart({ window, height = 280 }: {
  window: KronosBacktestWindow
  height?: number
}) {
  const theme = useChartTheme()
  const lengthMismatch = window.actual.length !== window.forecast.length

  const option = useMemo<EChartsOption | null>(() => {
    if (lengthMismatch) return null
    const labels = window.forecast.map(bar => bar.t.slice(0, 10))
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
  }, [window, theme, lengthMismatch])

  const chartRef = useECharts(option)

  return (
    <div className="space-y-2">
      {lengthMismatch && (
        <div
          role="alert"
          className="rounded-lg border border-danger/25 bg-danger/5 px-3 py-2 text-[11px] leading-relaxed text-danger"
        >
          实际 K 线 {window.actual.length} 根与预测 K 线 {window.forecast.length} 根长度不一致，无法绘制回测对比图。
        </div>
      )}
      <div
        ref={chartRef}
        style={{ height, width: '100%', display: lengthMismatch ? 'none' : undefined }}
      />
    </div>
  )
}
