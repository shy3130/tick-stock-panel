import { useEffect, useState } from 'react'
import { Link, Navigate, useLocation, useNavigate, useSearchParams } from 'react-router-dom'
import { ArrowLeft, BookmarkCheck, FlaskConical, Info, ShieldCheck } from 'lucide-react'
import { PageHeader } from '@/components/PageHeader'
import { ResearchCandidatesDialog } from './backtest/ResearchCandidatesDialog'
import { RobustnessValidation } from './backtest/RobustnessValidation'
import { StrategyBacktest } from './backtest/StrategyBacktest'
import { useQuery } from '@tanstack/react-query'
import { api, type ResearchCandidate } from '@/lib/api'
import { QK } from '@/lib/queryKeys'

type Tab = 'strategy' | 'robustness'

const MODES: Record<Tab, { title: string; subtitle: string; icon: typeof FlaskConical }> = {
  strategy: {
    title: '策略',
    subtitle: '现有策略评估与候选沉淀',
    icon: FlaskConical,
  },
  robustness: {
    title: '验证',
    subtitle: '稳健参数筛选与滚动样本外检验',
    icon: ShieldCheck,
  },
}

function SnapshotBacktest({ jobId, nodeId }: { jobId: string; nodeId: string }) {
  const snapshot = useQuery({
    queryKey: QK.engineJobSnapshot(jobId, nodeId),
    queryFn: () => api.engineJobSnapshot(jobId, nodeId),
    enabled: !!jobId && !!nodeId,
    retry: false,
  })
  const data = snapshot.data
  const jobLink = `/research/engines?${new URLSearchParams({ job: jobId, node: nodeId })}`
  return (
    <div className="flex min-h-full flex-col bg-base">
      <PageHeader
        title="快照回测"
        className="flex-wrap gap-y-2 px-3 lg:px-5"
        right={<Link to={jobLink} className="inline-flex min-h-9 items-center gap-1.5 rounded-btn border border-border bg-surface px-3 text-sm text-secondary hover:text-accent focus-visible:outline focus-visible:outline-accent">
          <ArrowLeft aria-hidden="true" className="size-4" />返回数据快照
        </Link>}
      />
      <main className="min-h-0 flex-1 p-3 lg:p-4">
        {snapshot.isFetching && !data ? (
          <p role="status" className="p-3 text-sm text-secondary">正在读取固定数据快照…</p>
        ) : snapshot.error || !data?.backtest ? (
          <p role="alert" className="rounded-btn border border-danger/30 bg-surface px-3 py-2 text-sm text-danger">
            {snapshot.error?.message ?? '请从引擎研究打开含日K和完整复权因子的快照。'}
          </p>
        ) : (
          <StrategyBacktest key={data.snapshot_id} snapshotInput={{
            ...data.backtest,
            ref: { job_id: jobId, node_id: nodeId, snapshot_id: data.snapshot_id },
          }} />
        )}
      </main>
    </div>
  )
}

