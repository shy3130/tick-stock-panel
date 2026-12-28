import type { IndicatorEvaluation, VolumeCompareSettings } from './custom-chart-indicators'

export interface OHLC {
  date: string
  open: number
  high: number
  low: number
  close: number
  volume?: number
  barStartDate?: string
  barEndDate?: string
  barCount?: number
  turnover_rate?: number | null
  ma5?: number | null
  ma10?: number | null
  ma20?: number | null
  ma60?: number | null
  macd_dif?: number | null
  macd_dea?: number | null
  macd_hist?: number | null
  rsi_6?: number | null
  rsi_14?: number | null
  rsi_24?: number | null
  kdj_k?: number | null
  kdj_d?: number | null
  kdj_j?: number | null
  boll_upper?: number | null
  boll_lower?: number | null
}

export interface ChartMarker {
  date: string
  kind: 'buy' | 'sell' | 'neutral'
  label?: string
  /** 若为 true，标记放在蜡烛上方（如涨停连板标签）。 */
  above?: boolean
  /** 自定义标签颜色，覆盖默认的 kind 对应色。 */
  color?: string
  /** 回测成交标签。只有明确的图上价格才能画成交点，聚合交易只标日期。 */
  trade?: { chartPrice?: number }
  /** 明确的异动来源，避免把策略买卖点按颜色猜成涨停或炸板。 */
  event?: 'limit_up' | 'broken_limit_up' | 'limit_down' | 'limit_down_recovery'
}

export type DailyMarkerStyle = 'label' | 'candle'

export interface ChartRange {
  start: string
  end: string
  label?: string
  color?: string
}

export interface ChartPriceLine {
  value: number
  label?: string
  color?: string
  start?: string
  end?: string
  /** 回放成交点共用价格线的复权坐标。同价买卖合并为一条线时仍保留两个点。 */
  fills?: { date: string; minute: string; kind: 'buy' | 'sell'; text: string }[]
}

export interface StockInfo {
  name?: string
  total_shares?: number
  float_shares?: number
  /** 扩展数据（key: configId__fieldName），来自 klineDaily 的 ext_columns */
  ext?: Record<string, unknown>
}

export interface VolumeCompareConfig {
  enabled: boolean
  days: number
}

export interface DailyChartProps {
  alignedLayout?: boolean
  mainTimeAxis?: boolean
  indicatorRows?: readonly object[]
  /** Successful quote refreshes also invalidate offscreen indicator warmup. */
  indicatorRevision?: string | number
  indicatorSource?: string
  customIndicatorValues?: IndicatorEvaluation
  customVolumeCompare?: Record<string, VolumeCompareSettings>
  periodCode?: number
  timeMode?: 'daily' | 'minute'
  periodLabel?: string
  data: OHLC[]
  assetType?: 'stock' | 'etf' | 'index'
  markers?: ChartMarker[]
  strategyDate?: string
  ranges?: ChartRange[]
  priceLines?: ChartPriceLine[]
  height?: number
  /** 等待自定义副图评估期间在画布下方预留的像素高度（不拉伸主图） */
  reservedBottomSpace?: number
  showMA?: boolean
  showInfoBar?: boolean
  showMarkers?: boolean
  markerStyle?: DailyMarkerStyle
  onToggleMarkers?: () => void
  stockInfo?: StockInfo
  symbol?: string
  linkedPrice?: number | null
  onPriceHover?: (price: number | null) => void
  focusDate?: string | null
  deriveMovingAverages?: boolean
  onDateClick?: (date: string) => void
  onPriceDoubleClick?: (price: number, currentPrice: number) => void
  /** 初始可见根数；'all' 适配已加载的完整日期区间。 */
  visibleBars?: number | 'all'
  /** 已激活的子图 key 列表 (含 vol, 按点击顺序) */
  activeIndicators?: string[]
  /** 成交量柱相对前 N 个交易日均量的显示设置 */
  volumeCompare?: VolumeCompareConfig
  /** 是否在主图叠加未回补跳空缺口色带 */
  showGaps?: boolean
  /** 加入自选日 (北京时间 YYYY-MM-DD); 有值且落在当前区间内时, 主图画一条「自选」竖虚线 */
  addedDate?: string | null
}

export type ChartRenderer = 'echarts' | 'lightweight' | 'lightweight'

/** Flat candle (open === close) that closed strictly below previous close (e.g. 一字跌停). */
export function isFlatBearishCandle(bar: Pick<OHLC, 'open' | 'close'>, prevClose?: number | null): boolean {
  return bar.close === bar.open && prevClose != null && Number.isFinite(prevClose) && prevClose > 0 && bar.close < prevClose
}

/** A-share candle direction: close > open bull, close < open bear, flat falls back to prevClose. */
export function isCandleBullish(bar: Pick<OHLC, 'open' | 'close'>, prevClose?: number | null): boolean {
  if (bar.close > bar.open) return true
  if (bar.close < bar.open) return false
  return !isFlatBearishCandle(bar, prevClose)
}
