/**
 * 策略结果表格。
 *
 * 表格骨架（表头排序/sticky/遍历）由共享的 StockDataTable 承担；本组件只负责
 * 策略页特有的单元格内容：symbol 列（含加自选按钮 + 失效行灰显）、strategies、
 * score、signals、candle、ext 列。其余纯数据列（价格/指标/财务…）交给共享原语。
 */
import { useState, type CSSProperties, type ReactNode } from 'react'
import { Check, Plus, Eye, EyeOff, RefreshCw, ListCollapse, ListTree } from 'lucide-react'
import type { KlineRow, MinuteKlineRow } from '@/lib/api'
import { fmtPrice, formatExtNumber } from '@/lib/format'
import type { ColumnConfig } from '@/lib/screener-columns'
import { getSignals, signalCls } from '@/lib/stock-table'
import { boardTag, renderBuiltinDataCell, renderComputedCell } from '@/components/stock-table/primitives'
import { resolveCandleConfig, resolveIntradayConfig, resolveChartLink } from '@/lib/list-columns'
import { resolveDisplayValue, displayToneClass } from '@/lib/column-display'
import { MiniCandlestick } from '@/components/stock-table/MiniCandlestick'
import { useTheme } from '@/lib/theme'
import { MiniIntraday, type MiniIntradayYMode, type MiniIntradayAuctionSeries } from '@/components/stock-table/MiniIntraday'
import { boardLimitRate } from '@/lib/price-limit'
import { EMPTY_ROWS } from '@/lib/series-identity'
import { StockDataTable, type SortState } from '@/components/stock-table/StockDataTable'
import { WatchlistAddMenu } from '@/components/WatchlistAddMenu'
import {
  DimensionMembersDialog,
  dimensionKindForSourceField,
  type DimensionMembersTarget,
} from '@/components/DimensionMembersDialog'
import { toNavItems, type NavItem } from '@/lib/listNav'
import { cn } from '@/lib/cn'
import { ExtSparkChart } from '@/components/screener/ExtSparkChart'
import { MinuteLimitLine } from './MinuteLimitLine'

interface ScreenerTableProps {
  rows: any[]
  columns: ColumnConfig[]
  strategyIdToName: Record<string, string>
  symbolStrategyMap: Map<string, string[]>
  activeStrategy: string | null
  watchlistSet: Set<string>
  onPreview: (symbol: string, name?: string, navList?: NavItem[]) => void
  onAddToWatchlist: (symbol: string, groupId: string | null) => void
  onRemoveFromWatchlist: (symbol: string) => void
  watchlistPending: boolean
  /** symbol → 日k 数据，仅当启用日k列时传入 */
  klineData?: Record<string, KlineRow[]>
  historicalCandleDate?: string
  /** 日k蜡烛图是否显示（表头眼睛开关） */
  dailyKChartVisible?: boolean
  onToggleDailyKChart?: () => void
  /** symbol → 分时数据，仅当启用分时列时传入 */
  minuteData?: Record<string, MinuteKlineRow[]>
  minuteEmptyLabel?: (symbol: string) => string
  /** 分时图是否显示（表头眼睛开关） */
  intradayChartVisible?: boolean
  onToggleIntradayChart?: () => void
  /** 分时是否正在自动轮询 (true 时隐藏手动刷新按钮, 避免重复请求) */
  intradayAutoRefresh?: boolean
  /** 手动刷新分时数据 */
  onRefreshIntraday?: () => void
  /** 分时数据正在刷新中 (按钮 loading 态) */
  intradayRefreshing?: boolean
  /** 分时纵轴模式: adaptive=实际价格区间, limit=按涨跌停带 */
  intradayYMode?: MiniIntradayYMode
  /** 表头切换分时纵轴模式 */
  onToggleIntradayYMode?: () => void
  /** 当前列表资产类型 (ETF 无统一涨跌停规则, limit 模式退化为自适应) */
  assetType?: 'stock' | 'etf'
  /** 策略列标签全表展开状态 (false=默认收起: 每行仅显示首个策略+计数) */
  strategyTagsExpanded?: boolean
  /** 表头策略列图标: 切换全表展开/收起 */
  onToggleStrategyTags?: () => void
  /** 表头排序（受控，由 Screener.tsx 传入） */
  sort?: SortState | null
  onSortToggle?: (colId: string) => void
  /** 正在 K 线弹窗预览中的 symbol → 高亮该行 */
  activeSymbol?: string | null
  /** 日内多盘扩展列迷你图序列: "configId.field" → symbol → [HH:MM:SS, value][] */
  extSeriesData?: Record<string, Record<string, [string, number][]>>
  /** 分时列集合竞价叠加数据: symbol → 竞价价格/匹配量/未匹配量点列 */
  auctionData?: Record<string, MiniIntradayAuctionSeries>
}

