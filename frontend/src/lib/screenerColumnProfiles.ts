import { queryOptions } from '@tanstack/react-query'
import { api } from './api'
import { QK } from './queryKeys'
import { storage } from './storage'
import { mergeColumns, serializeColumns, SCREENER_BUILTIN_COLUMNS, type ColumnConfig } from './screener-columns'

export interface ColumnProfile {
  id: string
  name: string
  columns: ColumnConfig[]
}

export interface ScreenerColumnProfiles {
  revision: string
  columns: ColumnConfig[] | null
  profiles: ColumnProfile[]
  bindings: Record<string, string>
}

export const DEFAULT_PROFILE_NAME = '全局默认'

export function localDefaultColumns() {
  return storage.screenerResultColumns.get([]) as ColumnConfig[]
}

export const columnProfilesQuery = queryOptions({
  queryKey: QK.screenerColumnProfiles,
  queryFn: async () => {
    const data = await api.screenerColumnProfiles()
    const columns = data.columns?.length ? data.columns : localDefaultColumns()
    if (data.columns?.length) storage.screenerResultColumns.set(columns)
    return { ...data, columns }
  },
  retry: false,
  staleTime: Infinity,
  refetchOnMount: 'always',
})

/** 只合并用到的方案，切换共用方案的策略时复用相同的列。 */
export function createProfileResolver(data: ScreenerColumnProfiles) {
  const byId = new Map(data.profiles.map(p => [p.id, p]))
  const global = { id: '', name: DEFAULT_PROFILE_NAME, columns: data.columns ?? [] }
  const resolved = new Map<string, ColumnProfile>()
  return (strategy: string | null) => {
    const source = (strategy && byId.get(data.bindings[strategy])) || global
    let profile = resolved.get(source.id)
    if (!profile) {
      profile = { ...source, columns: mergeColumns(source.columns, SCREENER_BUILTIN_COLUMNS) }
      resolved.set(source.id, profile)
    }
    return profile
  }
}

/** 未绑定代表动态跟随全局。切换分组、归档或切换资产时保留暂时不可见的策略绑定。 */
export function bindStrategies(bindings: Record<string, string>, ids: string[], profileId: string) {
  const next = { ...bindings }
  for (const id of ids) {
    if (profileId) next[id] = profileId
    else delete next[id]
  }
  return next
}

export function deleteProfile(data: ScreenerColumnProfiles, id: string): ScreenerColumnProfiles {
  return {
    ...data,
    profiles: data.profiles.filter(p => p.id !== id),
    bindings: Object.fromEntries(Object.entries(data.bindings).filter(([, value]) => value !== id)),
  }
}

export function editProfileColumns(data: ScreenerColumnProfiles, id: string, next: ColumnConfig[]) {
  const columns = serializeColumns(next)
  return id
    ? { ...data, profiles: data.profiles.map(p => p.id === id ? { ...p, columns } : p) }
    : { ...data, columns }
}
