import { useRef, useMemo, useEffect } from 'react'
import { motion } from 'framer-motion'
import { Loader2, CheckCircle2, XCircle } from 'lucide-react'
import { formatDuration, formatLogTime } from '@/lib/format'
import { Pill } from './StatCard'
import type { PipelineJob } from '@/lib/api'

export const STAGE_LABELS: Record<string, string> = {
  init: '初始化',
  integrity_check: '日K数据自检',
  resolve_universe: '解析标的池',
  sync_instruments: '同步个股维表',
  sync_daily: '同步日 K',
  sync_index: '同步指数',
  sync_etf: '同步 ETF',
  etf_live: '采集 ETF 五档',
  etf_history: '补齐 ETF 历史五档',
  etf_actions: '同步 ETF 分红与折算',
  sync_adj: '同步除权因子',
  compute_enriched: '计算技术指标',
  sync_minute: '同步分钟 K',
  extend_history: '扩展日K历史',
  extend_minute: '扩展分钟K历史',
  rebuild_enriched: '全量计算',
  refresh_views: '刷新视图',
  done: '完成',
}

function LogViewer({ log }: { log: PipelineJob['log'] }) {
  const containerRef = useRef<HTMLDivElement>(null)

  const displayLog = useMemo(() => {
    if (!log.length) return []
    return log.filter((line, i) => {
      const next = log[i + 1]
      if (
        next &&
        line.stage === next.stage &&
        /\d+\/\d+/.test(line.msg) &&
        /\d+\/\d+/.test(next.msg)
      ) {
        return false
      }
      return true
    })
  }, [log])

  useEffect(() => {
    const el = containerRef.current
    if (el) el.scrollTop = el.scrollHeight
  }, [displayLog])

  return (
    <div ref={containerRef} className="rounded-btn bg-base/60 border border-border max-h-48 overflow-y-auto px-3 py-2 font-mono text-[11px] space-y-0.5">
      {displayLog.map((line, i) => (
        <div key={`${line.ts}-${i}`} className="flex gap-2 text-secondary">
          <span className="text-muted shrink-0">{formatLogTime(line.ts)}</span>
          <span className="text-accent/70 shrink-0">[{STAGE_LABELS[line.stage] ?? line.stage}]</span>
          <span>{line.msg}</span>
        </div>
      ))}
      {displayLog.length === 0 && <div className="text-muted">等待启动…</div>}
    </div>
  )
}

