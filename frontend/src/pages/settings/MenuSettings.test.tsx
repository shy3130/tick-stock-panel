// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { api, type Preferences } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { useQuery } from '@tanstack/react-query'
import { SettingsMenuSettingsPanel } from './MenuSettings'
import { navPageIds, type NavLayout } from '@/lib/navLayout'

vi.mock('@/extensions/registry', () => ({ getFrontendExtensionNavigation: () => [] }))
vi.mock('@/lib/useSharedQueries', () => ({ usePreferences: () => useQuery({ queryKey: QK.preferences, queryFn: api.preferences }) }))
vi.mock('@/components/Toast', () => ({ toast: vi.fn() }))
let root: Root
let host: HTMLDivElement
let client: QueryClient

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  host = document.createElement('div'); document.body.append(host)
  root = createRoot(host)
  client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  const prefs = { nav_order: ['/', '/watchlist', '/screener'], nav_hidden: [], nav_layout: null } as unknown as Preferences
  client.setQueryData(QK.preferences, prefs)
  client.setQueryData(QK.analysisMenus, { items: [] })
  vi.spyOn(api, 'preferences').mockResolvedValue(prefs)
  vi.spyOn(api, 'analysisMenus').mockResolvedValue({ items: [] })
  vi.spyOn(api, 'saveNavLayout').mockImplementation(async (nav_layout, nav_hidden) => {
    const result = { nav_layout, nav_hidden, nav_order: nav_layout?.items.flatMap(navPageIds) ?? [] }
    vi.mocked(api.preferences).mockResolvedValue({ ...prefs, ...result })
    return result
  })
})
afterEach(async () => {
  await act(async () => root.unmount())
  client.clear(); host.remove(); vi.restoreAllMocks(); vi.unstubAllGlobals()
})
async function mount() {
  await act(async () => root.render(<MemoryRouter><QueryClientProvider client={client}>
    <SettingsMenuSettingsPanel />
  </QueryClientProvider></MemoryRouter>))
}
async function click(text: string) {
  const button = [...host.querySelectorAll('button')].find(x => x.textContent?.trim() === text)!
  expect(button).toBeTruthy()
  await act(async () => button.click())
}
async function fill(label: string, text: string) {
  const input = host.querySelector<HTMLInputElement>(`input[aria-label="${label}"]`)!
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, text)
    input.dispatchEvent(new Event('input', { bubbles: true }))
  })
}
async function createGroup() {
  await fill('新分类名称', '交易工作台'); await click('新建分类')
  return host.querySelector<HTMLSelectElement>('select[aria-label="移动自选到"]')!.options[1].value
}
async function moveWatchlist(group: string) {
  const select = host.querySelector<HTMLSelectElement>('select[aria-label="移动自选到"]')!
  await act(async () => { select.value = group; select.dispatchEvent(new Event('change', { bubbles: true })) })
}

it('shows default groups without saving and keeps a deliberate switch to flat after saving', async () => {
  client.setQueryData(QK.preferences, { nav_order: [], nav_layout: null, nav_hidden: ['/indices'] })
  await mount()
  expect(host.querySelector('input[aria-label="分类名称：行情"]')).not.toBeNull()
  expect(host.querySelector('input[aria-label="分类名称：监控"]')).toBeNull()
  expect(host.querySelector('button[aria-label="显示指数"]')).not.toBeNull()
  expect(api.saveNavLayout).not.toHaveBeenCalled()
  await click('恢复平铺')
  await click('保存布局')
  const [saved, hidden] = vi.mocked(api.saveNavLayout).mock.calls[0]
  expect(saved?.items.every(x => x.type === 'page')).toBe(true)
  expect(saved?.items).toContainEqual({ type: 'page', id: '/indices', keep_top_level: true })
  expect(hidden).toEqual(['/indices'])
  expect(host.querySelector('input[aria-label^="分类名称："]')).toBeNull()
})

