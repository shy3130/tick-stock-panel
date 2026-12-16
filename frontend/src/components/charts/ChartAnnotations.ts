import type { IChartApi, ISeriesApi, ISeriesPrimitive, IPrimitivePaneView, IPrimitivePaneRenderer, ISeriesPrimitiveAxisView, Logical, SeriesType, Time, SeriesAttachedParameter } from 'lightweight-charts'
import type { ChartRange, ChartPriceLine } from '@/lib/chart-types'
import type { Theme } from '@/lib/theme'
import type { PlotAxisTick } from '@/lib/lightweight-model'
import type { PlotDrawing } from '@/lib/custom-chart-indicators'
import { paintIndicatorDrawings } from './IndicatorDrawings'

export const TRADE_COLORS = {
  buy: {
    dark: { color: '#FF8085', background: '#32191F' },
    light: { color: '#BC2839', background: '#FFF1F1' },
  },
  sell: {
    dark: { color: '#4BDEAB', background: '#0D2C25' },
    light: { color: '#08764E', background: '#EAFBF3' },
  },
} as const
const TRADE_FONT = '600 11px "JetBrains Mono", monospace'

function drawTradeLabel(ctx: CanvasRenderingContext2D, text: string, left: number, center: number, width: number,
  color: string, background: string) {
  ctx.fillStyle = background
  ctx.strokeStyle = color
  ctx.lineWidth = 1
  ctx.beginPath()
  ctx.roundRect(left + 0.5, center - 9.5, width - 1, 19, 5)
  ctx.fill()
  ctx.globalAlpha = 0.6
  ctx.stroke()
  ctx.globalAlpha = 1
  ctx.fillStyle = color
  ctx.fillText(text, left + 7, center, width - 14)
}

function drawTradeDot(ctx: CanvasRenderingContext2D, x: number, y: number, color: string) {
  ctx.beginPath()
  ctx.arc(x, y, 3.2, 0, Math.PI * 2)
  ctx.fillStyle = color
  ctx.fill()
  ctx.strokeStyle = '#FFF'
  ctx.lineWidth = 1.25
  ctx.stroke()
}

export interface AnnotationPriceZone {
  startDate: string
  endDate?: string
  low: number
  high: number
  fillColor: string
  label?: string
  labelColor?: string
}

export interface AnnotationData {
  dates: string[]
  ranges?: ChartRange[]
  priceZones?: AnnotationPriceZone[]
  priceLines?: (ChartPriceLine & {
    axisLabel?: boolean
    axisLabelTextColor?: string
    opacity?: number
    /** 线宽；悬浮高亮时用 2 */
    width?: number
    /** 只画右侧文字标签、不画水平线（通道曲线最新值用） */
    noLine?: boolean
    /** 标签避让优先级：数值越大越优先保留（悬浮价位 > 普通价位 > 曲线） */
    labelPriority?: number
  })[]
  axisTicks?: PlotAxisTick[]
  gridTicks?: number[]
  gridColor?: string
  precision?: number
  verticals?: { time: Time; label?: string; color?: string }[]
  tradeMarkers?: {
    time: Time; kind: 'buy' | 'sell'; text: string; wick: number; price?: number
    color: string; background: string; besideEvent?: boolean
  }[]
  fillTheme?: Theme
  fillPoints?: { time: Time; value: number; kind: 'buy' | 'sell'; text: string }[]
  labels?: { time: Time; value: number; text: string; color?: string }[]
  textColor?: string
  title?: string
  readouts?: { text: string; color?: string }[]
  drawings?: PlotDrawing[]
}

export function axisLabelCoordinate(series: ISeriesApi<SeriesType> | undefined, value: number) {
  if (!series || !Number.isFinite(value)) return undefined
  const y = series.priceToCoordinate(value), height = series.getPane().getHeight()
  if (y == null || !Number.isFinite(y) || y < -0.5 || y > height + 0.5 || height < 20) return undefined
  return Math.max(10, Math.min(height - 10, y))
}

/** 标注随原生画布缩放，避免用绝对定位 DOM 在滚动后与蜡烛错位。 */
export class ChartAnnotations implements ISeriesPrimitive<Time> {
  private chart?: IChartApi
  private series?: ISeriesApi<SeriesType>
  private requestUpdate?: () => void
  private data: AnnotationData = { dates: [] }
  private compact = false
  private hoverY?: number
  private axisViews: ISeriesPrimitiveAxisView[] = []
  private view: IPrimitivePaneView = {
    zOrder: () => 'top',
    renderer: () => ({ draw: target => this.draw(target) }),
  }
  private bgView: IPrimitivePaneView = {
    zOrder: () => 'bottom',
    renderer: () => ({ draw: target => this.drawBackground(target) }),
  }

