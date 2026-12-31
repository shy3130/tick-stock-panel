import { useState, useMemo, useEffect, useRef, useCallback, useId, memo, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { DailyResultStaleNotice } from '@/components/data/DailyDataHealthNotice'
import { motion, AnimatePresence } from 'framer-motion'
import { Play, FlaskConical, Clock, Loader2, Square, Search, Plus, X, SlidersHorizontal, BarChart3, Gauge, Zap, ListPlus, HelpCircle, ChevronRight, ChevronDown, AlertTriangle, Layers, BookmarkPlus, Download, Filter, Star, TrendingUp, CalendarRange, RefreshCw } from 'lucide-react'
import {
  api,
  type BacktestPriceBasis,
  type EtfOrders,
  type SlippageOptions,
  type StrategyBacktestResult,
  type ResearchCandidate,
  type StrategyBacktestTrade,
  type StrategyDetail,
  type StrategyParamDef,
  type ScoringDirection,
  type CustomSignalCondition,
  REGIME_STATE_LABELS,
} from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { BudgetPreview, PositionPolicyPicker, PositionResult, budgetProblem, policyProblem } from './components/PositionSettings'
import { EtfOrderSettings, validEtfOrders } from './components/EtfOrderSettings'
import { CostBreakdown, CostSettings, costProblem, validEtfTime } from './components/EtfCosts'
import { PRO_DYNAMIC_PRICE_PROVIDER, type DailySnapshotRef, type DailySnapshotScope } from '@/lib/engineJobTypes'
import { STRATEGY_SOURCE_BADGE_CLASSES, STRATEGY_SOURCE_LABELS } from '@/lib/strategyLibrary'
import { StrategyPicker } from '@/components/StrategyPicker'
import { changeUnitHint, groupParams, visibleParams } from '@/lib/strategyParams'
import { storage } from '@/lib/storage'
import { fmtPct, fmtPrice, priceColorClass } from '@/lib/format'
import { boardTag } from '@/lib/board'
import { boardTag as boardBadge } from '@/components/stock-table/primitives'
import { BUILTIN_COLUMNS } from '@/lib/watchlist-columns'
import { toNavItems } from '@/lib/listNav'
import { cnSignal } from '@/lib/signals'
import { useCustomSignalNames } from '@/lib/useCustomSignalNames'
import { SignalPicker } from '@/components/screener/SignalPicker'
import { startBacktest, stopBacktest, tryReconnect, useBacktestTask } from '@/lib/backtestTask'
import { useDataStatus, useCapabilities } from '@/lib/useSharedQueries'
import { EmptyState } from '@/components/EmptyState'
import { WarmupBadge } from '@/components/WarmupBadge'
import { DatePicker } from '@/components/DatePicker'
import { toast } from '@/components/Toast'
import { StrategyNavChart } from './charts/StrategyNavChart'
import { ReturnDistributionChart } from './charts/ReturnDistributionChart'
import { TradeKlineModal, type TradeNavSource } from './components/TradeKlineModal'
import { PicksSymbolKlineModal } from './components/PicksSymbolKlineModal'
import { SignalTriggerActions } from '@/components/signals/SignalTriggerActions'
import { ConditionEditor } from '@/components/signals/ConditionEditor'
import { WatchlistGroupMenu } from '@/components/WatchlistAddMenu'
import { ScoringEditor } from '@/components/ScoringEditor'
import { strategyResultCandidate } from './researchCandidates'
import type { EntryFilters, ExtensionEntryCondition, MarketFilterSource } from '@/lib/entryFilterTypes'
import { EntryFilterSettings } from './components/EntryFilterSettings'
import { BacktestEvidencePanel } from './components/BacktestEvidencePanel'
import { buildDailyNavItems, buildTradeKeyMap, buildTradesNavItems, type TradeNavItem } from './tradeNav'

const formatDate = (date: Date) => date.toISOString().slice(0, 10)
const monthsAgo = (months: number) => {
  const date = new Date()
  date.setMonth(date.getMonth() - months)
  return formatDate(date)
}
const TODAY = formatDate(new Date())
const THREE_MONTHS_AGO = monthsAgo(3)

type QuickRangeUnit = 'month' | 'year' | 'all'
type QuickRangeConfig = { id: string; enabled: boolean; unit: QuickRangeUnit; value: number }

const QUICK_RANGE_LIMITS = {
  month: { min: 1, max: 120 },
  year: { min: 1, max: 10 },
} as const
const DEFAULT_QUICK_RANGES: QuickRangeConfig[] = [
  { id: 'range-1', enabled: true, unit: 'month', value: 3 },
  { id: 'range-2', enabled: true, unit: 'month', value: 6 },
  { id: 'range-3', enabled: true, unit: 'year', value: 1 },
  { id: 'range-4', enabled: true, unit: 'all', value: 0 },
]
const quickRangeValue = (unit: QuickRangeUnit, value: unknown, fallback: number) => {
  if (unit === 'all') return 0
  const limits = QUICK_RANGE_LIMITS[unit]
  const num = Number(value)
  const safe = Number.isFinite(num) ? Math.round(num) : fallback
  return clamp(safe, limits.min, limits.max)
}
const normalizeQuickRange = (raw: unknown, fallback: QuickRangeConfig): QuickRangeConfig => {
  const obj = raw && typeof raw === 'object' ? raw as Partial<QuickRangeConfig> : {}
  const unit: QuickRangeUnit = obj.unit === 'month' || obj.unit === 'year' || obj.unit === 'all'
    ? obj.unit
    : fallback.unit
  const enabled = typeof obj.enabled === 'boolean' ? obj.enabled : fallback.enabled
  return { id: fallback.id, enabled, unit, value: quickRangeValue(unit, obj.value, fallback.value) }
}
const normalizeQuickRanges = (raw: unknown) => {
  const items = Array.isArray(raw) ? raw : []
  const ranges = DEFAULT_QUICK_RANGES.map((fallback, index) => {
    const byId = items.find(item => item && typeof item === 'object' && (item as { id?: unknown }).id === fallback.id)
    return normalizeQuickRange(byId ?? items[index], fallback)
  })
  return ranges.some(range => range.enabled)
    ? ranges
    : ranges.map((range, index) => index === 0 ? { ...range, enabled: true } : range)
}
const loadQuickRanges = () => normalizeQuickRanges(storage.strategyBacktestQuickRanges.get(DEFAULT_QUICK_RANGES))
const quickRangeMonths = (range: QuickRangeConfig) => range.unit === 'year' ? range.value * 12 : range.value
const quickRangeLabel = (range: QuickRangeConfig) => range.unit === 'all'
  ? '全部'
  : range.unit === 'year'
    ? `${range.value}年`
    : `${range.value}个月`
const quickRangeTitle = (range: QuickRangeConfig) => range.unit === 'all'
  ? '全部历史'
  : range.unit === 'year'
    ? `近 ${range.value} 年`
    : `近 ${range.value} 个月`

const INPUT_CLS = `w-full px-2.5 py-1.5 rounded-input bg-surface border border-border text-xs
  focus:outline-none focus:border-accent transition-colors duration-150 ease-smooth`

/** 成交时序说明 — 黄色问号图标, 点击弹出气泡。
 * 用 fixed 定位脱离父容器 overflow 裁剪(左侧表单是 overflow-y-auto, absolute 气泡会被裁)。 */
function FillRuleHint() {
  const [open, setOpen] = useState(false)
  const [pos, setPos] = useState<{ top: number; left: number } | null>(null)
  const iconRef = useRef<HTMLButtonElement>(null)

  const handleOpen = () => {
    if (!open && iconRef.current) {
      const r = iconRef.current.getBoundingClientRect()
      setPos({ top: r.bottom + 4, left: r.left })
    }
    setOpen(v => !v)
  }

  // 气泡宽度 256px(w-64), 若右侧超出视口则向左对齐
  const bubbleLeft = pos ? Math.min(pos.left, window.innerWidth - 256 - 8) : 0

  return (
    <div className="relative inline-flex items-center">
      <button
        ref={iconRef}
        type="button"
        onClick={handleOpen}
        aria-label="查看成交时序说明"
        aria-expanded={open}
        title="查看成交时序说明"
        className="inline-flex h-3.5 w-3.5 items-center justify-center text-yellow-500/80 transition-colors hover:text-yellow-500"
      >
        <HelpCircle className="h-3.5 w-3.5" />
      </button>
      <AnimatePresence>
        {open && pos && (
          <>
            <div className="fixed inset-0 z-40" onClick={() => setOpen(false)} />
            <motion.div
              initial={{ opacity: 0, y: -4, scale: 0.95 }}
              animate={{ opacity: 1, y: 0, scale: 1 }}
              exit={{ opacity: 0, y: -4, scale: 0.95 }}
              transition={{ duration: 0.15 }}
              style={{ top: pos.top, left: bubbleLeft }}
              className="fixed z-50 w-64 bg-surface border border-border rounded-md shadow-xl p-3 text-[11px] text-secondary leading-relaxed"
              onClick={e => e.stopPropagation()}
            >
              <div className="font-medium text-foreground mb-1.5">成交时序说明</div>
              <div className="space-y-1">
                <div><b className="text-foreground">建仓口径</b>和<b className="text-foreground">清仓口径</b>分别控制买卖信号出现后的成交时点。</div>
                <div><b className="text-foreground">信号日收盘</b>仅适用于收盘前可确认的信号；收盘后确认的信号应选择<b className="text-foreground">次日开盘</b>。</div>
                <div><b className="text-foreground">信号触发卖出</b>仅在分钟成交开启且卖出信号支持分钟回放时可用；分钟收盘确认后按下一分钟开盘成交。</div>
                <div>买卖信号由<b className="text-foreground">策略触发器</b>决定，这里只控制信号出现后的成交时点。</div>
              </div>
            </motion.div>
          </>
        )}
      </AnimatePresence>
    </div>
  )
}

const SRC_MAP = STRATEGY_SOURCE_LABELS
const TRADE_PAGE_SIZE_OPTIONS = [10, 20, 30, 50, 100]
const BADGE_CLS_MAP = STRATEGY_SOURCE_BADGE_CLASSES
const FIELD_LABEL: Record<string, string> = {}
for (const c of BUILTIN_COLUMNS) {
  if (c.source.type === 'builtin') FIELD_LABEL[c.source.key] = c.label
}
Object.assign(FIELD_LABEL, {
  change_pct: '涨跌幅', consecutive_limit_ups: '连板',
  momentum_60d: '60D动量', turnover_rate: '换手率',
  rsi_14: 'RSI14', rsi_6: 'RSI6', rsi_24: 'RSI24',
  vol_ratio_5d: '量比', vol_ratio_20d: '20日量比',
  macd_dif: 'MACD-DIF', macd_dea: 'MACD-DEA', macd_hist: 'MACD柱',
  boll_upper: '布林上轨', boll_lower: '布林下轨',
  ma20_bias: 'MA20乖离率',
})
const BOARD_OPTIONS = ['沪主板', '深主板', '创业板', '科创板', '北交所']
// 与策略编辑器「基础参数」对齐 (engine._basic_filter_expr 支持的全部数值界),
// 每项 min~max 成对, 面板可见即可改, 避免策略里已生效的界在回测侧不可见。
const BASIC_FILTER_RANGES = [
  { minKey: 'price_min', maxKey: 'price_max', label: '价格', unit: '元', step: '1' },
  { minKey: 'float_cap_min', maxKey: 'float_cap_max', label: '流通市值', unit: '亿', scale: 1e8, step: '5' },
  { minKey: 'market_cap_min', maxKey: 'market_cap_max', label: '总市值', unit: '亿', scale: 1e8, step: '5' },
  { minKey: 'amount_min', maxKey: 'amount_max', label: '成交额', unit: '亿', scale: 1e8, step: '0.5' },
  { minKey: 'turnover_min', maxKey: 'turnover_max', label: '换手率', unit: '%', step: '0.5' },
]
// 高级设置分区 — 与策略设置弹窗 (StrategySettingsDialog) 同一信息架构:
// 策略条件、策略权重、风控触发、回测范围。
// 回测抽屉编辑的是本次回测的 overrides, 策略弹窗编辑的是策略定义; 字段与口径两边一致。
type AdvancedSettingsTab = 'conditions' | 'scoring' | 'trading' | 'range'
const ADVANCED_TABS: { id: AdvancedSettingsTab; label: string; icon: typeof Filter }[] = [
  { id: 'conditions', label: '策略条件', icon: Filter },
  { id: 'scoring', label: '策略权重', icon: Star },
  { id: 'trading', label: '风控触发', icon: TrendingUp },
  { id: 'range', label: '回测范围', icon: CalendarRange },
]
const toSignalId = (sig: string) => (sig.startsWith('signal_') || sig.startsWith('csg_')) ? sig : `signal_${sig}`

/** 环境数据缺口的一键补算入口: 补算区间后自动重跑回测 */
function RegimeRecomputeButton({ from, to, pending, onClick }: {
  from: string
  to?: string
  pending: boolean
  onClick: () => void
}) {
  return (
    <div className="mt-2 flex flex-wrap items-center gap-2">
      <button
        onClick={onClick}
        disabled={pending}
        className="inline-flex items-center gap-1.5 rounded-btn border border-accent/30 bg-accent/10 px-2.5 py-1 text-[11px] font-medium text-accent transition-colors hover:bg-accent/15 disabled:cursor-not-allowed disabled:opacity-50"
      >
        {pending ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Zap className="h-3.5 w-3.5" />}
        {pending ? '补算环境数据中…' : '补算环境数据并重跑'}
      </button>
      <span className="text-[10px] text-secondary">
        将补算 {from} ~ {to || '今天'} 的市场环境数据，完成后自动重跑本次回测
      </span>
    </div>
  )
}

const numOrNull = (v: string) => v === '' || Number.isNaN(Number(v)) ? null : Number(v)
const clamp = (v: number, min?: number, max?: number) => {
  let next = v
  if (min != null) next = Math.max(next, min)
  if (max != null) next = Math.min(next, max)
  return next
}
// 截断浮点长尾(如 0.07*100=7.000000000000001 → 7)。用于百分比派生显示。
const round4 = (v: number) => Math.round(v * 10000) / 10000

/**
 * 数字输入框 — 解决"删除即跳最小值"问题。
 * 受控 input 的 onChange 立即 clamp 会让用户键入低于 min 的中间值时被钳到 min,
 * 无法平滑输入/删除重输。本组件: 输入时只更新文本草稿(不钳制), 失焦时才校正到 [min,max]。
 */
function NumberField({ value, onChange, min, max, step, className, placeholder }:
{
  value: number | null
  onChange: (v: number | null) => void
  min?: number
  max?: number
  step?: number
  className?: string
  placeholder?: string
}) {
  // 文本草稿: null 表示与外部 value 同步(无未提交编辑); 非 null 表示用户正在输入
  const [draft, setDraft] = useState<string | null>(null)
  // 显示值: 有草稿用草稿, 否则用外部 value (null 显示空)
  const display = draft !== null ? draft : (value == null ? '' : String(value))
  return (
    <input
      type="number"
      value={display}
      min={min}
      max={max}
      step={step}
      placeholder={placeholder}
      onChange={e => {
        // 输入时只更新草稿 + 把原始数字推给父级(不钳制), 让用户自由编辑
        setDraft(e.target.value)
        onChange(numOrNull(e.target.value))
      }}
      onBlur={() => {
        // 失焦时校正: 空值保持 null; 否则钳制到 [min,max]
        const n = numOrNull(draft ?? '')
        if (n != null && (min != null || max != null)) {
          const clamped = clamp(n, min, max)
          if (clamped !== n) onChange(clamped)
        }
        setDraft(null) // 清除草稿, 回到外部 value 同步
      }}
      className={className}
    />
  )
}
const strategyDefaultParams = (detail: StrategyDetail) => {
  const values: Record<string, any> = { ...detail.params_defaults }
  detail.params.forEach(p => {
    if (!(p.id in values)) values[p.id] = p.default
  })
  return values
}
const mergeStrategyParams = (detail: StrategyDetail, values?: Record<string, any> | null) => ({
  ...strategyDefaultParams(detail),
  ...(values ?? {}),
})
const normalizeStrategyOverrides = (detail: StrategyDetail, values?: Record<string, any> | null) => {
  const next = { ...(values ?? {}) }
  const savedScoring = next.scoring && typeof next.scoring === 'object' ? next.scoring : {}
  next.scoring = next.scoring_replace === true
    ? { ...savedScoring }
    : { ...detail.scoring, ...savedScoring }
  next.scoring_directions = {
    ...(detail.scoring_directions ?? {}),
    ...(next.scoring_directions ?? {}),
  }
  next.scoring_replace = true
  if (detail.execution_backend === 'matrix_native') {
    // MatrixStrategy.compute_signals() owns entry/exit formulas. Remove both
    // current and legacy persisted column overrides before any request.
    delete next.entry_signals
    delete next.exit_signals
  }
  // 叠加条件: 旧 localStorage 草稿没有该键时回填策略当前配置,
  // 保证策略页改了叠加条件后回测至少按新配置跑 (签名变化会整体重载草稿)。
  if (next.overlay_filter === undefined) next.overlay_filter = detail.overlay_filter ?? []
  if (detail.minute_entry === 'next_minute_limit' && next.max_hold_days == null) {
    next.max_hold_days = detail.max_hold_days
  }
  if (next.hold_limit_up === undefined) next.hold_limit_up = Boolean(detail.hold_limit_up)
  if (next.take_profit_mode === undefined) next.take_profit_mode = detail.take_profit_mode === 'close' ? 'close' : 'intraday'
  return next
}
const buildDefaultOverrides = (detail: StrategyDetail) => normalizeStrategyOverrides(detail, {
  basic_filter: { ...detail.basic_filter },
  entry_signals: detail.entry_signals.map(toSignalId),
  exit_signals: detail.exit_signals.map(toSignalId),
  scoring: { ...detail.scoring },
  scoring_directions: { ...(detail.scoring_directions ?? {}) },
  scoring_replace: true,
  overlay_filter: detail.overlay_filter ?? [],
  stop_loss: detail.stop_loss,
  take_profit: detail.take_profit,
  hold_limit_up: Boolean(detail.hold_limit_up),
  take_profit_mode: detail.take_profit_mode === 'close' ? 'close' : 'intraday',
  trailing_stop: detail.trailing_stop,
  trailing_take_profit_activate: detail.trailing_take_profit_activate,
  trailing_take_profit_drawdown: detail.trailing_take_profit_drawdown,
  score_min: null,
  score_max: null,
  max_hold_days: detail.max_hold_days,
})

const strategyBacktestConfigSignature = (detail: StrategyDetail) => JSON.stringify({
  execution_backend: detail.execution_backend,
  basic_filter: detail.basic_filter,
  params: detail.params,
  params_defaults: detail.params_defaults,
  scoring: detail.scoring,
  scoring_directions: detail.scoring_directions,
  entry_signals: detail.entry_signals,
  exit_signals: detail.exit_signals,
  overlay_filter: detail.overlay_filter ?? [],
  stop_loss: detail.stop_loss,
  take_profit: detail.take_profit,
  hold_limit_up: Boolean(detail.hold_limit_up),
  take_profit_mode: detail.take_profit_mode === 'close' ? 'close' : 'intraday',
  trailing_stop: detail.trailing_stop,
  trailing_take_profit_activate: detail.trailing_take_profit_activate,
  trailing_take_profit_drawdown: detail.trailing_take_profit_drawdown,
  max_hold_days: detail.max_hold_days,
})

const fmtMoney = (v: number | null | undefined) => {
  if (v == null || Number.isNaN(v)) return '—'
  return v.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}

const fmtSignedMoney = (v: number | null | undefined) => {
  if (v == null || Number.isNaN(v)) return '—'
  const sign = v > 0 ? '+' : ''
  return `${sign}${fmtMoney(v)}`
}

const fmtShares = (v: number | null | undefined) => {
  if (v == null || Number.isNaN(v)) return '—'
  return v.toLocaleString('zh-CN', { maximumFractionDigits: 0 })
}

const fmtLots = (v: number | null | undefined) => {
  if (v == null || Number.isNaN(v)) return '—'
  return v.toLocaleString('zh-CN', { maximumFractionDigits: 2 })
}

const statValueColor = (v: number | null | undefined) => {
  // 中性值继承页面前景色 (亮暗主题都可读), 不再写死近白色
  if (v == null || Number.isNaN(v) || v === 0) return 'inherit'
  return v > 0 ? '#f87171' : '#34d399'
}

/** 信号 ID → 可读名称映射 (内置 + 自定义), 供交易记录显示具体触发信号。 */
const useSignalNames = useCustomSignalNames

function ExitReasonBadge({ reason, signalId, signalNames }: { reason: string; signalId?: string | null; signalNames?: Record<string, string> }) {
  const config: Record<string, { label: string; cls: string }> = {
    signal: { label: '信号', cls: 'bg-accent/10 text-accent border-accent/30' },
    stop_loss: { label: '止损', cls: 'bg-red-500/10 text-red-400 border-red-500/30' },
    take_profit: { label: '止盈', cls: 'bg-emerald-500/10 text-emerald-400 border-emerald-500/30' },
    trailing_stop: { label: '移损', cls: 'bg-orange-500/10 text-orange-400 border-orange-500/30' },
    trailing_take_profit: { label: '回撤止盈', cls: 'bg-emerald-500/10 text-emerald-400 border-emerald-500/30' },
    etf_timed: { label: '定时离场', cls: 'bg-sky-400/10 text-sky-400 border-sky-400/30' },
    max_hold: { label: '超期', cls: 'bg-amber-400/10 text-amber-400 border-amber-400/30' },
    pending_exit: { label: '待卖', cls: 'bg-orange-400/10 text-orange-400 border-orange-400/30' },
    end: { label: '期末', cls: 'bg-secondary/10 text-secondary border-border' },
  }
  const c = config[reason] ?? { label: reason, cls: 'bg-elevated text-muted border-border' }
  // 信号类退出且能解析出具体信号名时, 显示具体信号而非笼统的"信号"
  const specific = reason === 'signal' && signalId ? cnSignal(signalId, signalNames) : null
  return (
    <span className={`text-[10px] px-1.5 py-0.5 rounded border ${c.cls} ${specific ? 'max-w-[7rem] truncate' : ''}`} title={specific ?? c.label}>
      {specific ?? c.label}
    </span>
  )
}

type DailyTradeRow = {
  date: string
  buys: StrategyBacktestTrade[]
  sells: StrategyBacktestTrade[]
  buyValue: number
  sellValue: number
  realizedPnl: number
  cumulativePnl: number
}

function fmtPositionPct(v: number | null | undefined, digits = 2): string {
  if (v == null || Number.isNaN(v)) return '—'
  return `${(Math.abs(v) * 100).toFixed(digits)}%`
}

function fmtScore(v: number | null | undefined): string {
  if (v == null || Number.isNaN(Number(v))) return '—'
  return Number(v).toFixed(1)
}

function DailyTradeChip({ trade, etf, side, strategyName, onClick, signalNames, active }: { trade: StrategyBacktestTrade; etf?: boolean; side: 'buy' | 'sell'; strategyName?: string; onClick?: () => void; signalNames?: Record<string, string>; active?: boolean }) {
  const isBuy = side === 'buy'
  const tag = trade.sell_lag_sessions == null ? boardTag(trade.symbol) : `T+${trade.sell_lag_sessions}`
  const lots = !isBuy && trade.exit_shares != null ? trade.exit_shares / 100 : trade.lots
  const price = isBuy ? trade.entry_price : trade.exit_price
  const amount = isBuy ? trade.entry_value : trade.exit_value
  const pnlColor = priceColorClass(trade.pnl_amount ?? trade.pnl_pct)
  const footerColor = isBuy ? 'text-secondary' : pnlColor
  const footerText = `仓位 ${fmtPositionPct(trade.position_pct, 2)}`
  const scoreText = fmtScore(trade.entry_score)
  const buyStrategy = strategyName || '策略'

  return (
    <button type="button" onClick={onClick} className={`inline-flex ${isBuy ? 'w-[14.5rem]' : 'w-[14.5rem]'} flex-col gap-0.5 rounded-btn border px-1.5 py-1 text-left text-[11px] leading-4 transition-colors hover:border-accent/45 hover:bg-elevated/60 focus:outline-none focus:ring-1 focus:ring-accent/40 ${
      isBuy ? 'border-accent/25 bg-accent/5' : 'border-border/70 bg-base/45'
    } ${active ? 'ring-2 ring-accent/60' : ''}`}>
      <span className="flex items-center gap-1">
        <span className={`shrink-0 rounded px-1 py-px text-[9px] font-medium ${
          isBuy ? 'bg-accent/15 text-accent' : 'bg-elevated text-secondary'
        }`}>
          {isBuy ? '买' : '卖'}
        </span>
        <span className="min-w-0 flex-1 truncate text-foreground">{trade.name || trade.symbol}</span>
        {tag && <span className={`shrink-0 rounded px-1 text-[9px] font-medium ${isBuy ? 'bg-accent/20 text-accent' : 'bg-elevated text-secondary'}`}>{tag}</span>}
      </span>
      <span className="flex items-center justify-between gap-2 text-muted">
        <span className="min-w-0 truncate">
          <span className="font-mono">{trade.symbol}</span>
          <span className="mx-1">·</span>
          <span className="num">{fmtLots(lots)}手</span>
        </span>
        {isBuy ? (
          <span className="num shrink-0 text-secondary">{fmtPrice(price, etf || trade.sell_lag_sessions != null ? 3 : 2)}</span>
        ) : (
          <span className="flex shrink-0 items-center gap-1.5">
            <span className="num text-secondary">{fmtPrice(price, etf || trade.sell_lag_sessions != null ? 3 : 2)}</span>
            <ExitReasonBadge reason={trade.exit_reason} signalId={trade.exit_signal_id} signalNames={signalNames} />
          </span>
        )}
      </span>
      {isBuy ? (
        <>
          <span className="flex items-center justify-between gap-2">
            <span className="min-w-0 truncate text-muted" title={buyStrategy}>策略 {buyStrategy}</span>
            <span className="shrink-0 rounded border border-accent/25 bg-accent/10 px-1.5 py-px font-mono text-[10px] text-accent">
              评分 {scoreText}
            </span>
          </span>
          <span className="flex items-center justify-between gap-2">
            <span className="num font-medium text-foreground">{fmtMoney(amount)}</span>
            <span className={`min-w-0 truncate text-right num ${footerColor}`}>{footerText}</span>
          </span>
        </>
      ) : (
        <>
          <span className="flex items-center justify-between gap-2">
            <span className="text-muted">卖出</span>
            <span className="num font-medium text-foreground">{fmtMoney(amount)}</span>
          </span>
          <span className="flex items-center justify-between gap-2">
            <span className="text-muted">盈亏</span>
            <span className={`flex shrink-0 items-center gap-1.5 text-right num font-medium ${pnlColor}`}>
              <span>{fmtSignedMoney(trade.pnl_amount)}</span>
              <span className="text-muted/40">/</span>
              <span>{fmtPct(trade.pnl_pct)}</span>
            </span>
          </span>
        </>
      )}
    </button>
  )
}

function TradeLegCell({ trade, etf, side, signalNames }: { trade: StrategyBacktestTrade; etf?: boolean; side: 'buy' | 'sell'; signalNames?: Record<string, string> }) {
  const isBuy = side === 'buy'
  // 分钟策略入场携带 "YYYY-MM-DD HH:MM" (盘中触发分钟); 日线口径为纯日期
  const raw = String(isBuy ? trade.entry_date : trade.exit_date)
  const date = raw.slice(0, 10)
  const minuteTime = raw.length > 10 ? raw.slice(11, 16) : ''
  const signalDate = String(isBuy ? trade.entry_signal_date ?? '' : trade.exit_signal_date ?? '').slice(0, 10)
  const fills = isBuy ? trade.entry_fills : trade.exit_fills
  const limit = isBuy ? trade.entry_limit_price : trade.exit_limit_price
  const price = isBuy ? trade.entry_price : trade.exit_price
  const amount = isBuy ? trade.entry_value : trade.exit_value
  const signalId = isBuy ? trade.entry_signal_id : trade.exit_signal_id
  const signalLabel = signalId ? cnSignal(signalId, signalNames) : null
  const signalMinute = isBuy ? trade.entry_signal_time : trade.exit_signal_time
  const signalDateLabel = isBuy || trade.exit_reason === 'signal' ? '信号' : '触发'

  return (
    <div className="min-w-[8.25rem] rounded-btn border border-border/60 bg-base/35 px-2 py-1 text-xs leading-4">
      <div className="flex items-center justify-between gap-2">
        <span className="font-mono text-secondary">
          成交 {date}
          {minuteTime && (
            <span className="ml-1 rounded border border-sky-500/30 bg-sky-500/10 px-1 py-px text-[9px] font-medium text-sky-400">{minuteTime}</span>
          )}
        </span>
        <span className={`rounded px-1.5 py-px text-[10px] font-medium ${
          isBuy ? 'bg-accent/15 text-accent' : 'bg-elevated text-secondary'
        }`}>
          {isBuy ? '买' : '卖'}
        </span>
      </div>
      <div className="mt-0.5 flex items-center justify-between gap-2">
        <span className="num text-foreground">{fmtPrice(price, etf || trade.sell_lag_sessions != null ? 3 : 2)}</span>
        <span className="num font-medium text-foreground">{fmtMoney(amount)}</span>
      </div>
      {signalLabel && (
        <div className="mt-0.5 text-[10px] text-accent/80 truncate" title={signalLabel}>{signalLabel}</div>
      )}
      {limit != null && <div className="mt-0.5 text-[10px] text-secondary">限价 {fmtPrice(limit, 3)}</div>}
      {!isBuy && !!trade.dividend_amount && <div className="text-[10px] text-secondary">含红利 {fmtMoney(trade.dividend_amount)}</div>}
      {!isBuy && trade.exit_shares != null && trade.exit_shares !== trade.shares && (
        <div className="text-[10px] text-secondary">折算后卖出 {trade.exit_shares} 份</div>
      )}
      {fills && (fills.length > 1 || fills[0]?.queue_ahead != null || fills[0]?.slippage != null) && (
        <details className="mt-1 text-[10px] text-secondary" onClick={e => e.stopPropagation()}>
          <summary className="cursor-pointer text-accent">{fills.length === 1 ? '成交明细' : `分 ${fills.length} 笔${isBuy ? '买入' : '卖出'}`}</summary>
          {fills.map(f => <div className="num whitespace-nowrap" key={f.date + f.time}>
            {f.date.slice(5)} {f.time} · {f.shares} {trade.sell_lag_sessions != null ? '份' : '股'} × {fmtPrice(f.price, etf || trade.sell_lag_sessions != null ? 3 : 2)}
            {f.limit_price != null && <div>限价 {fmtPrice(f.limit_price, 3)}{f.queue_ahead != null && ` · 前方 ${f.queue_ahead} 份`}</div>}
            {f.depth_at && <div>盘口 {f.depth_at.slice(11)}</div>}
            {f.slippage != null && <div>原价 {fmtPrice(f.reference_price, 3)} · 滑点 {fmtMoney(f.slippage)} · 佣金 {fmtMoney(f.fee)}</div>}
          </div>)}
        </details>
      )}
      {signalDate && (
        <div className="mt-0.5 text-[10px] text-muted">{signalDateLabel} {signalDate} {signalMinute}</div>
      )}
    </div>
  )
}

function fmtDuration(ms: number): string {
  const s = ms / 1000
  if (s < 1) return `${ms.toFixed(0)}ms`
  if (s < 60) return `${s.toFixed(1)}秒`
  const m = Math.floor(s / 60)
  const rest = Math.round(s % 60)
  return `${m}分${rest}秒`
}

/** CSV 字段转义: 含逗号/引号/换行的字段加引号并翻倍内部引号 */
function csvEsc(v: string | number | null | undefined): string {
  const s = v == null ? '' : String(v)
  return /[",\n\r]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s
}

const METRIC_HELP = {
  avgReturn: {
    title: '平均收益',
    description: '所有已执行候选交易收益率的算术平均值。',
    note: '容易受极端盈亏影响，建议与中位数一起看。',
  },
  medianReturn: {
    title: '中位数收益',
    description: '将每笔收益排序后位于中间的值。',
    note: '比平均收益更不容易被少数极端样本扭曲。',
  },
  winRate: {
    title: '胜率',
    description: '盈利交易数占已完成交易数的比例。',
    note: '胜率高不代表总收益一定高，还需结合盈亏比。',
  },
  profitFactor: {
    title: '盈亏比',
    description: '平均盈利幅度 ÷ 平均亏损幅度的绝对值。',
    note: '大于 1 表示平均单笔盈利大于平均单笔亏损。',
  },
  totalReturn: {
    title: '总收益',
    description: '回测期末权益相对初始资金的累计收益率。',
    note: '已反映成交费用、滑点和约束；全量模式按每日在持候选等权盯市净值累计。',
  },
  annualReturn: {
    title: '年化收益',
    description: '将回测期总收益按复利折算为一年的收益率。',
    note: '短周期回测的年化结果可能被明显放大。',
  },
  benchmarkReturn: {
    title: '同期上证',
    description: '同一回测区间内上证指数的累计收益率。',
    note: '用于判断策略表现是否主要来自市场整体涨跌。',
  },
  excessReturn: {
    title: '超额收益',
    description: '策略总收益率减去同期上证指数收益率。',
    note: '正值表示跑赢基准，负值表示跑输基准。',
  },
  alpha: {
    title: '年化 Alpha',
    description: '将策略日收益对上证指数日收益做线性回归，截距乘以 252，无风险利率取 0。',
    note: '交易日不齐、日收益样本少于两个或基准日收益无波动时无法计算。短期结果可能波动较大。',
  },
  sharpe: {
    title: '夏普比率 (Sharpe Ratio)',
    description: '收益序列的平均收益 ÷ 总波动，并按 252 期年化。',
    note: '数值越高，单位波动获得的收益越多；小样本时仅供参考。',
  },
  sortino: {
    title: '索提诺比率 (Sortino Ratio)',
    description: '收益序列的平均收益 ÷ 下行偏差，并按 252 期年化。',
    note: '只惩罚负收益波动，不将向上波动视为风险。',
  },
  maxDrawdown: {
    title: '最大回撤',
    description: '回测权益从历史高点到随后最低点的最大跌幅。',
    note: '越接近 0 通常代表历史资金回撤越小。',
  },
  mcDrawdown: {
    title: '蒙卡回撤 (中位/95%)',
    description: '对交易收益有放回重抽样 1000 次, 各算最大回撤: 中位值 = 典型运气下的回撤, 95% 边界 = 偏悲观的压力边界。',
    note: '中位值用于和实际最大回撤对照判断序列运气; 资金管理按 95% 边界准备。交易数多时两者可能同时逼近 -100%, 参考价值下降。',
  },
  tradeCount: {
    title: '交易数',
    description: '回测期内已完成建仓和清仓的交易笔数。',
    note: '样本越少，胜率和风险指标的稳定性越低。',
  },
  avgDuration: {
    title: '平均持仓',
    description: '所有已完成交易的平均持仓天数。',
    note: '全量模式下每个候选独立执行后再汇总。',
  },
  finalEquity: {
    title: '最终权益',
    description: '回测结束时账户现金与持仓市值的合计。',
    note: '已反映成交费用、滑点和仓位约束。',
  },
} as const

type MetricHelpKey = keyof typeof METRIC_HELP

function MetricLabel({ label, metric }: { label: string; metric: MetricHelpKey }) {
  const [open, setOpen] = useState(false)
  const [alignRight, setAlignRight] = useState(false)
  const ref = useRef<HTMLSpanElement>(null)
  const help = METRIC_HELP[metric]
  useEffect(() => {
    if (!open) return
    const onClick = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false)
    }
    document.addEventListener('mousedown', onClick)
    return () => document.removeEventListener('mousedown', onClick)
  }, [open])
  const toggle = () => {
    if (!open && ref.current) {
      const rect = ref.current.getBoundingClientRect()
      setAlignRight(rect.left + 240 > window.innerWidth)
    }
    setOpen(o => !o)
  }
  return (
    <span className="relative inline-flex items-center gap-1" ref={ref}>
      {label}
      <button
        type="button"
        onClick={toggle}
        aria-label={`查看${label}说明`}
        aria-expanded={open}
        title={`查看${label}说明`}
        className="inline-flex h-3.5 w-3.5 items-center justify-center text-muted transition-colors hover:text-accent"
      >
        <HelpCircle className="h-3.5 w-3.5" />
      </button>
      {open && (
        <span className={`absolute top-full z-50 mt-1.5 w-60 max-w-[calc(100vw-1.5rem)] rounded-lg border border-border bg-elevated px-3 py-2.5 text-[11px] leading-relaxed text-secondary shadow-xl ${alignRight ? 'right-0' : 'left-0'}`}>
          <span className="block font-medium text-foreground">{help.title}</span>
          <span className="mt-1 block">{help.description}</span>
          <span className="mt-0.5 block text-warning">{help.note}</span>
        </span>
      )}
    </span>
  )
}

