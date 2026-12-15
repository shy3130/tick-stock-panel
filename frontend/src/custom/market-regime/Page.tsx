/**
 * 市场环境(Regime)页 — 每日环境状态时序趋势 + 状态分布。
 *
 * 数据来源: 后端 regime_builder 批算的时序表(每日离散状态 + 多维指标)。
 * 不复刻 Dashboard 的当日总览(那是单日快照), 聚焦历史趋势与状态分布。
 *
 * 时间范围: 1年(250交易日) / 2年(500) / 自定义(1~1000天) / 全部(走日期范围)。
 * 沿用全站主题与状态语义色, 按当前判断、驱动指标、历史验证组织信息。
 */
import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties, type ReactNode } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  RefreshCw, Loader2, TrendingUp, TrendingDown, Minus,
  Pencil, CalendarDays, Rows3, LayoutGrid, Filter, X, ChevronLeft, ChevronRight,
} from 'lucide-react'
import {
  api, type RegimeRow, type MarketPhase,
  REGIME_STATE_LABELS, REGIME_STATE_COLORS,
  MARKET_PHASE_LABELS, MARKET_PHASE_COLORS,
} from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { useTheme } from '@/lib/theme'
import { toast } from '@/components/Toast'
import { Modal } from '@/components/Modal'
import { cn } from '@/lib/cn'
import { HistoryChart, REGIME_DIMENSIONS, SCORE_LEVELS, STATE_ORDER } from './HistoryChart'
import './Regime.css'

/** 阶段含义与典型特征 — meaning 与后端 market_phase.py 判定规则对齐, 供当前阶段卡展示（仅客观统计描述，不含操作建议） */
const MARKET_PHASE_GUIDE: Record<MarketPhase, { meaning: string; feature: string }> = {
  ice:     { meaning: '高度/宽度/首板同时贴地, 弱势特征显著', feature: '连板高度与首板数均处于低位区间' },
  ignite:  { meaning: '低位放量扩张, 晋级率回升', feature: '首板与连板宽度自低位抬升' },
  rally:   { meaning: '高度+宽度+晋级率共振', feature: '连板高度、宽度与晋级率同步偏强' },
  climax:  { meaning: '情绪极端活跃, 批量二板+', feature: '涨停家数与连板数达历史高位区间' },
  ebb:     { meaning: '自高位回落, 晋级率明显走弱', feature: '连板晋级率与高度自高位回落' },
  repair:  { meaning: '多空拉锯, 暂无单一周期特征', feature: '各项梯队指标处于常规震荡区间' },
}

// ── 时间范围 ──────────────────────────────────────────────
// 1年=250 交易日, 2年=500 交易日; 自定义 1~1000; 全部走 start/end 日期范围。
type RangePreset = '1y' | '2y' | 'all' | { custom: number }

const RANGE_LABEL: Record<'1y' | '2y' | 'all', string> = {
  '1y': '1年', '2y': '2年', all: '全部',
}

/** 把 preset 解析成 (start?, end?, limit?) 三元组供 history 接口使用。 */
function resolveHistoryRange(
  preset: RangePreset,
  coverage: { earliest_date: string | null; latest_date: string | null } | undefined,
): { start?: string; end?: string; limit?: number } {
  if (preset === '1y') return { limit: 250 }
  if (preset === '2y') return { limit: 500 }
  if (preset === 'all') {
    // 全部: 用 coverage 实际日期范围, 不传 limit
    return { start: coverage?.earliest_date ?? undefined, end: coverage?.latest_date ?? undefined }
  }
  // 自定义天数
  return { limit: Math.max(1, Math.min(1000, preset.custom)) }
}

/** history/states 共用的"天数"语义: 用于 states 接口 + 标题展示。 */
function resolveDays(
  preset: RangePreset,
  coverage: { rows: number } | undefined,
): number {
  if (preset === '1y') return 250
  if (preset === '2y') return 500
  if (preset === 'all') return coverage?.rows && coverage.rows > 0 ? coverage.rows : 1000
  return Math.max(1, Math.min(1000, preset.custom))
}

function isPresetKey(p: RangePreset, k: '1y' | '2y' | 'all'): boolean {
  return p === k
}

// ── 页内标题 ──────────────────────────────────────────────
function SectionTitle({ title, hint }: { title: string; hint?: ReactNode }) {
  return (
    <div className="regime-section-heading">
      <h2>{title}</h2>
      {hint != null && <div className="regime-section-hint">{hint}</div>}
    </div>
  )
}

const cardCls = 'regime-panel'

