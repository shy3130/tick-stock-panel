// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { expect, it, vi } from 'vitest'
import { DatePicker } from './DatePicker'

it('keeps ordinary range pickers selectable on in-range weekends across the year boundary', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const host = document.body.appendChild(document.createElement('div'))
  const root = createRoot(host)
  const change = vi.fn()
  try {
    await act(async () => root.render(
      <DatePicker value="2026-01-01" min="2025-12-31" max="2026-01-03" onChange={change} />,
    ))
    await act(async () => host.querySelector('button')!.click())
    const dates = [...document.body.querySelectorAll<HTMLButtonElement>('button')]
      .filter(button => /^\d{1,2}$/.test(button.textContent ?? ''))
    expect(dates.filter(button => !button.disabled).map(button => button.textContent)).toEqual(['31', '1', '2', '3'])
    await act(async () => dates.find(button => button.textContent === '3' && !button.disabled)!.click())
    expect(change).toHaveBeenCalledWith('2026-01-03')
  } finally {
    await act(async () => root.unmount())
    host.remove()
  }
})
