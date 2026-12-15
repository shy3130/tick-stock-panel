// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { api, ApiError } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { storage } from '@/lib/storage'
import { createProfileResolver, type ScreenerColumnProfiles } from '@/lib/screenerColumnProfiles'
import ColumnProfilesDialog from './ColumnProfilesDialog'

let host: HTMLDivElement
let root: Root
let client: QueryClient
const close = vi.fn()
const strategies = ['a', 'b', 'c'].map(id => ({ id, name: '策略' + id, description: '' }))
const initial = (): ScreenerColumnProfiles => ({
  revision: 'old',
  columns: [
    { id: 'builtin:price', visible: true, label: '现价', source: { type: 'builtin', key: 'price' }, displayRule: { color: 'sign' } },
    { id: 'builtin:intraday', visible: true, label: '分时', align: 'center', source: { type: 'builtin', key: 'intraday' }, intradayConfig: { width: 210 } },
    { id: 'ext:flow:n', visible: false, label: '资金', source: { type: 'ext', configId: 'flow', fieldName: 'n' } },
    { id: 'computed:c1', visible: true, label: '合成', source: { type: 'computed', key: 'c1' },
      computedConfig: { template: '{n}', parts: [{ alias: 'n', columnId: 'ext:flow:n', source: { type: 'ext', configId: 'flow', fieldName: 'n' } }] } },
  ],
  profiles: [{ id: 'original', name: '趋势', columns: [] }],
  bindings: { c: 'original', archived: 'original' },
})

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.spyOn(window, 'scrollTo').mockImplementation(() => {})
  vi.spyOn(api, 'extDataSchemaAll').mockResolvedValue({ items: [] })
  vi.spyOn(api, 'updateScreenerColumnProfiles').mockResolvedValue({ revision: 'saved' })
  close.mockClear()
  localStorage.clear()
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
})

afterEach(async () => {
  await act(async () => root.unmount())
  client.clear()
  host.remove()
  vi.restoreAllMocks()
})

async function render(currentId: string | null = 'a') {
  const data = initial()
  client.setQueryData(QK.screenerColumnProfiles, data)
  await act(async () => root.render(
    <QueryClientProvider client={client}>
      <ColumnProfilesDialog initial={data} currentId={currentId} strategies={strategies}
        pool={['a', 'c']} groups={[{ id: 'g', name: '分组' }]} onClose={close}
        metaMap={new Map(['a', 'b'].map(id => [id, { group: 'g', archived: false, archived_at: null, added_at: null }]))} />
    </QueryClientProvider>,
  ))
}

function button(text: string) {
  const match = [...host.querySelectorAll('button')].findLast(el => el.textContent?.trim() === text)
  expect(match, text).toBeDefined()
  return match!
}
async function click(text: string) {
  await act(async () => button(text).click())
}
async function fill(label: string, value: string) {
  const el = host.querySelector<HTMLInputElement | HTMLSelectElement>('[aria-label="' + label + '"]')!
  const input = el instanceof HTMLInputElement
  const proto = input ? HTMLInputElement.prototype : HTMLSelectElement.prototype
  await act(async () => {
    Object.getOwnPropertyDescriptor(proto, 'value')!.set!.call(el, value)
    el.dispatchEvent(new Event(input ? 'input' : 'change', { bubbles: true }))
  })
}
const read = () => client.getQueryData<ScreenerColumnProfiles>(QK.screenerColumnProfiles)!

it('copies rich columns independently, applies a group once, and leaves unlisted bindings alone', async () => {
  await render()
  await click('复制')
  await fill('方案名称', ' 趋势 ')
  expect(button('确定').disabled).toBe(true)
  await fill('方案名称', '竞价')
  await click('确定')
  await act(async () => host.querySelector<HTMLButtonElement>('[data-col-row="builtin:price"] [title="移出列表"]')!.click())
  await click('设为还原点')
  await act(async () => host.querySelector<HTMLButtonElement>('button[aria-label="绑定策略"]')!.click())
  await fill('筛选策略', 'group:g')
  await act(async () => host.querySelector<HTMLInputElement>('[aria-labelledby="column-profile-bind"] input[type="checkbox"]')!.click())
  await click('确认绑定')
  expect(read()).toEqual(initial())
  expect(api.updateScreenerColumnProfiles).not.toHaveBeenCalled()
  await click('保存更改')
  expect(api.updateScreenerColumnProfiles).toHaveBeenCalledTimes(1)
  expect(close).toHaveBeenCalledTimes(1)
  const saved = read()
  expect(saved.revision).toBe('saved')
  expect(saved.bindings).toEqual({ a: saved.profiles[1].id, b: saved.profiles[1].id, c: 'original', archived: 'original' })
  const profile = createProfileResolver(saved)
  expect(profile('a')).toBe(profile('b'))
  expect(profile('unknown')).toBe(profile(null))
  expect(profile('a').columns[0].pinned).toBe(true)
  expect(saved.profiles[1].columns[0]).toMatchObject({ id: 'builtin:price', visible: false, displayRule: { color: 'sign' } })
  expect(saved.profiles[1].columns.slice(1, 4)).toEqual(initial().columns!.slice(1))
  expect(saved.columns).toEqual(initial().columns)
  expect(storage.screenerResultColumnsBaseline.get(null)).toBeNull()
  expect(storage.screenerProfileBaselines.get({})[saved.profiles[1].id]).toBeDefined()
})

it('cancels drafts including the local restore point without writing anything', async () => {
  await render(null)
  await click('设为还原点')
  await click('新建')
  await fill('方案名称', '测试')
  await click('确定')
  await click('取消')
  expect(close).toHaveBeenCalledOnce()
  expect(read()).toEqual(initial())
  expect(storage.screenerResultColumnsBaseline.get(null)).toBeNull()
  expect(api.updateScreenerColumnProfiles).not.toHaveBeenCalled()
})

it('preserves id on rename, switches the current strategy explicitly, and handles a failed save', async () => {
  await render()
  await fill('列方案', 'original')
  await click('重命名')
  await fill('方案名称', '动量')
  await click('确定')
  await click('用于当前策略')
  vi.mocked(api.updateScreenerColumnProfiles).mockRejectedValueOnce(new ApiError('无权更新', 403))
  await click('保存更改')
  expect(host.textContent).toContain('无权更新')
  expect(close).not.toHaveBeenCalled()
  expect(read()).toEqual(initial())
  await click('保存更改')
  expect(read().bindings.a).toBe('original')
  expect(read().profiles[0]).toMatchObject({ name: '动量', id: 'original' })
})

it('returns all references to the default on delete and never forces a stale update', async () => {
  await render('c')
  await click('删除')
  expect(host.textContent).toContain('绑定的 2 个策略')
  await click('确认删除')
  vi.mocked(api.updateScreenerColumnProfiles).mockRejectedValueOnce(new ApiError('版本冲突', 409))
  await click('保存更改')
  expect(api.updateScreenerColumnProfiles).toHaveBeenCalledWith({ ...initial(), profiles: [], bindings: {} })
  expect(read()).toEqual(initial())
  await click('放弃更改并重新加载')
  expect(close).toHaveBeenCalledOnce()
  expect(client.getQueryState(QK.screenerColumnProfiles)?.isInvalidated).toBe(true)
  expect(api.updateScreenerColumnProfiles).toHaveBeenCalledOnce()
})