// ── 主组件 ────────────────────────────────────────────────
export function Regime() {
  const qc = useQueryClient()
  const [range, setRange] = useState<RangePreset>('1y')
  // 视图 tab: 市场环境(状态/趋势/日历) 与 情绪周期(阶段/主线) 两组内容同页切换,
  // 避免单页过长需要大幅滚动。两组共用时间范围与重算入口。
  const [view, setView] = useState<'regime' | 'phase'>('regime')
  const [customOpen, setCustomOpen] = useState(false)
  // 日历热力图显示模式: false=单行(月份网格横向排列+滚动条, 默认), true=展开(换行完整网格)
  const [calendarExpanded, setCalendarExpanded] = useState(false)
  const theme = useTheme()

  // coverage: "全部"模式 + 标题展示依赖
  const coverage = useQuery({
    queryKey: QK.regimeCoverage,
    queryFn: () => api.regimeCoverage(),
    staleTime: 5 * 60 * 1000,
  })

  const days = resolveDays(range, coverage.data)
  const histRange = resolveHistoryRange(range, coverage.data)

  // queryKey 用实际请求三元组 (QK 集中定义): 'all' 在 coverage 到达前后参数
  // 不同会自动换键重拉; 补算后经裸前缀 regimeHistoryPrefix 失效所有变体
  const history = useQuery({
    queryKey: QK.regimeHistory(histRange),
    queryFn: () => api.regimeHistory(histRange.start, histRange.end, histRange.limit),
    staleTime: 5 * 60 * 1000,
    // '全部' 依赖 coverage 的真实日期范围: 到达前不发请求 (先发会把后端默认
    // 窗口数据短暂当成"全部"渲染), coverage 失败时兜底放行避免查询永久禁用
    enabled: range !== 'all' || !!coverage.data || !!coverage.error,
  })
  const states = useQuery({
    queryKey: QK.regimeStates(days),
    queryFn: () => api.regimeStates(days),
    staleTime: 5 * 60 * 1000,
  })
  const rows: RegimeRow[] = history.data?.rows ?? []
  // 年数/自定义窗口通过 limit 拉取, 阶段与主线接口只接受日期边界。
  // 用已返回交易日收口, 避免主图为近一年、统计却混入全部历史。
  const detailStart = rows[0]?.date
  const detailEnd = rows[rows.length - 1]?.date
  // 情绪周期阶段段 + 主线排行(与 history 同一时间范围)
  const phases = useQuery({
    queryKey: QK.regimePhases(detailStart, detailEnd),
    queryFn: () => api.regimePhases(detailStart, detailEnd),
    staleTime: 5 * 60 * 1000,
    enabled: rows.length > 0,
  })
  const [mainlineKind, setMainlineKind] = useState<'concept' | 'industry'>('concept')
  const [filterOpen, setFilterOpen] = useState(false)
  // 时间轴点击选中的交易日 (当日快照联动); null = 未选。窗口切换后失效。
  const [selDate, setSelDate] = useState<string | null>(null)
  useEffect(() => { setSelDate(null) }, [histRange.start, histRange.end, histRange.limit])
  const mainline = useQuery({
    queryKey: QK.regimeMainline(mainlineKind, detailStart, detailEnd),
    queryFn: () => api.regimeMainline(detailStart, detailEnd, 10, mainlineKind),
    staleTime: 5 * 60 * 1000,
    enabled: rows.length > 0,
  })
  const [recomputing, setRecomputing] = useState(false)

  const latest = rows.length > 0 ? rows[rows.length - 1] : null
  const hasPhaseData = rows.length > 0 && rows.some(r => r.phase != null)
  const segments = rows.length > 0 ? phases.data?.segments ?? [] : []

  // 当前阶段持续天数(末尾连续同阶段) + 当前主线(最新交易日 top3)
  const phaseStreak = useMemo(() => {
    if (!hasPhaseData) return null
    const lastPhase = rows[rows.length - 1].phase
    if (!lastPhase) return null
    let streak = 1
    for (let i = rows.length - 2; i >= 0; i--) {
      if (rows[i].phase === lastPhase) streak++
      else break
    }
    return { phase: lastPhase as MarketPhase, streak }
  }, [rows, hasPhaseData])
  const latestMainlines = useMemo(() => {
    const mlRows = mainline.data?.rows ?? []
    if (mlRows.length === 0) return []
    const lastDate = mlRows[mlRows.length - 1].date
    return mlRows.filter(r => r.date === lastDate && r.rank <= 3)
  }, [mainline.data])

  // ── 时间轴点击选中日: 当日行 + 当日主线 top3 (主查询窗口内可回看任意一天) ──
  const selRow = useMemo(
    () => (selDate ? rows.find(r => r.date === selDate) ?? null : null),
    [rows, selDate],
  )
  const snapshotIndex = selRow ? rows.indexOf(selRow) : rows.length - 1
  const selMainlines = useMemo(() => {
    if (!selDate) return []
    return (mainline.data?.rows ?? []).filter(r => r.date === selDate && r.rank <= 3)
  }, [mainline.data, selDate])
  // 选中日处于其阶段段的第几天 (自段首数起, 与"当前阶段第 N 天"同口径)
  const selStreak = useMemo(() => {
    if (!selRow?.phase) return null
    let streak = 1
    for (let i = rows.findIndex(r => r.date === selRow.date); i > 0; i--) {
      if (rows[i - 1].phase === selRow.phase) streak++
      else break
    }
    return streak
  }, [rows, selRow])

  // ── 指标历史分位: 最新值在当前窗口内的位置 (≤ 它的天数占比), 给指标卡参照系 ──
  const pctRank = useCallback((field: keyof RegimeRow): number | null => {
    if (!latest) return null
    const latestV = latest[field] as number | null
    if (latestV == null) return null
    const vals = rows.map(r => r[field] as number | null).filter((v): v is number => v != null)
    if (vals.length < 20) return null   // 样本太少分位无意义
    const below = vals.filter(v => v <= latestV).length
    return Math.round((100 * below) / vals.length)
  }, [rows, latest])

  // ── 阶段规律: 当前阶段的历史段统计 + 下一阶段转移分布 (窗口内 segments) ──
  const phaseStats = useMemo(() => {
    if (!phaseStreak || segments.length === 0) return null
    const cur = phaseStreak.phase
    const segs = segments.filter(s => s.phase === cur)
    if (segs.length === 0) return null
    const avgDays = Math.round(segs.reduce((a, s) => a + s.days, 0) / segs.length)
    const maxDays = Math.max(...segs.map(s => s.days))
    // 转移分布: 每个历史同阶段段的后继段 (segments 按开始日期升序, 最后一段无后继不计)
    const nexts = new Map<MarketPhase, number>()
    segments.forEach((s, i) => {
      if (s.phase !== cur) return
      const nx = segments[i + 1]
      if (!nx) return
      nexts.set(nx.phase as MarketPhase, (nexts.get(nx.phase as MarketPhase) ?? 0) + 1)
    })
    const total = [...nexts.values()].reduce((a, b) => a + b, 0)
    const transitions = [...nexts.entries()]
      .sort((a, b) => b[1] - a[1])
      .map(([phase, count]) => ({ phase, count, pct: total > 0 ? Math.round((100 * count) / total) : 0 }))
    return { count: segs.length, avgDays, maxDays, transitions }
  }, [phaseStreak, segments])

  // ── 当前势头: 末尾连续同态天数 + score 5日斜率(改善/恶化) + 上次弱势距今 ──
  const momentum = useMemo(() => {
    if (rows.length === 0) return null
    const lastState = rows[rows.length - 1].state
    // 末尾连续同态天数
    let streak = 1
    for (let i = rows.length - 2; i >= 0; i--) {
      if (rows[i].state === lastState) streak++
      else break
    }
    // score 5日斜率(正=改善, 负=恶化)
    const recent = rows.slice(-5)
    const slope = recent.length >= 2
      ? (recent[recent.length - 1].score - recent[0].score) / (recent.length - 1)
      : 0
    // 上次弱势(weak/lean_weak)距今天数
    let lastWeakGap = 0
    for (let i = rows.length - 1; i >= 0; i--) {
      if (rows[i].state === 'weak' || rows[i].state === 'lean_weak') {
        lastWeakGap = rows.length - 1 - i
        break
      }
    }
    return { streak, state: lastState, slope, lastWeakGap }
  }, [rows])

  // ── 状态转换频率: 近 N 天相邻 state 变化次数 ──
  const transitions = useMemo(() => {
    if (rows.length < 2) return { count: 0, rate: 0, label: '数据不足' }
    let count = 0
    for (let i = 1; i < rows.length; i++) {
      if (rows[i].state !== rows[i - 1].state) count++
    }
    // 频率 = 转换次数 / 天数; <0.2 稳定, 0.2-0.4 中等, >0.4 频繁
    const rate = count / (rows.length - 1)
    const label = rate < 0.2 ? '稳定' : rate < 0.4 ? '中等切换' : '频繁切换'
    return { count, rate, label }
  }, [rows])



  const distribution = STATE_ORDER.map(state => ({
    state, count: states.data?.distribution.find(item => item.state === state)?.count ?? 0,
  }))
  const distributionTotal = distribution.reduce((sum, item) => sum + item.count, 0)
  const leaders = mainline.data?.leaders ?? []
  const maxLeadDays = leaders.reduce((max, leader) => Math.max(max, leader.top1_days), 1)
  const calendarMonths = useMemo(() => {
    const byMonth = new Map<string, RegimeRow[]>()
    for (const row of rows) {
      const month = row.date.slice(0, 7)
      const group = byMonth.get(month)
      if (group) group.push(row)
      else byMonth.set(month, [row])
    }

    return [...byMonth].map(([month, monthRows]) => {
      const [year, monthNumber] = month.split('-').map(Number)
      const firstDay = (new Date(year, monthNumber - 1, 1).getDay() + 6) % 7
      const dayCount = new Date(year, monthNumber, 0).getDate()
      const byDay = new Map(monthRows.map(row => [Number(row.date.slice(8)), row]))
      const average = Math.round(monthRows.reduce((sum, row) => sum + row.score, 0) / monthRows.length)
      const days = Array.from({ length: dayCount }, (_, index) => byDay.get(index + 1))
      return { month, label: `${year}年${monthNumber}月`, firstDay, average, days }
    })
  }, [rows])

  // 日历热力图横向滚动容器: 单行模式下默认滚到最右侧(显示最新月份)
  const calendarScrollRef = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (!calendarExpanded && calendarScrollRef.current) {
      calendarScrollRef.current.scrollLeft = calendarScrollRef.current.scrollWidth
    }
  }, [calendarExpanded, calendarMonths])

  const handleRecompute = async () => {
    setRecomputing(true)
    try {
      const r = await api.regimeRecompute()
      toast(r.computed > 0 ? `重算完成 · 新增 ${r.computed} 天` : '重算完成 · 数据已是最新', 'success')
      await Promise.all([
        qc.invalidateQueries({ queryKey: ['regime-history'] }),
        qc.invalidateQueries({ queryKey: ['regime-states'] }),
        qc.invalidateQueries({ queryKey: ['regime-latest'] }),
        qc.invalidateQueries({ queryKey: ['regime-phases'] }),
        qc.invalidateQueries({ queryKey: ['regime-mainline'] }),
        qc.invalidateQueries({ queryKey: QK.regimeCoverage }),
      ])
    } catch (e) {
      toast(`重算失败 · ${String((e as Error)?.message || e)}`, 'error')
    } finally {
      setRecomputing(false)
    }
  }

  // 自定义按钮标签
  const customLabel = typeof range === 'object'
    ? `自定义 ${range.custom}天`
    : '自定义'

  return (
    <div className="regime-page">
      <header className="regime-heading">
        <div className="regime-heading-copy">
          <h1>市场环境</h1>
          {latest && <p><CalendarDays aria-hidden="true" /> <time dateTime={latest.date}>{latest.date}</time>盘后</p>}
        </div>
        <button type="button" onClick={handleRecompute} disabled={recomputing} className="regime-action">
          {recomputing ? <Loader2 aria-hidden="true" className="size-4 animate-spin" /> : <RefreshCw aria-hidden="true" className="size-4" />}
          {recomputing ? '重算中…' : '重算'}
        </button>
      </header>

      {/* ── 视图切换: 市场环境 / 情绪周期 (两组内容 tab 隔离, 减少单页高度) ── */}
      <div className="regime-tabbar">
        <div className="regime-tabs" role="tablist" aria-label="市场环境视图">
          {([['regime', '环境概览'], ['phase', '情绪周期']] as const).map(([k, label]) => (
            <button key={k} id={`regime-tab-${k}`} type="button" role="tab"
              aria-selected={view === k} aria-controls={`regime-panel-${k}`} tabIndex={view === k ? 0 : -1}
              onClick={() => setView(k)}
              onKeyDown={event => {
                const next = event.key === 'Home' ? 'regime' : event.key === 'End' ? 'phase'
                  : ['ArrowLeft', 'ArrowRight'].includes(event.key) ? (k === 'regime' ? 'phase' : 'regime') : null
                if (next) {
                  event.preventDefault()
                  setView(next)
                  document.getElementById(`regime-tab-${next}`)?.focus()
                }
              }}>
              {label}
            </button>
          ))}
        </div>
        <div className="regime-range-controls">
          {latest && <span className="regime-window" title={`${detailStart} 至 ${detailEnd}`}>{rows.length} 个交易日</span>}
          <div className="regime-range" role="group" aria-label="时间范围">
            {(['1y', '2y', 'all'] as const).map(k => (
              <button key={k} type="button" onClick={() => setRange(k)} aria-pressed={isPresetKey(range, k)}>
                {RANGE_LABEL[k]}
              </button>
            ))}
            <button type="button" onClick={() => setCustomOpen(true)} aria-pressed={typeof range === 'object'}
              className="inline-flex items-center justify-center gap-1">
              {typeof range === 'object' && <Pencil aria-hidden="true" className="size-3" />}
              {customLabel}
            </button>
          </div>
        </div>
      </div>

      {/* ══ 情绪周期 tab: 阶段概览 + 时间轴 + 阶段×主线 + 主线排行 ══ */}
      <div className="regime-view-panel" id="regime-panel-phase" role="tabpanel" aria-labelledby="regime-tab-phase" hidden={view !== 'phase'}>

      {/* ── 市场阶段概览 (情绪周期 + 梯队指标 + 当前主线) ── */}
      {phaseStreak && latest ? (
        <div className={cn(cardCls, 'regime-phase-summary')}>
          <section className="regime-phase-current" aria-label="当前情绪阶段" style={{ '--metric-color': MARKET_PHASE_COLORS[phaseStreak.phase] } as CSSProperties}>
            <h2 className="regime-card-heading">当前阶段</h2>
            <p className="regime-phase-name regime-tone"
                title={phaseStreak ? `${MARKET_PHASE_GUIDE[phaseStreak.phase].meaning}\n特征: ${MARKET_PHASE_GUIDE[phaseStreak.phase].feature}` : undefined}
              >
                <span className="regime-state-dot" style={{ backgroundColor: MARKET_PHASE_COLORS[phaseStreak?.phase ?? 'repair'] }} />
                {MARKET_PHASE_LABELS[phaseStreak?.phase ?? 'repair']}
                {phaseStreak && <small>第 {phaseStreak.streak} 天</small>}
            </p>
            {phaseStreak && (
              <p title={MARKET_PHASE_GUIDE[phaseStreak.phase].meaning}>
                {MARKET_PHASE_GUIDE[phaseStreak.phase].feature}
              </p>
            )}
            <div className="regime-mainline-tags" aria-label="当前主线">
              {latestMainlines.length > 0 ? latestMainlines.map(m => (
                <span key={m.member} title={`涨停${m.limit_up_count}家 · 最高${m.max_boards}板 · 梯队${m.rungs_filled}档`}>
                  {m.member}
                </span>
              )) : <span className="text-[11px] text-muted">暂无主线数据</span>}
            </div>
          </section>
          <div className="regime-phase-metrics">
          {([
            { label: '市场高度', val: latest.max_consecutive, unit: '板', field: 'max_consecutive' as const },
            { label: '首板宽度', val: latest.first_board, unit: '家', field: 'first_board' as const },
            { label: '2板+宽度', val: latest.ge2_count, unit: '家', field: 'ge2_count' as const },
            { label: '晋级率', val: latest.promo_rate != null ? `${(latest.promo_rate * 100).toFixed(0)}%` : '—',
              unit: '', field: 'promo_rate' as const,
              sub: latest.promo_pool != null ? `池 ${latest.promo_pool} 家` : undefined },
            { label: '梯队完整度', val: latest.ladder_completeness != null ? `${(latest.ladder_completeness * 100).toFixed(0)}%` : '—',
              unit: '', field: 'ladder_completeness' as const, sub: '2板→最高板不断档' },
          ] as { label: string; val: React.ReactNode; unit: string; field: keyof RegimeRow; sub?: string }[]).map(k => {
            const p = pctRank(k.field)
            return (
              <section key={k.label} className="regime-phase-metric" aria-label={k.label}>
                <h3>{k.label}</h3>
                <p className="regime-metric-value">{k.val ?? '—'}<small>{k.unit}</small></p>
                  {p != null && (
                    <span
                      className="regime-percentile"
                      title={`当前值在所选时间窗口内的历史分位 (p${p})`}
                    >
                      历史分位 P{p}
                    </span>
                  )}
                {k.sub && <p className="regime-metric-note">{k.sub}</p>}
              </section>
            )
          })}
          </div>
        </div>
      ) : (
        <div className="regime-placeholder" role={history.isError ? 'alert' : 'status'}>
          {history.isLoading ? '正在加载情绪周期…' : history.isError ? <><p>情绪周期加载失败，请重试。</p><button type="button" onClick={() => history.refetch()}>重新加载</button></>
            : latest && hasPhaseData ? '最新交易日暂无情绪阶段数据，可点击「重算」补全。'
              : '市场阶段(情绪周期)数据尚未生成 — 点击右上角「重算」即可回填全部历史阶段与主线'}
        </div>
      )}

      {/* ── 情绪周期时间轴 (阶段色带 + 高度/宽度/晋级率 + 点击回看) ── */}
      {hasPhaseData && rows.length > 0 && (
        <div className={cardCls}>
          <SectionTitle title="情绪周期时间轴" hint="点选图表日期，回看梯队和主线" />
          <HistoryChart rows={rows} mode="phase" theme={theme} visible={view === 'phase'}
            selectedDate={selRow?.date} onSelectDate={setSelDate} />
          <div className="regime-phase-readout">
            <div className="regime-phase-readout-head">
              <div className="regime-date-stepper" role="group" aria-label="情绪交易日">
                <button type="button" aria-label="上一个交易日" disabled={snapshotIndex === 0}
                  onClick={() => setSelDate(rows[snapshotIndex - 1].date)}><ChevronLeft aria-hidden="true" /></button>
                <time dateTime={rows[snapshotIndex].date} aria-live="polite">{rows[snapshotIndex].date}</time>
                <button type="button" aria-label="下一个交易日" disabled={snapshotIndex === rows.length - 1}
                  onClick={() => setSelDate(rows[snapshotIndex + 1].date)}><ChevronRight aria-hidden="true" /></button>
              </div>
              {selRow ? <button type="button" className="regime-reset-date" onClick={() => setSelDate(null)}>
                <X aria-hidden="true" /> 回到最新
              </button> : <span className="regime-card-note">最新交易日</span>}
            </div>
            {selRow && (
              <div className="regime-phase-readout-data">
                <span className="regime-history-tag">
                  {selRow.phase && <span className="regime-state-dot" style={{ backgroundColor: MARKET_PHASE_COLORS[selRow.phase] }} />}
                  {selRow.phase ? MARKET_PHASE_LABELS[selRow.phase] : '暂无阶段'}
                  {selStreak != null && <span className="text-muted">第 {selStreak} 天</span>}
                </span>
                <span>高度 <b>{selRow.max_consecutive} 板</b></span>
                <span>涨停 <b>{selRow.limit_up ?? '—'} 家</b>（首板 {selRow.first_board ?? '—'}、2板+ {selRow.ge2_count ?? '—'}）</span>
                <span>晋级率 <b>{selRow.promo_rate != null ? (selRow.promo_rate * 100).toFixed(1) + '%' : '—'}</b></span>
                <span>封板率 <b>{selRow.seal_rate != null ? (selRow.seal_rate * 100).toFixed(1) + '%' : '—'}</b></span>
                <span className="regime-readout-mainlines">
                  {selMainlines.length > 0 ? selMainlines.map(m => (
                    <span key={m.member} className="regime-history-tag"
                      title={`涨停 ${m.limit_up_count} 家 · 最高 ${m.max_boards} 板 · 梯队 ${m.rungs_filled} 档`}>
                      {m.member}
                    </span>
                  )) : '当日无主线数据'}
                </span>
              </div>
            )}
          </div>
          {phaseStats && phaseStreak && (
            <div className="regime-phase-patterns">
              <h3 className="regime-card-heading">当前阶段的历史规律</h3>
              <div className="regime-phase-stats">
                <span>
                  <strong>{MARKET_PHASE_LABELS[phaseStreak.phase]}</strong>在所选范围内出现 {phaseStats.count} 段，
                  平均 {phaseStats.avgDays} 天，最长 {phaseStats.maxDays} 天
                  {phaseStreak.streak > phaseStats.avgDays && '，本段已超过历史平均'}
                </span>
                {phaseStats.transitions.length > 0 && (
                  <span className="flex flex-wrap items-center gap-1.5">
                    历史去向
                    {phaseStats.transitions.map(t => (
                      <span key={t.phase} className="regime-history-tag"
                        title={`有 ${t.count} 段之后进入该阶段`}>
                        <span className="regime-state-dot" style={{ backgroundColor: MARKET_PHASE_COLORS[t.phase] }} />
                        {MARKET_PHASE_LABELS[t.phase]} {t.pct}%
                      </span>
                    ))}
                  </span>
                )}
              </div>
            </div>
          )}
        </div>
      )}

      {/* ── 阶段 × 主线 (什么阶段走什么主升) ── */}
      {segments.length > 0 && (
        <div className={cardCls}>
          <SectionTitle title="阶段 × 主线"
            hint={`${segments.length} 段 · 主线按段内 top5 天数排序`} />
          {/* 最大高度内滚动: 段数多时不再拉长页面; 表头吸顶保证滚动时列名可见。
              border-separate 是 sticky 前提 — Chromium 在 border-collapse:collapse
              (preflight 默认) 下表格元素 sticky 失效; spacing-0 保持视觉不变。 */}
          <div className="regime-table-scroll regime-segment-scroll" role="region" aria-label="阶段与主线历史记录" tabIndex={0}>
            <table aria-label="阶段与主线" className="w-full min-w-[840px] border-separate border-spacing-0 text-left text-[12px]">
              <thead>
                <tr className="text-[12px] text-muted">
                  <th className="sticky top-0 z-10 border-b border-border bg-surface py-1.5 pr-3 font-medium">阶段</th>
                  <th className="sticky top-0 z-10 border-b border-border bg-surface py-1.5 pr-3 font-medium">区间</th>
                  <th className="sticky top-0 z-10 border-b border-border bg-surface py-1.5 pr-3 font-medium text-right">天数</th>
                  <th className="sticky top-0 z-10 border-b border-border bg-surface py-1.5 pr-3 font-medium text-right">高度</th>
                  <th className="sticky top-0 z-10 border-b border-border bg-surface py-1.5 pr-3 font-medium text-right">2板+</th>
                  <th className="sticky top-0 z-10 border-b border-border bg-surface py-1.5 pr-3 font-medium text-right">晋级率</th>
                  <th className="sticky top-0 z-10 border-b border-border bg-surface py-1.5 pr-3 font-medium text-right">封板率</th>
                  <th className="sticky top-0 z-10 border-b border-border bg-surface py-1.5 font-medium">主导主线</th>
                </tr>
              </thead>
              <tbody>
                {[...segments].reverse().map((seg, i) => (
                  <tr key={`${seg.start}-${seg.phase}-${i}`}>
                    <td className="border-b border-border/50 py-1.5 pr-3">
                      <span className="regime-history-tag">
                        <span className="regime-state-dot" style={{ backgroundColor: MARKET_PHASE_COLORS[seg.phase] }} />
                        {seg.label}
                      </span>
                    </td>
                    <td className="border-b border-border/50 py-1.5 pr-3 font-mono text-[12px] text-secondary">
                      {seg.start} ~ {seg.end}
                    </td>
                    <td className="border-b border-border/50 py-1.5 pr-3 text-right font-mono">{seg.days}</td>
                    <td className="border-b border-border/50 py-1.5 pr-3 text-right font-mono">{seg.avg_height}</td>
                    <td className="border-b border-border/50 py-1.5 pr-3 text-right font-mono">{seg.avg_ge2}</td>
                    <td className="border-b border-border/50 py-1.5 pr-3 text-right font-mono">
                      {seg.avg_promo != null ? `${(seg.avg_promo * 100).toFixed(0)}%` : '—'}
                    </td>
                    <td className="border-b border-border/50 py-1.5 pr-3 text-right font-mono">
                      {seg.avg_seal_rate != null ? `${(seg.avg_seal_rate * 100).toFixed(0)}%` : '—'}
                    </td>
                    <td className="border-b border-border/50 py-1.5">
                      <div className="flex flex-wrap gap-1">
                        {seg.top_mainlines.length > 0 ? seg.top_mainlines.map(m => (
                          <span key={m.member} className="regime-history-tag"
                            title={`top5 ${m.top5_days} 天 · 最高 ${m.max_boards} 板 · 龙头 ${m.leader_symbol}`}>
                            {m.member}<span className="ml-1 font-mono opacity-70">{m.top5_days}d</span>
                          </span>
                        )) : <span className="text-[11px] text-muted">—</span>}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* ── 主线排行 (窗口内持续性 + 过滤设置) ── */}
      {rows.length > 0 && (
      <div className={cardCls}>
        <SectionTitle title="主线排行"
          hint={<button type="button" aria-expanded={filterOpen} aria-controls="regime-mainline-filter"
            onClick={() => setFilterOpen(v => !v)} className="regime-action">
            <Filter aria-hidden="true" className="h-3.5 w-3.5" /> 过滤设置
          </button>}
        />
        <div className="regime-mainline-toolbar">
          <div className="regime-range" role="group" aria-label="主线类型">
            {([['concept', '概念'], ['industry', '行业']] as const).map(([k, label]) => (
              <button key={k} type="button" aria-pressed={mainlineKind === k} onClick={() => setMainlineKind(k)}>
                {label}
              </button>
            ))}
          </div>
          <span>按所选范围内的榜首天数排序</span>
        </div>
        <div id="regime-mainline-filter" hidden={!filterOpen}>
          {filterOpen && (
            <MainlineFilterPanel
              filter={mainline.data?.filter}
              onDone={async () => {
                await qc.invalidateQueries({ queryKey: ['regime-mainline'] })
                await qc.invalidateQueries({ queryKey: ['regime-phases'] })
              }}
            />
          )}
        </div>
        <div className="regime-table-scroll" role="region" aria-label="主线排行记录" tabIndex={0}>
          <table className="regime-leader-table w-full text-left text-[12px]" aria-label="主线排行">
            <thead>
              <tr className="border-b border-border text-[12px] text-muted">
                <th className="py-1.5 pr-3 font-medium">#</th>
                <th className="py-1.5 pr-3 font-medium">主线</th>
                <th className="py-1.5 pr-3 font-medium">榜首天数</th>
                <th className="py-1.5 pr-3 font-medium text-right">日均分</th>
                <th className="py-1.5 pr-3 font-medium text-right">最高板</th>
              </tr>
            </thead>
            <tbody>
              {leaders.map((l, i) => (
                <tr key={l.member} className="border-b border-border/50 last:border-0">
                  <td className="py-1.5 pr-3 font-mono text-muted">{i + 1}</td>
                  <td className="py-1.5 pr-3 font-medium text-foreground">{l.member}</td>
                  <td className="regime-leader-days py-1.5 pr-3">
                    <div><span aria-hidden="true" className="regime-leader-bar"><i style={{ width: `${100 * l.top1_days / maxLeadDays}%` }} /></span>
                      <span className="font-mono">{l.top1_days}</span>
                    </div>
                  </td>
                  <td className="py-1.5 pr-3 text-right font-mono">{l.avg_score}</td>
                  <td className="py-1.5 pr-3 text-right font-mono">{l.max_boards} 板</td>
                </tr>
              ))}
              {leaders.length === 0 && (
                <tr><td colSpan={5} className="py-4 text-center text-[12px]">
                  {mainline.isLoading ? <span className="text-muted">加载中…</span>
                    : mainline.isError ? (
                      <span className="text-secondary">主线数据加载失败 —{' '}
                        <button type="button" onClick={() => mainline.refetch()} disabled={mainline.isFetching} className="text-accent underline underline-offset-2 transition-colors hover:text-accent/70 disabled:opacity-50">
                          重试
                        </button>
                      </span>
                    )
                    : <span className="text-muted">暂无主线数据 — 点击「重算」回填, 或检查过滤设置</span>}
                </td></tr>
              )}
            </tbody>
          </table>
        </div>
        {mainline.data?.membership_note && <p className="regime-membership-note">{mainline.data.membership_note}</p>}
      </div>
      )}

      </div>{/* /情绪周期 tab */}

      {/* ══ 市场环境：当前判断 → 驱动因素 → 历史验证 ══ */}
      <div className="regime-view-panel" id="regime-panel-regime" role="tabpanel" aria-labelledby="regime-tab-regime" hidden={view !== 'regime'}>
        {latest ? (
          <div className={cn(cardCls, 'regime-snapshot-grid')}>
            <section className="regime-current-summary" aria-label="最新环境状态" style={{ '--metric-color': REGIME_STATE_COLORS[latest.state] } as CSSProperties}>
              <h2 className="regime-card-heading">最新综合分</h2>
              <div className="regime-status-value">
                <span className="regime-score" aria-label={`综合分 ${latest.score}，满分 100`}>{latest.score}<small>/ 100</small></span>
                <strong className="regime-status-label regime-tone"><i aria-hidden="true" />{REGIME_STATE_LABELS[latest.state]}</strong>
              </div>
              <div className="regime-score-meter" aria-hidden="true">
                {SCORE_LEVELS.slice(0, -1).map((level, index) => (
                  <span key={level} style={{
                    width: `${SCORE_LEVELS[index + 1] - level}%`,
                    backgroundColor: REGIME_STATE_COLORS[STATE_ORDER[STATE_ORDER.length - 1 - index]],
                  }} />
                ))}
                <i style={{ left: `${Math.max(0, Math.min(100, latest.score))}%` }} />
              </div>
              {momentum && (
                <p className="regime-momentum-value">
                  <span>连续 {momentum.streak} 个交易日{REGIME_STATE_LABELS[latest.state]}</span>
                  {rows.length > 1 && (
                    <span className="regime-momentum-trend">
                      {momentum.slope > 0 ? <TrendingUp aria-hidden="true" /> : momentum.slope < 0 ? <TrendingDown aria-hidden="true" /> : <Minus aria-hidden="true" />}
                      近 {Math.min(5, rows.length)} 日{momentum.slope > 0 ? '改善' : momentum.slope < 0 ? '回落' : '持平'}
                    </span>
                  )}
                </p>
              )}
              {!!momentum?.lastWeakGap && <p className="regime-card-note">上次弱势在 {momentum.lastWeakGap} 个交易日前</p>}
            </section>
            <section className="regime-dimension-summary" aria-label="环境四维拆解">
              <h2 className="regime-card-heading">综合分构成</h2>
              <dl className="regime-dimensions">
                {REGIME_DIMENSIONS.map(metric => {
                  const value = latest[metric.field]
                  return <div key={metric.field} className="regime-dimension" style={{ '--metric-color': metric[theme] } as CSSProperties}>
                    <dt>{metric.name}</dt>
                    <dd>{value ?? '—'}<span className="regime-track" aria-hidden="true"><i style={{ width: `${Math.max(0, Math.min(100, value ?? 0))}%` }} /></span></dd>
                  </div>
                })}
              </dl>
            </section>
          </div>
        ) : history.isLoading ? (
          <div className="regime-loading" role="status" aria-label="正在加载市场环境">
            <div className="regime-loading-line" aria-hidden="true" /><div className="regime-loading-line" aria-hidden="true" /><div className="regime-loading-line" aria-hidden="true" />
          </div>
        ) : (
          <div className="regime-placeholder" role={history.isError ? 'alert' : 'status'}>
            <p>{history.isError ? '环境数据加载失败，请重试。' : '暂无环境数据，请先运行盘后管道或点击「重算」。'}</p>
            {history.isError && <button type="button" onClick={() => history.refetch()} disabled={history.isFetching}>重新加载</button>}
          </div>
        )}

        {rows.length > 0 && (
          <div className="regime-trend-grid">
            <section className={cardCls} aria-label="市场环境历史趋势">
              <SectionTitle title="环境综合分趋势" />
              <HistoryChart rows={rows} mode="overview" theme={theme} visible={view === 'regime'} />
            </section>
            <section className={cn(cardCls, 'regime-distribution')} aria-label="历史环境状态分布">
              <SectionTitle title="状态分布" />
              {states.isLoading ? <div className="regime-placeholder regime-placeholder-compact" role="status">正在加载状态分布…</div>
                : states.isError ? <div className="regime-placeholder regime-placeholder-compact" role="alert"><p>状态分布加载失败</p><button type="button" onClick={() => states.refetch()} disabled={states.isFetching}>重试</button></div>
                : distributionTotal === 0 ? <div className="regime-placeholder regime-placeholder-compact">所选范围内暂无状态分布</div>
                : <>
                  <p className="regime-distribution-total">所选范围 · {distributionTotal} 个交易日</p>
                  <dl className="regime-distribution-list">
                    {distribution.map(({ state, count }) => {
                      const percent = count / distributionTotal * 100
                      return <div key={state} className="regime-distribution-row">
                        <dt>{REGIME_STATE_LABELS[state]}</dt>
                        <dd className="regime-distribution-count">
                          <span>{count} 天</span><strong>{percent.toFixed(1)}%</strong>
                          <span className="regime-distribution-bar" aria-hidden="true"><span style={{ width: `${percent}%`, backgroundColor: REGIME_STATE_COLORS[state] }} /></span>
                        </dd>
                      </div>
                    })}
                  </dl>
                  <div className="regime-distribution-scale" aria-hidden="true"><span>0%</span><span>50%</span><span>100%</span></div>
                </>}
              <div className="regime-transition" aria-label="环境运行节奏">
                <h3 className="regime-card-heading">状态切换</h3>
                <p className="regime-transition-value">{transitions.count}<small>次 · {transitions.label}</small></p>
                {rows.length > 1 && <p className="regime-card-note">交易日间切换率 {(transitions.rate * 100).toFixed(0)}%</p>}
              </div>
            </section>
          </div>
        )}

        {calendarMonths.length > 0 && (
          <section className={cardCls}>
            <SectionTitle title="日历热力图" hint={
              <button type="button" onClick={() => setCalendarExpanded(v => !v)} aria-expanded={calendarExpanded} aria-controls="regime-calendar"
                className="inline-flex min-h-8 items-center gap-1.5 rounded-btn border border-border px-2.5 text-xs text-secondary hover:bg-elevated">
                {calendarExpanded ? <><Rows3 className="h-3.5 w-3.5" />收起月份</> : <><LayoutGrid className="h-3.5 w-3.5" />展开全部月份</>}
              </button>
            } />
            <div ref={calendarScrollRef} id="regime-calendar" role="region" aria-label="市场环境日历" tabIndex={0}
              className={cn('regime-calendar', calendarExpanded && 'regime-calendar-expanded')}>
              {calendarMonths.map(month => (
                <div key={month.month} className="regime-calendar-month">
                  <div className="regime-calendar-month-title">
                    <span>{month.label}</span><small>均分 <strong>{month.average}</strong></small>
                  </div>
                  <div className="regime-calendar-grid regime-calendar-weekdays" aria-hidden="true">
                    {['一', '二', '三', '四', '五', '六', '日'].map(day => <span key={day}>{day}</span>)}
                  </div>
                  <div className="regime-calendar-grid">
                    {month.days.map((cell, index) => (
                      <div key={index} className="regime-calendar-day" data-trading={!!cell}
                        data-latest={!!cell && cell.date === latest?.date}
                        title={cell ? `${cell.date} · ${REGIME_STATE_LABELS[cell.state]} · 综合分 ${cell.score}` : undefined}
                        style={{
                          gridColumnStart: index === 0 ? month.firstDay + 1 : undefined,
                          '--metric-color': cell ? REGIME_STATE_COLORS[cell.state] : undefined,
                        } as CSSProperties}>{index + 1}</div>
                    ))}
                  </div>
                </div>
              ))}
            </div>
          </section>
        )}
      </div>

      {/* ── 自定义天数弹窗 ── */}
      {customOpen && (
        <CustomDaysModal
          current={typeof range === 'object' ? range.custom : 120}
          onClose={() => setCustomOpen(false)}
          onApply={(d) => { setRange({ custom: d }); setCustomOpen(false) }}
        />
      )}
    </div>
  )
}

// ── 主线过滤设置面板 ──────────────────────────────────────
// 宽基/风格标签(融资融券/沪深股通等数千成分)会霸占主线榜首。默认按成员数
// 上限过滤; 用户可调阈值并按名称屏蔽特定概念, 保存后自动重算主线。
// ST 剔除开关联动情绪周期口径 — 切换时额外触发 regime 全量重算。
function MainlineFilterPanel({ filter, onDone }: {
  filter: { min_members: number; max_members: number; blacklist: string[]; exclude_st?: boolean } | undefined
  onDone: () => Promise<void>
}) {
  const [minMembers, setMinMembers] = useState(String(filter?.min_members ?? 4))
  const [maxMembers, setMaxMembers] = useState(String(filter?.max_members ?? 600))
  const [blacklist, setBlacklist] = useState<string[]>(filter?.blacklist ?? [])
  const [excludeSt, setExcludeSt] = useState(filter?.exclude_st ?? true)
  const [input, setInput] = useState('')
  const [saving, setSaving] = useState(false)

  // 面板可能先于过滤配置查询挂载: 首次拿到真实 filter 时回填一次, 避免用户在
  // 默认值上点「保存并重算」用 4/600 覆盖真实过滤配置; 只同步首轮, 不打断编辑
  const seededRef = useRef(false)
  useEffect(() => {
    if (!filter || seededRef.current) return
    seededRef.current = true
    setMinMembers(String(filter.min_members))
    setMaxMembers(String(filter.max_members))
    setBlacklist(filter.blacklist)
    setExcludeSt(filter.exclude_st ?? true)
  }, [filter])

  const addTag = () => {
    const v = input.trim()
    if (v && !blacklist.includes(v)) setBlacklist([...blacklist, v])
    setInput('')
  }

  const save = async () => {
    setSaving(true)
    try {
      await api.mainlineFilterUpdate({
        min_members: Math.max(1, Number(minMembers) || 4),
        max_members: Math.max(50, Number(maxMembers) || 600),
        blacklist,
        exclude_st: excludeSt,
      })
      const stChanged = excludeSt !== (filter?.exclude_st ?? true)
      if (stChanged) {
        // 口径切换影响情绪周期驱动指标, 需全量重算 regime+主线(较重, 需等待)
        await api.regimeRecompute()
        toast('过滤已保存, 主线与情绪周期已全量重算', 'success')
      } else {
        await api.regimeMainlineRecompute()
        toast('过滤已保存, 主线已重算', 'success')
      }
      await onDone()
    } catch (e) {
      toast(`保存失败 · ${String((e as Error)?.message || e)}`, 'error')
    } finally {
      setSaving(false)
    }
  }

  return (
    <div className="mt-2 rounded-btn border border-border bg-base/40 p-2.5">
      <div className="flex flex-wrap items-end gap-3">
        <label className="flex flex-col gap-1">
          <span className="text-[12px] text-muted">成员数上限(过滤宽基标签)</span>
          <input type="number" min={50} max={5000} value={maxMembers}
            onChange={e => setMaxMembers(e.target.value)}
            className="h-7 w-24 rounded-input border border-border bg-base px-2 text-xs text-foreground outline-none focus:border-accent" />
        </label>
        <label className="flex flex-col gap-1">
          <span className="text-[12px] text-muted">成员数下限</span>
          <input type="number" min={1} max={200} value={minMembers}
            onChange={e => setMinMembers(e.target.value)}
            className="h-7 w-20 rounded-input border border-border bg-base px-2 text-xs text-foreground outline-none focus:border-accent" />
        </label>
        <div className="flex min-w-0 flex-1 basis-[220px] flex-col gap-1">
          <span className="text-[12px] text-muted">按名称屏蔽(回车添加)</span>
          <div className="flex items-center gap-1.5">
            <input value={input} onChange={e => setInput(e.target.value)}
              onKeyDown={e => { if (e.key === 'Enter') { e.preventDefault(); addTag() } }}
              placeholder="如: 融资融券、沪股通"
              className="h-7 min-w-0 flex-1 rounded-input border border-border bg-base px-2 text-xs text-foreground outline-none focus:border-accent" />
          </div>
          {blacklist.length > 0 && (
            <div className="mt-1 flex flex-wrap gap-1">
              {blacklist.map(b => (
                <span key={b} className="inline-flex items-center gap-1 rounded bg-accent/10 px-1.5 py-px text-[12px] text-accent">
                  {b}
                  <button type="button" aria-label={`取消屏蔽 ${b}`} onClick={() => setBlacklist(blacklist.filter(x => x !== b))} className="hover:text-foreground">
                    <X className="h-2.5 w-2.5" />
                  </button>
                </span>
              ))}
            </div>
          )}
        </div>
        <button onClick={save} disabled={saving}
          className="h-7 rounded-btn bg-accent px-3 text-xs font-medium text-white hover:bg-accent/90 disabled:opacity-50">
          {saving ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : '保存并重算'}
        </button>
      </div>
      <div className="mt-2 flex items-center gap-2 border-t border-border/60 pt-2">
        <button
          type="button"
          role="switch"
          aria-checked={excludeSt}
          aria-label="统计剔除 ST 股"
          onClick={() => setExcludeSt(v => !v)}
          className={cn(
            'relative inline-flex h-4.5 w-8 items-center rounded-full border transition-all duration-200',
            excludeSt ? 'border-accent/50 bg-accent' : 'border-border bg-elevated hover:border-muted',
          )}
        >
          <span className={cn(
            'inline-block h-3 w-3 rounded-full border border-black/5 bg-white shadow-sm transition-transform duration-200',
            excludeSt ? 'translate-x-[17px]' : 'translate-x-0.5',
          )} />
        </button>
        <span className="text-[12px] text-secondary">
          统计剔除 ST 股
          <span className="ml-1.5 text-[11px] text-muted">主线 + 情绪周期统一口径; 切换后自动全量重算(约 1-2 分钟)</span>
        </span>
      </div>
      <div className="mt-1.5 text-[11px] text-muted">
        说明: 成分股数超过上限的概念(如 融资融券~7700家/沪深股通~3300家)视为宽基/风格标签, 不参与主线排名;
        风险警示股(名称含 ST)不参与涨停梯队统计 — 主板 5% 便宜板时代曾系统性霸榜, 且 ST 是状态桶而非题材。修改后自动重算全部历史(秒级~分钟级)。
      </div>
    </div>
  )
}

// ── 自定义天数输入弹窗 ────────────────────────────────────
function CustomDaysModal({ current, onClose, onApply }: {
  current: number
  onClose: () => void
  onApply: (days: number) => void
}) {
  const [val, setVal] = useState(String(current))
  const inputRef = useRef<HTMLInputElement>(null)

  const apply = () => {
    const n = Math.max(1, Math.min(1000, Math.floor(Number(val) || 0)))
    if (Number.isNaN(n) || n < 1) {
      toast('请输入 1 ~ 1000 之间的天数', 'error')
      return
    }
    onApply(n)
  }

  return (
    <Modal onClose={onClose} ariaLabel="自定义天数" initialFocusRef={inputRef}
      panelClassName="w-[88vw] max-w-xs bg-surface border border-border rounded-card shadow-xl p-4">
      <div className="space-y-3">
        <div>
          <div className="text-xs font-medium text-foreground">自定义天数</div>
          <div className="mt-0.5 text-[12px] text-muted">范围 1 ~ 1000 个交易日</div>
        </div>
        <input
          ref={inputRef}
          type="number"
          aria-label="自定义交易日天数"
          min={1}
          max={1000}
          value={val}
          onChange={e => setVal(e.target.value)}
          onKeyDown={e => { if (e.key === 'Enter') apply() }}
          className="h-8 w-full rounded-input border border-border bg-base px-2.5 text-sm text-foreground outline-none focus:border-accent"
        />
        {/* 快捷预设 */}
        <div className="flex flex-wrap gap-1.5">
          {[60, 90, 180, 365].map(d => (
            <button key={d} onClick={() => setVal(String(d))}
              className="h-6 rounded-btn border border-border bg-base px-2 text-[12px] text-secondary hover:text-accent hover:border-accent/40 transition-colors">
              {d}天
            </button>
          ))}
        </div>
        <div className="flex justify-end gap-2 pt-1">
          <button onClick={onClose}
            className="h-7 rounded-btn px-3 text-xs text-secondary hover:text-foreground transition-colors">
            取消
          </button>
          <button onClick={apply}
            className="h-7 rounded-btn bg-accent px-3 text-xs font-medium text-white hover:bg-accent/90 transition-colors">
            应用
          </button>
        </div>
      </div>
    </Modal>
  )
}
