import { useState, useEffect, useId, useRef } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Loader2, Trash2, Download, Calendar, SlidersHorizontal, Activity, RefreshCw, Database } from 'lucide-react'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { cnToday } from '@/lib/kline'
import { MissingCapChip } from '@/lib/capability-labels'
import { MinuteGapPanel } from '@/components/data/MinuteGapPanel'

const DATE_INPUT_CLASS = 'mt-1.5 min-h-11 w-full min-w-0 rounded-btn border border-border bg-base px-3 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 disabled:opacity-50'

// hasCap: 分钟K能力当前是否可用 (路由矩阵判定, 生效源含插件/自定义源)
export function MinuteSyncConfig({ hasCap, onJobStart, onClose }: { hasCap: boolean; onJobStart?: (jobId: string) => void; onClose?: () => void }) {
  const [tab, setTab] = useState<'sync' | 'health'>('sync')
  const tabId = useId()
  const syncTabRef = useRef<HTMLButtonElement>(null)
  const healthTabRef = useRef<HTMLButtonElement>(null)
  const qc = useQueryClient()
  const prefs = useQuery({
    queryKey: QK.preferences,
    queryFn: api.preferences,
  })
  const dataStatus = useQuery({
    queryKey: QK.dataStatus,
    queryFn: () => api.dataStatus(),
    enabled: typeof api.dataStatus === 'function',
  })
  const migrate = useMutation({
    mutationFn: () => api.migrateMinuteToRaw(),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: QK.dataStatus })
      qc.invalidateQueries({ queryKey: QK.minuteGaps })
    },
  })
  const [gapAsset, setGapAsset] = useState<'stock' | 'etf'>('stock')
  const etfStats = dataStatus.data?.etf_minute
  const minuteStats = dataStatus.data?.minute ?? etfStats
  const hasMinuteData = (minuteStats?.trading_days ?? 0) > 0
  const rawBasis = minuteStats?.raw_basis
  const update = useMutation({
    mutationFn: ({ enabled, days, segmentDays }: { enabled: boolean; days: number; segmentDays?: number }) =>
      api.updateMinuteSync(enabled, days, segmentDays),
    onSuccess: () => qc.invalidateQueries({ queryKey: QK.preferences }),
  })

  const hasMinuteCap = hasCap
  const enabled = prefs.data?.minute_sync_enabled ?? false
  const days = prefs.data?.minute_sync_days ?? 5
  const segmentDays = prefs.data?.minute_sync_segment_days ?? 20
  const [localDays, setLocalDays] = useState(days)
  const [localSegment, setLocalSegment] = useState(segmentDays)

  useEffect(() => { setLocalDays(days) }, [days])
  useEffect(() => { setLocalSegment(segmentDays) }, [segmentDays])

  useEffect(() => { setLocalDays(days) }, [days])
  useEffect(() => { setLocalSegment(segmentDays) }, [segmentDays])

  const handleToggle = () => {
    if (!hasMinuteCap) return
    update.mutate({ enabled: !enabled, days: localDays })
  }

  const setDays = (v: number) => {
    const clamped = Math.max(1, Math.min(30, v))
    setLocalDays(clamped)
    update.mutate({ enabled, days: clamped })
  }

  // 段大小: 交易日/段, 步进 ±5, 范围 [5, 30]。越小越省内存但越慢。
  const setSegment = (v: number) => {
    const clamped = Math.max(5, Math.min(30, v))
    setLocalSegment(clamped)
    update.mutate({ enabled, days: localDays, segmentDays: clamped })
  }

  // 清空分钟K数据 (二次确认)
  const [confirmClear, setConfirmClear] = useState(false)
  const [clearAsset, setClearAsset] = useState<'stock' | 'etf'>('stock')
  const clearMutation = useMutation({
    mutationFn: () => api.clearMinute(clearAsset),
    onSuccess: () => {
      setConfirmClear(false)
      qc.invalidateQueries({ queryKey: QK.dataStatus })
    },
  })

  const followMinuteJob = ({ job_id }: { job_id: string }) => {
    qc.invalidateQueries({ queryKey: QK.pipelineJobs })
    if (job_id) onJobStart?.(job_id)
  }

  // 手动获取 (两个独立按钮, 各自指定天数, 不影响自动同步偏好)
  const [fetchingMode, setFetchingMode] = useState<'' | '40d' | '1y'>('')
  const handleFetch = (mode: '40d' | '1y') => {
    if (!hasMinuteCap) return
    // 单次获取 = 按「分段大小」拉一段 (向前扩展); 1年 = 拉365天按分段切多段
    const fetchDays = mode === '40d' ? localSegment : 365
    setFetchingMode(mode)
    api.syncMinute(fetchDays, true).then((res) => {
      qc.invalidateQueries({ queryKey: QK.dataStatus })
      followMinuteJob(res)
    }).finally(() => setFetchingMode(''))
  }

  const [reloadDate, setReloadDate] = useState('')
  const [reloadCodes, setReloadCodes] = useState('')
  const reloadDateRef = useRef<HTMLInputElement>(null)
  const reload = useMutation({
    mutationFn: ({ date, symbols }: { date: string; symbols: string[] }) => api.reloadMinuteDay(date, symbols),
    onSuccess: followMinuteJob,
  })
  const [rangeStart, setRangeStart] = useState('')
  const [rangeEnd, setRangeEnd] = useState('')
  const rangeFetch = useMutation({
    mutationFn: ({ start, end }: { start: string; end: string }) => api.syncMinuteRange(start, end),
    onSuccess: followMinuteJob,
  })
  const startingJob = fetchingMode !== '' || reload.isPending || rangeFetch.isPending
  const today = cnToday()
  const rangeError = rangeStart > today || rangeEnd > today ? '日期最晚为今天。'
    : rangeStart && rangeEnd && rangeStart > rangeEnd ? '结束日期须在开始日期当天或之后。' : ''
  const canFetchRange = hasMinuteCap && !!rangeStart && !!rangeEnd && !rangeError && !startingJob
  const reloadSymbols = [...new Set(reloadCodes.toUpperCase().split(/[,，、\s]+/).filter(Boolean))]
  const canReload = hasMinuteCap && reloadSymbols.length > 0 && reloadDate !== '' && reloadDate <= today && !startingJob
  const selectReloadTarget = ({ symbol, date }: { symbol: string; date: string }) => {
    setReloadCodes(symbol)
    setReloadDate(date)
    reload.reset()
    setTab('sync')
    requestAnimationFrame(() => reloadDateRef.current?.focus())
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div
        role="tablist"
        aria-label="分钟数据管理"
        className="flex shrink-0 gap-5 border-b border-border px-4 sm:px-5"
        onKeyDown={e => {
          if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) return
          e.preventDefault()
          const next = e.key === 'Home' ? 'sync' : e.key === 'End' ? 'health' : tab === 'sync' ? 'health' : 'sync'
          setTab(next)
          ;(next === 'sync' ? syncTabRef : healthTabRef).current?.focus()
        }}
      >
        {([
          { key: 'sync', label: '同步与获取', icon: SlidersHorizontal, ref: syncTabRef },
          { key: 'health', label: '数据体检', icon: Activity, ref: healthTabRef },
        ] as const).map(({ key, label, icon: Icon, ref }) => (
          <button
            key={key}
            ref={ref}
            role="tab"
            id={`${tabId}-${key}-tab`}
            aria-controls={`${tabId}-${key}-panel`}
            aria-selected={tab === key}
            tabIndex={tab === key ? 0 : -1}
            onClick={() => setTab(key)}
            className={`inline-flex items-center gap-1.5 border-b-2 py-3 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/60 ${tab === key ? 'border-accent text-accent' : 'border-transparent text-muted hover:text-foreground'}`}
          >
            <Icon className="h-3.5 w-3.5" />{label}
          </button>
        ))}
      </div>
      <div
        role="tabpanel"
        id={`${tabId}-sync-panel`}
        aria-labelledby={`${tabId}-sync-tab`}
        hidden={tab !== 'sync'}
        tabIndex={0}
        className="min-h-0 flex-1 space-y-5 overflow-y-auto overscroll-contain p-4 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/60 sm:p-5"
      >
      {([['股票', dataStatus.data?.minute], ['ETF', etfStats]] as const).map(([asset, stats]) => stats && (
        <div key={asset} className="space-y-1 text-xs leading-relaxed text-secondary">
          <p>{asset} 分钟 K 覆盖 <span className="font-mono">{stats.earliest_date} 至 {stats.latest_date}</span>，有数据 {stats.trading_days} 日</p>
          <p>完整 {stats.full_days ?? 0} 日 · 部分 {stats.partial_days ?? 0} 日 · 待核实 {stats.unknown_days ?? stats.trading_days} 日</p>
          {stats.earliest_full && <p>完整日首尾 {stats.earliest_full} 和 {stats.latest_full}，中间可能有缺口。</p>}
          {!!stats.checked_days && <p>已检查 {stats.checked_days} 日，合计 {stats.rows.toLocaleString()} 行，涉及 {stats.symbols_covered} 只。</p>}
          <p className="text-muted">按同日有成交的日 K 标的核对上午、下午各 120 个分钟。缺少对照或尚未检查的日期不能认定完整。</p>
        </div>
      ))}
      {/* 区块 A: 自动同步 (盘后定时拉取的偏好设置) */}
      <div className="space-y-4 rounded-card border border-border bg-base/30 p-3 sm:p-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2.5">
          <button
            role="switch"
            aria-label="自动同步"
            aria-checked={enabled}
            onClick={handleToggle}
            disabled={!hasMinuteCap}
            className={`relative inline-flex h-5 w-9 items-center rounded-full transition-colors duration-200 shrink-0 ${
              enabled ? 'bg-accent shadow-[0_0_6px_rgba(61,214,140,0.3)]' : 'bg-elevated'
            } ${!hasMinuteCap ? 'opacity-40 cursor-not-allowed' : 'cursor-pointer'}`}
          >
            <span
              className={`inline-block h-3.5 w-3.5 rounded-full bg-white shadow-sm transition-transform duration-200 ${
                enabled ? 'translate-x-[18px]' : 'translate-x-0.5'
              }`}
            />
          </button>
          <span className="text-xs text-foreground font-medium">
            自动同步{enabled ? '已开启' : '已关闭'}
          </span>
        </div>
        <div className="flex items-center gap-2">
          <div className="flex items-center">
            <button
              onClick={() => setDays(localDays - 1)}
              aria-label="减少自动同步天数"
              disabled={!hasMinuteCap || !enabled || localDays <= 1}
              className="h-6 w-6 flex items-center justify-center rounded-l-btn bg-elevated border border-border text-secondary hover:bg-border/50 disabled:opacity-30 transition-colors text-xs"
            >−</button>
            <div className={`h-6 w-8 flex items-center justify-center border-y border-border text-[11px] font-mono tabular-nums ${enabled ? 'text-foreground bg-base' : 'text-muted bg-elevated/50'}`}>
              {localDays}
            </div>
            <button
              onClick={() => setDays(localDays + 1)}
              aria-label="增加自动同步天数"
              disabled={!hasMinuteCap || !enabled || localDays >= 30}
              className="h-6 w-6 flex items-center justify-center rounded-r-btn bg-elevated border border-border text-secondary hover:bg-border/50 disabled:opacity-30 transition-colors text-xs"
            >+</button>
          </div>
          <span className="text-[10px] text-muted">天</span>
          {!hasMinuteCap && (
            <MissingCapChip capKey="kline.minute.batch" />
          )}
        </div>
      </div>

      {/* 分段大小: 控制单次 SDK 请求覆盖的交易日数。每段拉完即落盘,避免全量攒内存 OOM。
          「往前获取」与「获取 1 年」共用此设置 (两者都经过 sync_and_persist_minute)。 */}
      <div className="flex flex-wrap items-center justify-between gap-3 border-t border-border/60 pt-4">
        <div className="flex items-center gap-1.5">
          <span className="text-xs text-foreground font-medium">分段大小</span>
          <span className="text-[10px] text-muted px-1 py-px rounded bg-warning/8 text-warning/80">内存优化</span>
        </div>
        <div className="flex items-center gap-2">
          <div className="flex items-center">
            <button
              onClick={() => setSegment(localSegment - 5)}
              aria-label="减小分段大小"
              disabled={!hasMinuteCap || localSegment <= 5}
              className="h-6 w-6 flex items-center justify-center rounded-l-btn bg-elevated border border-border text-secondary hover:bg-border/50 disabled:opacity-30 transition-colors text-xs"
            >−</button>
            <div className="h-6 w-8 flex items-center justify-center border-y border-border text-[11px] font-mono tabular-nums bg-base text-foreground">
              {localSegment}
            </div>
            <button
              onClick={() => setSegment(localSegment + 5)}
              aria-label="增大分段大小"
              disabled={!hasMinuteCap || localSegment >= 30}
              className="h-6 w-6 flex items-center justify-center rounded-r-btn bg-elevated border border-border text-secondary hover:bg-border/50 disabled:opacity-30 transition-colors text-xs"
            >+</button>
          </div>
          <span className="text-[10px] text-muted">交易日/段</span>
        </div>
      </div>
      <div className="text-[11px] text-muted leading-relaxed">
        每段拉完即写盘，避免内存堆积。分段越小越省内存，获取耗时越长；默认 20 个交易日。设置自动保存。
      </div>
      </div>

      {/* 区块 A2: 价格基准迁移 (旧版前复权 → 不复权原始价 + 读取时复权投影) */}
      {hasMinuteData && rawBasis !== undefined && (
        <div className="space-y-2.5 rounded-card border border-border bg-base/30 p-3 sm:p-4">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-2">
              <Database className="h-3.5 w-3.5 text-secondary" aria-hidden="true" />
              <span className="text-xs font-medium text-foreground">存储价格基准</span>
              <span className={`rounded px-1.5 py-0.5 text-[10px] font-medium ${rawBasis ? 'bg-accent/10 text-accent' : 'bg-warning/10 text-warning'}`}>
                {rawBasis ? '原始价基准' : '旧版前复权'}
              </span>
            </div>
            {!rawBasis && (
              <button
                type="button"
                onClick={() => migrate.mutate()}
                disabled={migrate.isPending || startingJob}
                className="inline-flex min-h-8 items-center gap-1.5 rounded-btn border border-accent/40 bg-accent/10 px-3 text-xs font-medium text-foreground transition-colors hover:bg-accent/20 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 disabled:opacity-40"
              >
                {migrate.isPending ? <Loader2 aria-hidden="true" className="h-3.5 w-3.5 animate-spin text-accent" /> : <RefreshCw aria-hidden="true" className="h-3.5 w-3.5 text-accent" />}
                {migrate.isPending ? '迁移中…' : '迁为原始价'}
              </button>
            )}
          </div>
          <p className="text-[11px] leading-relaxed text-muted">
            {rawBasis
              ? '本地分钟 K 已存不复权原始价，读取图表与回测时按复权因子自动实时投影，分红除权无需重拉。'
              : '当前分钟 K 为旧版前复权存储；迁为原始价后读取时自动按需复权，并可直接兼容不复权历史分钟补录。建议在收盘并补齐日 K 与缺口后执行。'}
          </p>
          {migrate.isError && (
            <p role="alert" className="rounded-btn border border-danger/30 bg-danger/5 px-3 py-2 text-xs text-foreground">
              {migrate.error instanceof Error ? migrate.error.message : '迁移失败，请稍后重试。'}
            </p>
          )}
          {migrate.isSuccess && migrate.data && (
            <p role="status" className={`rounded-btn border px-3 py-2 text-xs leading-relaxed ${migrate.data.marked ? 'border-accent/30 bg-accent/5 text-foreground' : 'border-warning/30 bg-warning/5 text-foreground'}`}>
              {migrate.data.marked
                ? `已完成迁移：处理 ${migrate.data.partitions} 个分区，换算 ${migrate.data.converted_symbols} 条标的·日记录，后续将按原始价存储并自动复权。`
                : `已处理 ${migrate.data.partitions} 个分区（换算 ${migrate.data.converted_symbols} 条），暂未打上原始基准标记：`
                  + [
                    migrate.data.skipped_no_daily > 0 ? `${migrate.data.skipped_no_daily} 个分区缺日K收盘锚点` : '',
                    migrate.data.skipped_incomplete > 0
                      ? `${migrate.data.skipped_incomplete} 个分区存在未收盘或残缺分钟${migrate.data.incomplete_dates?.length ? `（如 ${migrate.data.incomplete_dates.slice(0, 3).join('、')}）` : ''}`
                      : '',
                    migrate.data.failed > 0 ? `${migrate.data.failed} 个分区读写失败` : '',
                  ].filter(Boolean).join('，')
                  + '。补齐后再次点击即可幂等收敛。'}
            </p>
          )}
        </div>
      )}

      <form aria-labelledby={`${tabId}-reload-title`} className="space-y-3 border-y border-border/60 py-4"
        onSubmit={event => {
          event.preventDefault()
          if (canReload) reload.mutate({ date: reloadDate, symbols: reloadSymbols })
        }}>
        <div className="space-y-1">
          <h3 id={`${tabId}-reload-title`} className="text-sm font-medium text-foreground">按日重拉</h3>
          <p className="text-xs leading-relaxed text-secondary">用当前分钟源补齐和更新指定交易日。源未返回的分钟保留本地记录。</p>
        </div>
        <div className="grid gap-3 sm:grid-cols-[minmax(0,1fr)_minmax(0,10rem)_auto] sm:items-end">
          <label className="block min-w-0 text-xs text-secondary">
            股票或 ETF 代码
            <input type="text" required value={reloadCodes} disabled={!hasMinuteCap || reload.isPending}
              placeholder="如 600000.SH, 510300.SH" autoComplete="off" spellCheck={false}
              aria-describedby={`${tabId}-reload-codes-help`}
              onChange={event => { setReloadCodes(event.target.value); reload.reset() }}
              className="mt-1.5 min-h-11 w-full min-w-0 rounded-btn border border-border bg-base px-3 font-mono text-sm text-foreground placeholder:text-secondary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 disabled:opacity-50" />
          </label>
          <label className="block min-w-0 text-xs text-secondary">
            交易日
            <input ref={reloadDateRef} type="date" required max={today} value={reloadDate}
              disabled={!hasMinuteCap || reload.isPending}
              onChange={event => { setReloadDate(event.target.value); reload.reset() }}
              className={DATE_INPUT_CLASS} />
          </label>
          <button type="submit" disabled={!canReload}
            className="inline-flex min-h-11 items-center justify-center gap-2 rounded-btn border border-accent/30 bg-accent/5 px-4 text-xs font-medium text-foreground transition-colors hover:bg-accent/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 disabled:opacity-40">
            {reload.isPending ? <Loader2 aria-hidden="true" className="h-3.5 w-3.5 animate-spin text-accent" /> : <RefreshCw aria-hidden="true" className="h-3.5 w-3.5 text-accent" />}
            {reload.isPending ? '正在启动…' : '开始重拉'}
          </button>
        </div>
        <p id={`${tabId}-reload-codes-help`} className="text-xs text-secondary">多只标的用逗号或空格分隔。</p>
        {!hasMinuteCap && <p className="text-xs text-secondary">配置可用的分钟数据源后即可重拉。</p>}
        {reload.isError && <p role="alert" className="rounded-btn border border-danger/30 bg-danger/5 px-3 py-2 text-xs text-foreground">{reload.error instanceof Error ? reload.error.message : '启动重拉失败，请重试。'}</p>}
        {reload.isSuccess && <p role="status" className="text-xs text-secondary">任务已启动，可在数据页查看进度。</p>}
      </form>

      {/* 区块 B: 手动获取 (一次性操作, 独立于上方自动同步开关) */}
      <div className="space-y-3">
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
          <Download className="h-3 w-3 text-secondary" />
          <span className="text-[11px] text-secondary font-medium">手动获取</span>
          <span className="text-[10px] text-muted">不受自动同步开关影响</span>
        </div>
        <div className="grid grid-cols-2 gap-2">
        <button
          onClick={() => handleFetch('40d')}
          disabled={!hasMinuteCap || startingJob}
          className="inline-flex min-h-20 flex-col items-center justify-center gap-1 px-2 py-3 rounded-btn bg-accent/90 text-white text-xs font-medium hover:bg-accent disabled:opacity-40 transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 focus-visible:ring-offset-2 focus-visible:ring-offset-surface"
        >
          {fetchingMode === '40d' ? (
            <><Loader2 className="h-3.5 w-3.5 animate-spin" /><span>获取中…</span></>
          ) : (
            <><Download className="h-3.5 w-3.5" /><span>单次获取 {localSegment} 天</span></>
          )}
        </button>
        <button
          onClick={() => handleFetch('1y')}
          disabled={!hasMinuteCap || startingJob}
          className="inline-flex min-h-20 flex-col items-center justify-center gap-1 px-2 py-3 rounded-btn border border-accent/30 bg-accent/5 text-accent text-xs font-medium hover:bg-accent/10 disabled:opacity-40 transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
        >
          {fetchingMode === '1y' ? (
            <><Loader2 className="h-3.5 w-3.5 animate-spin" /><span>分段获取中…</span></>
          ) : (
            <><Calendar className="h-3.5 w-3.5" /><span>获取最近 1 年</span><span className="text-[9px] opacity-70">分段拉取</span></>
          )}
        </button>
        </div>
        <div className="text-[11px] text-muted leading-relaxed">
          A股标的 · {rawBasis ? '原始价存储（读取时自动复权）' : '旧版前复权价格'} · 从本地最早数据向前叠加 ·{' '}
          均按上方「分段大小」分段拉取、每段即落盘
        </div>
        <form aria-labelledby={`${tabId}-range-title`} className="space-y-3 border-t border-border/60 pt-4"
          onSubmit={event => {
            event.preventDefault()
            if (canFetchRange) rangeFetch.mutate({ start: rangeStart, end: rangeEnd })
          }}>
          <div className="space-y-1">
            <h3 id={`${tabId}-range-title`} className="text-sm font-medium text-foreground">按日期范围拉取</h3>
            <p className="text-xs leading-relaxed text-secondary">分段获取股票和自选中的 ETF，包含起止两天，可选同一天。</p>
          </div>
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_auto] sm:items-end">
            <label className="block min-w-0 text-xs text-secondary">
              开始日期
              <input type="date" name="start_date" required max={today} value={rangeStart}
                disabled={!hasMinuteCap || rangeFetch.isPending}
                onChange={event => { setRangeStart(event.target.value); rangeFetch.reset() }}
                className={DATE_INPUT_CLASS} />
            </label>
            <label className="block min-w-0 text-xs text-secondary">
              结束日期
              <input type="date" name="end_date" required min={rangeStart || undefined} max={today} value={rangeEnd}
                disabled={!hasMinuteCap || rangeFetch.isPending}
                aria-invalid={!!rangeError} aria-describedby={rangeError ? `${tabId}-range-error` : undefined}
                onChange={event => { setRangeEnd(event.target.value); rangeFetch.reset() }}
                className={DATE_INPUT_CLASS} />
            </label>
            <button type="submit" disabled={!canFetchRange}
              className="col-span-2 inline-flex min-h-11 items-center justify-center gap-2 rounded-btn border border-accent/30 bg-accent/5 px-4 text-xs font-medium text-foreground transition-colors hover:bg-accent/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 disabled:opacity-40 sm:col-span-1">
              {rangeFetch.isPending ? <Loader2 aria-hidden="true" className="h-3.5 w-3.5 animate-spin text-accent" /> : <Download aria-hidden="true" className="h-3.5 w-3.5 text-accent" />}
              {rangeFetch.isPending ? '正在启动…' : '拉取所选范围'}
            </button>
          </div>
          {rangeError && <p id={`${tabId}-range-error`} role="status" className="text-xs text-secondary">{rangeError}</p>}
          {rangeFetch.isError && <p role="alert" className="rounded-btn border border-danger/30 bg-danger/5 px-3 py-2 text-xs text-foreground">{rangeFetch.error instanceof Error ? rangeFetch.error.message : '启动拉取失败，请重试。'}</p>}
          {rangeFetch.isSuccess && <p role="status" className="text-xs text-secondary">任务已启动，可在数据页查看进度。</p>}
        </form>
      </div>
      </div>
      <div
        role="tabpanel"
        id={`${tabId}-health-panel`}
        aria-labelledby={`${tabId}-health-tab`}
        hidden={tab !== 'health'}
        tabIndex={0}
        className="min-h-0 flex-1 overflow-y-auto overscroll-contain p-4 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/60 sm:p-5"
      >
        <div className="mb-3 flex gap-2" role="group" aria-label="体检资产">
          {(['stock', 'etf'] as const).map(asset => (
            <button
              type="button" key={asset} aria-pressed={gapAsset === asset}
              onClick={() => setGapAsset(asset)}
              className="rounded-btn border border-border px-3 py-1.5 text-xs text-secondary aria-pressed:border-accent/60 aria-pressed:bg-accent/10 aria-pressed:text-accent"
            >
              {asset === 'stock' ? '股票体检' : 'ETF 体检'}
            </button>
          ))}
        </div>
        <MinuteGapPanel key={gapAsset} asset={gapAsset} hasCap={hasMinuteCap} onJobStart={onJobStart} onReload={selectReloadTarget} />
      </div>
      <div className="flex shrink-0 items-center justify-between gap-3 border-t border-border bg-base/20 px-4 py-3 sm:px-5">
      {/* 区块 C: 清空 (危险操作, 独立分隔) */}
      <button
        onClick={() => { setClearAsset('stock'); clearMutation.reset(); setConfirmClear(true) }}
        disabled={clearMutation.isPending}
        title="清空分钟K数据"
        className="inline-flex items-center justify-center gap-1.5 px-2.5 py-2 rounded-btn text-danger/80 text-[11px] font-medium hover:bg-danger/10 disabled:opacity-40 transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-danger/60"
      >
        <Trash2 className="h-3 w-3" />
        清空分钟K数据
      </button>
      {onClose && <button onClick={onClose} className="rounded-btn border border-border bg-elevated px-4 py-1.5 text-xs text-secondary hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60">关闭</button>}
      </div>

      {/* 清空确认弹窗 */}
      {confirmClear && (
        <div className="fixed inset-0 z-50 flex items-center justify-center">
          <div className="absolute inset-0 bg-black/60 backdrop-blur-sm" onClick={() => !clearMutation.isPending && setConfirmClear(false)} />
          <div className="relative rounded-card border border-border bg-surface shadow-2xl mx-4 px-6 py-5 max-w-sm w-full space-y-4">
            <div className="text-sm text-foreground text-center font-medium">确认清空分钟K数据？</div>
            <div className="flex justify-center gap-5 text-xs">
              {(['stock', 'etf'] as const).map(asset => (
                <label key={asset} className="flex items-center gap-1.5">
                  <input type="radio" name="clear-minute" checked={clearAsset === asset}
                    disabled={clearMutation.isPending} onChange={() => setClearAsset(asset)} />
                  {asset === 'stock' ? '股票' : 'ETF'}
                </label>
              ))}
            </div>
            <div className="text-xs text-muted text-center leading-relaxed">
              仅删除{clearAsset === 'stock' ? '股票' : 'ETF'}分钟 K，保留其他资产、日 K 和复权因子。删除后需要重新获取。
            </div>
            {clearMutation.error && <p role="alert" className="text-xs text-danger">{clearMutation.error.message}</p>}
            <div className="flex items-center justify-center gap-3">
              <button onClick={() => setConfirmClear(false)} disabled={clearMutation.isPending}
                className="px-4 py-1.5 rounded-btn bg-elevated text-secondary text-xs hover:bg-elevated/80 transition-colors duration-150">取消</button>
              <button onClick={() => clearMutation.mutate()} disabled={clearMutation.isPending}
                className="px-4 py-1.5 rounded-btn bg-danger/90 text-foreground text-xs font-medium hover:bg-danger disabled:opacity-40 transition-colors duration-150">
                {clearMutation.isPending ? <span className="inline-flex items-center gap-1.5"><Loader2 className="h-3 w-3 animate-spin" />清空中…</span> : '确认清空'}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
