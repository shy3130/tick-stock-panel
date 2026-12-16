// @vitest-environment jsdom
// 日K完整性闸门的 409 是「可预期的数据状态」而非请求失败: 错误码必须上浮到 ApiError,
// 供页面渲染处理出口; 同时不再每轮重试弹一条红 toast 刷屏。
import { afterEach, describe, expect, it, vi } from 'vitest'

const toast = vi.fn()
vi.mock('@/components/Toast', () => ({
  toast: (...args: unknown[]) => toast(...args),
}))

import { api, ApiError, isDailyIntegrityError } from './api'

function response(status: number, body: unknown): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: status === 409 ? 'Conflict' : 'Internal Server Error',
    headers: { get: () => null },
    text: async () => JSON.stringify(body),
  } as unknown as Response
}

describe('daily_integrity 错误契约', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
    toast.mockClear()
  })

  it('409 的结构化 code 上浮, 且不弹 toast', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response(409, {
      detail: '股票日K在 2026-12-03 有未完成修补或重算, 请到 数据→自检/修补 完成后再计算',
      code: 'daily_integrity',
    })))

    const error = await api.overviewMarket().then(() => null, (e: unknown) => e)

    expect(error).toBeInstanceOf(ApiError)
    expect((error as ApiError).code).toBe('daily_integrity')
    expect(isDailyIntegrityError(error)).toBe(true)
    expect(toast).not.toHaveBeenCalled()
  })

  it('其他失败仍然弹 toast, 也不被误判成阻断态', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response(500, { detail: 'boom' })))

    const error = await api.overviewMarket().then(() => null, (e: unknown) => e)

    expect(isDailyIntegrityError(error)).toBe(false)
    expect(toast).toHaveBeenCalledWith('boom', 'error')
  })
})