export function Backtest() {
  const [searchParams, setSearchParams] = useSearchParams()
  const location = useLocation()
  const navigate = useNavigate()
  const requestedTab = searchParams.get('tab')
  const [candidatesOpen, setCandidatesOpen] = useState(false)
  // 候选「载入复测」: 弹窗选定 → 关闭弹窗切到策略页 → StrategyBacktest 消费后清空
  const [pendingLoad, setPendingLoad] = useState<ResearchCandidate | null>(null)

  // 跨页「载入复测」: 因子页候选弹窗经 router state 传入 (location.state), 消费后清除防止刷新重复载入
  const stateCandidate = (location.state as { loadCandidate?: ResearchCandidate } | null)?.loadCandidate ?? null
  useEffect(() => {
    if (!stateCandidate) return
    setPendingLoad(stateCandidate)
    navigate({ pathname: location.pathname, search: location.search }, { replace: true })
  }, [stateCandidate, location.pathname, location.search, navigate])

  if (searchParams.has('snapshotJob') || searchParams.has('snapshotNode')) {
    return <SnapshotBacktest jobId={searchParams.get('snapshotJob') ?? ''} nodeId={searchParams.get('snapshotNode') ?? ''} />
  }

  // 旧链接兼容: 因子已升级为一级路由 /factors, 保留其余参数重定向
  if (requestedTab === 'factor') {
    const next = new URLSearchParams(searchParams)
    next.delete('tab')
    const search = next.toString()
    return <Navigate to={search ? `/factors?${search}` : '/factors'} replace />
  }

  // 旧链接兼容: 挖掘已并入因子页 (/factors?tab=mining), 保留 run/candidate 参数重定向
  if (requestedTab === 'mining') {
    const next = new URLSearchParams(searchParams)
    next.set('tab', 'mining')
    return <Navigate to={`/factors?${next.toString()}`} replace />
  }

  const activeTab: Tab = requestedTab && requestedTab in MODES
    ? requestedTab as Tab
    : 'strategy'

  const changeTab = (tab: Tab) => {
    const next = new URLSearchParams(searchParams)
    next.set('tab', tab)
    setSearchParams(next, { replace: true })
  }

  return (
    <div className="flex min-h-full flex-col bg-base">
      <PageHeader
        title="回测"
        subtitle={<span className="hidden md:inline">{MODES[activeTab].subtitle}</span>}
        className="shrink-0 flex-wrap gap-x-4 gap-y-2 bg-base/95 px-3 lg:flex-nowrap lg:px-5"
        right={(
          <div className="flex w-full min-w-0 items-center gap-1.5 sm:gap-2 lg:w-auto">
            <button
              type="button"
              onClick={() => setCandidatesOpen(true)}
              aria-label="打开候选方案"
              title="候选方案"
              className="inline-flex h-8 shrink-0 items-center gap-1.5 rounded-btn border border-border bg-surface px-2 text-[11px] font-medium text-secondary transition-colors hover:border-accent/40 hover:text-accent sm:px-2.5 sm:text-xs"
            >
              <BookmarkCheck className="h-3.5 w-3.5" />
              <span>候选方案</span>
            </button>
            <span className="h-5 w-px shrink-0 bg-border" aria-hidden="true" />
            <nav className="min-w-0 flex-1 overflow-x-auto lg:flex-none" aria-label="回测视图">
              <div className="inline-flex min-w-max items-center gap-0.5 rounded-btn border border-border bg-surface/80 p-0.5">
                {(Object.keys(MODES) as Tab[]).map(tab => {
                  const mode = MODES[tab]
                  const Icon = mode.icon
                  const active = activeTab === tab
                  return (
                    <button
                      key={tab}
                      type="button"
                      onClick={() => changeTab(tab)}
                      aria-current={active ? 'page' : undefined}
                      className={`inline-flex h-7 items-center gap-1 rounded-[5px] px-1.5 text-[11px] font-medium transition-colors sm:gap-1.5 sm:px-2.5 sm:text-xs ${active
                        ? 'bg-accent text-white shadow-sm'
                        : 'text-secondary hover:bg-elevated hover:text-foreground'
                      }`}
                    >
                      <Icon className="hidden h-3.5 w-3.5 sm:block" />
                      {mode.title}
                    </button>
                  )
                })}
              </div>
            </nav>
          </div>
        )}
      />

      <main className="min-h-0 flex-1 px-3 pb-3 pt-2.5 lg:px-4 lg:pb-4">
        <p role="note" aria-label="回测说明" className="mb-2.5 flex items-center gap-2 rounded-btn border border-border/50 bg-surface/60 px-3 py-1.5 text-[11px] leading-4 text-secondary">
          <Info aria-hidden="true" className="h-3.5 w-3.5 shrink-0 text-muted" />
          <span>
            回测曲线与收益指标基于历史数据和模拟假设，
            <strong className="font-medium text-foreground">不代表未来实际收益</strong>，不构成投资建议。
          </span>
        </p>
        {activeTab === 'strategy' && (
          <StrategyBacktest
            loadCandidate={pendingLoad}
            onLoadConsumed={() => setPendingLoad(null)}
          />
        )}
        {activeTab === 'robustness' && <RobustnessValidation />}
      </main>

      {candidatesOpen && (
        <ResearchCandidatesDialog
          onClose={() => setCandidatesOpen(false)}
          onLoadStrategy={candidate => {
            setPendingLoad(candidate)
            setCandidatesOpen(false)
            if (activeTab !== 'strategy') changeTab('strategy')
          }}
        />
      )}
    </div>
  )
}
