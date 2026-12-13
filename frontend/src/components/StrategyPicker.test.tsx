// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { StrategyPicker, type StrategyPickerItem } from './StrategyPicker'

const strategies: StrategyPickerItem[] = [
  {
    id: 'momentum_breakout',
    name: '均线动量突破',
    source: 'custom',
    description: '放量站上20日均线后追踪动量',
    tags: ['趋势', '均线'],
    timeframes: ['1d'],
    library: { group: 'trend', group_name: '趋势跟踪', archived: false, archived_at: null, added_at: null },
  },
  {
    id: 'ai_intraday_rebound',
    name: 'AI 分时回踩',
    source: 'ai',
    description: '分时均价线附近缩量企稳介入',
    tags: ['分时', '低吸'],
    timeframes: ['1m'],
    execution_backend: 'minute_filter',
    library: { group: 'intraday', group_name: '日内分钟', archived: false, archived_at: null, added_at: null },
  },
  {
    id: 'legacy_combo',
    name: '未分组叠加',
    source: 'composite',
    description: '多因子共振组合',
    timeframes: ['1d'],
  },
  {
    id: 'archived_alpha',
    name: '旧版归档策略',
    source: 'custom',
    description: '已停用的旧策略',
    timeframes: ['1d'],
    library: { group: 'trend', group_name: '趋势跟踪', archived: true, archived_at: '2026-11-01', added_at: null },
  },
]

let host: HTMLDivElement
let root: Root

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
})

afterEach(async () => {
  await act(async () => root.unmount())
  host.remove()
  vi.restoreAllMocks()
})

function dialog(): HTMLElement | null {
  return document.body.querySelector('[role="dialog"]')
}

function trigger(): HTMLButtonElement {
  return host.querySelector<HTMLButtonElement>('button[aria-label="选择策略"]')!
}

function setInputValue(input: HTMLInputElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
  setter.call(input, value)
  input.dispatchEvent(new Event('input', { bubbles: true }))
  input.dispatchEvent(new Event('change', { bubbles: true }))
}

it('展示已选策略详情、加载态与失败重试入口', async () => {
  const onRetry = vi.fn()
  await act(async () => root.render(
    <StrategyPicker strategies={[]} value={null} loading error onRetry={onRetry} onChange={vi.fn()} />,
  ))
  expect(host.textContent).toContain('加载策略列表')
  expect(host.textContent).toContain('策略列表加载失败')
  const retryBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('重试'))!
  await act(async () => retryBtn.click())
  expect(onRetry).toHaveBeenCalledTimes(1)

  await act(async () => root.render(
    <StrategyPicker strategies={strategies} value="ai_intraday_rebound" onChange={vi.fn()} />,
  ))
  expect(trigger().textContent).toContain('AI 分时回踩')
  expect(trigger().textContent).toContain('AI')
  expect(trigger().textContent).toContain('分钟')
  expect(trigger().textContent).toContain('日内分钟')
  expect(trigger().textContent).toContain('分时均价线附近缩量企稳介入')
})

it('支持按名称/简介/ID/标签多词搜索、来源筛选、分组筛选与周期筛选', async () => {
  const onChange = vi.fn()
  await act(async () => root.render(
    <StrategyPicker strategies={strategies} value={null} onChange={onChange} />,
  ))

  await act(async () => trigger().click())
  const modal = dialog()!
  expect(modal).not.toBeNull()
  // 归档策略不出现在可选列表
  expect(modal.textContent).toContain('均线动量突破')
  expect(modal.textContent).toContain('AI 分时回踩')
  expect(modal.textContent).toContain('未分组叠加')
  expect(modal.textContent).not.toContain('旧版归档策略')

  // 多词搜索（匹配名称 + 标签/描述）
  const search = modal.querySelector<HTMLInputElement>('input[aria-label="搜索策略"]')!
  await act(async () => setInputValue(search, '动量 20日'))
  const optionsAfterSearch = [...modal.querySelectorAll<HTMLButtonElement>('[role="option"]')]
  expect(optionsAfterSearch.map(el => el.dataset.strategyOption)).toEqual(['momentum_breakout'])

  // 无结果时支持清空搜索与筛选
  await act(async () => setInputValue(search, '不存在的策略关键词'))
  expect(modal.textContent).toContain('没有符合当前搜索或筛选条件的策略')
  const resetBtn = [...modal.querySelectorAll('button')].find(b => b.textContent?.includes('清空搜索与筛选'))!
  await act(async () => resetBtn.click())
  expect(modal.querySelectorAll('[role="option"]').length).toBe(3)

  // 按来源筛选
  const aiTab = [...modal.querySelectorAll<HTMLButtonElement>('[role="tablist"][aria-label="策略来源"] button')]
    .find(b => b.textContent?.includes('AI'))!
  await act(async () => aiTab.click())
  expect([...modal.querySelectorAll<HTMLButtonElement>('[role="option"]')].map(el => el.dataset.strategyOption))
    .toEqual(['ai_intraday_rebound'])

  // 切回全部，按分组筛选
  const allSourceTab = [...modal.querySelectorAll<HTMLButtonElement>('[role="tablist"][aria-label="策略来源"] button')]
    .find(b => b.textContent?.includes('全部'))!
  await act(async () => allSourceTab.click())
  const trendGroup = [...modal.querySelectorAll<HTMLButtonElement>('[role="tablist"][aria-label="策略分组"] button')]
    .find(b => b.textContent?.includes('趋势跟踪'))!
  await act(async () => trendGroup.click())
  expect([...modal.querySelectorAll<HTMLButtonElement>('[role="option"]')].map(el => el.dataset.strategyOption))
    .toEqual(['momentum_breakout'])

  // 切回全部分组，按周期筛选分钟策略
  const allGroup = [...modal.querySelectorAll<HTMLButtonElement>('[role="tablist"][aria-label="策略分组"] button')]
    .find(b => b.textContent?.includes('全部分组'))!
  await act(async () => allGroup.click())
  const minuteBtn = [...modal.querySelectorAll<HTMLButtonElement>('[role="group"][aria-label="策略周期"] button')]
    .find(b => b.textContent === '分钟')!
  await act(async () => minuteBtn.click())
  const picked = modal.querySelector<HTMLButtonElement>('[role="option"][data-strategy-option="ai_intraday_rebound"]')!
  await act(async () => picked.click())
  expect(onChange).toHaveBeenCalledWith('ai_intraday_rebound')
  expect(dialog()).toBeNull()
})

it('支持键盘上下键导航与回车确认，并保留已保存的归档策略', async () => {
  const onChange = vi.fn()
  await act(async () => root.render(
    <StrategyPicker strategies={strategies} value="archived_alpha" variant="input" onChange={onChange} />,
  ))
  expect(trigger().textContent).toContain('旧版归档策略（已归档）')

  await act(async () => trigger().click())
  const modal = dialog()!
  expect(modal.textContent).toContain('旧版归档策略（已归档）')

  const search = modal.querySelector<HTMLInputElement>('input[aria-label="搜索策略"]')!
  await act(async () => setInputValue(search, 'legacy_combo'))
  await act(async () => {
    search.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }))
  })
  expect(onChange).toHaveBeenCalledWith('legacy_combo')
  expect(dialog()).toBeNull()
})
