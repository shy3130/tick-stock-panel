import { useMemo } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api, type ScreenerResult } from '@/lib/api'
import { QK } from '@/lib/queryKeys'

export type ProjectedResult = ScreenerResult & { requestedExt: string }

// 已展示的结果更换方案、取盘时刻或过滤字段时，只补差集。日线缓存有自己的明细查询。
export function useResultExt(
  base: ProjectedResult | null, asset: string, requested: string, hasCachedDetail: boolean,
) {
  const missing = useMemo(() => {
    if (!base?.rows.length || !requested || base.requestedExt === requested) return ''
    const available = new Set(base.requestedExt.split(','))
    return requested.split(',').filter(token => !available.has(token)).join(',')
  }, [base, requested])
  const symbols = useMemo(() => missing && !hasCachedDetail && base
    ? [...new Set(base.rows.map(row => String(row.symbol)))].sort() : [], [base, missing, hasCachedDetail])
  const projection = useQuery({
    queryKey: QK.screenerResultExt(asset, base?.strategy ?? '', base?.as_of ?? '', missing, symbols),
    queryFn: () => api.screenerResultExt(symbols, base!.as_of, missing),
    enabled: symbols.length > 0,
    staleTime: 30_000,
    retry: false,
  })
  const result = useMemo(() => {
    if (!base || !missing) return base
    // 同一字段不同取盘时刻共用输出键，等待时不能展示上一个时刻的值。
    const keys = missing.split(',').map(token => token.split('@')[0].replace('.', '__'))
    return {
      ...base,
      rows: base.rows.map(row => {
        const next = { ...row }
        for (const key of keys) delete next[key]
        return Object.assign(next, projection.data?.values[row.symbol])
      }),
    }
  }, [base, missing, projection.data])
  return { result, projection }
}
