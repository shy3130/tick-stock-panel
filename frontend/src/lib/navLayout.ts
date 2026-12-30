import { compareByDefaultNav, defaultNavIndex } from './navOrder'

export type NavPage = { type: 'page'; id: string; keep_top_level?: true }
export type NavGroup = { type: 'group'; id: string; label: string; children: NavPage[] }
export type NavNode = NavPage | NavGroup
export type NavLayout = { v: 1; items: NavNode[] }
type NavSource = { id: string; extensionId?: string }

export const canonicalNavId = (id: string) => id.startsWith('/') ? id : `/analysis/${id}`
export const navPageIds = (node: NavNode) => node.type === 'group' ? node.children.map(x => x.id) : [node.id]

export const DEFAULT_NAV_GROUPS = {
  market: {
    id: 'group:default-market', label: '行情',
    paths: ['/indices', '/regime', '/concept-analysis', '/industry-analysis', '/limit-ladder'],
  },
  research: {
    id: 'group:default-research', label: '研究',
    paths: ['/stock-analysis', '/financials', '/factors', '/signals', '/research/engines'],
  },
  trading: {
    id: 'group:default-trading', label: '监控',
    paths: ['/monitor', '/abnormal', '/lots', '/paper', '/review'],
  },
} as const

const GROUPED_PATHS = new Set<string>(Object.values(DEFAULT_NAV_GROUPS).flatMap(group => group.paths))
const DEFAULT_GROUPED_ORDER = ['/', '/watchlist', '/screener', '/backtest', ...GROUPED_PATHS, '/data']

/** 只归类未指定归属的顶层页面。新分类放在首个成员的位置，已有分类内的页面不移动。 */
function groupOrderedPages(nodes: NavNode[], registered: readonly NavSource[], hidden: readonly string[] = []): NavLayout {
  const existing = nodes.filter(node => node.type === 'group')
  // 页面卸载后可能由其他来源复用路径，不能只看路由或 EXT 标签。
  const eligible = new Set(registered.filter(x => !x.extensionId || x.extensionId.startsWith('official.')).map(x => x.id))
  // 已隐藏的页面留在原位置。分组内的页面也不参与自动归类。
  for (const id of hidden) eligible.delete(canonicalNavId(id))
  const byPath = new Map<string, NavGroup>()
  for (const { id, label, paths } of Object.values(DEFAULT_NAV_GROUPS)) {
    // 优先复用排在最前的同名组。默认组已改名且没有同名组时，保留用户的改名选择。
    const saved = existing.find(group => group.label.trim() === label)
    if (!saved && existing.some(group => group.id === id)) continue
    const group: NavGroup = saved ?? { type: 'group', id, label, children: [] }
    for (const path of paths) if (eligible.has(path)) byPath.set(path, group)
  }
  const items: NavNode[] = []
  for (const node of nodes) {
    if (node.type === 'group' || node.keep_top_level) {
      items.push(node)
      continue
    }
    const group = byPath.get(node.id)
    if (!group) {
      items.push(node)
      continue
    }
    if (!group.children.length && !existing.includes(group)) items.push(group)
    group.children.push(node)
  }
  return { v: 1, items }
}

/** 没有旧排序或手动应用默认分组时才重排。其他扩展、离线记录按原顺序追加。 */
export function defaultNavLayout(entries: readonly NavSource[], registered = entries): NavLayout {
  const remaining = new Set(entries.map(entry => entry.id))
  remaining.add('/')
  remaining.delete('/settings')
  const ordered = DEFAULT_GROUPED_ORDER.filter(id => remaining.delete(id))
  return groupOrderedPages([...ordered, ...remaining].map(id => ({ type: 'page', id })), registered)
}

