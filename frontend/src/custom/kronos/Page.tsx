import { useEffect, useMemo, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Activity, AlertTriangle, BrainCircuit, Cpu, History, Info, LineChart, Loader2, Play, TrendingUp, X,
} from 'lucide-react'
import { PageHeader } from '@/components/PageHeader'
import { EmptyState } from '@/components/EmptyState'
import { ErrorState } from '@/components/ErrorState'
import { LastStockChip } from '@/components/LastStockChip'
import { StockFinancialSearch } from '@/components/financials/StockFinancialSearch'
import { ApiError, api, type KronosBacktest, type KronosPrediction, type KronosTimeframe } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { useLastStock } from '@/lib/useLastStock'
import { KronosChart } from './KronosChart'
import { BacktestResult } from './BacktestResult'

const DEFAULT_LOOKBACK: Record<KronosTimeframe, number> = {
  '1m': 240, '5m': 240, '15m': 240, '30m': 240, '60m': 240, '1d': 250, '1M': 120,
}

const LOOKBACK_MIN = 32
const LOOKBACK_MAX = 512
const BACKTEST_MAX_STEPS = 20
const SESSION_KEY = 'tsp.kronos.session.v1'
const PREDICT_ASSET_TYPES = 'stock,etf,index'

type Mode = 'predict' | 'backtest'

interface PredictParams {
  timeframe: KronosTimeframe
  lookback: number
  predLen: number
  sampleCount: number
}

interface BacktestParams {
  start: string
  end: string
  lookback: number
  predLen: number
  step: number
  maxWindows: number
  sampleCount: number
}

interface StoredResult<T> {
  key: string
  data: T
}

interface RunningTask {
  mode: Mode
  message: string
  completedWindows?: number
  totalWindows?: number
}

interface KronosSession {
  version: 1
  mode: Mode
  symbol: string
  name: string
  predict: PredictParams
  backtest: BacktestParams
  predictResult: StoredResult<KronosPrediction> | null
  backtestResult: StoredResult<KronosBacktest> | null
}

function defaultPredictParams(): PredictParams {
  return { timeframe: '1d', lookback: DEFAULT_LOOKBACK['1d'], predLen: 10, sampleCount: 1 }
}

function defaultBacktestParams(): BacktestParams {
  return {
    start: isoDaysAgo(180),
    end: isoToday(),
    lookback: 120,
    predLen: 5,
    step: 5,
    maxWindows: 40,
    sampleCount: 1,
  }
}

function defaultKronosSession(): KronosSession {
  return {
    version: 1,
    mode: 'predict',
    symbol: '',
    name: '',
    predict: defaultPredictParams(),
    backtest: defaultBacktestParams(),
    predictResult: null,
    backtestResult: null,
  }
}

function validTimeframe(value: unknown, fallback: KronosTimeframe): KronosTimeframe {
  return typeof value === 'string' && value in DEFAULT_LOOKBACK
    ? value as KronosTimeframe
    : fallback
}

function positiveNumber(value: unknown, fallback: number): number {
  const number = Number(value)
  return Number.isFinite(number) && number > 0 ? number : fallback
}

function isStoredResult<T>(value: unknown): value is StoredResult<T> {
  if (!value || typeof value !== 'object') return false
  const record = value as Record<string, unknown>
  return typeof record.key === 'string' && record.data != null && typeof record.data === 'object'
}

