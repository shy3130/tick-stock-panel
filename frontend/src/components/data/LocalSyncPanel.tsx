/**
 * 本地接口数据同步 (:3021 数据链) · 数据页卡片面板。
 *
 * 三段链: 下载 (tdx_down, 无客户端直连 7727) → 入库 (local_datasource/sync.py) → 平台同步;
 * 各段独立按钮可单独触发。本地接口同步区块: 四个数据集勾选 + 进度 + 行数统计。
 * 定时在软件内调度器执行 (存平台配置, 不注册 OS 计划任务); 全程零窗口, 不拉起 TdxW 客户端。
 */
import { useEffect, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Loader2, Database, Download, RefreshCw, CheckCircle2, AlertTriangle } from 'lucide-react'
import { api, type PipelineJob } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { ScheduleEditor } from '@/components/data/ScheduleEditor'
import { toast } from '@/components/Toast'

type DatasetKey = 'daily' | 'minute5' | 'adj_factor' | 'financial'

const DATASETS: { key: DatasetKey; label: string }[] = [
  { key: 'daily', label: '日K (前复权)' },
  { key: 'minute5', label: '5分钟线' },
  { key: 'adj_factor', label: '除权因子' },
  { key: 'financial', label: '财务 (财报+股本)' },
]

type Props = {
  isRunning: boolean
  job: PipelineJob | null | undefined
  onStart: (jobId: string) => void
}

