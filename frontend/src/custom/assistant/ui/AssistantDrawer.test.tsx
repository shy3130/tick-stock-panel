// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { expect, it, vi } from 'vitest'
import { AssistantDrawer } from './AssistantDrawer'

vi.mock('../store', () => ({
  useAssistantStore: () => ({ open: true, sending: false, sessions: [], activeId: '' }),
  closeAssistant: vi.fn(),
}))
vi.mock('../client', () => ({
  fetchAssistantStatus: async () => ({ configured: true, supports_tools: true, model: 'demo' }),
  fetchAssistantSuggests: async () => [],
}))
vi.mock('@/lib/useSharedQueries', () => ({ usePreferences: () => ({ data: {} }) }))
vi.mock('./messages', () => ({ AssistantMessageView: () => null }))

it('助手顶部只展示一个 RunningHub 链接，滚动文案只读一遍，关闭七天后恢复', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const root = createRoot(document.createElement('div'))
  const open = (key: number) => act(async () => root.render(<MemoryRouter><AssistantDrawer key={key} /></MemoryRouter>))
  const promo = () => document.querySelector('aside[aria-label="AI 助手"] .assistant-promo')
  const now = Date.now()
  const clock = vi.spyOn(Date, 'now').mockReturnValue(now)
  try {
    await open(0)
    const banner = promo()!
    expect(banner.firstElementChild?.matches('svg[role="img"][aria-label="推广"]')).toBe(true)
    expect(banner.textContent).not.toMatch(/推广|广告|Modelflare|单笔充值/)
    const links = banner.querySelectorAll<HTMLAnchorElement>('a')
    expect(links).toHaveLength(1)
    expect(links[0].relList.contains('sponsored')).toBe(true)
    expect(links[0].href).toBe(
      'https://www.runninghub.ai/zh-cn/call-api?source=github&inviteCode=edt5wh7c',
    )
    const copies = [...links[0].querySelectorAll('.assistant-promo-track > span')]
    expect(copies).toHaveLength(2)
    expect(copies.filter(copy => copy.getAttribute('aria-hidden') !== 'true')).toHaveLength(1)
    const text = copies[0].textContent
    expect(text).toMatch(/RunningHub.*Seedance 2\.6 720p 在线工具低至 0\.15 元\/秒/)
    expect(text).toContain('DeepSeek V4.1 Flash 闲时 3 折，忙时 6 折')
    expect(text).toMatch(/Seedream 5\.5.*文生图.*4K/)
    expect(text).toMatch(/400\+ 主流模型.*8,000\+.*版本.*官网体验/)
    expect(new Set(copies.map(copy => copy.textContent)).size).toBe(1)
    act(() => document.querySelector<HTMLButtonElement>('[aria-label^="关闭推广"]')!.click())
    expect(promo()).toBeNull()
    const week = 7 * 24 * 60 * 60 * 1000
    clock.mockReturnValue(now + week - 1)
    await open(1)
    expect(promo()).toBeNull()
    clock.mockReturnValue(now + week)
    await open(2)
    expect(promo()?.textContent).toContain('RunningHub')
  } finally {
    act(() => root.unmount())
    clock.mockRestore()
    localStorage.removeItem('assistant.rh_promo.dismissed_at.v1')
  }
})