function loadKronosSession(): KronosSession {
  const base = defaultKronosSession()
  try {
    const raw = sessionStorage.getItem(SESSION_KEY)
    if (!raw) return base
    const parsed = JSON.parse(raw) as Record<string, unknown>
    if (!parsed || parsed.version !== 1) return base
    const predict = (parsed.predict && typeof parsed.predict === 'object'
      ? parsed.predict
      : {}) as Record<string, unknown>
    const backtest = (parsed.backtest && typeof parsed.backtest === 'object'
      ? parsed.backtest
      : {}) as Record<string, unknown>
    return {
      version: 1,
      mode: parsed.mode === 'backtest' ? 'backtest' : 'predict',
      symbol: typeof parsed.symbol === 'string' ? parsed.symbol : '',
      name: typeof parsed.name === 'string' ? parsed.name : '',
      predict: {
        timeframe: validTimeframe(predict.timeframe, base.predict.timeframe),
        lookback: positiveNumber(predict.lookback, base.predict.lookback),
        predLen: positiveNumber(predict.predLen, base.predict.predLen),
        sampleCount: positiveNumber(predict.sampleCount, base.predict.sampleCount),
      },
      backtest: {
        start: typeof backtest.start === 'string' ? backtest.start : base.backtest.start,
        end: typeof backtest.end === 'string' ? backtest.end : base.backtest.end,
        lookback: positiveNumber(backtest.lookback, base.backtest.lookback),
        predLen: positiveNumber(backtest.predLen, base.backtest.predLen),
        step: positiveNumber(backtest.step, base.backtest.step),
        maxWindows: positiveNumber(backtest.maxWindows, base.backtest.maxWindows),
        sampleCount: positiveNumber(backtest.sampleCount, base.backtest.sampleCount),
      },
      predictResult: isStoredResult<KronosPrediction>(parsed.predictResult)
        ? parsed.predictResult
        : null,
      backtestResult: isStoredResult<KronosBacktest>(parsed.backtestResult)
        ? parsed.backtestResult
        : null,
    }
  } catch {
    return base
  }
}

function saveKronosSession(state: KronosSession) {
  try {
    sessionStorage.setItem(SESSION_KEY, JSON.stringify(state))
  } catch {
    // sessionStorage 不可用或超额时仍保持当前页面内存状态。
  }
}

function predictFingerprint(symbol: string, params: PredictParams): string {
  return JSON.stringify({
    symbol,
    timeframe: params.timeframe,
    lookback: params.lookback,
    pred_len: params.predLen,
    sample_count: params.sampleCount,
  })
}

function backtestFingerprint(symbol: string, params: BacktestParams): string {
  return JSON.stringify({
    symbol,
    start_date: params.start,
    end_date: params.end,
    lookback: params.lookback,
    pred_len: params.predLen,
    step: params.step,
    sample_count: params.sampleCount,
    max_windows: params.maxWindows,
  })
}

function isAbortError(error: unknown): boolean {
  return error instanceof Error && error.name === 'AbortError'
}