function Stat({ label, value, color, featured = false }: { label: ReactNode; value: string; color?: string; featured?: boolean }) {
  // 长值 (如蒙卡回撤双值) 降一档字号, 保证单行不撑高卡片
  const compact = value.length > 12
  return (
    <div className={`min-w-0 rounded-btn border transition-colors ${
      featured
        ? 'border-border/80 bg-base/55 px-3.5 py-2.5'
        : 'border-border/50 bg-elevated/50 px-3 py-2'
    }`}>
      <div className="text-[11px] text-secondary">{label}</div>
      <div
        className={`mt-1 break-words font-mono font-semibold leading-tight tracking-tight num ${
          featured
            ? (compact ? 'text-base xl:text-lg' : 'text-lg xl:text-[22px] xl:leading-7')
            : (compact ? 'text-xs xl:text-sm' : 'text-sm xl:text-[15px] xl:leading-5')
        }`}
        style={{ color: color ?? 'inherit' }}
        title={value}
      >
        {value}
      </div>
    </div>
  )
}

function ConfigSection({ title, hint, actions, children }: { title: string; hint?: ReactNode; actions?: ReactNode; children: ReactNode }) {
  return (
    <div className="rounded-btn border border-border bg-surface/70 p-3">
      <div className="flex items-start justify-between gap-3">
        <div className="text-xs font-medium text-foreground">
          {title}
          {hint && <span className="ml-1 text-[10px] font-normal text-muted">{hint}</span>}
        </div>
        {actions && <div className="flex shrink-0 items-center gap-1">{actions}</div>}
      </div>
      <div className="mt-3 space-y-2">{children}</div>
    </div>
  )
}


// memo: 单参数修改只重渲本行 (父组件需传稳定回调, 否则 memo 失效)
const StrategyParamInput = memo(function StrategyParamInput({ param, value, onChange, onApplyValues }: {
  param: StrategyParamDef
  value: any
  onChange: (pid: string, value: any) => void
  /** select 带 option_applies 时, 选中某选项需批量应用一组参数值 (如标的池预设) */
  onApplyValues?: (values: Record<string, any>) => void
}) {
  if (param.type === 'bool') {
    const checked = value === true || value === 'true' || value === 'True' || value === true
    return (
      <label className="block">
        <span className="mb-1 block text-[11px] text-secondary">{param.label}</span>
        <button
          type="button"
          onClick={() => onChange(param.id, !checked)}
          className={`relative inline-flex h-5 w-9 items-center rounded-full transition-colors duration-200 cursor-pointer ${
            checked ? 'bg-accent shadow-[0_0_6px_rgba(59,130,246,0.3)]' : 'bg-elevated'
          }`}
          aria-pressed={checked}
        >
          <span className={`inline-block h-4 w-4 rounded-full bg-white shadow-sm transition-transform duration-200 ${
            checked ? 'translate-x-[18px]' : 'translate-x-0.5'
          }`} />
        </button>
      </label>
    )
  }
  if (param.type === 'select') {
    // 标准口径是字符串数组; 旧策略可能给 {label, value}, 归一化后再渲染
    const options = (param.options ?? []).map(o => {
      if (o && typeof o === 'object') {
        const v = String(o.value ?? o.label ?? '')
        return { value: v, label: String(o.label ?? v) }
      }
      return { value: String(o), label: String(o) }
    })
    return (
      <label className="block">
        <span className="mb-1 block text-[11px] text-secondary">{param.label}</span>
        <select
          value={value ?? param.default}
          onChange={e => {
            const v = e.target.value
            const applies = param.option_applies?.[v]
            if (applies && onApplyValues) {
              onApplyValues({ [param.id]: v, ...applies })
              // 预设会覆盖其他参数的当前值, 显式提示避免静默改动
              toast(`已应用预设「${v}」，覆盖 ${Object.keys(applies).length} 个参数`, 'success')
            } else onChange(param.id, v)
          }}
          className={INPUT_CLS}
        >
          {options.map(opt => <option key={opt.value} value={opt.value}>{opt.label}</option>)}
        </select>
      </label>
    )
  }
  if (param.type === 'string') {
    return (
      <label className="block">
        <span className="mb-1 block text-[11px] text-secondary">{param.label}</span>
        <input
          type="text"
          value={value ?? param.default ?? ''}
          onChange={e => onChange(param.id, e.target.value)}
          className={INPUT_CLS}
        />
      </label>
    )
  }
  return (
    <label className="block">
      <span className="mb-1 block text-[11px] text-secondary">{param.label}</span>
      {changeUnitHint(param, value) && <span className="block text-[11px] text-secondary">{changeUnitHint(param, value)}</span>}
      <NumberField
        value={value == null || value === '' ? null : Number(value)}
        min={param.min}
        max={param.max}
        step={param.step ?? (param.type === 'int' ? 1 : 0.01)}
        onChange={n => onChange(param.id, n == null ? '' : (param.type === 'int' ? Math.round(n) : n))}
        className={INPUT_CLS}
      />
    </label>
  )
})

function StockPoolPicker({ value, onChange, assetType = 'stock' }: { value: string; onChange: (value: string) => void; assetType?: 'stock' | 'etf' }) {
  const symbols = useMemo(() => value.split(',').map(s => s.trim()).filter(Boolean), [value])
  const [query, setQuery] = useState('')
  const [open, setOpen] = useState(false)
  const [symbolNames, setSymbolNames] = useState<Record<string, string>>({})
  const ref = useRef<HTMLDivElement>(null)
  const searchAssetTypes = assetType
  const search = useQuery({
    queryKey: QK.instrumentSearch(query, searchAssetTypes),
    queryFn: () => api.instrumentSearch(query, 20, searchAssetTypes),
    enabled: query.trim().length > 0,
    staleTime: 30_000,
  })
  const results = search.data?.results ?? []
  // 自选列表 — 供「从自选导入」一键填入回测范围
  const watchlist = useQuery({
    queryKey: QK.watchlist,
    queryFn: () => api.watchlistList(),
    staleTime: 30_000,
  })
  const watchlistEntries = useMemo(
    () => (watchlist.data?.symbols ?? []).filter(item => (item.asset_type ?? 'stock') === assetType),
    [watchlist.data, assetType],
  )
  const watchlistCounts = useMemo(() => {
    // 多组并存: 一股计入每个所属分组
    const counts: Record<string, number> = { ungrouped: 0 }
    for (const entry of watchlistEntries) {
      const gids = entry.group_ids ?? []
      if (gids.length === 0) counts.ungrouped += 1
      else for (const gid of gids) counts[gid] = (counts[gid] ?? 0) + 1
    }
    return counts
  }, [watchlistEntries])

  useEffect(() => {
    if (results.length === 0) return
    setSymbolNames(prev => {
      const next = { ...prev }
      results.forEach(r => {
        if (r.name) next[r.symbol] = r.name
      })
      return next
    })
  }, [results])

  useEffect(() => {
    const onClick = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false)
    }
    document.addEventListener('mousedown', onClick)
    return () => document.removeEventListener('mousedown', onClick)
  }, [])

  const setSymbols = (next: string[]) => onChange(Array.from(new Set(next)).join(','))
  const addSymbol = (symbol: string, name?: string | null) => {
    if (name) setSymbolNames(prev => ({ ...prev, [symbol]: name }))
    setSymbols([...symbols, symbol])
    setQuery('')
    setOpen(false)
  }
  const removeSymbol = (symbol: string) => setSymbols(symbols.filter(s => s !== symbol))
  // 按分组导入自选: 合并去重, 顺带回填股票名 ('all'=全部, null=未分组)
  const importFromWatchlist = (groupId: string | null) => {
    const entries = groupId === 'all'
      ? watchlistEntries
      : groupId == null
        ? watchlistEntries.filter(entry => !(entry.group_ids?.length))
        : watchlistEntries.filter(entry => !!entry.group_ids?.includes(groupId))
    if (entries.length === 0) return
    setSymbolNames(prev => {
      const next = { ...prev }
      entries.forEach(e => { if (e.name) next[e.symbol] = e.name })
      return next
    })
    setSymbols([...symbols, ...entries.map(e => e.symbol)])
  }
  const watchlistCount = watchlistEntries.length

  return (
    <div className="space-y-2" ref={ref}>
      <div className="flex items-center gap-2">
        <div className="relative flex-1">
          <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted" />
          <input
            type="text"
            value={query}
            onChange={e => { setQuery(e.target.value); setOpen(true) }}
            onFocus={() => { if (query.trim()) setOpen(true) }}
            placeholder={assetType === 'etf' ? '搜索 ETF 名称或代码' : '搜索股票名称/代码添加股票池'}
            className="w-full rounded-input border border-border bg-surface py-1.5 pl-8 pr-2.5 text-xs focus:border-accent focus:outline-none"
          />
          {open && results.length > 0 && (
            <div className="absolute left-0 right-0 top-full z-50 mt-1 max-h-56 overflow-y-auto rounded-card border border-border bg-base shadow-xl">
              {results.map(r => {
                const added = symbols.includes(r.symbol)
                return (
                  <button
                    key={r.symbol}
                    type="button"
                    disabled={added}
                    onClick={() => addSymbol(r.symbol, r.name)}
                    className={`flex w-full items-center gap-2 px-3 py-2 text-left text-xs transition-colors ${added ? 'cursor-default text-muted' : 'text-foreground hover:bg-elevated'}`}
                  >
                    <span className="w-[78px] shrink-0 font-mono">{r.symbol}</span>
                    <span className="min-w-0 flex-1 truncate text-secondary">{r.name}</span>
                    {(() => {
                      const b = boardBadge(r.symbol)
                      return b && (
                        <span className={`shrink-0 px-1 py-0.5 rounded text-[10px] leading-none border ${b.color}`}>{b.label}</span>
                      )
                    })()}
                    <Plus className={`h-3.5 w-3.5 ${added ? 'opacity-30' : 'text-accent'}`} />
                  </button>
                )
              })}
            </div>
          )}
        </div>
        {/* 操作按钮 — 紧贴输入框右侧 */}
        <div className="flex shrink-0 items-center gap-1.5">
          {/* 当前范围 — 有范围显示个数, 无范围显示全市场 */}
          <span className={`whitespace-nowrap text-[11px] font-medium ${symbols.length === 0 ? 'text-amber-400' : 'text-accent'}`}>
            {symbols.length === 0 ? '全市场' : `共 ${symbols.length} 只`}
          </span>
          <WatchlistGroupMenu
            onSelect={importFromWatchlist}
            disabled={watchlist.isLoading || watchlistCount === 0}
            includeAll
            counts={watchlistCounts}
            total={watchlistCount}
            disableEmpty
            menuLabel="导入自选分组"
            align="right"
            triggerClassName="inline-flex items-center gap-1 whitespace-nowrap rounded-input border border-border bg-surface px-2 py-1.5 text-[11px] text-secondary transition-colors hover:border-accent/50 hover:text-foreground disabled:cursor-not-allowed disabled:opacity-50"
            title="选择自选分组并加入回测范围"
            ariaLabel="从自选分组导入回测范围"
          >
            <ListPlus className="h-3 w-3" />
            {watchlist.isLoading ? '加载…' : watchlistCount === 0 ? '自选空' : `导入自选(${watchlistCount})`}
          </WatchlistGroupMenu>
          <button
            type="button"
            onClick={() => setSymbols([])}
            disabled={symbols.length === 0}
            className="inline-flex items-center gap-1 whitespace-nowrap rounded-input border border-border bg-surface px-2 py-1.5 text-[11px] text-secondary transition-colors hover:border-danger/50 hover:text-danger disabled:cursor-not-allowed disabled:opacity-50"
            title="清空回测范围"
          >
            <X className="h-3 w-3" />
            清空
          </button>
        </div>
      </div>
      <div className="flex flex-wrap gap-1.5">
        {symbols.length === 0 ? (
          <span className="text-[11px] text-muted">默认全市场回测，由基础过滤和策略条件筛选。</span>
        ) : symbols.map(symbol => {
          const name = symbolNames[symbol]
          return (
          <span key={symbol} className="inline-flex items-center gap-1 rounded-btn border border-accent/30 bg-accent/10 px-2 py-1 text-[10px] text-accent">
            <span className="font-mono">{symbol}</span>
            {name && <span className="max-w-[7rem] truncate text-accent/80">{name}</span>}
            <button type="button" onClick={() => removeSymbol(symbol)} className="text-accent/70 hover:text-accent">
              <X className="h-3 w-3" />
            </button>
          </span>
          )
        })}
      </div>
    </div>
  )
}

function readPriceBasis(value: unknown): BacktestPriceBasis {
  return value === 'hfq' || value === 'dynamic' ? value : 'qfq'
}

const priceBasisLabels: Record<BacktestPriceBasis, string> = {
  qfq: '前复权', hfq: '后复权', dynamic: '动态复权',
}

function minuteExpiryLabel(days: number | null, fill: 'open_t+1' | 'close_t') {
  return (days === 1 ? '买入次日' : '到期日') + (fill === 'open_t+1' ? '开盘' : '收盘')
}

