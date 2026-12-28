import { useEffect, useRef, useState } from 'react'
import { Link, useLocation } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { ArrowLeft, ExternalLink, Loader2, RefreshCw } from 'lucide-react'
import { api, type MinuteKlineRow } from '@/lib/api'
import { formatMinuteTime } from '@/lib/intraday-chart'
import { QK } from '@/lib/queryKeys'
import { hydrateUiPrefs, setUiPref } from '@/lib/uiPrefs'
import { usePreferences } from '@/lib/useSharedQueries'
import { cn } from '@/lib/cn'
import { MiniIntraday, type MiniIntradayComparisonPoint } from '@/components/stock-table/MiniIntraday'
import type { FrontendSlotContextMap } from '@/extensions/types'

type MarketSlotProps = FrontendSlotContextMap['layout.market.extra']

const EMPTY_MINUTE_ROWS: MinuteKlineRow[] = []
const EMPTY_EW_ROWS: MiniIntradayComparisonPoint[] = []
export const SIDEBAR_INDEX_STORAGE_KEY = 'tf-sidebar-index-intraday'

function readSavedSymbol(): string | null {
  try {
    const raw = localStorage.getItem(SIDEBAR_INDEX_STORAGE_KEY)?.trim()
    return raw ? raw : null
  } catch {
    return null
  }
}

function fmtIndexValue(v: number | null | undefined) {
  if (v == null || Number.isNaN(Number(v))) return '--'
  return Number(v).toFixed(2)
}

function fmtIndexPct(v: number | null | undefined) {
  if (v == null || Number.isNaN(Number(v))) return '--'
  return `${Number(v) >= 0 ? '+' : ''}${Number(v).toFixed(2)}%`
}

function indexPctClass(v: number | null | undefined) {
  if (v == null || Number.isNaN(Number(v))) return 'tsp-sidebar-note'
  const n = Number(v)
  if (n === 0) return 'text-foreground'
  return n > 0 ? 'tsp-sidebar-rise' : 'tsp-sidebar-fall'
}

/**
 * 侧栏四大指数与按需日内分时切换组件（挂载于 layout.market.extra 插槽）。
 * 默认展示四大指数列表（0 分钟请求）；有分钟K能力时点击任意指数切换为该指数日内分时并持久化，
 * 再点击即可回到 4 指数列表并清除持久化。
 */
