// @vitest-environment jsdom
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { SettingsState } from '@/lib/api'
import { SettingsAIPanel } from './AI'

const mocks = vi.hoisted(() => ({ settings: { data: {} as Partial<SettingsState> } }))
vi.mock('@/lib/useSharedQueries', () => ({ useSettings: () => mocks.settings }))
vi.mock('@/lib/sponsor-discount', async importOriginal => ({
  ...await importOriginal<typeof import('@/lib/sponsor-discount')>(),
}))

let root: Root
let client: QueryClient
let host: HTMLDivElement

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  mocks.settings.data = {
    ai_provider: 'codex_cli', ai_configured: true, ai_codex_command: 'codex',
    ai_codex_model: '', ai_codex_reasoning_effort: '',
  }
})

afterEach(() => {
  act(() => root?.unmount())
  client?.clear()
  host?.remove()
  vi.unstubAllGlobals()
})

async function setup() {
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  await act(async () => root.render(
    <QueryClientProvider client={client}><MemoryRouter><SettingsAIPanel /></MemoryRouter></QueryClientProvider>,
  ))
}

async function click(label: string) {
  const button = [...host.querySelectorAll('button')].find(el => el.textContent?.trim() === label)
  expect(button).toBeTruthy()
  await act(async () => button!.click())
}

it('keeps Custom first and gives each provider a distinct local logo without changing the button name', async () => {
  await setup()
  const [custom, ...providers] = host.querySelectorAll<HTMLButtonElement>('button[aria-pressed]')
  expect(custom.textContent).toBe('自定义')
  expect(custom.querySelector('svg[aria-hidden="true"]')).not.toBeNull()
  const logos = providers.map(button => {
    const logo = button.querySelector('img')
    expect(logo?.getAttribute('alt'), button.textContent ?? '').toBe('')
    expect(logo?.getAttribute('src')).toMatch(/^(?:\/(?!\/)|data:image\/)/)
    return logo?.src
  })
  expect(providers).toHaveLength(9)
  expect(new Set(logos).size).toBe(providers.length)
  expect(host.querySelector('button[aria-pressed="true"]')?.textContent).toBe('Codex CLI')
})

it('both test buttons show the complete routing error and clear it after a successful retry', async () => {
  const fetcher = vi.fn()
    .mockResolvedValueOnce(new Response(JSON.stringify({ detail: 'Method Not Allowed' }), { status: 405 }))
    .mockResolvedValueOnce(new Response(JSON.stringify({ ok: true, model: 'codex_cli', response: 'OK' })))
  vi.stubGlobal('fetch', fetcher)
  await setup()
  await click('测试连接')
  expect(host.querySelector('[role=alert]')?.textContent).toContain('前后端版本一致')
  expect(host.querySelector('[role=alert]')?.textContent).toContain('POST /api/settings/ai/test')
  expect(host.querySelector('[role=status]')?.textContent).toContain('测试失败')
  await click('测试')
  expect(host.querySelector('[role=alert]')).toBeNull()
  expect(host.querySelector('[role=status]')?.textContent).toContain('连通成功')
  expect(fetcher).toHaveBeenCalledTimes(2)
  for (const [url, init] of fetcher.mock.calls) {
    expect(url).toBe('/api/settings/ai/test')
    expect(JSON.parse(init.body)).toEqual({ provider: 'codex_cli', model: '' })
  }
})

it('shows the full CLI login guidance without replacing it with a deployment error', async () => {
  const error = 'Codex CLI 调用失败: 401 Unauthorized\n请执行 codex login'
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({ ok: false, error }))))
  await setup()
  await click('测试')
  expect(host.querySelector('[role=alert]')?.textContent).toBe(error)
})

it('edits a saved OpenAI configuration under Custom without an OpenAI preset card', async () => {
  mocks.settings.data = {
    ai_provider: 'openai',
    ai_protocol: 'responses',
    ai_base_url: 'https://api.openai.com/v1',
    ai_model: 'saved-openai-model',
    ai_reasoning_effort: 'xhigh',
    has_ai_key: true,
    ai_configured: true,
  }
  const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify({ ok: true })))
  vi.stubGlobal('fetch', fetcher)
  await setup()

  const cards = [...host.querySelectorAll<HTMLButtonElement>('button[aria-pressed]')]
  expect(cards.some(card => card.textContent?.startsWith('OpenAI'))).toBe(false)
  const [custom, modelGo] = cards
  expect(custom.textContent).toBe('自定义')
  expect(custom.getAttribute('aria-pressed')).toBe('true')
  await act(async () => modelGo.click())
  await click('测试连接')
  await click('保存配置')
  expect(fetcher).not.toHaveBeenCalled()
  await act(async () => custom.click())

  await click('保存配置')
  expect(fetcher).toHaveBeenCalledTimes(1)
  const [url, init] = fetcher.mock.calls[0]
  expect(url).toBe('/api/settings/ai')
  expect(JSON.parse(init.body)).toMatchObject({
    provider: 'openai', protocol: 'responses', base_url: 'https://api.openai.com/v1',
    model: 'saved-openai-model', reasoning_effort: 'xhigh',
  })
  expect(JSON.parse(init.body)).not.toHaveProperty('api_key')
})