it('groups sorted menus without saving or changing hidden and unavailable pages', async () => {
  client.setQueryData(QK.preferences, { nav_order: ['/', '/offline', '/indices', '/factors'], nav_hidden: ['/offline', '/indices'] })
  await mount()
  expect(host.querySelector('input[aria-label="分类名称：研究"]')).not.toBeNull()
  expect(host.querySelector<HTMLSelectElement>('select[aria-label="移动指数到"]')?.value).toBe('')
  expect(host.querySelector('button[aria-label="显示指数"]')).not.toBeNull()
  expect(host.querySelector('button[aria-label="显示/offline"]')).not.toBeNull()
  expect(api.saveNavLayout).not.toHaveBeenCalled()
  await click('恢复平铺')
  expect(host.querySelector('input[aria-label^="分类名称："]')).toBeNull()
  await click('撤销修改')
  expect(host.querySelector('input[aria-label="分类名称：研究"]')).not.toBeNull()
})

it('reuses a custom group on save without moving a hidden top-level page', async () => {
  const layout: NavLayout = { v: 1, items: [
    { type: 'page', id: '/' },
    { type: 'group', id: 'group:quotes', label: '行情', children: [{ type: 'page', id: '/watchlist' }] },
    { type: 'group', id: 'group:tools', label: '研究', children: [] },
    { type: 'page', id: '/indices' }, { type: 'page', id: '/factors' },
  ] }
  client.setQueryData(QK.preferences, { nav_layout: layout, nav_hidden: ['/factors'] })
  await mount()
  expect(host.querySelector<HTMLSelectElement>('select[aria-label="移动指数到"]')?.value).toBe('group:quotes')
  expect(host.querySelector<HTMLSelectElement>('select[aria-label="移动因子到"]')?.value).toBe('')
  expect(api.saveNavLayout).not.toHaveBeenCalled()
  const otherGroup = await createGroup()
  await click('保存布局')
  const [saved, hidden] = vi.mocked(api.saveNavLayout).mock.calls[0]
  expect(saved?.items.filter(x => x.type === 'group').map(x => x.id)).toEqual([otherGroup, 'group:quotes', 'group:tools'])
  expect(saved?.items.find(x => x.id === 'group:quotes')).toMatchObject({
    children: [{ type: 'page', id: '/watchlist' }, { type: 'page', id: '/indices' }],
  })
  expect(saved?.items).toContainEqual({ type: 'page', id: '/factors' })
  expect(hidden).toEqual(['/factors'])
  expect(host.querySelectorAll('input[aria-label="分类名称：行情"]')).toHaveLength(1)
})

it('previews grouping on an explicitly flat layout and retains hidden and unavailable pages on save', async () => {
  const ids = ['/', '/offline', '/indices', '/factors']
  client.setQueryData(QK.preferences, {
    nav_layout: { v: 1, items: ids.map(id => ({ type: 'page', id, keep_top_level: true })) },
    nav_order: ids, nav_hidden: ['/offline', '/indices'],
  })
  await mount()
  expect(host.querySelector('input[aria-label^="分类名称："]')).toBeNull()
  await click('应用默认分组')
  expect(host.querySelector('input[aria-label="分类名称：研究"]')).not.toBeNull()
  expect(api.saveNavLayout).not.toHaveBeenCalled()
  await click('撤销修改')
  expect(host.querySelector('input[aria-label^="分类名称："]')).toBeNull()
  await click('应用默认分组')
  await click('保存布局')
  const [saved, hidden] = vi.mocked(api.saveNavLayout).mock.calls[0]
  expect(saved?.items).toContainEqual({ type: 'page', id: '/offline' })
  expect(saved?.items.find(x => x.type === 'group' && x.label === '行情'))
    .toMatchObject({ children: [{ type: 'page', id: '/indices' }] })
  expect(hidden).toEqual(['/offline', '/indices'])
})

