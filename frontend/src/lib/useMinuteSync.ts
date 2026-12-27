import { useCallback, useEffect, useMemo } from 'react'
import { useIsMutating, useMutation, useQueryClient } from '@tanstack/react-query'
import { api, ApiError } from './api'
import { QK } from './queryKeys'

type Target = { symbol: string; days?: number }

/** 同一次补齐会更新单日、多日和列表分时。切股后仍按原请求刷新缓存。 */
export function useMinuteSync(symbol: string, days?: number, auto = false) {
  const client = useQueryClient()
  const mutationKey = useMemo(() => ['sync-minute', symbol, days] as const, [symbol, days])
  // 切走再切回来时，组件已不再观察原来的 mutation，请求仍在缓存中运行。
  const isPending = useIsMutating({ mutationKey, exact: true }) > 0
  const { mutate, isIdle, error, variables } = useMutation({
    mutationKey,
    mutationFn: ({ symbol, days }: Target) => api.syncMinuteSingle(symbol, days),
    onSuccess: async (_, { symbol }) => {
      await Promise.all([
        client.invalidateQueries({ queryKey: ['kline-minute', symbol] }),
        client.invalidateQueries({ queryKey: ['kline-minute-range', symbol] }),
        client.resetQueries({ queryKey: QK.minuteBatch() }),
      ])
    },
    // 网络或服务端故障自动重试一次，参数、权限及限流错误不立即重发。
    retry: (count, error) => auto && count === 0
      && !(error instanceof ApiError && error.status >= 400 && error.status < 500),
    retryDelay: 0,
  })

  const sync = useCallback(() => {
    if (!symbol || client.isMutating({ mutationKey, exact: true })) return
    mutate({ symbol, days })
  }, [symbol, days, client, mutate, mutationKey])

  useEffect(() => {
    if (auto && isIdle) sync()
  }, [auto, isIdle, sync])

  const current = variables?.symbol === symbol && variables.days === days
  return { sync, isPending, error: current && !isPending ? error : null }
}
