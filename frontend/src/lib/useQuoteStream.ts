import { useEffect, useRef, useCallback, useSyncExternalStore } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { SSE_INVALIDATE_PREFIXES, QK } from './queryKeys'
import { klineDailyLatestQueryOptions, mergeLatestKlineRow } from './kline'
import { getQueryConfig } from './useQueryConfig'
import { toast } from '@/components/Toast'
import { pushAlertToasts } from '@/components/AlertToast'
import { feedReviewEvent } from './reviewStore'
import { createEnrichedThrottler } from './enrichedInvalidateThrottle'
import { createRevisionTracker, retryDelay } from './refreshPolicy'
import type { KlineDailyResponse, StrategyAlertEvent } from './api'
import { useDataVersions } from './useDataVersions'

// ===== 全局 SSE 连接状态 (模块级 store, 仿 AlertToast.tsx 模式) =====
// 实时行情 SSE 断开时 UI 无感知 → 会漏掉策略告警。这里暴露连接状态,
// 供 Layout 顶部渲染徽标、连续失败 N 次后弹一次 toast。
export type QuoteStreamStatus = 'connected' | 'reconnecting' | 'disconnected'

let _streamStatus: QuoteStreamStatus = 'disconnected'
const _statusListeners = new Set<() => void>()

// 连续失败到达该阈值后弹一次 toast (只弹一次, 恢复后重置)
const FAILS_BEFORE_TOAST = 3
// 指数退避上限
const BACKOFF_CAP_MS = 60_000

function _emitStatus() {
  _statusListeners.forEach((fn) => fn())
}

function _setStatus(s: QuoteStreamStatus) {
  if (_streamStatus === s) return
  _streamStatus = s
  _emitStatus()
}

function _subscribeStatus(fn: () => void) {
  _statusListeners.add(fn)
  return () => {
    _statusListeners.delete(fn)
  }
}

function _getStatus() {
  return _streamStatus
}

/** React hook: 读取全局实时行情 SSE 连接状态 (供 Layout 徽标使用) */
export function useQuoteStreamStatus(): QuoteStreamStatus {
  return useSyncExternalStore(_subscribeStatus, _getStatus, () => 'disconnected' as const)
}

// ===== 焦点股票注册表 (个股对话框用) =====
// 个股对话框打开时注册当前 symbol, SSE quotes_updated 推送时只取当日最新行，
// 再原位更新该 symbol 的日K查询缓存，避免重复下载整段历史。
// 不加进 SSE_INVALIDATE_PREFIXES 全局列表 —— 避免回测弹窗等也每秒重拉。
export { setFocusSymbol, clearFocusSymbol } from './quote-focus'
import { focusSymbols } from './quote-focus'

/**
 * 全局 SSE hook: 监听后端行情更新推送 + 策略监控通知。
 *
 * - 行情更新 (quotes_updated): 根据 sseRefreshPages 配置过滤 invalidation
 * - 策略监控通知 (strategy_alert): 通过 onAlert 回调弹 toast
 *
 * 应在顶层 Layout 中调用一次。
 */
