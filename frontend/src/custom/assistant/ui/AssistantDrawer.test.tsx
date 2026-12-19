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

it('助手顶部循环文案只读一遍，关闭广告七天后再打开才恢复', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const root = createRoot(document.createElement('div'))
  const open = (key: number) => act(async () => root.render(<MemoryRouter><AssistantDrawer key={key} /></MemoryRouter>))
  const promo = () => document.querySelector<HTMLAnchorElement>('aside[aria-label="AI 助手"] a[rel~="sponsored"]')
  const now = Date.now()
  const clock = vi.spyOn(Date, 'now').mockReturnValue(now)
  try {
    await open(0)
    const link = promo()!
    expect(link.href).toMatch(/^https:\/\/modelflare\.dev\/sign-up\?partner=/)
    expect(link.parentElement!.textContent).toContain('广告')
    const track = link.querySelector('.assistant-promo-track')!
    const copies = Array.from(track.children)
    expect(copies.length).toBeGreaterThan(1)
    expect(Array.from(copies[0].children, node => node.textContent)).toEqual([
      'Modelflare', '· 单笔充值满 US$20 解锁', 'GPT 0.015x', '，满 US$50 解锁', 'Claude 0.1x',
      '· 指定 OpenAI 分组每日缓存保障 65% / 75% / 85%', '· 前往注册',
    ])
    expect(copies.every(node => node.textContent === copies[0].textContent)).toBe(true)
    expect(copies.filter(node => node.getAttribute('aria-hidden') !== 'true')).toHaveLength(1)
    act(() => document.querySelector<HTMLButtonElement>('[aria-label^="关闭推广"]')!.click())
    expect(promo()).toBeNull()
    const week = 7 * 24 * 60 * 60 * 1000
    clock.mockReturnValue(now + week - 1)
    await open(1)
    expect(promo()).toBeNull()
    clock.mockReturnValue(now + week)
    await open(2)
    expect(promo()).not.toBeNull()
  } finally {
    act(() => root.unmount())
    clock.mockRestore()
    localStorage.removeItem('assistant.rh_promo.dismissed_at.v1')
  }
})
