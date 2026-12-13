import { expect, it, vi } from 'vitest'
import { ChartAnnotations, type AnnotationData } from './ChartAnnotations'

const dates = ['2026-11-03', '2026-11-04', '2026-11-05']
function setup(data: AnnotationData, timeToCoordinate = (time: string) => dates.indexOf(time) * 20) {
  const painted: { text: string; x: number; y: number; color: string }[] = []
  const strokeWidths: number[] = []
  const ctx = { fillStyle: '', lineWidth: 1, save: vi.fn(), beginPath: vi.fn(), rect: vi.fn(), clip: vi.fn(), restore: vi.fn(),
    fillRect: vi.fn(), fillText: vi.fn(), setLineDash: vi.fn(), moveTo: vi.fn(), lineTo: vi.fn(),
    arc: vi.fn(), roundRect: vi.fn(), fill: vi.fn(), closePath: vi.fn(),
    stroke: vi.fn(() => { strokeWidths.push(ctx.lineWidth) }),
    measureText: (text: string) => ({ width: text.length * 5 }),
  }
  ctx.fillText.mockImplementation((text: string, x: number, y: number) => { painted.push({ text, x, y, color: ctx.fillStyle }) })
  const requestUpdate = vi.fn()
  const priceToCoordinate = vi.fn((price: number) => 200 - price * 10)
  const dataByIndex = vi.fn()
  const curves = [{ priceToCoordinate, dataByIndex, options: () => ({ visible: true, lineVisible: true, priceScaleId: 'right' }) }]
  const annotation = new ChartAnnotations()
  annotation.attached({ requestUpdate, chart: { timeScale: () => ({
    // Lightweight Charts returns 0 for fractional logical indices.
    logicalToCoordinate: (i: number) => Number.isInteger(i) ? i * 20 : 0,
    coordinateToLogical: (x: number) => Math.round(x / 20),
    options: () => ({ barSpacing: 20 }),
    timeToCoordinate,
  }) }, series: { priceToCoordinate, dataByIndex, getPane: () => ({ getHeight: () => 200, getSeries: () => curves }) } } as never)
  annotation.update(data)
  const draw = (width = 300) => annotation.paneViews()[0].renderer()!.draw({ useMediaCoordinateSpace: (cb: any) => cb({ context: ctx, mediaSize: { width, height: 200 } }) } as never)
  return { annotation, ctx, draw, painted, strokeWidths, requestUpdate, priceToCoordinate, dataByIndex, curves }
}

const buy = { time: dates[1], kind: 'buy' as const, text: '买 10.20', wick: 9, price: 10.2, color: '#FF8085', background: '#32191F' }
const sell = { time: dates[2], kind: 'sell' as const, text: '卖 11.00', wick: 12, price: 11, color: '#4BDEAB', background: '#0D2C25' }

it('anchors trade dots to their prices and moves the labels beyond nearby wicks, including in compact mode', () => {
  const { annotation, ctx, draw, painted, dataByIndex } = setup({ dates, tradeMarkers: [buy, sell], priceLines: [
    { value: 10.2, label: '买入价 10.20', fills: [] }, { value: 11, label: '卖出价 11.00', fills: [] },
  ] })
  dataByIndex.mockImplementation(i => i === 1 ? { low: 6, high: 15 } : null)
  annotation.setCompact(true)
  draw(62)
  expect(ctx.arc.mock.calls.map(call => call.slice(0, 2))).toEqual([[20, 98], [40, 90]])
  expect(ctx.setLineDash.mock.calls.filter(([dash]) => dash.length)).toHaveLength(2)
  expect(painted.map(p => p.text)).toEqual(['买 10.20', '卖 11.00'])
  expect(painted[0].y - 10).toBeGreaterThan(140)
  expect(painted[1].y + 10).toBeLessThan(50)
  for (const [x, y, w, h] of ctx.roundRect.mock.calls) {
    expect(x).toBeGreaterThanOrEqual(0)
    expect(x + w).toBeLessThanOrEqual(62)
    expect(y).toBeGreaterThanOrEqual(0)
    expect(y + h).toBeLessThanOrEqual(200)
  }
})