/** 渲染标签数组（含 maxTags 折叠/展开、横竖排列）。策略列与 ext 列共用。
 *  maxTagsOverride: 调用方直接指定折叠上限 (策略列用: 全局展开=0 不折叠, 收起=1 只显首个)。 */
function renderTagList(
  tags: string[],
  col: ColumnConfig,
  expanded: boolean,
  onToggle: () => void,
  tagClassName: string,
  onTagClick?: (tag: string) => void,
  maxTagsOverride?: number,
): ReactNode {
  if (tags.length === 0) return <span className="text-muted">—</span>

  const cfg = col.extDisplay
  const maxTags = maxTagsOverride ?? cfg?.maxTags ?? 0
  const showAll = maxTags <= 0 || expanded || tags.length <= maxTags
  const sliced = showAll ? tags : tags.slice(0, maxTags)
  const hiddenIndices = maxTags > 0 ? cfg?.hiddenIndices : undefined
  const visibleTags = hiddenIndices?.length
    ? sliced.filter((_, i) => !hiddenIndices.includes(i))
    : sliced
  const hiddenCount = tags.length - visibleTags.length
  // 排列方向始终跟随列设置: 竖向时收起/展开都竖排, 展开不再强制横向
  const isVertical = cfg?.tagLayout === 'vertical'

  return (
    <div className={isVertical ? 'flex flex-col items-start gap-0.5' : 'flex flex-wrap gap-0.5'}>
      {visibleTags.map((tag, i) => onTagClick ? (
        <button
          key={i}
          type="button"
          onClick={event => { event.stopPropagation(); onTagClick(tag) }}
          className={`${tagClassName} hover:brightness-95`}
        >
          {tag}
        </button>
      ) : (
        <span key={i} className={tagClassName}>{tag}</span>
      ))}
      {!showAll && hiddenCount > 0 && (
        <button
          onClick={onToggle}
          className="inline-block px-1.5 py-px rounded text-[10px] font-medium leading-tight text-accent bg-accent/10 hover:bg-accent/20 transition-colors"
        >
          +{hiddenCount}
        </button>
      )}
      {showAll && maxTags > 0 && tags.length > maxTags && (
        <button
          onClick={onToggle}
          className="inline-block px-1.5 py-px rounded text-[10px] font-medium leading-tight text-muted hover:text-foreground transition-colors"
        >
          收起
        </button>
      )}
    </div>
  )
}

const EXT_TAG_CLS = 'inline-block px-1.5 py-px rounded text-[10px] font-medium leading-tight text-yellow-500 bg-yellow-500/10'
const STRATEGY_TAG_CLS = 'inline-block px-1.5 py-px rounded text-[10px] font-medium leading-tight bg-amber-500/10 text-amber-600 border border-amber-500/20'