  attached({ chart, series, requestUpdate }: SeriesAttachedParameter<Time>) {
    this.chart = chart; this.series = series; this.requestUpdate = requestUpdate
    this.update(this.data)
  }
  detached() { this.chart = undefined; this.series = undefined; this.requestUpdate = undefined; this.axisViews = []; this.hoverY = undefined }
  paneViews() { return [this.view, this.bgView] }
  priceAxisViews() { return this.axisViews }
  autoscaleInfo() {
    const trades = this.data.tradeMarkers
    if (!trades?.length) return null
    const margin = trades.some(marker => marker.besideEvent) ? 48 : 32
    return { priceRange: null, margins: { above: margin, below: margin } }
  }
  update(data: AnnotationData) {
    this.data = data
    const ticks: PlotAxisTick[] = [...(data.axisTicks ?? []), ...(data.priceLines ?? []).filter(line => line.axisLabel
      && Number.isFinite(line.value) && line.value > 0
      && !(data.dates.length && ((line.start && line.start > data.dates.at(-1)!) || (line.end && line.end < data.dates[0]))))
      .map(line => ({ value: line.value, text: line.value.toFixed(data.precision ?? 2), color: line.axisLabelTextColor ?? line.color, priority: 2 }))]
    this.axisViews = this.series ? ticks.map((tick, index) => ({
        // 价签跟随虚线，仅在绘图区边缘向内收，避免文字被裁切。
        coordinate: () => -1e9,
        fixedCoordinate: () => axisLabelCoordinate(this.series, tick.value),
        text: () => tick.text,
        textColor: () => tick.color ?? this.data.textColor ?? '#A1A1AA',
        backColor: () => 'transparent',
        visible: () => {
          const y = axisLabelCoordinate(this.series, tick.value)
          return y != null && (this.hoverY == null || Math.abs(y - this.hoverY) >= 18) && !ticks.some((other, i) => {
            const otherY = axisLabelCoordinate(this.series, other.value)
            return i !== index && otherY != null && Math.abs(otherY - y) < 20
              && ((other.priority ?? 0) > (tick.priority ?? 0) || ((other.priority ?? 0) === (tick.priority ?? 0) && i < index))
          })
        },
        tickVisible: () => false,
      })) : []
    this.requestUpdate?.()
  }
  setCompact(value: boolean) { this.compact = value; this.requestUpdate?.() }
  setHoverY(value?: number) { this.hoverY = value; this.requestUpdate?.() }

  private barEdgeCoordinate(date: string, end = false): number | null {
    const ts = this.chart?.timeScale()
    if (!ts) return null
    const index = this.data.dates.findIndex(d => d >= date)
    const i = index < 0 ? this.data.dates.length : index
    const anchor = end && this.data.dates[i] !== date ? i - 1 : i
    // Inclusive bar edges keep same-day holdings visible as one full candle.
    // The native API accepts integer indices; apply half-bar spacing in pixels.
    const center = ts.logicalToCoordinate(anchor as Logical)
    return center == null ? null : center + (end ? 0.5 : -0.5) * ts.options().barSpacing
  }

  private resolvePriceZones(width: number, height: number) {
    const series = this.series
    if (!series || !this.data.dates.length || !this.data.priceZones?.length) return []
    const firstDate = this.data.dates[0]
    const lastDate = this.data.dates.at(-1)!
    const resolved: {
      zone: AnnotationPriceZone
      left: number
      right: number
      top: number
      bandHeight: number
    }[] = []
    for (const zone of this.data.priceZones) {
      if (zone.startDate > lastDate || (zone.endDate && zone.endDate < firstDate)) continue
      const x1 = this.barEdgeCoordinate(zone.startDate)
      const x2 = zone.endDate ? this.barEdgeCoordinate(zone.endDate, true) : width
      if (x1 == null || x2 == null) continue
      const left = Math.max(0, x1)
      const right = Math.min(width, x2)
      if (right <= left) continue
      const yTop = series.priceToCoordinate(zone.high)
      const yBottom = series.priceToCoordinate(zone.low)
      if (yTop == null || yBottom == null) continue
      const top = Math.min(yTop, yBottom)
      const bottom = Math.max(yTop, yBottom)
      const bandHeight = Math.max(1.5, bottom - top)
      if (bottom < 0 || top > height) continue
      resolved.push({ zone, left, right, top, bandHeight })
    }
    return resolved
  }