it('lists ModelGo immediately after Custom and ignores backend defaults when unconfigured', async () => {
  mocks.settings.data = {
    ai_configured: false, has_ai_key: false, ai_provider: 'openai_compat',
    ai_base_url: 'https://api.deepseek.com', ai_model: 'deepseek-v4-pro',
  }
  const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify({ ok: true, model: 'deepseek-flash' })))
  vi.stubGlobal('fetch', fetcher)
  await setup()

  const [custom, modelGo, modelflare] = host.querySelectorAll<HTMLButtonElement>('button[aria-pressed]')
  expect(custom.textContent).toBe('自定义')
  expect(custom.getAttribute('aria-pressed')).toBe('true')
  expect(modelGo.textContent).toContain('ModelGo')
  expect(modelGo.textContent).toContain('优惠')
  expect(modelGo.getAttribute('aria-pressed')).toBe('false')
  const baseUrl = host.querySelector<HTMLInputElement>('input[placeholder^="https://"]')!
  const keyInput = host.querySelector<HTMLInputElement>('input[type="password"]')!
  expect(baseUrl.value).toBe('')
  expect(host.querySelector<HTMLInputElement>('input[placeholder="gpt-5.6-sol"]')?.value).toBe('')
  await click('Responses')
  await act(async () => modelGo.click())

  expect(baseUrl.value).toBe('https://api.modelgo.ai/v1')
  expect(keyInput.value).toBe('')
  expect(keyInput.placeholder).toBe('mgk_...')
  expect(host.textContent).toContain('注册优惠、适用模型和有效期以服务商活动页面为准')
  expect(host.textContent).not.toContain('5 折')
  expect(host.textContent).not.toContain('25 美元')
  expect(host.querySelector<HTMLAnchorElement>('a')?.href).toBe(
    'https://modelgo.ai/?utm_source=tick-stock-panel&utm_medium=sponsorship&utm_content=app&campaign_id=tick-stock-panel&ad_group_id=app',
  )
  await click('测试连接')
  expect(fetcher).not.toHaveBeenCalled()

  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(keyInput, 'test-modelgo-key')
    keyInput.dispatchEvent(new Event('input', { bubbles: true }))
  })
  await click('测试连接')
  expect(fetcher).toHaveBeenCalledTimes(1)
  const [url, init] = fetcher.mock.calls[0]
  expect(url).toBe('/api/settings/ai/test')
  expect(JSON.parse(init.body)).toEqual({
    provider: 'openai_compat', protocol: 'chat_completions', base_url: 'https://api.modelgo.ai/v1',
    model: 'deepseek-flash', api_key: 'test-modelgo-key',
  })
  await act(async () => modelflare.click())
  expect(keyInput.value).toBe('')
})

it('shows the Custom API form when the backend reports an unconfigured CLI', async () => {
  mocks.settings.data = { ai_provider: 'codex_cli', ai_configured: false, has_ai_key: false }
  await setup()
  expect(host.querySelector('button[aria-pressed="true"]')?.textContent).toBe('自定义')
  expect(host.querySelector<HTMLInputElement>('input[placeholder^="https://"]')?.value).toBe('')
  expect(host.querySelector('input[type="password"]')).not.toBeNull()
})

