import { useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { Download, Loader2 } from 'lucide-react'
import { DatePicker } from '@/components/DatePicker'
import { api } from '@/lib/api'
import { MissingCapChip } from '@/lib/capability-labels'
import { cnToday } from '@/lib/kline'
import { EtfSyncPanel } from './EtfSyncPanel'

const modes = ['向前扩展', '指定起点', '全部历史'] as const
const durations = [
  { label: '6 个月', value: 6, unit: 'month' },
  { label: '1 年', value: 1, unit: 'year' },
  { label: '3 年', value: 3, unit: 'year' },
  { label: '5 年', value: 5, unit: 'year' },
] as const

function earlier(date: string, days: number) {
  const result = new Date(Date.parse(date) - days * 86_400_000).toISOString().slice(0, 10)
  return result < '1990-01-01' ? '1990-01-01' : result
}

export function EtfHistoryPanel({ earliestDate, latestDate, hasCap, hasAdjCap, isRunning, onStart }: {
  earliestDate: string | null
  latestDate: string | null
  hasCap: boolean
  hasAdjCap: boolean
  isRunning: boolean
  onStart: (id: string) => void
}) {
  const [showSync, setShowSync] = useState(false)
  const today = cnToday()
  const [mode, setMode] = useState<typeof modes[number]>('向前扩展')
  const [duration, setDuration] = useState(1)
  const [start, setStart] = useState(() => earlier(earliestDate ?? today, 365))
  const { value, unit } = durations[duration]
  const from = earlier(earliestDate ?? today, value * (unit === 'year' ? 365 : 30))
  const to = earliestDate ? earlier(earliestDate, 1) : today
  const job = useMutation({
    mutationFn: () => api.extendEtfHistory(mode === '全部历史' ? { full_history: true }
      : mode === '指定起点' ? { start_date: start } : { value, unit }),
    onSuccess: ({ job_id }) => onStart(job_id),
  })
  const invalid = mode === '向前扩展' ? earliestDate === '1990-01-01'
    : mode === '指定起点' && (!start || start < '1990-01-01' || start > today)

  return (
    <div className="space-y-4 text-xs text-secondary">
      <div role="group" aria-label="ETF 数据类型" className="flex gap-3 border-b border-border pb-2">
        <button aria-pressed={!showSync} className="aria-pressed:text-accent" onClick={() => setShowSync(false)}>日K历史</button>
        <button aria-pressed={showSync} className="aria-pressed:text-accent" onClick={() => setShowSync(true)}>五档与分红</button>
      </div>
      {showSync ? <EtfSyncPanel isRunning={isRunning} onStart={onStart} /> : <>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span>本地覆盖</span>
        {earliestDate && latestDate
          ? <span className="font-mono text-foreground">{earliestDate} 至 {latestDate}</span>
          : <span>尚无 ETF 日K</span>}
      </div>
      <fieldset disabled={job.isPending} className="space-y-3">
        <div className="flex rounded-btn bg-base p-1" role="group" aria-label="历史范围">
          {modes.map(m => (
            <button key={m} aria-pressed={mode === m} onClick={() => { setMode(m); job.reset() }}
              className="flex-1 rounded-btn py-2 hover:text-foreground aria-pressed:bg-surface aria-pressed:text-foreground aria-pressed:shadow-sm">
              {m}
            </button>
          ))}
        </div>
        {mode === '向前扩展' && (
          <div className="grid grid-cols-4 gap-2">
            {durations.map(({ label }, i) => (
              <button key={label} aria-pressed={i === duration} onClick={() => { setDuration(i); job.reset() }}
                className="rounded-btn border border-border py-1.5 hover:border-accent/60 aria-pressed:border-accent aria-pressed:bg-accent/10 aria-pressed:text-accent">
                {label}
              </button>
            ))}
          </div>
        )}
        {mode === '指定起点' && (
          <div className="flex items-center justify-between">
            <span>起始日期</span>
            <DatePicker value={start} onChange={date => { setStart(date); job.reset() }}
              min="1990-01-01" max={today} align="right" buttonClassName="font-mono text-xs" />
          </div>
        )}
      </fieldset>
      <div className="space-y-1.5 leading-relaxed">
        {mode === '向前扩展' && <p>将获取 <span className="font-mono text-foreground">{from} 至 {to}</span> 的日K。</p>}
        {mode === '指定起点' && <p>从指定日期更新至今天，覆盖相同日期的已有记录。</p>}
        {mode === '全部历史' && <p>从 1990 年起请求至今天，实际起点取决于上市日期和数据源。耗时和流量可能较大。</p>}
        <p>仅更新本地 ETF 列表中的标的，并重算复权价格和指标。列表为空时会先获取标的。</p>
        {!hasAdjCap && <p className="text-warning">当前仅能使用本地除权因子，复权价格可能不完整。</p>}
        {!hasCap && <MissingCapChip capKey="kline.daily.batch" />}
        {invalid && <p role="alert">请选择有效的历史范围。</p>}
        {job.error && <p role="alert" className="text-danger">{job.error.message}</p>}
      </div>
      <button disabled={!hasCap || isRunning || job.isPending || invalid} onClick={() => job.mutate()}
        className="flex w-full items-center justify-center gap-2 rounded-btn bg-accent py-2 font-medium text-white hover:bg-accent/90 disabled:opacity-50">
        {job.isPending ? <Loader2 className="h-4 w-4 animate-spin" /> : <Download className="h-4 w-4" />}
        {isRunning ? '已有数据任务运行中' : job.isPending ? '正在提交…' : '获取 ETF 日K'}
      </button>
      </>}
    </div>
  )
}