  private drawBackground(target: Parameters<IPrimitivePaneRenderer['draw']>[0]) {
    if (!this.chart || !this.series || !this.data.priceZones?.length) return
    target.useMediaCoordinateSpace(({ context: ctx, mediaSize }) => {
      const width = mediaSize.width, height = mediaSize.height
      const zones = this.resolvePriceZones(width, height)
      if (!zones.length) return
      ctx.save(); ctx.beginPath(); ctx.rect(0, 0, width, height); ctx.clip()
      for (const { zone, left, right, top, bandHeight } of zones) {
        ctx.fillStyle = zone.fillColor
        ctx.fillRect(left, top, right - left, bandHeight)
      }
      ctx.restore()
    })
  }

  private layoutTradeMarkers(ctx: CanvasRenderingContext2D, width: number, height: number) {
    const ts = this.chart?.timeScale(), series = this.series
    if (!ts || !series || !this.data.tradeMarkers?.length) return []
    const trades = this.data.tradeMarkers.flatMap(marker => {
      const x = ts.timeToCoordinate(marker.time), y = series.priceToCoordinate(marker.wick)
      if (x == null || y == null || x < -1 || x > width || y < 0 || y > height) return []
      const priceY = marker.price != null && Number.isFinite(marker.price) && marker.price > 0
        ? series.priceToCoordinate(marker.price) : null
      return [{ ...marker, x: Math.max(0, x), y, priceY }]
    })
    ctx.save()
    ctx.font = TRADE_FONT
    const placed: { left: number; right: number; center: number }[] = []
    const layout = trades.map(trade => {
      const { x, y, kind, text, besideEvent } = trade
      const dir = kind === 'buy' ? 1 : -1
      const tip = y + dir * (besideEvent ? 20 : 4)
      const w = Math.min(width - 6, Math.ceil(ctx.measureText(text).width) + 14)
      const neighbor = trades.some(t => t.kind === kind && t.x > x && t.x - x < w)
      const left = Math.max(3, Math.min(width - w - 3, Math.round(x - (neighbor ? w - 10 : w / 2))))
      const right = left + w
      // 只检查价签覆盖的几根 K 线，给相邻的长影线留出空间。
      const start = ts.coordinateToLogical(left - 2), end = ts.coordinateToLogical(right + 2)
      let gap = 23
      if (start != null && end != null) for (let i = Number(start); i <= end; i++) {
        const bar = series.dataByIndex(i)
        if (!bar || !('low' in bar)) continue
        const barX = ts.logicalToCoordinate(i as Logical)
        if (barX == null) continue
        // 柱宽很大时，价签可能仅挨着相邻柱的实体边缘，不必避让整根影线。
        const wick = barX >= left - 3 && barX <= right + 3
        const low = wick ? bar.low : Math.min(bar.open, bar.close)
        const high = wick ? bar.high : Math.max(bar.open, bar.close)
        const edge = series.priceToCoordinate(kind === 'buy' ? low : high)
        if (edge != null) gap = Math.max(gap, (edge - tip) * dir + 16)
      }
      // 买高卖低时，卖出价签可能正好落在买价虚线上，反之亦然。
      for (const { priceY } of trades) {
        if (priceY != null && Math.abs(priceY - (tip + dir * gap)) < 15) gap = (priceY - tip) * dir + 15
      }
      const center = [0, 24, 48].map(d => Math.round(tip + dir * (gap + d))).find(c =>
        w > 14 && c >= 12 && c <= height - 12
        && placed.every(l => right + 3 < l.left || left > l.right + 3 || Math.abs(l.center - c) >= 23))
      if (center != null) placed.push({ left, right, center })
      return { ...trade, dir, tip, w, left, right, center }
    })
    ctx.restore()
    return layout
  }

