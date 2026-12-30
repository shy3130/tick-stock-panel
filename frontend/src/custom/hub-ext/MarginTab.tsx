/**
 * 下钻页签 · 融资融券 (data-hub margin_series kind=margin, 东财 datacenter 近30日)。
 * 融资余额折线 (单位元, 图内换算亿); 余额只增减幅渲染, 红涨绿跌不适用 → 单色线。
 */
import { useMemo } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { useECharts } from '@/pages/backtest/charts/useECharts'
import { useChartTheme } from '@/lib/theme'
import type { EChartsOption } from 'echarts'
import { TabEmpty, TabError, TabLoading } from './shared'

interface Props {
  symbol: string
  name: string | null
}

export default function MarginTab({ symbol }: Props) {
  const ct = useChartTheme()
  const q = useQuery({
    queryKey: QK.hubExtMargin(symbol),
    queryFn: () => api.hubMargin(symbol),
    staleTime: 60_000,
  })

  const rows = useMemo(() => {
    const data = q.data?.data ?? []
    // 上游按日期降序, 图表按时间正序
    return [...data].sort((a, b) => (a.date ?? '').localeCompare(b.date ?? ''))
  }, [q.data])

  const option = useMemo<EChartsOption | null>(() => {
    if (!rows.length) return null
    return {
      animation: false,
      grid: { left: 56, right: 12, top: 16, bottom: 24 },
      tooltip: {
        trigger: 'axis',
        backgroundColor: ct.tooltipBg,
        borderColor: ct.tooltipBorder,
        textStyle: { color: ct.tooltipText, fontSize: 11 },
        formatter: (params: any) => {
          const p = params[0]
          const val = (p.value ?? 0) * 1e8
          return `<div style="font-size:11px;margin-bottom:2px">${p.axisValue}</div>
            <div style="font-family:monospace">融资余额 ${(val / 1e8).toFixed(2)}亿</div>`
        },
      },
      xAxis: {
        type: 'category',
        data: rows.map(r => (r.date ?? '').slice(5)),
        axisLabel: { color: ct.text, fontSize: 10 },
        axisLine: { lineStyle: { color: ct.border } },
        axisTick: { show: false },
      },
      yAxis: {
        type: 'value',
        name: '亿元',
        nameTextStyle: { color: ct.text, fontSize: 10 },
        axisLabel: { color: ct.text, fontSize: 10 },
        splitLine: { lineStyle: { color: ct.grid } },
        scale: true,
      },
      series: [
        {
          name: '融资余额', type: 'line', symbol: 'circle', symbolSize: 3, smooth: true,
          lineStyle: { color: '#8B5CF6', width: 1.6 },
          itemStyle: { color: '#8B5CF6' },
          areaStyle: { color: 'rgba(139,92,246,0.08)' },
          data: rows.map(r => (r.rzye == null || !Number.isFinite(r.rzye) ? null : r.rzye / 1e8)),
        },
      ],
    }
  }, [rows, ct])
  const ref = useECharts(option)

  if (q.isLoading) return <TabLoading />
  const error = q.data?.error ?? q.error?.message
  if (error && !rows.length) return <TabError error={error} />
  if (!rows.length) return <TabEmpty hint="暂无融资融券明细 (标的可能非两融标的)" />

  const latest = rows[rows.length - 1]
  const latestYi = latest?.rzye != null && Number.isFinite(latest.rzye) ? (latest.rzye / 1e8).toFixed(2) : '—'
  return (
    <div className="flex flex-col gap-2">
      <div className="flex items-baseline gap-2">
        <h3 className="text-xs font-semibold text-secondary">融资余额 (近30日)</h3>
        <span className="text-[10px] text-muted">
          最新 {latest?.date} · <span className="font-mono">{latestYi}</span> 亿
        </span>
      </div>
      <div ref={ref} className="h-56 w-full" />
    </div>
  )
}
