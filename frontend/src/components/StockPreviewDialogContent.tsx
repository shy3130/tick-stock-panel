import { Suspense, useCallback, useEffect, useId, useMemo, useRef, useState } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { motion, AnimatePresence } from 'framer-motion'
import { X, RefreshCw, Clock, LineChart, Star, RadioTower, Bell, Maximize2, Minimize2, Activity, Settings, ChevronDown, Calendar, Check, BookmarkPlus } from 'lucide-react'
import { api, type Preferences, type StockPreviewSidePrefs } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { cn } from '@/lib/cn'
import { cnSignal } from '@/lib/signals'
import { useCustomSignalNames } from '@/lib/useCustomSignalNames'
import { fmtPct, cnDateFromUtc, fmtAssetPrice } from '@/lib/format'
import { StockPanel, type StockPanelSideContext } from '@/components/StockPanel'
import { StockInfoBarCustomizer } from '@/components/StockInfoBarCustomizer'
import { StockPreviewSettingsDialog } from '@/components/StockPreviewSettingsDialog'
import { StockPreviewSideControls } from '@/components/StockPreviewSideControls'
import { toast } from '@/components/Toast'
import { NavPager, NavWrapToast } from '@/components/NavPager'
import { WatchlistAddMenu } from '@/components/WatchlistAddMenu'
import { StockMultiDayIntradayChart } from '@/components/StockMultiDayIntradayChart'
import { StockIntradayChart } from '@/components/StockIntradayChart'
import { DatePicker } from '@/components/DatePicker'
import { RuleEditor } from '@/components/monitor/RuleEditor'
import { PriceAlertDialog } from '@/components/stock-analysis/PriceAlertDialog'
import { buildMonitorPriceLines } from '@/lib/price-alerts'
import { useCapabilityMatrix, usePreferences } from '@/lib/useSharedQueries'
import { useDialogBackdrop } from '@/lib/useDialogBackdrop'
import { storage } from '@/lib/storage'
import { navItemKey, type NavItem } from '@/lib/listNav'
import { loadChartIndicatorLibrary } from '@/lib/chart-indicator-library'
import type { PreviewPrefetch } from '@/lib/stockPreviewPrefetch'
import { useListNav } from '@/lib/useListNav'
import { DEFAULT_INTRADAY_DAYS, cnToday, klineDateRange } from '@/lib/kline'
import {
  BUILTIN_PERIODS,
  buildCustomPeriodDef,
  customDefToSpec,
  defaultDateRangeForPeriod,
  findPeriodSpec,
  listPeriodSpecs,
  minuteLookbackDaysForPeriod,
  normalizeStockPreviewPeriods,
  rangePresetsForPeriod,
  resolveSidePanel,
  type ChartPeriodSpec,
  type CustomPeriodDef,
} from '@/lib/kline-periods'
import { useQuoteClock } from '@/lib/useQuoteClock'
import { ExtensionSlot } from '@/extensions/ExtensionSlot'
import { ExtensionBoundary } from '@/extensions/ExtensionBoundary'
import { getFrontendSlotRegistrations } from '@/extensions/registry'
import { FRONTEND_EXTENSION_API_VERSION } from '@/extensions/types'

export interface Props {
  symbol: string | null
  name?: string
  /** 从策略结果进入时，日 K 标记该交易日，分时默认打开该交易日。 */
  strategyDate?: string
  onClose: () => void
  /** 触发信息 (来自监控触发记录, 有值时在顶栏下方显示) */
  triggerInfo?: {
    price?: number | null
    changePct?: number | null
    ts?: number
    signals?: string[]
    message?: string
  } | null
  /** 有序候选列表: 提供后支持左右键/顶栏按钮切股, 标题栏显示 n/N */
  navList?: NavItem[]
  /** 切股回调: 收到目标 symbol/name, 由调用方更新预览状态 */
  onNavigate?: (symbol: string, name?: string) => void
}

const DEFAULT_DAILY_VISIBLE_BARS = 60

type PreviewView = string
interface PriceAlertDraft {
  id: number
  targetPrice?: number
  currentPrice?: number | null
}
const INTRADAY_DAY_OPTIONS = [1, 5, 10, 20] as const
const MINUTE_LOOKBACK_OPTIONS = [1, 5, 10, 20] as const
const STOCK_KLINE_HEIGHT = 420

type DateRange = { start: string; end: string }
type DateSelection = number | DateRange

function previewDateRange(
  spec: ChartPeriodSpec,
  selection: DateSelection | undefined,
  today: string,
  visibleBars: number,
  strategyDate?: string,
): DateRange {
  if (selection === undefined) return defaultDateRangeForPeriod(spec, today, visibleBars, strategyDate)
  if (typeof selection !== 'number') return selection
  const range = klineDateRange(selection, today)
  if (spec.unit === 'day' && spec.multiplier > 1) return { start: `${range.start.slice(0, 4)}-01-01`, end: range.end }
  return range
}

function loadIntradayDays(): number {
  const saved = storage.stockPreviewIntradayDays.get(DEFAULT_INTRADAY_DAYS)
  return INTRADAY_DAY_OPTIONS.includes(saved as typeof INTRADAY_DAY_OPTIONS[number])
    ? saved
    : DEFAULT_INTRADAY_DAYS
}

function boardTag(symbol: string): { label: string; color: string } | null {
  if (/^(300|301)/.test(symbol)) return { label: '创', color: 'text-[#f97316] bg-[#f97316]/12 border-[#f97316]/25' }
  if (/^688/.test(symbol)) return { label: '科', color: 'text-purple-400 bg-purple-400/12 border-purple-400/25' }
  if (/^[48]/.test(symbol)) return { label: '北', color: 'text-cyan-400 bg-cyan-400/12 border-cyan-400/25' }
  return null
}

const AB_STATUS_META: Record<string, { label: string; cls: string; bar: string; icon: string }> = {
  triggered: { label: '已触发', cls: 'bg-danger/20 text-danger font-semibold', bar: 'border-b border-danger/30 bg-danger/[0.08]', icon: 'text-danger' },
  edge: { label: '异动边缘', cls: 'bg-warning/20 text-warning font-semibold', bar: 'border-b border-warning/30 bg-warning/[0.07]', icon: 'text-warning' },
  watch: { label: '观察', cls: 'bg-elevated text-secondary font-semibold', bar: 'border-b border-border bg-surface', icon: 'text-secondary' },
}

function fmtAbnormalCalcTime(asofSec: number): string {
  const d = new Date(asofSec * 1000)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}

