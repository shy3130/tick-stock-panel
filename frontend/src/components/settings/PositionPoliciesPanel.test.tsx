// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { expect, it, vi } from 'vitest'
import { QK } from '@/lib/queryKeys'
import { PositionPoliciesPanel } from './PositionPoliciesPanel'

const policy = {
  id: 'test_policy', label: '测试仓位', description: '',
  params: [{ id: 'window', label: '窗口', type: 'int', default: 20 }],
}

vi.mock('@/lib/api', () => ({
  api: {
    positionPolicyList: vi.fn(),
    positionPolicyTemplates: vi.fn(),
    positionPolicyGet: async () => ({ meta: policy, code: 'def compute(ctx): pass' }),
  },
}))

it.each(['编辑仓位策略', '新建仓位策略'])('%s 使用不透明、限高的面板，操作栏独立于滚动区', async title => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } })
  client.setQueryData(QK.positionPolicies, { policies: [policy], errors: {} })
  client.setQueryData(['position-policy-templates'], { templates: [] })
  const host = document.createElement('div')
  document.body.appendChild(host)
  const root = createRoot(host)
  try {
    act(() => root.render(<QueryClientProvider client={client}><PositionPoliciesPanel /></QueryClientProvider>))
    const open = title === '编辑仓位策略'
      ? host.querySelector<HTMLButtonElement>('button[title="编辑"]')
      : [...host.querySelectorAll('button')].find(button => button.textContent?.trim() === title)
    await act(async () => open!.click())

    const dialog = host.querySelector<HTMLElement>(`[role="dialog"][aria-label="${title}"]`)!
    // Modal 的 panelClassName 会完整替换默认面板样式。百分比高度跟随应用内缩放。
    expect(dialog.classList.contains('bg-surface')).toBe(true)
    expect(dialog.className).toMatch(/max-h-\[\d+%\]/)
    const scroller = dialog.querySelector('.overflow-y-auto')!
    expect(scroller.querySelector('textarea')).not.toBeNull()
    const buttons = [...dialog.querySelectorAll('button')]
    for (const control of ['关闭', '校验并冒烟', '保存']) {
      const button = buttons.find(b => b.title === control || b.textContent === control)
      expect(button, control).toBeDefined()
      expect(scroller.contains(button!), control).toBe(false)
    }
  } finally {
    act(() => root.unmount())
    host.remove()
    client.clear()
  }
})