it('pins home and atomically saves a new group, child move, and visibility', async () => {
  await mount()
  expect(host.querySelector<HTMLButtonElement>('button[aria-label="拖动看板"]')?.disabled).toBe(true)
  expect(host.querySelector('select[aria-label="移动看板到"]')).toBeNull()
  const group = await createGroup(); await moveWatchlist(group)
  await act(async () => host.querySelector<HTMLButtonElement>('button[aria-label="隐藏数据"]')!.click())
  await click('保存布局')
  expect(api.saveNavLayout).toHaveBeenCalledOnce()
  const saved = vi.mocked(api.saveNavLayout).mock.calls[0][0]!
  expect(saved.items[0]).toEqual({ type: 'page', id: '/' })
  expect(saved.items.find(x => x.id === group)).toMatchObject({ label: '交易工作台', children: [{ type: 'page', id: '/watchlist' }] })
  expect(saved.items.filter(x => x.id === '/watchlist')).toHaveLength(0)
  expect(vi.mocked(api.saveNavLayout).mock.calls[0][1]).toEqual(['/data'])
})

it.each([false, true])('excludes fixed settings from editing and saving old layouts (nested: %s)', async nested => {
  const settings = { type: 'page' as const, id: '/settings' }
  const layout: NavLayout = { v: 1, items: [
    { type: 'page', id: '/' },
    { type: 'group', id: 'group:tools', label: '工具', children: [
      { type: 'page', id: '/watchlist' }, ...(nested ? [settings] : []),
    ] },
    ...(nested ? [] : [settings]),
  ] }
  client.setQueryData(QK.preferences, { nav_layout: layout, nav_hidden: ['/settings'], nav_order: [] })
  await mount()
  expect(host.querySelector('[data-nav-id="/settings"]')).toBeNull()
  expect(host.querySelector('select[aria-label="移动设置到"]')).toBeNull()
  await createGroup(); await click('保存布局')
  const [saved, hidden] = vi.mocked(api.saveNavLayout).mock.calls[0]
  expect(saved?.items.flatMap(node => node.type === 'group' ? node.children : [node]).map(node => node.id)).not.toContain('/settings')
  expect(hidden).not.toContain('/settings')
})

it('creates the category directly below home and focuses it instead of appending it offscreen', async () => {
  await mount()
  const group = await createGroup()
  expect([...host.querySelectorAll<HTMLElement>('[data-nav-id]')].slice(0, 2).map(x => x.dataset.navId))
    .toEqual(['/', group])
  expect(document.activeElement).toBe(host.querySelector('input[aria-label="分类名称：交易工作台"]'))
})

it('keeps a flat layout after dissolving the last group without deleting child pages', async () => {
  await mount()
  await click('恢复平铺')
  const group = await createGroup(); await moveWatchlist(group)
  await act(async () => host.querySelector<HTMLButtonElement>('button[aria-label="解散交易工作台"]')!.click())
  await click('保存布局')
  const saved = vi.mocked(api.saveNavLayout).mock.calls[0][0]!
  expect(saved.items).toContainEqual({ type: 'page', id: '/factors', keep_top_level: true })
  expect(saved.items.some(x => x.type === 'group')).toBe(false)
  expect(saved.items.some(x => x.id === '/watchlist')).toBe(true)
})

it('retains the draft after a failed save and permits retry', async () => {
  vi.mocked(api.saveNavLayout).mockRejectedValueOnce(new Error('保存失败，请重试'))
  await mount(); const group = await createGroup(); await moveWatchlist(group)
  await click('保存布局')
  expect(host.querySelector('[role=alert]')?.textContent).toContain('保存失败')
  expect(host.querySelector<HTMLInputElement>('input[aria-label="分类名称：交易工作台"]')?.value).toBe('交易工作台')
  await click('保存布局')
  expect(api.saveNavLayout).toHaveBeenCalledTimes(2)
})

it('preserves unavailable plugin references when saving unrelated changes', async () => {
  const layout: NavLayout = { v: 1, items: [{ type: 'page', id: '/' },
    { type: 'group', id: 'group:offline', label: '外部研究', children: [{ type: 'page', id: '/offline' }] }] }
  client.setQueryData(QK.preferences, { nav_layout: layout, nav_hidden: [], nav_order: [] })
  await mount()
  expect(host.textContent).toContain('页面暂不可用，归属已保留')
  await createGroup(); await click('保存布局')
  expect(vi.mocked(api.saveNavLayout).mock.calls[0][0]?.items).toContainEqual(layout.items[1])
})

