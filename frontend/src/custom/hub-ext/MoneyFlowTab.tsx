/**
 * 下钻页签 · 资金流 (data-hub money_flow, 东财 push2his)。
 * 近10日 主力/大单净流入柱状图 + 当日分钟级分时线; 金额单位元, 图内换算万。
 * 单查询失败 → 「取数失败: {error}」, 不崩页签。
 */
import { useMemo } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { useECharts } from '@/pages/backtest/charts/useECharts'
import { useChartTheme } from '@/lib/theme'
import type { EChartsOption } from 'echarts'
import { FLOW_IN_COLOR, FLOW_OUT_COLOR, TabEmpty, TabError, TabLoading, fmtSignedYuan } from './shared'

interface Props {
  symbol: string
  name: string | null
}

/** 万为轴单位 (元/1e4), tooltip 再还原成 万/亿。 */
const toWan = (v: number | undefined | null): number | null =>
  v == null || !Number.isFinite(v) ? null : v / 1e4

const signedBar = (v: number | undefined | null) => {
  const w = toWan(v)
  if (w == null) return null
  return { value: w, itemStyle: { color: w >= 0 ? FLOW_IN_COLOR : FLOW_OUT_COLOR } }
}

export default function MoneyFlowTab({ symbol }: Props) {
  const ct = useChartTheme()
  const daily = useQuery({
    queryKey: QK.hubExtMoneyFlow(symbol, 'daily'),
    queryFn: () => api.hubMoneyFlow(symbol, 'daily'),
    staleTime: 60_000,
  })
  const minute = useQuery({
    queryKey: QK.hubExtMoneyFlow(symbol, 'minute'),
    queryFn: () => api.hubMoneyFlow(symbol, 'minute'),
    staleTime: 30_000,
  })

  const dailyRows = useMemo(() => (daily.data?.data ?? []).slice(-10), [daily.data])
  const minuteRows = useMemo(() => minute.data?.data ?? [], [minute.data])

  const barOption = useMemo<EChartsOption | null>(() => {
    if (!dailyRows.length) return null
    return {
      animation: false,
      grid: { left: 56, right: 12, top: 26, bottom: 24 },
      legend: { top: 0, right: 4, textStyle: { color: ct.text, fontSize: 10 }, itemWidth: 10, itemHeight: 8 },
      tooltip: {
        trigger: 'axis',
        backgroundColor: ct.tooltipBg,
        borderColor: ct.tooltipBorder,
        textStyle: { color: ct.tooltipText, fontSize: 11 },
        formatter: (params: any) => {
          let html = `<div style="font-size:11px;margin-bottom:4px">${params[0]?.axisValue ?? ''}</div>`
          for (const p of params) {
            html += `<div style="display:flex;justify-content:space-between;gap:16px">
              <span style="color:${p.color}">${p.seriesName}</span>
              <span style="font-family:monospace">${fmtSignedYuan((p.value ?? 0) * 1e4)}</span>
            </div>`
          }
          return html
        },
      },
      xAxis: {
        type: 'category',
        data: dailyRows.map(r => (r.date ?? '').slice(5)),
        axisLabel: { color: ct.text, fontSize: 10 },
        axisLine: { lineStyle: { color: ct.border } },
        axisTick: { show: false },
      },
      yAxis: {
        type: 'value',
        name: '万元',
        nameTextStyle: { color: ct.text, fontSize: 10 },
        axisLabel: { color: ct.text, fontSize: 10 },
        splitLine: { lineStyle: { color: ct.grid } },
      },
      series: [
        { name: '主力', type: 'bar', data: dailyRows.map(r => signedBar(r.main_net)), barMaxWidth: 12 },
        { name: '大单', type: 'bar', data: dailyRows.map(r => signedBar(r.large_net)), barMaxWidth: 12 },
      ],
    }
  }, [dailyRows, ct])
  const barRef = useECharts(barOption)

  const lineOption = useMemo<EChartsOption | null>(() => {
    if (minuteRows.length < 2) return null
    return {
      animation: false,
      grid: { left: 56, right: 12, top: 26, bottom: 24 },
      legend: { top: 0, right: 4, textStyle: { color: ct.text, fontSize: 10 }, itemWidth: 10, itemHeight: 8 },
      tooltip: {
        trigger: 'axis',
        backgroundColor: ct.tooltipBg,
        borderColor: ct.tooltipBorder,
        textStyle: { color: ct.tooltipText, fontSize: 11 },
        formatter: (params: any) => {
          let html = `<div style="font-size:11px;margin-bottom:4px">${params[0]?.axisValue ?? ''}</div>`
          for (const p of params) {
            html += `<div style="display:flex;justify-content:space-between;gap:16px">
              <span style="color:${p.color}">${p.seriesName}</span>
              <span style="font-family:monospace">${fmtSignedYuan((p.value ?? 0) * 1e4)}</span>
            </div>`
          }
          return html
        },
      },
      xAxis: {
        type: 'category',
        data: minuteRows.map(r => (r.time ?? '').slice(-5)),
        axisLabel: { color: ct.text, fontSize: 10 },
        axisLine: { lineStyle: { color: ct.border } },
        axisTick: { show: false },
      },
      yAxis: {
        type: 'value',
        name: '万元',
        nameTextStyle: { color: ct.text, fontSize: 10 },
        axisLabel: { color: ct.text, fontSize: 10 },
        splitLine: { lineStyle: { color: ct.grid } },
      },
      series: [
        {
          name: '主力', type: 'line', symbol: 'none', smooth: true,
          lineStyle: { color: FLOW_IN_COLOR, width: 1.4 },
          data: minuteRows.map(r => toWan(r.main_net)),
        },
        {
          name: '大单', type: 'line', symbol: 'none', smooth: true,
          lineStyle: { color: '#FACC15', width: 1.2 },
          data: minuteRows.map(r => toWan(r.large_net)),
        },
      ],
    }
  }, [minuteRows, ct])
  const lineRef = useECharts(lineOption)

  if (daily.isLoading || minute.isLoading) return <TabLoading />
  const error = daily.data?.error ?? minute.data?.error ?? daily.error?.message ?? minute.error?.message
  if (error && !dailyRows.length) return <TabError error={error} />

  return (
    <div className="flex flex-col gap-3">
      <section>
        <div className="mb-1 flex items-baseline gap-2">
          <h3 className="text-xs font-semibold text-secondary">近10日 主力/大单净流入</h3>
          <span className="text-[10px] text-muted">单位: 元 · 红=净流入 绿=净流出</span>
        </div>
        {barOption ? <div ref={barRef} className="h-52 w-full" /> : <TabEmpty hint="近10日无日级资金流数据" />}
      </section>
      <section>
        <div className="mb-1 flex items-baseline gap-2">
          <h3 className="text-xs font-semibold text-secondary">当日分时</h3>
          <span className="text-[10px] text-muted">分钟级累计净流入 · 非交易时段可能为空</span>
        </div>
        {lineOption ? <div ref={lineRef} className="h-52 w-full" /> : <TabEmpty hint="当日暂无分钟级资金流数据" />}
      </section>
    </div>
  )
}