it('recognizes saved ModelGo settings and returns to an empty Custom form after clearing', async () => {
  mocks.settings.data = {
    ai_provider: 'openai_compat', ai_base_url: 'https://api.modelgo.ai/v1',
    ai_model: 'saved-model', has_ai_key: true, ai_configured: true,
  }
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({ ok: true }))))
  await setup()
  const [custom, modelGo] = host.querySelectorAll<HTMLButtonElement>('button[aria-pressed]')
  expect(custom.textContent).toBe('自定义')
  expect(custom.getAttribute('aria-pressed')).toBe('false')
  expect(modelGo.textContent).toContain('ModelGo')
  expect(modelGo.getAttribute('aria-pressed')).toBe('true')
  expect(host.querySelector<HTMLInputElement>('input[placeholder="gpt-5.6-sol"]')?.value).toBe('saved-model')
  await click('清空')
  await click('确认')
  expect(host.querySelector('button[aria-pressed="true"]')?.textContent).toBe('自定义')
  expect(host.querySelector<HTMLInputElement>('input[placeholder^="https://"]')?.value).toBe('')
})

it('keeps Modelflare and RunningHub after ModelGo and tests Modelflare with its own key', async () => {
  mocks.settings.data = {
    ai_provider: 'openai_compat',
    ai_protocol: 'responses',
    ai_base_url: 'https://llm.runninghub.ai/v1',
    ai_model: 'saved-model',
    has_ai_key: true,
    ai_configured: true,
  }
  const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify({ ok: true, model: 'gpt-5.6-sol' })))
  vi.stubGlobal('fetch', fetcher)
  await setup()

  const [, , modelflare, runningHub] = host.querySelectorAll<HTMLButtonElement>('button[aria-pressed]')
  expect(modelflare.textContent).toContain('Modelflare')
  expect(modelflare.textContent).toContain('优惠')
  expect(runningHub.textContent).toContain('RunningHub')
  expect(runningHub.textContent).toContain('优惠')
  expect(runningHub.getAttribute('aria-pressed')).toBe('true')
  await act(async () => modelflare.click())

  expect(host.textContent).toContain('充值条件、可用分组、缓存计价')
  expect(host.textContent).not.toContain('US$50 解锁 Claude 0.1x')
  expect(host.textContent).not.toContain('65% / 75% / 85%')
  expect(host.querySelector('code')?.textContent).toBe('f1cc942c2f674f568106bb244f0f1ac0')
  expect(host.textContent).toContain('使用条件以服务商页面为准')
  expect(host.querySelector('[aria-label="获取模型列表"]')).toBeNull()
  expect(host.querySelector<HTMLInputElement>('input[placeholder^="https://"]')?.value).toBe('https://modelflare.dev/v1')
  expect(host.querySelector<HTMLInputElement>('input[placeholder="gpt-5.6-sol"]')?.value).toBe('gpt-5.6-sol')
  expect([...host.querySelectorAll('button[aria-pressed="true"]')].some(
    button => button.textContent === 'Chat Completions',
  )).toBe(true)
  await click('测试')
  await click('测试连接')
  await click('保存配置')
  expect(fetcher).not.toHaveBeenCalled()

  const keyInput = host.querySelector<HTMLInputElement>('input[type="password"]')!
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(keyInput, 'test-modelflare-key')
    keyInput.dispatchEvent(new Event('input', { bubbles: true }))
  })
  await click('测试连接')

  expect(fetcher).toHaveBeenCalledTimes(1)
  const [url, init] = fetcher.mock.calls[0]
  expect(url).toBe('/api/settings/ai/test')
  expect(JSON.parse(init.body)).toEqual({
    provider: 'openai_compat', protocol: 'chat_completions', base_url: 'https://modelflare.dev/v1',
    model: 'gpt-5.6-sol', api_key: 'test-modelflare-key',
  })
  expect(host.querySelector('[role=status]')?.textContent).toContain('连通成功')

  await act(async () => runningHub.click())
  expect(host.querySelector('[aria-label="获取模型列表"]')).not.toBeNull()
  expect(keyInput.value).toBe('')
  expect([...host.querySelectorAll('button')].find(button => button.textContent === '测试连接')?.disabled).toBe(false)
  expect(fetcher).toHaveBeenCalledTimes(1)
})

