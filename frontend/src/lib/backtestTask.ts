import { useSyncExternalStore } from 'react'
import type { BacktestPriceBasis, StrategyBacktestResult } from './api'
import type { DailySnapshotRef } from './engineJobTypes'
import type { EntryFilters } from './entryFilterTypes'
import { fetchRunningTask, reportTaskFinished, reportTaskRunning } from './taskRegistry'

/**
 * 全局回测任务管理 (SSE 模式 + 任务缓存 + 重连支持)。
 *
 * 特性:
 * - 实时进度: EventSource 监听后端 SSE, 推送 day/total/equity
 * - 可取消: POST /strategy/cancel/{job_key}, 后端 cancel_event
 * - 切页/刷新保持: 后端按参数 hash 缓存任务, 重连不重启
 *   - 切页: 模块级 store 保持, EventSource 随组件卸载断开, 回来后重连
 *   - 刷新: localStorage 存 job 参数, 刷新后重新连接到同一任务
 */

export interface BacktestProgress {
  phase?: 'dynamic_prepare' | 'dynamic_signals'
  day: number
  total: number
  date: string
  equity: number
}

export interface BacktestTask {
  id: number
  snapshotId?: string
  isPending: boolean
  result: StrategyBacktestResult | null
  progress: BacktestProgress | null
  error: string | null
  /** 连接中断、正在有界重连中 (UI 显示"连接中断，重试中") */
  reconnecting: boolean
}

// 连接断开后最多自动重连次数, 超过则放弃并进入可重试的错误态
const MAX_RECONNECT_ATTEMPTS = 5

let current: BacktestTask | null = null
const listeners = new Set<() => void>()
let taskSeq = 0
let eventSource: EventSource | null = null

const RECONNECT_KEY = 'backtest_reconnect'

// 跨设备接回: 启动时上报注册表, 终态关闭; 其他设备 tryReconnect 无本地键时
// 从注册表回填。重连/SSE 逻辑本身零改动。
const TASK_KIND = 'backtest' as const

/** 终态: 关闭注册表项 (其他设备不再视为进行中) 并清本地重连键。 */
function finishTaskRegistry() {
  const qs = localStorage.getItem(RECONNECT_KEY)
  if (qs) reportTaskFinished(TASK_KIND, { qs })
  localStorage.removeItem(RECONNECT_KEY)
}

function emit() {
  listeners.forEach(fn => fn())
}

function subscribe(fn: () => void) {
  listeners.add(fn)
  return () => listeners.delete(fn)
}

function getSnapshot() {
  return current
}

function getServerSnapshot() {
  return null
}

/** 查询字符串构建 */
function buildQuery(params: Record<string, string | number | boolean | undefined | null>): string {
  const sp = new URLSearchParams()
  for (const [k, v] of Object.entries(params)) {
    if (v != null && v !== '') sp.set(k, String(v))
  }
  return sp.toString()
}