it('removes only a selected unavailable page and its hidden flag alongside other draft changes', async () => {
  const id = '/custom/big-order'
  client.setQueryData(QK.preferences, { nav_layout: null, nav_order: ['/', id, '/offline'], nav_hidden: [id, '/offline'] })
  const deleteSource = vi.spyOn(api, 'pageAdminDeleteSourceExtension')
  const uninstall = vi.spyOn(api, 'extPagesDelete')
  await mount()
  const group = await createGroup()
  await moveWatchlist(group)
  expect(host.querySelector('[data-nav-id="/watchlist"] button[aria-label^="移除记录"]')).toBeNull()
  await act(async () => host.querySelector<HTMLButtonElement>(`[aria-label="移除记录 ${id}"]`)!.click())
  expect(host.textContent).toContain('待移除，保存布局后生效')
  expect(host.textContent).toContain('待移除 1 条菜单记录')
  expect(api.saveNavLayout).not.toHaveBeenCalled()
  await click('撤销移除')
  expect(host.textContent).not.toContain('待移除')
  expect(host.querySelector<HTMLSelectElement>('[aria-label="移动自选到"]')?.value).toBe(group)
  expect(host.querySelector(`[aria-label="显示${id}"]`)).not.toBeNull()
  await act(async () => host.querySelector<HTMLButtonElement>(`[aria-label="移除记录 ${id}"]`)!.click())
  await click('保存布局')
  const [saved, hidden] = vi.mocked(api.saveNavLayout).mock.calls[0]
  expect(saved?.items.flatMap(navPageIds)).not.toContain(id)
  expect(saved?.items.flatMap(navPageIds)).toContain('/offline')
  expect(saved?.items.find(x => x.id === group)).toMatchObject({ children: [{ type: 'page', id: '/watchlist' }] })
  expect(hidden).toEqual(['/offline'])
  expect(deleteSource).not.toHaveBeenCalled()
  expect(uninstall).not.toHaveBeenCalled()
})

it('can undo removal of a grouped page or retry after a failure without deleting its empty group', async () => {
  const group = { type: 'group', id: 'group:tools', label: '工具', children: [{ type: 'page', id: '/custom/big-order' }] }
  client.setQueryData(QK.preferences, { nav_layout: { v: 1, items: [group] }, nav_hidden: [] })
  vi.mocked(api.saveNavLayout).mockRejectedValueOnce(new Error('保存失败，请重试'))
  await mount()
  await click('移除记录')
  await click('撤销修改')
  expect(host.textContent).not.toContain('待移除')
  await click('移除记录')
  await click('保存布局')
  expect(host.querySelector('[role=alert]')?.textContent).toContain('保存失败')
  expect(host.textContent).toContain('待移除')
  await click('保存布局')
  expect(vi.mocked(api.saveNavLayout).mock.calls[1][0]?.items).toContainEqual({ ...group, children: [] })
})

it('preserves a missing page if it registers again before save, even when disabled', async () => {
  const id = '/analysis/auction'
  client.setQueryData(QK.preferences, { nav_layout: null, nav_order: ['auction'], nav_hidden: ['auction'] })
  await mount()
  await click('移除记录')
  await act(async () => {
    client.setQueryData(QK.analysisMenus, { items: [{ id: 'auction', label: '竞价', visible: false }] })
    await new Promise(resolve => setTimeout(resolve, 0))
  })
  expect(host.textContent).toContain('页面已停用')
  expect(host.querySelector('button[aria-label^="移除记录"]')).toBeNull()
  await createGroup(); await click('保存布局')
  const [saved, hidden] = vi.mocked(api.saveNavLayout).mock.calls[0]
  expect(saved?.items.flatMap(navPageIds)).toContain(id)
  expect(hidden).toEqual([id])
})

it('creates groups on HTTP installations without crypto.randomUUID', async () => {
  vi.stubGlobal('crypto', {})
  await mount()
  expect(await createGroup()).toMatch(/^group:[a-zA-Z0-9_-]+$/)
})
