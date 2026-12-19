import { Fragment, useEffect, useMemo, useState, type ReactNode } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  AlertTriangle, ChevronDown, ChevronRight, ExternalLink, Info, Loader2,
  RefreshCw, Search, Star, TrendingUp, X,
} from 'lucide-react'
import {
  api,
  type CapitalEntryRow,
  type CapitalEntryStatus,
} from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { useQuoteStatus } from '@/lib/useSharedQueries'
import { cn } from '@/lib/cn'
import { fmtPct } from '@/lib/format'
import { klineDateRange } from '@/lib/kline'
import { useDialogBackdrop } from '@/lib/useDialogBackdrop'
import { openStockPreview } from '@/extensions/stockPreview'
import { PageHeader } from '@/components/PageHeader'
import { EmptyState } from '@/components/EmptyState'
import { ErrorState } from '@/components/ErrorState'
import { StockDailyKChart } from '@/components/StockDailyKChart'

type StatusFilter = 'all' | CapitalEntryStatus

const STATUS_META: Record<CapitalEntryStatus, { label: string; tone: string; dot: string }> = {
  confirmed: {
    label: '确认入场',
    tone: 'border-accent/30 bg-accent/10 text-accent',
    dot: 'bg-accent',
  },
  watch: {
    label: '疑似起量',
    tone: 'border-warning/30 bg-warning/10 text-warning',
    dot: 'bg-warning',
  },
  vetoed: {
    label: '否决',
    tone: 'border-danger/30 bg-danger/10 text-danger',
    dot: 'bg-danger',
  },
}

const STATUS_ORDER: CapitalEntryStatus[] = ['confirmed', 'watch', 'vetoed']

function fmtRatio(v: number | null | undefined, digits = 2): string {
  if (v == null || Number.isNaN(Number(v))) return '--'
  return Number(v).toFixed(digits)
}

function fmtPercent(v: number | null | undefined, digits = 2): string {
  if (v == null || Number.isNaN(Number(v))) return '--'
  return `${(Number(v) * 100).toFixed(digits)}%`
}

function fmtPrice(v: number | null | undefined): string {
  if (v == null || Number.isNaN(Number(v))) return '--'
  return Number(v).toFixed(2)
}

function pctClass(v: number | null | undefined): string {
  if (v == null || Number.isNaN(Number(v)) || Number(v) === 0) return 'text-foreground'
  return Number(v) > 0 ? 'text-bull' : 'text-bear'
}

function StatusBadge({ status, label }: { status: CapitalEntryStatus | null; label: string }) {
  if (!status) return <span className="text-muted">--</span>
  const meta = STATUS_META[status]
  return (
    <span className={cn('inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] font-medium', meta.tone)}>
      <span className={cn('h-1.5 w-1.5 rounded-full', meta.dot)} aria-hidden="true" />
      {label || meta.label}
    </span>
  )
}

function MaBadge({ label, above }: { label: string; above: boolean }) {
  return (
    <span
      className={cn(
        'inline-flex items-center rounded px-1 py-0.5 font-mono text-[10px]',
        above ? 'bg-bull/10 text-bull' : 'bg-bear/10 text-bear',
      )}
      title={`${label}: 收盘${above ? '高于' : '低于'} ${label.replace('↑', '').replace('↓', '')}`}
    >
      {label}{above ? '↑' : '↓'}
    </span>
  )
}

function ScoreBar({ score }: { score: number | null }) {
  const value = Math.max(0, Math.min(100, Number(score ?? 0)))
  const tone = value >= 70 ? 'bg-accent' : value >= 45 ? 'bg-warning' : 'bg-muted'
  return (
    <div className="flex min-w-[74px] items-center gap-1.5">
      <div className="h-1.5 w-12 overflow-hidden rounded-full bg-elevated" aria-hidden="true">
        <div className={cn('h-full rounded-full', tone)} style={{ width: `${value}%` }} />
      </div>
      <span className="font-mono text-[11px] tabular-nums text-secondary">{score == null ? '--' : value.toFixed(1)}</span>
    </div>
  )
}

