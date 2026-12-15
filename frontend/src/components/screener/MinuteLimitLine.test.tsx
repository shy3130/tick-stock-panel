// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { afterEach, expect, it, vi } from 'vitest'
import { MinuteLimitLine } from './MinuteLimitLine'

const quote = {
  last_datetime: '2026-07-22T09:43:00', valid_until: '2026-07-22T09:44:00',
  limit_price: 14.02, signal_price: 14.12, volume_ratio: 1.18154,
}

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

it('shows the raw limit and expires at the end of the eligible Shanghai minute', () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-07-22T01:43:59Z'))
  const host = document.createElement('div')
  const root = createRoot(host)
  act(() => root.render(<MinuteLimitLine row={quote} />))
  expect(host.textContent).toContain('09:43')
  expect(host.textContent).toContain('限价 14.02')
  expect(host.textContent).toContain('09:44')
  expect(host.textContent).not.toContain('已过期')
  act(() => vi.advanceTimersByTime(1000))
  expect(host.textContent).toContain('已过期')
  act(() => root.render(<MinuteLimitLine row={{ ...quote, limit_price: null }} />))
  expect(host.textContent).toBe('')
  act(() => root.unmount())
})
