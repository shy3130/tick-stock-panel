/**
 * 表格排序 hook（三态：无 → 升序 → 降序 → 无）。
 *
 * 从自选页提炼，自选/策略列表共享。调用方提供 getSortValue 决定每列的排序标量。
 */
import { useCallback, useState } from 'react'
import type { ColumnConfig } from '@/lib/list-columns'
import { getSortValue as defaultGetSortValue } from '@/lib/stock-table'

export interface SortState {
  key: string   // 列 id
  dir: 'asc' | 'desc'
}

export function useTableSort<T>(getSortValue: (r: T, col: ColumnConfig) => any = defaultGetSortValue, scope = '') {
  // 不同方案可有相同列 ID、不同合成公式。按方案保留本次浏览的排序。
  const [sorts, setSorts] = useState(() => new Map<string, SortState>())
  const sort = sorts.get(scope) ?? null

  /** 点击表头：同列轮换 asc→desc→清除；不同列重置为 asc */
  const toggle = useCallback((colId: string) => {
    setSorts(previous => {
      const next = new Map(previous)
      const prev = previous.get(scope)
      if (prev?.key !== colId) next.set(scope, { key: colId, dir: 'asc' })
      else if (prev.dir === 'asc') next.set(scope, { key: colId, dir: 'desc' })
      else next.delete(scope)
      return next
    })
  }, [scope])

  /** 对行集合按当前 sort 排序（返回新数组）。无 sort 或列不存在时原样返回；
   *  取值为 null 的行排在最后。表头是否可点由 StockDataTable 控制。 */
  const sortRows = useCallback((rows: T[], columns: ColumnConfig[]): T[] => {
    if (!sort) return rows
    const col = columns.find(c => c.id === sort.key)
    if (!col) return rows
    const { dir } = sort
    return [...rows].sort((a, b) => {
      const va = getSortValue(a, col)
      const vb = getSortValue(b, col)
      if (va == null && vb == null) return 0
      if (va == null) return 1
      if (vb == null) return -1
      const na = typeof va === 'number' ? va : Number(va)
      const nb = typeof vb === 'number' ? vb : Number(vb)
      if (!Number.isNaN(na) && !Number.isNaN(nb)) {
        return dir === 'asc' ? na - nb : nb - na
      }
      const sa = String(va), sb = String(vb)
      return dir === 'asc' ? sa.localeCompare(sb) : sb.localeCompare(sa)
    })
  }, [sort, getSortValue])

  return { sort, toggle, sortRows }
}