export function KronosPage() {
  const [initialSession] = useState(loadKronosSession)
  const [mode, setMode] = useState<Mode>(initialSession.mode)
  const [symbol, setSymbol] = useState(initialSession.symbol)
  const [name, setName] = useState(initialSession.name)
  const [predictParams, setPredictParams] = useState<PredictParams>(initialSession.predict)
  const [backtestParams, setBacktestParams] = useState<BacktestParams>(initialSession.backtest)
  const [predictEntry, setPredictEntry] = useState<StoredResult<KronosPrediction> | null>(
    initialSession.predictResult,
  )
  const [backtestEntry, setBacktestEntry] = useState<StoredResult<KronosBacktest> | null>(
    initialSession.backtestResult,
  )
  const [runningTask, setRunningTask] = useState<RunningTask | null>(null)
  const [errors, setErrors] = useState<Record<Mode, string | null>>({
    predict: null,
    backtest: null,
  })
  const abortRef = useRef<AbortController | null>(null)
  const mountedRef = useRef(true)
  const { last, remember } = useLastStock('kronos')
  const queryClient = useQueryClient()

  const statusQ = useQuery({
    queryKey: QK.kronosStatus,
    queryFn: () => api.kronosStatus(),
    staleTime: 60_000,
  })

  useEffect(() => {
    if (!symbol && last) {
      setSymbol(last.symbol)
      setName(last.name)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      abortRef.current?.abort()
      abortRef.current = null
    }
  }, [])

  useEffect(() => {
    saveKronosSession({
      version: 1,
      mode,
      symbol,
      name,
      predict: predictParams,
      backtest: backtestParams,
      predictResult: predictEntry,
      backtestResult: backtestEntry,
    })
  }, [mode, symbol, name, predictParams, backtestParams, predictEntry, backtestEntry])

  const activeTimeframe: KronosTimeframe = mode === 'backtest' ? '1d' : predictParams.timeframe
  const activeLookback = mode === 'backtest' ? backtestParams.lookback : predictParams.lookback
  const activePredLen = mode === 'backtest' ? backtestParams.predLen : predictParams.predLen
  const activeSampleCount = mode === 'backtest'
    ? backtestParams.sampleCount
    : predictParams.sampleCount

  const currentPredictKey = useMemo(
    () => predictFingerprint(symbol, predictParams),
    [symbol, predictParams],
  )
  const currentBacktestKey = useMemo(
    () => backtestFingerprint(symbol, backtestParams),
    [symbol, backtestParams],
  )
  const visiblePrediction = predictEntry?.key === currentPredictKey ? predictEntry.data : null
  const visibleBacktest = backtestEntry?.key === currentBacktestKey ? backtestEntry.data : null

  const clearError = (target: Mode) => {
    setErrors(prev => (prev[target] == null ? prev : { ...prev, [target]: null }))
  }

  const updatePredictParams = (patch: Partial<PredictParams>) => {
    setPredictParams(prev => ({ ...prev, ...patch }))
    clearError('predict')
  }

  const updateBacktestParams = (patch: Partial<BacktestParams>) => {
    setBacktestParams(prev => ({ ...prev, ...patch }))
    clearError('backtest')
  }

  const onSelect = (sym: string, stockName: string) => {
    if (!sym) return
    if (sym === symbol) {
      if (stockName !== name) {
        setName(stockName)
        remember(sym, stockName)
      }
      return
    }
    setSymbol(sym)
    setName(stockName)
    remember(sym, stockName)
    setErrors({ predict: null, backtest: null })
  }

  const onTimeframe = (value: KronosTimeframe) => {
    if (value === activeTimeframe) return
    const spec = statusQ.data?.timeframes.find(item => item.value === value)
    updatePredictParams({
      timeframe: value,
      lookback: spec?.default_lookback ?? DEFAULT_LOOKBACK[value],
    })
  }

  const onMode = (next: Mode) => {
    if (next === mode) return
    setMode(next)
    clearError(next)
  }

  const status = statusQ.data
  const runningMode = runningTask?.mode ?? null
  const error = errors[mode]
  const canRun = !!symbol && runningTask === null && status?.available === true && !status.load_error

  const run = async () => {
    if (!symbol || runningTask || !canRun) return
    const controller = new AbortController()
    abortRef.current = controller
    const runMode = mode
    const runSymbol = symbol
    const runPredict = predictParams
    const runBacktest = backtestParams
    const message = runMode === 'backtest'
      ? `Kronos 正在回测 ${runBacktest.start} ~ ${runBacktest.end}，最多 ${runBacktest.maxWindows} 个窗口…`
      : `Kronos 正在生成未来 ${runPredict.predLen} 根 ${timeframeLabel(runPredict.timeframe)} K 线…`
    setRunningTask({ mode: runMode, message })
    clearError(runMode)
    try {
      if (runMode === 'backtest') {
        let data: KronosBacktest | null = null
        for await (const event of api.kronosBacktestStream({
          symbol: runSymbol,
          start_date: runBacktest.start,
          end_date: runBacktest.end,
          lookback: runBacktest.lookback,
          pred_len: runBacktest.predLen,
          step: runBacktest.step,
          sample_count: runBacktest.sampleCount,
          max_windows: runBacktest.maxWindows,
        }, controller.signal)) {
          if (controller.signal.aborted || !mountedRef.current) return
          if (event.type === 'progress') {
            setRunningTask(prev => prev && prev.mode === 'backtest'
              ? {
                  ...prev,
                  completedWindows: event.completed_windows,
                  totalWindows: event.total_windows,
                }
              : prev)
          } else if (event.type === 'error') {
            throw new Error(event.message)
          } else if (event.type === 'done') {
            data = event.result
          }
        }
        if (controller.signal.aborted || !mountedRef.current) return
        if (!data) throw new Error('Kronos 回测未返回结果')
        setBacktestEntry({
          key: backtestFingerprint(runSymbol, runBacktest),
          data,
        })
      } else {
        const data = await api.kronosPredict({
          symbol: runSymbol,
          timeframe: runPredict.timeframe,
          lookback: runPredict.lookback,
          pred_len: runPredict.predLen,
          sample_count: runPredict.sampleCount,
        }, controller.signal)
        if (controller.signal.aborted || !mountedRef.current) return
        setPredictEntry({
          key: predictFingerprint(runSymbol, runPredict),
          data,
        })
      }
      // 首次成功调用后模型已常驻进程, 刷新状态避免仍显示「未加载」。
      void queryClient.invalidateQueries({ queryKey: QK.kronosStatus })
    } catch (err) {
      if (controller.signal.aborted || !mountedRef.current || isAbortError(err)) return
      const detail = err instanceof Error ? err.message : 'Kronos 模型推理失败，请稍后重试'
      const text = err instanceof ApiError && err.status === 503
        ? `模型暂不可用：${detail}`
        : detail
      setErrors(prev => ({ ...prev, [runMode]: text }))
    } finally {
      if (abortRef.current === controller) {
        abortRef.current = null
        if (mountedRef.current) setRunningTask(null)
      }
    }
  }

  const cancelRun = () => {
    const controller = abortRef.current
    if (!controller) return
    abortRef.current = null
    controller.abort()
    setRunningTask(null)
  }

  if (statusQ.isError) {
    return (
      <>
        <PageHeader
          title="Kronos 预测"
          subtitle="多周期量价预测 · 历史区间准确率回测"
          right={<LastStockChip stock={last} onSelect={onSelect} />}
        />
        <div className="w-full px-8 py-6">
          <ErrorState
            title="Kronos 状态加载失败"
            hint={statusQ.error instanceof Error
              ? statusQ.error.message
              : '无法读取 Kronos 服务状态，请确认后端已更新并重启。'}
            retrying={statusQ.isFetching}
            onRetry={() => void statusQ.refetch()}
          />
        </div>
      </>
    )
  }

  return (
    <>
      <PageHeader
        title="Kronos 预测"
        subtitle="多周期量价预测 · 历史区间准确率回测"
        right={<LastStockChip stock={last} onSelect={onSelect} />}
      />

      <div className="w-full px-8 py-6 space-y-5">
        {/* 标的选择 + 参数 */}
        <section className="rounded-card border border-border/60 bg-surface/40 p-4 space-y-4">
          <div
            role="group"
            aria-label="预测模式"
            className="inline-flex rounded-lg border border-border/60 bg-elevated/30 p-0.5"
          >
            {([
              { value: 'predict', label: '单次预测', icon: BrainCircuit },
              { value: 'backtest', label: '历史准确率回测', icon: History },
            ] as const).map(item => {
              const Icon = item.icon
              return (
                <button
                  key={item.value}
                  type="button"
                  aria-pressed={mode === item.value}
                  onClick={() => onMode(item.value)}
                  className={`inline-flex items-center gap-1.5 h-7 px-2.5 rounded-md text-[11px] transition-colors ${
                    mode === item.value
                      ? 'bg-sky-400/15 text-sky-300 border border-sky-400/25'
                      : 'text-muted hover:text-foreground border border-transparent'
                  }`}
                >
                  <Icon className="h-3 w-3" />
                  {item.label}
                </button>
              )
            })}
          </div>

          <div className="flex flex-wrap items-end gap-4">
            <div className="w-72">
              <label htmlFor="kronos-symbol-search" className="block text-[11px] text-muted mb-1.5">
                标的
                <span className="ml-1 text-[10px] opacity-70">
                  {mode === 'backtest' ? '（仅 A 股正股）' : '（股票 / ETF / 指数）'}
                </span>
              </label>
              <StockFinancialSearch
                inputId="kronos-symbol-search"
                onSelect={onSelect}
                assetTypes={mode === 'backtest' ? 'stock' : PREDICT_ASSET_TYPES}
              />
            </div>

            <div>
              <span id="kronos-timeframe-label" className="block text-[11px] text-muted mb-1.5">周期</span>
              <div role="group" aria-labelledby="kronos-timeframe-label" className="flex flex-wrap gap-1">
                {(status?.timeframes ?? defaultTimeframes()).map(item => (
                  <button
                    key={item.value}
                    type="button"
                    aria-pressed={activeTimeframe === item.value}
                    onClick={() => onTimeframe(item.value)}
                    disabled={mode === 'backtest' && item.value !== '1d'}
                    title={mode === 'backtest' && item.value !== '1d' ? '历史回测暂支持日线' : undefined}
                    className={`px-2.5 h-8 rounded-lg text-xs border transition-colors disabled:opacity-30 disabled:cursor-not-allowed ${
                      activeTimeframe === item.value
                        ? 'border-sky-400/40 bg-sky-400/10 text-sky-300'
                        : 'border-border/60 bg-elevated/30 text-secondary hover:border-border hover:text-foreground'
                    }`}
                  >
                    {item.label}
                  </button>
                ))}
              </div>
            </div>

            <div>
              <label htmlFor="kronos-lookback" className="block text-[11px] text-muted mb-1.5">
                上下文 <span className="font-mono text-foreground">{activeLookback}</span> 根
              </label>
              <input
                id="kronos-lookback"
                type="range"
                min={LOOKBACK_MIN}
                max={LOOKBACK_MAX}
                step={8}
                value={activeLookback}
                onChange={event => {
                  const value = Number(event.target.value)
                  if (mode === 'backtest') updateBacktestParams({ lookback: value })
                  else updatePredictParams({ lookback: value })
                }}
                className="w-44 accent-sky-400"
              />
            </div>

            <div>
              <label htmlFor="kronos-pred-len" className="block text-[11px] text-muted mb-1.5">预测根数</label>
              <div className="flex items-center gap-1.5">
                <input
                  id="kronos-pred-len"
                  type="number"
                  min={1}
                  max={mode === 'backtest' ? BACKTEST_MAX_STEPS : 60}
                  value={activePredLen}
                  onChange={event => {
                    const max = mode === 'backtest' ? BACKTEST_MAX_STEPS : 60
                    const value = clamp(Number(event.target.value) || 1, 1, max)
                    if (mode === 'backtest') updateBacktestParams({ predLen: value })
                    else updatePredictParams({ predLen: value })
                  }}
                  className="w-16 h-8 px-2 rounded-lg bg-elevated border border-border text-xs text-foreground font-mono"
                />
                <span className="text-[11px] text-muted">根</span>
              </div>
            </div>

            <div>
              <label htmlFor="kronos-sample-count" className="block text-[11px] text-muted mb-1.5">采样路径</label>
              <select
                id="kronos-sample-count"
                value={activeSampleCount}
                onChange={event => {
                  const value = Number(event.target.value)
                  if (mode === 'backtest') updateBacktestParams({ sampleCount: value })
                  else updatePredictParams({ sampleCount: value })
                }}
                className="h-8 px-2 rounded-lg bg-elevated border border-border text-xs text-foreground"
              >
                {[1, 2, 3, 5, 8].map(value => <option key={value} value={value}>{value}</option>)}
              </select>
            </div>

            <div className="ml-auto flex items-center gap-2">
              {runningTask && (
                <button
                  type="button"
                  onClick={cancelRun}
                  className="inline-flex items-center gap-1.5 h-9 px-3 rounded-btn border border-border bg-elevated/40 text-xs text-secondary hover:text-foreground hover:border-border transition-colors"
                >
                  <X className="h-3.5 w-3.5" />
                  取消
                </button>
              )}
              <button
                type="button"
                onClick={run}
                disabled={!canRun}
                className="inline-flex items-center gap-1.5 h-9 px-4 rounded-btn bg-gradient-to-r from-sky-500/25 to-blue-500/15 border border-sky-400/30 text-sky-300 text-xs font-medium hover:from-sky-500/35 hover:to-blue-500/25 transition-all disabled:opacity-40 disabled:cursor-not-allowed"
              >
                {runningMode === mode
                  ? <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  : <Play className="h-3.5 w-3.5" />}
                {runningMode === mode
                  ? (mode === 'backtest' ? '回测中…' : '预测中…')
                  : (mode === 'backtest' ? '开始回测' : '开始预测')}
              </button>
            </div>
          </div>

          {mode === 'backtest' && (
            <div className="flex flex-wrap items-end gap-4 border-t border-border/40 pt-4">
              <div>
                <label htmlFor="kronos-bt-start" className="block text-[11px] text-muted mb-1.5">评估开始</label>
                <input
                  id="kronos-bt-start"
                  type="date"
                  value={backtestParams.start}
                  onChange={event => updateBacktestParams({ start: event.target.value })}
                  className="h-8 px-2 rounded-lg bg-elevated border border-border text-xs text-foreground font-mono"
                />
              </div>
              <div>
                <label htmlFor="kronos-bt-end" className="block text-[11px] text-muted mb-1.5">评估结束</label>
                <input
                  id="kronos-bt-end"
                  type="date"
                  value={backtestParams.end}
                  onChange={event => updateBacktestParams({ end: event.target.value })}
                  className="h-8 px-2 rounded-lg bg-elevated border border-border text-xs text-foreground font-mono"
                />
              </div>
              <div>
                <label htmlFor="kronos-bt-step" className="block text-[11px] text-muted mb-1.5">起点步长</label>
                <div className="flex items-center gap-1.5">
                  <input
                    id="kronos-bt-step"
                    type="number"
                    min={1}
                    max={60}
                    value={backtestParams.step}
                    onChange={event => updateBacktestParams({
                      step: clamp(Number(event.target.value) || 1, 1, 60),
                    })}
                    className="w-16 h-8 px-2 rounded-lg bg-elevated border border-border text-xs text-foreground font-mono"
                  />
                  <span className="text-[11px] text-muted">根</span>
                </div>
              </div>
              <div>
                <label htmlFor="kronos-bt-max-windows" className="block text-[11px] text-muted mb-1.5">最大窗口</label>
                <input
                  id="kronos-bt-max-windows"
                  type="number"
                  min={1}
                  max={120}
                  value={backtestParams.maxWindows}
                  onChange={event => updateBacktestParams({
                    maxWindows: clamp(Number(event.target.value) || 1, 1, 120),
                  })}
                  className="w-16 h-8 px-2 rounded-lg bg-elevated border border-border text-xs text-foreground font-mono"
                />
              </div>
              <div className="text-[10px] text-muted leading-relaxed max-w-md">
                从评估区间内滚动取预测起点，只用起点之前的数据推理，再与之后真实日 K 对比。
                回测暂支持日线和 A 股正股；窗口越多耗时越长。
              </div>
            </div>
          )}

          <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[10px] text-muted">
            {status ? (
              <>
                <span className="inline-flex items-center gap-1"><Cpu className="h-3 w-3" />模型 {status.model}</span>
                <span>上下文 {status.min_context}-{status.max_context} 根</span>
                <span>首次预测会下载约 115MB 权重并加载模型，可能需要 1-3 分钟</span>
                {status.loaded && <span className="text-emerald-400">已加载 · {status.device}</span>}
                {status.load_error && !status.loaded && <span className="text-danger">加载失败</span>}
                {status.available && !status.loaded && !status.load_error && (
                  <span>未加载 · 首次调用时加载</span>
                )}
              </>
            ) : (
              <span className="inline-flex items-center gap-1">
                <Loader2 className="h-3 w-3 animate-spin" />
                正在读取 Kronos 运行状态…
              </span>
            )}
          </div>

          {status && (status.available === false || !!status.load_error) && (
            <div className="rounded-lg border border-amber-400/25 bg-amber-400/[0.06] px-3 py-2.5 text-[11px] text-amber-200/90 leading-relaxed">
              <div className="flex items-center gap-1.5 font-medium mb-1">
                <AlertTriangle className="h-3.5 w-3.5" />
                {status.load_error ? 'Kronos 模型加载失败' : 'Kronos 运行依赖未安装'}
              </div>
              <div className="text-amber-200/70">{status.load_error ?? status.reason}</div>
              {!status.load_error && (
                <>
                  <code className="mt-1.5 inline-block rounded bg-black/25 px-2 py-1 font-mono text-[10px] text-amber-100">
                    cd backend &amp;&amp; uv sync --extra kronos
                  </code>
                  <div className="mt-1 text-amber-200/60">安装后重启后端；国内网络可设置 HF_ENDPOINT=https://hf-mirror.com。</div>
                </>
              )}
              {status.last_load_attempt && (
                <div className="mt-1 text-amber-200/50">最近加载尝试 {status.last_load_attempt}</div>
              )}
            </div>
          )}
        </section>

        {/* 结果区 */}
        {runningTask ? (
          <section className="rounded-card border border-border/60 bg-surface/40 py-24 flex flex-col items-center justify-center gap-3">
            <Loader2 className="h-6 w-6 animate-spin text-sky-400" />
            <div className="text-sm text-secondary">{runningTask.message}</div>
            {runningTask.totalWindows != null && runningTask.totalWindows > 0 && (() => {
              const completed = runningTask.completedWindows ?? 0
              const percent = Math.min(100, Math.round(completed / runningTask.totalWindows * 100))
              return (
                <div className="w-full max-w-sm space-y-1.5" role="status" aria-live="polite">
                  <div className="flex items-center justify-between text-[11px] text-muted">
                    <span>已完成 {completed}/{runningTask.totalWindows} 个窗口</span>
                    <span className="font-mono">{percent}%</span>
                  </div>
                  <div className="h-1.5 rounded-full bg-elevated overflow-hidden">
                    <div className="h-full bg-sky-400 transition-all" style={{ width: `${percent}%` }} />
                  </div>
                </div>
              )
            })()}
            <div className="text-[11px] text-muted">首次运行需要加载模型；回测窗口越多耗时越长，请保持页面打开</div>
          </section>
        ) : error ? (
          <section className="rounded-card border border-danger/25 bg-danger/5 p-5">
            <div className="flex items-center gap-2 text-sm text-danger">
              <AlertTriangle className="h-4 w-4" />{mode === 'backtest' ? '回测失败' : '预测失败'}
            </div>
            <p className="mt-2 text-xs text-secondary leading-relaxed">{error}</p>
          </section>
        ) : mode === 'backtest' && visibleBacktest ? (
          <BacktestResult result={visibleBacktest} />
        ) : mode === 'predict' && visiblePrediction ? (
          <PredictionResult result={visiblePrediction} />
        ) : (
          <EmptyState
            icon={mode === 'backtest' ? History : BrainCircuit}
            title={
              mode === 'backtest'
                ? (symbol ? `${name || symbol} · 设置区间后开始回测` : '选择一只股票开始回测')
                : (symbol ? `${name || symbol} · 设置参数后开始预测` : '选择一只股票开始预测')
            }
            hint={mode === 'backtest'
              ? '回测会在评估区间内滚动取预测起点，只用起点之前的数据推理，再与之后真实日 K 对比。结果包含 MAPE、随机游走基准、方向准确率和收益相关系数。'
              : 'Kronos 使用最近 N 根 K 线作为上下文，生成未来 K 线。可切换分钟、日线和月线；预测只做量价研究，不构成投资建议。'}
          />
        )}
      </div>
    </>
  )
}

