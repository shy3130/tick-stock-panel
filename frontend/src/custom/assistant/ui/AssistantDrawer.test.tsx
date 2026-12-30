// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { expect, it, vi } from 'vitest'
import { OPENDESIGN_GO_URL } from '@/lib/sponsor-discount'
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

it('助手横幅循环滚动 Go 额度和视频起价，读屏只读一次，关闭七天后恢复', async () => {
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
    expect(banner.textContent).not.toMatch(/推广|广告|Modelflare|RunningHub|Seedance|闲时/)
    const links = banner.querySelectorAll<HTMLAnchorElement>('a')
    expect(links).toHaveLength(1)
    expect(links[0].relList.contains('sponsored')).toBe(true)
    expect(links[0].href).toBe(OPENDESIGN_GO_URL)
    expect(links[0].title).toContain('OpenDesign Go')
    expect(links[0].title).toContain('次月起 $10/月')
    expect(links[0].title).toContain('$220（DeepSeek V4.1 Flash Eco）或 $140（Kimi K3.2 Flash Eco）')
    expect(links[0].title).toContain('额度不叠加')
    const videoOffer = '视频生成低至 $0.01/条（HappyWan Lite · 5 秒 · 480p）'
    expect(links[0].title).toContain(videoOffer)
    expect(links[0].title).not.toMatch(/年付|首年|次年|Go-Plus|\$16|\$20\/月/)
    const copies = links[0].querySelectorAll('.assistant-promo-track > span')
    expect(copies).toHaveLength(2)
    expect(copies[0].getAttribute('aria-hidden')).not.toBe('true')
    expect(copies[1].getAttribute('aria-hidden')).toBe('true')
    expect(copies[1].textContent).toBe(copies[0].textContent)
    const text = copies[0].textContent
    expect(text).toContain('OpenDesign Go · 月付首月 $8')
    expect(text).not.toMatch(/年付|首年|次年|\$7\/月|DeepSeek Eco|Kimi Eco/)
    expect(text).toMatch(/月用量最高折合\s*\$220（DeepSeek V4\.1 Flash Eco）\s*或 \$140（Kimi K3\.2 Flash Eco）/)
    expect(text).toContain(videoOffer)
    expect(text).not.toMatch(/Go-Plus|\$16|\$20\/月/)
    expect(text).toContain('查看套餐')
    expect(text?.match(/Kimi K3\.2 Flash Eco/g)).toHaveLength(1)
    act(() => document.querySelector<HTMLButtonElement>('[aria-label^="关闭推广"]')!.click())
    expect(promo()).toBeNull()
    const week = 7 * 24 * 60 * 60 * 1000
    clock.mockReturnValue(now + week - 1)
    await open(1)
    expect(promo()).toBeNull()
    clock.mockReturnValue(now + week)
    await open(2)
    expect(promo()?.textContent).toContain('OpenDesign Go')
  } finally {
    act(() => root.unmount())
    clock.mockRestore()
    localStorage.removeItem('assistant.rh_promo.dismissed_at.v1')
  }
})