export function SidebarIndexIntraday({
  indexes,
  realtimeEnabled,
  isTrading,
  hasMinuteCap,
}: MarketSlotProps) {
  const { pathname, search } = useLocation()
  const [selectedSymbol, setSelectedSymbol] = useState<string | null>(readSavedSymbol)
  const touchedRef = useRef(false)
  const routeSelected = pathname === '/indices'
    ? new URLSearchParams(search).get('symbol') || indexes[0]?.symbol
    : null

  useEffect(() => {
    let cancelled = false
    void hydrateUiPrefs().then(() => {
      if (cancelled || touchedRef.current) return
      const hydrated = readSavedSymbol()
      if (hydrated) setSelectedSymbol(prev => prev ?? hydrated)
    })
    return () => { cancelled = true }
  }, [])

  const selectSymbol = (symbol: string | null) => {
    touchedRef.current = true
    setSelectedSymbol(symbol)
    setUiPref(SIDEBAR_INDEX_STORAGE_KEY, symbol)
  }

  const { data: prefs } = usePreferences()
  const equalWeightEnabled = prefs?.index_intraday_equal_weight_enabled ?? true

  const activeItem = selectedSymbol && hasMinuteCap
    ? indexes.find(item => item.symbol === selectedSymbol) ?? null
    : null

  const minuteQuery = useQuery({
    queryKey: QK.indexMinute(activeItem?.symbol ?? '', '', equalWeightEnabled),
    queryFn: () => api.indexMinute(
      activeItem!.symbol,
      undefined,
      equalWeightEnabled ? { equalWeight: true } : undefined,
    ),
    enabled: !!activeItem && hasMinuteCap,
    staleTime: 10_000,
    refetchInterval: isTrading && realtimeEnabled ? 30_000 : false,
    placeholderData: prev => (prev && prev.symbol === activeItem?.symbol ? prev : undefined),
  })

  if (!activeItem) {
    return (
      <div className="tsp-sidebar-indices" aria-label="四大指数" role="group">
        {indexes.map(item => {
          const q = item.quote
          const value = q?.last_price ?? q?.close
          const pct = q?.change_pct

          if (!hasMinuteCap) {
            return (
              <Link
                key={item.symbol}
                to={`/indices?symbol=${encodeURIComponent(item.symbol)}`}
                aria-current={routeSelected === item.symbol ? 'page' : undefined}
                className="tsp-sidebar-index"
                title={`${item.name} ${item.symbol}`}
              >
                <span className="truncate text-secondary">{item.name}</span>
                <span className="truncate text-right font-mono text-[10px] tabular-nums text-foreground">
                  {fmtIndexValue(value)}
                </span>
                <span className={cn('truncate text-right font-mono text-[10px] tabular-nums', indexPctClass(pct))}>
                  {fmtIndexPct(pct)}
                </span>
              </Link>
            )
          }

          return (
            <button
              key={item.symbol}
              type="button"
              onClick={() => selectSymbol(item.symbol)}
              className="tsp-sidebar-index w-full text-left cursor-pointer"
              title={`点击查看 ${item.name} 日内分时`}
            >
              <span className="truncate text-secondary">{item.name}</span>
              <span className="truncate text-right font-mono text-[10px] tabular-nums text-foreground">
                {fmtIndexValue(value)}
              </span>
              <span className={cn('truncate text-right font-mono text-[10px] tabular-nums', indexPctClass(pct))}>
                {fmtIndexPct(pct)}
              </span>
            </button>
          )
        })}
      </div>
    )
  }

  const q = activeItem.quote
  const value = q?.last_price ?? q?.close
  const pct = q?.change_pct
  // IndexQuote.change_pct 为百分比口径（如 1.25 表示 +1.25%），传给 MiniIntraday 需显式转为小数比率
  const pctRatio = pct != null && Number.isFinite(Number(pct)) ? Number(pct) / 100 : null
  const minuteRows = minuteQuery.data?.symbol === activeItem.symbol
    ? minuteQuery.data.rows
    : EMPTY_MINUTE_ROWS
  const equalWeightRows = equalWeightEnabled && minuteQuery.data?.symbol === activeItem.symbol
    ? (minuteQuery.data.equal_weight_rows ?? EMPTY_EW_ROWS)
    : EMPTY_EW_ROWS
  const hasYellowLine = minuteRows.length > 0 && equalWeightRows.length >= 2
  const effectivePrevClose = q?.prev_close ?? minuteQuery.data?.prev_close
  const lastYellowPct = hasYellowLine
    ? equalWeightRows[equalWeightRows.length - 1].pct * 100
    : null
  const lastMinuteTime = minuteRows.length > 0
    ? formatMinuteTime(minuteRows[minuteRows.length - 1].datetime)
    : ''
  const closeIntraday = () => selectSymbol(null)

  return (
    <div
      className="mt-1.5 border-t border-[var(--sidebar-line)] pt-1.5"
      aria-label={`${activeItem.name}日内分时`}
    >
      <div className="flex items-center gap-1">
        <button
          type="button"
          onClick={closeIntraday}
          aria-label={`返回四大指数列表（当前 ${activeItem.name}）`}
          title="点击返回四大指数列表"
          className="flex min-w-0 flex-1 items-center gap-1 rounded px-1 py-0.5 text-left transition-colors hover:bg-[var(--sidebar-hover)] cursor-pointer"
        >
          <ArrowLeft className="h-3 w-3 shrink-0 tsp-sidebar-note" aria-hidden="true" />
          <span className="truncate text-[11px] font-medium text-foreground">{activeItem.name}</span>
          <span className="ml-auto shrink-0 font-mono text-[10px] tabular-nums text-foreground">
            {fmtIndexValue(value)}
          </span>
          <span className={cn('shrink-0 font-mono text-[10px] tabular-nums', indexPctClass(pct))}>
            {fmtIndexPct(pct)}
          </span>
        </button>
        <Link
          to={`/indices?symbol=${encodeURIComponent(activeItem.symbol)}`}
          aria-label={`在指数页查看${activeItem.name}详情`}
          title="在指数页查看完整走势"
          className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded tsp-sidebar-note transition-colors hover:bg-[var(--sidebar-hover)] hover:text-foreground"
        >
          <ExternalLink className="h-3 w-3" aria-hidden="true" />
        </Link>
      </div>

      {minuteQuery.isError && minuteRows.length === 0 ? (
        <div className="mt-1 rounded border border-[var(--sidebar-line)] bg-[var(--sidebar-panel)] px-1.5 py-1">
          <div className="flex h-[74px] flex-col items-center justify-center gap-1.5 text-[10px]">
            <span className="text-danger">分时读取失败</span>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => void minuteQuery.refetch()}
                className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-accent hover:bg-accent/10 cursor-pointer"
              >
                <RefreshCw className="h-2.5 w-2.5" aria-hidden="true" />
                重试
              </button>
              <button
                type="button"
                onClick={closeIntraday}
                className="rounded px-1.5 py-0.5 tsp-sidebar-note hover:bg-[var(--sidebar-hover)] hover:text-foreground cursor-pointer"
              >
                返回列表
              </button>
            </div>
          </div>
        </div>
      ) : (
        <button
          type="button"
          onClick={closeIntraday}
          aria-label={`收起${activeItem.name}分时，返回指数列表`}
          title="点击分时图返回四大指数列表"
          className="mt-1 block w-full rounded border border-[var(--sidebar-line)] bg-[var(--sidebar-panel)] px-1.5 py-1 text-left transition-colors hover:border-accent/40 cursor-pointer"
        >
          {minuteQuery.isLoading && minuteRows.length === 0 ? (
            <div className="flex h-[74px] items-center justify-center gap-1.5 text-[11px] tsp-sidebar-note">
              <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
              <span>加载分时…</span>
            </div>
          ) : minuteRows.length === 0 ? (
            <div className="flex h-[74px] items-center justify-center text-[11px] tsp-sidebar-note">
              暂无日内分时
            </div>
          ) : (
            <div className="flex justify-center">
              <MiniIntraday
                rows={minuteRows}
                prevClose={effectivePrevClose}
                changePct={pctRatio}
                width={196}
                height={74}
                yMode="adaptive"
                timeline="full_day"
                volume
                showAvgLine={false}
                comparisonRows={hasYellowLine ? equalWeightRows : undefined}
              />
            </div>
          )}
          {hasYellowLine && (
            <div className="mt-1 flex items-center justify-between gap-2 text-[9px] leading-none">
              <span className="inline-flex items-center gap-1 text-foreground">
                <span className="inline-block h-0.5 w-2.5 rounded-full bg-foreground" aria-hidden="true" />
                <span>指数</span>
                <span className={cn('font-mono tabular-nums', indexPctClass(pct))}>{fmtIndexPct(pct)}</span>
              </span>
              <span className="inline-flex items-center gap-1 text-secondary">
                <span className="inline-block h-0.5 w-2.5 rounded-full bg-[#E0B84A]" aria-hidden="true" />
                <span>等权</span>
                <span className={cn('font-mono tabular-nums', indexPctClass(lastYellowPct))}>
                  {fmtIndexPct(lastYellowPct)}
                </span>
              </span>
            </div>
          )}
          <div className="mt-0.5 flex items-center justify-between text-[9px] tsp-sidebar-note">
            <span className="font-mono">
              {[minuteQuery.data?.date?.slice(5), lastMinuteTime].filter(Boolean).join(' ')}
            </span>
            <span>再次点击返回列表</span>
          </div>
        </button>
      )}
    </div>
  )
}