function PredictionResult({ result }: { result: KronosPrediction }) {
  const metrics = result.metrics
  const changePct = metrics.change_pct
  const tone = changePct == null ? 'text-secondary' : changePct >= 0 ? 'text-bull' : 'text-bear'
  const changeLabel = changePct == null ? '—' : `${changePct >= 0 ? '+' : ''}${changePct.toFixed(2)}%`

  return (
    <div className="space-y-5">
      <section className="rounded-card border border-border/60 bg-surface/40 overflow-hidden">
        <div className="px-4 py-3 border-b border-border/40 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2 min-w-0">
            <LineChart className="h-4 w-4 text-sky-400 shrink-0" />
            <span className="text-sm font-medium text-foreground truncate">{result.name || result.symbol}</span>
            <span className="text-[10px] font-mono text-muted">{result.symbol}</span>
            <span className="text-[10px] rounded border border-border/60 px-1.5 py-0.5 text-muted">{result.timeframe_label}</span>
          </div>
          <div className="flex flex-wrap items-baseline gap-3 shrink-0 text-[10px] text-muted">
            <span>截至 {result.as_of}</span>
            {result.is_stale && (
              <span className="text-amber-300">
                数据落后 {result.stale_sessions} 个交易日
              </span>
            )}
            {result.calendar_source === 'weekday_approx' && (
              <span
                className="text-amber-300"
                title={result.calendar_approx_after ? `${result.calendar_approx_after} 之后按工作日近似` : '按工作日近似'}
              >
                日历近似
              </span>
            )}
            <span>上下文 {result.lookback} 根</span>
            <span>预测 {result.pred_len} 根</span>
            <span>{result.model.device}</span>
          </div>
        </div>
        <div className="p-3">
          <KronosChart
            history={result.history}
            forecast={result.forecast}
            timeframe={result.timeframe}
            height={500}
          />
        </div>
      </section>

      <div className="grid grid-cols-1 xl:grid-cols-[1fr_340px] gap-5 items-start">
        <section className="rounded-card border border-border/60 bg-surface/40 overflow-hidden">
          <div className="px-4 py-2.5 border-b border-border/40 flex items-center gap-2">
            <Activity className="h-3.5 w-3.5 text-sky-400" />
            <span className="text-xs font-medium text-foreground">量价解读</span>
          </div>
          <ul className="px-4 py-3 space-y-2">
            {result.analysis.map((line, index) => (
              <li key={index} className="flex gap-2 text-[12px] text-secondary leading-relaxed">
                <span className="mt-1.5 h-1 w-1 rounded-full bg-sky-400/70 shrink-0" />
                <span>{line}</span>
              </li>
            ))}
          </ul>
          <div className="px-4 pb-3 flex items-start gap-1.5 text-[10px] text-muted/80 leading-relaxed">
            <Info className="h-3 w-3 mt-0.5 shrink-0" />
            <span>{result.disclaimer}</span>
          </div>
        </section>

        <section className="rounded-card border border-border/60 bg-surface/40 overflow-hidden">
          <div className="px-4 py-2.5 border-b border-border/40 flex items-center gap-2">
            <TrendingUp className="h-3.5 w-3.5 text-sky-400" />
            <span className="text-xs font-medium text-foreground">预测指标</span>
          </div>
          <div className="p-3 grid grid-cols-2 gap-2">
            <Metric label="预测收盘" value={fmt(metrics.forecast_close)} />
            <Metric label="区间涨跌" value={changeLabel} valueClass={tone} />
            <Metric label="最高 / 最低" value={`${fmt(metrics.forecast_high)} / ${fmt(metrics.forecast_low)}`} small />
            <Metric label="最大回撤" value={metrics.max_drawdown_pct == null ? '—' : `${metrics.max_drawdown_pct.toFixed(2)}%`} valueClass="text-bear" />
            <Metric label="量能比" value={metrics.volume_ratio == null ? '—' : `${metrics.volume_ratio.toFixed(2)}×`} hint={metrics.volume_state} />
            <Metric label="量价组合" value={`${metrics.volume_state}${metrics.direction}`} small />
            <Metric label="预测波动" value={metrics.forecast_vol_pct == null ? '—' : `${metrics.forecast_vol_pct.toFixed(2)}%`} hint={metrics.hist_vol_pct == null ? undefined : `历史 ${metrics.hist_vol_pct.toFixed(2)}%`} />
            <Metric label="阳线 / 阴线" value={`${metrics.up_bars} / ${metrics.down_bars}`} hint="按收盘 vs 开盘" />
            <Metric
              label="涨跌停校验"
              value={metrics.price_limit_pct == null ? '不适用' : `±${metrics.price_limit_pct.toFixed(2)}%`}
              hint={metrics.limit_clipped ? '已修正超限价格' : '未触发'}
              small
            />
          </div>
        </section>
      </div>
    </div>
  )
}