function FilterChip({
  active, onClick, children, count, tone,
}: {
  active: boolean
  onClick: () => void
  children: ReactNode
  count?: number
  tone?: string
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      aria-pressed={active}
      className={cn(
        'inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-xs transition-colors',
        active
          ? 'border-accent/40 bg-accent/10 font-medium text-accent'
          : 'border-border text-secondary hover:bg-elevated hover:text-foreground',
      )}
    >
      {tone && <span className={cn('h-1.5 w-1.5 rounded-full', tone)} aria-hidden="true" />}
      {children}
      {count != null && (
        <span className={cn('font-mono text-[10px] tabular-nums', active ? 'text-accent' : 'text-muted')}>{count}</span>
      )}
    </button>
  )
}

function CriteriaPanel() {
  return (
    <section className="border-t border-border bg-surface/60 px-5 py-4 text-xs leading-6 text-secondary" aria-label="口径说明">
      <div className="grid gap-4 md:grid-cols-2">
        <div className="space-y-2">
          <h3 className="flex items-center gap-1.5 text-[13px] font-semibold text-foreground">
            <TrendingUp className="h-3.5 w-3.5 text-accent" /> 信号口径
          </h3>
          <p><span className="font-medium text-accent">确认入场</span>：首次 60 日新高，且量比或金额比在 1.5~3。</p>
          <p><span className="font-medium text-warning">疑似起量</span>：距 60 日收盘高点 ≤3%，量比 1.2~2，收盘位置 &gt;60%，收盘站上 MA20 且在 MA60 上方。</p>
          <p><span className="font-medium text-danger">否决</span>：量比 &gt;5（一日游）、放量（量比或金额比≥1.5）且在 MA60 下方、收盘突破布林上轨、连续放量后缩量滞涨、纯放量（量比≥2 且非首次新高、距高点 &gt;3%）。</p>
          <p className="text-muted">纯放量（量比≥2）是负 alpha，不能单独作为入场信号，只作否决信息。</p>
        </div>
        <div className="space-y-2">
          <h3 className="flex items-center gap-1.5 text-[13px] font-semibold text-foreground">
            <Info className="h-3.5 w-3.5 text-accent" /> 字段与评分
          </h3>
          <p>量比 = 当日成交量 ÷ 前 5 日均量；金额比 = 当日成交额 ÷ 前 5 日均额；距 60 日高 = (60 日收盘最高 − 收盘) ÷ 60 日收盘最高；收盘位置 = (收盘 − 最低) ÷ (最高 − 最低)。</p>
          <p>综合评分 = 状态基础分（确认 40 / 疑似 32 / 否决 10）+ 量比甜点区（最高 20）+ 距高点（最高 15）+ 收盘位置（最高 10）+ MA20/MA60 各 5 + 金额比 5 − 风险标签（每个 10，最多 30），截断 0~100。</p>
          <p className="text-muted">数据为日线 enriched 收盘口径（前复权）。研究样本 2026-03-19 至 2026-12-17：确认入场 5 日超额 +0.50%（t=2.28，胜率 47%），纯放量 5 日 −0.29%（t=−5.44）。5 日主力净流入为 v2 预留，尚未接入。</p>
          <p className="text-muted">完整口径见仓库 <span className="font-mono text-[11px]">docs/capital-entry-monitor.md</span>。</p>
        </div>
      </div>
    </section>
  )
}

