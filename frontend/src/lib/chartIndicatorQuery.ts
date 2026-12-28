import { api } from './api'
import { QK } from './queryKeys'
import {
  indicatorBars, indicatorSourceIdentity, hasExternalFields, type ChartIndicatorDefinition,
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
  // 日级扩展字段只对齐原始日 K，预取与绘图使用同一规则。
  const daily = view === 'daily' && (periodCode == null || periodCode === 5)
  const active = daily ? definitions : definitions.filter(d => !hasExternalFields(d))
  const program = JSON.stringify(active)
  const body: IndicatorEvaluationRequest = {
    symbol, timeframe: view, definitions: active,
    ...(periodCode != null ? { period_code: periodCode } : {}),
    rows: active.length ? indicatorBars(rows, view) : [],
  }
  return {
    symbol, view, program, periodCode, body,
    options: {
      queryKey: QK.chartIndicatorValues(symbol, view, program, source, periodCode),
      queryFn: ({ signal }: { signal: AbortSignal }) => api.evaluateChartIndicators(body, signal),
      // 扩展表可以在 K 线不变时单独补录。
      staleTime: active.some(hasExternalFields) ? 30_000 : Infinity,
      gcTime: 5 * 60_000, retry: false, refetchOnWindowFocus: false,
    },
  }
}