function renderExtValue(
  val: any,
  col: ColumnConfig,
  expanded: boolean,
  onToggle: () => void,
  onTagClick?: (tag: string) => void,
): ReactNode {
  if (val == null || Number.isNaN(val)) return <span className="text-muted">—</span>
  if (typeof val === 'number') {
    // 列配置了显示规则 (表达式/着色): 按规则变换并着色, 优先于下方的数字格式
    const ruled = resolveDisplayValue(val, col)
    if (ruled) return <span className={`tabular-nums ${displayToneClass(ruled.tone)}`}>{ruled.text}</span>
    // 数字格式化: 千分位 + 单位换算 + 小数位(由列配置控制)
    const cfg = col.extDisplay
    const hasNumFmt = cfg?.thousandSeparator || (cfg?.unitConvert && cfg.unitConvert !== 'none')
    const displayVal = hasNumFmt
      ? formatExtNumber(val, { thousandSeparator: cfg?.thousandSeparator, unitConvert: cfg?.unitConvert, unitDecimals: cfg?.unitDecimals })
      : (Number.isInteger(val) ? fmtPrice(val, 0) : fmtPrice(val))
    return <span className="tabular-nums">{displayVal}</span>
  }
  if (typeof val === 'boolean') {
    return <span className={val ? 'text-bull' : 'text-muted'}>{val ? '是' : '否'}</span>
  }

  const cfg = col.extDisplay
  const str = String(val)
  if (cfg?.displayMode === 'text') return <span className="text-foreground">{str}</span>

  const separator = cfg?.separator?.trim() || null
  const tags = separator
    ? str.split(separator).map(s => s.trim()).filter(Boolean)
    : str.split(/[、,，;；\-]/).map(s => s.trim()).filter(Boolean)

  return renderTagList(tags, col, expanded, onToggle, EXT_TAG_CLS, onTagClick)
}

