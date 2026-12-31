// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { QK } from '@/lib/queryKeys'
import { SystemNotifications } from './SystemNotifications'

vi.mock('@/components/Toast', () => ({ toast: vi.fn() }))

const path = '/api/settings/preferences'
const notifyPath = path + '/system-notify'
const json = (body: object, status = 200) => new Response(JSON.stringify(body), { status })

describe('系统通知', () => {
  let host: HTMLDivElement
  let root: Root
  let client: QueryClient
  const request = vi.fn<typeof fetch>()
  const toggle = () => host.querySelector<HTMLButtonElement>('[role="switch"]')!
  const test = () => host.querySelector<HTMLButtonElement>('button:not([role])')!
  const feedback = () => host.querySelector('[role="status"]')?.textContent

  async function settle(action: () => void) {
    await act(async () => {
      action()
      await vi.advanceTimersByTimeAsync(20)
    })
    await act(async () => { await vi.advanceTimersByTimeAsync(20) })
  }

  const render = () => settle(() => root.render(
    <QueryClientProvider client={client}><SystemNotifications /></QueryClientProvider>,
  ))

  beforeEach(() => {
    Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
    vi.useFakeTimers()
    request.mockReset()
    vi.stubGlobal('fetch', request)
    host = document.createElement('div')
    document.body.appendChild(host)
    root = createRoot(host)
    client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  })

  afterEach(async () => {
    await act(async () => root.unmount())
    host.remove()
    client.clear()
    vi.unstubAllGlobals()
    vi.useRealTimers()
  })

  it('读取和保存已确认的开关，关闭时不允许测试，保留面板内弹窗偏好', async () => {
    let enabled = false
    request.mockImplementation(async (url, opts) => {
      if (url === notifyPath && opts?.method === 'PUT') {
        enabled = JSON.parse(String(opts.body)).enabled
        return json({ system_notify_enabled: enabled })
      }
      if (url === notifyPath + '/test' && opts?.method === 'POST') return json({ accepted: true })
      if (url !== path) throw new Error('unexpected request')
      return json({ system_notify_enabled: enabled, ui_prefs: { alert_toast_enabled: false } })
    })
    await render()
    expect(toggle().getAttribute('aria-checked')).toBe('false')
    expect(test().disabled).toBe(true)
    await settle(() => toggle().click())
    expect(toggle().getAttribute('aria-checked')).toBe('true')
    expect(test().disabled).toBe(false)
    expect(request.mock.calls.filter(([url]) => url === notifyPath + '/test')).toHaveLength(0)
    await settle(() => test().click())
    expect(feedback()).toContain('已提交系统')
    await settle(() => toggle().click())
    expect(feedback()).not.toContain('已提交系统')
    expect(test().disabled).toBe(true)
    expect(client.getQueryData(QK.preferences)).toMatchObject({ ui_prefs: { alert_toast_enabled: false } })
    expect(request.mock.calls.filter(([url]) => url !== path).map(([url, opts]) => [url, opts?.body]))
      .toEqual([[notifyPath, '{"enabled":true}'], [notifyPath + '/test', undefined], [notifyPath, '{"enabled":false}']])
  })

  it('在等待响应时禁用操作，拒绝访问时不报成功', async () => {
    let finish!: (r: Response) => void
    request.mockResolvedValueOnce(json({ system_notify_enabled: true }))
      .mockImplementationOnce(() => new Promise<Response>(resolve => { finish = resolve }))
    await render()
    await settle(() => test().click())
    expect(toggle().disabled).toBe(true)
    expect(test().disabled).toBe(true)
    await settle(() => test().click())
    expect(request).toHaveBeenCalledTimes(2)
    await settle(() => finish(json({ detail: '管理操作仅供面板管理会话使用' }, 403)))
    expect(feedback()).toContain('管理会话')
    expect(test().disabled).toBe(false)
  })

  it('偏好缺失时可重新读取，保存失败不会显示为已开启', async () => {
    request.mockResolvedValueOnce(json({}))
      .mockResolvedValueOnce(json({ system_notify_enabled: false }))
      .mockResolvedValueOnce(json({ detail: '保存失败' }, 503))
      .mockResolvedValueOnce(json({ system_notify_enabled: false }))
    await render()
    expect(toggle().disabled).toBe(true)
    expect(feedback()).toContain('无法读取')
    await settle(() => Array.from(host.querySelectorAll('button')).find(b => b.textContent === '重新读取')!.click())
    await settle(() => toggle().click())
    expect(toggle().getAttribute('aria-checked')).toBe('false')
    expect(test().disabled).toBe(true)
    expect(feedback()).toContain('保存失败')
  })

  it('其他窗口已关停通知时根据后端结果刷新状态', async () => {
    request.mockResolvedValueOnce(json({ system_notify_enabled: true }))
      .mockResolvedValueOnce(json({ detail: '请先开启系统通知' }, 409))
      .mockResolvedValueOnce(json({ system_notify_enabled: false }))
    await render()
    await settle(() => test().click())
    expect(feedback()).toContain('请先开启')
    expect(toggle().getAttribute('aria-checked')).toBe('false')
    expect(test().disabled).toBe(true)
  })
})
