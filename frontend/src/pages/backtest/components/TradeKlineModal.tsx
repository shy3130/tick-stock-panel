import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { AnimatePresence, motion } from 'framer-motion'
import { Clock, X } from 'lucide-react'
import { StockPanel } from '@/components/StockPanel'
import { NavPager, NavWrapToast } from '@/components/NavPager'
import type { ChartMarker, ChartPriceLine, ChartRange } from '@/lib/chart-types'
import type { BacktestPriceBasis, StrategyBacktestTrade } from '@/lib/api'
import { klineDailyQueryOptions } from '@/lib/kline'
import { useListNav } from '@/lib/useListNav'
import { tradeNavKey, type TradeNavItem } from '../tradeNav'
import { fmtPct, fmtPrice, priceColorClass, pricePrecision } from '@/lib/format'
import { useDialogBackdrop } from '@/lib/useDialogBackdrop'

/** 单笔回放来自哪个入口: 决定切交易时同步翻哪张表的页 */
export type TradeNavSource = 'daily' | 'trades'

interface Props {
  trade: StrategyBacktestTrade | null
  config?: { matching?: string; entry_fill?: string; exit_fill?: string; minute_fill?: boolean }
  minuteStrategy?: boolean
  assetType?: 'stock' | 'etf'
  priceBasis?: BacktestPriceBasis
  isSnapshotRun?: boolean
  /** 交易回放链 (与当前表格同序): 提供后支持左右键/顶栏按钮切交易 */
  navItems?: TradeNavItem[]
  /** 当前交易在链中的 key (取自链中对应项的 key) */
  currentKey?: string | null
  /** 切交易回调: 收到目标项, 由调用方更新选中并同步分页 */
  onNavigate?: (item: TradeNavItem) => void
  onClose: () => void
}

function addDays(date: string, days: number): string {
  const d = new Date(`${date}T00:00:00Z`)
  d.setUTCDate(d.getUTCDate() + days)
  return d.toISOString().slice(0, 10)
}

function fmtMoney(v: number | null | undefined): string {
  if (v == null || Number.isNaN(Number(v))) return '—'
  const n = Number(v)
  const abs = Math.abs(n)
  if (abs >= 100_000_000) return `${(n / 100_000_000).toFixed(2)}亿`
  if (abs >= 10_000) return `${(n / 10_000).toFixed(2)}万`
  return n.toFixed(0)
}

function fmtSignedMoney(v: number | null | undefined): string {
  if (v == null || Number.isNaN(Number(v))) return '—'
  const prefix = Number(v) > 0 ? '+' : ''
  return `${prefix}${fmtMoney(v)}`
}

// 成交时间优先。只在撮合口径能确定时补开收盘，不用信号时刻或首次穿价代替成交时刻。
function fillMinute(recorded: string | undefined, mode: string | undefined, refined: boolean) {
  const minute = recorded?.slice(0, 5)
  if (minute && minute !== '00:00') return /^(?:[01]\d|2[0-3]):[0-5]\d$/.test(minute) ? minute : undefined
  if (mode === 'close_t') return '15:00'
  if (mode === 'open_t' || (mode === 'open_t+1' && !refined)) return '09:30'
}

function fillCaption(day: string, minute: string | undefined, side: string) {
  if (!minute) return `${day} ${side} · 时间未记录`
  const session = minute === '09:25' ? '竞价' : minute === '09:30' ? '开盘' : minute === '15:00' ? '收盘' : ''
  return `${day} ${minute} ${session}${side}`
}