it('keeps the opposite fill line clear when the exit is below the entry', () => {
  const { draw, painted } = setup({ dates, tradeMarkers: [
    { ...buy, wick: 10, price: 13, text: '买 13.00' }, { ...sell, wick: 10, price: 7, text: '卖 7.00' },
  ] })
  draw()
  expect(painted[0].y - 10).toBeGreaterThan(130)
  expect(painted[1].y + 10).toBeLessThan(70)
})

it('preserves both same-day directions, restores offscreen line labels and never invents a missing fill price', () => {
  let x = 60
  const { annotation, ctx, draw, painted } = setup({ dates, tradeMarkers: [buy, { ...sell, time: buy.time, price: buy.price, text: '卖 10.20' }],
    priceLines: [{ value: buy.price, label: '买卖价 10.20', fills: [] }, { value: buy.price, label: '提醒' }],
  }, () => x)
  draw()
  expect(painted.map(p => p.text)).toEqual(['提醒', buy.text, '卖 10.20'])
  expect(ctx.arc).toHaveBeenCalledOnce()
  expect(annotation.autoscaleInfo()?.margins.above).toBeGreaterThan(0)
  x = -30
  painted.length = 0
  draw()
  expect(painted.map(p => p.text)).toEqual(['买卖价 10.20'])
  x = 100
  ctx.arc.mockClear()
  annotation.update({ dates, tradeMarkers: [{ ...buy, price: undefined }] })
  draw()
  expect(ctx.arc).not.toHaveBeenCalled()
  expect(painted.at(-1)?.text).toBe(buy.text)
  annotation.update({ dates })
  expect(annotation.autoscaleInfo()).toBeNull()
})

it('keeps fill anchors at their exact coordinates and labels inside the pane at both edges', () => {
  const { ctx, draw, painted, annotation } = setup({ dates, fillPoints: [
    { time: dates[0], value: 20, kind: 'buy', text: '买 09:30 20.00' },
    { time: dates[2], value: 0.1, kind: 'sell', text: '卖 15:00 0.10' },
  ] }, time => time === dates[0] ? -0.6 : 40)
  annotation.setCompact(true)
  draw(40)
  expect(ctx.moveTo).toHaveBeenCalledWith(0, 0)
  expect(ctx.moveTo).toHaveBeenCalledWith(40, 199)
  expect(ctx.closePath).toHaveBeenCalledTimes(2)
  expect(painted.map(p => p.text)).toEqual(['买 09:30 20.00', '卖 15:00 0.10'])
  for (const [x, y, w, h] of ctx.roundRect.mock.calls) {
    expect(x).toBeGreaterThanOrEqual(0)
    expect(x + w).toBeLessThanOrEqual(40)
    expect(y).toBeGreaterThanOrEqual(0)
    expect(y + h).toBeLessThanOrEqual(200)
  }
})

it('draws an interior dot at the fill price, independently of the minute close', () => {
  const { draw, ctx } = setup({ dates, fillPoints: [
    { time: dates[1], value: 10.2, kind: 'buy', text: '买 09:35 10.20' },
  ] })
  draw()
  expect(ctx.arc.mock.calls[0].slice(0, 2)).toEqual([20, 98])
})

it('shares the daily tag palette and avoids both intraday curves without moving the fill dot', () => {
  const { draw, painted, ctx, curves } = setup({ dates, fillPoints: [
    { time: buy.time, kind: buy.kind, value: buy.price, text: '买 09:35 10.20' },
  ] })
  curves[0].dataByIndex.mockReturnValue({ value: 8 })
  curves.push({ ...curves[0], dataByIndex: vi.fn().mockReturnValue({ value: 6 }) })
  draw()
  expect(painted[0]).toMatchObject({ color: buy.color, text: '买 09:35 10.20' })
  expect(painted[0].y - 10).toBeGreaterThan(140)
  expect(ctx.arc.mock.calls[0].slice(0, 3)).toEqual([20, 98, 3.2])
  expect(ctx.roundRect.mock.calls[0].slice(-2)).toEqual([19, 5])
})

it('hides only the labeled intraday fill line text and restores it when the fill scrolls away', () => {
  let x = 150
  const { draw, ctx, painted } = setup({ dates, fillTheme: 'light', priceLines: [
    { value: 9.2, label: '买入价 9.20', fills: [] }, { value: 11, label: '卖出价 11.00', fills: [] },
  ], fillPoints: [{ time: sell.time, kind: sell.kind, value: sell.price, text: '卖 15:00 11.00' }] }, () => x)
  draw()
  expect(painted.map(p => p.text)).toEqual(['买入价 9.20', '卖 15:00 11.00'])
  expect(painted[1].color).toBe('#08764E')
  expect(ctx.setLineDash.mock.calls.filter(([dash]) => dash.length)).toHaveLength(2)
  x = 320
  painted.length = 0
  draw()
  expect(painted.map(p => p.text)).toEqual(['卖出价 11.00', '买入价 9.20'])
})

