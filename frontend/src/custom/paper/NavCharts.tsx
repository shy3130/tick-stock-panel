import { useMemo } from 'react'
import type { EChartsOption, LineSeriesOption } from 'echarts'
import type { PaperCompareRow, PaperNavItem } from '@/lib/api'
import { fmtPct } from '@/lib/format'
import { useChartTheme, type ChartTheme } from '@/lib/theme'
import { useECharts } from '@/pages/backtest/charts/useECharts'

const COMPARE_COLORS = ['#3B82F6', '#F59E0B', '#10B981', '#EF4444', '#8B5CF6', '#06B6D4', '#EC4899', '#84CC16']
const money = new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
const positive = (v?: number): v is number => v != null && Number.isFinite(v) && v > 0

function axes(dates: string[], theme: ChartTheme): EChartsOption {
  return {
    animation: false,
    grid: { left: 8, right: 22, top: 38, bottom: 6, containLabel: true },
    legend: {
      type: 'scroll', top: 2, left: 4, right: 4, itemWidth: 16, itemHeight: 8,
      textStyle: { color: theme.text, fontSize: 11 }, pageTextStyle: { color: theme.text },
    },
    xAxis: {
      type: 'category', data: dates, boundaryGap: dates.length === 1,
      axisLine: { lineStyle: { color: theme.border } }, axisTick: { show: false },
      axisLabel: { color: theme.text, fontSize: 10, hideOverlap: true, showMaxLabel: true, formatter: (date: string) => date.slice(5) },
    },
    yAxis: {
      type: 'value', scale: true, splitNumber: 4,
      axisLabel: { color: theme.text, fontSize: 10 },
      splitLine: { lineStyle: { color: theme.grid } },
    },
    tooltip: {
      trigger: 'axis', confine: true, renderMode: 'richText',
      backgroundColor: theme.tooltipBg, borderColor: theme.tooltipBorder,
      textStyle: { color: theme.tooltipText, fontSize: 12 },
    },
  }
}

function line(name: string, color: string, data: (number | null)[]): LineSeriesOption {
  // 只有一条记录，或有效点两侧都缺价时，保留孤立点。
  const isolated = data.some((v, i) => v != null && data[i - 1] == null && data[i + 1] == null)
  return {
    name, type: 'line', data, connectNulls: false,
    symbol: 'circle', showSymbol: isolated, showAllSymbol: true, symbolSize: data.length === 1 ? 8 : 5,
    lineStyle: { color, width: 2 }, itemStyle: { color },
  }
}