function HistoryTable({ rows }: { rows: CapitalEntryRow[] }) {
  if (rows.length === 0) {
    return <div className="rounded-card border border-border bg-surface p-6 text-center text-xs text-muted">近 120 个交易日没有命中过三类状态。</div>
  }
  return (
    <div className="overflow-auto rounded-card border border-border">
      <table className="w-full min-w-[560px] border-collapse text-left text-xs">
        <thead className="sticky top-0 z-10 bg-elevated text-[11px] text-muted">
          <tr>
            <th className="px-2.5 py-2 font-medium">日期</th>
            <th className="px-2.5 py-2 text-right font-medium">收盘</th>
            <th className="px-2.5 py-2 text-right font-medium">涨跌幅</th>
            <th className="px-2.5 py-2 text-right font-medium">距高点</th>
            <th className="px-2.5 py-2 text-right font-medium">量比</th>
            <th className="px-2.5 py-2 text-right font-medium">金额比</th>
            <th className="px-2.5 py-2 text-right font-medium">收盘位置</th>
            <th className="px-2.5 py-2 font-medium">状态</th>
            <th className="px-2.5 py-2 text-right font-medium">评分</th>
          </tr>
        </thead>
        <tbody>
          {rows.map(row => (
            <tr key={`${row.symbol}-${row.date}`} className="border-t border-border/60 hover:bg-elevated/50">
              <td className="whitespace-nowrap px-2.5 py-1.5 font-mono text-[11px] text-secondary">{row.date}</td>
              <td className="px-2.5 py-1.5 text-right font-mono tabular-nums">{fmtPrice(row.close)}</td>
              <td className={cn('px-2.5 py-1.5 text-right font-mono tabular-nums', pctClass(row.change_pct))}>{fmtPct(row.change_pct)}</td>
              <td className="px-2.5 py-1.5 text-right font-mono tabular-nums text-secondary">{fmtPercent(row.dist_60d_high)}</td>
              <td className="px-2.5 py-1.5 text-right font-mono tabular-nums">{fmtRatio(row.vol_ratio)}</td>
              <td className="px-2.5 py-1.5 text-right font-mono tabular-nums">{fmtRatio(row.amount_ratio)}</td>
              <td className="px-2.5 py-1.5 text-right font-mono tabular-nums">{fmtPercent(row.close_position, 0)}</td>
              <td className="px-2.5 py-1.5"><StatusBadge status={row.status} label={row.status_label} /></td>
              <td className="px-2.5 py-1.5 text-right font-mono tabular-nums">{scoreText(row.score)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

function scoreText(score: number | null): string {
  return score == null ? '--' : Number(score).toFixed(1)
}

function DetailDrawer({ symbol, name, onClose }: { symbol: string; name: string; onClose: () => void }) {
  const backdrop = useDialogBackdrop(onClose)
  const range = useMemo(() => klineDateRange(), [])
  const history = useQuery({
    queryKey: QK.capitalEntryHistory(symbol, 120),
    queryFn: () => api.capitalEntryHistory(symbol, 120),
  })

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape') onClose() }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  return (
    <div className="fixed inset-0 z-[80] flex justify-end bg-black/40" {...backdrop}>
      <aside
        role="dialog"
        aria-modal="true"
        aria-label={`${name || symbol} 资金起量详情`}
        className="flex h-full w-full max-w-3xl flex-col overflow-hidden border-l border-border bg-base shadow-2xl"
      >
        <header className="flex shrink-0 items-center gap-3 border-b border-border px-4 py-3">
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-2">
              <h2 className="truncate text-sm font-semibold text-foreground">{name || symbol}</h2>
              <span className="font-mono text-xs text-muted">{symbol}</span>
            </div>
            <div className="mt-0.5 text-[11px] text-muted">日 K 与近 120 交易日信号历史</div>
          </div>
          <button
            type="button"
            onClick={() => openStockPreview({ symbol, name: name || undefined })}
            className="inline-flex items-center gap-1 rounded-btn border border-border px-2 py-1 text-xs text-secondary hover:bg-elevated hover:text-foreground"
          >
            <ExternalLink className="h-3.5 w-3.5" /> 个股详情
          </button>
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭"
            className="rounded-btn p-1.5 text-muted hover:bg-elevated hover:text-foreground"
          >
            <X className="h-4 w-4" />
          </button>
        </header>

        <div className="min-h-0 flex-1 space-y-4 overflow-auto p-4">
          <section className="rounded-card border border-border bg-surface p-2">
            <StockDailyKChart symbol={symbol} dateRange={range} height={300} renderer="lightweight" />
          </section>

          <section aria-label="信号历史" className="space-y-2">
            <div className="flex items-center justify-between">
              <h3 className="text-xs font-semibold text-foreground">信号历史</h3>
              {history.data?.as_of && <span className="text-[11px] text-muted">数据截至 {history.data.as_of}</span>}
            </div>
            {history.isLoading && (
              <div className="flex items-center gap-2 rounded-card border border-border bg-surface p-4 text-xs text-muted">
                <Loader2 className="h-3.5 w-3.5 animate-spin" /> 加载信号历史…
              </div>
            )}
            {history.isError && (
              <div className="rounded-card border border-danger/30 bg-danger/5 p-4 text-xs text-danger">
                信号历史加载失败：{history.error instanceof Error ? history.error.message : '未知错误'}
              </div>
            )}
            {history.data && <HistoryTable rows={history.data.rows} />}
          </section>
        </div>
      </aside>
    </div>
  )
}

export function CapitalEntry() {
  const qc = useQueryClient()
  const [status, setStatus] = useState<StatusFilter>('all')
  const [poolOnly, setPoolOnly] = useState(false)
  const [grouped, setGrouped] = useState(true)
  const [search, setSearch] = useState('')
  const [showCriteria, setShowCriteria] = useState(false)
  const [selected, setSelected] = useState<{ symbol: string; name: string } | null>(null)
  const [sort, setSort] = useState<{ key: 'score' | 'vol_ratio' | 'dist_60d_high' | 'change_pct'; desc: boolean }>({ key: 'score', desc: true })

  const quoteStatus = useQuoteStatus({ poll: true })
  const isTrading = quoteStatus.data?.is_trading_hours ?? false

  const scan = useQuery({
    queryKey: QK.capitalEntryScan(status === 'all' ? undefined : status, poolOnly),
    queryFn: () => api.capitalEntryScan({
      status: status === 'all' ? undefined : status,
      poolOnly,
      limit: 500,
    }),
    placeholderData: prev => prev,
    refetchInterval: isTrading ? 60_000 : false,
  })

  const pool = useQuery({
    queryKey: QK.capitalEntryWatchPool,
    queryFn: api.capitalEntryWatchPool,
    staleTime: 30_000,
  })

  const savePool = useMutation({
    mutationFn: (symbols: string[]) => api.saveCapitalEntryWatchPool(symbols),
    onSuccess: data => {
      qc.setQueryData(QK.capitalEntryWatchPool, data)
      qc.invalidateQueries({ queryKey: ['capital-entry', 'scan'] })
    },
  })

  const poolSymbols = pool.data?.symbols ?? scan.data?.watch_pool ?? []
  const poolSet = useMemo(() => new Set(poolSymbols), [poolSymbols])

  const togglePool = (symbol: string) => {
    const next = poolSet.has(symbol)
      ? poolSymbols.filter(item => item !== symbol)
      : [...poolSymbols, symbol]
    savePool.mutate(next)
  }

  const rows = useMemo(() => {
    const keyword = search.trim().toUpperCase()
    const filtered = (scan.data?.rows ?? []).filter(row =>
      !keyword || row.symbol.toUpperCase().includes(keyword) || (row.name ?? '').toUpperCase().includes(keyword),
    )
    const value = (row: CapitalEntryRow) => {
      const raw = row[sort.key]
      return raw == null ? -Infinity : Number(raw)
    }
    const statusRank = (row: CapitalEntryRow) =>
      row.status ? STATUS_ORDER.indexOf(row.status) : STATUS_ORDER.length
    return [...filtered].sort((a, b) => {
      if (grouped) {
        const byStatus = statusRank(a) - statusRank(b)
        if (byStatus !== 0) return byStatus
      }
      return sort.desc ? value(b) - value(a) : value(a) - value(b)
    })
  }, [scan.data?.rows, search, sort, grouped])

  const changeSort = (key: typeof sort.key) => {
    setSort(prev => prev.key === key ? { key, desc: !prev.desc } : { key, desc: true })
  }

  const counts = scan.data?.counts ?? {}
  const total = scan.data?.total ?? 0

  return (
    <div className="flex h-full min-h-0 flex-col bg-base">
      <PageHeader
        title="资金起量监控"
        subtitle="60 日高点附近温和放量 · 识别疑似资金入场"
        className="shrink-0 max-md:pl-16"
        right={
          <div className="flex shrink-0 items-center gap-2">
            <span
              className={cn(
                'hidden items-center gap-1.5 rounded-full border px-2 py-0.5 text-[11px] sm:inline-flex',
                isTrading ? 'border-accent/30 bg-accent/10 text-accent' : 'border-border text-muted',
              )}
              title={isTrading ? '交易时段每 60 秒自动刷新' : '非交易时段不自动轮询'}
            >
              <span className={cn('h-1.5 w-1.5 rounded-full', isTrading ? 'animate-pulse bg-accent' : 'bg-muted')} aria-hidden="true" />
              {isTrading ? '交易时段 · 自动刷新' : '非交易时段'}
            </span>
            <button
              type="button"
              onClick={() => scan.refetch()}
              disabled={scan.isFetching}
              aria-busy={scan.isFetching}
              className="inline-flex min-h-8 items-center gap-1.5 whitespace-nowrap rounded-btn border border-border px-2.5 text-xs text-secondary transition-colors hover:bg-elevated hover:text-foreground disabled:cursor-not-allowed disabled:opacity-50"
            >
              <RefreshCw className={cn('size-3.5', scan.isFetching && 'animate-spin')} aria-hidden="true" />
              刷新
            </button>
          </div>
        }
      />

      <div className="shrink-0 border-b border-border px-5 py-3">
        <div className="flex flex-wrap items-center gap-2">
          <FilterChip active={status === 'all'} onClick={() => setStatus('all')} count={total}>全部</FilterChip>
          {STATUS_ORDER.map(key => (
            <FilterChip
              key={key}
              active={status === key}
              onClick={() => setStatus(key)}
              count={counts[key] ?? 0}
              tone={STATUS_META[key].dot}
            >
              {STATUS_META[key].label}
            </FilterChip>
          ))}
          <span className="mx-1 h-4 w-px bg-border" aria-hidden="true" />
          <FilterChip active={poolOnly} onClick={() => setPoolOnly(v => !v)} count={poolSymbols.length}>仅看监控池</FilterChip>
          <FilterChip active={grouped} onClick={() => setGrouped(v => !v)}>分组</FilterChip>
          <div className="ml-auto flex min-w-[180px] flex-1 items-center gap-1.5 rounded-btn border border-border bg-surface px-2 py-1 sm:max-w-[260px]">
            <Search className="h-3.5 w-3.5 shrink-0 text-muted" aria-hidden="true" />
            <input
              value={search}
              onChange={event => setSearch(event.target.value)}
              placeholder="搜索代码 / 名称"
              aria-label="搜索代码或名称"
              className="min-w-0 flex-1 bg-transparent text-xs text-foreground outline-none placeholder:text-muted"
            />
            {search && (
              <button type="button" onClick={() => setSearch('')} aria-label="清空搜索" className="text-muted hover:text-foreground">
                <X className="h-3 w-3" />
              </button>
            )}
          </div>
        </div>
        <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-muted">
          <span>数据截至 <span className="font-mono text-secondary">{scan.data?.as_of ?? '--'}</span></span>
          <span aria-hidden="true">·</span>
          <span>按日线收盘计算（前复权），不叠加盘中实时价</span>
          <button
            type="button"
            onClick={() => setShowCriteria(v => !v)}
            aria-expanded={showCriteria}
            className="inline-flex items-center gap-1 text-accent hover:underline"
          >
            <Info className="h-3 w-3" /> 口径说明
            {showCriteria ? <ChevronDown className="h-3 w-3" /> : <ChevronRight className="h-3 w-3" />}
          </button>
        </div>
      </div>

      {showCriteria && <div className="shrink-0"><CriteriaPanel /></div>}

      <div className="min-h-0 flex-1 overflow-auto">
        {scan.isLoading && (
          <div className="grid place-items-center py-20 text-sm text-muted">
            <Loader2 className="mb-2 h-5 w-5 animate-spin" />
            正在计算全市场资金起量信号…
          </div>
        )}
        {scan.isError && !scan.isLoading && (
          <ErrorState
            title="资金起量数据加载失败"
            hint={scan.error instanceof Error ? scan.error.message : '请检查后端服务与日线数据是否可用。'}
            retrying={scan.isFetching}
            onRetry={() => scan.refetch()}
          />
        )}
        {!scan.isLoading && !scan.isError && rows.length === 0 && (
          <EmptyState
            icon={TrendingUp}
            title="当前没有符合条件的标的"
            hint={poolOnly
              ? '监控池内暂无当前信号, 可在列表里点星标加入更多标的。'
              : '最新交易日没有命中「疑似起量 / 确认入场 / 否决」的标的, 可稍后刷新或切换状态筛选。'}
          />
        )}
        {!scan.isError && rows.length > 0 && (
          <table className="w-full min-w-[980px] border-collapse text-left text-xs">
            <thead className="sticky top-0 z-10 border-b border-border bg-surface text-[11px] text-muted">
              <tr>
                <th className="px-4 py-2 font-medium">代码 / 名称</th>
                <th className="px-3 py-2 text-right font-medium">现价</th>
                <th className="px-3 py-2 text-right font-medium">
                  <button type="button" onClick={() => changeSort('change_pct')} className="hover:text-foreground">涨跌幅</button>
                </th>
                <th className="px-3 py-2 text-right font-medium">
                  <button type="button" onClick={() => changeSort('dist_60d_high')} className="hover:text-foreground">距 60 日高</button>
                </th>
                <th className="px-3 py-2 text-right font-medium">
                  <button type="button" onClick={() => changeSort('vol_ratio')} className="hover:text-foreground">量比</button>
                </th>
                <th className="px-3 py-2 text-right font-medium">金额比</th>
                <th className="px-3 py-2 text-right font-medium">收盘位置</th>
                <th className="px-3 py-2 font-medium">MA20 / MA60</th>
                <th className="px-3 py-2 font-medium">状态</th>
                <th className="px-3 py-2 text-right font-medium">
                  <button type="button" onClick={() => changeSort('score')} className="hover:text-foreground">综合评分</button>
                </th>
                <th className="px-3 py-2 font-medium">5 日主力净流入</th>
                <th className="px-3 py-2 text-center font-medium">监控池</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row, index) => {
                const previous = index > 0 ? rows[index - 1].status : undefined
                const showGroup = grouped && row.status && row.status !== previous
                return (
                  <Fragment key={row.symbol}>
                    {showGroup && row.status && (
                      <tr className="border-b border-border bg-elevated/60">
                        <td colSpan={12} className="px-4 py-1.5">
                          <span className="inline-flex items-center gap-1.5 text-[11px] font-semibold text-secondary">
                            <span className={cn('h-1.5 w-1.5 rounded-full', STATUS_META[row.status].dot)} aria-hidden="true" />
                            {STATUS_META[row.status].label}
                            <span className="font-mono text-[10px] font-normal text-muted">{counts[row.status] ?? 0} 只</span>
                          </span>
                        </td>
                      </tr>
                    )}
                    <tr
                      tabIndex={0}
                      aria-label={`查看 ${row.name || row.symbol} 详情`}
                      onClick={() => setSelected({ symbol: row.symbol, name: row.name })}
                      onKeyDown={event => {
                        if (event.key === 'Enter' || event.key === ' ') {
                          event.preventDefault()
                          setSelected({ symbol: row.symbol, name: row.name })
                        }
                      }}
                      className="cursor-pointer border-b border-border/60 transition-colors hover:bg-elevated/60 focus-visible:bg-elevated/60 focus-visible:outline focus-visible:outline-1 focus-visible:-outline-offset-1 focus-visible:outline-accent"
                    >
                  <td className="max-w-[190px] px-4 py-2">
                    <div className="truncate font-medium text-foreground">{row.name || '--'}</div>
                    <div className="font-mono text-[10px] text-muted">{row.symbol}</div>
                  </td>
                  <td className="px-3 py-2 text-right font-mono tabular-nums text-foreground">{fmtPrice(row.close)}</td>
                  <td className={cn('px-3 py-2 text-right font-mono tabular-nums', pctClass(row.change_pct))}>{fmtPct(row.change_pct)}</td>
                  <td className="px-3 py-2 text-right font-mono tabular-nums text-secondary">{fmtPercent(row.dist_60d_high)}</td>
                  <td className="px-3 py-2 text-right font-mono tabular-nums text-foreground">{fmtRatio(row.vol_ratio)}</td>
                  <td className="px-3 py-2 text-right font-mono tabular-nums text-secondary">{fmtRatio(row.amount_ratio)}</td>
                  <td className="px-3 py-2 text-right font-mono tabular-nums text-secondary">{fmtPercent(row.close_position, 0)}</td>
                  <td className="px-3 py-2">
                    <div className="flex items-center gap-1">
                      <MaBadge label="MA20" above={row.above_ma20} />
                      <MaBadge label="MA60" above={row.above_ma60} />
                    </div>
                  </td>
                  <td className="px-3 py-2">
                    <div className="flex flex-col items-start gap-1">
                      <StatusBadge status={row.status} label={row.status_label} />
                      {row.flags.length > 0 && (
                        <span
                          className="inline-flex max-w-[190px] items-center gap-1 truncate text-[10px] text-danger/90"
                          title={row.flags.join('；')}
                        >
                          <AlertTriangle className="h-3 w-3 shrink-0" />
                          <span className="truncate">{row.flags.join('；')}</span>
                        </span>
                      )}
                    </div>
                  </td>
                  <td className="px-3 py-2 text-right"><ScoreBar score={row.score} /></td>
                  <td className="px-3 py-2 text-right font-mono text-[11px] text-muted" title="v2 预留：东财 fund_flow 二次确认尚未接入">
                    {row.main_net_inflow_5d == null ? '--' : fmtRatio(row.main_net_inflow_5d)}
                  </td>
                  <td className="px-3 py-2 text-center">
                    <button
                      type="button"
                      aria-label={poolSet.has(row.symbol) ? `移出监控池 ${row.symbol}` : `加入监控池 ${row.symbol}`}
                      aria-pressed={poolSet.has(row.symbol)}
                      disabled={savePool.isPending}
                      onClick={event => { event.stopPropagation(); togglePool(row.symbol) }}
                      className={cn(
                        'rounded-btn p-1 transition-colors disabled:opacity-50',
                        poolSet.has(row.symbol)
                          ? 'text-warning hover:bg-warning/10'
                          : 'text-muted hover:bg-elevated hover:text-foreground',
                      )}
                    >
                      <Star className={cn('h-3.5 w-3.5', poolSet.has(row.symbol) && 'fill-current')} />
                    </button>
                  </td>
                </tr>
                  </Fragment>
                )
              })}
            </tbody>
          </table>
        )}
      </div>

      {selected && (
        <DetailDrawer symbol={selected.symbol} name={selected.name} onClose={() => setSelected(null)} />
      )}
    </div>
  )
}