export function StockPreviewDialogContent({ symbol, name, strategyDate, onClose, triggerInfo, navList: navListSource, onNavigate }: Props) {
  const panelId = useId()
  const sidePanelId = `${panelId}-side`
  const { data: prefs, isPending: preferencesLoading } = usePreferences()
  const { data: matrix } = useCapabilityMatrix()
  const minuteCap = matrix?.capabilities?.find(c => c.id === 'minute')
  const minuteUsable = minuteCap ? !!minuteCap.usable : true

  const periodConfig = useMemo(
    () => normalizeStockPreviewPeriods(prefs?.stock_preview_periods),
    [prefs?.stock_preview_periods],
  )
  const dailyVisibleBars = prefs?.stock_preview_daily_bars ?? DEFAULT_DAILY_VISIBLE_BARS
  const intradayRefetchMs = (prefs?.minute_intraday_refresh_interval ?? 6) * 1000

  const initialView = strategyDate ? 'daily' : periodConfig.default_period
  const initialKlineId = initialView === 'intraday' ? 'daily' : initialView
  const [viewOverride, setView] = useState<PreviewView | null>(null)
  const [lastKlineOverride, setLastKlineId] = useState<string | null>(null)
  const view = viewOverride ?? initialView
  const lastKlineId = lastKlineOverride ?? initialKlineId
  const [tempCustomPeriod, setTempCustomPeriod] = useState<CustomPeriodDef | null>(null)
  const [quickUnit, setQuickUnit] = useState<'day' | 'minute'>('day')
  const [quickMult, setQuickMult] = useState('3')
  const [quickError, setQuickError] = useState<string | null>(null)

  const extensionTabs = getFrontendSlotRegistrations('stock-preview.tabs')
  const sideExtensions = getFrontendSlotRegistrations('stock-preview.side-panels')
  const isExtensionView = view.startsWith('extension:')
  const selectedTab = isExtensionView ? extensionTabs.find(tab => view === `extension:${tab.id}`) : undefined
  const TabContent = selectedTab?.component
  const activeSpec = useMemo(
    () => (isExtensionView ? undefined : findPeriodSpec(periodConfig, view, tempCustomPeriod)),
    [isExtensionView, periodConfig, view, tempCustomPeriod],
  )
  const isIntradayView = activeSpec?.family === 'intraday'
  const isKlineView = !isExtensionView && !isIntradayView
  const isNativeDaily = activeSpec?.id === 'daily'
  const isDailyPlus = activeSpec?.family === 'daily_plus'

  const [intradayDays, setIntradayDays] = useState(loadIntradayDays)
  const [sideIntradayDays, setSideIntradayDays] = useState(1)
  const [minuteDaysByPeriod, setMinuteDaysByPeriod] = useState<Record<string, number>>({})
  const [reviewPeriod, setReviewPeriod] = useState<{ date: string; days: number } | null>(null)
  const [dateSelectionByPeriod, setDateSelectionByPeriod] = useState<Record<string, DateSelection>>({})
  const [sideVisibilityOverride, setSideVisibilityOverride] = useState<boolean | null>(null)
  const [periodMenuOpen, setPeriodMenuOpen] = useState(false)
  const [rangeMenuOpen, setRangeMenuOpen] = useState(false)
  const [latestPrice, setLatestPrice] = useState<number | null>(null)

  const periodMenuRef = useRef<HTMLDivElement>(null)
  const rangeMenuMouseDown = useRef<MouseEvent | null>(null)

  const clock = useQuoteClock()
  const today = cnToday(new Date(clock))
  const historical = !!strategyDate && strategyDate < today

  // 报价条永远固定为当日(或策略日)日 K 口径，不受周/月 K 或切换 Tab 影响
  const quoteDateRange = useMemo(
    () => (strategyDate ? klineDateRange(6, strategyDate) : klineDateRange(6, today)),
    [strategyDate, today],
  )

  const activePeriodId = activeSpec?.id ?? 'daily'
  const activeSelection = dateSelectionByPeriod[activePeriodId]
  const dateRange = useMemo(() => {
    if (!activeSpec || activeSpec.family !== 'daily_plus') return quoteDateRange
    return previewDateRange(activeSpec, activeSelection, today, dailyVisibleBars, strategyDate)
  }, [activeSpec, activeSelection, quoteDateRange, today, dailyVisibleBars, strategyDate])

  const [showMonitorEditor, setShowMonitorEditor] = useState(false)
  const [settingsDialog, setSettingsDialog] = useState<{ mode: 'defaults' | 'info-bar'; tab?: 'general' | 'periods' } | null>(null)
  const customNames = useCustomSignalNames()
  const [priceAlertDraft, setPriceAlertDraft] = useState<PriceAlertDraft | null>(null)
  const [assetInfo, setAssetInfo] = useState<{ symbol: string; type: 'stock' | 'etf' | 'index' } | null>(null)
  const assetType = assetInfo?.symbol === symbol ? assetInfo.type : undefined
  const handleAssetType = useCallback((type: 'stock' | 'etf' | 'index') => {
    if (symbol) setAssetInfo({ symbol, type })
  }, [symbol])
  const [maximized, setMaximized] = useState(false)
  const qc = useQueryClient()
  const backdrop = useDialogBackdrop(onClose)

  const watchlist = useQuery({
    queryKey: QK.watchlist,
    queryFn: api.watchlistList,
    enabled: !!symbol,
  })
  const monitorRules = useQuery({
    queryKey: QK.monitorRules,
    queryFn: api.monitorRulesList,
    enabled: !!symbol,
  })
  const abnormal = useQuery({
    queryKey: QK.abnormalOverview(0.5, 300),
    queryFn: () => api.abnormalOverview(0.5, 300),
    enabled: !!symbol && !historical && storage.abnormalEnabled.get(false),
  })
  const abRow = symbol && !historical
    ? abnormal.data?.rows.find(r => r.symbol === symbol)
    : undefined
  const abDominantWindow = abRow
    ? Object.entries(abRow.windows).reduce(
        (best, [k, w]) => (!best || w.closeness > best[1].closeness ? [k, w] as const : best),
        undefined as undefined | readonly [string, { value: number; threshold: number; closeness: number }],
      )
    : undefined
  const monitorPriceLines = useMemo(
    () => symbol ? buildMonitorPriceLines(monitorRules.data?.rules ?? [], symbol) : [],
    [monitorRules.data?.rules, symbol],
  )
  const watchlistEntry = useMemo(
    () => (watchlist.data?.symbols ?? []).find(s => s.symbol === symbol),
    [watchlist.data, symbol],
  )
  const inWatchlist = !!watchlistEntry
  const addedDate = useMemo(
    () => {
      const added = cnDateFromUtc(watchlistEntry?.added_at)
      return added && (!strategyDate || added <= strategyDate) ? added : null
    },
    [strategyDate, watchlistEntry],
  )

  const toggleWatchlist = useMutation({
    mutationFn: ({
      action,
      groupId,
    }: {
      action: 'add' | 'remove'
      groupId?: string | null
    }) => action === 'remove'
      ? api.watchlistRemove(symbol!)
      : api.watchlistAdd(symbol!, '', groupId),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: QK.watchlist })
      qc.invalidateQueries({ queryKey: ['watchlist-enriched'] })
    },
  })

  const saveQuickCustom = useMutation({
    mutationFn: async (def: CustomPeriodDef) => {
      const next = {
        ...periodConfig,
        custom: periodConfig.custom.some(c => c.id === def.id)
          ? periodConfig.custom
          : [...periodConfig.custom, def],
        menu: periodConfig.pinned.includes(def.id) || periodConfig.menu.includes(def.id)
          ? periodConfig.menu
          : [...periodConfig.menu, def.id],
      }
      return api.updateStockPreviewPreferences({ stock_preview_periods: next })
    },
    onSuccess: async (updated) => {
      await qc.cancelQueries({ queryKey: QK.preferences, exact: true })
      qc.setQueryData<Preferences>(QK.preferences, current =>
        current ? { ...current, ...updated } : current)
      void qc.invalidateQueries({ queryKey: QK.preferences, exact: true })
      setTempCustomPeriod(null)
    },
  })

  const saveSidePreferences = useMutation({
    mutationFn: (patch: StockPreviewSidePrefs) => api.updateStockPreviewPreferences({ stock_preview_periods: patch }),
    onSuccess: async (_, patch) => {
      await qc.cancelQueries({ queryKey: QK.preferences, exact: true })
      qc.setQueryData<Preferences>(QK.preferences, current => current ? {
        ...current,
        stock_preview_periods: { ...normalizeStockPreviewPeriods(current.stock_preview_periods), ...patch },
      } : current)
      void qc.invalidateQueries({ queryKey: QK.preferences, exact: true })
    },
    onError: () => toast('副面板设置保存失败，请重试', 'error'),
  })
  const sideConfig = saveSidePreferences.isPending ? { ...periodConfig, ...saveSidePreferences.variables } : periodConfig

  const onCloseRef = useRef(onClose)
  onCloseRef.current = onClose

  const nav = useListNav<NavItem>({
    items: navListSource ?? [],
    keyOf: navItemKey,
    currentKey: symbol,
    onNavigate: n => onNavigate?.(n.symbol, n.name),
    blocked: () => !!priceAlertDraft || showMonitorEditor || settingsDialog !== null,
    wrapHints: { head: '已到榜首', tail: '已到末尾' },
  })

  const prefetchEnabled = prefs?.stock_preview_prefetch ?? true
  const prefetchSymbols = useMemo(
    () => prefs && prefetchEnabled ? [...new Set(nav.neighbors.map(n => n.symbol))] : [],
    [prefs, prefetchEnabled, nav.neighbors],
  )

  // ESC 分层关闭：先关最高层子面板，再关详情弹窗本身
  useEffect(() => {
    if (!symbol) return
    const handler = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return
      if (periodMenuOpen) {
        setPeriodMenuOpen(false)
        return
      }
      if (rangeMenuOpen) {
        setRangeMenuOpen(false)
        return
      }
      if (showMonitorEditor) {
        setShowMonitorEditor(false)
        return
      }
      if (!priceAlertDraft && settingsDialog === null) {
        onCloseRef.current()
      }
    }
    document.addEventListener('keydown', handler)
    return () => document.removeEventListener('keydown', handler)
  }, [symbol, priceAlertDraft, settingsDialog, showMonitorEditor, periodMenuOpen, rangeMenuOpen])

  // 点击外部关闭周期或区间浮层
  useEffect(() => {
    if (!periodMenuOpen && !rangeMenuOpen) return
    const onDown = (e: MouseEvent) => {
      const target = e.target as Node
      if (periodMenuOpen && periodMenuRef.current && !periodMenuRef.current.contains(target)) {
        setPeriodMenuOpen(false)
      }
      if (rangeMenuOpen && rangeMenuMouseDown.current !== e) {
        setRangeMenuOpen(false)
      }
      rangeMenuMouseDown.current = null
    }
    document.addEventListener('mousedown', onDown)
    return () => document.removeEventListener('mousedown', onDown)
  }, [periodMenuOpen, rangeMenuOpen])

  // 等到服务端偏好就绪后固定本次打开的初始周期，期间用户已选的周期优先。
  useEffect(() => {
    if (!symbol || preferencesLoading) return
    setView(current => current ?? initialView)
    setLastKlineId(current => current ?? initialKlineId)
  }, [symbol, preferencesLoading, initialView, initialKlineId])

  // 弹窗内切股保留当前周期与副面板开关。
  useEffect(() => {
    if (!symbol) {
      setView(null)
      setLastKlineId(null)
      setDateSelectionByPeriod({})
      setReviewPeriod(null)
      setSettingsDialog(null)
      setShowMonitorEditor(false)
      setSideVisibilityOverride(null)
      setSideIntradayDays(1)
      setPeriodMenuOpen(false)
      setRangeMenuOpen(false)
      setLatestPrice(null)
      setTempCustomPeriod(null)
      setQuickError(null)
      setMinuteDaysByPeriod({})
    }
    setPriceAlertDraft(null)
  }, [symbol, strategyDate])

  const minuteHistoryDays = prefs?.minute_history_days ?? null
  const dayOptions = useMemo<number[]>(
    () => INTRADAY_DAY_OPTIONS.filter(d => d === 1 || historical || minuteHistoryDays == null || d <= minuteHistoryDays),
    [historical, minuteHistoryDays],
  )
  const requestedDays = strategyDate ? (reviewPeriod?.date === strategyDate ? reviewPeriod.days : 1) : intradayDays
  const effectiveIntradayDays = dayOptions.includes(requestedDays) ? requestedDays : (dayOptions.includes(5) ? 5 : 1)
  const singleStrategyDate = effectiveIntradayDays === 1 ? strategyDate : undefined

  const minuteKlineDayOptions = useMemo(
    () => MINUTE_LOOKBACK_OPTIONS.filter(d => d === 1 || historical || minuteHistoryDays == null || d <= minuteHistoryDays),
    [historical, minuteHistoryDays],
  )
  const minuteDaysFor = (spec: ChartPeriodSpec) => {
    const days = minuteDaysByPeriod[spec.id]
    return minuteKlineDayOptions.some(option => option === days) ? days : minuteLookbackDaysForPeriod(spec, minuteHistoryDays)
  }
  const effectiveMinuteKlineDays = activeSpec?.family === 'minute' ? minuteDaysFor(activeSpec) : 20

  const defaultSideVisible = periodConfig.side_intraday === 'always' || (periodConfig.side_intraday === 'daily_only' && isNativeDaily)
  const sideId = activeSpec ? resolveSidePanel(sideConfig, activeSpec, sideExtensions.map(item => item.id), minuteUsable) : 'intraday'
  const sideExtension = sideExtensions.find(item => sideId === `extension:${item.id}`)
  const sideSpec = useMemo(() => sideExtension ? undefined : findPeriodSpec(periodConfig, sideId), [sideExtension, periodConfig, sideId])
  const sideIsIntraday = sideSpec?.family === 'intraday'
  const sideLabel = sideExtension?.label ?? sideSpec?.label ?? '分时'
  const visibleSide = isKlineView && (sideVisibilityOverride ?? defaultSideVisible)
  const allSidePeriods = useMemo(() => listPeriodSpecs(periodConfig), [periodConfig])
  const sideRangeSelection = sideSpec ? dateSelectionByPeriod[sideSpec.id] : undefined
  const sideDateRange = useMemo(() => sideSpec?.family === 'daily_plus'
    ? previewDateRange(sideSpec, sideRangeSelection, today, dailyVisibleBars, strategyDate)
    : quoteDateRange, [sideSpec, sideRangeSelection, today, dailyVisibleBars, strategyDate, quoteDateRange])
  const sharedDailyRange = visibleSide && activeSpec?.family === 'daily_plus' && sideSpec?.family === 'daily_plus'
    && dateRange.end === sideDateRange.end
    ? (dateRange.start <= sideDateRange.start ? dateRange : sideDateRange) : undefined
  const sideMinuteDays = sideSpec?.family === 'minute' ? minuteDaysFor(sideSpec) : undefined
  const sharedMinuteDays = visibleSide && activeSpec?.family === 'minute' && sideMinuteDays !== undefined
    ? Math.max(effectiveMinuteKlineDays, sideMinuteDays) : undefined
  const sideDays = dayOptions.includes(sideIntradayDays) ? sideIntradayDays : 1

  // 只观察图表自己的查询。首次慢加载或用户更改指标方案后，按新方案重新安排预取。
  const { data: indicatorLibrary } = useQuery({
    queryKey: QK.chartIndicatorLibrary, queryFn: loadChartIndicatorLibrary,
    enabled: false, subscribed: prefetchSymbols.length > 0,
  })
  const prefetchView = useMemo<PreviewPrefetch>(() => ({
    today, strategyDate, library: indicatorLibrary?.library,
    primary: activeSpec && (minuteUsable || !activeSpec.requiresMinuteCap) ? {
      period: activeSpec, range: dateRange, historyRange: sharedDailyRange,
      days: isIntradayView ? effectiveIntradayDays : effectiveMinuteKlineDays,
      queryDays: sharedMinuteDays, indicators: true,
    } : undefined,
    side: visibleSide && sideSpec && (minuteUsable || !sideSpec.requiresMinuteCap) ? {
      period: sideSpec, range: sideDateRange, historyRange: sharedDailyRange,
      days: sideMinuteDays ?? sideDays, queryDays: sharedMinuteDays,
      indicators: sideIsIntraday || sideConfig.side_indicator_mode === 'custom',
    } : undefined,
  }), [today, strategyDate, indicatorLibrary?.library, activeSpec, minuteUsable, dateRange, sharedDailyRange, isIntradayView,
    effectiveIntradayDays, effectiveMinuteKlineDays, sharedMinuteDays, visibleSide, sideSpec, sideDateRange,
    sideMinuteDays, sideDays, sideIsIntraday, sideConfig.side_indicator_mode])

  const pinnedSpecs = useMemo(
    () => periodConfig.pinned.map(id => findPeriodSpec(periodConfig, id)),
    [periodConfig],
  )
  const pinnedKlineSpecs = useMemo(
    () => pinnedSpecs.filter(s => s.family !== 'intraday'),
    [pinnedSpecs],
  )
  const hasPinnedIntraday = periodConfig.pinned.includes('intraday')

  const klineSlotSpec = useMemo(() => {
    if (isKlineView && activeSpec) return activeSpec
    return findPeriodSpec(periodConfig, lastKlineId, tempCustomPeriod)
  }, [isKlineView, activeSpec, periodConfig, lastKlineId, tempCustomPeriod])

  const activeOutsidePinned = isKlineView && activeSpec && !pinnedKlineSpecs.some(s => s.id === activeSpec.id)
    ? activeSpec
    : null

  const dailyPlusBuiltin = useMemo(
    () => BUILTIN_PERIODS.filter(p => p.family === 'daily_plus'),
    [],
  )
  const minuteBuiltin = useMemo(
    () => BUILTIN_PERIODS.filter(p => p.family === 'minute'),
    [],
  )
  const savedCustomSpecs = useMemo(
    () => periodConfig.custom.map(customDefToSpec),
    [periodConfig.custom],
  )
  const unsavedTempCustom = tempCustomPeriod && !periodConfig.custom.some(c => c.id === tempCustomPeriod.id)
    ? customDefToSpec(tempCustomPeriod)
    : null

  const handleSelectPeriod = (id: string) => {
    setView(id)
    if (id !== 'intraday') setLastKlineId(id)
    setPeriodMenuOpen(false)
    setRangeMenuOpen(false)
  }

  const handleQuickCustomApply = () => {
    const mult = Number(quickMult)
    const built = buildCustomPeriodDef(quickUnit, mult)
    if ('error' in built) {
      setQuickError(built.error)
      return
    }
    if (built.unit === 'minute' && !minuteUsable) {
      setQuickError('当前分钟数据源不可用，请先在数据源设置中启用')
      return
    }
    setQuickError(null)
    if (!periodConfig.custom.some(c => c.id === built.id)) {
      setTempCustomPeriod(built)
    } else {
      setTempCustomPeriod(null)
    }
    handleSelectPeriod(built.id)
  }

  const selectDatePreset = (months: number) => {
    setDateSelectionByPeriod(prev => ({ ...prev, [activePeriodId]: months }))
    setRangeMenuOpen(false)
  }

  const handleRefresh = () => {
    if (!symbol) return
    if (!isExtensionView) {
      qc.invalidateQueries({ queryKey: ['kline', symbol] })
    }
    if (isIntradayView || activeSpec?.family === 'minute' || (visibleSide && sideSpec?.requiresMinuteCap)) {
      qc.invalidateQueries({ queryKey: ['kline-minute-range', symbol] })
      qc.invalidateQueries({ queryKey: ['kline-minute', symbol] })
    }
  }

  const selectIntradayDays = (days: number) => {
    if (strategyDate) {
      setReviewPeriod({ date: strategyDate, days })
      return
    }
    setIntradayDays(days)
    storage.stockPreviewIntradayDays.set(days)
  }

  const openInfoBarSettings = () => setSettingsDialog({ mode: 'info-bar' })
  const openPriceAlert = (targetPrice: number, currentPrice: number) => {
    setPriceAlertDraft({ id: Date.now(), targetPrice, currentPrice })
  }

  const swapPeriods = activeSpec && sideSpec && sideSpec.family !== 'intraday' && activeSpec.id !== sideSpec.id
    && (!activeSpec.requiresMinuteCap || minuteUsable) && (!sideSpec.requiresMinuteCap || minuteUsable)
    && allSidePeriods.some(spec => spec.id === activeSpec.id)
    ? () => {
        handleSelectPeriod(sideSpec.id)
        setSideVisibilityOverride(true)
        saveSidePreferences.mutate({ side_panel: activeSpec.id }, {
          onError: () => {
            setView(current => current === sideSpec.id ? activeSpec.id : current)
            setLastKlineId(current => current === sideSpec.id ? activeSpec.id : current)
          },
        })
      }
    : undefined

  const renderSidePanel = ({
    selectedDate, anchorDate, dailySummary, prevClose, linkedPrice, onPriceHover, loading,
  }: StockPanelSideContext) => {
    if (!symbol) return null
    const sideCustom = sideConfig.side_indicator_mode === 'custom'
    const lookbackDays = sideIsIntraday ? sideDays : sideMinuteDays
    const toolbar = lookbackDays !== undefined && minuteUsable ? (
      <div role="group" aria-label="副面板回看天数" className="inline-flex flex-wrap items-center gap-1.5">
        <span className="text-[11px] text-secondary">回看</span>
        <div className="inline-flex items-center rounded border border-border/60 bg-base/60 p-0.5">
          {(sideIsIntraday ? dayOptions : minuteKlineDayOptions).map(days => (
            <button key={days} type="button" aria-pressed={days === lookbackDays}
              onClick={() => sideIsIntraday ? setSideIntradayDays(days) : setMinuteDaysByPeriod(prev => ({ ...prev, [sideId]: days }))}
              className={`h-5 rounded px-1.5 text-[10px] ${days === lookbackDays
                ? 'bg-accent/20 font-medium text-accent' : 'text-muted hover:bg-elevated hover:text-foreground'}`}>
              {days}日
            </button>
          ))}
        </div>
      </div>
    ) : undefined
    const header = toolbar && <div className="flex min-h-10 items-center border-b border-border/50 bg-elevated/20 px-3 py-1.5">{toolbar}</div>
    const SideContent = sideExtension?.component
    if (sideExtension && SideContent) return (
      <div className="stock-chart-full-state min-w-0" style={{ minHeight: STOCK_KLINE_HEIGHT }}>
        <ExtensionBoundary key={`${sideExtension.id}:${symbol}`} extensionId={sideExtension.extensionId}>
          <Suspense fallback={<div role="status" className="px-3 py-4 text-xs text-muted">正在加载扩展…</div>}>
            <SideContent apiVersion={FRONTEND_EXTENSION_API_VERSION} symbol={symbol} name={name ?? null} strategyDate={strategyDate}
              selectedDate={selectedDate} linkedPrice={linkedPrice} onPriceHover={onPriceHover} height={STOCK_KLINE_HEIGHT} compact />
          </Suspense>
        </ExtensionBoundary>
      </div>
    )
    if (sideIsIntraday) {
      if (!minuteUsable || !selectedDate) return <>
        {header}
        <div role="status" className="stock-chart-body flex min-h-64 items-center justify-center px-3 text-center text-xs text-muted">
          {!minuteUsable ? '分钟数据暂不可用，请前往「设置 → 数据源」配置。' : loading ? '分时加载中…' : '暂无可查看的交易日'}
        </div>
      </>
      const asOf = selectedDate < today ? selectedDate : undefined
      const intradayProps = {
        symbol,
        renderer: 'lightweight' as const,
        height: STOCK_KLINE_HEIGHT,
        customIndicators: true,
        linkedPrice,
        onPriceHover,
        refetchIntervalMs: asOf ? undefined : intradayRefetchMs,
        onPriceDoubleClick: openPriceAlert,
        priceLines: monitorPriceLines,
      }
      return sideDays === 1 ? (
        <StockIntradayChart {...intradayProps} alignedLayout date={selectedDate} toolbarStart={toolbar}
          strategyReview={!!asOf} dailySummary={dailySummary} prevClose={prevClose} currentPrice={latestPrice ?? undefined} />
      ) : <>
        {header}
        <div className="stock-chart-body stock-preview-side-content min-w-0">
          <StockMultiDayIntradayChart {...intradayProps} days={sideDays} asOf={asOf} />
        </div>
      </>
    }
    if (!sideSpec) return null
    const minuteAsOf = anchorDate && anchorDate < today ? anchorDate : undefined
    // 日期在已加载的主图窗口内时，副图移动视口即可；自定义 N 日仍从年初对齐分桶。
    const focusedRange = sideSpec.family === 'daily_plus' && anchorDate
      && (anchorDate < sideDateRange.start || anchorDate > sideDateRange.end)
      ? {
          start: anchorDate < sideDateRange.start
            ? (sideSpec.unit === 'day' && sideSpec.multiplier > 1 ? `${anchorDate.slice(0, 4)}-01-01`
              : sharedDailyRange?.start && sharedDailyRange.start <= anchorDate ? sharedDailyRange.start : klineDateRange(1, anchorDate).start)
            : sideDateRange.start,
          end: anchorDate > sideDateRange.end ? anchorDate : sideDateRange.end,
        } : sideDateRange
    const sideHistoryRange = sharedDailyRange && sharedDailyRange.start <= focusedRange.start && sharedDailyRange.end === focusedRange.end
      ? sharedDailyRange : undefined
    const sharesMinuteQuery = sharedMinuteDays !== undefined && minuteAsOf === (historical ? strategyDate : undefined)
    return <StockPanel
      key={sideSpec.id}
      symbol={symbol}
      renderer="lightweight"
      height={STOCK_KLINE_HEIGHT}
      embedded
      hideInfoBar
      showIntraday={false}
      customIndicators={sideCustom}
      showLimitMarkers={false}
      period={sideSpec}
      dateRange={focusedRange}
      historyDateRange={sideHistoryRange}
      compactDaily={!!sideHistoryRange || sideSpec.id !== 'daily'}
      minuteDays={sideMinuteDays}
      minuteQueryDays={sharesMinuteQuery ? sharedMinuteDays : sideMinuteDays}
      minuteAsOf={minuteAsOf}
      skipMinuteAutoSync={sharesMinuteQuery}
      focusDate={anchorDate}
      comparisonPrice={linkedPrice}
      onPriceHover={onPriceHover}
      rangeControl={toolbar}
      visibleBars={dailyVisibleBars}
      priceLines={monitorPriceLines}
      onPriceDoubleClick={openPriceAlert}
      refetchIntervalMs={sharesMinuteQuery || historical ? undefined : intradayRefetchMs}
    />
  }

  const rangePresets = activeSpec && isDailyPlus ? rangePresetsForPeriod(activeSpec) : []
  const matchedPreset = useMemo(() => {
    if (!activeSpec || !isDailyPlus) return null
    return rangePresets.find(p => {
      const candidate = klineDateRange(p.months, today)
      const expectedStart = activeSpec.unit === 'day' && activeSpec.multiplier > 1
        ? `${candidate.start.slice(0, 4)}-01-01`
        : candidate.start
      return dateRange.end === today && dateRange.start === expectedStart
    }) ?? null
  }, [activeSpec, isDailyPlus, rangePresets, today, dateRange])

  const rangeControl = isDailyPlus ? (
    <div
      className="relative flex flex-wrap items-center gap-1"
      onMouseDownCapture={event => {
        // 日历通过 Portal 挂在 body 下，沿 React 组件树捕获才能识别区间内的按下事件。
        if (rangeMenuOpen) rangeMenuMouseDown.current = event.nativeEvent
      }}
    >
      <div className="inline-flex items-center rounded border border-border/60 bg-base/60 p-0.5">
        {rangePresets.map(p => {
          const isActive = matchedPreset?.months === p.months
          return (
            <button
              key={p.label}
              type="button"
              aria-pressed={isActive}
              onClick={() => selectDatePreset(p.months)}
              className={`h-5 shrink-0 whitespace-nowrap rounded px-2 text-[10px] transition-colors cursor-pointer ${
                isActive
                  ? 'bg-accent/20 text-accent font-medium'
                  : 'text-muted hover:text-secondary hover:bg-elevated/60'
              }`}
            >
              {p.label}
            </button>
          )
        })}
      </div>
      <button
        type="button"
        aria-haspopup="dialog"
        aria-expanded={rangeMenuOpen}
        aria-label="自定义日期区间"
        title="自定义起止日期"
        onClick={() => setRangeMenuOpen(v => !v)}
        className={`inline-flex h-6 items-center gap-1 rounded border px-1.5 text-[10px] transition-colors ${
          !matchedPreset
            ? 'border-accent/40 bg-accent/10 text-accent font-medium'
            : 'border-border/60 bg-base/60 text-secondary hover:border-border hover:text-foreground'
        }`}
      >
        <Calendar className="h-3 w-3" />
        {!matchedPreset && <span>{dateRange.start.slice(2)}~{dateRange.end.slice(2)}</span>}
      </button>
      {rangeMenuOpen && (
        <div
          role="dialog"
          aria-label="日期区间选择"
          className="absolute left-0 top-full z-30 mt-1 w-72 rounded-card border border-border bg-surface p-3 shadow-xl"
        >
          <div className="mb-2 text-[11px] font-medium text-secondary">自定义起止日期</div>
          <div className="flex items-center justify-between gap-1.5">
            <DatePicker
              value={dateRange.start}
              onChange={start => setDateSelectionByPeriod(prev => ({ ...prev, [activePeriodId]: { ...dateRange, start } }))}
              max={dateRange.end}
            />
            <span className="text-[10px] text-muted">~</span>
            <DatePicker
              value={dateRange.end}
              onChange={end => setDateSelectionByPeriod(prev => ({ ...prev, [activePeriodId]: { ...dateRange, end } }))}
              min={dateRange.start}
            />
          </div>
        </div>
      )}
    </div>
  ) : activeSpec?.family === 'minute' ? (
    <div role="group" aria-label="分钟回看天数" className="inline-flex items-center rounded border border-border/60 bg-base/60 p-0.5">
      {minuteKlineDayOptions.map(days => (
        <button
          key={days}
          type="button"
          aria-pressed={effectiveMinuteKlineDays === days}
          onClick={() => setMinuteDaysByPeriod(prev => ({ ...prev, [activePeriodId]: days }))}
          className={`h-5 rounded px-2 text-[10px] transition-colors cursor-pointer ${
            effectiveMinuteKlineDays === days
              ? 'bg-accent/20 text-accent font-medium'
              : 'text-muted hover:text-secondary hover:bg-elevated/60'
          }`}
        >
          {days}日
        </button>
      ))}
    </div>
  ) : null

  const renderPeriodMenu = () => periodMenuOpen && (
    <div
      role="menu"
      aria-label="周期菜单"
      className="absolute left-0 top-full z-30 mt-1.5 w-72 rounded-card border border-border bg-surface p-3 shadow-xl"
    >
      <div className="space-y-2.5">
        <div>
          <div className="mb-1.5 text-[10px] font-medium text-muted">日线及以上</div>
          <div className="grid grid-cols-5 gap-1">
            {dailyPlusBuiltin.map(spec => {
              const active = !isExtensionView && activeSpec?.id === spec.id
              return (
                <button
                  key={spec.id}
                  type="button"
                  role="menuitemradio"
                  aria-checked={active}
                  onClick={() => handleSelectPeriod(spec.id)}
                  className={`h-7 rounded px-1.5 text-xs transition-colors ${
                    active ? 'bg-accent/20 text-accent font-medium' : 'bg-elevated/50 text-foreground hover:bg-elevated'
                  }`}
                >
                  {spec.label}
                </button>
              )
            })}
          </div>
        </div>

        <div>
          <div className="mb-1.5 flex items-center justify-between text-[10px] font-medium text-muted">
            <span>分钟周期</span>
            {!minuteUsable && <span className="text-[10px] text-warning">需配置分钟源</span>}
          </div>
          <div className="grid grid-cols-5 gap-1">
            {minuteBuiltin.map(spec => {
              const disabled = !minuteUsable
              const active = !isExtensionView && activeSpec?.id === spec.id
              return (
                <button
                  key={spec.id}
                  type="button"
                  role="menuitemradio"
                  aria-checked={active}
                  disabled={disabled}
                  onClick={() => handleSelectPeriod(spec.id)}
                  className={`h-7 rounded px-1.5 text-xs transition-colors disabled:opacity-40 disabled:cursor-not-allowed ${
                    active ? 'bg-accent/20 text-accent font-medium' : 'bg-elevated/50 text-foreground hover:bg-elevated'
                  }`}
                >
                  {spec.label}
                </button>
              )
            })}
          </div>
        </div>

        <div>
          <div className="mb-1.5 flex items-center justify-between text-[10px] font-medium text-muted">
            <span>自定义周期</span>
            {unsavedTempCustom && tempCustomPeriod && (
              <button
                type="button"
                disabled={saveQuickCustom.isPending}
                onClick={() => saveQuickCustom.mutate(tempCustomPeriod)}
                className="inline-flex items-center gap-0.5 text-[10px] text-accent hover:underline disabled:opacity-50"
              >
                <BookmarkPlus className="h-3 w-3" />存为常用
              </button>
            )}
          </div>
          {(savedCustomSpecs.length > 0 || unsavedTempCustom) && (
            <div className="mb-1.5 flex flex-wrap gap-1">
              {[...savedCustomSpecs, ...(unsavedTempCustom ? [unsavedTempCustom] : [])].map(spec => {
                const disabled = spec.requiresMinuteCap && !minuteUsable
                const active = !isExtensionView && activeSpec?.id === spec.id
                return (
                  <button
                    key={spec.id}
                    type="button"
                    role="menuitemradio"
                    aria-checked={active}
                    disabled={disabled}
                    onClick={() => handleSelectPeriod(spec.id)}
                    className={`inline-flex h-6 items-center gap-1 rounded px-2 text-xs transition-colors disabled:opacity-40 ${
                      active ? 'bg-accent/20 text-accent font-medium' : 'bg-elevated/50 text-foreground hover:bg-elevated'
                    }`}
                  >
                    {active && <Check className="h-2.5 w-2.5" />}
                    <span>{spec.label}</span>
                  </button>
                )
              })}
            </div>
          )}
          <div className="flex items-center gap-1 text-xs">
            <input
              type="number"
              min={2}
              max={quickUnit === 'day' ? 120 : 240}
              value={quickMult}
              onChange={e => { setQuickMult(e.target.value); setQuickError(null) }}
              aria-label="临时周期数值"
              className="h-7 w-14 rounded border border-border bg-base px-1.5 font-mono text-xs text-foreground outline-none focus:border-accent"
            />
            <select
              value={quickUnit}
              onChange={e => { setQuickUnit(e.target.value as 'day' | 'minute'); setQuickError(null) }}
              aria-label="临时周期单位"
              className="h-7 rounded border border-border bg-base px-1.5 text-xs text-foreground outline-none"
            >
              <option value="day">交易日</option>
              <option value="minute">分钟</option>
            </select>
            <button
              type="button"
              onClick={handleQuickCustomApply}
              className="h-7 flex-1 rounded bg-accent/20 px-2 text-xs font-medium text-accent hover:bg-accent/30"
            >
              查看
            </button>
          </div>
          {quickError && <p role="alert" className="mt-1 text-[10px] text-danger">{quickError}</p>}
        </div>

        <div className="border-t border-border/60 pt-1.5">
          <button
            type="button"
            role="menuitem"
            onClick={() => {
              setPeriodMenuOpen(false)
              setSettingsDialog({ mode: 'defaults', tab: 'periods' })
            }}
            className="flex w-full items-center justify-between rounded px-2 py-1.5 text-left text-xs text-secondary hover:bg-elevated hover:text-foreground"
          >
            <span>管理周期 / 钉选到顶栏…</span>
            <Settings className="h-3 w-3 text-muted" />
          </button>
        </div>
      </div>
    </div>
  )

  const footerView: 'daily' | 'intraday' = isIntradayView ? 'intraday' : 'daily'
  const showFooterSlot = !isExtensionView

  return (
    <AnimatePresence>
      {symbol && (
        <div className="fixed inset-0 z-50 flex items-center justify-center">
          <motion.div
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.15 }}
            className="absolute inset-0 bg-black/60 backdrop-blur-sm"
            {...backdrop}
          />

          <motion.div
            initial={{ opacity: 0, scale: 0.95, y: 12 }}
            animate={{ opacity: 1, scale: 1, y: 0 }}
            exit={{ opacity: 0, scale: 0.97, y: 8 }}
            transition={{ duration: 0.2, ease: [0.16, 1, 0.3, 1] }}
            className={cn(
              'relative rounded-dialog border border-border bg-surface shadow-2xl shadow-black/50 overflow-hidden flex flex-col',
              maximized ? 'w-screen h-screen max-w-none max-h-none rounded-none' : 'w-[96vw] max-w-[1360px] h-[min(92vh,960px)] max-h-[95vh] sm:w-[94vw]',
            )}
            role="dialog"
            aria-modal="true"
            aria-label={`${symbol} 个股详情`}
          >
            {/* 顶栏：左标的身份与切股，中分组周期主轴 + 扩展 Tab，右全局操作 */}
            <div className="shrink-0 border-b border-border/60 bg-elevated/30">
              <div className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-3 gap-y-2 px-4 py-2 sm:px-5 min-[1152px]:grid-cols-[minmax(12rem,1fr)_minmax(0,auto)_auto]">
                <div className="flex min-w-0 flex-wrap items-center gap-2">
                  {(() => {
                    const board = symbol ? boardTag(symbol) : null
                    return board ? (
                      <span className={`inline-flex items-center justify-center w-[18px] h-[18px] rounded text-[9px] font-bold leading-none border ${board.color}`}>
                        {board.label}
                      </span>
                    ) : null
                  })()}
                  <span className="shrink-0 font-mono text-[15px] font-semibold tracking-tight text-foreground">{symbol}</span>
                  {name && <span className="max-w-48 truncate text-xs text-secondary" title={name}>{name}</span>}
                  {strategyDate && <span className="whitespace-nowrap text-xs text-secondary">策略日 <time dateTime={strategyDate}>{strategyDate}</time></span>}
                  <NavPager nav={nav} prevLabel="上一只" nextLabel="下一只" />
                </div>

                <div className="col-start-2 row-start-1 flex shrink-0 items-center gap-1 min-[1152px]:col-start-3">
                  {inWatchlist ? (
                    <button
                      type="button"
                      onClick={() => toggleWatchlist.mutate({ action: 'remove' })}
                      disabled={toggleWatchlist.isPending}
                      className="rounded-btn p-1.5 text-[#FACC15] transition-colors cursor-pointer hover:bg-elevated disabled:opacity-50"
                      title="移出自选"
                      aria-label={`将 ${symbol} 移出自选`}
                    >
                      <Star className="h-4 w-4" />
                    </button>
                  ) : (
                    <WatchlistAddMenu
                      onSelect={groupId => toggleWatchlist.mutate({ action: 'add', groupId })}
                      disabled={toggleWatchlist.isPending}
                      triggerClassName="rounded-btn p-1.5 text-muted transition-colors cursor-pointer hover:bg-elevated hover:text-foreground disabled:opacity-50"
                      ariaLabel={`将 ${symbol} 加入自选`}
                    >
                      <Star className="h-4 w-4" />
                    </WatchlistAddMenu>
                  )}

                  <button
                    type="button"
                    onClick={() => setPriceAlertDraft({ id: Date.now(), currentPrice: triggerInfo?.price ?? latestPrice ?? null })}
                    className="relative p-1.5 rounded-btn text-secondary hover:text-foreground hover:bg-elevated transition-colors cursor-pointer"
                    title="点位提醒（双击主图也可设）"
                    aria-label="点位提醒"
                  >
                    <Bell className="h-4 w-4" />
                    {monitorPriceLines.length > 0 && (
                      <span
                        data-testid="price-alert-badge"
                        className="absolute -right-0.5 -top-0.5 inline-flex h-3.5 min-w-[14px] items-center justify-center rounded-full bg-accent px-1 font-mono text-[9px] font-semibold leading-none text-white"
                      >
                        {monitorPriceLines.length}
                      </span>
                    )}
                  </button>

                  <button
                    type="button"
                    onClick={() => setShowMonitorEditor(true)}
                    className="p-1.5 rounded-btn text-amber-400 hover:bg-amber-400/10 transition-colors cursor-pointer"
                    title="加监控"
                    aria-label="加监控"
                  >
                    <RadioTower className="h-4 w-4" />
                  </button>

                  {!isExtensionView && (
                    <button
                      type="button"
                      onClick={handleRefresh}
                      className="p-1.5 rounded-btn text-secondary hover:text-foreground hover:bg-elevated transition-colors"
                      title="刷新"
                      aria-label="刷新"
                    >
                      <RefreshCw className="h-4 w-4" />
                    </button>
                  )}

                  <button
                    type="button"
                    onClick={() => setMaximized(v => !v)}
                    className="p-1.5 rounded-btn text-secondary hover:text-foreground hover:bg-elevated transition-colors"
                    title={maximized ? '缩小' : '放大'}
                    aria-label={maximized ? '缩小' : '放大'}
                  >
                    {maximized ? <Minimize2 className="h-4 w-4" /> : <Maximize2 className="h-4 w-4" />}
                  </button>

                  <button
                    type="button"
                    onClick={() => setSettingsDialog({ mode: 'defaults', tab: 'general' })}
                    disabled={preferencesLoading}
                    className="shrink-0 rounded-btn p-1.5 text-secondary transition-colors hover:bg-elevated hover:text-foreground disabled:opacity-50"
                    title="默认配置"
                    aria-label="个股详情设置"
                    aria-haspopup="dialog"
                  >
                    <Settings className="h-4 w-4" />
                  </button>

                  <button
                    type="button"
                    onClick={onClose}
                    className="shrink-0 rounded-btn p-1.5 text-secondary transition-colors hover:bg-danger/15 hover:text-danger"
                    aria-label="关闭个股详情"
                    title="关闭"
                  >
                    <X className="h-4 w-4" />
                  </button>
                </div>

                {/* 主图视图与副面板入口共用顶栏。 */}
                <div className="col-span-full row-start-2 flex min-w-0 flex-wrap items-center gap-2 border-t border-border/50 pt-2 min-[1152px]:col-[2/3] min-[1152px]:row-start-1 min-[1152px]:justify-end min-[1152px]:border-t-0 min-[1152px]:pt-0">
                  <div role="tablist" aria-label="图表视图" className="inline-flex max-w-full flex-wrap items-center gap-0.5 rounded border border-border/60 bg-base/60 p-0.5">
                    {pinnedKlineSpecs.length <= 1 ? (
                      <div ref={periodMenuRef} className={`relative inline-flex items-center rounded ${isKlineView ? 'bg-accent/20 text-accent' : 'text-muted hover:text-secondary hover:bg-elevated/60'}`}>
                        <button
                          id={`${panelId}-${klineSlotSpec.id}`}
                          type="button"
                          role="tab"
                          aria-selected={isKlineView}
                          aria-controls={panelId}
                          onClick={() => {
                            if (isKlineView) {
                              setPeriodMenuOpen(v => !v)
                            } else {
                              handleSelectPeriod(klineSlotSpec.id)
                            }
                          }}
                          className={`inline-flex h-6 items-center gap-1 pl-2.5 pr-1 text-[11px] transition-colors ${isKlineView ? 'font-medium' : ''}`}
                        >
                          <LineChart className="h-3 w-3" />
                          <span className="truncate">{klineSlotSpec.label}</span>
                        </button>
                        <button
                          type="button"
                          aria-haspopup="menu"
                          aria-expanded={periodMenuOpen}
                          aria-label="更多周期"
                          onClick={() => setPeriodMenuOpen(v => !v)}
                          className="inline-flex h-6 items-center px-1 text-[11px] transition-colors hover:opacity-80"
                        >
                          <ChevronDown className="h-3 w-3" />
                        </button>
                        {renderPeriodMenu()}
                      </div>
                    ) : (
                      <div ref={periodMenuRef} className="relative inline-flex flex-wrap items-center gap-0.5">
                        {pinnedKlineSpecs.map(spec => {
                          const disabled = spec.family === 'minute' && !minuteUsable
                          const selected = !isExtensionView && activeSpec?.id === spec.id
                          return (
                            <button
                              key={spec.id}
                              id={`${panelId}-${spec.id}`}
                              type="button"
                              role="tab"
                              disabled={disabled}
                              aria-selected={selected}
                              aria-controls={panelId}
                              title={disabled ? '需在设置 → 数据源配置分钟数据能力' : spec.label}
                              onClick={() => handleSelectPeriod(spec.id)}
                              className={`inline-flex h-6 max-w-full items-center gap-1 rounded px-2.5 text-[11px] transition-colors disabled:opacity-40 disabled:cursor-not-allowed ${
                                selected ? 'bg-accent/20 text-accent font-medium' : 'text-muted hover:text-secondary hover:bg-elevated/60'
                              }`}
                            >
                              {spec.id === 'daily' && <LineChart className="h-3 w-3" />}
                              <span className="truncate">{spec.label}</span>
                            </button>
                          )
                        })}
                        <button
                          type="button"
                          aria-haspopup="menu"
                          aria-expanded={periodMenuOpen}
                          aria-label="更多周期"
                          onClick={() => setPeriodMenuOpen(v => !v)}
                          className={`inline-flex h-6 items-center gap-0.5 rounded px-2 text-[11px] transition-colors ${
                            activeOutsidePinned
                              ? 'bg-accent/20 text-accent font-medium'
                              : 'text-muted hover:text-secondary hover:bg-elevated/60'
                          }`}
                        >
                          {activeOutsidePinned && <span>{activeOutsidePinned.label}</span>}
                          <ChevronDown className="h-3 w-3" />
                        </button>
                        {renderPeriodMenu()}
                      </div>
                    )}

                    {(hasPinnedIntraday || extensionTabs.length > 0) && (
                      <span className="mx-0.5 h-3.5 w-px bg-border/60" aria-hidden="true" />
                    )}

                    {hasPinnedIntraday && (
                      <button
                        id={`${panelId}-intraday`}
                        type="button"
                        role="tab"
                        aria-selected={isIntradayView}
                        aria-controls={panelId}
                        onClick={() => handleSelectPeriod('intraday')}
                        className={`inline-flex h-6 max-w-full items-center gap-1 rounded px-2.5 text-[11px] transition-colors ${
                          isIntradayView ? 'bg-accent/20 text-accent font-medium' : 'text-muted hover:text-secondary hover:bg-elevated/60'
                        }`}
                      >
                        <Clock className="h-3 w-3" />
                        <span>分时</span>
                      </button>
                    )}

                    {extensionTabs.map(tab => {
                      const key = `extension:${tab.id}`
                      return (
                        <button
                          key={key}
                          id={`${panelId}-${key}`}
                          type="button"
                          role="tab"
                          aria-selected={view === key}
                          aria-controls={panelId}
                          onClick={() => setView(key)}
                          className={`inline-flex h-6 max-w-full items-center gap-1 rounded px-2.5 text-[11px] transition-colors ${
                            view === key ? 'bg-accent/20 text-accent font-medium' : 'text-muted hover:text-secondary hover:bg-elevated/60'
                          }`}
                        >
                          <span className="truncate">{tab.label}</span>
                        </button>
                      )
                    })}
                  </div>

                  {isKlineView && (
                    <StockPreviewSideControls
                      selected={sideConfig.side_panel === 'auto' ? 'auto' : sideId}
                      label={sideLabel}
                      periods={allSidePeriods}
                      extensions={sideExtensions}
                      primaryId={activePeriodId}
                      minuteUsable={minuteUsable}
                      customIndicators={sideConfig.side_indicator_mode === 'custom'}
                      saving={preferencesLoading || saveSidePreferences.isPending}
                      expanded={visibleSide}
                      panelId={sidePanelId}
                      onSelect={id => {
                        setSideVisibilityOverride(true)
                        if (id !== sideConfig.side_panel) saveSidePreferences.mutate({ side_panel: id })
                      }}
                      onIndicatorModeChange={custom => saveSidePreferences.mutate({ side_indicator_mode: custom ? 'custom' : 'compact' })}
                      onSwap={swapPeriods}
                      onToggle={() => setSideVisibilityOverride(prev => !(prev ?? defaultSideVisible))}
                    />
                  )}

                  {isIntradayView && (
                    <div role="group" aria-label="分时周期" className="inline-flex shrink-0 items-center rounded border border-border/60 bg-base/60 p-0.5">
                      {dayOptions.map(days => (
                        <button
                          key={days}
                          type="button"
                          aria-pressed={effectiveIntradayDays === days}
                          onClick={() => selectIntradayDays(days)}
                          className={`h-6 rounded px-2 text-[11px] transition-colors ${
                            effectiveIntradayDays === days
                              ? 'bg-accent/20 text-accent font-medium'
                              : 'text-muted hover:text-secondary hover:bg-elevated/60'
                          }`}
                        >
                          {days}日
                        </button>
                      ))}
                    </div>
                  )}
                </div>
              </div>
            </div>

            {/* 常驻报价条（今日实时 / 策略日口径）：切周期或扩展页签绝不卸载或重连行情 */}
            <div className="shrink-0 bg-surface px-3 pt-2 pb-0 sm:px-4">
              <StockPanel
                onAssetType={handleAssetType}
                onLatestPrice={setLatestPrice}
                symbol={symbol}
                renderer="lightweight"
                showQuoteIdentity={!name}
                showInfoBarCustomizer={!preferencesLoading}
                onCustomizeInfoBar={openInfoBarSettings}
                dateRange={quoteDateRange}
                infoBarOnly
                strategyDate={strategyDate}
                prefetchSymbols={prefetchSymbols}
                prefetchView={prefetchView}
                addedDate={addedDate}
              />
            </div>

            {/* 触发信息条 & 异动边缘信息条 */}
            {(triggerInfo || abRow) && (
              <div className="shrink-0 divide-y divide-border/50 border-t border-border/50">
                {triggerInfo && (
                  <div className="flex flex-wrap items-center gap-x-4 gap-y-1 border-b border-amber-400/20 bg-amber-400/[0.06] px-5 py-1.5">
                    <div className="flex items-center gap-2 shrink-0">
                      <span className="text-[10px] font-semibold text-amber-400">⚡ 触发</span>
                      {triggerInfo.ts && (
                        <span className="text-[11px] text-secondary font-mono">
                          {new Date(triggerInfo.ts).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })}
                        </span>
                      )}
                    </div>
                    <div className="flex items-center gap-2 shrink-0">
                      {triggerInfo.price != null && (
                        <span className="text-[11px] font-mono text-foreground/80">{fmtAssetPrice(triggerInfo.price, assetType)}</span>
                      )}
                      {triggerInfo.changePct != null && (
                        <span className={`text-[11px] font-mono font-medium ${triggerInfo.changePct >= 0 ? 'text-danger' : 'text-bear'}`}>
                          {triggerInfo.changePct >= 0 ? '+' : ''}{(triggerInfo.changePct * 100).toFixed(2)}%
                        </span>
                      )}
                    </div>
                    <div className="flex items-center gap-2 flex-wrap min-w-0">
                      {triggerInfo.message && (
                        <span className="text-[11px] text-foreground/70 truncate">{triggerInfo.message}</span>
                      )}
                      {triggerInfo.signals && triggerInfo.signals.length > 0 && (
                        <div className="flex items-center gap-1 flex-wrap">
                          {triggerInfo.signals.map((s, j) => (
                            <span key={j} className="rounded bg-accent/10 px-1.5 py-0.5 text-[9px] text-accent/80">{cnSignal(s, customNames)}</span>
                          ))}
                        </div>
                      )}
                    </div>
                  </div>
                )}

                {abRow && (() => {
                  const meta = AB_STATUS_META[abRow.status] ?? AB_STATUS_META.watch
                  return (
                    <div className={`flex flex-wrap items-center gap-x-3 gap-y-1 px-5 py-1.5 ${meta.bar}`}>
                      <span className="flex shrink-0 items-center gap-1.5">
                        <Activity className={`h-3.5 w-3.5 ${meta.icon}`} />
                        <span className={`text-[11px] font-bold ${meta.icon}`}>异动</span>
                        <span className={`rounded px-1.5 py-0.5 text-[10px] ${meta.cls}`}>
                          {meta.label}
                        </span>
                      </span>
                      {Object.entries(abRow.windows)
                        .sort((a, b) => parseInt(a[0], 10) - parseInt(b[0], 10))
                        .map(([w, info]) => {
                          const dominant = abDominantWindow?.[0] === w
                          return (
                            <span
                              key={w}
                              title={`近${parseInt(w, 10)}日累计偏离(含实时) / 交易所规则阈值 · 接近度=|偏离|/阈值`}
                              className={`shrink-0 rounded border px-1.5 py-0.5 font-mono text-[11px] ${
                                dominant
                                  ? 'border-border bg-elevated font-semibold text-foreground'
                                  : 'border-border/60 bg-base/40 text-secondary'
                              }`}
                            >
                              {parseInt(w, 10)}日{' '}
                              <span className={info.value >= 0 ? 'text-bull' : 'text-bear'}>{fmtPct(info.value)}</span>
                              <span className="text-muted"> / ±{(info.threshold * 100).toFixed(0)}%</span>
                              <span className="text-muted"> · 接近{(info.closeness * 100).toFixed(0)}%</span>
                            </span>
                          )
                        })}
                      <span
                        className="ml-auto shrink-0 font-mono text-[10px] text-muted"
                        title="异动引擎上次计算时间"
                      >
                        计算于 {fmtAbnormalCalcTime(abnormal.data?.asof ?? 0)}
                      </span>
                    </div>
                  )
                })()}
              </div>
            )}

            <div
              role="tabpanel"
              id={panelId}
              aria-labelledby={`${panelId}-${isExtensionView ? view : activePeriodId}`}
              className="min-h-0 flex-1 overflow-auto px-3 pt-1.5 pb-3 sm:px-4"
            >
              {preferencesLoading && viewOverride === null ? (
                <div role="status" className="px-3 py-4 text-xs text-muted">正在读取图表配置…</div>
              ) : isKlineView && activeSpec ? (
                <StockPanel
                  hideInfoBar
                  onAssetType={handleAssetType}
                  symbol={symbol}
                  renderer="lightweight"
                  customIndicators
                  height={STOCK_KLINE_HEIGHT}
                  sidePanel={{ id: `${sideId}:${sideDays}:${sideConfig.side_indicator_mode}`, regionId: sidePanelId, visible: visibleSide,
                    intraday: sideIsIntraday, render: renderSidePanel }}
                  strategyDate={strategyDate}
                  dateRange={dateRange}
                  period={activeSpec}
                  historyDateRange={sharedDailyRange}
                  compactDaily={!!sharedDailyRange || !isNativeDaily}
                  minuteDays={activeSpec.family === 'minute' ? effectiveMinuteKlineDays : undefined}
                  minuteQueryDays={sharedMinuteDays}
                  rangeControl={rangeControl}
                  visibleBars={dailyVisibleBars}
                  priceLines={monitorPriceLines}
                  onPriceDoubleClick={openPriceAlert}
                  refetchIntervalMs={historical ? undefined : intradayRefetchMs}
                  addedDate={addedDate}
                />
              ) : isIntradayView ? (
                singleStrategyDate ? <StockIntradayChart
                  customIndicators
                  strategyReview
                  symbol={symbol}
                  date={singleStrategyDate}
                  renderer="lightweight"
                  height={480}
                  refetchIntervalMs={historical ? undefined : intradayRefetchMs}
                  priceLines={monitorPriceLines}
                  onPriceDoubleClick={openPriceAlert}
                /> : <StockMultiDayIntradayChart
                  customIndicators
                  symbol={symbol}
                  renderer="lightweight"
                  days={effectiveIntradayDays}
                  asOf={historical ? strategyDate : undefined}
                  height={480}
                  refetchIntervalMs={historical ? undefined : intradayRefetchMs}
                  priceLines={monitorPriceLines}
                  onPriceDoubleClick={openPriceAlert}
                />
              ) : selectedTab && TabContent && (
                <ExtensionBoundary key={`${selectedTab.id}:${symbol}`} extensionId={selectedTab.extensionId}>
                  <Suspense fallback={<div role="status" className="text-xs text-muted">加载中…</div>}>
                    <TabContent symbol={symbol} name={name ?? null} strategyDate={strategyDate} />
                  </Suspense>
                </ExtensionBoundary>
              )}
            </div>

            {showFooterSlot && (
              <div className="shrink-0">
                <ExtensionSlot
                  name="stock-preview.footer"
                  context={{ symbol, name: name ?? null, view: footerView, periodId: activeSpec?.id }}
                />
              </div>
            )}

            <AnimatePresence>
              {showMonitorEditor && symbol && (
                <motion.div
                  initial={{ opacity: 0 }}
                  animate={{ opacity: 1 }}
                  exit={{ opacity: 0 }}
                  className="absolute inset-0 z-20 flex items-start justify-center overflow-auto bg-black/40 p-4"
                  onClick={() => setShowMonitorEditor(false)}
                >
                  <div className="mt-8 w-full max-w-2xl" onClick={e => e.stopPropagation()}>
                    <RuleEditor
                      rule={null}
                      simple
                      preset={{
                        scope: 'symbols',
                        symbols: [symbol],
                        type: 'signal',
                        logic: 'or',
                      }}
                      onClose={() => setShowMonitorEditor(false)}
                      onSaved={() => setShowMonitorEditor(false)}
                    />
                  </div>
                </motion.div>
              )}
            </AnimatePresence>

            <NavWrapToast message={nav.wrapMsg} />
          </motion.div>
        </div>
      )}
      {symbol && settingsDialog?.mode === 'defaults' && (
        <StockPreviewSettingsDialog
          key={`default-settings-${settingsDialog.tab ?? 'general'}`}
          dailyVisibleBars={dailyVisibleBars}
          prefetchEnabled={prefetchEnabled}
          periodConfig={periodConfig}
          sideExtensions={sideExtensions}
          initialTab={settingsDialog.tab ?? 'general'}
          onCustomizeInfoBar={openInfoBarSettings}
          onClose={() => setSettingsDialog(null)}
        />
      )}
      {symbol && settingsDialog?.mode === 'info-bar' && (
        <StockInfoBarCustomizer key="info-bar-settings" onClose={() => setSettingsDialog(null)} />
      )}
      {symbol && priceAlertDraft && (
        <PriceAlertDialog
          assetType={assetType}
          key={`${symbol}-${priceAlertDraft.id}`}
          symbol={symbol}
          name={name ?? ''}
          initialTarget={priceAlertDraft.targetPrice}
          initialCurrentPrice={priceAlertDraft.currentPrice}
          onClose={() => setPriceAlertDraft(null)}
        />
      )}
    </AnimatePresence>
  )
}