export function ActiveJobCard({ job }: { job: PipelineJob }) {
  const statusMap = {
    running:   { icon: Loader2,     color: 'text-accent',   label: '运行中', spinning: true,  border: 'border-accent/40', bg: 'bg-accent/5' },
    pending:   { icon: Loader2,     color: 'text-muted',    label: '排队中', spinning: true,  border: 'border-border',    bg: 'bg-surface' },
    succeeded: { icon: CheckCircle2, color: 'text-bear',     label: '完成',   spinning: false, border: 'border-bear/30',   bg: 'bg-bear/5' },
    failed:    { icon: XCircle,     color: 'text-danger',   label: '失败',   spinning: false, border: 'border-danger/40', bg: 'bg-danger/5' },
  } as const
  const meta = statusMap[job.status]
  const Icon = meta.icon
  const isDone = job.status === 'succeeded' || job.status === 'failed'
  const stageLabel = isDone ? meta.label : (STAGE_LABELS[job.stage] ?? job.stage)

  return (
    <div className={`rounded-card border ${meta.border} ${meta.bg} p-5`}>
      <div className="flex items-center justify-between mb-3">
        <div className="flex items-center gap-2.5">
          <Icon className={`h-5 w-5 ${meta.color} ${meta.spinning ? 'animate-spin' : ''}`} />
          <div>
            <div className="text-sm font-medium text-foreground">
              {meta.label}{!isDone && ` · ${stageLabel}`}
            </div>
            <div className="text-xs text-secondary font-mono mt-0.5">
              {job.id} · {job.duration_s != null ? formatDuration(job.duration_s) : '进行中'}
            </div>
          </div>
        </div>
        {!isDone && (
          <div className="font-mono text-2xl font-bold tracking-tight">
            {job.progress}<span className="text-[16px] leading-6 text-muted">%</span>
          </div>
        )}
      </div>

      {!isDone && (
        <div className="mb-2">
          <div className="h-1.5 rounded-full bg-elevated overflow-hidden">
            <motion.div
              className="h-full bg-accent"
              animate={{ width: `${job.progress}%` }}
              transition={{ duration: 0.4, ease: [0.16, 1, 0.3, 1] }}
            />
          </div>
          {job.stage_pct > 0 && (
            <div className="flex items-center justify-between mt-1">
              <span className="text-[10px] text-muted">当前阶段</span>
              <span className="text-[10px] font-mono text-secondary">{job.stage_pct}%</span>
            </div>
          )}
        </div>
      )}

      <LogViewer log={job.log} />

      {job.status === 'succeeded' && job.result && (() => {
        const skipped = new Set(job.result.skipped_stages ?? [])
        const cell = (stage: string | null, v: string) =>
          stage && skipped.has(stage) ? '跳过' : v
        // 按结果里实际存在的字段渲染: 独立除权因子同步没有日K/分钟K字段, 不显示 "0 天"
        const pills: { label: string; value: string }[] = []
        if (job.result.etf_sync) {
          const r = job.result.etf_sync
          pills.push(r.task === 'actions' ? { label: '分红与折算', value: `${r.events} 条` } : { label: '新增快照', value: `${r.added} 条` })
          if (r.missing_slots) pills.push({ label: '未覆盖', value: `${r.missing_slots} 个分钟时点` })
          if (r.warnings.length) pills.push({ label: '注意', value: r.warnings[0] })
        }
        if (job.result.universe_size != null) pills.push({ label: '标的池', value: String(job.result.universe_size) })
        if (job.result.daily_days != null) pills.push({ label: job.result.asset_type === 'etf' ? 'ETF 日 K' : '日 K', value: `${job.result.daily_days} 天` })
        if (job.result.asset_type === 'etf' && job.result.earliest_after) {
          if (job.result.requested_start) pills.push({ label: '请求起点', value: job.result.requested_start })
          pills.push({ label: job.result.history_unchanged ? '最早日期未提前' : '最早日期', value: job.result.earliest_after })
          if (job.result.symbols_missing) pills.push({ label: '未返回', value: `${job.result.symbols_missing} 只` })
          if (job.result.symbols_covered != null) pills.push({ label: '本次返回', value: `${job.result.symbols_covered} 只` })
        }
        if (job.result.etf_daily_rows != null && !skipped.has('sync_etf')) {
          pills.push({ label: 'ETF 日 K', value: `${job.result.etf_daily_rows} 行` })
        }
        if (job.result.adj_factor_symbols != null) pills.push({ label: '除权因子', value: cell('sync_adj', `${job.result.adj_factor_symbols} 只`) })
        if (job.result.enriched_days != null) pills.push({ label: 'enriched', value: cell(null, `${job.result.enriched_days} 行`) })
        if (job.result.remaining_gaps != null) pills.push({ label: '剩余缺口', value: `${job.result.remaining_gaps} 条` })
        for (const [asset, coverage] of [['指数', job.result.index_custom_coverage], ['ETF', job.result.etf_custom_coverage]] as const) {
          if (coverage?.missing_symbol_days) {
            pills.push({ label: `${asset}日 K 待核实`, value: `${coverage.missing_symbol_days} 条，最早 ${coverage.earliest_gap}` })
          }
          if (coverage?.missing) pills.push({ label: `${asset} 自定义源返回`, value: `${coverage.received}/${coverage.requested} 只` })
        }
        if (job.result.minute_added != null) {
          pills.push({ label: '新增分钟', value: `${job.result.minute_added} 根` })
        } else if (job.result.minute_rows != null) {
          pills.push({ label: job.result.requested_gaps != null ? '新增分钟K' : '分钟K', value: cell('sync_minute', `${job.result.minute_rows} 行`) })
        }
        if (job.result.minute_updated != null) pills.push({ label: '更新分钟', value: `${job.result.minute_updated} 根` })
        if (job.result.minute_rejected) pills.push({ label: '无效或超出范围', value: `${job.result.minute_rejected} 条` })
        if (job.result.minute_skipped != null) pills.push({ label: '跳过重复或未变', value: `${job.result.minute_skipped} 根` })
        if (job.result.coverage_status) {
          pills.push({ label: '返回标的', value: `${job.result.symbols_covered}/${job.result.minute_requested ?? job.result.universe_size} 只` })
          pills.push({ label: '覆盖', value: job.result.coverage_status === 'full' ? '已核实' : '不完整或待核实' })
        }
        if (job.result.minute_received != null) pills.push({ label: '上游有效分钟', value: `${job.result.minute_received} 根` })
        if (job.result.minute_missing != null) pills.push({ label: '预计仍缺', value: `${job.result.minute_missing} 根` })
        if (pills.length === 0) return null
        return (
          <div className="mt-3 grid grid-cols-2 md:grid-cols-5 gap-3 text-xs">
            {pills.map(p => <Pill key={p.label} {...p} />)}
          </div>
        )
      })()}
      {job.status === 'failed' && job.error && (
        <div className="mt-3 rounded-btn border border-danger/40 bg-danger/5 px-3 py-2 text-xs text-danger">
          {job.error}
          {job.error.includes('超时自动取消') && (
            <div className="mt-1 text-[10px] text-muted">
              判定依据是「无进度」而非总时长, 任务只要仍在推进就不会被中断;
              若网络环境较慢可在 设置 → 网络设置 中调大停滞阈值。
            </div>
          )}
        </div>
      )}
    </div>
  )
}