it('keeps separate time labels and a single dot for fills at the same minute and price', () => {
  const { draw, ctx, painted } = setup({ dates, fillPoints: [
    { time: buy.time, value: 10, kind: 'buy', text: '买 11:30 10.00' },
    { time: buy.time, value: 10, kind: 'sell', text: '卖 13:00 10.00' },
  ] })
  draw()
  expect(ctx.arc).toHaveBeenCalledOnce()
  expect(painted[0].y).toBeGreaterThan(100)
  expect(painted[1].y).toBeLessThan(100)
})

it('separates nearby buy and sell labels even when both fills are at the upper limit', () => {
  const { draw, painted } = setup({ dates, fillPoints: [
    { time: dates[0], value: 20, kind: 'buy', text: '买 09:30 20.00' },
    { time: dates[1], value: 20, kind: 'sell', text: '卖 09:31 20.00' },
  ] })
  draw(160)
  expect(painted).toHaveLength(2)
  expect(Math.abs(painted[1].y - painted[0].y)).toBeGreaterThanOrEqual(24)
})

it('bounds price lines and range backgrounds by trading dates, ignoring expired and invalid annotations', () => {
  const { ctx, draw } = setup({ dates, ranges: [
    { start: dates[0], end: dates[1], label: '有效区间' },
    { start: '2026-10-01', end: '2026-10-30' }, { start: '2026-12-01', end: '2026-12-02' },
  ], priceLines: [
    { value: 10, start: dates[1], end: dates[2] },
    { value: 20, end: '2026-10-30' }, { value: NaN }, { value: 0 },
  ] })
  draw()
  expect(ctx.clip).toHaveBeenCalledOnce()
  expect(ctx.fillRect).toHaveBeenCalledExactlyOnceWith(-10, 0, 40, 200)
  expect(ctx.moveTo).toHaveBeenCalledExactlyOnceWith(10, 100)
  expect(ctx.lineTo).toHaveBeenCalledExactlyOnceWith(50, 100)
})

it('covers a full candle for same-day holding periods and fill-price lines', () => {
  const { ctx, draw } = setup({ dates,
    ranges: [{ start: dates[1], end: dates[1] }],
    priceLines: [{ value: 10, start: dates[1], end: dates[1] }],
  })
  draw()
  expect(ctx.fillRect).toHaveBeenCalledExactlyOnceWith(10, 0, 20, 200)
  expect(ctx.moveTo).toHaveBeenCalledExactlyOnceWith(10, 100)
  expect(ctx.lineTo).toHaveBeenCalledExactlyOnceWith(30, 100)
})

it('right-aligns colored indicator values and wraps narrow headers without dropping values or overlapping the title', () => {
  const readouts = [{ text: 'DIF -0.001', color: '#FACC15' }, { text: 'DEA 0.000', color: '#8B5CF6' }, { text: 'MACD -0.002', color: '#2D9B65' }]
  const { annotation, painted, draw } = setup({ dates, title: 'MACD', readouts })
  for (const width of [300, 180]) {
    painted.length = 0
    draw(width)
    expect(painted[0]).toMatchObject({ text: 'MACD', x: 8, y: 14 })
    const values = painted.slice(1)
    expect(values.map(value => ({ text: value.text, color: value.color }))).toEqual(readouts)
    for (const value of values) {
      expect(value.x).toBeGreaterThanOrEqual(value.y === 14 ? 40 : 8)
      expect(value.x + value.text.length * 5).toBeLessThanOrEqual(width - 8)
    }
    for (const y of new Set(values.map(value => value.y))) {
      const last = values.filter(value => value.y === y).at(-1)!
      expect(last.x + last.text.length * 5).toBe(width - 8)
    }
    if (width === 180) expect(new Set(values.map(value => value.y)).size).toBe(2)
  }
  annotation.setCompact(true); painted.length = 0; draw()
  expect(painted).toHaveLength(4)
})

