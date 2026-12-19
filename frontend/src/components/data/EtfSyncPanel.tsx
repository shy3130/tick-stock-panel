import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api, type EtfSyncConfig, type EtfSyncStatus, type EtfSyncTask } from '@/lib/api'
import { cnToday } from '@/lib/kline'
import { QK } from '@/lib/queryKeys'

interface Props {
  isRunning: boolean
  onStart: (id: string) => void
}

const control = 'rounded-btn bg-base border border-border px-2 py-1.5 text-xs text-foreground min-w-0'
const secondary = 'rounded-btn border border-border px-2 py-1.5 hover:border-accent hover:text-accent disabled:opacity-50'
const tasks = { live: '盘中采集', actions: '分红与折算', history: '历史补齐' } as const

export function EtfSyncPanel(props: Props) {
  const data = useQuery({ queryKey: QK.etfSyncStatus, queryFn: api.etfSyncStatus, refetchInterval: 15000 })
  if (data.error) return <p role="alert">{data.error.message}</p>
  if (!data.data) return <p>读取同步状态…</p>
  const { routes, config } = data.data
  return <SyncForm key={JSON.stringify([routes, config])} {...props} status={data.data} />
}

function SyncForm({ status, isRunning, onStart }: Props & { status: EtfSyncStatus }) {
  const client = useQueryClient()
  const [draft, setDraft] = useState(status.config)
  const [codes, setCodes] = useState(draft.symbols.join(', '))
  const [start, setStart] = useState(cnToday)
  const [end, setEnd] = useState(cnToday)
  const update = (change: Partial<EtfSyncConfig>) => setDraft(old => ({
    ...old, ...change,
    ...(change.actions_source || change.live_source || change.history_source ? { allow_network: false } : {}),
  }))
  const allowTencent = status.direct_sources?.includes('tencent')
  const allowEastmoney = status.direct_sources?.includes('eastmoney')
  const liveBlocked = draft.live_source === 'tencent' && !allowTencent
  const actionsBlocked = draft.actions_source === 'eastmoney' && !allowEastmoney
  const online = draft.allow_network
  const routes = status.routes
  const previous = status.config.authorized_routes
  const changed = previous && (previous.depth5 !== routes?.depth5 || previous.adj_factor !== routes?.adj_factor)
  const noActions = draft.actions_source === 'route' && routes?.adj_factor === 'tickflow'
  const noHistory = draft.history_source === 'route' && routes?.depth5 === 'tickflow'
  const save = useMutation({
    mutationFn: () => api.saveEtfSync({
      ...draft,
      ...(routes && online ? { authorized_routes: routes } : {}),
      symbols: codes.trim().split(/[，,\s]+/).filter(Boolean),
    }),
    onSuccess: data => {
      client.setQueryData(QK.etfSyncStatus, data)
      setDraft(data.config)
      setCodes(data.config.symbols.join(', '))
    },
  })
  const run = useMutation({
    mutationFn: (task: EtfSyncTask) => task === 'history' ? api.runEtfSync(task, start, end) : api.runEtfSync(task),
    onSuccess: data => {
      void client.invalidateQueries({ queryKey: QK.etfSyncStatus })
      onStart(data.job_id)
    },
  })
  const upload = useMutation({ mutationFn: api.importEtfDepth })
  const dirty = codes !== status.config.symbols.join(', ') || JSON.stringify(draft) !== JSON.stringify(status.config)
  const busy = save.isPending || run.isPending || upload.isPending
  const blocked = isRunning || dirty || busy
  const error = save.error || run.error || upload.error
  return (
    <div className="space-y-3 leading-relaxed">
      <fieldset className="space-y-2" disabled={busy}>
        <label className="block">
          <input type="checkbox" className="mr-1" checked={draft.rule_sync}
            onChange={e => update({ rule_sync: e.target.checked })} />
          自动核对沪深交易所 ETF 规则
          <span className="block text-secondary">单独访问交易所基金名单，不发送自选。请遵守两所网站使用条款，仅供非商业研究。</span>
        </label>
        {status.rules && (status.rules.as_of
          ? <p className="text-secondary">交易所名单已核对至 {status.rules.as_of}</p>
          : <p role="alert" className="text-warning">上次核对未完成，继续使用本地规则。请核对交易所公告。</p>)}
        <label className="block border-t border-border pt-2">采集与同步范围
          <input className={control + ' mt-1 w-full'} aria-label="ETF 代码" placeholder="留空跟随自选 ETF，多个代码用逗号分隔"
            value={codes} onChange={e => { setCodes(e.target.value); update({ allow_network: false }) }} />
        </label>
        <div className="flex items-center justify-between gap-2">
          <label><input type="checkbox" className="mr-1" disabled={liveBlocked && !draft.live} checked={draft.live} onChange={e => update({ live: e.target.checked })} />盘中每分钟采集五档</label>
          <select className={control} aria-label="盘中五档来源" value={draft.live_source}
            onChange={e => update({ live_source: e.target.value as EtfSyncConfig['live_source'] })}>
            <option value="route">当前五档源{routes && ' · ' + routes.depth5}</option>
            {(allowTencent || liveBlocked) && <option value="tencent" disabled={!allowTencent}>腾讯行情{allowTencent ? '（专项授权）' : '（未启用）'}</option>}
          </select>
        </div>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <label><input type="checkbox" className="mr-1" disabled={(noActions || actionsBlocked) && !draft.actions} checked={draft.actions}
            onChange={e => update({ actions: e.target.checked })} />每天同步分红与份额折算</label>
          <select className={control} aria-label="分红与折算来源" value={draft.actions_source}
            onChange={e => update({ actions_source: e.target.value as EtfSyncConfig['actions_source'] })}>
              <option value="route">除权因子源{routes && ' · ' + routes.adj_factor}</option>
            {(allowEastmoney || actionsBlocked) && <option value="eastmoney" disabled={!allowEastmoney}>天天基金{allowEastmoney ? '（专项授权）' : '（未启用）'}</option>}
          </select>
        </div>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <label>历史五档来源
            <select className={control + ' ml-1'} aria-label="历史五档来源" value={draft.history_source}
              onChange={e => update({ history_source: e.target.value as EtfSyncConfig['history_source'] })}>
              <option value="route">当前五档源{routes && ' · ' + routes.depth5}</option>
              <option value="zhundata">ZhunData</option>
              <option value="archive">本地归档</option>
            </select>
          </label>
          <label>盘后补近 <input className={control + ' w-14'} aria-label="自动补齐交易日数" type="number" disabled={noHistory && !draft.auto_days} min={0} max={30}
            value={draft.auto_days} onChange={e => update({ auto_days: Number(e.target.value) })} /> 天</label>
        </div>
        <p className="break-words text-secondary">
          {noHistory ? '内置 TickFlow 未接入历史五档。请选择本地归档、历史接口或支持历史查询的五档插件。'
            : draft.history_source === 'route' ? '需要五档插件提供 get_etf_depth_history。仅实时五档无法回查。'
            : draft.history_source === 'zhundata' ? '需在后端配置 ZHUNDATA_API_KEY，按订阅年份查询 ETF Tick。'
            : '按日期读取数据目录下 etf_depth5_inbox/YYYY-MM-DD.parquet 或同名 CSV。'}
          0 天关闭自动补齐，最多 30 个交易日。盘后任务在 16:10 运行，应用需保持开启。
        </p>
        {draft.actions_source === 'route' && <p className="break-words text-secondary">
          {noActions ? '内置 TickFlow 未接入分红与折算明细。可使用本地明细或在数据源设置中选择支持此功能的除权因子插件。'
            : '分红同步和回测补查需插件支持 get_etf_actions。已有本地明细可离线使用。'}
        </p>}
        {(liveBlocked || actionsBlocked) && <p role="alert" className="text-warning">原站点未启用专项授权，相关请求已暂停。可切换至有授权的插件。</p>}
        {changed && <p role="alert" className="text-warning">数据源已更改，联网任务已暂停。请重新核对接收方及授权后保存。</p>}
        <div className="space-y-1 border-t border-border pt-2">
          <label className="block font-medium text-foreground">
            <input type="checkbox" className="mr-1" checked={online} onChange={e => update({ allow_network: e.target.checked })} />
            已核对授权，允许五档与分红联网
          </label>
          <p className="text-secondary">选定来源会收到标的代码和必要的查询日期。代码留空会跟随自选变化，回测补查使用当次回测标的。请确认许可覆盖自动采集、保存和回测。切勿擅自转发数据。</p>
          {!online && <p role="status">联网任务已暂停。仍可导入本地文件、补齐本地归档和离线回测。</p>}
        </div>
        <button className="w-full rounded-btn bg-accent py-2 text-white disabled:opacity-50" disabled={!dirty || busy || draft.auto_days < 0 || draft.auto_days > 30 || !Number.isInteger(draft.auto_days)}
          onClick={() => save.mutate()}>{save.isPending ? '保存中…' : dirty ? '保存同步设置' : '设置已生效'}</button>
      </fieldset>
      <div className="space-y-2 border-t border-border pt-3">
        <div className="grid grid-cols-2 gap-2">
          <button className={secondary} disabled={blocked || !online || liveBlocked || status.running.includes('live')} onClick={() => run.mutate('live')}>采集一次五档</button>
          <button className={secondary} disabled={blocked || !online || actionsBlocked || noActions || status.running.includes('actions')} onClick={() => run.mutate('actions')}>同步分红与折算</button>
        </div>
        <div className="flex flex-wrap items-center gap-1">
          <input aria-label="五档补齐开始" className={control + ' flex-1'} type="date" value={start} max={end} onChange={e => setStart(e.target.value)} />
          至
          <input aria-label="五档补齐结束" className={control + ' flex-1'} type="date" value={end} min={start} max={cnToday()} onChange={e => setEnd(e.target.value)} />
          <button className={secondary} disabled={blocked || noHistory || (!online && draft.history_source !== 'archive') || status.running.includes('history') || !start || !end || start > end || end > cnToday()} onClick={() => run.mutate('history')}>补齐五档</button>
        </div>
        <label className="block">导入文件内全部 ETF 的历史五档（CSV / Parquet）
          <input type="file" accept=".csv,.parquet" disabled={busy || isRunning} className="mt-1 block w-full text-xs"
            onChange={e => { const f = e.target.files?.[0]; if (f) upload.mutate(f); e.target.value = '' }} />
        </label>
        {upload.data && <p role="status">已读取 {upload.data.days} 天，新增 {upload.data.added} 条，跳过无效时段或盘口 {upload.data.skipped} 条。</p>}
        {error && <p role="alert" className="text-danger">{error.message}</p>}
      </div>
      {(Object.keys(tasks) as EtfSyncTask[]).map(task => {
        const report = status.results[task]
        if (status.running.includes(task)) return <p key={task}>{tasks[task]}进行中…</p>
        if (!report) return null
        return <div key={task} className="border-t border-border pt-2">
          <div>{tasks[task]} · {report.at.slice(0, 16).replace('T', ' ')} · {task === 'actions' ? report.events + ' 条事件' : '新增 ' + report.added + ' 条快照'}</div>
          {!!report.missing_slots && <p className="text-warning">{report.missing_slots} 个分钟时点未覆盖，每只每天核对 {status.slots} 个时点。</p>}
          {!!report.empty_symbols?.length && <p className="break-words text-muted">数据源未返回事件（{report.empty_symbols.length} 只）{report.empty_symbols.join('、')}</p>}
          {report.warnings.slice(0, 5).map((text, i) => <p className="text-warning" key={i}>{text}</p>)}
          {report.warnings.length > 5 && <details className="text-warning">
            <summary className="cursor-pointer">查看其余 {report.warnings.length - 5} 条提示</summary>
            {report.warnings.slice(5).map((text, i) => <p key={i}>{text}</p>)}
          </details>}
        </div>
      })}
    </div>
  )
}