function Metric({ label, value, hint, valueClass, small }: {
  label: string
  value: string
  hint?: string
  valueClass?: string
  small?: boolean
}) {
  return (
    <div className="rounded-lg border border-border/40 bg-elevated/20 px-2.5 py-2 min-w-0">
      <div className="text-[10px] text-muted truncate">{label}</div>
      <div className={`mt-0.5 font-mono font-semibold truncate ${small ? 'text-[11px]' : 'text-[15px]'} ${valueClass ?? 'text-foreground'}`}>{value}</div>
      {hint && <div className="text-[9px] text-muted/70 truncate">{hint}</div>}
    </div>
  )
}

function defaultTimeframes() {
  return [
    { value: '1m' as const, label: '1 分钟' },
    { value: '5m' as const, label: '5 分钟' },
    { value: '15m' as const, label: '15 分钟' },
    { value: '30m' as const, label: '30 分钟' },
    { value: '60m' as const, label: '60 分钟' },
    { value: '1d' as const, label: '日线' },
    { value: '1M' as const, label: '月线' },
  ]
}

function timeframeLabel(value: KronosTimeframe): string {
  return defaultTimeframes().find(item => item.value === value)?.label ?? value
}

function fmt(value: number | null | undefined): string {
  return value == null || !Number.isFinite(value) ? '—' : value.toFixed(2)
}

function clamp(value: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, value))
}

function isoDate(value: Date): string {
  const year = value.getFullYear()
  const month = String(value.getMonth() + 1).padStart(2, '0')
  const day = String(value.getDate()).padStart(2, '0')
  return `${year}-${month}-${day}`
}

function isoToday(): string {
  return isoDate(new Date())
}

function isoDaysAgo(days: number): string {
  const value = new Date()
  value.setDate(value.getDate() - days)
  return isoDate(value)
}
