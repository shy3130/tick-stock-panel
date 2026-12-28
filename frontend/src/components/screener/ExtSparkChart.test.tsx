// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, expect, it } from 'vitest'
import { ExtSparkChart } from './ExtSparkChart'

// 回归 (2026-10-27 用户反馈): 日内多盘扩展列的柱状图渲染成
// 「10 根等高满柱 / 塌成基线虚线」 — 同日多行同值时 min-max 归一化分母退化:
// 全等负值走 min<0 分支画满柱, 全等正值柱高 max(1,0)=1px。
// 契约: 全等值序列必须回退数值文本, 不画伪趋势。

let root: Root | null = null
let host: HTMLElement

function render(props: Parameters<typeof ExtSparkChart>[0]) {
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
  act(() => { root!.render(<ExtSparkChart {...props} />) })
}

beforeEach(() => { Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true }) })
afterEach(() => {
  if (root) act(() => { root!.unmount() })
  host?.remove()
  root = null
})

it('全等负值序列回退数值文本, 不再渲染满柱', () => {
  const points = Array.from({ length: 10 }, (_, i) => [`09:${i}0:00`, -32580312] as [string, number])
  render({ points, kind: 'bar' })
  expect(host.querySelector('svg')).toBeNull()
  expect(host.textContent).toContain('-32580312')
})

it('全等正值序列回退数值文本, 不再渲染塌线', () => {
  const points: [string, number][] = [['09:20:00', 5], ['09:25:00', 5], ['09:30:00', 5]]
  render({ points, kind: 'bar' })
  expect(host.querySelector('svg')).toBeNull()
  expect(host.textContent).toContain('5')
})

it('单点回退数值, 空序列显示占位符', () => {
  render({ points: [['09:25:00', 1.5]], kind: 'line' })
  expect(host.textContent).toContain('1.5')
  render({ points: [], kind: 'line' })
  expect(host.textContent).toContain('—')
})

it('值有变化的柱状图正常渲染且柱高不等 (归一化保留差异)', () => {
  render({ points: [['d1', 10], ['d2', 20], ['d3', 30]], kind: 'bar', width: 120, height: 40 })
  const rects = [...host.querySelectorAll('svg rect')]
  expect(rects.length).toBe(3)
  const heights = rects.map(r => Number(r.getAttribute('height')))
  // 逐值差异必须映射为柱高差异 — 退化 (全等高) 即回归
  expect(new Set(heights).size).toBe(3)
})

it('扩展柱状图默认正红负绿，零值没有高度，最后一根高亮', () => {
  render({ points: [['d1', -5], ['d2', 3], ['d3', 0]], kind: 'bar', width: 120, height: 40 })
  const rects = [...host.querySelectorAll('svg rect')]
  expect(rects.length).toBe(3)
  expect(rects[2].getAttribute('opacity')).toBe('1')
  expect(rects[2].getAttribute('height')).toBe('0')
  expect(rects[0].getAttribute('fill')).toBe('#2D9B65')
  expect(rects[1].getAttribute('fill')).toBe('#C74040')
})

it('显式单色保留主题色和末柱高亮', () => {
  render({ kind: 'bar', barConfig: { barColorMode: 'single' }, points: [['d1', -5], ['d2', 3]] })
  const rects = [...host.querySelectorAll('svg rect')]
  expect(rects.map(r => r.getAttribute('fill'))).toEqual(['currentColor', 'currentColor'])
  expect(rects.map(r => r.getAttribute('opacity'))).toEqual(['0.55', '1'])
})

it('按每根柱的正负分色，正值回落仍用正色，零值不画柱，末柱高亮', () => {
  render({
    kind: 'bar', barConfig: { barColors: { positive: '#ff8800', negative: '#1188ff' } },
    points: [['d1', 8], ['d2', 3], ['d3', 0], ['d4', NaN], ['d5', -4], ['d6', -2]],
  })
  const bars = [...host.querySelectorAll('svg rect')]
  expect(bars.map(r => r.getAttribute('fill'))).toEqual(['#ff8800', '#ff8800', 'currentColor', '#1188ff', '#1188ff'])
  expect(bars[2].getAttribute('height')).toBe('0')
  expect(Number(bars[3].getAttribute('opacity'))).toBeLessThan(1)
  expect(bars[4].getAttribute('opacity')).toBe('1')
})

it('切换到折线图后不应用柱状图颜色', () => {
  render({ kind: 'line', barConfig: { barColors: { positive: '#ff8800', negative: '#1188ff' } }, points: [['d1', 3], ['d2', -1]] })
  expect(host.querySelector('polyline')?.getAttribute('stroke')).toBe('currentColor')
  expect(host.querySelector('rect')).toBeNull()
})

it('全正柱状图从零起算, 不把最小的正值压成基线', () => {
  render({ points: [['d1', 10], ['d2', 20], ['d3', 30]], kind: 'bar', width: 120, height: 40 })
  const rects = [...host.querySelectorAll('svg rect')]
  expect(rects.map(r => Number(r.getAttribute('height')))).toEqual([12, 24, 36])
  expect(rects.map(r => Number(r.getAttribute('y')))).toEqual([26, 14, 2])
})

it('全负柱状图从图内零轴向下延伸, 不溢出或裁成满柱', () => {
  render({ points: [['d1', -30], ['d2', -20], ['d3', -10]], kind: 'bar', width: 120, height: 40 })
  const rects = [...host.querySelectorAll('svg rect')]
  expect(rects.map(r => Number(r.getAttribute('height')))).toEqual([36, 24, 12])
  expect(rects.map(r => Number(r.getAttribute('y')))).toEqual([2, 2, 2])
})

it('密集序列的每根柱体完整留在绘图区内, 零值不伪造柱高', () => {
  const points = Array.from({ length: 240 }, (_, i) => [`t${i}`, i % 3 - 1] as [string, number])
  render({ points, kind: 'bar', width: 120, height: 40 })
  const rects = [...host.querySelectorAll('svg rect')]
  expect(rects).toHaveLength(points.length)
  for (const rect of rects) {
    const x = Number(rect.getAttribute('x'))
    const y = Number(rect.getAttribute('y'))
    const width = Number(rect.getAttribute('width'))
    const height = Number(rect.getAttribute('height'))
    expect(x).toBeGreaterThanOrEqual(2)
    expect(x + width).toBeLessThanOrEqual(118)
    expect(y).toBeGreaterThanOrEqual(2)
    expect(y + height).toBeLessThanOrEqual(38)
  }
  expect(Number(rects[1].getAttribute('height'))).toBe(0)
})

it('非有限值不进入 SVG 坐标或文本回退', () => {
  render({ points: [['d1', 10], ['d2', Number.NaN], ['d3', 20], ['d4', Infinity]], kind: 'line' })
  const svg = host.querySelector('svg')!
  expect(svg.outerHTML).not.toMatch(/NaN|Infinity/)
  expect(svg.querySelector('polyline')!.getAttribute('points')!.split(' ')).toHaveLength(2)
})