it('avoids overlapping volume labels and hides them in compact mode without removing the pane title', () => {
  const { annotation, ctx, draw } = setup({ dates, title: '成交量', labels: dates.map(time => ({ time, value: 10, text: '1.5x' })) })
  draw()
  expect(ctx.fillText.mock.calls.filter(call => call[0] === '1.5x')).toHaveLength(2)
  ctx.fillText.mockClear()
  annotation.setCompact(true); draw()
  expect(ctx.fillText).toHaveBeenCalledExactlyOnceWith('成交量', 8, 14)
})

it('drops its chart references when detached and stops requesting draws', () => {
  const { annotation, ctx, draw, requestUpdate } = setup({ dates })
  requestUpdate.mockClear()
  annotation.detached(); annotation.update({ dates, title: '旧标的' }); draw()
  expect(requestUpdate).not.toHaveBeenCalled()
  expect(ctx.save).not.toHaveBeenCalled()
})

it('keeps all day separators but skips overlapping date labels', () => {
  const { ctx, draw } = setup({ dates, verticals: dates.map(time => ({ time, label: time.slice(5) })) })
  draw()
  expect(ctx.stroke).toHaveBeenCalledTimes(3)
  expect(ctx.fillText).toHaveBeenCalledTimes(2)
})

it('pins the previous-close number to its dashed line on the outer price axis and follows scale changes', () => {
  const { annotation, ctx, draw, priceToCoordinate } = setup({ dates, priceLines: [
    { value: 10, color: '#A1A1AA', axisLabel: true }, { value: 12, label: '价格提醒' },
    { value: NaN, axisLabel: true }, { value: 0, axisLabel: true },
    { value: 11, end: '2026-10-30', axisLabel: true },
  ] })
  draw()
  expect(ctx.fillText.mock.calls.map(call => call[0])).toEqual(['价格提醒'])
  const views = annotation.priceAxisViews()
  expect(views).toHaveLength(1)
  expect(annotation.priceAxisViews()).toBe(views)
  expect(views[0].text()).toBe('10.00')
  expect(views[0].fixedCoordinate?.()).toBe(ctx.moveTo.mock.calls[0][1])
  priceToCoordinate.mockReturnValue(75)
  ctx.moveTo.mockClear(); draw()
  expect(views[0].fixedCoordinate?.()).toBe(75)
  expect(views[0].fixedCoordinate?.()).toBe(ctx.moveTo.mock.calls[0][1])
  annotation.update({ dates, priceLines: [{ value: 15, axisLabel: true }] })
  expect(annotation.priceAxisViews()[0].text()).toBe('15.00')
  annotation.update({ dates })
  expect(annotation.priceAxisViews()).toHaveLength(0)
  annotation.update({ dates, priceLines: [{ value: 15, axisLabel: true }] })
  annotation.detached()
  expect(annotation.priceAxisViews()).toHaveLength(0)
})

it('keeps limit-price labels fully visible at the top and bottom without adding text inside the plot', () => {
  const { annotation, ctx, draw, priceToCoordinate } = setup({ dates, priceLines: [
    { value: 20, color: '#C74040', axisLabel: true },
    { value: 1, color: '#2D9B65', axisLabel: true }, { value: 10, axisLabel: true },
  ] })
  priceToCoordinate.mockImplementation(price => price === 20 ? 0 : price === 1 ? 199 : 100)
  draw()
  const views = annotation.priceAxisViews()
  expect(ctx.fillText).not.toHaveBeenCalled()
  expect(views.map(view => view.text())).toEqual(['20.00', '1.00', '10.00'])
  expect(views.map(view => view.fixedCoordinate?.())).toEqual([10, 190, 100])
  expect(views[0].textColor()).toBe('#C74040')
  expect(views.every(view => view.backColor() === 'transparent')).toBe(true)
  priceToCoordinate.mockReturnValue(-10)
  expect(views.every(view => view.visible?.() === false)).toBe(true)
})