/** 连接 SSE (新建或重连都用这个) */
async function connectSSE(url: string): Promise<void> {
  const id = current?.id ?? ++taskSeq

  // 关闭旧连接
  if (eventSource) {
    eventSource.close()
    eventSource = null
  }

  // 预检: 4xx 拒绝 (如分钟策略回测的分钟K覆盖守卫 400) 时 EventSource 只会无 data 地
  // onerror, 会被当成"连接中断"有界重试 — 先 fetch 一次把后端 detail 直接展示给用户。
  try {
    const probe = await fetch(url, { headers: { Accept: 'text/event-stream' } })
    if (!probe.ok) {
      let message = `回测请求失败 (${probe.status})`
      try {
        message = (await probe.json())?.detail ?? message
      } catch { /* ignore */ }
      await probe.body?.cancel().catch(() => {})
      if (current?.id === id) {
        current = { ...current, isPending: false, error: message, reconnecting: false }
        emit()
        finishTaskRegistry()
      }
      return
    }
    await probe.body?.cancel().catch(() => {})
  } catch { /* 网络层异常: 交给下方 EventSource 的重连逻辑 */ }

  const es = new EventSource(url)
  eventSource = es

  // 本次连接的重连计数 (EventSource 断开会自动重连并再次触发 onerror)
  let reconnectAttempts = 0

  const clearReconnecting = () => {
    if (current?.id === id && current.reconnecting) {
      current = { ...current, reconnecting: false }
      emit()
    }
    reconnectAttempts = 0
  }

  es.onopen = () => {
    clearReconnecting()
  }

  es.addEventListener('progress', (e: MessageEvent) => {
    if (current?.id !== id) return
    // 收到数据说明连接恢复正常
    reconnectAttempts = 0
    try {
      const prog = JSON.parse(e.data) as BacktestProgress
      current = { ...current, progress: prog, reconnecting: false }
      emit()
    } catch { /* ignore */ }
  })

  es.addEventListener('done', (e: MessageEvent) => {
    if (current?.id !== id) return
    try {
      const result = JSON.parse(e.data) as StrategyBacktestResult
      current = { ...current, isPending: false, result, error: null, reconnecting: false }
      emit()
    } catch {
      current = { ...current, isPending: false, error: '结果解析失败', reconnecting: false }
      emit()
    }
    es.close()
    eventSource = null
    finishTaskRegistry()
  })

  es.addEventListener('error', (e: MessageEvent) => {
    if (current?.id !== id) return
    // SSE error 事件: 有 data 说明是后端主动推送的错误/取消; 无 data 说明是连接断开
    if (e.data) {
      try {
        const msg = JSON.parse(e.data)?.message ?? '回测出错'
        current = { ...current, isPending: false, error: msg, reconnecting: false }
        emit()
      } catch {
        current = { ...current, isPending: false, error: '回测出错', reconnecting: false }
        emit()
      }
      es.close()
      eventSource = null
      finishTaskRegistry()
      return
    }
    // 无 data: 连接异常断开。EventSource 会自动重连, 但需给出可见状态并有界放弃,
    // 避免进度条永久冻结、isPending 永远 true。
    reconnectAttempts += 1
    if (reconnectAttempts > MAX_RECONNECT_ATTEMPTS) {
      // 放弃: 停止自动重连, 进入可重试的错误态 (用户可重新发起回测)
      es.close()
      eventSource = null
      current = {
        ...current,
        isPending: false,
        reconnecting: false,
        error: '连接中断，请重试',
      }
      emit()
      return
    }
    // 仍在重试窗口内: 标记 reconnecting, 让 UI 显示"连接中断，重试中"
    current = { ...current, reconnecting: true }
    emit()
  })
}

