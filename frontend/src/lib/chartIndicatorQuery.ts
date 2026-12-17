import { api } from './api'
import { QK } from './queryKeys'
import {
  indicatorBars, indicatorSourceIdentity, type ChartIndicatorDefinition,
  type IndicatorEvaluationRequest, type IndicatorView,
} from './custom-chart-indicators'

/** 对重采样、拼接、筛选出的新数组，用原始行情的身份和转换参数定位缓存。 */
export function chartSourceKey(...parts: (object | string | number | undefined)[]) {
  return JSON.stringify(parts.map(part => typeof part === 'object' ? indicatorSourceIdentity(part) : part))
}

export function indicatorSnapshot(
  symbol: string, view: IndicatorView, definitions: ChartIndicatorDefinition[],
  rows: readonly object[], source: string, periodCode?: number,
) {
  const program = JSON.stringify(definitions)
  const body: IndicatorEvaluationRequest = {
    symbol, timeframe: view, definitions,
    ...(periodCode != null ? { period_code: periodCode } : {}),
    rows: definitions.length ? indicatorBars(rows, view) : [],
  }
  return {
    symbol, view, program, periodCode, body,
    options: {
      queryKey: QK.chartIndicatorValues(symbol, view, program, source, periodCode),
      queryFn: ({ signal }: { signal: AbortSignal }) => api.evaluateChartIndicators(body, signal),
      staleTime: Infinity, gcTime: 5 * 60_000, retry: false, refetchOnWindowFocus: false,
    },
  }
}
