import { useState } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { CheckCircle2, Loader2, SearchCheck, Wrench, AlertTriangle } from 'lucide-react'
import { api, type IntegrityAsset, type PipelineJob } from '@/lib/api'
import { QK } from '@/lib/queryKeys'

const ASSETS: { id: IntegrityAsset; label: string }[] = [
  { id: 'stock', label: '股票' }, { id: 'etf', label: 'ETF' }, { id: 'index', label: '指数' },
]

function sameAssets(a: IntegrityAsset[], b: IntegrityAsset[]) {
  return a.length === b.length && a.every(asset => b.includes(asset))
}

export function DataIntegrityPanel({ hasCap, isRunning, job, defaultAssets, onStart }: {
  hasCap: boolean
  isRunning: boolean
  job?: PipelineJob | null
  defaultAssets: IntegrityAsset[]
  onStart: (jobId: string) => void
}) {
  const [scope, setScope] = useState<{ days: number; assets: IntegrityAsset[] } | null>(null)
  const [confirmId, setConfirmId] = useState<string | null>(null)
  const [includeHistory, setIncludeHistory] = useState(true)
  const [limit, setLimit] = useState(50)
  const [ownJobId, setOwnJobId] = useState<string | null>(null)
  const latest = useQuery({ queryKey: QK.dataIntegrity, queryFn: api.dataIntegrity })
  const last = latest.data?.report
  const blocked = latest.data?.blocking_assets ?? []
  const outstanding = latest.data?.pending_issues ?? []
  const revisions = latest.data?.data_revisions
  const outdated = last?.asset_types.some(a => last.data_revisions?.[a] && revisions?.[a]
    && last.data_revisions[a] !== revisions[a])
  const reportedKeys = new Set(
    (last?.issues ?? [])
      .filter(i => i.kind !== 'unconfirmed')
      .map(i => `${i.asset_type}:${i.date}`),
  )
  const uncovered = blocked.filter(a => {
    if (outdated) return true
    const assetPending = outstanding.filter(i => i.asset_type === a)
    if (assetPending.length > 0) {
      return assetPending.some(i => !reportedKeys.has(`${i.asset_type}:${i.date}`))
    }
    return !last?.issues.some(i => i.asset_type === a && i.kind !== 'unconfirmed')
  })
  const report = outdated || uncovered.some(a => last?.asset_types.includes(a))
    || (uncovered.length > 0 && !last?.issues.length) ? null : last
  const { days, assets } = scope ?? (report?.repairable_count
    ? { days: report.lookback_days, assets: report.asset_types }
    : { days: 30, assets: blocked.length ? blocked : defaultAssets })

  const scan = useMutation({
    mutationFn: (selected: IntegrityAsset[]) => api.scanDataIntegrity(days, selected),
    onSuccess: ({ job_id }, selected) => {
      setScope({ days, assets: selected })
      setConfirmId(null)
      setLimit(50)
      setOwnJobId(job_id)
      onStart(job_id)
    },
  })
  const repair = useMutation({
    mutationFn: (id: string) => api.repairDataIntegrity(id, hasCap && includeHistory),
    onSuccess: ({ job_id }) => { setConfirmId(null); setOwnJobId(job_id); onStart(job_id) },
  })
  const pending = isRunning || scan.isPending || repair.isPending
  const reviewPending = uncovered.length > 0 && sameAssets(assets, blocked)
  const matches = !!report && report.lookback_days === days && sameAssets(assets, report.asset_types)
  const localOnly = !report?.issues.some(i => i.repairable && i.kind !== 'recompute')
  const canRepair = matches && !!report.repairable_count && (hasCap || localOnly) && !pending
  const message = scan.error || repair.error || latest.error
    || (job?.id === ownJobId && job?.status === 'failed' && job.error !== report?.repair_error ? job.error : null)
  const lastLog = job?.log?.at(-1)?.msg

  return (
    <section className="space-y-4" aria-label="日K数据自检">
      <p className="text-xs text-secondary leading-relaxed">
        自检只检查历史日K，确认后才修补。所选资产以前发现的异常也会复检，不受时间范围限制。当天的数据不参与检查。
      </p>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-4">
          {ASSETS.map(a => (
            <label key={a.id} className="inline-flex items-center gap-1.5 text-xs text-secondary">
              <input type="checkbox" checked={assets.includes(a.id)} disabled={pending}
                className="accent-accent"
                onChange={e => {
                  setConfirmId(null)
                  setScope({ days, assets: e.target.checked ? [...assets, a.id] : assets.filter(x => x !== a.id) })
                }} />
              {a.label}
            </label>
          ))}
          <select aria-label="自检范围" value={days} disabled={pending}
            onChange={e => { setScope({ days: Number(e.target.value), assets }); setConfirmId(null) }}
            className="rounded-btn border border-border bg-surface px-2 py-1.5 text-xs text-foreground focus:outline-none focus:ring-2 focus:ring-accent/40">
            {[7, 30, 90, 365].map(n => <option key={n} value={n}>最近 {n === 365 ? '一年' : `${n} 天`}</option>)}
          </select>
        </div>
        <button onClick={() => { repair.reset(); scan.mutate(assets) }} disabled={pending || latest.isLoading || !assets.length}
          className="inline-flex items-center gap-1.5 rounded-btn bg-accent px-3 py-2 text-xs font-medium text-white hover:bg-accent/90 disabled:opacity-40 focus:outline-none focus:ring-2 focus:ring-accent/40">
          {pending ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <SearchCheck className="h-3.5 w-3.5" />}
          {pending ? '任务进行中…' : reviewPending ? '复检待处理项' : '开始自检'}
        </button>
      </div>

      {pending && <div role="status" className="rounded-btn border border-accent/25 bg-accent/5 p-3 text-xs text-secondary">
        {lastLog || '任务正在准备，请稍候…'}
        {job && <span className="ml-2 font-mono text-accent">{job.progress}%</span>}
      </div>}
      {message && <p role="alert" className="text-xs text-danger">{message instanceof Error ? message.message : String(message)}</p>}

      {uncovered.length > 0 && <div className="space-y-2 rounded-card border border-warning/30 bg-warning/5 p-3 text-xs">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="font-medium text-warning">{uncovered.map(a => ASSETS.find(x => x.id === a)?.label).join('、')}有待处理的日K，需先复检</span>
          {!reviewPending && <button disabled={pending} onClick={() => { repair.reset(); scan.mutate(blocked) }}
            className="rounded-btn border border-accent/40 bg-surface px-3 py-1.5 text-accent hover:bg-accent/10 disabled:opacity-40">
            复检待处理项
          </button>}
        </div>
        <ul className="max-h-40 space-y-1 overflow-auto text-secondary">
          {outstanding.filter(i => uncovered.includes(i.asset_type)).map(i => (
            <li key={i.asset_type + i.date} className="break-words">{i.date} · {i.asset_label} {i.symbols.join('、')} · {i.reason}</li>
          ))}
        </ul>
        <p className="text-muted">复检后可按报告修补或继续重算，无需清除数据。</p>
      </div>}
      {!report && !blocked.length && !latest.isLoading && !latest.isError && <div className="rounded-card border border-dashed border-border p-5 text-center text-xs text-muted">
        {outdated ? '上次自检后数据已变化，请重新自检。' : '选择资产和时间范围，开始第一次自检。'}
      </div>}
      {latest.isLoading && <p role="status" className="text-xs text-muted">读取上次自检结果…</p>}
      {report && <div className="overflow-hidden rounded-card border border-border">
        <div className="flex flex-wrap items-center justify-between gap-2 bg-elevated/40 px-4 py-3">
          <div className="flex items-center gap-2 text-sm font-medium">
            {report.status === 'clean' ? <CheckCircle2 className="h-4 w-4 text-bear" /> : <AlertTriangle className="h-4 w-4 text-warning" />}
            {report.status === 'clean' ? '已有日K未发现问题' : report.status === 'empty' ? '暂无可检查的历史日K' : `发现 ${report.issues.length} 个待处理分区`}
          </div>
          <span className="text-[11px] text-muted">{report.start_date} 至 {report.end_date}</span>
        </div>
        {report.uncertain_count > 0 && <p className="border-b border-border bg-warning/5 px-4 py-3 text-xs text-warning">
          {report.uncertain_count} 个缺失日期尚不能确认是否开市。交易日历不可用时会保留为待核实，不自动修补这些日期。
        </p>}
        {report.no_data_assets.length > 0 && <p className="px-4 py-2 text-xs text-muted">
          {report.no_data_assets.map(a => ASSETS.find(x => x.id === a)?.label).join('、')}暂无历史日K，可先在数据页同步。
        </p>}
        {!!report.issues.length && <div className="max-h-72 overflow-auto">
          <table className="w-full text-left text-xs">
            <thead className="sticky top-0 bg-surface text-muted"><tr>
              <th className="px-4 py-2 font-normal">日期 / 资产</th>
              <th className="px-4 py-2 font-normal">检查结果</th>
            </tr></thead>
            <tbody>{report.issues.slice(0, limit).map((item, i) => <tr key={`${item.asset_type}-${item.date}-${i}`} className="border-t border-border/60 align-top">
              <td className="whitespace-nowrap px-4 py-3"><div className="font-mono">{item.date}</div><div className="mt-1 text-muted">{item.asset_label}</div></td>
              <td className="px-4 py-3"><div className={item.repairable ? 'text-danger' : 'text-warning'}>{item.kind_label}</div>
                <div className="mt-1 break-words text-muted">{item.reason}</div>
                {!!item.symbol_count && <div className="mt-1 break-all font-mono text-[10px] text-secondary">{item.symbols.join('、')}{item.symbol_count > item.symbols.length ? ` 等 ${item.symbol_count} 只` : ''}</div>}
                {item.repairable && <div className="mt-1 text-[11px] text-secondary">
                  {item.kind === 'recompute' ? '日K已校验，仅继续重算依赖数据' : item.symbol_count
                    ? `仅回补这 ${item.symbol_count} 只股票的异常日期`
                    : '无法定位个股，仅对该日期做整日回补'}
                </div>}
              </td>
            </tr>)}</tbody>
          </table>
          {report.issues.length > limit && <button className="w-full py-2 text-xs text-accent" onClick={() => setLimit(n => n + 50)}>继续显示问题（已显示 {limit} / {report.issues.length}）</button>}
        </div>}
        <div className="space-y-2 border-t border-border px-4 py-3">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <span className="text-[11px] text-muted">
              自检于 {new Date(report.checked_at).toLocaleString('zh-CN')}
              {report.repairable_count > 0 ? ` · 可自动修补 ${report.repairable_count} 个（自检不会修改数据，请点击右侧执行修补）` : ''}
            </span>
            {report.repairable_count > 0 && <button disabled={!canRepair} onClick={() => { scan.reset(); setConfirmId(report.id) }}
              className="inline-flex items-center gap-1.5 rounded-btn bg-accent px-3 py-1.5 text-xs font-medium text-white hover:bg-accent/90 disabled:opacity-40 focus:outline-none focus:ring-2 focus:ring-accent/40">
              <Wrench className="h-3 w-3" />{localOnly ? '继续重算' : '修补已确认问题'}
            </button>}
          </div>
          {!matches && <p className="text-xs text-warning">检查范围已变化，请重新自检后再修补。</p>}
          {!hasCap && !localOnly && <p className="text-xs text-warning">回补原始日K需要可用的数据源，请先检查数据源配置。</p>}
          {report.repair_error && <p role="alert" className="text-xs text-danger">上次修补未完成：{report.repair_error}</p>}
          {report.backup_dir && <p className="break-all text-[11px] text-muted">原异常文件备份：数据目录/{report.backup_dir}</p>}
          {confirmId === report.id && matches && <div className="rounded-btn border border-accent/25 bg-accent/5 p-3 space-y-3">
            <p className="text-xs leading-relaxed text-secondary">
              {localOnly ? '原始日K已通过校验，可用本地数据继续重算。' : '原文件先备份，按异常标的和日期回补日K。无法定位标的时，仅回补对应整日。'}
              重算受影响的指标和统计后会自动复检。已有回测需重新运行验证。
            </p>
            {hasCap && <label className="flex items-start gap-2 text-xs leading-relaxed text-secondary">
              <input type="checkbox" className="mt-0.5 accent-accent" checked={includeHistory} disabled={pending}
                onChange={e => setIncludeHistory(e.target.checked)} />
              若重算发现更早的异常日K，一并备份并回补对应标的或损坏的整日分区。
            </label>}
            <div className="flex justify-end gap-2">
              <button onClick={() => setConfirmId(null)} className="px-3 py-1.5 text-xs text-secondary">取消</button>
              <button onClick={() => repair.mutate(report.id)} disabled={!canRepair} className="rounded-btn bg-accent px-3 py-1.5 text-xs text-white disabled:opacity-40">{localOnly ? '确认重算并复检' : '确认修补并复检'}</button>
            </div>
          </div>}
        </div>
      </div>}
    </section>
  )
}