export function LocalSyncPanel({ isRunning, job, onStart }: Props) {
  const qc = useQueryClient()
  const [selected, setSelected] = useState<Set<DatasetKey>>(
    new Set(DATASETS.map(d => d.key)),
  )
  const [rebuildPrompt, setRebuildPrompt] = useState(false)
  const prevStatus = useRef<string | null>(null)

  const status = useQuery({
    queryKey: QK.localSyncStatus,
    queryFn: () => api.localSyncStatus(),
    refetchInterval: isRunning ? 5_000 : 30_000,
  })
  const sched = useQuery({
    queryKey: ['local-download-schedule'] as const,
    queryFn: () => api.localDownloadSchedule(),
  })
  const [schedDraft, setSchedDraft] = useState({ enabled: false, hour: 15, minute: 45 })
  useEffect(() => {
    if (sched.data) setSchedDraft(sched.data)
  }, [sched.data])
  const saveSched = useMutation({
    mutationFn: (v: { enabled: boolean; hour: number; minute: number }) =>
      api.updateLocalDownloadSchedule(v.enabled, v.hour, v.minute),
    onSuccess: (r) => {
      toast(r.scheduled
        ? `本地数据链定时已启用 (工作日 ${String(r.hour).padStart(2, '0')}:${String(r.minute).padStart(2, '0')})`
        : '本地数据链定时已关闭', 'success')
      qc.invalidateQueries({ queryKey: ['local-download-schedule'] as const })
    },
    onError: () => toast('定时保存失败', 'error'),
  })

  // 任务结束后弹出 enriched 重建提示 (现有 enrich 流程, 只触发不重写)
  useEffect(() => {
    const st = job?.status ?? null
    if (prevStatus.current === 'running' && st === 'succeeded') {
      setRebuildPrompt(true)
      qc.invalidateQueries({ queryKey: QK.localSyncStatus })
    }
    prevStatus.current = st
  }, [job?.status, qc])

  const startImport = useMutation({
    mutationFn: () => api.localSyncRun([...selected]),
    onSuccess: ({ job_id }) => {
      onStart(job_id)
      qc.invalidateQueries({ queryKey: QK.pipelineJobs })
    },
    onError: e => toast(`启动失败:${String((e as Error).message)}`, 'error'),
  })
  const startChain = useMutation({
    mutationFn: (stages?: string[]) => api.localChainRun(stages),
    onSuccess: ({ job_id }) => {
      onStart(job_id)
      qc.invalidateQueries({ queryKey: QK.pipelineJobs })
    },
    onError: e => toast(`启动失败:${String((e as Error).message)}`, 'error'),
  })
  const rebuild = useMutation({
    mutationFn: () => api.rebuildEnriched(),
    onSuccess: ({ job_id }) => {
      setRebuildPrompt(false)
      toast('enriched 重建已启动', 'success')
      onStart(job_id)
      qc.invalidateQueries({ queryKey: QK.pipelineJobs })
    },
    onError: () => toast('enriched 重建启动失败', 'error'),
  })

  const busy = isRunning || startImport.isPending || startChain.isPending
  const ds = status.data?.datasets
  const result = job?.result ?? null

  const toggle = (k: DatasetKey) => {
    setSelected(prev => {
      const next = new Set(prev)
      if (next.has(k)) next.delete(k)
      else next.add(k)
      return next
    })
  }

  if (status.isLoading) {
    return (
      <div className="flex items-center justify-center gap-2 py-10 text-xs text-muted">
        <Loader2 className="h-4 w-4 animate-spin" /> 读取本地数据源状态…
      </div>
    )
  }
  if (!status.data?.source_exists) {
    return (
      <div className="rounded-card border border-dashed border-border bg-base/30 px-4 py-6 text-center">
        <AlertTriangle className="mx-auto h-6 w-6 text-warning" />
        <div className="mt-2 text-xs text-secondary">
          本地源库不存在: {status.data?.source_db ?? ''}
        </div>
        <div className="mt-1 text-[11px] text-muted">
          确认 :3021 (local_datasource) 已启动并完成过一次入库
        </div>
      </div>
    )
  }

  return (
    <div className="space-y-5">
      {/* ===== 下载数据 (tdx_down 无客户端, 零窗口) ===== */}
      <div className="space-y-2">
        <div className="flex items-center justify-between">
          <div className="text-xs font-medium text-foreground">下载数据 (无客户端)</div>
          <div className="text-[10px] text-muted">
            {status.data.chain.python_ok
              ? 'tdx_down 环境就绪'
              : 'tdx_down 环境未就绪 (缺 pytdx, 设 TDX_DOWN_PYTHON)'}
          </div>
        </div>
        <div className="text-[11px] leading-relaxed text-muted">
          直连行情服务器下载日线 + 5分钟线 (vipdoc) → 入库 → 平台同步, 不拉起 TdxW 客户端。
        </div>
        <button
          onClick={() => startChain.mutate(undefined)}
          disabled={busy || !status.data.chain.python_ok}
          className="flex w-full items-center justify-center gap-2 rounded-btn bg-accent/15 px-3 py-2 text-xs font-medium text-accent hover:bg-accent/25 disabled:opacity-40 transition-colors"
        >
          {startChain.isPending ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Download className="h-3.5 w-3.5" />}
          立即下载 (日线+5分钟)
        </button>
        <div className="grid grid-cols-3 gap-2">
          {([
            ['下载', ['download']],
            ['入库', ['ingest']],
            ['平台同步', ['import']],
          ] as [string, string[]][]).map(([label, stages]) => (
            <button
              key={label}
              onClick={() => startChain.mutate(stages)}
              disabled={busy || !status.data.chain.python_ok}
              className="rounded-btn border border-border px-2 py-1.5 text-[11px] text-secondary hover:bg-base/60 disabled:opacity-40 transition-colors"
            >
              {label}
            </button>
          ))}
        </div>
        <div className="rounded-btn border border-border bg-base/20 px-3 py-2">
          <label className="flex cursor-pointer items-center gap-2 text-[11px] text-secondary">
            <input
              type="checkbox"
              checked={schedDraft.enabled}
              onChange={e => setSchedDraft({ ...schedDraft, enabled: e.target.checked })}
              className="accent-current"
            />
            工作日定时执行 (软件内调度, 不建 OS 计划任务)
          </label>
          <div className="mt-1.5 flex items-center justify-between gap-2">
            <ScheduleEditor
              value={{ hour: schedDraft.hour, minute: schedDraft.minute }}
              loading={saveSched.isPending}
              onSave={(h, m) => saveSched.mutate({ ...schedDraft, hour: h, minute: m })}
              hint={`当前 ${schedDraft.enabled ? '已启用' : '未启用'}`}
            />
            <button
              onClick={() => saveSched.mutate(schedDraft)}
              disabled={saveSched.isPending || !!sched.data &&
                schedDraft.enabled === sched.data.enabled &&
                schedDraft.hour === sched.data.hour && schedDraft.minute === sched.data.minute}
              className="shrink-0 rounded-btn border border-border px-2 py-1 text-[10px] text-secondary hover:bg-base/60 disabled:opacity-40 transition-colors"
            >
              {schedDraft.enabled ? '启用并保存' : '保存'}
            </button>
          </div>
        </div>
      </div>

      {/* ===== 本地接口同步 (源 DuckDB → 平台库) ===== */}
      <div className="space-y-2 border-t border-border pt-4">
        <div className="flex items-center gap-1.5 text-xs font-medium text-foreground">
          <Database className="h-3.5 w-3.5" /> 本地接口同步
        </div>
        <div className="grid grid-cols-2 gap-1.5">
          {DATASETS.map(({ key, label }) => {
            const stat = ds?.[key]
            return (
              <label
                key={key}
                className={`flex cursor-pointer items-start gap-2 rounded-btn border px-2 py-1.5 transition-colors ${
                  selected.has(key) ? 'border-accent/40 bg-accent/5' : 'border-border bg-base/20'
                }`}
              >
                <input
                  type="checkbox"
                  checked={selected.has(key)}
                  onChange={() => toggle(key)}
                  className="mt-0.5 accent-current"
                />
                <span className="min-w-0">
                  <span className="block text-[11px] font-medium text-foreground">{label}</span>
                  <span className="block text-[10px] text-muted">
                    源 {stat?.source_rows != null ? stat.source_rows.toLocaleString() : '—'} 行
                    {stat?.platform_last_date ? ` · 平台至 ${stat.platform_last_date}` : ''}
                    {stat?.pending ? ' · 有缺口' : ''}
                  </span>
                </span>
              </label>
            )
          })}
        </div>
        <button
          onClick={() => startImport.mutate()}
          disabled={busy || selected.size === 0}
          className="flex w-full items-center justify-center gap-2 rounded-btn bg-accent/15 px-3 py-2 text-xs font-medium text-accent hover:bg-accent/25 disabled:opacity-40 transition-colors"
        >
          {startImport.isPending ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <RefreshCw className="h-3.5 w-3.5" />}
          开始同步 ({selected.size}/{DATASETS.length})
        </button>
      </div>

      {/* ===== 监视: 进度 / 日志尾 / 结果行数 ===== */}
      {job && (job.status === 'running' || job.status === 'pending') && (
        <div className="space-y-1.5 rounded-btn border border-accent/30 bg-accent/5 px-3 py-2">
          <div className="flex items-center justify-between text-[11px] text-secondary">
            <span>{job.stage}</span>
            <span className="font-mono tabular-nums">{job.progress}%</span>
          </div>
          <div className="h-1.5 overflow-hidden rounded-full bg-border/60">
            <div
              className="h-full rounded-full bg-accent transition-all"
              style={{ width: `${job.progress}%` }}
            />
          </div>
          <div className="max-h-24 overflow-y-auto font-mono text-[10px] leading-relaxed text-muted">
            {job.log.slice(-6).map((l, i) => (
              <div key={i} className="truncate">{l.msg}</div>
            ))}
          </div>
        </div>
      )}

      {job?.status === 'succeeded' && result?.datasets && (
        <div className="rounded-btn border border-border bg-base/20 px-3 py-2">
          <div className="flex items-center gap-1.5 text-[11px] font-medium text-foreground">
            <CheckCircle2 className="h-3.5 w-3.5 text-bull" /> 本次同步结果
          </div>
          <div className="mt-1 grid grid-cols-2 gap-x-3 gap-y-0.5 text-[10px] text-muted">
            {Object.entries(result.datasets).map(([k, v]) => (
              <div key={k} className="flex justify-between">
                <span>{k}</span>
                <span className="font-mono tabular-nums">
                  {v.source_rows ?? 0} → {v.written_rows ?? 0}
                </span>
              </div>
            ))}
          </div>
        </div>
      )}
      {job?.status === 'succeeded' && result?.stages_run && (
        <div className="text-[10px] text-muted">链路段: {result.stages_run.join(' → ')}</div>
      )}

      {job?.status === 'failed' && (
        <div className="rounded-btn border border-danger/40 bg-danger/5 px-3 py-2 text-[11px] text-danger">
          失败: {job.error ?? '未知错误'}
        </div>
      )}

      {rebuildPrompt && (
        <div className="flex items-center justify-between gap-2 rounded-btn border border-accent/30 bg-accent/5 px-3 py-2">
          <span className="text-[11px] text-secondary">同步完成 — 立即重建 enriched 缓存?</span>
          <div className="flex gap-1.5">
            <button
              onClick={() => rebuild.mutate()}
              disabled={rebuild.isPending || isRunning}
              className="rounded-btn bg-accent/15 px-2 py-1 text-[10px] font-medium text-accent hover:bg-accent/25 disabled:opacity-40"
            >
              {rebuild.isPending ? <Loader2 className="h-3 w-3 animate-spin" /> : '立即重建'}
            </button>
            <button
              onClick={() => setRebuildPrompt(false)}
              className="rounded-btn border border-border px-2 py-1 text-[10px] text-muted hover:bg-base/60"
            >
              暂不
            </button>
          </div>
        </div>
      )}
    </div>
  )
}