  private drawTradeMarkers(ctx: CanvasRenderingContext2D, trades: ReturnType<ChartAnnotations['layoutTradeMarkers']>) {
    // 成交点对齐成交价，价签在影线外。所有尺寸均为屏幕像素，不跟随柱宽放大。
    ctx.save()
    ctx.font = TRADE_FONT
    ctx.textBaseline = 'middle'
    ctx.lineJoin = 'round'
    for (const { x, priceY, text, color, background, dir, tip, w, left, right, center } of trades) {
      ctx.fillStyle = color
      ctx.beginPath()
      ctx.moveTo(x, tip)
      ctx.lineTo(x - 4, tip + dir * 5)
      ctx.lineTo(x + 4, tip + dir * 5)
      ctx.closePath()
      ctx.fill()
      if (center != null) {
        ctx.strokeStyle = color
        ctx.lineWidth = 1
        ctx.beginPath()
        ctx.moveTo(x, tip + dir * 4)
        ctx.lineTo(Math.max(left + 5, Math.min(x, right - 5)), center - dir * 10)
        ctx.stroke()
        drawTradeLabel(ctx, text, left, center, w, color, background)
      }
      if (priceY != null) {
        const shared = trades.some(t => t.x === x && t.priceY === priceY && t.dir !== dir)
        if (shared && dir === 1) continue
        drawTradeDot(ctx, x, priceY, shared ? '#3B82F6' : color)
      }
    }
    ctx.restore()
  }

  private layoutFillPoints(ctx: CanvasRenderingContext2D, width: number, height: number) {
    const ts = this.chart?.timeScale(), series = this.series
    if (!ts || !series || !this.data.fillPoints?.length) return []
    const points = this.data.fillPoints.flatMap(point => {
      const x = ts.timeToCoordinate(point.time), y = series.priceToCoordinate(point.value)
      // fitContent 下首分钟中心是半个柱宽减 1px，窄屏时可能略小于 0。
      if (x == null || y == null || x < -1 || x > width || y < -0.5 || y > height + 0.5) return []
      return [{ ...point, x: Math.max(0, x), y: Math.max(0, Math.min(height, y)) }]
    })
    ctx.save()
    ctx.font = TRADE_FONT
    const labels: { left: number; right: number; center: number }[] = []
    // 分时走势和均价线可能因缺失分钟拆成多段。只查看主图价格轴上可见的曲线。
    const curves = series.getPane().getSeries().filter(curve => {
      const options = curve.options()
      return options.visible && options.priceScaleId !== 'left' && ('lineVisible' in options && options.lineVisible)
    })
    const layout = points.map(point => {
      const { x, y, kind, text } = point
      const w = Math.min(width - 6, Math.ceil(ctx.measureText(text).width) + 14)
      // 锚点不动，开收盘标签朝图内排。同价或相邻分钟的买卖标签上下错开。
      const left = Math.max(3, Math.min(width - w - 3, Math.round(x < width / 2 ? x + 14 : x - w - 14)))
      const right = left + w
      // 优先放在标签覆盖的分时走势之外，空间不足时换边。
      const start = ts.coordinateToLogical(left - 2), end = ts.coordinateToLogical(right + 2)
      let top = y - 28, bottom = y + 28
      if (start != null && end != null) for (const curve of curves) {
        for (let i = Number(start); i <= end; i++) {
          const bar = curve.dataByIndex(i)
          if (!bar || !('value' in bar)) continue
          const lineY = curve.priceToCoordinate(bar.value)
          if (lineY == null) continue
          top = Math.min(top, lineY - 16)
          bottom = Math.max(bottom, lineY + 16)
        }
      }
      const direction = kind === 'buy' ? 1 : -1
      const preferred = kind === 'buy' ? [bottom, top] : [top, bottom]
      const fallback = [1, -1, 2, -2, 3, -3].map(offset => y + offset * direction * 28)
      const center = [...preferred, ...fallback].map(Math.round)
        .find(c => w >= 16 && c >= 13 && c <= height - 13
          && labels.every(l => right + 3 < l.left || left > l.right + 3 || Math.abs(c - l.center) >= 24)
          && points.every(p => p.x < left - 6 || p.x > right + 6 || Math.abs(c - p.y) >= 17))
      if (center != null) labels.push({ left, right, center })
      return { ...point, left, right, center, w }
    })
    ctx.restore()
    return layout
  }