export function StrategyBacktest({ loadCandidate, onLoadConsumed, snapshotInput }: {
  /** 候选方案「载入复测」: 回填保存的回测配置 (消费后由父组件清空) */
  loadCandidate?: ResearchCandidate | null
  onLoadConsumed?: () => void
  snapshotInput?: DailySnapshotScope & { ref: DailySnapshotRef }
}) {
  const queryClient = useQueryClient()
  const customSignalNames = useSignalNames()
  const [saved] = useState(() => storage.strategyBacktestLast.get(null))
  const [selectedStrategy, setSelectedStrategy] = useState<string | null>(saved?.selectedStrategy ?? null)
  const [symbols, setSymbols] = useState(snapshotInput?.symbols.join(',') ?? saved?.symbols ?? '')
  const [assetType, setAssetType] = useState<'stock' | 'etf'>(snapshotInput ? 'stock' : saved?.assetType ?? 'stock')
  const [priceBasis, setPriceBasis] = useState<BacktestPriceBasis>(snapshotInput ? 'qfq' : readPriceBasis(saved?.priceBasis))
  const dynamicMode = priceBasis === 'dynamic'
  const enginePriceViews = useQuery({
    queryKey: QK.enginePriceViews,
    queryFn: api.enginePriceViews,
    enabled: !snapshotInput,
    retry: false,
  })
  const dynamicChoice = enginePriceViews.data?.find(choice => choice.provider_id === PRO_DYNAMIC_PRICE_PROVIDER)
  const dynamicAvailable = !enginePriceViews.isError
    && dynamicChoice?.state === 'available' && dynamicChoice.ordinary_backtest === true
  const [start, setStart] = useState(snapshotInput?.start ?? saved?.start ?? THREE_MONTHS_AGO)
  const [end, setEnd] = useState(snapshotInput?.end ?? saved?.end ?? TODAY)
  // 成交口径: 建仓/清仓可独立配置。向后兼容老 matching (派生为 entry=exit=matching)。
  const [matching] = useState<'close_t' | 'open_t' | 'open_t+1'>(saved?.matching ?? 'open_t+1')
  const [entryFill, setEntryFill] = useState<'close_t' | 'open_t' | 'open_t+1'>(saved?.entryFill ?? saved?.matching ?? 'open_t+1')
  const [exitFill, setExitFill] = useState<'close_t' | 'open_t+1' | 'signal_next_minute'>(
    snapshotInput && saved?.exitFill === 'signal_next_minute'
      ? 'open_t+1'
      // saved.matching 可能是 open_t（仅建仓口径）: 清仓不接受该值, 归一为 close_t
      : saved?.exitFill ?? (saved?.matching === 'open_t' ? 'close_t' : saved?.matching) ?? (saved ? 'close_t' : 'open_t+1'),
  )
  const [fees, setFees] = useState(saved?.fees ?? '2')
  const [stampTax, setStampTax] = useState(saved?.stampTax ?? '1')
  const [slippage, setSlippage] = useState(saved?.slippage ?? '5')
  const [maxPositions, setMaxPositions] = useState(saved?.maxPositions ?? '10')
  const [maxExposure, setMaxExposure] = useState(saved?.maxExposure ?? '100')
  const [initialCapital, setInitialCapital] = useState(saved?.initialCapital ?? '1000000')
  const [positionSizing, setPositionSizing] = useState<'equal' | 'score_weight' | 'policy'>(saved?.positionSizing ?? 'equal')
  const [positionPolicyId, setPositionPolicyId] = useState<string>(saved?.positionPolicyId ?? '')
  const [positionPolicyParams, setPositionPolicyParams] = useState<Record<string, number | boolean | string>>(saved?.positionPolicyParams ?? {})
  const [simMode, setSimMode] = useState<'position' | 'full'>(saved?.mode ?? 'position')
  const [holdingDays, setHoldingDays] = useState(saved?.holdingDays ?? '5')
  const [highGranularity, setHighGranularity] = useState(!snapshotInput && (saved?.minuteFill ?? false))
  // 市场环境过滤(空=不过滤)
  const [regimeStates, setRegimeStates] = useState<string[]>(saved?.regimeStates ?? [])
  const [regimeMinScore, setRegimeMinScore] = useState<number | ''>(saved?.regimeMinScore ?? '')
  const [marketFilterSource, setMarketFilterSource] = useState<MarketFilterSource>(
    saved?.marketFilterSource ?? (regimeStates.length || regimeMinScore !== '' ? 'builtin' : 'off'),
  )
  const [entryFilters, setEntryFilters] = useState<EntryFilters>(saved?.entryFilters ?? { market: [], stocks: [] })
  const [auditFutureLeak, setAuditFutureLeak] = useState<boolean>(saved?.auditFutureLeak ?? true)
  const [entryFiltersOpen, setEntryFiltersOpen] = useState(false)
  const entryFilterPanelId = useId()
  const entryFilterTrigger = useRef<HTMLButtonElement>(null)
  // undefined 沿用上次运行。null 表示载入旧方案或主动改用最新数据。
  const [candidateFilterVersion, setCandidateFilterVersion] = useState<string | null>()
  const candidateParameters = useRef<string | null>(null)
  const [settingsOpen, setSettingsOpen] = useState(false)
  const [feeSettingsOpen, setFeeSettingsOpen] = useState(false)
  // 分钟K成交价细化: 不改变信号日或成交日, 依赖分钟K批量数据
  const { data: caps } = useCapabilities()
  const hasMinuteBatch = !!caps?.capabilities?.['kline.minute.batch']
  const toggleMinuteFill = () => {
    if (!hasMinuteBatch) return
    if (highGranularity) {
      if (exitFill === 'signal_next_minute') setExitFill('close_t')
    }
    setHighGranularity(value => !value)
  }
  const [rangeSettingsOpen, setRangeSettingsOpen] = useState(false)
  const [quickRanges, setQuickRanges] = useState(loadQuickRanges)
  const [settingsTab, setSettingsTab] = useState<AdvancedSettingsTab>('conditions')
  const [strategyParams, setStrategyParams] = useState<Record<string, any>>(saved?.params ?? {})
  // 稳定回调: 配合 memo(StrategyParamInput), 单参数修改只重渲对应行
  const handleStrategyParamChange = useCallback((pid: string, v: any) => setStrategyParams(prev => ({ ...prev, [pid]: v })), [])
  const [overrides, setOverrides] = useState<Record<string, any>>(saved?.overrides ?? {})
  // result 不从 localStorage 恢复:它是运行产物(净值/交易),大且易过时,
  // 跨会话/拉新代码后自动渲染一个可能对应已失效策略的旧结果会造成困惑
  // (切页不卸载组件,内存中的 result 仍保留,无需靠 localStorage 恢复)。
  const [result, setResult] = useState<StrategyBacktestResult | null>(null)

  const resultPriceBasis = readPriceBasis(result?.config?.price_basis)
  const resultPriceBasisLabel = priceBasisLabels[resultPriceBasis]

  // 候选方案「载入复测」：从保存的回测配置回填表单
  useEffect(() => {
    if (!loadCandidate) return
    const cfg = (loadCandidate.config ?? {}) as Record<string, any>
    // 挖掘候选的 config.strategy_id 是预计算占位; 只有发布后才存在真实策略, 优先用回填的 id
    const publishedId = typeof loadCandidate.published_strategy_id === 'string'
      ? loadCandidate.published_strategy_id : ''
    const targetStrategyId = publishedId || (cfg.strategy_id ? String(cfg.strategy_id) : '')
    if (targetStrategyId) setSelectedStrategy(targetStrategyId)
    if (cfg.asset_type === 'stock' || cfg.asset_type === 'etf') setAssetType(cfg.asset_type)
    setPriceBasis(readPriceBasis(cfg.price_basis))
    if ('symbols' in cfg) {
      setSymbols(Array.isArray(cfg.symbols) ? cfg.symbols.join(',') : String(cfg.symbols ?? ''))
    }
    if (cfg.start) setStart(String(cfg.start).slice(0, 10))
    if (cfg.end) setEnd(String(cfg.end).slice(0, 10))
    const entry = cfg.entry_fill ?? cfg.matching
    const exit = cfg.exit_fill ?? cfg.matching
    if (entry === 'close_t' || entry === 'open_t+1') setEntryFill(entry)
    if (exit === 'close_t' || exit === 'open_t+1' || exit === 'signal_next_minute') {
      setExitFill(exit)
    }
    if (cfg.commission_pct != null) setFees(String(Math.round(Number(cfg.commission_pct) * 10000)))
    if (cfg.asset_type !== 'etf' && cfg.stamp_tax_pct != null) setStampTax(String(Number(cfg.stamp_tax_pct) * 1000))
    if (cfg.slippage_bps != null) setSlippage(String(cfg.slippage_bps))
    if (cfg.max_positions != null) setMaxPositions(String(cfg.max_positions))
    if (cfg.max_exposure_pct != null) setMaxExposure(String(round4(Number(cfg.max_exposure_pct) * 100)))
    if (cfg.initial_capital != null) setInitialCapital(String(cfg.initial_capital))
    const sizing = cfg.position_sizing === 'policy' || cfg.position_sizing === 'score_weight' ? cfg.position_sizing : 'equal'
    const policyId = sizing === 'policy' && typeof cfg.position_policy === 'string' ? cfg.position_policy : ''
    setPositionSizing(sizing)
    setPositionPolicyId(policyId)
    setPositionPolicyParams(policyId && cfg.position_policy_params && typeof cfg.position_policy_params === 'object'
      ? cfg.position_policy_params : {})
    if (cfg.mode === 'position' || cfg.mode === 'full') setSimMode(cfg.mode)
    if (cfg.holding_days != null) setHoldingDays(String(cfg.holding_days))
    if (cfg.minute_fill != null) setHighGranularity(Boolean(cfg.minute_fill))
    setAuditFutureLeak(cfg.audit_future_leak !== false)
    if (cfg.params && typeof cfg.params === 'object') setStrategyParams(cfg.params)
    if (cfg.overrides && typeof cfg.overrides === 'object') setOverrides(cfg.overrides)
    const filters: EntryFilters = {
      market: Array.isArray(cfg.entry_filters?.market) ? cfg.entry_filters.market : [],
      stocks: Array.isArray(cfg.entry_filters?.stocks) ? cfg.entry_filters.stocks : [],
    }
    setEntryFilters(filters)
    setCandidateFilterVersion(typeof cfg.filter_data_version === 'string' ? cfg.filter_data_version : null)
    candidateParameters.current = targetStrategyId && targetStrategyId !== selectedStrategy
      ? targetStrategyId : null
    const rf = cfg.regime_filter
    if (rf && typeof rf === 'object' && !Array.isArray(rf)) {
      setRegimeStates(Array.isArray(rf.states) ? rf.states.map(String) : [])
      setRegimeMinScore(rf.min_score != null ? Number(rf.min_score) : '')
    } else {
      setRegimeStates([])
      setRegimeMinScore('')
    }
    setMarketFilterSource(filters.market.length ? 'extension' : rf ? 'builtin' : 'off')
    if (sizing === 'policy' && !policyId) toast('旧配置缺少仓位策略，请重新选择后复测。')
    else toast(`已载入「${loadCandidate.name}」配置，可直接复测`, 'success')
    onLoadConsumed?.()
    // eslint-disable-next-line react-hooks/exhaustive-deps -- 仅在切换候选时执行一次性回填
  }, [loadCandidate])
  const [resultTab, setResultTab] = useState<'daily' | 'trades' | 'picks' | 'attribution'>('daily')
  // 因子归因表的 id → 中文标签 (字段视图 + 因子库合并, 自定义因子也在库内)
  const factorMetaQ = useQuery({ queryKey: QK.factorColumns, queryFn: api.factorColumns, staleTime: 300_000 })
  const factorLibQ = useQuery({ queryKey: QK.factorLibrary('all'), queryFn: () => api.factorLibrary(), staleTime: 60_000 })
  const factorLabels = useMemo(() => {
    const m = new Map<string, string>()
    for (const c of factorMetaQ.data?.columns ?? []) m.set(c.id, c.label)
    for (const f of factorLibQ.data?.factors ?? []) if (!m.has(f.id)) m.set(f.id, f.label)
    return m
  }, [factorMetaQ.data, factorLibQ.data])
  const [dailyPage, setDailyPage] = useState(0)
  const [tradePage, setTradePage] = useState(0)
  const [tradePageSize, setTradePageSize] = useState(10)
  /** 回测K线覆盖层: 单笔交易回放 / 标的全区间回放, 由 union 保证至多开一个 */
  const [chartOverlay, setChartOverlay] = useState<
    | { kind: 'trade'; trade: StrategyBacktestTrade; source: TradeNavSource }
    | { kind: 'symbol'; symbol: string }
    | null
  >(null)
  const selectedTrade = chartOverlay?.kind === 'trade' ? chartOverlay.trade : null
  const tradeNavSource = chartOverlay?.kind === 'trade' ? chartOverlay.source : null
  const picksSymbol = chartOverlay?.kind === 'symbol' ? chartOverlay.symbol : null
  const loadedStrategyRef = useRef<string | null>(null)

  const strategyTimeframe = snapshotInput ? '1d' : 'all'
  const strategies = useQuery({
    queryKey: QK.screenerStrategies(assetType, strategyTimeframe),
    queryFn: () => api.screenerStrategies(assetType, strategyTimeframe),
  })
  const strategyList = useMemo(() => (strategies.data?.presets ?? []).filter(
    item => !snapshotInput || item.execution_backend !== 'minute_filter',
  ), [strategies.data, snapshotInput])
  // 校验 localStorage 里保存的上次选中策略是否仍存在(本地开发残留的自定义策略
  // 拉新代码后会失效,导致 strategyGet 一直 404/加载中)。列表就绪后若失效,
  // 连带清除其专属的 params/overrides/result(这些是该策略的运行配置/产物,
  // 策略失效后留着会造成"孤儿"状态:界面显示旧回测结果却无对应策略)。
  useEffect(() => {
    if (strategies.isLoading || (!snapshotInput && strategyList.length === 0)) return
    if (selectedStrategy && !strategyList.some(st => st.id === selectedStrategy)) {
      setSelectedStrategy(null)
      setCandidateFilterVersion(undefined)
      setStrategyParams({})
      setOverrides({})
      setResult(null)
    }
  }, [strategies.isLoading, strategyList, selectedStrategy, snapshotInput])

  const strategyDetail = useQuery({
    queryKey: QK.strategyDetail(selectedStrategy ?? ''),
    queryFn: () => api.strategyGet(selectedStrategy!),
    enabled: !!selectedStrategy,
  })

  const activeTask = useBacktestTask()
  const backtestTask = activeTask?.snapshotId === snapshotInput?.ref.snapshot_id ? activeTask : null
  const assetSwitch = (
    <div role="group" aria-label="回测资产" className="inline-flex overflow-hidden rounded-btn border border-border">
      {(['stock', 'etf'] as const).map(t => (
        <button key={t} type="button" aria-pressed={assetType === t}
          disabled={!!backtestTask?.isPending}
          onClick={() => {
            if (assetType === t) return
            setAssetType(t)
            setSettingsOpen(false)
            setSelectedStrategy(null)
            setSymbols('')
            setCandidateFilterVersion(undefined)
            if (t === 'etf' && priceBasis === 'dynamic') setPriceBasis('qfq')
          }}
          className="px-3 py-1 text-xs text-muted hover:text-foreground aria-pressed:bg-accent/10 aria-pressed:text-accent disabled:opacity-50">
          {t === 'stock' ? '股票' : 'ETF'}
        </button>
      ))}
    </div>
  )
  const isPending = backtestTask?.isPending ?? false
  const saveCandidate = useMutation({
    mutationFn: () => {
      if (!result) throw new Error('暂无策略结果')
      return api.researchCandidateCreate(strategyResultCandidate(result))
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: QK.researchCandidates })
      toast('已保存到候选方案', 'success')
    },
    onError: error => toast(`保存失败 · ${String((error as Error).message || error)}`, 'error'),
  })

  const dataStatus = useDataStatus()
  const backtestDataStatus = assetType === 'etf'
    ? dataStatus.data?.etf_enriched
    : dataStatus.data?.enriched
  const dailyEarliest = backtestDataStatus?.earliest_date ?? null
  // 预热/同步/修复期间统计为 null 是未知态 (stats_pending 契约, 同 Dashboard.isDataStatusPending),
  // 不得误判成"缺数据"禁用回测 — 等真实统计就绪再判
  const statsPending = dataStatus.data?.stats_pending === true || dataStatus.data?.indicators_ready === false
  const backtestDataUnavailable = !snapshotInput && dataStatus.isSuccess && !statsPending && !dailyEarliest
  const backtestDataLabel = assetType === 'etf' ? 'ETF 指标数据' : '股票指标数据'

  const resetConfigFromDetail = (detail: StrategyDetail) => {
    setStrategyParams(strategyDefaultParams(detail))
    setOverrides(buildDefaultOverrides(detail))
  }

  // 「应用到策略」: 把弹窗里当前编辑的 overrides + params 持久化为策略定义,
  // 使所有页面加载该策略时都用这些参数(后端 save_config → 落盘 strategy_overrides/{id}.json)。
  const [applying, setApplying] = useState(false)
  const handleApplyToStrategy = async () => {
    if (!detail || !selectedStrategy) return
    setApplying(true)
    try {
      // 合并 params 进 overrides(后端 _strategy_detail 会把 params 合并进 params_defaults)
      const payload = { ...normalizeStrategyOverrides(detail, overrides), params: strategyParams }
      await api.strategySaveConfig(selectedStrategy, payload)
      toast('已应用到策略定义', 'success')
      await strategyDetail.refetch()
      setSettingsOpen(false)
    } catch (e) {
      toast(`应用失败 · ${String((e as Error)?.message || e)}`, 'error')
    } finally {
      setApplying(false)
    }
  }

  // 刷新页面后: 从 localStorage 恢复未完成的回测任务
  useEffect(() => {
    tryReconnect()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  useEffect(() => {
    const detail = strategyDetail.data
    if (!detail) return
    const configSignature = strategyBacktestConfigSignature(detail)
    const configKey = `${assetType}:${detail.id}:${configSignature}`
    if (candidateParameters.current === detail.id) {
      loadedStrategyRef.current = configKey
      candidateParameters.current = null
      return
    }
    if (loadedStrategyRef.current === configKey) return
    loadedStrategyRef.current = configKey
    if (
      saved?.assetType === assetType
      && saved.selectedStrategy === detail.id
      && saved.strategyConfigSignature === configSignature
      && (saved.params || saved.overrides)
    ) {
      setStrategyParams(mergeStrategyParams(detail, saved.params))
      setOverrides(normalizeStrategyOverrides(detail, saved.overrides ?? buildDefaultOverrides(detail)))
      return
    }
    resetConfigFromDetail(detail)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [assetType, strategyDetail.data])

  // 当全局回测任务完成时, 把结果写入组件 (切页回来也能恢复)
  useEffect(() => {
    if (backtestTask && !backtestTask.isPending && backtestTask.result) {
      setResult(backtestTask.result)
      setCandidateFilterVersion(current => current === null ? undefined : current)
      setResultTab('daily')
      setDailyPage(0)
      setTradePage(0)
      if (snapshotInput) return
      const run = backtestTask.result.config
      storage.strategyBacktestLast.set({
        selectedStrategy,
        symbols,
        assetType,
        priceBasis: readPriceBasis(backtestTask.result.config?.price_basis),
        start,
        end,
        matching,
        entryFill,
        exitFill,
        fees,
        stampTax,
        slippage,
        maxPositions: String(run?.max_positions ?? maxPositions),
        maxExposure: run?.max_exposure_pct != null ? String(round4(run.max_exposure_pct * 100)) : maxExposure,
        initialCapital: String(run?.initial_capital ?? initialCapital),
        positionSizing: run?.position_sizing ?? positionSizing,
        positionPolicyId: run?.position_policy ?? '',
        positionPolicyParams: run?.position_policy_params ?? {},
        mode: run?.mode ?? simMode,
        holdingDays,
        minuteFill: isMinuteStrategy ? false : highGranularity,
        regimeStates,
        regimeMinScore,
        marketFilterSource,
        entryFilters,
        auditFutureLeak,
        params: strategyParams,
        overrides,
        strategyConfigSignature: strategyDetail.data
          ? strategyBacktestConfigSignature(strategyDetail.data)
          : undefined,
        result: backtestTask.result,
      })
    }
  }, [backtestTask])

  const isMinuteStrategy = strategyDetail.data?.execution_backend === 'minute_filter'
  const isEtfMinute = isMinuteStrategy && assetType === 'etf'
  // 分钟策略用对应资产的分钟覆盖范围，不能拿股票起点推断 ETF 可用日期。
  const { data: minuteDataStatus } = useQuery({
    queryKey: QK.dataStatus,
    queryFn: api.dataStatus,
    enabled: isMinuteStrategy,
    staleTime: 60_000,
  })
  // 分钟回测窗口守卫: 开始日期早于本地分钟K起点会被后端拒绝, 前置警示
  const minuteCoverage = isEtfMinute ? minuteDataStatus?.etf_minute : minuteDataStatus?.minute
  const minuteEarliest = minuteCoverage?.earliest_date
  const minuteStartMismatch = isMinuteStrategy && !!start && !!minuteEarliest && start < minuteEarliest
  const earliestDate = isEtfMinute ? minuteEarliest ?? null : dailyEarliest

  const etfNextMinute = isEtfMinute && strategyDetail.data?.minute_entry === 'next_minute_limit'
  // 联网补查仅对本次运行生效，不能从策略、历史结果或本地草稿继承。
  const [queryEtfActions, setQueryEtfActions] = useState(false)
  useEffect(() => setQueryEtfActions(false), [assetType, selectedStrategy])
  const configuredOrders: EtfOrders = { ...(overrides.etf_orders ?? strategyDetail.data?.etf_orders) }
  delete configuredOrders.public_actions
  const etfOrders = etfNextMinute && !configuredOrders.buy ? { ...configuredOrders, buy: { ticks: 0 } } : configuredOrders
  const etfTimedExit = (overrides.etf_exit_time === undefined ? strategyDetail.data?.etf_exit_time : overrides.etf_exit_time) !== null
  const etfExitTime = String(etfTimedExit ? overrides.etf_exit_time ?? strategyDetail.data?.etf_exit_time ?? '14:50' : '14:50')
  const etfClockValid = !isEtfMinute || validEtfTime(etfExitTime)
  const t1Time = etfOrders.t1_exit_time
  const t1Timed = t1Time != null
  const t1ExitLabel = t1Timed ? `${t1Time} 触发` : exitFill === 'open_t+1' ? '到期日开盘' : `${etfExitTime} 触发`
  const etfSettingsValid = !isEtfMinute || (validEtfOrders(etfOrders) && (!t1Timed || validEtfTime(t1Time))
    && !costProblem(etfOrders, fees, slippage))
  const isMinuteLimit = isMinuteStrategy && !isEtfMinute && strategyDetail.data?.minute_entry === 'next_minute_limit'
  const maxHoldDays = overrides.max_hold_days ?? (isMinuteLimit ? strategyDetail.data?.max_hold_days : null)
  const expiryOpen = maxHoldDays == null ? '到期日开盘' : `T+${maxHoldDays} 开盘`
  const earlySealExit = strategyDetail.data?.exit_on_entry_seal && maxHoldDays > 1
  const hasMinuteExit = isMinuteLimit && !!strategyDetail.data?.minute_exit
  const minuteDisplay = strategyDetail.data?.minute_display
  const minuteExpiry = minuteExpiryLabel(maxHoldDays, exitFill === 'open_t+1' ? 'open_t+1' : 'close_t')
  const selectedTerm = minuteDisplay?.options?.find(option => option.days === maxHoldDays)
  const preset = minuteDisplay?.preset
  const signalNames = { ...minuteDisplay?.signals, ...customSignalNames }
  const minuteExit = hasMinuteExit ? minuteDisplay?.exit_label ?? '动态卖点' : earlySealExit ? `T+1 或 ${expiryOpen}` : expiryOpen
  const minuteExitHint = hasMinuteExit
    ? (minuteDisplay?.exit_hint ?? '') + (selectedTerm?.hint ?? '')
    : earlySealExit
    ? `当天封板则 T+1 开盘退出，未封板则 ${expiryOpen}退出。`
    : `${expiryOpen}退出。`
  const minuteEntry = isEtfMinute ? (etfOrders.buy ? etfNextMinute ? '下一分钟限价' : '当日限价' : '下一有成交分钟开盘') : isMinuteLimit ? '下一分钟限价' : '信号分钟收盘'
  const isPostAuction = strategyDetail.data?.entry_execution === 'post_auction'
  const fixedModel = isPostAuction || hasMinuteExit
  const executionCosts: SlippageOptions = fixedModel ? {} : overrides.execution_costs ?? {}
  const costSettings = isEtfMinute ? etfOrders : executionCosts
  const costError = isEtfMinute ? null : costProblem(executionCosts, fees, slippage, assetType === 'etf' ? '0' : stampTax)
  const requestedEntryFill = isPostAuction ? 'open_t' : entryFill
  const requestedExitFill = isPostAuction || isMinuteLimit ? 'open_t+1' : exitFill
  const dynamicProblem = !dynamicMode ? null
    : !dynamicAvailable ? (dynamicChoice?.version && !dynamicChoice.ordinary_backtest
      ? '请在已安装扩展升级 Tivelo Pro 至 0.1.0a2 或更高版本。'
      : '请在已安装扩展检查 Tivelo Pro 授权。')
      : assetType !== 'stock' ? '动态复权仅支持 A 股策略。'
        : requestedExitFill === 'signal_next_minute' ? '请先选一种日线清仓口径。' : null
  const extensionFilterAvailable = assetType === 'stock' && !isMinuteStrategy && !isPostAuction
  const useBuiltinMarketFilter = marketFilterSource === 'builtin' && (regimeStates.length > 0 || regimeMinScore !== '')
  const activeEntryFilters: EntryFilters = {
    market: marketFilterSource === 'extension' ? entryFilters.market : [],
    stocks: entryFilters.stocks,
  }
  const hasExtensionFilters = activeEntryFilters.market.length > 0 || activeEntryFilters.stocks.length > 0
  const filterProblem = isEtfMinute && useBuiltinMarketFilter
    ? 'ETF 分钟策略不支持市场过滤，请关闭市场过滤。'
    : hasMinuteExit && useBuiltinMarketFilter
    ? '该动态卖点策略不叠加市场过滤，请关闭市场过滤。'
    : marketFilterSource === 'extension' && !activeEntryFilters.market.length
    ? '请添加市场级条件，或关闭市场过滤。'
    : hasExtensionFilters && !extensionFilterAvailable ? '请清除扩展条件或选择 A 股日线策略。'
      : [...activeEntryFilters.market, ...activeEntryFilters.stocks].some(rule => !rule.value.trim())
        ? '请填写回测过滤的条件值。' : null
  const lastFilterConfig = result?.config ?? (!snapshotInput ? saved?.result?.config : null)
  const previousFilterVersion = candidateFilterVersion !== null && lastFilterConfig?.strategy_id === selectedStrategy
    && (lastFilterConfig?.asset_type ?? 'stock') === assetType
    && lastFilterConfig?.snapshot?.snapshot_id === snapshotInput?.ref.snapshot_id
    ? lastFilterConfig?.filter_data_version as string | undefined : undefined
  const supportsPolicy = !isPostAuction && !hasMinuteExit
  const effectiveSizing = simMode === 'full' || (!supportsPolicy && positionSizing === 'policy') ? 'equal' : positionSizing
  const usePolicy = effectiveSizing === 'policy'
  const positionPoliciesQ = useQuery({
    queryKey: QK.positionPolicies,
    queryFn: api.positionPolicyList,
    enabled: usePolicy,
    staleTime: 60_000,
  })
  const budgetError = simMode === 'position' ? budgetProblem(Number(initialCapital), Number(maxPositions), Number(maxExposure)) : null
  const policyError = usePolicy ? policyProblem(positionPoliciesQ, positionPolicyId, positionPolicyParams) : null
  const canRun = etfClockValid && etfSettingsValid && !costError && !budgetError && !policyError && !(isEtfMinute && minuteStartMismatch) && !dynamicProblem && !filterProblem && !!selectedStrategy && !strategyDetail.isLoading && !backtestDataUnavailable
    && (!snapshotInput || (!!strategyDetail.data && !isMinuteStrategy && !isPostAuction))
  const handleRun = (force = false, useLatest = false) => {
    if (!canRun || !selectedStrategy) return
    const requestOverrides = detail
      ? normalizeStrategyOverrides(detail, overrides)
      : { ...overrides }
    if (isEtfMinute || fixedModel) delete requestOverrides.execution_costs
    startBacktest({
      strategy_id: selectedStrategy,
      asset_type: assetType,
      price_basis: priceBasis,
      snapshot: snapshotInput?.ref,
      symbols: symbols ? symbols.split(',').map(s => s.trim()).filter(Boolean) : null,
      start: start || null,
      end: end || undefined,
      matching,
      entry_fill: requestedEntryFill,
      exit_fill: requestedExitFill,
      commission_pct: Number(fees) / 10000,
      stamp_tax_pct: assetType === 'etf' ? 0 : Number(stampTax) / 1000,
      slippage_bps: costSettings.slippage_model === 'ticks' ? 0 : Number(slippage),
      max_positions: Number(maxPositions),
      max_exposure_pct: Number(maxExposure) / 100,
      initial_capital: Number(initialCapital),
      position_sizing: effectiveSizing,
      ...(usePolicy ? { position_policy: positionPolicyId, position_policy_params: positionPolicyParams } : {}),
      params: strategyParams,
      overrides: isEtfMinute ? { ...requestOverrides, etf_orders: queryEtfActions ? { ...etfOrders, public_actions: true } : etfOrders, etf_exit_time: etfTimedExit ? etfExitTime : null } : requestOverrides,
      mode: simMode,
      holding_days: Number(holdingDays) || 5,
      minute_fill: !dynamicMode && !isMinuteStrategy && !isPostAuction && highGranularity,
      regime_filter: useBuiltinMarketFilter
        ? {
            ...(regimeStates.length > 0 ? { states: regimeStates } : {}),
            ...(regimeMinScore !== '' ? { min_score: Number(regimeMinScore) } : {}),
          }
        : null,
      entry_filters: hasExtensionFilters ? activeEntryFilters : undefined,
      filter_data_version: useLatest ? undefined
        : candidateFilterVersion ?? (force ? previousFilterVersion : undefined),
      audit_future_leak: auditFutureLeak,
      force,
    })
    setQueryEtfActions(false)
  }

  // 环境数据缺口识别: fail-closed 报错文案中提取缺失首日, 供"一键补算并重跑"。
  // 「数据为空」变体无日期, 用回测起点兜底; 预热区间不足的变体不在此处理(文案已自说明)。
  const regimeGapStart = useMemo(() => {
    const msg = backtestTask?.error ?? result?.error ?? ''
    if (msg.includes('市场环境数据覆盖不完整') && msg.includes('请先补算')) {
      const m = msg.match(/缺少前一交易日环境[：:\s]*(\d{4}-\d{2}-\d{2})/)
      return m?.[1] ?? start
    }
    if (msg.includes('市场环境数据为空')) return start
    return null
  }, [backtestTask?.error, result?.error, start])

  const regimeRecompute = useMutation({
    mutationFn: () => api.regimeRecompute(regimeGapStart ?? undefined, end || undefined),
    onSuccess: data => {
      toast(`环境数据补算完成 (新增 ${data.computed} 天)，自动重新回测`, 'success')
      // 数据已变, 必须 force: 已失败任务的 error 同样被 5 分钟任务缓存保留,
      // 不带 force 会命中同参数旧 job 直接重放补算前的报错
      handleRun(true, true)
    },
    onError: e => toast(`环境数据补算失败 · ${String((e as Error)?.message || e)}`, 'error'),
  })

  // 提取统计
  const s = result?.stats
  const pick = (...keys: string[]) => {
    for (const k of keys) {
      if (s && k in s && s[k] != null) return s[k]
    }
    return null
  }

  // 指标使用引擎返回的值。旧报告只有曲线时，不用前端估算缺失的收益。
  const strategyReturn = pick('total_return') as number | null
  const benchmarkReturn = s?.benchmark_return
  const excessReturn = s && 'excess_return' in s ? s.excess_return : s?.excess
  const alpha = pick('alpha') as number | null

  /** 导出回测结果 CSV (带 BOM, Excel 可直接打开): 概要 + 净值曲线 + 交易明细 + 分标的统计 */
  const exportResultCsv = () => {
    if (!result) return
    const s = result.stats ?? {}
    const name = result.strategy_info?.name ?? result.strategy_info?.id ?? '策略'
    const start = String(result.config?.start ?? resultStartDate).slice(0, 10)
    const end = String(result.config?.end ?? resultEndDate).slice(0, 10)
    const pct = (v: unknown) => (v == null ? '' : fmtPct(Number(v)))
    const num = (v: unknown) => (v == null || Number.isNaN(Number(v)) ? '' : String(v))

    const lines: string[] = []
    lines.push('# 概要', '指标,数值')
    lines.push(`策略名称,${name}`)
    if (result.strategy_info?.id) lines.push(`策略ID,${result.strategy_info.id}`)
    lines.push(`回测区间,${start} ~ ${end}`)
    lines.push(`复权方式,${resultPriceBasisLabel}`)
    if (result.evidence) {
      lines.push(`回测编号,${result.run_id}`)
      lines.push(`数据版本,${result.evidence.data.sha256}`)
      lines.push(`策略版本,${result.evidence.strategy.sha256}`)
      lines.push(`参数版本,${result.evidence.config_sha256}`)
      lines.push(`时间检查状态,${result.evidence.lookahead.status}`)
    }
    lines.push(`净值曲线天数,${result.equity_curve?.length ?? 0}`)
    lines.push(`完成交易数,${result.trades?.length ?? 0}`)
    lines.push(`总收益,${pct(strategyReturn)}`)
    lines.push(`年化收益,${pct(s.annual_return)}`)
    lines.push(`同期基准,${pct(benchmarkReturn)}`)
    lines.push(`超额收益,${pct(excessReturn)}`)
    lines.push(`年化 Alpha,${pct(alpha)}`)
    for (const [label, key] of [
      ['夏普比率', 'sharpe'], ['索提诺', 'sortino'], ['最大回撤', 'max_drawdown'],
      ['胜率', 'win_rate'], ['平均收益', 'avg_return'], ['中位数收益', 'median_return'],
      ['盈亏比', 'profit_factor'], ['最终权益', 'final_equity'], ['平均持仓天数', 'avg_duration'],
    ] as const) {
      const v = s[key as keyof typeof s]
      if (v != null) lines.push(`${label},${key.includes('return') || key === 'win_rate' || key === 'max_drawdown' ? pct(v) : num(v)}`)
    }

    const ddMap = new Map((result.drawdown_curve ?? []).map(r => [r.date, r.value]))
    const benchMap = new Map((result.benchmark_curve ?? []).map(r => [r.date, r.close ?? r.value]))
    const etf = result.config?.minute_exit === 'etf_intraday'
    lines.push('', '# 净值曲线', 'date,equity,cash,positions,exposure,drawdown,benchmark' + (etf ? ',receivable' : ''))
    for (const r of result.equity_curve ?? []) {
      lines.push([r.date, num(r.value), num(r.cash), num(r.positions), num(r.exposure),
        num(ddMap.get(r.date)), num(benchMap.get(r.date)), ...(etf ? [num(r.receivable)] : [])].join(','))
    }

    lines.push('', '# 交易明细',
      'symbol,name,entry_date,entry_price,exit_date,exit_price,pnl_pct,duration,exit_reason,shares,entry_value,exit_value,pnl_amount'
      + (etf ? ',entry_limit_price,exit_limit_price,exit_shares,dividend_amount,quantity_ratio' : ''))
    for (const t of result.trades ?? []) {
      lines.push([t.symbol, t.name ?? '', t.entry_date, num(t.entry_price), t.exit_date,
        num(t.exit_price), num(t.pnl_pct), num(t.duration), t.exit_reason ?? '',
        num(t.shares), num(t.entry_value), num(t.exit_value), num(t.pnl_amount),
        ...(etf ? [num(t.entry_limit_price), num(t.exit_limit_price), num(t.exit_shares), num(t.dividend_amount), num(t.quantity_ratio)] : []),
      ].map(csvEsc).join(','))
    }
    const executionCosts = result.stats?.execution_costs
    if (executionCosts) {
      const c = executionCosts
      lines.push('', '# 损益拆分', 'scope,slippage_model,slippage_bps,slippage_ticks,gross_pnl,gross_return,commission,stamp_tax,slippage,net_pnl,reference_notional,effective_slippage_bps,intraday_pnl,overnight_pnl,overnight_missing,unattributed_positions,unattributed_pnl',
        [c.scope, c.slippage_model, num(c.slippage_bps), c.slippage_model === 'ticks' ? num(c.slippage_ticks) : '',
          num(c.gross_pnl), num(c.gross_return), num(c.commission), num(c.stamp_tax), num(c.slippage), num(c.net_pnl),
          num(c.reference_notional), num(c.effective_slippage_bps), num(c.intraday_pnl), num(c.overnight_pnl),
          num(c.overnight_missing), num(c.unattributed_positions), num(c.unattributed_pnl)].join(','))
    }
    if (etf) {
      const costs = result.stats?.etf_costs
      if (costs) {
        lines.push('', '# ETF 损益拆分', 'slippage_model,gross_pnl,gross_return,commission,slippage,net_pnl,reference_notional,effective_slippage_bps,intraday_pnl,overnight_pnl,overnight_missing',
          [result.stats.etf_orders?.slippage_model ?? 'rounded', num(costs.gross_pnl), num(costs.gross_return),
            num(costs.commission), num(costs.slippage), num(costs.net_pnl), num(costs.reference_notional),
            num(costs.effective_slippage_bps), num(costs.intraday_pnl), num(costs.overnight_pnl), num(costs.overnight_missing)].join(','))
      }
      lines.push('', '# ETF 分笔成交', 'symbol,side,date,time,shares,price,fee,limit_price,queue_ahead,depth_at,reference_price,slippage')
      const pending = result.stats?.etf_open_positions ?? []
      for (const t of [...(result.trades ?? []), ...pending]) {
        for (const side of ['entry', 'exit'] as const) {
          for (const f of t[`${side}_fills`] ?? []) {
            lines.push([t.symbol, side, f.date, f.time, num(f.shares), num(f.price), num(f.fee), num(f.limit_price),
              num(f.queue_ahead), f.depth_at ?? '', num(f.reference_price), num(f.slippage)].map(csvEsc).join(','))
          }
        }
      }
      if (pending.length) {
        lines.push('', '# ETF 期末持仓', 'symbol,remaining_shares,mark,last_sell_limit,queue_remaining,dividend_amount,quantity_ratio')
        for (const p of pending) {
          lines.push([p.symbol, num(p.remaining_shares), num(p.mark), num(p.last_sell_limit), num(p.queue_remaining),
            num(p.dividend_amount), num(p.quantity_ratio)].map(csvEsc).join(','))
        }
      }
    }

    lines.push('', '# 分标的统计', 'symbol,n_trades,total_return,win_rate,best,worst')
    for (const p of result.per_symbol_stats ?? []) {
      lines.push([p.symbol, num(p.n_trades), num(p.total_return), num(p.win_rate),
        num(p.best), num(p.worst)].join(','))
    }

    const blob = new Blob(['\ufeff' + lines.join('\n')], { type: 'text/csv;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `回测_${name.replace(/[\\/:*?"<>|]/g, '_')}_${start}_${end}.csv`
    a.click()
    URL.revokeObjectURL(url)
  }

  const applyRange = (months: number) => {
    setStart(monthsAgo(months))
    setEnd(formatDate(new Date()))
  }

  const applyAllRange = () => {
    setStart(earliestDate ?? '')
    setEnd(formatDate(new Date()))
  }

  // 进入页面/还在加载时就点了"全部": earliestDate 就绪后回填, 让 DatePicker 显示真实起始日
  useEffect(() => {
    if (earliestDate && start === '' && end === TODAY) {
      setStart(earliestDate)
    }
  }, [earliestDate, start, end])

  const applyQuickRange = (range: QuickRangeConfig) => {
    if (range.unit === 'all') {
      applyAllRange()
      return
    }
    applyRange(quickRangeMonths(range))
  }

  const saveQuickRanges = (next: QuickRangeConfig[]) => {
    const normalized = normalizeQuickRanges(next)
    storage.strategyBacktestQuickRanges.set(normalized)
    return normalized
  }

  const updateQuickRange = (id: string, patch: Partial<Pick<QuickRangeConfig, 'enabled' | 'unit' | 'value'>>) => {
    setQuickRanges(prev => {
      const current = prev.find(range => range.id === id)
      if (patch.enabled === false && current?.enabled && prev.filter(range => range.enabled).length <= 1) return prev
      return saveQuickRanges(prev.map(range => range.id === id
        ? normalizeQuickRange({ ...range, ...patch }, range)
        : range
      ))
    })
  }

  const visibleQuickRanges = quickRanges.filter(range => range.enabled)
  const matchedQuickRange = visibleQuickRanges.find(range => range.unit === 'all'
    ? end === TODAY && (start === earliestDate || start === '')
    : end === TODAY && start === monthsAgo(quickRangeMonths(range))
  )
  const rangeKey = matchedQuickRange?.id ?? 'custom'
  const rangeTitle = matchedQuickRange ? quickRangeTitle(matchedQuickRange) : '自定义区间'
  const rangeButtonCls = (key: string) => `rounded-btn px-2 py-1 text-[11px] font-medium transition-colors ${rangeKey === key
    ? 'bg-accent/15 text-accent'
    : 'text-muted hover:bg-elevated/70 hover:text-secondary'
  }`

  const sortedTrades = useMemo(() => {
    return [...(result?.trades ?? [])].sort((a, b) => {
      const exitCmp = String(b.exit_date).localeCompare(String(a.exit_date))
      if (exitCmp !== 0) return exitCmp
      return String(b.entry_date).localeCompare(String(a.entry_date))
    })
  }, [result?.trades])

  const dailyTradeRows = useMemo<DailyTradeRow[]>(() => {
    const rows = new Map<string, Omit<DailyTradeRow, 'cumulativePnl'>>()
    const ensure = (date: string) => {
      if (!rows.has(date)) {
        rows.set(date, { date, buys: [], sells: [], buyValue: 0, sellValue: 0, realizedPnl: 0 })
      }
      return rows.get(date)!
    }

    for (const t of result?.trades ?? []) {
      const entryDate = String(t.entry_date).slice(0, 10)
      const exitDate = String(t.exit_date).slice(0, 10)
      const buyRow = ensure(entryDate)
      buyRow.buys.push(t)
      buyRow.buyValue += Number(t.entry_value ?? 0)

      const sellRow = ensure(exitDate)
      sellRow.sells.push(t)
      sellRow.sellValue += Number(t.exit_value ?? 0)
      sellRow.realizedPnl += Number(t.pnl_amount ?? 0)
    }

    let cumulativePnl = 0
    return [...rows.values()]
      .sort((a, b) => a.date.localeCompare(b.date))
      .map(row => {
        cumulativePnl += row.realizedPnl
        return { ...row, cumulativePnl }
      })
      .reverse()
  }, [result?.trades])

  const tradePageCount = sortedTrades.length
    ? Math.ceil(sortedTrades.length / tradePageSize)
    : 0
  const dailyPageSize = 10
  const dailyPageCount = dailyTradeRows.length
    ? Math.ceil(dailyTradeRows.length / dailyPageSize)
    : 0
  const safeDailyPage = Math.min(dailyPage, Math.max(dailyPageCount - 1, 0))
  const dailyStart = safeDailyPage * dailyPageSize
  const visibleDailyRows = dailyTradeRows.slice(dailyStart, dailyStart + dailyPageSize)
  const dailyEnd = Math.min(dailyStart + visibleDailyRows.length, dailyTradeRows.length)
  const safeTradePage = Math.min(tradePage, Math.max(tradePageCount - 1, 0))
  const tradeStart = safeTradePage * tradePageSize
  const visibleTrades = sortedTrades.slice(tradeStart, tradeStart + tradePageSize)
  const tradeEnd = Math.min(tradeStart + visibleTrades.length, sortedTrades.length)
  const symbolNames = useMemo(() => {
    const names: Record<string, string> = {}
    result?.trades.forEach(t => {
      if (t.name) names[t.symbol] = t.name
    })
    return names
  }, [result?.trades])

  // 策略分析弹窗的切标的候选 (与表格同序, 保证计数与「上一只/下一只」一致)
  const picksNavItems = useMemo(
    () => toNavItems(result?.per_symbol_stats ?? []),
    [result?.per_symbol_stats],
  )

  // ===== 单笔回放的切交易链 =====
  const tradeKeyByIdx = useMemo(() => buildTradeKeyMap(result?.trades ?? []), [result?.trades])
  const tradesNavItems = useMemo(
    () => buildTradesNavItems(sortedTrades, tradeKeyByIdx),
    [sortedTrades, tradeKeyByIdx],
  )
  const dailyNavItems = useMemo(
    () => buildDailyNavItems(dailyTradeRows, tradeKeyByIdx),
    [dailyTradeRows, tradeKeyByIdx],
  )

  // 当前弹窗所属的链: 两个入口各自独立, 与点进来的那张表一一对应
  const tradeNavItems = tradeNavSource === 'daily' ? dailyNavItems : tradeNavSource === 'trades' ? tradesNavItems : []
  const activeTradeKey = selectedTrade ? tradeKeyByIdx.get(selectedTrade) ?? null : null

  const handleTradeNav = (item: TradeNavItem) => {
    if (!tradeNavSource) return
    // 同步翻页: 让下表停在这一笔所在的页, 免得弹窗切了、表格还停在别处
    if (tradeNavSource === 'daily') setDailyPage(Math.floor(item.rowIdx / dailyPageSize))
    else setTradePage(Math.floor(item.rowIdx / tradePageSize))
    setChartOverlay({ kind: 'trade', trade: item.trade, source: tradeNavSource })
  }

  const detail = strategyDetail.data
  const matrixStrategy = detail?.execution_backend === 'matrix_native'
  const compositeStrategy = detail?.source === 'composite'
  // composite 的触发器/评分由子策略决定, 只调合并参数与风控
  const visibleAdvancedTabs = ADVANCED_TABS.filter(tab =>
    (!compositeStrategy || tab.id !== 'scoring') && (!snapshotInput || tab.id !== 'range'),
  )
  // 叠加条件 (与策略设置同源): composite/分钟策略不支持; matrix 只支持数值字段
  const overlaySupported = !!detail && !['composite', 'minute_filter'].includes(detail.execution_backend)
  const overlayIsMatrix = detail?.execution_backend === 'matrix_native'
  const overlayOptions = useQuery({
    queryKey: QK.customSignalsOptions,
    queryFn: api.customSignalsOptions,
    enabled: entryFiltersOpen && overlaySupported,
  })
  const overlayStringFields = overlayIsMatrix ? [] : (overlayOptions.data?.stringFields ?? [])
  const overlayFields = overlayIsMatrix
    ? (overlayOptions.data?.fields ?? []).filter(f => !(overlayOptions.data?.stringFields ?? []).includes(f.key))
    : (overlayOptions.data?.fields ?? [])
  const overlayGroups = overlayIsMatrix
    ? (overlayOptions.data?.groups ?? [])
        .map(g => ({ ...g, fields: g.fields.filter(f => !(overlayOptions.data?.stringFields ?? []).includes(f.key)) }))
        .filter(g => g.fields.length > 0)
    : overlayOptions.data?.groups
  const overlayConditions = (overrides.overlay_filter ?? []) as CustomSignalCondition[]
  const entryFilterSummary = [
    useBuiltinMarketFilter && '内置市场环境',
    activeEntryFilters.market.length > 0 && `市场 ${activeEntryFilters.market.length} 项`,
    activeEntryFilters.stocks.length > 0 && `个股 ${activeEntryFilters.stocks.length} 项`,
    overlaySupported && overlayConditions.length > 0 && `叠加 ${overlayConditions.length} 项`,
  ].filter(Boolean).join(' · ') || '未设置'
  const basicFilter = (overrides.basic_filter ?? {}) as Record<string, any>
  const entrySignals = (overrides.entry_signals ?? []) as string[]
  const exitSignals = (overrides.exit_signals ?? []) as string[]
  const effectiveExitSignals = (overrides.exit_signals ?? detail?.exit_signals ?? []) as string[]
  const minuteTriggerSignals = detail?.minute_exit_trigger_supported_signals ?? []
  const unsupportedMinuteExitSignals = effectiveExitSignals.filter(signal => !minuteTriggerSignals.includes(signal))
  const minuteExitTriggerSupported = effectiveExitSignals.length > 0 && unsupportedMinuteExitSignals.length === 0
  useEffect(() => {
    if (highGranularity && minuteExitTriggerSupported && !isMinuteStrategy) return
    if (exitFill === 'signal_next_minute') setExitFill('close_t')
  }, [exitFill, highGranularity, minuteExitTriggerSupported, isMinuteStrategy])

  const scoring = useMemo(() => (overrides.scoring ?? {}) as Record<string, number>, [overrides.scoring])
  const scoringDirections = useMemo(
    () => (overrides.scoring_directions ?? {}) as Record<string, ScoringDirection>,
    [overrides.scoring_directions],
  )
  const scoreMinValue = overrides.score_min == null ? '' : String(overrides.score_min)
  const scoreMaxValue = overrides.score_max == null ? '' : String(overrides.score_max)
  const stopLossPct = overrides.stop_loss == null ? '' : String(round4(Math.abs(Number(overrides.stop_loss)) * 100))
  const takeProfitPct = overrides.take_profit == null ? '' : String(round4(Math.abs(Number(overrides.take_profit)) * 100))
  const holdLimitUp = Boolean(overrides.hold_limit_up)
  const takeProfitMode = (overrides.take_profit_mode === 'close' ? 'close' : 'intraday') as 'intraday' | 'close'
  const trailingStopPct = overrides.trailing_stop == null ? '' : String(round4(Math.abs(Number(overrides.trailing_stop)) * 100))
  const trailingTakeProfitActivatePct = overrides.trailing_take_profit_activate == null ? '' : String(round4(Math.abs(Number(overrides.trailing_take_profit_activate)) * 100))
  const trailingTakeProfitDrawdownPct = overrides.trailing_take_profit_drawdown == null ? '' : String(round4(Math.abs(Number(overrides.trailing_take_profit_drawdown)) * 100))
  const maxHoldDaysValue = maxHoldDays == null ? '' : String(maxHoldDays)
  const positionCapacity = isMinuteLimit
    ? Math.min(Number(maxPositions), Number(detail?.minute_position_limit ?? 1), Number(strategyParams.max_picks ?? Infinity))
    : Number(maxPositions)
  const targetPositionPct = Number(maxPositions) > 0 ? Number(maxExposure) / Number(maxPositions) : 0

  const updateOverride = (key: string, value: any) => {
    setOverrides(prev => ({ ...prev, [key]: value }))
  }
  const updateBasicFilter = (key: string, value: any) => {
    updateOverride('basic_filter', { ...basicFilter, [key]: value })
  }
  const scoreFilterSummary = scoreMinValue !== '' && scoreMaxValue !== ''
    ? `评分 ${scoreMinValue}~${scoreMaxValue}`
    : scoreMinValue !== ''
      ? `评分 ≥${scoreMinValue}`
      : scoreMaxValue !== ''
        ? `评分 ≤${scoreMaxValue}`
        : '评分不过滤'
  const stockPoolCount = symbols.split(',').map(s => s.trim()).filter(Boolean).length
  const scoringCount = Object.keys(scoring).length
  const configChips = useMemo(() => {
    if (!detail) return [] as string[]
    const chips: string[] = [
      stockPoolCount > 0 ? `限定 ${stockPoolCount} 只` : '全市场',
    ]
    if (detail.params.length > 0) chips.push(`参数 ${detail.params.length}`)
    chips.push(basicFilter.enabled !== false ? '基础过滤开' : '基础过滤关')
    chips.push(hasMinuteExit ? '动态卖点' : `买 ${entrySignals.length} / 卖 ${exitSignals.length}`)
    if (scoringCount > 0) chips.push(`评分因子 ${scoringCount}`)
    if (scoreMinValue !== '' || scoreMaxValue !== '') chips.push(scoreFilterSummary)
    if (stopLossPct !== '') chips.push(`止损 ${stopLossPct}%`)
    if (takeProfitPct !== '') chips.push(`${takeProfitMode === 'close' ? '收盘止盈' : '止盈'} ${takeProfitPct}%`)
    if (holdLimitUp) chips.push('涨停锁仓')
    if (trailingStopPct !== '') chips.push(`移损 ${trailingStopPct}%`)
    if (trailingTakeProfitActivatePct !== '' && trailingTakeProfitDrawdownPct !== '') {
      chips.push(`回撤止盈 ${trailingTakeProfitActivatePct}-${trailingTakeProfitDrawdownPct}%`)
    }
    if (maxHoldDaysValue !== '') chips.push(`最长 ${maxHoldDaysValue} 天`)
    return chips
  }, [detail, hasMinuteExit, stockPoolCount, basicFilter.enabled, entrySignals.length, exitSignals.length, scoringCount, scoreMinValue, scoreMaxValue, scoreFilterSummary, stopLossPct, takeProfitPct, takeProfitMode, holdLimitUp, trailingStopPct, trailingTakeProfitActivatePct, trailingTakeProfitDrawdownPct, maxHoldDaysValue])
  const advancedSummary = detail
    ? [
        detail.params.length > 0 ? `参数 ${detail.params.length}` : '无策略参数',
        basicFilter.enabled !== false ? '过滤开' : '过滤关',
        hasMinuteExit ? minuteDisplay?.entry_label ?? '策略买点' : `买点 ${entrySignals.length}`,
        hasMinuteExit ? '动态卖点' : `卖点 ${exitSignals.length}`,
        scoreFilterSummary,
        stopLossPct !== '' ? `止损 ${stopLossPct}%` : null,
        takeProfitPct !== '' ? `止盈 ${takeProfitPct}%` : null,
        trailingStopPct !== '' ? `移损 ${trailingStopPct}%` : null,
        trailingTakeProfitActivatePct !== '' && trailingTakeProfitDrawdownPct !== '' ? `回撤 ${trailingTakeProfitActivatePct}-${trailingTakeProfitDrawdownPct}点` : null,
        maxHoldDaysValue !== '' ? `最长 ${maxHoldDaysValue}天` : null,
      ].filter(Boolean).join(' · ')
    : '选择策略后可调整参数 / 过滤 / 买卖触发器 / 权重 / 风控'
  const selectedStrategyName = detail?.name ?? strategyList.find(st => st.id === selectedStrategy)?.name ?? '未选择策略'
  const resultStartDate = result?.config?.start ?? result?.equity_curve?.[0]?.date ?? start
  const resultEndDate = result?.config?.end ?? result?.equity_curve?.[result.equity_curve.length - 1]?.date ?? end
  const resultTradeDays = result?.equity_curve?.length ?? 0
  const resultRegimeFilter = result?.config?.regime_filter as {
    states?: string[]
    min_score?: number
  } | null | undefined
  const resultRegimeSummary = resultRegimeFilter
    ? [
        resultRegimeFilter.states?.length
          ? resultRegimeFilter.states.map(state => REGIME_STATE_LABELS[state as keyof typeof REGIME_STATE_LABELS] ?? state).join('/')
          : null,
        resultRegimeFilter.min_score != null ? `最低 ${resultRegimeFilter.min_score} 分` : null,
      ].filter(Boolean).join(' · ')
    : ''
  const resultEntryFilters = result?.config.entry_filters as EntryFilters | undefined
  const resultFilterSources = (result?.config.filter_data_sources ?? []) as { id: string; label: string }[]
  const formatEntryRule = (rule: ExtensionEntryCondition) => {
    const source = resultFilterSources.find(item => item.id === `ext:${rule.table_id}`)
    return `${source?.label ?? rule.table_id} · ${rule.field} ${rule.op === 'contains' ? '包含' : rule.op} ${rule.value}`
  }
  const selectionStats = result?.stats?.selection as Record<string, number | boolean> | undefined
  const selectionStages = selectionStats
    ? [
        {
          key: 'strategy',
          label: result?.stats?.execution_backend === 'matrix_native' ? '策略信号' : '策略命中',
          value: Number(selectionStats.strategy_matches ?? 0),
        },
        ...(selectionStats.entry_trigger_enabled === true
          ? [{ key: 'entry', label: '入场候选', value: Number(selectionStats.entry_candidates ?? 0) }]
          : []),
        { key: 'trades', label: '完成交易', value: Number(result?.stats?.n_trades ?? result?.trades.length ?? 0) },
      ]
    : []
  const executionStats = (result?.stats?.execution ?? {}) as Record<string, number>
  const executionSummary = [
    ['buy_no_slot', '满仓未买'],
    ['buy_exposure', '仓位上限'],
    ['buy_volume', '买入量不足'],
    ['buy_score_filter', '评分过滤'],
    ['buy_limit_up', '涨停未买'],
    ['buy_suspended', '停牌未买'],
    ['sell_limit_down', '跌停阻塞'],
    ['sell_suspended', '停牌阻塞'],
    ['pending_exit', '待卖阻塞'],
    ['sell_minute_trigger_fallback', '分钟信号顺延'],
  ]
    .map(([key, label]) => ({ key, label, value: Number(executionStats[key] ?? 0) }))
    .filter(item => item.value > 0)

  const priceSelector = snapshotInput ? null : (
    <div className="space-y-1.5">
      <label className="block">
        <span className="mb-1.5 block text-xs font-medium text-secondary">复权方式</span>
        <select
          value={priceBasis}
          onChange={event => setPriceBasis(readPriceBasis(event.target.value))}
          className={INPUT_CLS}
          aria-describedby={dynamicMode ? 'strategy-dynamic-price-help' : undefined}
        >
          <option value="qfq">前复权</option>
          <option value="hfq">后复权</option>
          {(dynamicAvailable || dynamicMode) && <option value="dynamic">动态复权</option>}
        </select>
      </label>
      {dynamicMode && <p id="strategy-dynamic-price-help" className="text-xs leading-5 text-secondary">
        {hasMinuteExit
          ? '历史日 K 按当日已生效的因子换算，按原始分钟价买入，按原始竞价或分钟价卖出。'
          : isMinuteStrategy
          ? '历史日 K 按当日已生效的因子换算，按原始分钟价买入、原始日 K 卖出。'
          : '按除权日计算策略信号，按原始日 K 撮合。行情与除权因子自动读取。'}
      </p>}
      {dynamicProblem && <p role="status" className="text-xs leading-5 text-warning">
        {dynamicProblem}
        {!dynamicAvailable && <Link className="ml-1 text-accent underline" to="/settings?tab=import&view=installed">查看授权</Link>}
      </p>}
    </div>
  )
  const progress = backtestTask?.progress
  const progressPercent = progress && progress.total > 0 ? Math.min(100, progress.day / progress.total * 100) : null
  const progressLabel = progress?.phase === 'dynamic_prepare' ? '正在读取原始日 K 和除权因子…'
    : progress?.phase === 'dynamic_signals' ? '正在计算动态复权信号…'
      : progress ? `回测中 · 第 ${progress.day}/${progress.total} 天 (${progress.date})` : '正在计算回测…'

  return (
    <div className="min-h-0 overflow-hidden rounded-card border border-border bg-surface/80 grid grid-cols-1 xl:grid-cols-[19.5rem_minmax(0,1fr)]">
      {/* 配置面板：按内容高度自然排列，按钮紧贴参数区末尾，随页面正常滚动 */}
      <section className="flex min-h-0 flex-col border-b border-border bg-base/25 xl:border-b-0 xl:border-r">
        <div className="space-y-2.5 px-3 py-3">
        {snapshotInput && (
          <section aria-label="数据快照" className="rounded-btn border border-border bg-surface p-2.5">
            <h2 className="text-xs font-semibold text-foreground">固定日K与复权因子</h2>
            <p className="mt-1 text-xs tabular-nums text-secondary">{snapshotInput.start} 至 {snapshotInput.end}</p>
            <p className="mt-0.5 text-[11px] text-secondary">{snapshotInput.symbols.length} 只股票 · 前复权</p>
            <details className="mt-1.5 text-[11px] text-secondary">
              <summary className="cursor-pointer hover:text-foreground">查看标的</summary>
              <p className="mt-1 break-words font-mono text-[10px] text-muted">{snapshotInput.symbols.join('、')}</p>
            </details>
            <p className="mt-1.5 text-[11px] leading-4 text-muted">
              预热和成交使用快照内日线，启用字段随本次回测固定。
            </p>
          </section>
        )}

        <div>
          <div className="mb-1.5 flex items-center justify-between">
            {snapshotInput ? <span className="text-xs font-medium text-secondary">选择策略</span> : assetSwitch}
            {/* 分钟K成交 — 日线策略专属 (分钟策略入场天然按触发分钟成交) */}
            {!snapshotInput && !dynamicMode && !isMinuteStrategy && !isPostAuction && (
            <div className="flex items-center gap-1">
              <Gauge className={`h-3 w-3 ${highGranularity ? 'text-amber-400' : 'text-muted/50'}`} />
              <button
                onClick={toggleMinuteFill}
                disabled={!hasMinuteBatch}
                title={!hasMinuteBatch
                  ? '分钟K成交价：分钟K(批量)数据不可用'
                  : '分钟K成交：细化成交价，并为兼容的卖出信号提供下一分钟成交。'
                }
                className={`group relative inline-flex h-3.5 w-6 items-center rounded-full shrink-0 transition-colors duration-200 ${
                  !hasMinuteBatch ? 'bg-elevated opacity-50 cursor-not-allowed'
                  : highGranularity ? 'bg-amber-500 cursor-pointer'
                  : 'bg-elevated cursor-pointer'
                }`}
              >
                <span className={`inline-block h-2.5 w-2.5 rounded-full bg-white shadow-sm transition-transform duration-200 ${
                  highGranularity ? 'translate-x-[13px]' : 'translate-x-0.5'
                }`} />
              </button>
              <span className={`text-[9px] font-medium ${highGranularity ? 'text-amber-400' : 'text-muted/50'}`}>分钟成交</span>
              {!hasMinuteBatch && (
                <span className="text-[8px] text-accent/70 font-medium bg-accent/10 px-1 py-px rounded">分钟K</span>
              )}
            </div>
            )}
          </div>
          <StrategyPicker
            strategies={strategyList}
            value={selectedStrategy}
            loading={strategies.isLoading}
            error={strategies.isError}
            onRetry={() => void strategies.refetch()}
            onChange={id => {
              if (id !== selectedStrategy) setCandidateFilterVersion(undefined)
              setSelectedStrategy(id)
            }}
          />
          {/* 分钟策略提示条: 数据窗口 + 成交语义 */}
          {!snapshotInput && isMinuteStrategy && (
            <div className="mt-2 flex items-start gap-1.5 rounded-btn border border-sky-500/30 bg-sky-500/5 px-2.5 py-2">
              <Clock className="mt-px h-3 w-3 shrink-0 text-sky-400" />
              <div className="text-[10px] leading-snug text-sky-400/90">
                <span className="font-medium">分钟策略回测</span>
                {isEtfMinute ? (
                  <span> 信号后从下一分钟开始撮合。T+0 基金可在买入当天止盈止损或定时卖出，T+1 基金最早下一交易日卖出。未成交的卖单顺延，期末持仓只估值。</span>
                ) : isMinuteLimit ? (
                  <>
                    {hasMinuteExit
                      ? ` 信号结束后${Number(strategyParams.wait_minutes ?? 1) === 1 ? '等一整分钟' : '立即挂单'}，只核验下一分钟限价成交。`
                      : minuteDisplay?.entry_hint ?? ' 只核验下一分钟限价成交。'}
                    {minuteExitHint}
                    {hasMinuteExit && ' 历史竞价按行情时间模拟，无法核实实时送达。'}
                    {' '}仓位模拟最多持有 {positionCapacity} 只，空余名额保留现金。
                    {hasMinuteExit && preset && simMode === 'position' && (
                      <span className="mt-1 block">
                        当前单笔预算约为账户的 {targetPositionPct.toFixed(1)}%。
                        <button type="button" className="ml-1 cursor-pointer underline underline-offset-2"
                          onClick={() => { setInitialCapital(String(preset.capital)); setMaxPositions(String(preset.positions)); setMaxExposure(String(preset.exposure)); setPositionSizing('equal') }}>
                          {preset.label}
                        </button>
                      </span>
                    )}
                  </>
                ) : (
                  <>
                    {' '}按信号分钟收盘价买入，到期按{minuteExpiry}价卖出。日线条件按前一交易日收盘数据评估。
                    {minuteDisplay?.summary && (
                      <span className="mt-1 block text-warning">
                        {minuteDisplay.summary}本次回测按页面设置执行。
                      </span>
                    )}
                  </>
                )}
                {minuteCoverage?.earliest_date
                  ? ` 本地${isEtfMinute ? ' ETF ' : ''}分钟K ${minuteCoverage.earliest_date} ~ ${minuteCoverage.latest_date}（${minuteCoverage.trading_days} 个交易日）。${hasMinuteExit ? '持仓日缺分钟数据时停止回测。' : '缺分区的日子自动跳过。'}`
                  : isEtfMinute ? ' 本地暂无 ETF 分钟K，请先在数据页同步。' : ' 本地暂无分钟K数据，请先在数据页拉取。'}
                {isEtfMinute && (
                  <div className="mt-1.5 flex flex-wrap items-center gap-2 text-xs">
                    <label className="inline-flex items-center gap-1">
                      <input type="checkbox" checked={etfTimedExit}
                        onChange={e => updateOverride('etf_exit_time', e.target.checked ? '14:50' : null)} />
                      T+0 定时离场
                    </label>
                    <input type="time" disabled={!etfTimedExit} min="09:30" max="14:55" aria-label="T+0 离场信号时间"
                      value={etfExitTime} onChange={e => updateOverride('etf_exit_time', e.target.value)}
                      className="rounded-btn border border-border bg-base px-2 py-1 text-foreground" />
                    <span className={etfClockValid ? 'text-secondary' : 'text-danger'}>
                      {!etfTimedExit ? '仅按风控或持仓期限卖出。' : etfClockValid ? '到时停止开新 T+0 仓。' : '可选 09:30–11:30 或 13:00–14:55'}
                    </span>
                  </div>
                )}
                {isEtfMinute && (
                  <div className="mt-1.5 flex flex-wrap items-center gap-2 text-xs">
                    <label className="inline-flex items-center gap-1">
                      <input type="checkbox" checked={t1Timed} onChange={e => updateOverride('etf_orders',
                        { ...etfOrders, t1_exit_time: e.target.checked ? '10:30' : null })} />
                      T+1 到期定时离场
                    </label>
                    <input type="time" disabled={!t1Timed} min="09:30" max="14:55" aria-label="T+1 离场信号时间"
                      value={t1Time ?? '10:30'} onChange={e => updateOverride('etf_orders', { ...etfOrders, t1_exit_time: e.target.value })}
                      className="rounded-btn border border-border bg-base px-2 py-1 text-foreground" />
                    {t1Timed && !validEtfTime(t1Time)
                      ? <span className="text-danger">可选 09:30–11:30 或 13:00–14:55</span>
                      : <span className="text-secondary">{t1Timed ? '到期日触发，风控可在解锁后提前卖出。' : `按到期退出设置执行，${t1ExitLabel}。`}</span>}
                  </div>
                )}
                {minuteStartMismatch && (
                  <span className="mt-0.5 block text-amber-400">
                    当前开始日期 {start} 早于分钟数据起点 {minuteEarliest}。
                    {isEtfMinute ? (
                      <button type="button" className="ml-1 underline" onClick={() => setStart(minuteEarliest)}>
                        从 {minuteEarliest} 开始
                      </button>
                    ) : '请调整开始日期，或先用「扩展分钟K历史」拉取。'}
                  </span>
                )}
              </div>
            </div>
          )}
          {isEtfMinute && (
            <EtfOrderSettings value={etfOrders} nextMinute={etfNextMinute} onChange={orders => updateOverride('etf_orders', orders)}
              queryActions={queryEtfActions} onQueryActions={setQueryEtfActions} />
          )}
          {/* 分钟K开启时的提示条 */}
          {!snapshotInput && !dynamicMode && highGranularity && hasMinuteBatch && !isMinuteStrategy && !isPostAuction && (
            <div className="mt-2 flex items-start gap-1.5 rounded-btn border border-amber-400/30 bg-amber-400/5 px-2.5 py-2">
              <Zap className="mt-px h-3 w-3 shrink-0 text-amber-400" />
              <div className="text-[10px] leading-snug text-amber-400/90">
                <span className="font-medium">分钟K成交价</span>
                ：默认在成交日细化穿越价/VWAP；选择“信号触发卖出”时，会对兼容的卖出信号做分钟回放。需本地有足够的分钟K历史。
              </div>
            </div>
          )}
        </div>

        {selectedStrategy && strategyDetail.isLoading && (
          <div className="flex items-center gap-2 rounded-btn border border-border bg-surface px-2.5 py-2 text-xs text-muted">
            <Loader2 className="h-3.5 w-3.5 animate-spin text-accent" />
            <span>加载策略配置…</span>
          </div>
        )}

        <button
          type="button"
          onClick={() => detail && setSettingsOpen(true)}
          disabled={!detail || strategyDetail.isLoading}
          className="group w-full rounded-btn border border-border bg-surface px-2.5 py-2 text-left transition-colors hover:border-accent/40 hover:bg-elevated/50 disabled:cursor-not-allowed disabled:opacity-55"
        >
          <div className="flex items-center gap-1.5 text-xs font-medium text-foreground">
            <SlidersHorizontal className="h-3.5 w-3.5 text-accent" />
            <span>回测配置</span>
            <span className="ml-auto text-[10px] font-normal text-muted group-hover:text-accent">调整参数/风控 →</span>
          </div>
          {detail ? (
            <div className="mt-1.5 flex flex-wrap gap-1">
              {configChips.map(chip => (
                <span key={chip} className="rounded bg-base/80 px-1.5 py-0.5 text-[10px] text-secondary">
                  {chip}
                </span>
              ))}
            </div>
          ) : (
            <span className="mt-1 block text-[10px] leading-4 text-muted">
              选定策略后可覆盖参数、买卖触发器、评分权重与风控
            </span>
          )}
        </button>

        <div className="rounded-btn border border-border bg-surface p-2.5">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-1.5">
              <div className="text-xs font-medium text-foreground">回测区间</div>
              {!snapshotInput && <WarmupBadge />}
            </div>
            <span className="shrink-0 rounded-full border border-accent/25 bg-accent/10 px-2 py-0.5 text-[10px] font-medium text-accent">
              {rangeTitle}
            </span>
          </div>

          <div className="mt-2 grid grid-cols-2 gap-2">
            <div>
              <label className="mb-1 block text-[11px] text-secondary">开始</label>
              <DatePicker
                value={start}
                onChange={setStart}
                min={snapshotInput?.start}
                max={end || undefined}
                placeholder="全部历史"
                className="w-full"
                buttonClassName="w-full justify-start"
                align="left"
              />
            </div>
            <div>
              <label className="mb-1 block text-[11px] text-secondary">结束</label>
              <DatePicker
                value={end}
                onChange={setEnd}
                min={start || undefined}
                max={snapshotInput?.end}
                className="w-full"
                buttonClassName="w-full justify-start"
              />
            </div>
          </div>

          {snapshotInput ? (
            <p className="mt-2 text-xs leading-5 text-secondary">选晚一些的开始日期，可用区间内较早的历史做预热。</p>
          ) : (
            <>
              <div className="mt-2 flex items-center gap-1">
                <div className="flex min-w-0 flex-1 rounded-input bg-base/60 p-0.5">
                  {visibleQuickRanges.map(range => (
                    <button
                      key={range.id}
                      type="button"
                      onClick={() => applyQuickRange(range)}
                      className={`${rangeButtonCls(range.id)} flex-1`}
                    >
                      {quickRangeLabel(range)}
                    </button>
                  ))}
                </div>
                <button
                  type="button"
                  onClick={() => setRangeSettingsOpen(v => !v)}
                  title="设置快捷区间"
                  aria-label="设置快捷区间"
                  className={`shrink-0 rounded-btn border px-2 py-1.5 transition-colors ${rangeSettingsOpen
                    ? 'border-accent/40 bg-accent/10 text-accent'
                    : 'border-border bg-base text-secondary hover:border-accent/40 hover:text-accent'
                  }`}
                >
                  <SlidersHorizontal className="h-3.5 w-3.5" />
                </button>
              </div>

              {rangeSettingsOpen && (
                <div className="mt-2 rounded-input border border-border/60 bg-base/50 p-2">
                  <div className="mb-1.5 flex items-center justify-between gap-2 text-[10px] text-muted">
                    <span>快捷区间</span>
                    <span>月 1-120 / 年 1-10</span>
                  </div>
                  <div className="space-y-1.5">
                    {quickRanges.map((range, index) => {
                      const limits = range.unit === 'all' ? null : QUICK_RANGE_LIMITS[range.unit]
                      return (
                        <div key={range.id} className="grid grid-cols-[3rem_1fr_4.5rem] items-center gap-1.5">
                          <label className="flex items-center gap-1 text-[11px] text-secondary">
                            <input
                              type="checkbox"
                              checked={range.enabled}
                              onChange={e => updateQuickRange(range.id, { enabled: e.target.checked })}
                              className="h-3 w-3 accent-accent"
                            />
                            {index + 1}
                          </label>
                          <select
                            value={range.unit}
                            onChange={e => updateQuickRange(range.id, { unit: e.target.value as QuickRangeUnit })}
                            className={INPUT_CLS}
                          >
                            <option value="month">月</option>
                            <option value="year">年</option>
                            <option value="all">全部</option>
                          </select>
                          <input
                            type="number"
                            min={limits?.min}
                            max={limits?.max}
                            disabled={range.unit === 'all'}
                            value={range.unit === 'all' ? '' : range.value}
                            onChange={e => updateQuickRange(range.id, { value: Number(e.target.value) })}
                            placeholder="—"
                            className={`${INPUT_CLS} ${range.unit === 'all' ? 'opacity-50' : ''}`}
                          />
                        </div>
                      )
                    })}
                  </div>
                </div>
              )}
            </>
          )}
        </div>

        {/* 成交与复权口径 */}
        <div className="space-y-2.5 rounded-btn border border-border bg-surface p-2.5">
          <div className="text-xs font-medium text-foreground">成交口径</div>
          {priceSelector}
          <div className="grid grid-cols-2 gap-2">
            <div>
              <div className="mb-1 flex items-center gap-1">
                <label className="text-[11px] text-secondary">建仓口径</label>
                {!isMinuteLimit && !isEtfMinute && <FillRuleHint />}
              </div>
              {isPostAuction ? (
                <div className={`${INPUT_CLS} text-secondary`} title="09:26 生成限价单，按连续竞价第一分钟开盘价检验成交">
                  09:30 连续竞价限价
                </div>
              ) : isMinuteStrategy ? (
                <div className={`${INPUT_CLS} flex items-center gap-1.5`} title={isEtfMinute ? (etfOrders.buy ? '信号后根据限价与排队设置撮合' : '入场信号后，按当日下一根有成交量的连续竞价分钟开盘价撮合') : isMinuteLimit ? '信号结束后挂限价，仅下一分钟有效' : '信号在盘中触发分钟成交，无次日开盘口径'}>
                  <Clock className="h-3 w-3 shrink-0 text-sky-400" />
                  <span className="truncate text-secondary">{minuteEntry}</span>
                </div>
              ) : (
                <select value={entryFill} onChange={e => setEntryFill(e.target.value as 'close_t' | 'open_t' | 'open_t+1')} className={INPUT_CLS}>
                  <option value="open_t">当日开盘（盘前信号）</option>
                  <option value="open_t+1">次日开盘（推荐）</option>
                  <option value="close_t">信号日收盘</option>
                </select>
              )}
            </div>
            <div>
              <label className="mb-1 block text-[11px] text-secondary">{isEtfMinute ? (etfTimedExit ? 'T+1 到期退出' : t1Timed ? 'T+0 到期退出' : '到期退出') : '清仓口径'}</label>
              {isPostAuction ? (
                <div className={`${INPUT_CLS} text-secondary`}>到期日开盘</div>
              ) : isEtfMinute && etfTimedExit && t1Timed ? (
                <div className={`${INPUT_CLS} text-secondary`}>{t1ExitLabel}</div>
              ) : isMinuteLimit ? (
                <div className={`${INPUT_CLS} truncate text-secondary`} title={minuteExitHint}>
                  {minuteExit}
                </div>
              ) : (
                <select
                  value={exitFill}
                  onChange={e => setExitFill(e.target.value as 'close_t' | 'open_t+1' | 'signal_next_minute')}
                  className={INPUT_CLS}
                >
                  <option value="close_t">{isEtfMinute ? `到期日 ${etfExitTime} 触发` : isMinuteStrategy ? minuteExpiryLabel(maxHoldDays, 'close_t') : '信号日收盘（推荐）'}</option>
                  <option value="open_t+1">{isEtfMinute ? '到期日开盘' : isMinuteStrategy ? minuteExpiryLabel(maxHoldDays, 'open_t+1') : '次日开盘'}</option>
                  {!dynamicMode && highGranularity && minuteExitTriggerSupported && !isMinuteStrategy && (
                    <option value="signal_next_minute">信号触发卖出 BETA</option>
                  )}
                </select>
              )}
            </div>
          </div>
          {!isMinuteStrategy && !isPostAuction && (entryFill === 'close_t' || exitFill === 'close_t') && (
            <div className="flex items-start gap-1 text-[10px] leading-4 text-warning">
              <AlertTriangle className="mt-0.5 h-3 w-3 shrink-0" />
              <span>信号日收盘仅适合收盘前已确认的信号</span>
            </div>
          )}
          {requestedExitFill === 'signal_next_minute' && (
            <div className="text-[10px] leading-4 text-accent">
              分钟收盘确认卖出信号后，按下一分钟开盘成交；尾盘或分钟数据缺失时顺延到下一交易日开盘
            </div>
          )}
          {!isPostAuction && !dynamicMode && highGranularity && effectiveExitSignals.length > 0 && !minuteExitTriggerSupported && (
            <div className="flex items-start gap-1 text-[10px] leading-4 text-muted">
              <AlertTriangle className="mt-0.5 h-3 w-3 shrink-0" />
              <span>当前卖出信号暂不支持分钟触发回放</span>
            </div>
          )}
        </div>

        {/* 资金、仓位与交易费率 */}
        {simMode === 'position' && (
          <fieldset disabled={isPending} className="min-w-0 space-y-2.5 rounded-btn border border-border bg-surface p-2.5 disabled:opacity-70">
            <div className="flex items-center justify-between">
              <span className="text-xs font-medium text-foreground">资金与仓位</span>
              <span className="rounded bg-elevated px-1.5 py-0.5 text-[10px] tabular-nums text-secondary">
                {isEtfMinute ? '每个名额' : '单票上限'} {budgetError ? '—' : targetPositionPct.toFixed(1) + '%'}
              </span>
            </div>
            <div className="grid grid-cols-2 gap-2">
              <div>
                <label className="mb-1 block text-[11px] text-secondary">初始资金</label>
                <input type="number" aria-label="初始资金" min={0.01} step="any" value={initialCapital} onChange={e => setInitialCapital(e.target.value)}
                  className={INPUT_CLS} />
              </div>
              <div>
                <label className="mb-1 block text-[11px] text-secondary">买入权重</label>
                <select aria-label="买入权重" value={effectiveSizing} onChange={e => setPositionSizing(e.target.value as typeof positionSizing)} className={INPUT_CLS}>
                  <option value="equal">等权买入</option>
                  <option value="score_weight">评分加权</option>
                  {supportsPolicy && <option value="policy">自定义策略</option>}
                </select>
              </div>
              <div>
                <label className="mb-1 block text-[11px] text-secondary">最大持仓数</label>
                <input type="number" aria-label="最大持仓数" min={1} step={1} value={maxPositions} onChange={e => setMaxPositions(e.target.value)}
                  className={INPUT_CLS} />
              </div>
              <div>
                <label className="mb-1 block text-[11px] text-secondary">最大总仓位(%)</label>
                <input type="number" aria-label="最大总仓位(%)" min={0} max={100} step="any" value={maxExposure} onChange={e => setMaxExposure(e.target.value)}
                  className={INPUT_CLS} />
              </div>
            </div>
            {budgetError ? <p role="alert" className="text-[11px] text-danger">{budgetError}</p> : (
              <BudgetPreview capital={Number(initialCapital)} positions={Number(maxPositions)} exposure={Number(maxExposure)}
                capacity={positionCapacity} etf={isEtfMinute} sizing={effectiveSizing} />
            )}
            {!supportsPolicy && <p className="text-[11px] text-secondary">当前策略不支持自定义仓位，按上方买入权重运行。</p>}
            {usePolicy && (
              <PositionPolicyPicker
                query={positionPoliciesQ}
                id={positionPolicyId}
                values={positionPolicyParams}
                problem={policyError}
                onSelect={id => { setPositionPolicyId(id); setPositionPolicyParams({}) }}
                onChange={setPositionPolicyParams}
              />
            )}

          </fieldset>
        )}
        {!isEtfMinute && (
          <fieldset disabled={isPending} className="min-w-0 rounded-btn border border-border bg-surface p-2.5 disabled:opacity-70">
              <button
                type="button"
                aria-expanded={feeSettingsOpen}
                onClick={() => setFeeSettingsOpen(v => !v)}
                className="flex w-full items-center justify-between gap-2 text-left text-[11px] text-secondary hover:text-foreground"
              >
                <span>交易费率与滑点</span>
                <span className="flex items-center gap-1 font-mono text-[10px] text-muted">
                  佣{fees}‱ · 税{assetType === 'etf' ? 0 : stampTax}‰ · {executionCosts.slippage_model === 'ticks'
                    ? `滑${executionCosts.slippage_ticks ?? 1}档`
                    : `滑${slippage}‱${executionCosts.slippage_model === 'rounded' ? '取整' : ''}`}
                  <ChevronDown className={`h-3 w-3 transition-transform ${feeSettingsOpen ? 'rotate-180' : ''}`} />
                </span>
              </button>
              {feeSettingsOpen ? (
                <CostSettings orders={executionCosts} onChange={value => updateOverride('execution_costs', value)}
                  fees={fees} setFees={setFees} slippage={slippage} setSlippage={setSlippage}
                  stamp={assetType === 'etf' ? '0' : stampTax} setStamp={setStampTax} asset={assetType} fixedModel={fixedModel} />
              ) : costError && <p role="alert" className="mt-2 text-[11px] text-danger">{costError}</p>}
          </fieldset>
        )}
        {isEtfMinute && (
          <fieldset disabled={isPending} className="min-w-0 disabled:opacity-70">
            <CostSettings asset="etf-minute" orders={etfOrders} onChange={orders => updateOverride('etf_orders', orders)}
              fees={fees} setFees={setFees} slippage={slippage} setSlippage={setSlippage} />
          </fieldset>
        )}
        {simMode === 'full' && (
          <div className="rounded-btn border border-accent/20 bg-accent/5 px-2.5 py-2 text-[11px] leading-relaxed text-secondary">
            <span className="font-medium text-foreground">全量模拟</span>：将每日选出的全部候选独立买入并按每日在持仓位等权盯市核算，不受资金与持仓数限制，用于评估候选与规则质量。
            {snapshotInput && <p className="mt-1">区间外卖出观察最多延续到 {snapshotInput.end}。</p>}
          </div>
        )}
        </div>

        {/* 紧贴参数区底部，不固定悬浮 */}
        <div className="space-y-2 border-t border-border/70 bg-surface/95 px-3 py-2.5">
          {backtestDataUnavailable && (
            <div className="flex items-start gap-1.5 rounded-btn border border-danger/30 bg-danger/10 px-2.5 py-1.5 text-[11px] leading-4 text-danger">
              <AlertTriangle className="mt-0.5 h-3 w-3 shrink-0" />
              <span>缺少{backtestDataLabel}，请先在数据页面同步日K并完成指标计算。</span>
            </div>
          )}

          {filterProblem && (
            <button type="button" className="block text-left text-[11px] text-danger underline underline-offset-2"
              onClick={() => {
                setEntryFiltersOpen(true)
                entryFilterTrigger.current?.focus()
              }}>{filterProblem}</button>
          )}
          {candidateFilterVersion && (
            <div className="flex flex-wrap items-center justify-between gap-1 text-[11px] text-secondary">
              <span>载入过滤版本 {candidateFilterVersion.slice(0, 10)}</span>
              <button type="button" className="rounded-btn px-1.5 py-0.5 text-accent hover:bg-elevated"
                onClick={() => setCandidateFilterVersion(null)}>使用最新数据</button>
            </div>
          )}
          <label className="flex cursor-pointer items-start gap-2 rounded-btn border border-border/60 bg-base/40 px-2.5 py-1.5 text-[11px] leading-4 text-secondary hover:text-foreground">
            <input
              type="checkbox"
              checked={auditFutureLeak}
              onChange={e => setAuditFutureLeak(e.target.checked)}
              className="mt-0.5 h-3.5 w-3.5 shrink-0 accent-accent"
            />
            <span>
              <span className="font-medium text-foreground">未来数据检查</span>
              <span className="block text-[10px] text-muted">
                {auditFutureLeak ? '开启会抽样重算 6 次；长区间调参建议关闭以省内存' : '已关闭（省内存快速模式，买卖结果完全不变）'}
              </span>
            </span>
          </label>
          {isPending ? (
            <button
              onClick={stopBacktest}
              className="w-full inline-flex items-center justify-center gap-1.5 rounded-btn border border-danger/40 bg-danger/15 px-3 py-2 text-xs font-medium text-danger transition-colors hover:bg-danger/25"
            >
              <Square className="h-3.5 w-3.5 fill-current" />
              停止回测
            </button>
          ) : (
            <div className="flex gap-2">
              <button
                onClick={() => handleRun()}
                title={candidateFilterVersion ? "使用载入方案的过滤数据版本" : "运行并固定当前的过滤数据版本"}
                disabled={!canRun}
                className="min-w-0 flex-1 inline-flex items-center justify-center gap-2 rounded-btn bg-accent px-3 py-2 text-xs font-semibold text-white shadow-sm transition-all hover:brightness-110 disabled:cursor-not-allowed disabled:opacity-45"
              >
                <Play className="h-3.5 w-3.5 fill-current" />
                <span>运行回测</span>
              </button>
              <button
                onClick={() => handleRun(true)}
                disabled={!canRun}
                title={previousFilterVersion || candidateFilterVersion ? "使用已固定的过滤数据版本重新运行" : "重新运行本次回测"}
                className="inline-flex shrink-0 items-center justify-center gap-1 rounded-btn border border-border bg-base px-2.5 py-2 text-xs font-medium text-secondary transition-colors hover:border-accent/40 hover:text-accent disabled:cursor-not-allowed disabled:opacity-45"
              >
                <RefreshCw className="h-3.5 w-3.5" />
                重跑
              </button>
            </div>
          )}
        </div>
      </section>

      {/* 结果面板 */}
      <section className="min-w-0 space-y-3.5 bg-base/15 px-4 py-3.5 xl:overflow-y-auto">
        {/* 模式切换: 仓位模拟 / 全量模拟 */}
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="inline-flex rounded-btn border border-border bg-surface p-0.5 shadow-sm">
            {([['position', '仓位模拟'], ['full', '全量模拟']] as const).map(([val, label]) => (
              <button
                key={val}
                onClick={() => setSimMode(val)}
                className={`inline-flex items-center gap-1.5 rounded-[5px] px-3 py-1.5 text-xs font-medium transition-colors cursor-pointer ${
                  simMode === val
                    ? 'bg-accent text-white shadow-sm'
                    : 'text-secondary hover:bg-elevated hover:text-foreground'
                }`}
                title={val === 'position' ? '受仓位/资金约束的真实账户模拟' : '全部候选独立执行，不受资金和持仓数量约束'}
              >
                {val === 'position' ? <Play className="h-3.5 w-3.5" /> : <BarChart3 className="h-3.5 w-3.5" />}
                {label}
              </button>
            ))}
          </div>
          <div className="flex items-center gap-2">
            {simMode === 'full' && (
              maxHoldDaysValue !== '' ? (
                <div className="rounded-btn border border-border bg-surface px-2.5 py-1 text-[11px] text-secondary">
                  策略最长 <span className="font-mono text-foreground">{maxHoldDaysValue}</span> 天
                </div>
              ) : (
                <div className="flex items-center gap-1.5 text-[11px] text-secondary">
                  <span>兜底上限</span>
                  <div className="flex rounded-btn border border-border bg-surface overflow-hidden">
                    {(['1', '5', '10', '20'] as const).map(d => (
                      <button
                        key={d}
                        onClick={() => setHoldingDays(d)}
                        className={`px-2 py-1 text-[11px] font-medium transition-colors cursor-pointer ${
                          holdingDays === d
                            ? 'bg-accent/15 text-accent'
                            : 'text-muted hover:text-secondary hover:bg-elevated'
                        }`}
                      >
                        {d}天
                      </button>
                    ))}
                  </div>
                </div>
              )
            )}
            {!snapshotInput && result && !result.error && (
              <button
                type="button"
                onClick={() => saveCandidate.mutate()}
                disabled={saveCandidate.isPending}
                className="inline-flex h-8 items-center gap-1.5 rounded-btn border border-border bg-surface px-2.5 text-[11px] font-medium text-secondary transition-colors hover:border-accent/40 hover:text-accent disabled:opacity-50"
              >
                <BookmarkPlus className="h-3.5 w-3.5" />
                {saveCandidate.isPending ? '保存中' : '保存候选'}
              </button>
            )}
          </div>
        </div>

        <div className="rounded-btn border border-border bg-surface">
          <button type="button" ref={entryFilterTrigger}
            aria-expanded={entryFiltersOpen} aria-controls={entryFilterPanelId}
            onClick={() => setEntryFiltersOpen(open => !open)}
            className="group flex min-h-11 w-full cursor-pointer items-center gap-2.5 rounded-btn px-3 py-2 text-left hover:bg-elevated/60 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-accent"
          >
            <Gauge aria-hidden="true" className="size-4 shrink-0 text-accent" />
            <span className="flex min-w-0 flex-1 flex-wrap items-center gap-x-3 gap-y-0.5">
              <span className="text-xs font-semibold text-foreground">回测过滤</span>
              <span className={`text-xs ${filterProblem ? 'text-danger' : 'text-secondary'}`}>
                {filterProblem ? '条件待完善' : entryFilterSummary}
              </span>
            </span>
            <ChevronRight aria-hidden="true" className="size-4 shrink-0 text-secondary transition-transform group-aria-expanded:rotate-90 motion-reduce:transition-none" />
          </button>
          <div id={entryFilterPanelId} hidden={!entryFiltersOpen} className="border-t border-border/60 px-3 py-3">
            {entryFiltersOpen && (
              <div className="max-w-3xl space-y-4">
                <EntryFilterSettings
                  marketSource={marketFilterSource} onMarketSource={setMarketFilterSource}
                  states={regimeStates} onStates={setRegimeStates}
                  minScore={regimeMinScore} onMinScore={setRegimeMinScore}
                  rules={entryFilters} onRules={setEntryFilters}
                  extensionAvailable={extensionFilterAvailable} error={filterProblem}
                />
                {detail && (
                  <section aria-label="叠加条件" className="space-y-2.5 border-t border-border pt-4">
                    <h3 className="text-sm font-medium text-foreground">叠加条件</h3>
                    {overlaySupported ? (
                      <>
                        <ConditionEditor
                          conditions={overlayConditions}
                          onChange={next => updateOverride('overlay_filter', next)}
                          options={{ fields: overlayFields, groups: overlayGroups, stringFields: overlayStringFields }}
                          title="叠加过滤（条件需全部满足）"
                          allowEmpty
                        />
                        <p className="text-xs leading-5 text-secondary">
                          默认继承策略的叠加条件。可将字段从「最新」切换为「前 N 日」，上限为 60 日。
                          {overlayIsMatrix && ' 矩阵策略的叠加条件使用数值字段。'}
                          {(detail.source === 'custom' || detail.source === 'ai') && ' 可在「回测配置」里把叠加条件应用到策略。'}
                        </p>
                      </>
                    ) : (
                      <p className="text-xs text-secondary">
                        {compositeStrategy ? '叠加策略的条件可在各子策略中设置。' : '分钟策略按盘中触发条件入场。'}
                      </p>
                    )}
                  </section>
                )}
              </div>
            )}
          </div>
          {result && !result.error && (resultRegimeSummary || resultEntryFilters
            || result.config.filter_data_version || !!result.config.overrides?.overlay_filter?.length) && (
            <details className="group border-t border-border/60 px-3 text-xs text-secondary">
              <summary className="flex min-h-8 cursor-pointer list-none flex-wrap items-center gap-x-2 gap-y-1 rounded-btn py-1.5 hover:text-foreground [&::-webkit-details-marker]:hidden">
                <ChevronRight aria-hidden="true" className="size-3 transition-transform group-open:rotate-90 motion-reduce:transition-none" />
                <span className="font-medium">本次回测过滤</span>
                {resultRegimeSummary && <span>内置市场环境</span>}
                {!!resultEntryFilters?.market.length && <span>市场条件 {resultEntryFilters.market.length} 项</span>}
                {!!resultEntryFilters?.stocks.length && <span>个股条件 {resultEntryFilters.stocks.length} 项</span>}
                {!!result.config.overrides?.overlay_filter?.length && <span>叠加条件 {result.config.overrides.overlay_filter.length} 项</span>}
                {result.config.filter_data_version && (
                  <span className="font-mono" title={result.config.filter_data_version}>版本 {result.config.filter_data_version.slice(0, 10)}</span>
                )}
              </summary>
              <div className="space-y-1.5 pb-2 pl-5">
                {resultRegimeSummary && <p>内置市场环境 · {resultRegimeSummary}</p>}
                {(['market', 'stocks'] as const).map(scope => {
                  const rules = resultEntryFilters?.[scope] ?? []
                  return rules.length > 0 && (
                    <div key={scope}>
                      <p className="font-medium text-foreground">{scope === 'market' ? '市场级' : '个股级'}</p>
                      <ul className="mt-1 space-y-1 break-words">
                        {rules.map((rule, index) => <li key={index}>{formatEntryRule(rule)}</li>)}
                      </ul>
                    </div>
                  )
                })}
                {resultFilterSources.length > 0 && (
                  <p>数据来源 · {resultFilterSources.map(source => source.label).join('、')}（按采集时点重建）</p>
                )}
              </div>
            </details>
          )}
        </div>

        {result?.error && (
          <div className="text-sm text-danger bg-danger/10 border border-danger/30 rounded-btn px-3 py-2">
            {result.error}
            {regimeGapStart && (
              <RegimeRecomputeButton
                from={regimeGapStart}
                to={end}
                pending={regimeRecompute.isPending || isPending}
                onClick={() => regimeRecompute.mutate()}
              />
            )}
          </div>
        )}

        {!snapshotInput && <DailyResultStaleNotice result={result} assetType={result?.config.asset_type === 'etf' ? 'etf' : 'stock'} />}
        {backtestTask?.error && (
          <div className="text-sm text-danger bg-danger/10 border border-danger/30 rounded-btn px-3 py-2">
            <div>{backtestTask.error}</div>
            {result && (
              <div className="mt-1 text-xs text-secondary">本次回测未生成新结果，下方仍展示上一次成功结果。</div>
            )}
            {regimeGapStart && (
              <RegimeRecomputeButton
                from={regimeGapStart}
                to={end}
                pending={regimeRecompute.isPending || isPending}
                onClick={() => regimeRecompute.mutate()}
              />
            )}
          </div>
        )}

        {!result && !isPending && (
          detail ? (
            <div className="rounded-card border border-border bg-surface p-5">
              <div className="flex flex-wrap items-start justify-between gap-3 border-b border-border/60 pb-4">
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <h2 className="text-base font-semibold text-foreground">{detail.name}</h2>
                    {detail.source && (
                      <span className={`rounded border px-1.5 py-px text-[10px] font-medium ${BADGE_CLS_MAP[detail.source] ?? ''}`}>
                        {SRC_MAP[detail.source] ?? detail.source}
                      </span>
                    )}
                    {isMinuteStrategy && (
                      <span className="rounded border border-sky-500/30 bg-sky-500/10 px-1.5 py-px text-[10px] text-sky-400">
                        分钟策略
                      </span>
                    )}
                    <span className="rounded-full bg-elevated px-2 py-0.5 text-[10px] text-secondary">
                      就绪 · 待运行
                    </span>
                  </div>
                  {detail.description && (
                    <p className="mt-1.5 text-xs leading-5 text-secondary">{detail.description}</p>
                  )}
                </div>
                <button
                  type="button"
                  onClick={() => setSettingsOpen(true)}
                  className="inline-flex shrink-0 items-center gap-1.5 rounded-btn border border-border bg-base px-2.5 py-1.5 text-xs text-secondary transition-colors hover:border-accent/40 hover:text-accent"
                >
                  <SlidersHorizontal className="h-3.5 w-3.5" />
                  <span>调整策略配置</span>
                </button>
              </div>

              <div className="mt-4 grid grid-cols-1 gap-3 lg:grid-cols-2">
                <div className="rounded-btn border border-border/70 bg-base/40 p-3.5 space-y-2.5">
                  <div className="text-xs font-medium text-foreground">交易与风控规则</div>
                  <div className="space-y-1.5 text-xs">
                    <div className="flex items-start gap-2">
                      <span className="w-12 shrink-0 text-muted">买入点</span>
                      <div className="flex flex-wrap gap-1">
                        {entrySignals.length > 0 ? entrySignals.map(sig => (
                          <span key={sig} className="rounded border border-bull/25 bg-bull/10 px-1.5 py-0.5 text-[11px] text-bull">
                            {cnSignal(sig, signalNames)}
                          </span>
                        )) : <span className="text-secondary">{isEtfMinute ? '分钟策略信号' : hasMinuteExit ? minuteDisplay?.entry_label ?? '策略买点' : '默认条件'}</span>}
                      </div>
                    </div>
                    <div className="flex items-start gap-2">
                      <span className="w-12 shrink-0 text-muted">卖出点</span>
                      <div className="flex flex-wrap gap-1">
                        {exitSignals.length > 0 ? exitSignals.map(sig => (
                          <span key={sig} className="rounded border border-bear/25 bg-bear/10 px-1.5 py-0.5 text-[11px] text-bear">
                            {cnSignal(sig, signalNames)}
                          </span>
                        )) : <span className="text-secondary">{hasMinuteExit
                          ? selectedTerm?.rule ?? minuteExit
                          : isEtfMinute && etfTimedExit ? `T+0 ${etfExitTime} 定时离场，也可提前触发风控`
                          : '仅按风控/持仓上限退出'}</span>}
                      </div>
                    </div>
                    <div className="flex items-start gap-2">
                      <span className="w-12 shrink-0 text-muted">风控</span>
                      <span className="text-secondary">
                        {[
                          stopLossPct !== '' ? `止损 ${stopLossPct}%` : null,
                          takeProfitPct !== '' ? `止盈 ${takeProfitPct}%` : null,
                          trailingStopPct !== '' ? `移损 ${trailingStopPct}%` : null,
                          trailingTakeProfitActivatePct !== '' && trailingTakeProfitDrawdownPct !== ''
                            ? `回撤止盈 ${trailingTakeProfitActivatePct}-${trailingTakeProfitDrawdownPct}%`
                            : null,
                          maxHoldDaysValue !== '' ? `最长持仓 ${maxHoldDaysValue} 天` : null,
                        ].filter(Boolean).join(' · ') || '未设固定止盈止损'}
                      </span>
                    </div>
                  </div>
                </div>

                <div className="rounded-btn border border-border/70 bg-base/40 p-3.5 space-y-2.5">
                  <div className="text-xs font-medium text-foreground">本次模拟参数</div>
                  <dl className="grid grid-cols-2 gap-x-3 gap-y-2 text-xs">
                    <div>
                      <dt className="text-[10px] text-muted">回测区间</dt>
                      <dd className="mt-0.5 font-mono text-foreground">{rangeTitle}</dd>
                    </div>
                    <div>
                      <dt className="text-[10px] text-muted">复权与模式</dt>
                      <dd className="mt-0.5 text-foreground">
                        {priceBasisLabels[priceBasis]} · {simMode === 'position' ? '仓位模拟' : '全量模拟'}
                      </dd>
                    </div>
                    <div>
                      <dt className="text-[10px] text-muted">股票池</dt>
                      <dd className="mt-0.5 text-foreground">{stockPoolCount > 0 ? `限定 ${stockPoolCount} 只` : '全市场'}</dd>
                    </div>
                    <div>
                      <dt className="text-[10px] text-muted">成交口径</dt>
                      <dd className="mt-0.5 text-foreground">
                        {isPostAuction ? '09:30 连续竞价限价' : isMinuteStrategy ? minuteEntry : entryFill === 'open_t' ? '当日开盘' : entryFill === 'close_t' ? '信号日收盘' : '次日开盘'}
                        {' / '}
                        {isPostAuction ? '到期日开盘' : isEtfMinute ? `T+0 ${etfTimedExit ? etfExitTime : '风控或到期'} · T+1 ${t1ExitLabel}` : isMinuteLimit ? minuteExit : isMinuteStrategy ? minuteExpiry : exitFill === 'signal_next_minute' ? '分钟触发' : exitFill === 'open_t+1' ? '次日开盘' : '信号日收盘'}
                      </dd>
                    </div>
                  </dl>
                </div>
              </div>

              <div className="mt-4 flex flex-wrap items-center justify-between gap-2 rounded-btn bg-base/50 px-3 py-2 text-[11px] text-muted">
                <span>点击左下角「运行回测」开始全周期模拟；服务器建议优先使用最近 3 个月。</span>
                {detail.params.length > 0 && (
                  <span className="tabular-nums text-secondary">含 {detail.params.length} 项可调策略参数</span>
                )}
              </div>
            </div>
          ) : (
            <div className="rounded-card border border-dashed border-border bg-surface/50 px-6 py-10">
              <EmptyState
                icon={FlaskConical}
                title="选择策略并开始回测"
                hint="策略回测复用策略定义（买入/卖出触发器、止损、最大持仓）做全周期模拟。在左侧「选择策略」中支持关键词搜索与分组筛选。"
              />
            </div>
          )
        )}

        {isPending && (
          <motion.div
            initial={{ opacity: 0, y: -4 }}
            animate={{ opacity: 1, y: 0 }}
            className="rounded-card border border-accent/40 bg-accent/10 px-4 py-2.5"
          >
            <div className="flex items-center gap-2.5">
              <span className="relative flex h-4 w-4 shrink-0">
                <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-accent/50" />
                <Loader2 className="relative h-4 w-4 animate-spin text-accent" />
              </span>
              <div className="min-w-0">
                <div className={backtestTask?.reconnecting ? 'text-xs font-medium text-warning' : 'text-xs font-medium text-accent'}>
                  {backtestTask?.reconnecting
                    ? '连接中断，重试中…'
                    : progressLabel}
                </div>
                <div className="mt-0.5 text-[11px] text-secondary">
                  {backtestTask?.reconnecting
                    ? '正在尝试恢复连接，若持续失败可停止后重试'
                    : result ? '当前展示上次结果，完成后自动替换' : '正在加载回测数据…'}
                </div>
              </div>
              {progressPercent !== null && (
                <span className="ml-auto shrink-0 font-mono text-sm font-semibold text-accent">
                  {progressPercent.toFixed(0)}%
                </span>
              )}
              <button
                type="button"
                onClick={stopBacktest}
                className="inline-flex shrink-0 items-center gap-1 rounded-btn border border-danger/40 bg-danger/10 px-2 py-1 text-[11px] text-danger transition-colors hover:bg-danger/20"
              >
                <Square className="h-3 w-3 fill-current" />
                停止
              </button>
            </div>
            {progressPercent !== null && (
              <div className="mt-2 h-1.5 w-full overflow-hidden rounded-full bg-base/60">
                <div
                  className="h-full rounded-full bg-accent transition-all duration-300 ease-out"
                  style={{ width: `${progressPercent}%` }}
                />
              </div>
            )}
          </motion.div>
        )}

        {result && !result.error && resultPriceBasis === 'dynamic' && (
          <p className="text-xs leading-5 text-secondary">
            {result.config?.minute_exit
              ? '按原始分钟价买入，按原始竞价或分钟价卖出。'
              : result.strategy_info?.execution_backend === 'minute_filter'
              ? '按原始分钟价买入、原始日 K 卖出。'
              : '成交使用原始日 K。'}
            跨除权收益按本地因子计算，因子按除权生效日重建。
          </p>
        )}
        {result?.config?.minute_exit === 'etf_intraday' ? (
          <p className="text-xs leading-5 text-secondary">
            ETF 分钟回测 · 当天买卖 {result.stats?.same_day_trades ?? 0} 笔 · 期末未平仓 {result.stats?.pending_exit_positions ?? 0} 笔。
            交易记录使用未复权成交价，未平仓不计入胜率。
            {!!result.stats?.etf_orders?.buy && ` 买单失效 ${result.stats.execution?.buy_limit_expired ?? 0} 笔。`}
            {result.stats?.etf_orders?.queue === 'depth' && ' 按盘中五档模拟排队。'}
            {result.stats?.etf_orders?.queue === 'estimate' && ' 按分钟量估算排队。'}
            {!!result.stats?.pending_shares && ` 期末还持有 ${result.stats.pending_shares.toLocaleString()} 份。`}
            {!!result.stats?.execution?.queue_wait_minutes && ` 触价后仍需排队的委托累计等待 ${result.stats.execution.queue_wait_minutes} 分钟。`}
            {!!result.stats?.etf_actions?.length && ` 分红已到账 ${fmtMoney(result.stats.dividend_paid)} 元，待到账 ${fmtMoney(result.stats.dividend_receivable)} 元，份额折算 ${result.stats.etf_actions.filter((a: { quantity_ratio: number }) => a.quantity_ratio !== 1).length} 次。`}
            {!!result.stats?.execution?.missing_holding_minutes && ` 有 ${result.stats.execution.missing_holding_minutes} 笔持仓日缺有效分钟行情，未模拟当日卖出。`}
          </p>
        ) : result?.config?.minute_exit && (
          <p className="text-xs leading-5 text-secondary">
            动态卖点按信号和实际模拟成交分开记录。{result.config?.strategy_id === strategyDetail.data?.id && minuteDisplay?.timing_note}
            {!!result.stats?.open_positions?.length && ` 期末仍有 ${result.stats.open_positions.length} 笔持仓，仅按收盘估值，未计入平仓胜率。`}
          </p>
        )}
        {!!result?.stats?.etf_open_positions?.length && (
          <details className="text-xs leading-5 text-secondary">
            <summary className="cursor-pointer text-accent">查看 ETF 期末持仓</summary>
            {result.stats.etf_open_positions.map((p, index) => (
              <div className="num" key={p.symbol + index}>
                {p.symbol} · 持有 {p.remaining_shares.toLocaleString()} 份 · 估值单价 {fmtPrice(p.mark, 3)}
                {p.last_sell_limit != null && ` · 最后卖出限价 ${fmtPrice(p.last_sell_limit, 3)}`}
                {p.queue_remaining != null && ` · 前方剩余 ${p.queue_remaining.toLocaleString()} 份`}
              </div>
            ))}
          </details>
        )}
        {result?.stats?.opening_orders?.covered_trading_days != null && (
          <p className="text-xs leading-5 text-secondary">
            竞价回测数据覆盖{' '}
            <strong className="font-medium tabular-nums text-foreground">
              {result.stats.opening_orders.covered_trading_days} / {result.stats.opening_orders.trading_days}
            </strong>{' '}个交易日
            {result.stats.opening_orders.missing_status_candidates > 0 && (
              <span>，{result.stats.opening_orders.missing_status_candidates} 个候选因缺少历史 ST 或退市状态已跳过</span>
            )}
            {result.stats.opening_orders.missing_auction_dates?.length > 0 && (
              <span>，{result.stats.opening_orders.missing_auction_dates.length} 天缺少正式竞价数据</span>
            )}
          </p>
        )}
        {result && <BacktestEvidencePanel key={result.run_id} evidence={result.evidence} />}

        {/* 旧全量模拟结果: 固定前瞻收益统计 (兼容历史缓存结果) */}
        {result && !result.error && result.stats && result.stats.mode === 'full' && result.stats.full_kind !== 'candidate_execution' && (
          <motion.div
            initial={{ opacity: 0, y: 8 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ duration: 0.25, ease: [0.16, 1, 0.3, 1] }}
            className="space-y-4"
          >
            <div className="flex items-center gap-3">
              <span className="text-sm font-medium text-foreground">{result.strategy_info?.name ?? '策略'}</span>
              <span className="text-[10px] px-1 py-px rounded border border-accent/30 bg-accent/10 text-accent">全量模拟</span>
              <span className="text-[10px] text-secondary">{resultPriceBasisLabel}</span>
              <span className="text-[10px] text-secondary">持有 {result.config?.holding_days ?? 5} 天</span>
              <button
                type="button"
                onClick={exportResultCsv}
                title="导出回测结果 CSV (概要 + 净值曲线 + 交易明细 + 分标的统计)"
                className="ml-1 inline-flex h-6 shrink-0 items-center gap-1 rounded border border-border bg-base px-2 text-[10px] text-secondary transition-colors hover:border-accent/40 hover:text-accent"
              >
                <Download className="h-3 w-3" />
                导出
              </button>
              <span className="ml-auto text-[11px] text-muted font-mono">
                {String(result.config?.start).slice(0,10)} ~ {String(result.config?.end).slice(0,10)}
              </span>
            </div>

            {/* 统计卡片 */}
            <div className="grid grid-cols-2 md:grid-cols-4 gap-2">
              <Stat label={<MetricLabel label="平均收益" metric="avgReturn" />} value={fmtPct(result.stats.avg_return)} color={statValueColor(result.stats.avg_return)} />
              <Stat label={<MetricLabel label="中位数" metric="medianReturn" />} value={fmtPct(result.stats.median_return)} color={statValueColor(result.stats.median_return)} />
              <Stat label={<MetricLabel label="胜率" metric="winRate" />} value={fmtPct(result.stats.win_rate)} color={statValueColor(result.stats.win_rate)} />
              <Stat label={<MetricLabel label="盈亏比" metric="profitFactor" />} value={result.stats.profit_factor != null ? Number(result.stats.profit_factor).toFixed(2) : '—'} />
              <Stat label={<MetricLabel label="超额(vs基准)" metric="excessReturn" />} value={excessReturn != null ? fmtPct(excessReturn) : '—'} color={statValueColor(excessReturn)} />
              <Stat label={<MetricLabel label="夏普" metric="sharpe" />} value={result.stats.sharpe != null ? Number(result.stats.sharpe).toFixed(2) : '—'} />
              <Stat label={<MetricLabel label="最大回撤" metric="maxDrawdown" />} value={fmtPct(result.stats.max_drawdown)} color={statValueColor(result.stats.max_drawdown)} />
              <Stat label={<MetricLabel label="累计收益" metric="totalReturn" />} value={fmtPct(result.stats.total_return)} color={statValueColor(result.stats.total_return)} />
            </div>

            <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-muted">
              <span>候选样本 <b className="text-foreground num">{result.stats.n_candidates ?? 0}</b> (标的×信号日)</span>
              <span>信号天数 <b className="text-foreground num">{result.stats.n_days ?? 0}</b></span>
              <span>日均候选 <b className="text-foreground num">{result.stats.avg_daily_candidates ?? 0}</b></span>
              <span>最佳 <b className={`num ${priceColorClass(result.stats.best)}`}>{fmtPct(result.stats.best)}</b></span>
              <span>最差 <b className={`num ${priceColorClass(result.stats.worst)}`}>{fmtPct(result.stats.worst)}</b></span>
              <span>基准(上证) <b className="text-foreground num">{benchmarkReturn != null ? fmtPct(benchmarkReturn) : '—'}</b></span>
            </div>

            {/* 累计超额曲线 (复用 StrategyNavChart) */}
            {result.equity_curve.length > 1 && (
              <div className="rounded-card border border-border p-3">
                <div className="mb-2 text-xs font-medium text-secondary">累计收益曲线(日均复利)</div>
                <StrategyNavChart result={result} />
              </div>
            )}

            {/* 收益分布直方图 */}
            {Array.isArray(result.stats.return_distribution) && result.stats.return_distribution.length > 0 && (
              <div className="rounded-card border border-border p-3">
                <div className="mb-2 flex items-center justify-between">
                  <span className="text-xs font-medium text-secondary">候选标的收益分布(持有 {result.config?.holding_days ?? 5} 天)</span>
                  <span className="text-[10px] text-muted">红=正收益 · 绿=负收益</span>
                </div>
                <ReturnDistributionChart distribution={result.stats.return_distribution} />
              </div>
            )}

            <div className="text-[11px] text-muted">run_id: {result.run_id}</div>
          </motion.div>
        )}

        {result && !result.error && result.stats && !result.stats.error && (result.stats.mode !== 'full' || result.stats.full_kind === 'candidate_execution') && (
          <motion.div
            initial={{ opacity: 0, y: 8 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ duration: 0.25, ease: [0.16, 1, 0.3, 1] }}
            className="space-y-4"
          >
            {/* 策略信息 */}
            {result.strategy_info && (
              <div className="rounded-card border border-border bg-surface px-4 py-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex min-w-0 flex-wrap items-center gap-2">
                    <span className="text-base font-semibold text-foreground">{result.strategy_info.name}</span>
                    {result.strategy_info.source && (
                      <span className={`rounded border px-1.5 py-px text-[10px] font-medium ${BADGE_CLS_MAP[result.strategy_info.source] ?? ''}`}>
                        {SRC_MAP[result.strategy_info.source] ?? ''}
                      </span>
                    )}
                    <span className="rounded bg-elevated px-1.5 py-0.5 text-[10px] text-secondary">{resultPriceBasisLabel}</span>
                    {result.strategy_info.execution_backend === 'minute_filter' && !result.config?.minute_exit
                      && (result.config?.exit_fill === 'close_t' || result.config?.exit_fill === 'open_t+1') && (
                      <span className="rounded bg-elevated px-1.5 py-0.5 text-[10px] text-secondary">
                        {minuteExpiryLabel(result.strategy_info.max_hold_days, result.config.exit_fill)}卖出
                      </span>
                    )}
                    {result.stats.full_kind === 'candidate_execution' && (
                      <span className="rounded border border-accent/30 bg-accent/10 px-1.5 py-px text-[10px] text-accent">全量独立执行</span>
                    )}
                  </div>
                  <div className="flex flex-wrap items-center gap-3 text-[11px] text-muted">
                    {resultTradeDays > 0 && (
                      <span className="flex items-center gap-1.5">
                        <span className="font-mono text-secondary">{String(resultStartDate).slice(0, 10)} ~ {String(resultEndDate).slice(0, 10)}</span>
                        <span>{resultTradeDays} 天</span>
                      </span>
                    )}
                    {result.elapsed_ms > 0 && (
                      <span className="flex items-center gap-1">
                        <Clock className="h-3 w-3" />
                        <span>耗时</span>
                        <span className="num text-secondary">{fmtDuration(result.elapsed_ms)}</span>
                      </span>
                    )}
                    <button
                      type="button"
                      onClick={exportResultCsv}
                      title="导出回测结果 CSV (概要 + 净值曲线 + 交易明细 + 分标的统计)"
                      className="inline-flex h-7 shrink-0 items-center gap-1 rounded-btn border border-border bg-base px-2.5 text-[11px] font-medium text-secondary transition-colors hover:border-accent/40 hover:text-accent"
                    >
                      <Download className="h-3 w-3" />
                      导出 CSV
                    </button>
                  </div>
                </div>
                <PositionResult result={result} />
                {(
                  (result.strategy_info.composite_children && result.strategy_info.composite_children.length > 0)
                  || result.strategy_info.stop_loss != null
                  || result.strategy_info.take_profit != null
                  || result.strategy_info.hold_limit_up
                  || result.strategy_info.trailing_stop != null
                  || (result.strategy_info.trailing_take_profit_activate != null && result.strategy_info.trailing_take_profit_drawdown != null)
                  || result.strategy_info.max_hold_days != null
                ) && (
                  <div className="mt-2.5 flex flex-wrap items-center gap-1.5 border-t border-border/50 pt-2">
                    {result.strategy_info.composite_children && result.strategy_info.composite_children.length > 0 && (
                      <>
                        <Layers className="h-3 w-3 shrink-0 text-teal-400" />
                        <span className="text-[10px] text-muted">叠加 {result.strategy_info.composite_children.length} 策略</span>
                        {result.strategy_info.composite_children.map(c => (
                          <span key={c.id} className="rounded border border-teal-500/25 bg-teal-500/10 px-1.5 py-px text-[10px] text-teal-400">
                            {c.id}<span className="ml-0.5 text-teal-400/70">{(c.weight * 100).toFixed(0)}%</span>
                          </span>
                        ))}
                      </>
                    )}
                    {result.strategy_info.stop_loss != null && (
                      <span className="rounded bg-base/80 px-2 py-0.5 text-[10px] text-secondary">止损 {fmtPct(result.strategy_info.stop_loss)}</span>
                    )}
                    {result.strategy_info.take_profit != null && (
                      <span className="rounded bg-base/80 px-2 py-0.5 text-[10px] text-secondary">
                        {result.strategy_info.take_profit_mode === 'close' ? '收盘止盈' : '止盈'} {fmtPct(result.strategy_info.take_profit)}
                      </span>
                    )}
                    {result.strategy_info.hold_limit_up && (
                      <span className="rounded bg-base/80 px-2 py-0.5 text-[10px] text-secondary">涨停锁仓</span>
                    )}
                    {result.strategy_info.trailing_stop != null && (
                      <span className="rounded bg-base/80 px-2 py-0.5 text-[10px] text-secondary">移损 {fmtPct(result.strategy_info.trailing_stop)}</span>
                    )}
                    {result.strategy_info.trailing_take_profit_activate != null && result.strategy_info.trailing_take_profit_drawdown != null && (
                      <span className="rounded bg-base/80 px-2 py-0.5 text-[10px] text-secondary">
                        回撤 {fmtPct(result.strategy_info.trailing_take_profit_activate)}-{fmtPct(result.strategy_info.trailing_take_profit_drawdown)}
                      </span>
                    )}
                    {result.strategy_info.max_hold_days != null && (
                      <span className="rounded bg-base/80 px-2 py-0.5 text-[10px] text-secondary">最长 {result.strategy_info.max_hold_days} 天</span>
                    )}
                  </div>
                )}
              </div>
            )}

            {/* 统计卡片: 核心指标 + 次级指标 */}
            <div className="space-y-2.5 rounded-card border border-border bg-surface p-3.5">
              <div className="grid grid-cols-2 gap-2.5 lg:grid-cols-4">
                <Stat featured label={<MetricLabel label="总收益" metric="totalReturn" />} value={strategyReturn != null ? fmtPct(strategyReturn) : '—'}
                  color={statValueColor(strategyReturn)} />
                <Stat featured label={<MetricLabel label="年化" metric="annualReturn" />} value={pick('annual_return') != null ? fmtPct(pick('annual_return') as number) : '—'}
                  color={statValueColor(pick('annual_return') as number)} />
                <Stat featured label={<MetricLabel label="超额收益" metric="excessReturn" />} value={excessReturn != null ? fmtPct(excessReturn) : '—'}
                  color={statValueColor(excessReturn)} />
                <Stat featured label={<MetricLabel label="最大回撤" metric="maxDrawdown" />} value={pick('max_drawdown') != null ? fmtPct(pick('max_drawdown') as number) : '—'}
                  color="hsl(var(--bear))" />
              </div>
              <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
                <Stat label={<MetricLabel label="同期上证" metric="benchmarkReturn" />} value={benchmarkReturn != null ? fmtPct(benchmarkReturn) : '—'}
                  color={statValueColor(benchmarkReturn)} />
                <Stat label={<MetricLabel label="年化 Alpha" metric="alpha" />} value={alpha != null ? fmtPct(alpha) : '—'}
                  color={statValueColor(alpha)} />
                <Stat label={<MetricLabel label="夏普" metric="sharpe" />} value={pick('sharpe') != null ? Number(pick('sharpe')).toFixed(2) : '—'} />
                <Stat label={<MetricLabel label="索提诺" metric="sortino" />} value={pick('sortino') != null ? Number(pick('sortino')).toFixed(2) : '—'} />
                <Stat
                  label={<MetricLabel label="蒙卡回撤 中位/95%" metric="mcDrawdown" />}
                  value={`${pick('mc_maxdd_p50') != null ? fmtPct(pick('mc_maxdd_p50') as number) : '—'}/${pick('mc_maxdd_p95') != null ? fmtPct(pick('mc_maxdd_p95') as number) : '—'}`}
                  color="hsl(var(--bear))"
                />
                <Stat label={<MetricLabel label="胜率" metric="winRate" />} value={pick('win_rate') != null ? fmtPct(pick('win_rate') as number) : '—'} />
                <Stat
                  label={<MetricLabel label="盈亏比" metric="profitFactor" />}
                  value={pick('profit_factor') != null ? Number(pick('profit_factor')).toFixed(2) : '—'}
                  color={pick('profit_factor') != null ? statValueColor(Number(pick('profit_factor')) - 1) : undefined}
                />
                <Stat label={<MetricLabel label="交易数" metric="tradeCount" />} value={pick('n_trades') != null ? String(pick('n_trades')) : '—'} />
                {result.stats.full_kind === 'candidate_execution' ? (
                  <Stat label={<MetricLabel label="平均持仓" metric="avgDuration" />} value={pick('avg_duration') != null ? `${Number(pick('avg_duration')).toFixed(1)}天` : '—'} />
                ) : (
                  <Stat label={<MetricLabel label="最终权益" metric="finalEquity" />} value={pick('final_equity') != null ? fmtPrice(pick('final_equity') as number) : '—'} />
                )}
              </div>
            </div>

            {result.stats.etf_costs && (
              <CostBreakdown costs={result.stats.etf_costs} orders={result.stats.etf_orders} bps={result.config.slippage_bps} />
            )}
            {result.stats.execution_costs && (
              <CostBreakdown costs={result.stats.execution_costs} bps={result.stats.execution_costs.slippage_bps} />
            )}
            {result.stats.benchmark_return === null && (
              <p className="text-xs text-secondary">
                {result.equity_curve.length < 2
                  ? '至少需要两个交易日才能对比同期上证指数。'
                  : '上证指数日线未覆盖回测首尾，请补齐指数日线后重新回测。'}
              </p>
            )}

            {selectionStages.length > 0 && (
              <div className="flex flex-wrap items-center gap-x-2 gap-y-2 rounded-card border border-border bg-surface px-3.5 py-2.5 text-[11px] text-secondary">
                <span className="mr-1 font-medium text-foreground">选择漏斗</span>
                {selectionStages.map((stage, index) => (
                  <div key={stage.key} className="flex items-center">
                    {index > 0 && <ChevronRight className="mx-1.5 h-3 w-3 text-muted/60" />}
                    <span className="rounded bg-base/70 px-2 py-0.5">
                      {stage.label} <b className="ml-0.5 font-mono text-foreground">{stage.value}</b>
                    </span>
                  </div>
                ))}
                {Number(selectionStats?.entry_trigger_filtered ?? 0) > 0 && (
                  <span className="ml-auto rounded border border-amber-400/25 bg-amber-400/10 px-2 py-0.5 text-amber-400">
                    {result.config?.minute_exit === 'etf_intraday' ? '分钟信号过滤' : result.config?.minute_exit ? '限价未成交' : '入场触发器过滤'} {Number(selectionStats?.entry_trigger_filtered)} 个
                  </span>
                )}
              </div>
            )}

            {executionSummary.length > 0 && (
              <div className="rounded-card border border-amber-400/25 bg-amber-400/5 px-3.5 py-2.5 text-[11px] leading-5 text-secondary">
                <span className="font-medium text-amber-400">成交约束：</span>
                {executionSummary.map((item, index) => (
                  <span key={item.key} className="ml-2">
                    {index > 0 ? '· ' : ''}{item.label} <span className="font-mono text-foreground">{item.value}</span> 次
                  </span>
                ))}
              </div>
            )}

            {/* 净值曲线 */}
            {result.equity_curve.length > 0 && (
              <div className="overflow-hidden rounded-card border border-border bg-surface">
                <StrategyNavChart result={result} />
              </div>
            )}

            {Array.isArray(result.stats.return_distribution) && result.stats.return_distribution.length > 0 && (
              <div className="rounded-card border border-border bg-surface p-3.5">
                <div className="mb-2 flex items-center justify-between">
                  <span className="text-xs font-medium text-foreground">独立候选交易收益分布</span>
                  <span className="text-[10px] text-muted">红=正收益 · 绿=负收益</span>
                </div>
                <ReturnDistributionChart distribution={result.stats.return_distribution} />
              </div>
            )}

            {/* Tab: 按日期 / 交易明细 / 策略分析 / 因子归因 */}
            {(result.trades.length > 0 || result.per_symbol_stats.length > 0 || (result.factor_attribution?.factors.length ?? 0) > 0) && (
              <div className="overflow-hidden rounded-card border border-border bg-surface">
                <div className="flex items-center gap-1 border-b border-border bg-base/40 px-4 pt-2">
                  {(['daily', 'trades', 'picks', 'attribution'] as const).map(t => {
                    const attributionCount = result.factor_attribution?.factors.length ?? 0
                    if (t === 'attribution' && attributionCount === 0) return null
                    return (
                      <button
                        key={t}
                        onClick={() => setResultTab(t)}
                        className={`px-3 py-1.5 text-xs font-medium border-b-2 transition-colors cursor-pointer ${
                          resultTab === t
                            ? 'border-accent text-accent'
                            : 'border-transparent text-secondary hover:text-foreground'
                        }`}
                      >
                        {t === 'daily'
                          ? `每日交易 (${dailyTradeRows.length})`
                          : t === 'trades'
                          ? `交易明细 (${sortedTrades.length})`
                          : t === 'picks'
                          ? `策略分析 (${result.per_symbol_stats.length})`
                          : `因子归因 (${attributionCount})`}
                      </button>
                    )
                  })}
                </div>

                {resultTab === 'daily' && (
                  <div>
                    <div className="overflow-x-auto">
                    <table className="w-full min-w-[960px] text-sm text-foreground">
                      <thead className="bg-elevated">
                        <tr className="text-left text-secondary">
                          <th className="px-3 py-2.5 font-medium w-[8.5rem]">日期</th>
                          <th className="px-3 py-2.5 font-medium">买入</th>
                          <th className="px-3 py-2.5 font-medium">卖出</th>
                          <th className="px-3 py-2.5 font-medium text-right w-[8rem]">当日收益</th>
                          <th className="px-3 py-2.5 font-medium text-right w-[8rem]">累计收益</th>
                        </tr>
                      </thead>
                      <tbody>
                        {visibleDailyRows.map(row => (
                          <tr key={row.date} className="border-t border-border hover:bg-elevated/50 transition-colors">
                            <td className="px-3 py-2.5 whitespace-nowrap">
                              <div className="font-mono text-foreground">{row.date}</div>
                              <div className="mt-0.5 text-[11px] text-muted">
                                买 {row.buys.length} / 卖 {row.sells.length}
                              </div>
                            </td>
                            <td className="px-3 py-2.5">
                              {row.buys.length === 0 ? (
                                <span className="text-muted">—</span>
                              ) : (
                                <div className="flex flex-wrap gap-1.5">
                                  {row.buys.map((t, i) => (
                                    <DailyTradeChip etf={result.config.asset_type === 'etf'} key={`buy-${t.symbol}-${t.entry_date}-${t.exit_date}-${i}`} trade={t} side="buy" strategyName={result?.strategy_info?.name ?? selectedStrategyName} onClick={() => setChartOverlay({ kind: 'trade', trade: t, source: 'daily' })} signalNames={signalNames} active={t === selectedTrade} />
                                  ))}
                                </div>
                              )}
                            </td>
                            <td className="px-3 py-2.5">
                              {row.sells.length === 0 ? (
                                <span className="text-muted">—</span>
                              ) : (
                                <div className="flex flex-wrap gap-1.5">
                                  {row.sells.map((t, i) => (
                                    <DailyTradeChip etf={result.config.asset_type === 'etf'} key={`sell-${t.symbol}-${t.entry_date}-${t.exit_date}-${i}`} trade={t} side="sell" onClick={() => setChartOverlay({ kind: 'trade', trade: t, source: 'daily' })} signalNames={signalNames} active={t === selectedTrade} />
                                  ))}
                                </div>
                              )}
                            </td>
                            <td className={`px-3 py-2.5 text-right num font-semibold whitespace-nowrap ${priceColorClass(row.realizedPnl)}`}>
                              {fmtSignedMoney(row.realizedPnl)}
                            </td>
                            <td className={`px-3 py-2.5 text-right num font-semibold whitespace-nowrap ${priceColorClass(row.cumulativePnl)}`}>
                              {fmtSignedMoney(row.cumulativePnl)}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                    </div>
                    {dailyTradeRows.length > 0 && (
                      <div className="flex flex-wrap items-center justify-between gap-3 border-t border-border px-4 py-2 text-xs text-muted">
                        <span>
                          显示 {dailyStart + 1}-{dailyEnd} 天 / 共 {dailyTradeRows.length} 天，每页 10 天
                        </span>
                        <div className="flex flex-wrap items-center gap-2">
                          <button
                            type="button"
                            onClick={() => setDailyPage(p => Math.max(0, p - 1))}
                            disabled={safeDailyPage <= 0}
                            className="rounded-btn border border-border bg-surface px-2.5 py-1 text-xs text-secondary transition-colors hover:border-accent/40 hover:text-accent disabled:cursor-not-allowed disabled:opacity-45"
                          >
                            上一页
                          </button>
                          <span className="num text-secondary">
                            {safeDailyPage + 1} / {dailyPageCount}
                          </span>
                          <button
                            type="button"
                            onClick={() => setDailyPage(p => Math.min(dailyPageCount - 1, p + 1))}
                            disabled={safeDailyPage >= dailyPageCount - 1}
                            className="rounded-btn border border-border bg-surface px-2.5 py-1 text-xs text-secondary transition-colors hover:border-accent/40 hover:text-accent disabled:cursor-not-allowed disabled:opacity-45"
                          >
                            下一页
                          </button>
                        </div>
                      </div>
                    )}
                  </div>
                )}

                {resultTab === 'trades' && (
                  <div className="overflow-x-auto">
                    <table className="w-full min-w-[960px] text-sm text-foreground">
                      <thead className="bg-elevated">
                        <tr className="text-left text-secondary">
                          <th className="px-4 py-2.5 font-medium">标的</th>
                          <th className="px-4 py-2.5 font-medium">买入</th>
                          <th className="px-4 py-2.5 font-medium">卖出</th>
                          <th className="px-4 py-2.5 font-medium text-right">仓位 / 手数</th>
                          <th className="px-4 py-2.5 font-medium text-right">单票盈亏</th>
                          <th className="px-4 py-2.5 font-medium text-right">持仓</th>
                          <th className="px-4 py-2.5 font-medium">原因</th>
                        </tr>
                      </thead>
                      <tbody>
                        {visibleTrades.map((t: StrategyBacktestTrade, i: number) => (
                          <tr
                            key={`${t.symbol}-${t.entry_date}-${tradeStart + i}`}
                            onClick={() => setChartOverlay({ kind: 'trade', trade: t, source: 'trades' })}
                            onKeyDown={(e) => {
                              if (e.key === 'Enter' || e.key === ' ') {
                                e.preventDefault()
                                setChartOverlay({ kind: 'trade', trade: t, source: 'trades' })
                              }
                            }}
                            role="button"
                            tabIndex={0}
                            title="点击查看该笔交易的K线回放"
                            className={`border-t border-border hover:bg-elevated/50 transition-colors group cursor-pointer focus:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 focus-visible:ring-inset ${
                              t === selectedTrade ? 'bg-accent/10' : ''
                            }`}
                          >
                            <td className="px-4 py-2.5">
                              <div className="font-medium text-foreground transition-colors group-hover:text-accent">
                                {t.name || t.symbol}
                              </div>
                              <div className="mt-0.5 font-mono text-[11px] text-muted">{t.symbol}</div>
                            </td>
                            <td className="px-4 py-2.5">
                              <TradeLegCell etf={result.config.asset_type === 'etf'} trade={t} side="buy" signalNames={signalNames} />
                            </td>
                            <td className="px-4 py-2.5">
                              <TradeLegCell etf={result.config.asset_type === 'etf'} trade={t} side="sell" signalNames={signalNames} />
                            </td>
                            <td className="px-4 py-2.5 text-right">
                              <div className="num text-foreground">{fmtPct(t.position_pct, 2)}</div>
                              <div className="mt-0.5 text-[11px] text-muted">
                                <span className="num">{fmtLots(t.lots)}</span> 手
                                <span className="ml-1 num">{fmtShares(t.shares)}</span> {t.sell_lag_sessions != null ? '份' : '股'}
                              </div>
                            </td>
                            <td className={`px-4 py-2.5 text-right num ${priceColorClass(t.pnl_amount ?? t.pnl_pct)}`}>
                              <div>{fmtSignedMoney(t.pnl_amount)}</div>
                              <div className="mt-0.5 text-[11px]">{fmtPct(t.pnl_pct)}</div>
                            </td>
                            <td className="px-4 py-2.5 text-right num text-secondary">
                              <div>{t.sell_lag_sessions === 0 && t.duration === 0 ? '日内' : `${t.duration} 天`}</div>
                              {!!t.blocked_exit_days && <div className="mt-0.5 text-[11px] text-amber-400">阻塞 {t.blocked_exit_days} 天</div>}
                            </td>
                            <td className="px-4 py-2.5"><ExitReasonBadge reason={t.exit_reason} signalId={t.exit_signal_id} signalNames={signalNames} /></td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                    {sortedTrades.length > 0 && (
                      <div className="flex flex-wrap items-center justify-between gap-3 border-t border-border px-4 py-2 text-xs text-muted">
                        <span>
                          显示 {tradeStart + 1}-{tradeEnd} 条 / 共 {sortedTrades.length} 条
                        </span>
                        <div className="flex flex-wrap items-center gap-2">
                          <label className="flex items-center gap-1.5">
                            <span>每页</span>
                            <select
                              value={tradePageSize}
                              onChange={e => {
                                setTradePageSize(Number(e.target.value))
                                setTradePage(0)
                              }}
                              className="rounded-btn border border-border bg-surface px-2 py-1 text-xs text-secondary focus:outline-none focus:border-accent"
                            >
                              {TRADE_PAGE_SIZE_OPTIONS.map(size => (
                                <option key={size} value={size}>{size}</option>
                              ))}
                            </select>
                            <span>条</span>
                          </label>
                          <button
                            type="button"
                            onClick={() => setTradePage(p => Math.max(0, p - 1))}
                            disabled={safeTradePage <= 0}
                            className="rounded-btn border border-border bg-surface px-2.5 py-1 text-xs text-secondary transition-colors hover:border-accent/40 hover:text-accent disabled:cursor-not-allowed disabled:opacity-45"
                          >
                            上一页
                          </button>
                          <span className="num text-secondary">
                            {safeTradePage + 1} / {tradePageCount}
                          </span>
                          <button
                            type="button"
                            onClick={() => setTradePage(p => Math.min(tradePageCount - 1, p + 1))}
                            disabled={safeTradePage >= tradePageCount - 1}
                            className="rounded-btn border border-border bg-surface px-2.5 py-1 text-xs text-secondary transition-colors hover:border-accent/40 hover:text-accent disabled:cursor-not-allowed disabled:opacity-45"
                          >
                            下一页
                          </button>
                        </div>
                      </div>
                    )}
                  </div>
                )}

                {resultTab === 'picks' && (
                  <table className="w-full text-sm">
                    <thead className="bg-elevated">
                      <tr className="text-left text-secondary">
                        <th className="px-4 py-2.5 font-medium">标的</th>
                        <th className="px-4 py-2.5 font-medium text-right">入选次数</th>
                        <th className="px-4 py-2.5 font-medium text-right">总收益</th>
                        <th className="px-4 py-2.5 font-medium text-right">胜率</th>
                        <th className="px-4 py-2.5 font-medium text-right">最佳</th>
                        <th className="px-4 py-2.5 font-medium text-right">最差</th>
                      </tr>
                    </thead>
                    <tbody>
                      {result.per_symbol_stats.map((r) => (
                        <tr
                          key={r.symbol}
                          onClick={() => setChartOverlay({ kind: 'symbol', symbol: r.symbol })}
                          onKeyDown={(e) => {
                            if (e.key === 'Enter' || e.key === ' ') {
                              e.preventDefault()
                              setChartOverlay({ kind: 'symbol', symbol: r.symbol })
                            }
                          }}
                          role="button"
                          tabIndex={0}
                          title="点击查看该标的在回测期的K线 (标注每次买卖)"
                          className={`border-t border-border hover:bg-elevated/50 transition-colors group cursor-pointer focus:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 focus-visible:ring-inset ${
                            r.symbol === picksSymbol ? 'bg-accent/10' : ''
                          }`}
                        >
                          <td className="px-4 py-2">
                            <div className="font-medium text-foreground transition-colors group-hover:text-accent">
                              {symbolNames[r.symbol] || r.symbol}
                            </div>
                            <div className="mt-0.5 font-mono text-[11px] text-muted">{r.symbol}</div>
                          </td>
                          <td className="px-4 py-2 text-right num">{r.n_trades}</td>
                          <td className={`px-4 py-2 text-right num ${priceColorClass(r.total_return)}`}>
                            {fmtPct(r.total_return)}
                          </td>
                          <td className="px-4 py-2 text-right num">{fmtPct(r.win_rate)}</td>
                          <td className={`px-4 py-2 text-right num ${priceColorClass(r.best)}`}>{fmtPct(r.best)}</td>
                        <td className={`px-4 py-2 text-right num ${priceColorClass(r.worst)}`}>{fmtPct(r.worst)}</td>
                      </tr>
                      ))}
                    </tbody>
                  </table>
                )}

                {/* 因子归因: 入场信号日因子值 × 成交盈亏 */}
                {resultTab === 'attribution' && result.factor_attribution && (
                  <div className="px-4 py-3">
                    <div className="mb-1 flex items-center justify-between">
                      <span className="text-xs font-medium text-secondary">入场信号日因子均值</span>
                      <span className="text-[10px] text-muted">
                        胜单 {result.factor_attribution.n_win} · 败单 {result.factor_attribution.n_lose}
                      </span>
                    </div>
                    <p className="mb-2 text-[10px] leading-4 text-muted">
                      对比盈利单与亏损单入场时的因子取值：胜单均值明显高于败单 → 该因子在本轮交易里贡献了正筛选力；反之在拖后腿。原始因子量纲不同，只看相对差异。
                    </p>
                    <div className="overflow-x-auto">
                      <table className="w-full text-xs">
                        <thead>
                          <tr className="border-b border-border text-[10px] text-muted">
                            <th className="px-2 py-1.5 text-left font-normal">因子</th>
                            <th className="px-2 py-1.5 text-right font-normal">胜单均值</th>
                            <th className="px-2 py-1.5 text-right font-normal">败单均值</th>
                            <th className="px-2 py-1.5 text-right font-normal">差值(胜-败)</th>
                            <th className="px-2 py-1.5 text-right font-normal">样本(胜/败)</th>
                          </tr>
                        </thead>
                        <tbody>
                          {result.factor_attribution.factors.map(f => {
                            const diff = f.win_mean != null && f.lose_mean != null ? f.win_mean - f.lose_mean : null
                            return (
                              <tr key={f.factor} className="border-b border-border/50">
                                <td className="px-2 py-1.5 font-mono text-foreground">
                                  {f.factor}
                                  {factorLabels.get(f.factor) && (
                                    <span className="ml-1 font-sans text-muted">{factorLabels.get(f.factor)}</span>
                                  )}
                                </td>
                                <td className="px-2 py-1.5 text-right font-mono text-bull">{f.win_mean == null ? '—' : f.win_mean}</td>
                                <td className="px-2 py-1.5 text-right font-mono text-bear">{f.lose_mean == null ? '—' : f.lose_mean}</td>
                                <td className={`px-2 py-1.5 text-right font-mono ${diff == null ? 'text-muted' : diff >= 0 ? 'text-bull' : 'text-bear'}`}>
                                  {diff == null ? '—' : (diff >= 0 ? '+' : '') + diff.toFixed(4)}
                                </td>
                                <td className="px-2 py-1.5 text-right font-mono text-secondary">{f.win_n}/{f.lose_n}</td>
                              </tr>
                            )
                          })}
                        </tbody>
                      </table>
                    </div>
                  </div>
                )}
              </div>
            )}

            <div className="text-[11px] text-muted">
              run_id: {result.run_id}
            </div>
          </motion.div>
        )}

        {/* 免责声明: 常驻于结果区底部 */}
        <div className="rounded-card border border-border/60 bg-base/40 px-3 py-2 text-center text-[10px] leading-4 text-muted">
          回测基于历史数据与当前参数设定模拟,受成交假设与市场环境影响,过往结果不代表未来收益;
          行情数据来自第三方数据源,其准确性、完整性与及时性不作保证,可能存在缺失、延迟或错误;
          仅供参考,不构成投资建议,请独立决策并自担风险。
        </div>
      </section>

      {settingsOpen && detail && (
        <>
          <motion.button
            type="button"
            aria-label="关闭回测配置遮罩"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            onClick={() => setSettingsOpen(false)}
            className="fixed inset-0 z-50 bg-black/45"
          />
          <motion.aside
            role="dialog"
            aria-labelledby="backtest-config-title"
            aria-modal="true"
            initial={{ x: 32, opacity: 0 }}
            animate={{ x: 0, opacity: 1 }}
            transition={{ duration: 0.2, ease: [0.16, 1, 0.3, 1] }}
            className="fixed inset-y-0 right-0 z-[60] flex w-full max-w-3xl flex-col border-l border-border bg-base shadow-2xl"
          >
            <div className="border-b border-border px-4 py-3">
              <div className="flex items-start gap-3">
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <h2 id="backtest-config-title" className="text-sm font-semibold text-foreground">回测配置</h2>
                    <span className={`text-[9px] px-1 py-px rounded border ${BADGE_CLS_MAP[detail.source] ?? ''}`}>
                      {SRC_MAP[detail.source] ?? ''}
                    </span>
                  </div>
                  <div className="mt-1 truncate text-xs text-secondary">{detail.name}</div>
                  <div className="mt-0.5 text-[10px] leading-4 text-muted">{advancedSummary}</div>
                </div>
                <button
                  type="button"
                  aria-label="关闭回测配置"
                  onClick={() => setSettingsOpen(false)}
                  className="rounded-btn border border-border bg-surface p-1.5 text-muted transition-colors hover:border-accent/40 hover:text-foreground"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>
            </div>

            <div className="flex min-h-0 flex-1 flex-col md:flex-row">
              <nav aria-label="回测配置分区" className="flex shrink-0 gap-0.5 overflow-x-auto border-b border-border/60 px-2.5 py-2 md:w-40 md:flex-col md:overflow-y-auto md:border-b-0 md:border-r md:py-3">
                {visibleAdvancedTabs.map(tab => {
                  const Icon = tab.icon
                  const active = settingsTab === tab.id
                  return (
                    <button
                      key={tab.id}
                      type="button"
                      aria-current={active ? 'page' : undefined}
                      onClick={() => setSettingsTab(tab.id)}
                      className={`flex h-9 shrink-0 items-center gap-2 whitespace-nowrap rounded-lg border px-2.5 text-left transition-colors cursor-pointer ${
                        active
                          ? 'border-accent/25 bg-accent/10 text-accent'
                          : 'border-transparent text-secondary hover:bg-elevated/60 hover:text-foreground'
                      }`}
                    >
                      <Icon className={`h-3.5 w-3.5 shrink-0 ${active ? 'text-accent' : 'text-muted'}`} />
                      <span className="min-w-0 flex-1 truncate text-xs font-medium">{tab.label}</span>
                    </button>
                  )
                })}
                <div className="mt-auto hidden border-t border-border/20 px-1 pt-3 text-[10px] leading-4 text-muted/60 md:block">
                  编辑的是本次回测的临时参数；「应用到策略」可持久化为策略默认值。
                </div>
              </nav>

              <div className="min-w-0 flex-1 overflow-y-auto px-4 py-4">
              {/* 策略条件: 基础过滤 → 策略参数 */}
              <div className={settingsTab === 'conditions' ? 'space-y-3' : 'hidden'}>
                <p className="text-[11px] leading-5 text-muted/70">设置策略候选范围和参数。</p>

                <ConfigSection title="基础过滤" hint="用于候选池">
                  <label className="flex items-center gap-2 text-xs text-secondary">
                    <input
                      type="checkbox"
                      checked={basicFilter.enabled !== false}
                      onChange={e => updateBasicFilter('enabled', e.target.checked)}
                    />
                    启用基础过滤
                  </label>
                  <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                    {BASIC_FILTER_RANGES.map(field => {
                      const scale = field.scale ?? 1
                      const bound = (key: string) => {
                        const raw = basicFilter[key]
                        return raw == null ? null : Number(raw) / scale
                      }
                      const setBound = (key: string) => (n: number | null) =>
                        updateBasicFilter(key, n == null ? null : n * scale)
                      return (
                        <label key={field.minKey} className="block">
                          <span className="mb-1 block text-[11px] text-secondary">{field.label}({field.unit})</span>
                          <div className="flex items-center gap-1.5">
                            <NumberField
                              value={bound(field.minKey)}
                              min={0}
                              step={Number(field.step)}
                              placeholder="不限"
                              onChange={setBound(field.minKey)}
                              className={INPUT_CLS}
                            />
                            <span className="text-[11px] text-muted">~</span>
                            <NumberField
                              value={bound(field.maxKey)}
                              min={0}
                              step={Number(field.step)}
                              placeholder="不限"
                              onChange={setBound(field.maxKey)}
                              className={INPUT_CLS}
                            />
                          </div>
                        </label>
                      )
                    })}
                  </div>
                  <label className="flex items-center gap-2 text-xs text-secondary">
                    <input
                      type="checkbox"
                      checked={!!basicFilter.exclude_st}
                      onChange={e => updateBasicFilter('exclude_st', e.target.checked)}
                    />
                    排除 ST / 退市
                  </label>
                  <div className="text-[11px] leading-5 text-muted">
                    字段与策略设置「基础参数」一致，初始值取自策略配置；清空某项即改为不限（会覆盖策略原值）。
                  </div>
                  <div className="flex flex-wrap gap-1.5">
                    {BOARD_OPTIONS.map(board => {
                      const boards = Array.isArray(basicFilter.boards) ? basicFilter.boards : []
                      const checked = boards.includes(board)
                      return (
                        <button
                          key={board}
                          type="button"
                          onClick={() => updateBasicFilter('boards', checked ? boards.filter((b: string) => b !== board) : [...boards, board])}
                          className={`rounded-btn border px-2.5 py-1.5 text-[11px] transition-colors ${checked ? 'border-accent/50 bg-accent/10 text-accent' : 'border-border bg-base text-muted hover:border-accent/40'}`}
                        >
                          {board}
                        </button>
                      )
                    })}
                  </div>
                </ConfigSection>

                <ConfigSection
                  title="策略参数"
                  hint="自动限制 min/max"
                  actions={detail.params.length > 0 ? <span className="text-[10px] text-muted">{detail.params.length} 项</span> : undefined}
                >
                  {detail.params.length > 0 ? (
                    <div className="space-y-4">
                      {groupParams(visibleParams(detail.params, strategyParams)).map((g, gi) => (
                        <div key={g.name ?? `ug${gi}`}>
                          {g.name && (
                            <div className="mb-2 border-b border-border/40 pb-1 text-[11px] font-medium text-muted">{g.name}</div>
                          )}
                          {/* 命名组横排（如「入池开关 + 止盈 + 锁定」同组一行）；无名组回退网格 */}
                          <div className={g.name ? 'flex flex-wrap items-end gap-x-4 gap-y-3' : 'grid grid-cols-1 gap-3 sm:grid-cols-2'}>
                            {g.items.map(param => (
                              <StrategyParamInput
                                key={param.id}
                                param={param}
                                value={strategyParams[param.id]}
                                onChange={handleStrategyParamChange}
                                onApplyValues={values => setStrategyParams(prev => ({ ...prev, ...values }))}
                              />
                            ))}
                          </div>
                        </div>
                      ))}
                    </div>
                  ) : (
                    <div className="text-xs text-muted">当前策略没有可调参数。</div>
                  )}
                </ConfigSection>


              </div>

              <div className={settingsTab === 'scoring' ? 'space-y-3' : 'hidden'}>
                <ConfigSection title="权重" hint="选择因子、方向与权重，保存时自动归一化">
                  <ScoringEditor
                    key={detail.id}
                    value={scoring}
                    directions={scoringDirections}
                    fallbackLabels={FIELD_LABEL}
                    onChange={(nextScoring, nextDirections) => setOverrides(previous => ({
                      ...previous,
                      scoring: nextScoring,
                      scoring_directions: nextDirections,
                      scoring_replace: true,
                    }))}
                  />
                  <div className="border-t border-border/40 pt-3">
                    <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
                      <span className="text-[11px] font-medium text-secondary">评分过滤</span>
                      <span className="text-[10px] text-muted">留空 = 不过滤；命中范围后按评分从高到低买入</span>
                    </div>
                    <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                      <label className="block">
                        <span className="mb-1 block text-[11px] text-secondary">最小评分</span>
                        <NumberField
                          value={overrides.score_min == null ? null : Number(overrides.score_min)}
                          min={0} max={100} step={1} placeholder="不限"
                          onChange={n => updateOverride('score_min', n)}
                          className={INPUT_CLS}
                        />
                      </label>
                      <label className="block">
                        <span className="mb-1 block text-[11px] text-secondary">最大评分</span>
                        <NumberField
                          value={overrides.score_max == null ? null : Number(overrides.score_max)}
                          min={0} max={100} step={1} placeholder="不限"
                          onChange={n => updateOverride('score_max', n)}
                          className={INPUT_CLS}
                        />
                      </label>
                    </div>
                    <div className="mt-2 text-[10px] leading-4 text-muted">例如最小值 71 表示只把评分 ≥ 71 的股票放入下一交易日买入预选池。</div>
                  </div>
                </ConfigSection>
              </div>

              {/* 风控触发: 成交口径说明 + 风控与持仓纪律 + 买卖触发器 */}
              <div className={settingsTab === 'trading' ? 'space-y-3' : 'hidden'}>
                <div className="rounded-btn border border-accent/25 bg-accent/5 px-3 py-2.5 text-[11px] leading-5 text-secondary">
                  <div className="font-medium text-foreground">触发 / 成交 / 仓位关系</div>
                  <div className="mt-1">触发器决定什么时候产生买卖信号；评分只在多个买点同时出现时排序。</div>
                  {isEtfMinute ? (
                    <div>按买入日的规则判断可卖时间。盘中风控使用分钟收盘价，触发后等待下一有效分钟成交。定时止盈的观察时间为 {etfExitTime}。</div>
                  ) : isMinuteLimit ? (
                    <div>买入日为 T，持仓按交易日计算。{minuteExitHint}</div>
                  ) : isMinuteStrategy ? (
                    <div>按信号分钟收盘价买入。持仓按交易日计算，到期按{minuteExpiry}价卖出。</div>
                  ) : (
                    <div>成交口径可分别设置建仓/清仓：默认建仓次日开盘（避免未来函数）、清仓当日收盘（持仓中可盘中/收盘卖）。</div>
                  )}
                  {!hasMinuteExit && <div>退出优先级：止损/移动止损 &gt; 卖点信号 &gt; 到期平仓；到期只作兜底，不抢占卖点或风控。</div>}
                  <div>最大持仓数控制同时持股数量，最大总仓位控制资金投入比例；剩余现金不等于可新增持仓名额。</div>
                  {matrixStrategy && <div className="text-accent">当前为 Matrix 策略，进出场信号由策略公式生成，不能用列信号覆盖。</div>}
                </div>

                <ConfigSection title="风控与持仓纪律">
                  {hasMinuteExit ? (
                    <label className="block text-[11px] text-secondary">
                      最长持仓
                      <select className={INPUT_CLS} value={maxHoldDaysValue}
                        onChange={e => updateOverride('max_hold_days', Number(e.target.value))}>
                        {minuteDisplay?.options?.map(option => (
                          <option key={option.days} value={option.days}>{option.label}</option>
                        ))}
                      </select>
                      <span className="mt-1 block text-muted">使用策略内置卖点，不叠加日线止盈止损。跌停或成交量不足时顺延。</span>
                    </label>
                  ) : (
                  <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                    <label className="block">
                      <span className="mb-1 block text-[11px] text-secondary">止损(%)</span>
                      <NumberField
                        value={numOrNull(stopLossPct)}
                        min={0} max={99} step={0.5}
                        onChange={n => updateOverride('stop_loss', n == null ? null : -Math.abs(n) / 100)}
                        className={INPUT_CLS}
                      />
                    </label>
                    <label className="block">
                      <span className="mb-1 block text-[11px] text-secondary">止盈(%)</span>
                      <NumberField
                        value={numOrNull(takeProfitPct)}
                        min={1} max={500} step={0.5}
                        onChange={n => updateOverride('take_profit', n == null ? null : Math.abs(n) / 100)}
                        className={INPUT_CLS}
                      />
                    </label>
                    <label className="block">
                      <span className="mb-1 block text-[11px] text-secondary">移动止损(%)</span>
                      <NumberField
                        value={numOrNull(trailingStopPct)}
                        min={0.5} max={50} step={0.5}
                        onChange={n => updateOverride('trailing_stop', n == null ? null : -Math.abs(n) / 100)}
                        className={INPUT_CLS}
                      />
                    </label>
                    <label className="block">
                      <span className="mb-1 block text-[11px] text-secondary">回撤止盈启动(%)</span>
                      <NumberField
                        value={numOrNull(trailingTakeProfitActivatePct)}
                        min={1} max={200} step={0.5}
                        onChange={n => {
                          const next = n == null ? null : Math.abs(n) / 100
                          updateOverride('trailing_take_profit_activate', next)
                          // 联动: 回撤不能超过启动值
                          const drawdown = numOrNull(trailingTakeProfitDrawdownPct)
                          if (next != null && drawdown != null && drawdown / 100 > next) {
                            updateOverride('trailing_take_profit_drawdown', next)
                          }
                        }}
                        className={INPUT_CLS}
                      />
                    </label>
                    <label className="block">
                      <span className="mb-1 block text-[11px] text-secondary">回撤止盈回撤(点)</span>
                      <NumberField
                        value={numOrNull(trailingTakeProfitDrawdownPct)}
                        min={0.5} max={50} step={0.5}
                        onChange={n => updateOverride('trailing_take_profit_drawdown', n == null ? null : Math.abs(n) / 100)}
                        className={INPUT_CLS}
                      />
                    </label>
                    <label className="block">
                      <span className="mb-1 block text-[11px] text-secondary">最长持仓(天)</span>
                      <NumberField
                        value={numOrNull(maxHoldDaysValue)}
                        min={1} step={1}
                        onChange={n => updateOverride('max_hold_days', n == null ? null : Math.round(n))}
                        className={INPUT_CLS}
                      />
                      {isEtfMinute && <span className="mt-1 block text-[10px] text-muted">
                        清空时，仓位模拟按 1 个交易日，全量模拟按兜底上限。T+0 可提前离场。
                      </span>}
                      {isMinuteLimit && <span className="mt-1 block text-[10px] text-muted">
                        {detail.max_hold_days == null
                          ? '清空后恢复策略默认值。'
                          : `策略默认 ${detail.max_hold_days} 个交易日，清空即可恢复。`}
                      </span>}
                    </label>
                    <label className="block">
                      <span className="mb-1 block text-[11px] text-secondary">固定止盈时机</span>
                      <select
                        value={takeProfitMode}
                        onChange={e => updateOverride('take_profit_mode', e.target.value === 'close' ? 'close' : 'intraday')}
                        className={INPUT_CLS}
                      >
                        <option value="intraday">{isEtfMinute ? '每分钟收盘确认' : '盘中触及即卖'}</option>
                        <option value="close">{isEtfMinute ? `${etfExitTime} 确认` : '15:00 收盘确认再卖'}</option>
                      </select>
                    </label>
                    <label className="flex items-center gap-2 self-end pb-1.5 sm:col-span-2 cursor-pointer">
                      <input
                        type="checkbox"
                        checked={holdLimitUp}
                        onChange={e => updateOverride('hold_limit_up', e.target.checked)}
                        className="h-3.5 w-3.5 rounded border-border accent-accent cursor-pointer"
                      />
                      <span className="text-[11px] text-secondary">涨停锁仓不卖</span>
                      <span className="text-[10px] text-muted">{isEtfMinute ? '卖出遇涨停，顺延至可成交分钟' : '封死涨停日跳过固定止盈，收盘出场模式下到期日封板顺延'}</span>
                    </label>
                  </div>
                  )}
                </ConfigSection>

                {/* matrix/composite 的触发器由策略公式/子策略决定, 不可覆盖 */}
                {!matrixStrategy && !compositeStrategy && !hasMinuteExit && !isEtfMinute && (
                  <>
                    <ConfigSection
                      title="入场触发器"
                      hint="任一入场点满足即可进入候选"
                      actions={<SignalTriggerActions kind="entry" signals={entrySignals} onChange={next => updateOverride('entry_signals', next)} />}
                    >
                      <SignalPicker
                        signals={entrySignals}
                        onChange={next => updateOverride('entry_signals', next)}
                        kind="entry"
                      />
                    </ConfigSection>

                    <ConfigSection
                      title="出场触发器"
                      hint="任一出场点满足即触发出场"
                      actions={<SignalTriggerActions kind="exit" signals={exitSignals} onChange={next => updateOverride('exit_signals', next)} />}
                    >
                      <SignalPicker
                        signals={exitSignals}
                        onChange={next => updateOverride('exit_signals', next)}
                        kind="exit"
                      />
                    </ConfigSection>
                  </>
                )}
              </div>

              {/* 回测范围: 资产类型与股票池为回测专属概念 */}
              {!snapshotInput && <div className={settingsTab === 'range' ? 'space-y-3' : 'hidden'}>
                <ConfigSection title="回测范围">
                  <div className="flex items-center gap-2">
                    <span className="text-[11px] text-muted">资产类型</span>
                    {assetSwitch}
                    <span className="text-[11px] text-muted">切换后需重新选择策略和标的</span>
                  </div>
                  <StockPoolPicker value={symbols} onChange={setSymbols} assetType={assetType} />
                  <div className="text-[11px] leading-5 text-muted">留空时在当前资产的全部标的中筛选。可搜索代码或从自选分组导入。</div>
                </ConfigSection>
              </div>}
              </div>
            </div>

            <div className="flex items-center justify-end gap-2 border-t border-border px-4 py-3">
              <button
                type="button"
                onClick={() => resetConfigFromDetail(detail)}
                className="rounded-btn border border-border bg-surface px-3 py-1.5 text-xs text-secondary transition-colors hover:border-accent/40 hover:text-accent"
              >
                恢复默认
              </button>
              {/* 应用到策略: 把当前配置持久化为策略定义(仅用户自有策略可改) */}
              {(detail.source === 'custom' || detail.source === 'ai' || detail.source === 'composite') && (
                <button
                  type="button"
                  onClick={handleApplyToStrategy}
                  disabled={applying}
                  className="ml-auto rounded-btn border border-emerald-500/30 bg-emerald-500/8 px-3 py-1.5 text-xs font-medium text-emerald-500 transition-colors hover:bg-emerald-500/15 disabled:opacity-50"
                >
                  {applying ? '应用中…' : '应用到策略'}
                </button>
              )}
              <button
                type="button"
                onClick={() => setSettingsOpen(false)}
                className="rounded-btn bg-accent px-4 py-1.5 text-xs font-medium text-white transition-colors hover:bg-accent/90"
              >
                完成
              </button>
            </div>
          </motion.aside>
        </>
      )}

      <TradeKlineModal
        trade={selectedTrade}
        config={result?.config}
        minuteStrategy={result?.strategy_info?.execution_backend === 'minute_filter'}
        priceBasis={resultPriceBasis}
        isSnapshotRun={!!snapshotInput}
        assetType={result?.config.asset_type === 'etf' ? 'etf' : result?.config.asset_type === 'stock' ? 'stock' : undefined}
        navItems={tradeNavItems}
        currentKey={activeTradeKey}
        onNavigate={handleTradeNav}
        onClose={() => setChartOverlay(null)}
      />
      <PicksSymbolKlineModal
        symbol={picksSymbol}
        result={result}
        periodStart={resultStartDate}
        periodEnd={resultEndDate}
        navList={picksNavItems}
        onNavigate={(sym) => setChartOverlay({ kind: 'symbol', symbol: sym })}
        onClose={() => setChartOverlay(null)}
      />
    </div>
  )
}