export function ScreenerTable({
  rows, columns, strategyIdToName, symbolStrategyMap, activeStrategy,
  watchlistSet, onPreview, onAddToWatchlist, onRemoveFromWatchlist, watchlistPending, klineData = {},
  dailyKChartVisible = true, onToggleDailyKChart, historicalCandleDate,
  minuteData = {}, minuteEmptyLabel, intradayChartVisible = true, onToggleIntradayChart,
  intradayAutoRefresh = false, onRefreshIntraday, intradayRefreshing = false,
  intradayYMode = 'adaptive', onToggleIntradayYMode, assetType = 'stock',
  strategyTagsExpanded = false, onToggleStrategyTags,
  sort, onSortToggle, activeSymbol, extSeriesData = {}, auctionData = {},
}: ScreenerTableProps) {
  const [expandedCells, setExpandedCells] = useState<Set<string>>(new Set())
  const [dimensionTarget, setDimensionTarget] = useState<DimensionMembersTarget | null>(null)

  // 日k / 分时联动配置（唯一副本存于分时列 intradayConfig.link, 隐藏列也可读）
  const chartLink = resolveChartLink(columns)
  // 日k列渲染尺寸（按眼睛开关取开启/收起尺寸; link 生效时展开高度/量带用联动值）
  const candleCol = columns.find(c => c.source.type === 'builtin' && c.source.key === 'candle' && c.visible)
  const candleResolved = resolveCandleConfig(candleCol?.candleConfig, chartLink)
  const candleSize = dailyKChartVisible
    ? { width: candleResolved.enabledWidth, height: candleResolved.enabledHeight }
    : { width: candleResolved.disabledWidth, height: candleResolved.disabledHeight }
  // 量带只在展开态传入: 收起态保持现状 (逐像素一致), candleSize 仍只含 width/height
  const candleVolume = dailyKChartVisible && candleResolved.volume
  const theme = useTheme()
  const eventTheme = dailyKChartVisible && candleResolved.eventColors ? theme : undefined

  // 分时列渲染尺寸（开启用配置宽高，收起用 40×40 占位，与自选页一致）
  const intradayCol = columns.find(c => c.source.type === 'builtin' && c.source.key === 'intraday' && c.visible)
  const intradayResolved = resolveIntradayConfig(intradayCol?.intradayConfig, chartLink)
  const intradaySize = intradayChartVisible
    ? { width: intradayResolved.width, height: intradayResolved.height }
    : { width: 40, height: 40 }

  const toggleExpand = (key: string) => {
    setExpandedCells(prev => {
      const next = new Set(prev)
      if (next.has(key)) next.delete(key)
      else next.add(key)
      return next
    })
  }

  // 策略列全表切换: 收起时清除该列的行级展开状态, 保证"收起"立即对全表生效
  const strategiesColId = columns.find(c => c.source.type === 'builtin' && c.source.key === 'strategies')?.id
  const handleToggleStrategyTags = () => {
    if (strategyTagsExpanded && strategiesColId) {
      const suffix = `::${strategiesColId}`
      setExpandedCells(prev => {
        const next = new Set([...prev].filter(k => !k.endsWith(suffix)))
        return next.size === prev.size ? prev : next
      })
    }
    onToggleStrategyTags?.()
  }

  const renderCell = (r: any, col: ColumnConfig): ReactNode => {
    // 合成列: 按模板拼接引用列的显示值
    if (col.source.type === 'computed') {
      return renderComputedCell(r, col, columns)
    }
    // ext 列
    if (col.source.type === 'ext') {
      const { configId, fieldName } = col.source
      const val = r[`${configId}__${fieldName}`]
      const cellKey = `${r.symbol}::${col.id}`
      const expanded = expandedCells.has(cellKey)
      const sourceField = `${configId}.${fieldName}`
      const dimensionKind = dimensionKindForSourceField(sourceField)
      // 日内多盘迷你图形态 (bar/line): 序列缺该标的时回退文字值
      const sparkKind = col.extDisplay?.snapshotRender
      const sparkPoints = sparkKind === 'bar' || sparkKind === 'line'
        ? extSeriesData[sourceField]?.[r.symbol]
        : undefined
      const tdClass = sparkPoints
        ? 'px-2 py-1'
        : val == null || Number.isNaN(val)
          ? 'px-3 py-2 text-center text-muted'
          : typeof val === 'number'
            ? 'px-3 py-2 text-right num tabular-nums'
            : 'px-3 py-2 text-center'
      const style: CSSProperties = {}
      if (col.extDisplay?.maxWidth) style.maxWidth = col.extDisplay.maxWidth
      return (
        <td key={col.id} className={tdClass} style={style}>
          {sparkPoints ? (
            <ExtSparkChart
              points={sparkPoints}
              kind={sparkKind as 'bar' | 'line'}
              barConfig={col.extDisplay}
              width={col.extDisplay?.chartWidth || 150}
              height={col.extDisplay?.chartHeight || 80}
            />
          ) : renderExtValue(
            val,
            col,
            expanded,
            () => toggleExpand(cellKey),
            dimensionKind ? value => setDimensionTarget({ kind: dimensionKind, value, sourceField }) : undefined,
          )}
        </td>
      )
    }

    const isExpired = !!r._expired
    const key = col.source.key

    // 策略页特有 / 需上下文的列
    switch (key) {
      case 'symbol': {
        const board = boardTag(r.symbol)
        const inWatchlist = watchlistSet.has(r.symbol)
        // 合并结果的同一股票可能来自多个策略，阶段仅属于当前单策略的有效命中。
        const stage = activeStrategy && !isExpired && typeof r.strategy_stage === 'string'
          ? r.strategy_stage.trim() : ''
        return (
          <td key={col.id} className="px-4 py-2">
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => onPreview(r.symbol, r.name ?? '', toNavItems(rows))}
                className={`flex items-center gap-2 text-left ${isExpired ? 'cursor-default' : ''}`}
              >
                {board ? (
                  <span className={`shrink-0 inline-flex items-center justify-center w-[18px] h-[18px] rounded text-[9px] font-bold leading-none border ${board.color}`}>
                    {board.label}
                  </span>
                ) : (
                  <span className="shrink-0 w-[18px]" />
                )}
                <span className="font-mono text-secondary group-hover:text-accent transition-colors duration-150 leading-snug">
                  {r.symbol}
                </span>
                {r.name && (
                  <span className="text-[11px] text-muted truncate group-hover:text-secondary transition-colors duration-150 leading-snug">
                    {r.name}
                  </span>
                )}
              </button>
              {stage && (
                <span className="shrink-0 rounded border border-accent/20 bg-accent/10 px-1.5 py-px text-[11px] font-medium leading-tight text-accent">
                  {stage}
                </span>
              )}
              {isExpired ? (
                <span className="shrink-0 inline-flex items-center px-1.5 py-px rounded text-[9px] font-medium leading-tight bg-red-500/10 text-red-400/60 border border-red-500/15">
                  失效
                </span>
              ) : (
                inWatchlist ? (
                  <button
                    type="button"
                    onClick={() => onRemoveFromWatchlist(r.symbol)}
                    disabled={watchlistPending}
                    className="shrink-0 inline-flex h-5 w-5 cursor-pointer items-center justify-center rounded-full border border-accent/40 bg-accent/10 text-accent transition-colors disabled:opacity-50"
                    title="移出自选"
                    aria-label={`将 ${r.symbol} 移出自选`}
                  >
                    <Check className="h-3 w-3" />
                  </button>
                ) : (
                  <WatchlistAddMenu
                    onSelect={groupId => onAddToWatchlist(r.symbol, groupId)}
                    disabled={watchlistPending}
                    triggerClassName="shrink-0 inline-flex h-5 w-5 cursor-pointer items-center justify-center rounded-full border border-border text-muted transition-colors hover:border-accent/40 hover:text-accent disabled:opacity-50"
                    ariaLabel={`将 ${r.symbol} 加入自选`}
                  >
                    <Plus className="h-3 w-3" />
                  </WatchlistAddMenu>
                )
              )}
            </div>
            {r.valid_until && r.limit_price != null && <MinuteLimitLine row={r} />}
          </td>
        )
      }
      case 'strategies': {
        const strats = symbolStrategyMap.get(r.symbol) ?? (activeStrategy ? [activeStrategy] : [])
        const tags = strats.map(sid => strategyIdToName[sid] ?? sid)
        const cellKey = `${r.symbol}::${col.id}`
        const expanded = expandedCells.has(cellKey)
        // 收起时每行显示前N个 + "+N" 计数 (跟随列设置"显示前N个", 未配置默认 3),
        // 点击计数/收起按钮可单独展开/收起本行; 全局展开: maxTags=0 全部显示不折叠
        const cfgMaxTags = col.extDisplay?.maxTags ?? 0
        const maxTags = strategyTagsExpanded ? 0 : (cfgMaxTags > 0 ? cfgMaxTags : 3)
        return (
          <td key={col.id} className="px-3 py-2">
            {renderTagList(tags, col, expanded, () => toggleExpand(cellKey), STRATEGY_TAG_CLS, undefined, maxTags)}
          </td>
        )
      }
      case 'score': {
        const numCls = 'px-3 py-2 text-right num tabular-nums'
        return (
          <td key={col.id} className={numCls}>
            {r.score != null ? (
              <span className={r.score >= 70 ? 'text-accent font-medium' : r.score >= 50 ? 'text-amber-400' : 'text-secondary'}>
                {Number(r.score).toFixed(1)}
              </span>
            ) : (
              <span className="text-muted">—</span>
            )}
          </td>
        )
      }
      case 'signals': {
        const signals = getSignals(r)
        return (
          <td key={col.id} className="px-3 py-2">
            {signals.length > 0 ? (
              <div className="flex flex-wrap gap-0.5">
                {signals.slice(0, 3).map((s) => (
                  <span key={s.label} className={`inline-block px-1.5 py-px rounded text-[10px] font-medium leading-tight ${signalCls(s.type)}`}>
                    {s.label}
                  </span>
                ))}
                {signals.length > 3 && (
                  <span className="text-[10px] text-muted">+{signals.length - 3}</span>
                )}
              </div>
            ) : (
              <span className="text-muted text-xs">—</span>
            )}
          </td>
        )
      }
      case 'candle': {
        const candleRows = klineData[r.symbol] ?? EMPTY_ROWS
        // 锁定列宽与行高：minWidth=maxWidth 防止 kline 加载前后整列宽度跳动（闪烁）
        // padding/宽度与自选页一致（width+4 留内边距余量）
        return (
          <td
            key={col.id}
            className="pl-2 pr-3 py-1.5"
            style={{ width: candleSize.width + 4, minWidth: candleSize.width + 4, maxWidth: candleSize.width + 4, height: candleSize.height }}
          >
            {dailyKChartVisible && historicalCandleDate && candleRows.at(-1)?.date !== historicalCandleDate
              ? <span className="block text-center text-[11px] text-muted">当日暂无日 K</span>
              : <MiniCandlestick rows={candleRows} width={candleSize.width} height={candleSize.height} volume={candleVolume} eventTheme={eventTheme} />}
          </td>
        )
      }
      case 'intraday': {
        const rows: MinuteKlineRow[] = minuteData[r.symbol] ?? EMPTY_ROWS
        const iw = intradaySize.width
        const ih = intradaySize.height
        // border-l 与自选页一致：当日k/分时相邻时提供视觉分隔
        return (
          <td
            key={col.id}
            className="pl-3 pr-2 py-1.5 border-l border-border/30"
            style={{ width: iw + 4, minWidth: iw + 4, maxWidth: iw + 4, height: ih }}
          >
            <div className="flex items-center justify-center">
              {intradayChartVisible && minuteEmptyLabel && rows.length < 2 && !auctionData[r.symbol]?.price?.length
                ? <span className="text-[11px] text-muted">{rows.length === 1 ? '当日仅 1 根分时' : minuteEmptyLabel(r.symbol)}</span>
                : intradayChartVisible
                ? <MiniIntraday
                    rows={rows}
                    prevClose={r.prev_close}
                    changePct={r.change_pct}
                    width={iw - 4}
                    height={ih}
                    yMode={intradayYMode}
                    limitRate={assetType === 'etf' ? null : boardLimitRate(r.symbol)}
                    auction={auctionData[r.symbol] ?? null}
                    volume={intradayResolved.volume}
                    auctionWidth={intradayResolved.auctionWidth}
                  />
                : <span className="text-[10px] text-muted">分时</span>}
            </div>
          </td>
        )
      }
      default:
        // 纯数据列 → 共享原语
        return renderBuiltinDataCell(r, col, assetType)
    }
  }

  return (
    <>
      <StockDataTable
        columns={columns}
        rows={rows}
        renderCell={renderCell}
        sort={sort}
        onSortToggle={onSortToggle}
        minWidth={Math.max(900, columns.filter(c => c.visible).length * 110)}
        rowKey={(r: any) => `${r.symbol}${r._expired ? '-expired' : ''}`}
        rowClassName={(r: any) => cn(
          r._expired
            ? 'border-border/50 opacity-40'
            : 'border-border hover:bg-elevated/50',
          r.symbol === activeSymbol && 'bg-accent/10',
        )}
        // 日k / 分时列表头：标签 + 显示/隐藏的眼睛按钮（与自选页一致）
        renderHeaderContent={(col) => {
        if (col.source.type !== 'builtin') return undefined
        const key = col.source.key
        // 日k 蜡烛图开关
        if (key === 'candle' && onToggleDailyKChart) {
          return (
            <span className="inline-flex items-center justify-center gap-1.5">
              <span>{col.label}</span>
              <button
                type="button"
                onClick={(event) => { event.stopPropagation(); onToggleDailyKChart() }}
                className={`inline-flex items-center justify-center w-5 h-5 rounded transition-colors ${
                  dailyKChartVisible
                    ? 'text-accent bg-accent/10 hover:bg-accent/20'
                    : 'text-muted hover:text-foreground hover:bg-elevated'
                }`}
                title={dailyKChartVisible ? '隐藏日k蜡烛' : '显示日k蜡烛'}
                aria-label={dailyKChartVisible ? '隐藏日k蜡烛' : '显示日k蜡烛'}
              >
                {dailyKChartVisible ? <Eye className="h-3.5 w-3.5" /> : <EyeOff className="h-3.5 w-3.5" />}
              </button>
            </span>
          )
        }
        // 分时图开关 + 手动刷新按钮 (自动轮询开启时不显示, 避免重复请求)
        if (key === 'intraday' && onToggleIntradayChart) {
          return (
            <span className="inline-flex items-center justify-center gap-1.5">
              <span>{col.label}</span>
              <button
                type="button"
                onClick={(event) => { event.stopPropagation(); onToggleIntradayChart() }}
                className={`inline-flex items-center justify-center w-5 h-5 rounded transition-colors ${
                  intradayChartVisible
                    ? 'text-accent bg-accent/10 hover:bg-accent/20'
                    : 'text-muted hover:text-foreground hover:bg-elevated'
                }`}
                title={intradayChartVisible ? '隐藏分时图' : '显示分时图'}
                aria-label={intradayChartVisible ? '隐藏分时图' : '显示分时图'}
              >
                {intradayChartVisible ? <Eye className="h-3.5 w-3.5" /> : <EyeOff className="h-3.5 w-3.5" />}
              </button>
              {/* 分时图显示 且 未开自动轮询时, 提供手动刷新按钮 */}
              {intradayChartVisible && !intradayAutoRefresh && onRefreshIntraday && (
                <button
                  type="button"
                  onClick={(event) => { event.stopPropagation(); onRefreshIntraday() }}
                  disabled={intradayRefreshing}
                  className="inline-flex items-center justify-center w-5 h-5 rounded text-muted hover:text-accent hover:bg-accent/10 transition-colors disabled:opacity-40"
                  title="刷新分时数据"
                  aria-label="刷新分时数据"
                >
                  <RefreshCw className={`h-3.5 w-3.5 ${intradayRefreshing ? 'animate-spin' : ''}`} />
                </button>
              )}
              {/* 自动轮询中: 显示旋转图标提示正在实时刷新 */}
              {intradayChartVisible && intradayAutoRefresh && (
                <RefreshCw className="h-3 w-3 text-accent/60 animate-spin" aria-label="实时刷新中" />
              )}
              {/* 纵轴模式切换: 自适应区间 ⇄ 涨跌停带 */}
              {intradayChartVisible && onToggleIntradayYMode && (
                <button
                  type="button"
                  onClick={(event) => { event.stopPropagation(); onToggleIntradayYMode() }}
                  className={`inline-flex items-center justify-center h-5 px-1 rounded text-[10px] whitespace-nowrap transition-colors ${
                    intradayYMode === 'limit'
                      ? 'text-accent bg-accent/10 hover:bg-accent/20'
                      : 'text-muted hover:text-foreground hover:bg-elevated'
                  }`}
                  title={intradayYMode === 'limit' ? '纵轴按涨跌停显示 (点击切回自适应)' : '纵轴自适应 (点击按涨跌停显示)'}
                  aria-label={intradayYMode === 'limit' ? '纵轴按涨跌停' : '纵轴自适应'}
                >
                  {intradayYMode === 'limit' ? '涨跌停' : '自适应'}
                </button>
              )}
            </span>
          )
        }
        // 策略列标签展开/收起开关 (命中多策略时行会很高, 默认收起只显首个+计数)
        if (key === 'strategies' && onToggleStrategyTags) {
          return (
            <span className="inline-flex items-center justify-center gap-1.5">
              <span>{col.label}</span>
              <button
                type="button"
                onClick={(event) => { event.stopPropagation(); handleToggleStrategyTags() }}
                className={`inline-flex items-center justify-center w-5 h-5 rounded transition-colors ${
                  strategyTagsExpanded
                    ? 'text-accent bg-accent/10 hover:bg-accent/20'
                    : 'text-muted hover:text-foreground hover:bg-elevated'
                }`}
                title={strategyTagsExpanded ? '收起策略标签（每行仅显示前几个）' : '展开全部策略标签'}
                aria-label={strategyTagsExpanded ? '收起策略标签' : '展开全部策略标签'}
              >
                {strategyTagsExpanded ? <ListTree className="h-3.5 w-3.5" /> : <ListCollapse className="h-3.5 w-3.5" />}
              </button>
            </span>
          )
        }
        return undefined
        }}
      />
      <DimensionMembersDialog
        target={dimensionTarget}
        onClose={() => setDimensionTarget(null)}
        onStockClick={(symbol, name, navList) => {
          setDimensionTarget(null)
          onPreview(symbol, name ?? '', navList)
        }}
      />
    </>
  )
}