  private drawFillPoints(ctx: CanvasRenderingContext2D, width: number, height: number,
    points: ReturnType<ChartAnnotations['layoutFillPoints']>) {
    ctx.save()
    ctx.font = TRADE_FONT
    ctx.textBaseline = 'middle'
    ctx.lineJoin = 'round'
    for (const { x, y, kind, text, left, right, center, w } of points) {
      const { color, background } = TRADE_COLORS[kind][this.data.fillTheme ?? 'dark']
      const edge = x < 5 || x > width - 5 || y < 5 || y > height - 5
      const dx = x < width / 2 ? 1 : -1
      const dy = (center ?? height / 2) > y ? 1 : -1
      if (center != null) {
        ctx.lineWidth = 1
        ctx.strokeStyle = color
        ctx.beginPath()
        ctx.moveTo(x, y)
        if (edge) ctx.lineTo(x + 7 * dx, y + 7 * dy)
        ctx.lineTo(Math.max(left + 6, Math.min(x, right - 6)), center - dy * 10)
        ctx.stroke()
        drawTradeLabel(ctx, text, left, center, w, color, background)
      }
      const shared = points.some(p => p.x === x && p.y === y && p.kind !== kind)
      if (shared && kind === 'buy') continue
      const dotColor = shared ? '#3B82F6' : color
      if (edge) {
        ctx.beginPath()
        ctx.moveTo(x, y)
        ctx.lineTo(x + 8 * dx, y + 2 * dy)
        ctx.lineTo(x + 2 * dx, y + 8 * dy)
        ctx.closePath()
        ctx.fillStyle = dotColor
        ctx.fill()
      } else {
        drawTradeDot(ctx, x, y, dotColor)
      }
    }
    ctx.restore()
  }

