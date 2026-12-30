import { describe, expect, it } from 'vitest'
import { dissolveNavGroup, moveNavPage, navPageIds, resolveNavLayout, visibleNavLayout, type NavLayout } from './navLayout'
import { DEFAULT_NAV_PATHS, EXT_DOMAIN_PAGE_PATHS } from './navOrder'

const entries = ['/', '/watchlist', '/screener', '/analysis/auction'].map(id => ({ id, visible: true }))
const layout: NavLayout = { v: 1, items: [
  { type: 'page', id: '/' },
  { type: 'group', id: 'group:research', label: '研究分析', children: [
    { type: 'page', id: '/analysis/auction' }, { type: 'page', id: '/company/offline' },
  ] },
  { type: 'page', id: '/watchlist' }, { type: 'page', id: '/screener' },
] }

describe('nav layout', () => {
  const standard = [...DEFAULT_NAV_PATHS, '/research/engines'].map(id => ({ id }))

  it('groups the 20 standard pages into eight top-level entries when no order or layout was saved', () => {
    const result = resolveNavLayout(null, standard.toReversed(), [])
    expect(result.items.map(x => x.type === 'group' ? x.label : x.id)).toEqual([
      '/', '/watchlist', '/screener', '/backtest', '行情', '研究', '监控', '/data',
    ])
    expect(result.items.filter(x => x.type === 'group').map(navPageIds)).toEqual([
      ['/indices', '/regime', '/concept-analysis', '/industry-analysis', '/limit-ladder'],
      ['/stock-analysis', '/financials', '/factors', '/signals', '/research/engines'],
      ['/monitor', '/abnormal', '/lots', '/paper', '/review'],
    ])
    expect(result.items.flatMap(navPageIds).sort()).toEqual(standard.map(x => x.id).sort())
    expect(resolveNavLayout(undefined, standard)).toEqual(result)
    expect(resolveNavLayout(result, standard)).toEqual(result)
  })

  it('respects hidden pages and omits groups with no visible children from the sidebar', () => {
    const result = resolveNavLayout(null, standard)
    const visible = visibleNavLayout(result, standard, EXT_DOMAIN_PAGE_PATHS)
    expect(visible.items.map(x => x.type === 'group' ? x.label : x.id)).not.toContain('监控')
    expect(visible.items.flatMap(navPageIds)).toEqual([
      '/', '/watchlist', '/screener', '/backtest', '/indices', '/regime', '/factors', '/research/engines', '/data',
    ])
    expect(result.items.flatMap(navPageIds)).toContain('/monitor')
  })

  it('skips missing groups and leaves extra menus at the top level in registration order', () => {
    const result = resolveNavLayout(null, [...entries, { id: '/extra' }, { id: '/settings' }, ...entries])
    expect(result.items.map(x => x.id)).toEqual(['/', '/watchlist', '/screener', '/analysis/auction', '/extra'])
  })

  it('does not take an unregistered page or a third-party replacement for a built-in extension', () => {
    const pages = [{ id: '/' }, { id: '/paper', extensionId: 'custom.paper' }, { id: '/monitor', extensionId: 'official.monitor' }]
    const result = resolveNavLayout(null, pages, ['/', '/paper', '/review', '/monitor'])
    expect(result.items.map(x => x.id)).toEqual(['/', '/paper', '/review', 'group:default-trading'])
    expect(navPageIds(result.items[3])).toEqual(['/monitor'])
    const restored = resolveNavLayout(result, [...pages, { id: '/review', extensionId: 'official.review' }])
    expect(navPageIds(restored.items[2])).toEqual(['/monitor', '/review'])
    expect(navPageIds(result.items[3])).toEqual(['/monitor'])
  })

  it('groups a legacy order at the first member and keeps both top-level and child order', () => {
    const ids = ['/', '/paper', '/addon', '/regime', '/watchlist', '/monitor', '/indices', '/factors']
    const pages = ids.map(id => ({ id }))
    const result = resolveNavLayout(null, pages, [...ids, '/offline', '/paper', '/settings'])
    expect(result.items.map(x => x.type === 'group' ? x.label : x.id))
      .toEqual(['/', '监控', '/addon', '行情', '/watchlist', '研究', '/offline'])
    expect(result.items.filter(x => x.type === 'group').map(navPageIds))
      .toEqual([['/paper', '/monitor'], ['/regime', '/indices'], ['/factors']])
    const visible = visibleNavLayout(result, pages, ['/monitor', '/indices', '/regime'])
    expect(visible.items.flatMap(navPageIds)).toEqual(['/', '/paper', '/addon', '/watchlist', '/factors'])
    expect(resolveNavLayout(result, pages, ids)).toEqual(result)
  })

  it('groups an old pages-only layout but keeps an explicit flat choice on reload', () => {
    const ids = ['/', '/review', '/watchlist', '/monitor', '/signals', '/addon']
    const flat: NavLayout = { v: 1, items: ids.map(id => ({ type: 'page', id })) }
    const upgraded = resolveNavLayout(flat, flat.items, ['/signals', '/monitor'])
    expect(upgraded.items.map(x => x.type === 'group' ? x.label : x.id))
      .toEqual(['/', '监控', '/watchlist', '研究', '/addon'])
    expect(upgraded.items[1]).toMatchObject({ children: [flat.items[1], flat.items[3]] })
    expect(flat.items.map(x => x.id)).toEqual(ids)
    const explicit = dissolveNavGroup(upgraded, null)
    expect(resolveNavLayout(explicit, flat.items, ids)).toEqual(explicit)
    const reordered = moveNavPage(explicit, '/signals', null, '/watchlist')
    expect(resolveNavLayout(reordered, flat.items, ids).items.map(x => x.id))
      .toEqual(['/', '/review', '/monitor', '/signals', '/watchlist', '/addon'])
  })

  it('groups unassigned indices, factors and official extensions in a mixed layout', () => {
    const saved: NavLayout = { v: 1, items: [
      { type: 'page', id: '/' },
      { type: 'group', id: 'group:mine', label: '我的工作台', children: [
        { type: 'page', id: '/paper' }, { type: 'page', id: '/signals' }, { type: 'page', id: '/offline' },
      ] },
      { type: 'page', id: '/addon' }, { type: 'page', id: '/indices' }, { type: 'page', id: '/factors' },
      { type: 'page', id: '/review' },
    ] }
    const pages = [...standard, { id: '/addon' }, { id: '/analysis/custom' }]
    const original = structuredClone(saved)
    const result = resolveNavLayout(saved, pages, ['/paper', '/indices'])
    expect(result.items.slice(0, 3)).toEqual(original.items.slice(0, 3))
    const grouped = result.items.filter(x => x.type === 'group').slice(1)
    expect(grouped.map(x => x.label)).toEqual(['行情', '研究', '监控'])
    expect(grouped[0].children[0].id).toBe('/indices')
    expect(grouped[1].children[0].id).toBe('/factors')
    expect(grouped.flatMap(navPageIds).sort()).toEqual([...EXT_DOMAIN_PAGE_PATHS, '/regime', '/research/engines', '/indices', '/factors']
      .filter(id => id !== '/paper' && id !== '/signals').sort())
    expect(result.items.at(-1)?.id).toBe('/analysis/custom')
    expect(result.items.flatMap(navPageIds).sort()).toEqual([...pages.map(x => x.id), '/offline'].sort())
    const visible = visibleNavLayout(result, pages, ['/signals', '/paper', '/monitor'])
    expect(visible.items.some(x => x.id === 'group:mine')).toBe(false)
    expect(visible.items.flatMap(navPageIds)).not.toContain('/monitor')
    expect(resolveNavLayout(result, pages)).toEqual(result)
    expect(saved).toEqual(original)
  })

  it.each([
    ['/indices', '/factors', '研究'],
    ['/factors', '/indices', '行情'],
  ])('keeps manually grouped %s and only groups the other page', (manual, unassigned, label) => {
    const saved: NavLayout = { v: 1, items: [
      { type: 'page', id: '/' },
      { type: 'group', id: 'group:mine', label: '常用', children: [{ type: 'page', id: manual }] },
      { type: 'page', id: unassigned },
    ] }
    const pages = ['/', manual, unassigned].map(id => ({ id }))
    const result = resolveNavLayout(saved, pages)
    expect(result.items[1]).toEqual(saved.items[1])
    expect(result.items[2]).toMatchObject({ type: 'group', label, children: [saved.items[2]] })
    expect(result.items.flatMap(navPageIds)).toEqual(['/', manual, unassigned])
    expect(visibleNavLayout(result, pages, [unassigned]).items).toEqual(saved.items.slice(0, 2))
    const moved = moveNavPage(result, unassigned, null)
    expect(resolveNavLayout(moved, pages)).toEqual(moved)
  })

  it('uses an empty matching user group without recreating a renamed default group', () => {
    const saved: NavLayout = { v: 1, items: [
      { type: 'page', id: '/' },
      { type: 'group', id: 'group:mine', label: '监控', children: [] },
      { type: 'group', id: 'group:default-market', label: '自定义', children: [{ type: 'page', id: '/offline' }] },
    ] }
    const result = resolveNavLayout(saved, standard)
    expect(result.items[1]).toMatchObject({ id: 'group:mine', label: '监控' })
    expect(navPageIds(result.items[1])).toEqual(['/monitor', '/abnormal', '/lots', '/paper', '/review'])
    expect(result.items[2]).toEqual(saved.items[2])
    expect(result.items.filter(x => x.type === 'group').map(x => x.label)).toEqual(['监控', '自定义', '研究'])
    expect(result.items.map(x => x.id)).toContain('/regime')
  })

  it('appends to the first matching group, keeping its position, existing children and hidden pages', () => {
    const saved: NavLayout = { v: 1, items: [
      { type: 'page', id: '/' },
      { type: 'page', id: '/regime' },
      { type: 'group', id: 'group:elsewhere', label: '常用', children: [{ type: 'page', id: '/limit-ladder' }] },
      { type: 'page', id: '/concept-analysis' },
      { type: 'group', id: 'group:mine', label: '行情', children: [
        { type: 'page', id: '/watchlist' }, { type: 'page', id: '/industry-analysis' },
      ] },
      { type: 'group', id: 'group:second', label: '行情', children: [] },
      { type: 'page', id: '/indices' },
    ] }
    const original = structuredClone(saved)
    const pages = saved.items.flatMap(navPageIds).map(id => ({ id }))
    const hidden = ['/concept-analysis', '/industry-analysis']
    const result = resolveNavLayout(saved, pages, [], hidden)
    expect(result.items.map(x => x.id)).toEqual(['/', 'group:elsewhere', '/concept-analysis', 'group:mine', 'group:second'])
    expect(navPageIds(result.items[3])).toEqual(['/watchlist', '/industry-analysis', '/regime', '/indices'])
    expect(result.items[1]).toEqual(original.items[2])
    expect(result.items[4]).toEqual(original.items[5])
    expect(visibleNavLayout(result, pages, hidden).items.flatMap(navPageIds))
      .toEqual(['/', '/limit-ladder', '/watchlist', '/regime', '/indices'])
    expect(resolveNavLayout(result, pages, [], hidden)).toEqual(result)
    expect(saved).toEqual(original)
  })

  it('uses a same-name group even when the original default ID was renamed', () => {
    const saved: NavLayout = { v: 1, items: [
      { type: 'page', id: '/' },
      { type: 'group', id: 'group:default-research', label: '归档', children: [{ type: 'page', id: '/signals' }] },
      { type: 'group', id: 'group:custom', label: '研究', children: [] },
    ] }
    const result = resolveNavLayout(saved, ['/', '/signals', '/factors'].map(id => ({ id })))
    expect(result.items[1]).toEqual(saved.items[1])
    expect(result.items[2]).toEqual({ type: 'group', id: 'group:custom', label: '研究', children: [{ type: 'page', id: '/factors' }] })
    expect(result.items).toHaveLength(3)
  })

  it('preserves an explicit top-level move and a dissolved category while grouping newly added EXT pages', () => {
    const pages = standard.filter(x => x.id !== '/research/engines')
    const saved = resolveNavLayout(null, pages)
    const moved = moveNavPage(saved, '/signals', null)
    const dissolved = dissolveNavGroup(moved, 'group:default-trading')
    const result = resolveNavLayout(dissolved, standard)
    expect(result.items.map(x => x.id)).toEqual(expect.arrayContaining(['/signals', '/monitor', '/review']))
    const research = result.items.filter(x => x.id === 'group:default-research')
    expect(research).toHaveLength(1)
    expect(navPageIds(research[0])).toEqual(['/stock-analysis', '/financials', '/factors', '/research/engines'])
    expect(saved.items.flatMap(navPageIds)).not.toContain('/research/engines')
    const movedBack = moveNavPage(result, '/signals', 'group:default-research')
    expect(movedBack.items.find(x => x.id === 'group:default-research')).toMatchObject({
      children: expect.arrayContaining([{ type: 'page', id: '/signals' }]),
    })
  })

  it('normalizes legacy analysis IDs, deduplicates, and pins home', () => {
    const result = resolveNavLayout(null, entries, ['auction', '/watchlist', 'auction', '/', '/settings'])
    expect(result.items.map(x => x.id)).toEqual(['/', '/analysis/auction', '/watchlist', '/screener'])
  })
  it.each([false, true])('omits fixed settings from saved layouts (nested: %s) while retaining other pages', nested => {
    const settings = { type: 'page' as const, id: '/settings' }
    const saved: NavLayout = { v: 1, items: [
      { type: 'page', id: '/' },
      { type: 'group', id: 'group:tools', label: '工具', children: [
        { type: 'page', id: '/offline' }, ...(nested ? [settings] : []),
      ] },
      ...(nested ? [] : [settings]),
      { type: 'page', id: '/watchlist' },
    ] }
    const result = resolveNavLayout(saved, [...entries, { id: '/settings', visible: true }])
    expect(result.items.flatMap(navPageIds)).not.toContain('/settings')
    expect(result.items[1]).toEqual({ type: 'group', id: 'group:tools', label: '工具', children: [{ type: 'page', id: '/offline' }] })
    expect(result.items[2]).toEqual({ type: 'page', id: '/watchlist' })
  })
  it('keeps unavailable references in storage and appends new plugins at root', () => {
    const result = resolveNavLayout(layout, [...entries, { id: '/new', visible: true }])
    expect(result.items.at(-1)?.id).toBe('/new')
    expect(result.items[1]).toEqual(layout.items[1])
    expect(visibleNavLayout(result, entries, []).items[1]).toEqual({
      type: 'group', id: 'group:research', label: '研究分析', children: [{ type: 'page', id: '/analysis/auction' }],
    })
  })
  it('retains unavailable paths while upgrading a legacy flat order', () => {
    expect(resolveNavLayout(null, entries, ['/offline', '/watchlist']).items).toContainEqual({ type: 'page', id: '/offline' })
  })
  it('hides groups whose pages are hidden/unavailable, respects legacy hidden IDs, and keeps home visible', () => {
    expect(visibleNavLayout(layout, entries, ['auction', '/']).items.map(x => x.id))
      .toEqual(['/', '/watchlist', '/screener'])
  })
  it('keeps a newly created empty category visible in its saved position', () => {
    const empty: NavLayout = { v: 1, items: [{ type: 'page', id: '/' },
      { type: 'group', id: 'group:new', label: '新分类', children: [] }, { type: 'page', id: '/watchlist' }] }
    expect(visibleNavLayout(empty, entries, []).items).toEqual(empty.items)
  })
  it('moves pages between groups/root without duplicates, preserving other entries', () => {
    const moved = moveNavPage(layout, '/watchlist', 'group:research')
    expect(moved.items.some(x => x.id === '/watchlist')).toBe(false)
    expect(moved.items[1]).toMatchObject({ children: [
      { type: 'page', id: '/analysis/auction' }, { type: 'page', id: '/company/offline' }, { type: 'page', id: '/watchlist' },
    ] })
    expect(moveNavPage(moved, '/watchlist', null).items.at(-1)?.id).toBe('/watchlist')
    expect(moveNavPage(layout, '/', 'group:research')).toEqual(layout)
    expect(moveNavPage(layout, '/watchlist', 'missing')).toEqual(layout)
  })
  it('dissolves a group at its original position without deleting its children', () => {
    expect(dissolveNavGroup(layout, 'group:research').items.map(x => x.id))
      .toEqual(['/', '/analysis/auction', '/company/offline', '/watchlist', '/screener'])
  })
})