export function TradeKlineModal({ trade, config, minuteStrategy, assetType, priceBasis, isSnapshotRun, navItems, currentKey, onNavigate, onClose }: Props) {
  const [showIntraday, setShowIntraday] = useState(false)
  const [selection, setSelection] = useState<{ key: string; date: string } | null>(null)
  const [resolvedAsset, setResolvedAsset] = useState<{ symbol: string; type: string } | null>(null)
  const backdrop = useDialogBackdrop(onClose)
  const entryDay = String(trade?.entry_date ?? '').slice(0, 10)
  const exitDay = String(trade?.exit_date ?? '').slice(0, 10)
  const refined = !!config?.minute_fill && !minuteStrategy
  const entryMinute = fillMinute(trade?.entry_fill_time ?? trade?.entry_date.slice(11),
    minuteStrategy ? undefined : config?.entry_fill ?? config?.matching, refined)
  const scheduledExit = !trade?.blocked_exit_days && (trade?.exit_reason === 'signal' || trade?.exit_reason === 'max_hold')
  const exitMinute = fillMinute(trade?.exit_fill_time ?? trade?.exit_date.slice(11),
    scheduledExit ? config?.exit_fill ?? config?.matching : undefined, refined)
  const replayKey = JSON.stringify([currentKey, trade?.symbol, trade?.entry_date, trade?.exit_date])
  const selectedDate = selection?.key === replayKey ? selection.date : entryDay
  const precision = pricePrecision(assetType ?? (resolvedAsset?.symbol === trade?.symbol ? resolvedAsset?.type : undefined))
  const selectDate = useCallback((date: string) => {
    setSelection({ key: replayKey, date })
    setShowIntraday(true)
  }, [replayKey])
  const toggleIntraday = () => setShowIntraday(value => !value)
  const tradeSymbol = trade?.symbol
  const handleAssetType = useCallback((type: 'stock' | 'etf' | 'index') => {
    if (tradeSymbol) setResolvedAsset(previous => previous?.symbol === tradeSymbol && previous.type === type
      ? previous : { symbol: tradeSymbol, type })
  }, [tradeSymbol])

  useEffect(() => { setSelection(null) }, [replayKey])

  // onClose 只有 ESC 用; onNavigate 由 useListNav 内部承接 (支持内联 lambda)
  const onCloseRef = useRef(onClose)
  onCloseRef.current = onClose

  const nav = useListNav<TradeNavItem>({
    items: navItems ?? [],
    keyOf: tradeNavKey,
    currentKey: currentKey ?? null,
    onNavigate: item => onNavigate?.(item),
    // 「笔」而非「只」: 链的粒度是交易, 同一标的可以出现多笔
    wrapHints: { head: '已到首笔', tail: '已到末笔' },
  })

  // ESC 关闭 (左右键切交易由 useListNav 接管)
  useEffect(() => {
    if (!trade) return
    const handler = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onCloseRef.current()
    }
    document.addEventListener('keydown', handler)
    return () => document.removeEventListener('keydown', handler)
  }, [trade])

  // 弹窗内切交易时保留当前视图 (分时下切交易不应跳回日K); 仅首次打开时重置为日K。
  const prevTradeRef = useRef<StrategyBacktestTrade | null>(null)
  useEffect(() => {
    if (prevTradeRef.current == null && trade != null) setShowIntraday(false)
    prevTradeRef.current = trade
  }, [trade])

  const dateRange = useMemo(() => {
    if (!trade) return null
    return {
      start: addDays(String(trade.entry_date).slice(0, 10), -45),
      end: addDays(String(trade.exit_date).slice(0, 10), 20),
    }
  }, [trade])

  const hasRawFills = priceBasis === 'hfq' || priceBasis === 'dynamic' || !!trade?.exit_fills?.length
  const replayBars = useQuery({
    ...klineDailyQueryOptions(tradeSymbol ?? '', dateRange ?? { start: '', end: '' }),
    enabled: hasRawFills && !!tradeSymbol && !!dateRange,
  }).data?.rows

  const ranges = useMemo<ChartRange[]>(() => {
    if (!trade) return []
    return [{
      start: String(trade.entry_date).slice(0, 10),
      end: String(trade.exit_date).slice(0, 10),
      label: '持仓区间',
      color: 'rgba(59,130,246,0.07)',
    }]
  }, [trade])

  const { markers, priceLines } = useMemo(() => {
    const markers: ChartMarker[] = []
    const priceLines: ChartPriceLine[] = []
    if (!trade) return { markers, priceLines }
    const chartPrice = (day: string, fill: number) => {
      if (!hasRawFills) return Number(fill)
      // 原始成交价投影到回放图的前复权坐标。
      const bar = replayBars?.find(row => row.date === day)
      return bar && bar.raw_close && bar.raw_close > 0 ? fill * bar.close / bar.raw_close : undefined
    }
    const entry = chartPrice(entryDay, trade.entry_price)
    const exit = chartPrice(exitDay, trade.exit_price)
    const annotate = (kind: 'buy' | 'sell', date: string, minute: string | undefined, price: number, value: number | undefined) => {
      const side = kind === 'buy' ? '买' : '卖'
      const priceText = fmtPrice(price, precision)
      const projected = value != null && fmtPrice(value, precision) !== priceText
      const caption = projected ? `${fmtPrice(value, precision)} · 原价 ${priceText}` : priceText
      markers.push({ date, kind, label: `${side} ${caption}`, trade: { chartPrice: value } })
      if (!minute || value == null) return []
      // 分时图将 09:25 的正式竞价画在 09:30 开盘点，文字保留实际撮合时间。
      return [{ date, minute: minute === '09:25' ? '09:30' : minute, kind, text: `${side} ${minute} ${caption}` }]
    }
    const buys = annotate('buy', entryDay, entryMinute, trade.entry_price, entry)
    const sells = annotate('sell', exitDay, exitMinute, trade.exit_price, exit)
    if (trade.exit_fills && trade.exit_fills.length > 1) {
      sells.length = 0
      for (const fill of trade.exit_fills) {
        const value = chartPrice(fill.date, fill.price)
        if (value == null) continue
        const point = { date: fill.date, minute: fill.time === '09:25' ? '09:30' : fill.time, kind: 'sell' as const,
          text: `卖 ${fill.time} ${fmtPrice(fill.price, precision)} × ${fill.shares}` }
        if (value === exit) {
          sells.push(point)
        } else {
          const line = priceLines.find(line => line.start === fill.date && line.value === value)
          if (line) line.fills?.push(point)
          else priceLines.push({ value, label: '分笔卖出', color: '#2D9B65', start: fill.date, end: fill.date, fills: [point] })
        }
      }
    }
    const bounds = { start: entryDay, end: exitDay }
    if (entry !== undefined && entry === exit) {
      priceLines.push({ value: entry, label: `买卖价 ${fmtPrice(entry, precision)}`, color: '#3B82F6', ...bounds, fills: [...buys, ...sells] })
      return { markers, priceLines }
    }
    if (entry !== undefined) priceLines.push({
      value: entry, label: `买入价 ${fmtPrice(entry, precision)}`, color: '#C74040', ...bounds, fills: buys,
    })
    if (exit !== undefined) priceLines.push({
      value: exit, label: `卖出价 ${fmtPrice(exit, precision)}`, color: '#2D9B65', ...bounds, fills: sells,
    })
    return { markers, priceLines }
  }, [trade, hasRawFills, entryDay, exitDay, entryMinute, exitMinute, precision, replayBars])

  return (
    <AnimatePresence>
      {trade && dateRange && (
        <div className="fixed inset-0 z-[70] flex items-center justify-center">
          <motion.div
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.15 }}
            className="absolute inset-0 bg-black/60 backdrop-blur-sm"
            {...backdrop}
          />
          <motion.div
            role="dialog"
            aria-modal="true"
            aria-label={`${trade.symbol} ${trade.name || ''} 交易回放`}
            initial={{ opacity: 0, scale: 0.95, y: 12 }}
            animate={{ opacity: 1, scale: 1, y: 0 }}
            exit={{ opacity: 0, scale: 0.97, y: 8 }}
            transition={{ duration: 0.2, ease: [0.16, 1, 0.3, 1] }}
            className="relative flex max-h-[94dvh] w-[96vw] max-w-[1600px] flex-col overflow-hidden rounded-card border border-border bg-base shadow-2xl"
          >
            <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-3 border-b border-border px-4 py-3 sm:px-5">
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                  <span className="font-mono text-sm font-semibold text-foreground">{trade.symbol}</span>
                  <span className="truncate text-sm text-foreground">{trade.name || '交易回放'}</span>
                  <span className="rounded border border-accent/30 bg-accent/10 px-1.5 py-0.5 text-[10px] text-accent">交易回放</span>

                  {isSnapshotRun && <span className="text-xs text-secondary">图表使用当前工作区行情</span>}

                  {/* 切交易: 上一笔 / n·N / 下一笔 */}
                  <NavPager nav={nav} prevLabel="上一笔" nextLabel="下一笔" />
                </div>
                <div className="mt-1.5 flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-muted">
                  <button type="button" aria-label="查看买入日" title="查看买入日分时"
                    aria-pressed={showIntraday && selectedDate === entryDay}
                    onClick={() => selectDate(entryDay)}
                    className="rounded px-1 py-0.5 text-bull transition-colors hover:bg-bull/10 aria-pressed:bg-bull/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60">
                    {fillCaption(entryDay, entryMinute, '买入')}
                  </button>
                  <span aria-hidden="true">→</span>
                  <button type="button" aria-label="查看卖出日" title="查看卖出日分时"
                    aria-pressed={showIntraday && selectedDate === exitDay}
                    onClick={() => selectDate(exitDay)}
                    className="rounded px-1 py-0.5 text-bear transition-colors hover:bg-bear/10 aria-pressed:bg-bear/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60">
                    {fillCaption(exitDay, exitMinute, (trade.exit_fills?.length ?? 0) > 1 ? '全部卖完' : '卖出')}
                  </button>
                  <span>· 持仓 {trade.duration ?? '—'} 天</span>
                </div>
              </div>
              <div className="flex flex-wrap items-center gap-x-4 gap-y-2 text-xs">
                <div className="text-right">
                  <div className="text-muted">买 / 卖</div>
                  <div className="num text-foreground">{fmtPrice(trade.entry_price, precision)} / {fmtPrice(trade.exit_price, precision)}</div>
                </div>
                <div className="text-right">
                  <div className="text-muted">盈亏</div>
                  <div className={`num font-semibold ${priceColorClass(trade.pnl_amount ?? trade.pnl_pct)}`}>
                    {fmtSignedMoney(trade.pnl_amount)} / {fmtPct(trade.pnl_pct)}
                  </div>
                </div>
                <button
                  type="button"
                  aria-pressed={showIntraday}
                  onClick={toggleIntraday}
                  className={`inline-flex items-center gap-1 rounded px-2 py-1 text-xs transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 ${
                    showIntraday
                      ? 'border border-accent/30 bg-accent/15 text-accent'
                      : 'border border-border bg-elevated text-secondary hover:border-accent/30'
                  }`}
                >
                  <Clock className="h-3 w-3" />
                  分时
                </button>
                <button
                  type="button"
                  aria-label="关闭交易回放"
                  onClick={onClose}
                  className="rounded-btn p-1 text-secondary transition-colors hover:bg-elevated hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>
            </div>

            {trade.exit_fills && trade.exit_fills.length > 1 && (
              <div role="group" aria-label="分笔卖出" className="flex shrink-0 items-center gap-2 overflow-x-auto whitespace-nowrap border-b border-border px-4 py-2 text-xs sm:px-5">
                <span className="text-secondary">分 {trade.exit_fills.length} 笔卖出</span>
                {trade.exit_fills.map((fill, index) => (
                  <button type="button" key={`${fill.date}-${fill.time}-${index}`}
                    title={`查看 ${fill.date} 分时`}
                    onClick={() => selectDate(fill.date)}
                    className="num inline-flex items-center gap-2 rounded px-2 py-1 text-secondary hover:bg-elevated focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60">
                    <span>{fill.date !== exitDay && `${fill.date.slice(5)} `}{fill.time}</span>
                    <span className="text-bear">{fmtPrice(fill.price, precision)} × {fill.shares} 股</span>
                  </button>
                ))}
              </div>
            )}

            <div className="min-h-0 flex-1 overflow-auto p-3 sm:p-4">
              <StockPanel
                symbol={trade.symbol}
                renderer="lightweight"
                height={520}
                visibleBars="all"
                dateRange={dateRange}
                markers={markers}
                ranges={ranges}
                priceLines={priceLines}
                defaultMarkerStyle="candle"
                showIntraday={showIntraday}
                selectedDate={selectedDate}
                onSelectDate={selectDate}
                onToggleSideIntraday={toggleIntraday}
                onIntradayClose={() => setShowIntraday(false)}
                onAssetType={assetType ? undefined : handleAssetType}
              />
            </div>

            {/* 首↔尾循环弱提示 */}
            <NavWrapToast message={nav.wrapMsg} />
          </motion.div>
        </div>
      )}
    </AnimatePresence>
  )
}