export function NavChart({ nav }: { nav: PaperNavItem[] }) {
  const theme = useChartTheme()
  const first = nav[0].nav
  const anchor = nav.find(n => positive(n.benchmark_close))
  const option = useMemo<EChartsOption>(() => {
    const account = line('虚拟账户', '#8B5CF6', nav.map(n => positive(first) ? n.nav / first * 100 : null))
    account.areaStyle = { color: '#8B5CF6', opacity: 0.08, origin: 'start' }
    const estimates = nav.filter(n => n.estimated_symbols?.length || n.cost_symbols?.length)
    if (estimates.length && positive(first)) {
      account.markPoint = {
        silent: true, symbol: 'circle', symbolSize: 8, label: { show: false },
        itemStyle: { color: '#F59E0B', borderColor: theme.tooltipBg, borderWidth: 1 },
        data: estimates.map(n => ({ name: n.date, coord: [n.date, n.nav / first * 100] })),
      }
    }
    const series = [account]
    const base = anchor?.benchmark_close
    // 基准缺首日时，从首个共同报价日的账户净值起算，避免错开日期比较涨跌。
    if (anchor && positive(base) && positive(first)) {
      const benchmark = line('沪深300', theme.text, nav.map(n => positive(n.benchmark_close)
        ? n.benchmark_close / base * (anchor.nav / first) * 100 : null))
      benchmark.lineStyle = { color: theme.text, width: 1.5 }
      series.push(benchmark)
    }
    const chart = axes(nav.map(n => n.date), theme)
    return {
      ...chart, series,
      tooltip: {
        ...chart.tooltip,
        formatter: input => {
          const n = nav[(Array.isArray(input) ? input[0] : input)?.dataIndex]
          if (!n) return ''
          return [
            n.date + (n.reconstructed ? ' · 已复算' : ''),
            '总资产  ' + money.format(n.nav) + ' 元',
            '账户净值  ' + (positive(first) ? (n.nav / first * 100).toFixed(2) : '—'),
            '沪深300  ' + (positive(n.benchmark_close) && positive(base) && anchor && positive(first)
              ? (n.benchmark_close / base * (anchor.nav / first) * 100).toFixed(2) : '暂无收盘价'),
            n.estimated_symbols?.length ? '前收估算  ' + n.estimated_symbols.join('、') : '',
            n.cost_symbols?.length ? '成本估算  ' + n.cost_symbols.join('、') : '',
          ].filter(Boolean).join('\n')
        },
      },
    }
  }, [nav, first, anchor, theme])
  const chart = useECharts(option)
  const missing = nav.filter(n => !positive(n.benchmark_close))
  const estimated = nav.filter(n => n.estimated_symbols?.length)
  const atCost = nav.filter(n => n.cost_symbols?.length)
  const rebuilt = nav.filter(n => n.reconstructed)
  const dates = (points: PaperNavItem[]) => points.map(n => n.date).join('、')
  const last = nav[nav.length - 1]
  return (
    <>
      <div className="mt-1 flex flex-wrap items-baseline gap-x-3 gap-y-1 text-[11px] text-muted">
        <span>{last.date} 收盘 <b className="font-mono font-medium text-foreground">{money.format(last.nav)} 元</b></span>
        <span>{nav.length} 个交易日 · 首日 = 100</span>
        {rebuilt.length > 0 && <span title={dates(rebuilt)}>已复算 {rebuilt.length} 日</span>}
        {estimated.length > 0 && <span className="text-warning" title={dates(estimated)}>前收估算 {estimated.length} 日</span>}
        {atCost.length > 0 && <span className="text-warning" title={dates(atCost)}>成本估算 {atCost.length} 日</span>}
        {missing.length > 0 && <span className="text-warning" title={dates(missing)}>沪深300 缺 {missing.length} 日</span>}
        {anchor && anchor !== nav[0] && <span>基准从 {anchor.date} 对齐</span>}
      </div>
      <div ref={chart} className="mt-1 h-56 w-full" role="img" aria-label="账户与沪深300收盘净值曲线" />
    </>
  )
}

export function CompareChart({ rows }: { rows: PaperCompareRow[] }) {
  const theme = useChartTheme()
  const option = useMemo<EChartsOption>(() => {
    const dates = [...new Set(rows.flatMap(r => r.nav.map(n => n.date)))].sort()
    return {
      ...axes(dates, theme),
      series: rows.map((r, i) => {
        const byDay = new Map(r.nav.map(n => [n.date, n.nav]))
        const base = r.nav[0]?.nav
        const label = rows.some(other => other !== r && other.name === r.name) ? r.name + ' · ' + r.account : r.name
        const series = line(label, COMPARE_COLORS[i % COMPARE_COLORS.length], dates.map(day => {
          const value = byDay.get(day)
          return value != null && positive(base) ? value / base : null
        }))
        series.id = r.account
        series.tooltip = { valueFormatter: v => typeof v === 'number' && Number.isFinite(v)
          ? v.toFixed(4) + '  (' + fmtPct(v - 1) + ')' : '—' }
        return series
      }),
    }
  }, [rows, theme])
  const chart = useECharts(option)
  return <div ref={chart} className="h-56 w-full" role="img" aria-label="多账户收盘净值对比" />
}