it('offers the x6.ai preset and keeps an existing Kimi configuration available under Custom', async () => {
  mocks.settings.data = {
    ai_provider: 'openai_compat',
    ai_protocol: 'responses',
    ai_base_url: 'https://api.moonshot.cn/v1',
    ai_model: 'saved-kimi-model',
    has_ai_key: true,
    ai_configured: true,
  }
  const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify({ ok: true })))
  vi.stubGlobal('fetch', fetcher)
  await setup()

  const cards = [...host.querySelectorAll<HTMLButtonElement>('button[aria-pressed]')]
  const x6 = cards.find(card => card.textContent?.startsWith('x6.ai'))
  const baseUrl = host.querySelector<HTMLInputElement>('input[placeholder^="https://"]')!
  expect(cards.some(card => card.textContent?.startsWith('Kimi'))).toBe(false)
  expect(cards.find(card => card.getAttribute('aria-pressed') === 'true')?.textContent).toBe('自定义')
  expect(baseUrl.value).toBe('https://api.moonshot.cn/v1')
  expect(x6).toBeDefined()
  expect(x6?.textContent).toContain('优惠')
  await act(async () => x6!.click())

  expect(baseUrl.value).toBe('https://api.x6.ai/v1')
  expect(host.querySelector('a[href="https://console.x6.ai/register?code=tuSkEebA"]')?.textContent).toContain('推广链接')
  await click('测试连接')
  expect(fetcher).not.toHaveBeenCalled()

  const keyInput = host.querySelector<HTMLInputElement>('input[type="password"]')!
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(keyInput, 'test-x6-key')
    keyInput.dispatchEvent(new Event('input', { bubbles: true }))
  })
  await click('测试连接')

  expect(fetcher).toHaveBeenCalledTimes(1)
  const [url, init] = fetcher.mock.calls[0]
  expect(url).toBe('/api/settings/ai/test')
  expect(JSON.parse(init.body)).toEqual({
    provider: 'openai_compat', protocol: 'chat_completions', base_url: 'https://api.x6.ai/v1',
    model: 'openai/gpt-6.2-sol-discount', api_key: 'test-x6-key',
  })
})

const openDesignPartnerUrl = 'https://go.open-design.ai/?utm_source=affiliate&utm_medium=creator&utm_campaign=affiliate_evergreen&utm_content=aff_034&ref=61341905f15d4d15b32e225810ddfc7a'

it('keeps OpenDesign Go attribution on the partner link and off the API endpoint', async () => {
  const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify({ ok: true, model: 'deepseek-v4.1-flash' })))
  vi.stubGlobal('fetch', fetcher)
  await setup()
  expect(host.querySelector('h2')?.textContent).toBe('AI 设置')

  const cards = [...host.querySelectorAll<HTMLButtonElement>('button[aria-pressed]')]
  const openDesign = cards.find(card => card.textContent?.startsWith('OpenDesign Go'))
  expect(openDesign).toBeDefined()
  await act(async () => openDesign!.click())

  expect(host.querySelector<HTMLInputElement>('input[placeholder^="https://"]')?.value).toBe('https://amr-link.open-design.ai/v1')
  expect(host.querySelector<HTMLInputElement>('input[placeholder="gpt-5.6-sol"]')?.value).toBe('deepseek-v4.1-flash')
  const partnerLink = host.querySelector<HTMLAnchorElement>('a[href^="https://go.open-design.ai/"]')
  expect(partnerLink?.href).toBe(openDesignPartnerUrl)
  expect(partnerLink?.textContent).toContain('OpenDesign Go')
  expect(openDesign?.textContent).toContain('合作伙伴')
  expect([...host.querySelectorAll('button[aria-pressed="true"]')].some(
    button => button.textContent === 'Chat Completions',
  )).toBe(true)

  const keyInput = host.querySelector<HTMLInputElement>('input[type="password"]')!
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(keyInput, 'test-opendesign-key')
    keyInput.dispatchEvent(new Event('input', { bubbles: true }))
  })
  await click('测试连接')

  expect(fetcher).toHaveBeenCalledTimes(1)
  const [url, init] = fetcher.mock.calls[0]
  expect(url).toBe('/api/settings/ai/test')
  expect(JSON.parse(init.body)).toEqual({
    provider: 'openai_compat', protocol: 'chat_completions', base_url: 'https://amr-link.open-design.ai/v1',
    model: 'deepseek-v4.1-flash', api_key: 'test-opendesign-key',
  })
})

it('uses the same OpenDesign Go partner URL for the README logo, name, call to action and setup guide', () => {
  const repo = resolve(import.meta.dirname, '../../../..')
  const readme = readFileSync(resolve(repo, 'README.md'), 'utf8')
  const guide = readFileSync(resolve(repo, 'docs/configuration.md'), 'utf8')
  const doc = new DOMParser().parseFromString(readme, 'text/html')
  const links = doc.querySelectorAll<HTMLAnchorElement>('#opendesign-go a')
  expect(links).toHaveLength(3)
  for (const link of links) expect(link.href).toBe(openDesignPartnerUrl)
  expect(guide).toContain(`](${openDesignPartnerUrl})`)
})
