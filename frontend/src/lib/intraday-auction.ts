/** 自选、策略和个股详情共用的集合竞价序列读取。
 *
 * 竞价价格、匹配量和未匹配量来自同一张时序扩展表。并行读取已配置的字段，按 symbol 合并。
 */
import { useMemo } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { isAuctionActive, type IntradayAuctionConfig } from '@/lib/list-columns'
import type { ColumnConfig } from '@/lib/list-columns'
import type { MiniIntradayAuctionSeries } from '@/components/stock-table/MiniIntraday'

export type AuctionSeriesMap = Record<string, MiniIntradayAuctionSeries>

/** 从可见的分时列取出生效的竞价字段配置。 */
export function getAuctionConfig(columns: ColumnConfig[]): IntradayAuctionConfig | null {
  const col = columns.find(c => c.source.type === 'builtin' && c.source.key === 'intraday' && c.visible)
  const cfg = col?.intradayConfig?.auction
  return cfg && isAuctionActive(cfg) ? cfg : null
}

export function useAuctionConfig(columns: ColumnConfig[]): IntradayAuctionConfig | null {
  return useMemo(() => getAuctionConfig(columns), [columns])
}

/** 拉取竞价点列。symbols 为当前列表标的；date 为空时取扩展表最新分区。 */
export function useAuctionSeriesQuery(
  cfg: IntradayAuctionConfig | null,
  symbols: string[],
  date?: string | null,
) {
  const symbolsKey = useMemo(() => [...new Set(symbols)].sort().join(','), [symbols])
  const cfgKey = cfg
    ? `${cfg.configId}:${cfg.priceField}:${cfg.matchField ?? ''}:${cfg.unmatchedField ?? ''}`
    : ''

  return useQuery({
    queryKey: QK.extSeries(`auction:intraday:${cfgKey}`, date, symbolsKey),
    queryFn: async () => {
      const c = cfg!
      const syms = symbolsKey ? symbolsKey.split(',') : []
      const [price, match, unmatched] = await Promise.all([
        // 竞价叠加始终需要逐盘点列, 不受表或其他列的默认显示周期影响。
        api.extDataSeries(c.configId!, c.priceField!, date ?? undefined, syms, undefined, 'intraday'),
        c.matchField
          ? api.extDataSeries(c.configId!, c.matchField, date ?? undefined, syms, undefined, 'intraday')
          : Promise.resolve(null),
        c.unmatchedField
          ? api.extDataSeries(c.configId!, c.unmatchedField, date ?? undefined, syms, undefined, 'intraday')
          : Promise.resolve(null),
      ])
      const out: AuctionSeriesMap = {}
      for (const [sym, points] of Object.entries(price.items ?? {})) {
        const entry: MiniIntradayAuctionSeries = { price: points }
        const m = match?.items?.[sym]
        if (m?.length) entry.match = m
        const u = unmatched?.items?.[sym]
        if (u?.length) entry.unmatched = u
        out[sym] = entry
      }
      return out
    },
    enabled: !!cfg && symbolsKey.length > 0,
    staleTime: 5 * 60_000,
    placeholderData: (prev, query) => query?.queryKey[1] === `auction:intraday:${cfgKey}`
      && query.queryKey[2] === (date ?? '') ? prev : undefined,
  })
}

export function useAuctionSeries(cfg: IntradayAuctionConfig | null, symbols: string[], date?: string | null): AuctionSeriesMap {
  const query = useAuctionSeriesQuery(cfg, symbols, date)
  return cfg ? (query.data ?? {}) : {}
}