export function useQuoteStream(
  enabled: boolean,
  sseRefreshPages: Record<string, boolean> | undefined,
  onAlert?: (alerts: StrategyAlertEvent[]) => void,
) {
  useDataVersions()
  const qc = useQueryClient()
  const esRef = useRef<EventSource | null>(null)
  const retryRef = useRef<ReturnType<typeof setTimeout>>()
  const pagesRef = useRef(sseRefreshPages)
  pagesRef.current = sseRefreshPages
  // watchlist-enriched 单独节流 5s: SSE 每秒到达, 该前缀整表重拉代价最大
  const enrichedThrottlerRef = useRef(createEnrichedThrottler())
  const strategyThrottlerRef = useRef(createEnrichedThrottler(6000))

  const handleAlerts = useCallback((alerts: StrategyAlertEvent[]) => {
    // depth 系统接管通知: 单独处理, 不走 strategy 回调
    const depthAlerts = alerts.filter(a => a.source === 'depth')
    const strategyAlerts = alerts.filter(a => a.source !== 'depth')

    // depth 通知直接 toast(防刷屏: 后端已在状态切换时才推)
    for (const a of depthAlerts.slice(0, 1)) {
      toast(a.message, 'success')
    }

    // 监控告警: 用专用 AlertToast (整批只响一声, 每条都弹, 受 maxVisible 上限保护)
    if (strategyAlerts.length > 0) {
      // 有 onAlert 回调时走回调, 否则弹 AlertToast
      if (onAlert) {
        onAlert(strategyAlerts)
      }
      // 批量弹通知 (去掉了 slice(0,2) 截断, 让每只新命中都弹 toast; 声音整批只响一次)
      pushAlertToasts(strategyAlerts as any)
    }
  }, [onAlert])

  const enabledRef = useRef(enabled)
  enabledRef.current = enabled

  useEffect(() => {
    // SSE 始终连接 — 监控告警不依赖实时行情开关
    // (quotes_updated 行情刷新受 enabled 控制, strategy_alert 始终处理)

    // 连续失败计数 (用于指数退避 + 到阈值弹一次 toast)
    let failCount = 0
    let toastFired = false
    const revisions = createRevisionTracker()
    const refetchType = () => document.visibilityState === 'hidden' ? 'none' as const : 'active' as const
    let pendingStrategySummary = false
    const refreshStrategies = (includeSummary = true) => {
      // 行情和监控事件可能同轮到达；监控事件在节流窗口内仍要刷新摘要。
      pendingStrategySummary ||= includeSummary
      strategyThrottlerRef.current.fire(() => {
        const refreshSummary = pendingStrategySummary
        pendingStrategySummary = false
        if (!refreshSummary && !enabledRef.current) return
        void qc.invalidateQueries({
          queryKey: QK.screenerCachedPrefix,
          predicate: query => !query.meta?.historicalScreener
            && (refreshSummary || query.queryKey[1] !== QK.screenerCachedSummary[1]),
          refetchType: refetchType(),
        }, { cancelRefetch: false })
      })
    }

    // 分组 invalidation: watchlist-enriched 走 5s 节流 (整表 N 行×64 字段重拉,
    // 大自选时每秒一拍代价最大), 其余前缀立即。节流 leading 立即 + trailing 兜底。
    const invalidatePrefixes = (prefixes: readonly string[]) => {
      const immediate = prefixes.filter(p => p !== 'watchlist-enriched')
      if (immediate.length) {
        qc.invalidateQueries({
          refetchType: refetchType(),
          predicate: query =>
            immediate.some(prefix => String(query.queryKey[0]).startsWith(prefix)),
        })
      }
      if (prefixes.includes('watchlist-enriched')) {
        enrichedThrottlerRef.current.fire(() => {
          qc.invalidateQueries({
            refetchType: refetchType(),
            predicate: query =>
              String(query.queryKey[0]).startsWith('watchlist-enriched'),
          })
        })
      }
    }

    const connect = () => {
      _setStatus(failCount > 0 ? 'reconnecting' : _streamStatus)
      const es = new EventSource('/api/intraday/stream')
      esRef.current = es

      es.onopen = () => {
        // 连接成功: 重置退避与 toast 标记
        failCount = 0
        toastFired = false
        _setStatus('connected')
        // Reconnect may have missed a notification; read snapshots without creating work.
        invalidatePrefixes(SSE_INVALIDATE_PREFIXES.filter(p => pagesRef.current?.[p] !== false))
        refreshStrategies()
        void qc.invalidateQueries({ queryKey: QK.dataVersions })
      }

      // sse-starlette ping 心跳走 SSE comment，不会到达这里

      es.addEventListener('quotes_updated', (e: MessageEvent) => {
        if (!revisions.accept('quotes', e.data)) return
        // 实时行情未开启时不处理行情刷新
        if (!enabledRef.current) return
        // 根据用户配置过滤 invalidation
        const pages = pagesRef.current
        if (pages) {
          // 只 invalidate 开启的页面对应的 prefix
          const activePrefixes = SSE_INVALIDATE_PREFIXES.filter((p) => {
            // 'quote-status' 始终刷新 (全局状态)
            if (p === 'quote-status') return true
            // 兼容旧配置: 'watchlist' 拆成两个精确前缀后, 未单独设置时沿用旧 'watchlist' 开关
            if (
              (p === 'watchlist-quotes' || p === 'watchlist-enriched') &&
              pages[p] === undefined
            ) {
              return pages['watchlist'] !== false
            }
            return pages[p] !== false
          })
          invalidatePrefixes(activePrefixes)
        } else {
          // 无配置时全部刷新 (向后兼容)
          invalidatePrefixes(SSE_INVALIDATE_PREFIXES)
        }
        // 策略明细接口取同日最新报价，普通行情事件只需刷新明细。
        refreshStrategies(false)
        // 焦点股票日K增量刷新: 只取内存中的当日行并合并缓存尾部。
        if (document.visibilityState !== 'hidden') for (const symbol of focusSymbols()) {
          void qc.fetchQuery({ ...klineDailyLatestQueryOptions(symbol), staleTime: 0 })
            .then((latest) => {
              if (!focusSymbols().includes(symbol)) return
              const latestDate = latest.row ? String(latest.row.date).slice(0, 10) : ''
              const queries = qc.getQueryCache().findAll({ queryKey: ['kline', symbol] })
              for (const query of queries) {
                const start = String(query.queryKey[2] ?? '')
                const end = String(query.queryKey[3] ?? '')
                // 空串边界 = 滚动"最近 N 根"窗口 (无日期边界): 尾部合并总是适用,
                // 不得因 latestDate > '' 被跳过 — 否则这类看板收不到实时修补
                if (latestDate && ((start && latestDate < start) || (end && latestDate > end))) continue
                qc.setQueryData<KlineDailyResponse>(
                  query.queryKey,
                  current => mergeLatestKlineRow(current, latest),
                )
              }
            })
            .catch(() => {})
        }
      })

      es.addEventListener('strategy_results_updated', (e: MessageEvent) => {
        if (!revisions.accept('strategy', e.data)) return
        // 策略监控完成后只刷新策略结果缓存，不扩散到其他行情页面。
        refreshStrategies()
      })

      es.addEventListener('daily_integrity_updated', () => {
        qc.invalidateQueries({ queryKey: QK.dataIntegrity })
        qc.invalidateQueries({ queryKey: QK.dataStatus })
      })

      es.addEventListener('data_updated', () => {
        void qc.invalidateQueries({ queryKey: QK.dataVersions })
      })

      es.addEventListener('depth_updated', () => {
        // 五档修正完成: 刷新连板梯队 + 看板封单数据。
        // 不受实时行情开关限制 — 修正轮询独立于行情轮询, 用户开了修正就想看实时封单。
        qc.invalidateQueries({ queryKey: ['limit-ladder'], refetchType: refetchType() })
        qc.invalidateQueries({ queryKey: ['overview-market'], refetchType: refetchType() })
      })

      es.addEventListener('strategy_alert', (e: MessageEvent) => {
        try {
          const data = JSON.parse(e.data)
            const alerts: StrategyAlertEvent[] = data.alerts || []
            if (alerts.length > 0) {
              handleAlerts(alerts)
              // 实时刷新触发记录列表 + 监控中心徽标
              qc.invalidateQueries({ queryKey: ['alerts'] })
              qc.invalidateQueries({ queryKey: ['alerts-total'] })
            }
        } catch {
          // 忽略解析错误
        }
      })

      // 定时复盘流式进度: 后端到点生成时把 meta/delta/done 推来, 喂进 reviewStore
      // 开着复盘页可看到「边生成边显示」, 切走再回来也能看到生成中/已生成
      es.addEventListener('review_progress', (e: MessageEvent) => {
        try {
          const evt = JSON.parse(e.data)
          feedReviewEvent(evt)
          // done(后端已归档) → 刷新历史列表, 让新报告出现并可查看
          if (evt.type === 'done') {
            qc.invalidateQueries({ queryKey: QK.reviewReports })
          }
        } catch {
          // 忽略解析错误
        }
      })

      es.onerror = () => {
        es.close()
        esRef.current = null
        failCount += 1
        _setStatus('reconnecting')
        // 连续失败到阈值 → 弹一次 toast (漏行情=可能漏策略告警, 需明确告知)
        if (failCount >= FAILS_BEFORE_TOAST && !toastFired) {
          toastFired = true
          toast('实时连接已断开，正在重连…', 'error')
        }
        // 指数退避 (base * 2^(n-1), 上限 60s), 替代原来固定 5s
        const base = getQueryConfig().sse.reconnectDelay
        const delay = retryDelay(0, Math.min(base * 2 ** (failCount - 1), BACKOFF_CAP_MS))
        retryRef.current = setTimeout(connect, delay)
      }
    }

    const onVisibility = () => {
      if (document.visibilityState === 'hidden') return
      void qc.invalidateQueries({ queryKey: QK.dataVersions })
      invalidatePrefixes(SSE_INVALIDATE_PREFIXES.filter(p => pagesRef.current?.[p] !== false))
      refreshStrategies()
    }
    document.addEventListener('visibilitychange', onVisibility)
    connect()

    return () => {
      clearTimeout(retryRef.current)
      enrichedThrottlerRef.current.cancel()
      strategyThrottlerRef.current.cancel()
      document.removeEventListener('visibilitychange', onVisibility)
      if (esRef.current) {
        esRef.current.close()
        esRef.current = null
      }
      _setStatus('disconnected')
    }
  }, [qc, handleAlerts])
}