/** 保留离线插件引用，先补齐排序和归属，最后由 visibleNavLayout 过滤显隐。 */
export function resolveNavLayout(
  layout: NavLayout | null | undefined, entries: readonly NavSource[], legacyOrder: readonly string[] = [],
  hidden: readonly string[] = [],
): NavLayout {
  if (!layout && !legacyOrder.length) return defaultNavLayout(entries)

  // 设置由侧栏底部固定入口承载，兼容忽略旧布局里的可移动引用。
  const seen = new Set<string>(['/', '/settings'])
  const items: NavNode[] = []
  if (layout?.v === 1 && Array.isArray(layout.items)) {
    for (const node of layout.items) {
      if (node.type === 'group') {
        const children = node.children.filter(x => {
          if (seen.has(x.id)) return false
          seen.add(x.id)
          return true
        }).map(x => ({ ...x }))
        items.push({ ...node, children })
      } else if (!seen.has(node.id)) {
        seen.add(node.id)
        items.push({ ...node })
      }
    }
  } else {
    for (const raw of legacyOrder) {
      const id = canonicalNavId(raw)
      if (seen.has(id)) continue
      seen.add(id)
      items.push({ type: 'page', id })
    }
  }
  const missing = entries.filter(x => !seen.has(x.id)).sort((a, b) => compareByDefaultNav(a.id, b.id))
  for (const entry of missing) {
    if (seen.has(entry.id)) continue
    const node: NavPage = { type: 'page', id: entry.id }
    // 已保存布局时先在末尾补齐，旧排序沿用默认位置补齐规则。
    const di = defaultNavIndex(entry.id)
    let anchor = -1
    if (!layout && Number.isFinite(di)) {
      for (let i = di - 1; i >= 0 && anchor < 0; i--) {
        anchor = items.findIndex(x => x.type === 'page' && defaultNavIndex(x.id) === i)
      }
    }
    if (anchor >= 0) items.splice(anchor + 1, 0, node)
    else items.push(node)
    seen.add(entry.id)
  }
  items.unshift({ type: 'page', id: '/' })
  return groupOrderedPages(items, entries, hidden)
}

export function visibleNavLayout(
  layout: NavLayout, entries: readonly { id: string; visible?: boolean }[], hidden: readonly string[],
): NavLayout {
  const hiddenIds = new Set(hidden.map(canonicalNavId))
  hiddenIds.delete('/')
  const visibleIds = new Set(entries.filter(x => x.visible !== false && !hiddenIds.has(x.id)).map(x => x.id))
  const items: NavNode[] = []
  for (const node of layout.items) {
    if (node.type === 'page') {
      if (visibleIds.has(node.id)) items.push(node)
    } else {
      const children = node.children.filter(x => visibleIds.has(x.id))
      if (children.length || node.children.length === 0) items.push({ ...node, children })
    }
  }
  return { v: 1, items }
}

/** 只移除指定页面的布局记录，保留分类（包括空分类）及其他页面顺序。 */
export function removeNavPages(layout: NavLayout, ids: ReadonlySet<string>): NavLayout {
  const remove = (id: string) => id !== '/' && ids.has(id)
  const items = layout.items.flatMap<NavNode>(node => node.type === 'group'
    ? [{ ...node, children: node.children.filter(x => !remove(x.id)) }]
    : remove(node.id) ? [] : [node])
  return { ...layout, items }
}

/** 用户主动移回顶层时记录到页面上，不妨碍其他页面继续自动归类。 */
function keepTopLevel(page: NavPage): NavPage {
  return GROUPED_PATHS.has(page.id) ? { ...page, keep_top_level: true } : page
}

export function moveNavPage(layout: NavLayout, id: string, groupId: string | null, beforeId?: string): NavLayout {
  if (id === '/' || !layout.items.some(x => navPageIds(x).includes(id))) return layout
  if (groupId !== null && !layout.items.some(x => x.type === 'group' && x.id === groupId)) return layout
  const { items } = removeNavPages(layout, new Set([id]))
  const page: NavPage = { type: 'page', id }
  if (groupId === null) {
    const index = beforeId ? items.findIndex(x => x.id === beforeId) : -1
    items.splice(index > 0 ? index : items.length, 0, keepTopLevel(page))
  } else {
    const group = items.find(x => x.type === 'group' && x.id === groupId) as NavGroup
    const index = beforeId ? group.children.findIndex(x => x.id === beforeId) : -1
    group.children.splice(index >= 0 ? index : group.children.length, 0, page)
  }
  return { v: 1, items }
}

/** null 表示恢复全部平铺。解散最后一个分类时也保留原顶层页面的位置。 */
export function dissolveNavGroup(layout: NavLayout, id: string | null): NavLayout {
  const flattenAll = id === null || !layout.items.some(node => node.type === 'group' && node.id !== id)
  const items = layout.items.flatMap<NavNode>(node => {
    if (node.type === 'page') return [flattenAll ? keepTopLevel(node) : node]
    return flattenAll || node.id === id ? node.children.map(keepTopLevel) : [node]
  })
  return { v: 1, items }
}