/** 启动一次 SSE 回测任务 */
export function startBacktest(params: {
  strategy_id: string
  symbols?: string[] | null
  start?: string | null
  end?: string | null
  matching?: string
  entry_fill?: string
  exit_fill?: string
  fees_pct?: number
  commission_pct?: number
  stamp_tax_pct?: number
  slippage_bps?: number
  max_positions?: number
  max_exposure_pct?: number
  initial_capital?: number
  position_sizing?: 'equal' | 'score_weight' | 'policy'
  position_policy?: string
  position_policy_params?: Record<string, number | boolean | string>
  params?: Record<string, any> | null
  overrides?: Record<string, any> | null
  mode?: 'position' | 'full'
  holding_days?: number
  asset_type?: 'stock' | 'etf'
  minute_fill?: boolean
  price_basis?: BacktestPriceBasis
  snapshot?: DailySnapshotRef
  regime_filter?: { states?: string[]; min_score?: number } | null
  entry_filters?: EntryFilters
  filter_data_version?: string
  audit_future_leak?: boolean
  /** 重跑标记。每次主动提交生成请求编号，预检、重连和取消共用同一编号。 */
  force?: boolean
}): void {
  // 关闭旧 SSE 连接 (断开不取消, 后端任务继续跑)
  if (eventSource) {
    eventSource.close()
    eventSource = null
  }
  const id = ++taskSeq
  current = {
    id, snapshotId: params.snapshot?.snapshot_id, isPending: true,
    result: null, progress: null, error: null, reconnecting: false,
  }
  emit()

  const qs = buildQuery({
    strategy_id: params.strategy_id,
    symbols: params.symbols?.join(','),
    start: params.start ?? undefined,
    end: params.end ?? undefined,
    matching: params.matching,
    entry_fill: params.entry_fill,
    exit_fill: params.exit_fill,
    fees_pct: params.fees_pct,
    commission_pct: params.commission_pct,
    stamp_tax_pct: params.stamp_tax_pct,
    slippage_bps: params.slippage_bps,
    max_positions: params.max_positions,
    max_exposure_pct: params.max_exposure_pct,
    initial_capital: params.initial_capital,
    position_sizing: params.position_sizing,
    position_policy: params.position_policy,
    position_policy_params: params.position_policy_params ? JSON.stringify(params.position_policy_params) : undefined,
    params: params.params ? JSON.stringify(params.params) : undefined,
    overrides: params.overrides ? JSON.stringify(params.overrides) : undefined,
    mode: params.mode,
    holding_days: params.holding_days,
    asset_type: params.asset_type,
    minute_fill: params.minute_fill,
    price_basis: params.price_basis,
    snapshot: params.snapshot ? JSON.stringify(params.snapshot) : undefined,
    regime_filter: params.regime_filter ? JSON.stringify(params.regime_filter) : undefined,
    entry_filters: params.entry_filters ? JSON.stringify(params.entry_filters) : undefined,
    filter_data_version: params.filter_data_version,
    audit_future_leak: params.audit_future_leak === false ? false : undefined,
    request_id: globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${id}-${Math.random().toString(36).slice(2)}`,
    force: params.force ? 1 : undefined,
  })

  // 键上还挂着旧任务且新任务参数不同 (不同 job_key): 先取消旧任务, 否则它会
  // 占着重任务槽一直跑到自然结束。不看 prevPending — 重连放弃 (give-up) 分支
  // 切换请求编号前取消上一次未结束的任务，重连继续沿用原查询参数。
  const prevQs = localStorage.getItem(RECONNECT_KEY)
  if (prevQs && prevQs !== qs) {
    void fetch('/api/backtest/strategy/cancel', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ qs: prevQs }),
    }).catch(() => {})
  }

  // 存 reconnect 信息 (刷新后用) + 上报注册表 (其他设备可接回)
  localStorage.setItem(RECONNECT_KEY, qs)
  reportTaskRunning(TASK_KIND, { qs }, params.strategy_id)

  connectSSE(`/api/backtest/strategy/stream?${qs}`)
}

/** 停止当前回测任务 (调后端 cancel, 后端 cancel_event → 停止计算) */
export async function stopBacktest(): Promise<void> {
  // 从 reconnect key 提取 job_key (后端按参数 hash 算 job_key)
  const qs = localStorage.getItem(RECONNECT_KEY)
  if (qs) {
    // 解析出参数, 用 fetch 调 cancel
    try {
      // job_key 是后端算的 md5, 前端不知道。用 reconnect URL 里的参数重新请求 stream,
      // 后端会找到同一个 job 并返回它的 job_key? 不行。
      // 替代: 前端直接关闭 SSE 连接 + 调一个带参数的 cancel 接口。
      // 简化: 关闭连接即可, 后端检测断开后 (不取消)。需要 cancel 用 POST。
      // 这里用 cancel 接口: POST /strategy/cancel, body 带 qs 的参数。
      await fetch('/api/backtest/strategy/cancel', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ qs }),
      }).catch(() => {})
    } catch { /* ignore */ }
  }
  if (eventSource) {
    eventSource.close()
    eventSource = null
  }
  if (current?.isPending) {
    current = { ...current, isPending: false, error: '已取消', reconnecting: false }
    emit()
  }
  finishTaskRegistry()
}

/** 清除任务状态 (隐藏提示) */
export function clearBacktest(): void {
  current = null
  emit()
}

/** 换设备接回: 本地无键时从服务端注册表找 running 任务, 回填本地键并走原有重连。 */
async function adoptFromServer() {
  if (current && !current.error && !current.result) return // 本机已有活动任务
  const task = await fetchRunningTask(TASK_KIND)
  const qs = typeof task?.payload?.qs === 'string' ? task.payload.qs : ''
  if (!qs || localStorage.getItem(RECONNECT_KEY)) return
  localStorage.setItem(RECONNECT_KEY, qs)
  tryReconnect()
}

/** 恢复: 从 localStorage 读取 reconnect 信息, 重新连接 (刷新后调用);
 *  本地无键时异步尝试从服务端注册表接回 (换设备场景)。 */
export function tryReconnect(): boolean {
  const qs = localStorage.getItem(RECONNECT_KEY)
  if (!qs) {
    void adoptFromServer()
    return false
  }
  // 有未完成的任务, 重连
  const id = ++taskSeq
  let snapshotId: string | undefined
  const snapshot = new URLSearchParams(qs).get('snapshot')
  if (snapshot) {
    try {
      snapshotId = (JSON.parse(snapshot) as DailySnapshotRef | null)?.snapshot_id
    } catch { /* 服务端会返回快照标识无效 */ }
  }
  current = { id, snapshotId, isPending: true, result: null, progress: null, error: null, reconnecting: false }
  emit()
  connectSSE(`/api/backtest/strategy/stream?${qs}`)
  return true
}

/** React hook: 读取当前全局回测任务状态 */
export function useBacktestTask(): BacktestTask | null {
  return useSyncExternalStore(subscribe, getSnapshot, getServerSnapshot)
}