it('supports zero and negative percentage ticks and keeps the center and official prices over nearby ordinary ticks', () => {
  const { annotation, priceToCoordinate } = setup({ dates: [], axisTicks: [
    { value: -2, text: '-2.00%' }, { value: 0, text: '0.00%', priority: 3 }, { value: 2, text: '+2.00%' },
  ] })
  priceToCoordinate.mockImplementation(value => 100 - value * 40)
  expect(annotation.priceAxisViews().every(view => view.visible?.())).toBe(true)
  expect(annotation.priceAxisViews().map(view => view.fixedCoordinate?.())).toEqual([180, 100, 20])
  annotation.setHoverY(101)
  expect(annotation.priceAxisViews().map(view => view.visible?.())).toEqual([true, false, true])
  annotation.setHoverY()
  annotation.update({ dates: [], axisTicks: [{ value: 10, text: '10.00', priority: 3 }, { value: 10.1, text: '10.10' }],
    priceLines: [{ value: 10.2, axisLabel: true }] })
  priceToCoordinate.mockImplementation(value => 200 - value * 10)
  expect(annotation.priceAxisViews().map(view => view.visible?.())).toEqual([true, false, false])
})

it('honors per-line widths and draws label-only curve values in the right band', () => {
  const { ctx, painted, strokeWidths, draw } = setup({ dates, priceLines: [
    { value: 10, color: '#F97316', width: 2, label: '成交密集区 11.96' },
    { value: 12, color: '#F97316', label: '布林上轨 12.30', noLine: true },
  ] })
  draw()
  expect(ctx.stroke).toHaveBeenCalledTimes(1)
  expect(strokeWidths).toEqual([2])
  expect(painted.map(item => item.text)).toEqual(['布林上轨 12.30', '成交密集区 11.96'])
  for (const item of painted) {
    expect(item.x).toBeGreaterThan(300 - 320)
    expect(item.x + item.text.length * 5).toBe(295)
    expect(item.color).toBe('#F97316')
  }
})

it('draws marker labels with their own color instead of the chart text color', () => {
  const { painted, draw } = setup({ dates, labels: [{ time: dates[1], value: 10, text: '涨停', color: '#FACC15' }] })
  draw()
  expect(painted).toEqual([{ text: '涨停', x: 15, y: 96, color: '#FACC15' }])
})

it('keeps level labels from overlapping in the right band and draws the prioritized one', () => {
  const { painted, draw } = setup({ dates, priceLines: [
    { value: 10, color: '#111111', label: '低位 A' },
    { value: 10.05, color: '#222222', label: '低位 B' },
    { value: 10.02, color: '#333333', label: '悬浮价位', labelPriority: 5 },
  ] })
  draw()
  expect(painted.map(item => item.text)).toEqual(['悬浮价位'])
})

it('keeps level labels that are far enough apart', () => {
  const { painted, draw } = setup({ dates, priceLines: [
    { value: 10, color: '#111111', label: 'A' },
    { value: 12, color: '#222222', label: 'B' },
  ] })
  draw()
  expect(painted.map(item => item.text).sort()).toEqual(['A', 'B'])
})

it('draws unfilled priceZones behind candles without dashed borders and hides labels when compact', () => {
  const { annotation, ctx, painted, draw } = setup({
    dates,
    priceZones: [
      {
        startDate: dates[1],
        low: 10,
        high: 12,
        fillColor: 'rgba(239, 68, 68, 0.10)',
        label: '10.00-12.00',
        labelColor: 'rgba(252, 165, 165, 0.78)',
      },
      {
        startDate: '2026-12-01',
        low: 15,
        high: 16,
        fillColor: 'rgba(239, 68, 68, 0.10)',
        label: '超出区间',
      },
    ],
  })
  const views = annotation.paneViews()
  expect(views.map(v => v.zOrder?.())).toEqual(['top', 'bottom'])

  // 底层绘制：仅绘制纯色柔和色带填充，不画左锚条与虚线边框
  views[1].renderer()!.draw({ useMediaCoordinateSpace: (cb: any) => cb({ context: ctx, mediaSize: { width: 300, height: 200 } }) } as never)
  expect(ctx.fillRect).toHaveBeenCalledExactlyOnceWith(10, 80, 290, 20)
  expect(ctx.setLineDash).not.toHaveBeenCalled()
  expect(ctx.stroke).not.toHaveBeenCalled()

  // 顶层绘制：仅在右侧显示紧凑价签，compact 模式自动隐藏
  draw(300)
  expect(painted).toEqual([
    expect.objectContaining({ text: '10.00-12.00', color: 'rgba(252, 165, 165, 0.78)' }),
  ])

  painted.length = 0
  annotation.setCompact(true)
  draw(300)
  expect(painted).toEqual([])
})