  private draw(target: Parameters<IPrimitivePaneRenderer['draw']>[0]) {
    const chart = this.chart, series = this.series
    if (!chart || !series) return
    target.useMediaCoordinateSpace(({ context: ctx, mediaSize }) => {
      const ts = chart.timeScale(), width = mediaSize.width, height = mediaSize.height
      const coordinate = (date: string, end = false) => this.barEdgeCoordinate(date, end)
      ctx.save(); ctx.beginPath(); ctx.rect(0, 0, width, height); ctx.clip()
      ctx.font = '10px "JetBrains Mono", monospace'
      if (this.data.drawings?.length) {
        paintIndicatorDrawings(ctx, chart, series, this.data.drawings.filter(drawing => drawing.kind === 'band'), width, height)
      }
      for (const value of this.data.gridTicks ?? []) {
        const y = series.priceToCoordinate(value)
        if (y == null) continue
        ctx.strokeStyle = this.data.gridColor ?? '#27272A'; ctx.lineWidth = 0.7
        ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(width, y); ctx.stroke()
      }
      let headerBottom = this.data.title ? 14 : 0
      if (this.data.title) { ctx.fillStyle = this.data.textColor ?? '#A1A1AA'; ctx.fillText(this.data.title, 8, 14) }
      if (this.data.readouts?.length) {
        const titleWidth = this.data.title ? ctx.measureText(this.data.title).width + 12 : 0
        let row: { text: string; color?: string; width: number }[] = [], rowWidth = 0, y = 14
        const flush = () => {
          let x = width - 8 - rowWidth
          for (const item of row) {
            ctx.fillStyle = item.color ?? this.data.textColor ?? '#A1A1AA'
            ctx.fillText(item.text, x, y)
            x += item.width + 12
          }
          headerBottom = y; row = []; rowWidth = 0; y += 12
        }
        for (const item of this.data.readouts) {
          const itemWidth = ctx.measureText(item.text).width
          const available = width - 16 - (y === 14 ? titleWidth : 0)
          if (row.length && rowWidth + 12 + itemWidth > available) flush()
          rowWidth += (row.length ? 12 : 0) + itemWidth
          row.push({ ...item, width: itemWidth })
        }
        if (row.length) flush()
      }
      for (const range of this.data.ranges ?? []) {
        if (!this.data.dates.length || range.start > this.data.dates.at(-1)! || range.end < this.data.dates[0]) continue
        const x1 = coordinate(range.start), x2 = coordinate(range.end, true)
        if (x1 == null || x2 == null || x2 < x1) continue
        ctx.fillStyle = range.color ?? 'rgba(59,130,246,0.08)'
        ctx.fillRect(x1, 0, Math.max(1, x2 - x1), height)
        if (range.label) { ctx.fillStyle = this.data.textColor ?? '#A1A1AA'; ctx.fillText(range.label, Math.max(x1 + 5, 5), 15) }
      }
      const placedZoneYs: number[] = []
      const minLabelY = Math.max(12, headerBottom + 10)
      if (!this.compact) {
        for (const { zone, left, right, top, bandHeight } of this.resolvePriceZones(width, height)) {
          if (!zone.label) continue
          const textWidth = ctx.measureText(zone.label).width
          if (right - left < textWidth + 10) continue
          const rawY = bandHeight >= 13 ? top + bandHeight / 2 + 3.5 : top - 3
          const labelY = Math.max(minLabelY, Math.min(height - 4, rawY))
          if (placedZoneYs.every(y => Math.abs(y - labelY) >= 12)) {
            placedZoneYs.push(labelY)
            ctx.fillStyle = zone.labelColor ?? this.data.textColor ?? '#A1A1AA'
            ctx.fillText(zone.label, Math.max(left + 4, right - textWidth - 6), labelY)
          }
        }
      }
      const trades = this.layoutTradeMarkers(ctx, width, height)
      const fills = this.layoutFillPoints(ctx, width, height)
      const pendingLabels: { text: string; end: number; y: number; color: string; priority: number }[] = []
      for (const line of this.data.priceLines ?? []) {
        if (this.data.dates.length && ((line.start && line.start > this.data.dates.at(-1)!) || (line.end && line.end < this.data.dates[0]))) continue
        const y = series.priceToCoordinate(line.value)
        if (y == null || !Number.isFinite(line.value) || line.value <= 0) continue
        const start = line.start ? coordinate(line.start) : 0
        const end = line.end ? coordinate(line.end, true) : width
        if (start == null || end == null || end < start) continue
        ctx.strokeStyle = line.color ?? '#3B82F6'; ctx.lineWidth = line.width ?? 1
        // noLine: 只画右侧标签(通道曲线最新值),不画水平线。
        if (!line.noLine) {
          ctx.globalAlpha = line.opacity ?? 1
          ctx.setLineDash([4, 4])
          ctx.beginPath(); ctx.moveTo(start, y); ctx.lineTo(end, y); ctx.stroke(); ctx.setLineDash([])
          ctx.globalAlpha = 1
        }
        // 日 K 或分时成交标签可见时只保留虚线，其他交易日仍显示参考价。
        if (line.fills && (trades.some(marker => marker.center != null && marker.price === line.value)
          || fills.some(point => point.center != null && point.value === line.value))) continue
        if (line.label) pendingLabels.push({ text: line.label, end, y: y - 5, color: line.color ?? '#3B82F6', priority: line.labelPriority ?? 0 })
      }
      // 右侧标签带按优先级从上到下排布，彼此过近时只保留优先级更高的标签。
      const placedLabels: number[] = []
      pendingLabels.sort((a, b) => (b.priority - a.priority) || (a.y - b.y))
      for (const item of pendingLabels) {
        if (placedLabels.some(placed => Math.abs(placed - item.y) < 12)) continue
        placedLabels.push(item.y)
        ctx.fillStyle = item.color
        ctx.fillText(item.text, Math.max(5, Math.min(item.end - ctx.measureText(item.text).width - 5, width - 10)), item.y)
      }
      const verticalLabels: { left: number; right: number }[] = []
      for (const line of this.data.verticals ?? []) {
        const x = ts.timeToCoordinate(line.time)
        if (x == null || x < 0 || x > width) continue
        ctx.strokeStyle = line.color ?? '#3B82F6'; ctx.setLineDash([3, 4])
        ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, height); ctx.stroke(); ctx.setLineDash([])
        if (line.label) {
          const textWidth = ctx.measureText(line.label).width
          const left = Math.max(5, Math.min(x + 5, width - textWidth - 5))
          const right = left + textWidth
          if (verticalLabels.every(label => right + 6 <= label.left || left >= label.right + 6)) {
            ctx.fillStyle = ctx.strokeStyle; ctx.fillText(line.label, left, 15)
            verticalLabels.push({ left, right })
          }
        }
      }
      let labelRight = -Infinity
      if (!this.compact) for (const label of this.data.labels ?? []) {
        const x = ts.timeToCoordinate(label.time), y = series.priceToCoordinate(label.value)
        if (x == null || y == null || x < 0 || x > width) continue
        const textWidth = ctx.measureText(label.text).width
        if (x - textWidth / 2 < labelRight + 4) continue
        if (this.data.readouts?.length && y - 4 < headerBottom + 12) continue
        ctx.fillStyle = label.color ?? this.data.textColor ?? '#A1A1AA'
        ctx.fillText(label.text, x - textWidth / 2, Math.max(28, y - 4))
        labelRight = x + textWidth / 2
      }
      if (this.data.drawings?.length) {
        paintIndicatorDrawings(ctx, chart, series, this.data.drawings.filter(drawing => drawing.kind !== 'band'), width, height, headerBottom)
      }
      if (trades.length) this.drawTradeMarkers(ctx, trades)
      if (fills.length) this.drawFillPoints(ctx, width, height, fills)
      ctx.restore()
    })
  }
}
