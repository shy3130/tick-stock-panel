// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import {
  api,
  type KronosBacktest,
  type KronosBacktestWindow,
  type KronosPrediction,
  type KronosStatus,
} from '@/lib/api'
import { KronosPage } from './Page'
import { BacktestResult } from './BacktestResult'
import { BacktestWindowChart } from './BacktestWindowChart'

const chartMocks = vi.hoisted(() => ({
  initCount: 0,
  setOptionCalls: [] as unknown[],
}))

vi.mock('echarts', () => ({
  init: () => {
    chartMocks.initCount += 1
    return {
      setOption: vi.fn((option: unknown) => {
        chartMocks.setOptionCalls.push(option)
      }),
      resize: vi.fn(),
      dispose: vi.fn(),
    }
  },
}))

vi.mock('@/components/Toast', () => ({ toast: vi.fn() }))

const statusFixture: KronosStatus = {
  available: true,
  reason: null,
  model: 'NeoQuasar/Kronos-small',
  tokenizer: 'NeoQuasar/Kronos-Tokenizer-base',
  model_revision: 'a'.repeat(40),
  tokenizer_revision: 'b'.repeat(40),
  cache_dir: '/tmp/kronos-hub',
  loaded: false,
  device: null,
  load_error: null,
  last_load_attempt: null,
  min_context: 32,
  max_context: 512,
  max_pred_len: 60,
  timeframes: [
    { value: '1m', label: '1 分钟', default_lookback: 240, intraday: true },
    { value: '5m', label: '5 分钟', default_lookback: 240, intraday: true },
    { value: '15m', label: '15 分钟', default_lookback: 240, intraday: true },
    { value: '30m', label: '30 分钟', default_lookback: 240, intraday: true },
    { value: '60m', label: '60 分钟', default_lookback: 240, intraday: true },
    { value: '1d', label: '日线', default_lookback: 250, intraday: false },
    { value: '1M', label: '月线', default_lookback: 120, intraday: false },
  ],
}

function predictionFixture(): KronosPrediction {
  return {
    symbol: '600000.SH',
    name: '测试股份',
    asset_type: 'stock',
    timeframe: '1d',
    timeframe_label: '日线',
    lookback: 250,
    pred_len: 10,
    as_of: '2026-12-14',
    stale_sessions: 0,
    is_stale: false,
    calendar_source: 'local_known',
    calendar_approx_after: null,
    model: {
      id: 'NeoQuasar/Kronos-small',
      tokenizer: 'NeoQuasar/Kronos-Tokenizer-base',
      device: 'cpu',
      model_revision: 'a'.repeat(40),
      tokenizer_revision: 'b'.repeat(40),
    },
    history: [
      { t: '2026-12-14', open: 10, high: 10.5, low: 9.8, close: 10.2, volume: 1000, amount: 10200 },
    ],
    forecast: [
      { t: '2026-12-15', open: 10.2, high: 10.6, low: 10.1, close: 10.4, volume: 1100, amount: 11440 },
    ],
    metrics: {
      last_close: 10.2,
      forecast_close: 10.4,
      change_abs: 0.2,
      change_pct: 1.96,
      forecast_high: 10.6,
      forecast_low: 10.1,
      forecast_high_pct: 3.92,
      forecast_low_pct: -0.98,
      max_drawdown_pct: 0,
      hist_vol_pct: 1.2,
      forecast_vol_pct: 1.5,
      volume_ratio: 1.1,
      volume_state: '平量',
      direction: '上涨',
      up_bars: 1,
      down_bars: 0,
      slope_pct: 0.5,
      price_limit_pct: 10,
      price_limit_pct_by_bar: [10],
      limit_clipped: false,
    },
    analysis: ['测试预测解读'],
    disclaimer: '不构成投资建议',
  }
}

function backtestWindow(originDate: string, targetEnd: string): KronosBacktestWindow {
  return {
    origin_date: originDate,
    target_end_date: targetEnd,
    origin_close: 10,
    predicted_return_pct: 2.1,
    actual_return_pct: 1.2,
    direction_hit: true,
    bar_direction_hits: 2,
    bars: 2,
    mae: 0.2,
    rmse: 0.3,
    mape_pct: 1.5,
    baseline_mae: 0.4,
    baseline_rmse: 0.5,
    baseline_mape_pct: 2.5,
    volume_mape_pct: 3,
    price_limit_pct: 10,
    price_limit_pct_by_bar: [10, 10],
    limit_clipped: false,
    forecast: [
      { t: originDate, open: 10, high: 10.4, low: 9.9, close: 10.2, volume: 1000, amount: 10200 },
      { t: targetEnd, open: 10.2, high: 10.5, low: 10.1, close: 10.3, volume: 1100, amount: 11330 },
    ],
    actual: [
      { t: originDate, open: 10, high: 10.3, low: 9.9, close: 10.1, volume: 900, amount: 9090 },
      { t: targetEnd, open: 10.1, high: 10.4, low: 10, close: 10.15, volume: 950, amount: 9642 },
    ],
  }
}

function backtestFixture(): KronosBacktest {
  return {
    symbol: '600000.SH',
    name: '测试股份',
    asset_type: 'stock',
    timeframe: '1d',
    start_date: '2026-01-01',
    end_date: '2026-03-01',
    data_start: '2025-01-01',
    data_end: '2026-03-01',
    lookback: 120,
    pred_len: 2,
    step: 5,
    candidate_windows: 2,
    sampled: false,
    model: {
      id: 'NeoQuasar/Kronos-small',
      device: 'cpu',
      model_revision: 'a'.repeat(40),
      tokenizer_revision: 'b'.repeat(40),
    },
    windows: [
      backtestWindow('2026-01-02', '2026-01-05'),
      backtestWindow('2026-01-07', '2026-01-08'),
    ],
    aggregate: {
      windows: 2,
      bars: 4,
      mae: 0.2,
      rmse: 0.3,
      mape_pct: 1.5,
      baseline_mae: 0.4,
      baseline_rmse: 0.5,
      baseline_mape_pct: 2.5,
      skill_pct: 40,
      direction_accuracy_pct: 100,
      bar_direction_accuracy_pct: 100,
      volume_mape_pct: 3,
      return_pearson: 0.8,
      step_mape: [
        { step: 1, mape_pct: 1.2, baseline_mape_pct: 2.1 },
        { step: 2, mape_pct: 1.8, baseline_mape_pct: 2.9 },
      ],
    },
    warnings: [],
    disclaimer: '不构成投资建议',
  }
}

let host: HTMLDivElement
let root: Root
let client: QueryClient

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  sessionStorage.clear()
  localStorage.clear()
  localStorage.setItem('last_stock:kronos', JSON.stringify({ symbol: '600000.SH', name: '测试股份' }))
  chartMocks.initCount = 0
  chartMocks.setOptionCalls.length = 0
  vi.stubGlobal('ResizeObserver', class {
    observe() {}
    unobserve() {}
    disconnect() {}
  })
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity }, mutations: { retry: false } },
  })
  vi.spyOn(api, 'kronosStatus').mockResolvedValue(statusFixture)
  vi.spyOn(api, 'kronosPredict').mockResolvedValue(predictionFixture())
  vi.spyOn(api, 'kronosBacktest').mockResolvedValue(backtestFixture())
  vi.spyOn(api, 'kronosBacktestStream').mockImplementation(() => (async function* () {
    yield { type: 'accepted' as const, job_id: 'job-test' }
    yield { type: 'progress' as const, completed_windows: 2, total_windows: 2 }
    yield { type: 'done' as const, result: backtestFixture() }
  })())
})

afterEach(async () => {
  await act(async () => root.unmount())
  client.clear()
  host.remove()
  sessionStorage.clear()
  localStorage.clear()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

async function flush() {
  await act(async () => {
    await new Promise(resolve => setTimeout(resolve, 20))
  })
}

async function renderPage() {
  await act(async () => {
    root.render(
      <QueryClientProvider client={client}>
        <KronosPage />
      </QueryClientProvider>,
    )
  })
  await flush()
  await flush()
}

function button(label: string, container: ParentNode = host): HTMLButtonElement {
  const found = [...container.querySelectorAll('button')].find(
    element => element.textContent?.trim() === label,
  )
  expect(found, `button: ${label}`).toBeTruthy()
  return found as HTMLButtonElement
}

async function click(label: string, container: ParentNode = host) {
  await act(async () => button(label, container).click())
  await flush()
}

async function setValue(selector: string, value: string) {
  const element = host.querySelector(selector) as HTMLInputElement | HTMLSelectElement
  expect(element).toBeTruthy()
  await act(async () => {
    Object.getOwnPropertyDescriptor(
      element instanceof HTMLSelectElement ? HTMLSelectElement.prototype : HTMLInputElement.prototype,
      'value',
    )!.set!.call(element, value)
    element.dispatchEvent(new Event(element instanceof HTMLSelectElement ? 'change' : 'input', { bubbles: true }))
  })
  await flush()
}

async function mountCustom(element: JSX.Element) {
  await act(async () => root.render(element))
  await flush()
}

it('clicking the selected mode and timeframe keeps the prediction result and parameters', async () => {
  await renderPage()
  await setValue('#kronos-lookback', '320')
  expect(host.textContent).toContain('上下文 320 根')

  await click('开始预测')
  expect(host.textContent).toContain('测试预测解读')

  await click('单次预测')
  expect(host.textContent).toContain('测试预测解读')
  expect(host.textContent).toContain('上下文 320 根')

  await click('日线')
  expect(host.textContent).toContain('测试预测解读')
  expect(host.textContent).toContain('上下文 320 根')
})

it('does not clear the current mode error when clicking the selected mode again', async () => {
  vi.mocked(api.kronosPredict).mockRejectedValueOnce(new Error('推理服务暂时异常'))
  await renderPage()
  await click('开始预测')
  expect(host.textContent).toContain('推理服务暂时异常')

  await click('单次预测')
  expect(host.textContent).toContain('推理服务暂时异常')
})

it('keeps prediction and backtest results when switching modes', async () => {
  await renderPage()
  await click('开始预测')
  expect(host.textContent).toContain('测试预测解读')

  await click('历史准确率回测')
  expect(host.textContent).not.toContain('测试预测解读')
  await click('开始回测')
  expect(host.textContent).toContain('逐窗口误差')

  await click('单次预测')
  expect(host.textContent).toContain('测试预测解读')
  await click('历史准确率回测')
  expect(host.textContent).toContain('逐窗口误差')
})

it('shows backtest window progress from the streaming endpoint', async () => {
  let finish!: () => void
  vi.mocked(api.kronosBacktestStream).mockImplementationOnce(() => (async function* () {
    yield { type: 'accepted' as const, job_id: 'job-progress' }
    yield { type: 'progress' as const, completed_windows: 1, total_windows: 3 }
    yield { type: 'progress' as const, completed_windows: 2, total_windows: 3 }
    await new Promise<void>(resolve => { finish = resolve })
    yield { type: 'done' as const, result: backtestFixture() }
  })())

  await renderPage()
  await click('历史准确率回测')
  await click('开始回测')
  expect(host.textContent).toContain('已完成 2/3 个窗口')
  expect(host.textContent).toContain('67%')

  await act(async () => finish())
  await flush()
  expect(host.textContent).toContain('逐窗口误差')
})

it('aborts the backtest stream and returns to a retryable state', async () => {
  let capturedSignal: AbortSignal | undefined
  vi.mocked(api.kronosBacktestStream).mockImplementationOnce((_body, signal) => {
    capturedSignal = signal
    return (async function* () {
      yield { type: 'accepted' as const, job_id: 'job-cancel' }
      yield { type: 'progress' as const, completed_windows: 1, total_windows: 3 }
      await new Promise<void>((_resolve, reject) => {
        signal?.addEventListener('abort', () => {
          const error = new Error('Aborted')
          error.name = 'AbortError'
          reject(error)
        })
      })
    })()
  })

  await renderPage()
  await click('历史准确率回测')
  await click('开始回测')
  expect(host.textContent).toContain('已完成 1/3 个窗口')
  expect(host.textContent).toContain('回测中…')

  await click('取消')
  expect(capturedSignal?.aborted).toBe(true)
  expect(host.textContent).not.toContain('回测中…')
  expect(host.textContent).not.toContain('回测失败')
  expect(button('开始回测').disabled).toBe(false)

  vi.mocked(api.kronosBacktestStream).mockImplementationOnce(() => (async function* () {
    yield { type: 'accepted' as const, job_id: 'job-retry' }
    yield { type: 'done' as const, result: backtestFixture() }
  })())
  await click('开始回测')
  expect(host.textContent).toContain('逐窗口误差')
})

it('archives an in-flight prediction when switching to backtest mode', async () => {
  let resolvePrediction!: (value: KronosPrediction) => void
  vi.mocked(api.kronosPredict).mockImplementationOnce(() => new Promise((resolve) => {
    resolvePrediction = resolve
  }))
  await renderPage()
  await click('开始预测')
  expect(host.textContent).toContain('Kronos 正在生成未来')

  await click('历史准确率回测')
  await act(async () => resolvePrediction(predictionFixture()))
  await flush()

  expect(host.textContent).not.toContain('测试预测解读')
  await click('单次预测')
  expect(host.textContent).toContain('测试预测解读')
})

it('restores results after unmount and hides them when parameters change', async () => {
  await renderPage()
  await click('开始预测')
  expect(host.textContent).toContain('测试预测解读')
  expect(api.kronosPredict).toHaveBeenCalledTimes(1)

  await act(async () => root.unmount())
  client.clear()
  host.remove()
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity }, mutations: { retry: false } },
  })
  await renderPage()
  expect(host.textContent).toContain('测试预测解读')
  expect(api.kronosPredict).toHaveBeenCalledTimes(1)

  await setValue('#kronos-lookback', '320')
  expect(host.textContent).not.toContain('测试预测解读')
  expect(host.textContent).toContain('设置参数后开始预测')
})

it('cancels an in-flight request and returns to a retryable state', async () => {
  let capturedSignal: AbortSignal | undefined
  vi.mocked(api.kronosPredict).mockImplementationOnce((_body, signal) => {
    capturedSignal = signal
    return new Promise((_resolve, reject) => {
      signal?.addEventListener('abort', () => {
        const error = new Error('Aborted')
        error.name = 'AbortError'
        reject(error)
      })
    })
  })
  await renderPage()
  await click('开始预测')
  expect(host.textContent).toContain('预测中…')
  expect(button('取消')).toBeTruthy()

  await click('取消')
  expect(capturedSignal?.aborted).toBe(true)
  expect(host.textContent).not.toContain('预测中…')
  expect(host.textContent).not.toContain('预测失败')
  expect(button('开始预测').disabled).toBe(false)

  vi.mocked(api.kronosPredict).mockResolvedValueOnce(predictionFixture())
  await click('开始预测')
  expect(host.textContent).toContain('测试预测解读')
})

it('aborts an in-flight request on unmount', async () => {
  let capturedSignal: AbortSignal | undefined
  vi.mocked(api.kronosPredict).mockImplementationOnce((_body, signal) => {
    capturedSignal = signal
    return new Promise(() => {})
  })
  await renderPage()
  await click('开始预测')
  expect(capturedSignal).toBeTruthy()
  await act(async () => root.unmount())
  expect(capturedSignal?.aborted).toBe(true)
})

it('shows the status error state with retry instead of default footer values', async () => {
  vi.mocked(api.kronosStatus).mockRejectedValueOnce(new Error('404 Not Found'))
  await renderPage()
  expect(host.textContent).toContain('Kronos 状态加载失败')
  expect(host.textContent).toContain('404 Not Found')
  expect(host.textContent).not.toContain('NeoQuasar/Kronos-small')

  await click('重试')
  expect(host.textContent).not.toContain('Kronos 状态加载失败')
  expect(host.textContent).toContain('NeoQuasar/Kronos-small')
})

it('shows load_error reason and disables actions instead of reporting available', async () => {
  vi.mocked(api.kronosStatus).mockResolvedValue({
    ...statusFixture,
    available: false,
    reason: '最近加载失败: 权重键不匹配',
    load_error: '权重键不匹配',
    last_load_attempt: '2026-12-15T01:02:03+00:00',
  })
  await renderPage()
  expect(host.textContent).toContain('Kronos 模型加载失败')
  expect(host.textContent).toContain('权重键不匹配')
  expect(host.textContent).toContain('2026-12-15T01:02:03+00:00')
  expect(host.textContent).not.toContain('未加载 · 首次调用时加载')
  expect(button('开始预测').disabled).toBe(true)
})

it('allows ETF and index search in predict mode but keeps backtest stock-only', async () => {
  const search = vi.spyOn(api, 'instrumentSearch').mockResolvedValue({ results: [] })
  await renderPage()
  await setValue('#kronos-symbol-search', '600000')
  await flush()
  expect(search).toHaveBeenLastCalledWith('600000', 20, 'stock,etf,index')

  await setValue('#kronos-symbol-search', '')
  await click('历史准确率回测')
  await setValue('#kronos-symbol-search', '510300')
  await flush()
  expect(search).toHaveBeenLastCalledWith('510300', 20, 'stock')
  expect(host.textContent).toContain('仅 A 股正股')
})

it('associates labels with controls and exposes pressed states', async () => {
  await renderPage()
  expect(host.querySelector('label[for="kronos-symbol-search"]')?.textContent).toContain('标的')
  expect(host.querySelector('label[for="kronos-lookback"]')?.textContent).toContain('上下文')
  expect(host.querySelector('label[for="kronos-pred-len"]')?.textContent).toContain('预测根数')
  expect(host.querySelector('label[for="kronos-sample-count"]')?.textContent).toContain('采样路径')
  expect(button('单次预测').getAttribute('aria-pressed')).toBe('true')
  expect(button('历史准确率回测').getAttribute('aria-pressed')).toBe('false')
  expect(button('日线').getAttribute('aria-pressed')).toBe('true')

  await click('历史准确率回测')
  expect(button('历史准确率回测').getAttribute('aria-pressed')).toBe('true')
  expect(host.querySelector('label[for="kronos-bt-start"]')).toBeTruthy()
  expect(host.querySelector('label[for="kronos-bt-end"]')).toBeTruthy()
  expect(host.querySelector('label[for="kronos-bt-step"]')).toBeTruthy()
  expect(host.querySelector('label[for="kronos-bt-max-windows"]')).toBeTruthy()
})

it('supports keyboard selection on backtest window rows with visible selected state', async () => {
  await mountCustom(<BacktestResult result={backtestFixture()} />)
  const rows = [...host.querySelectorAll<HTMLTableRowElement>('tbody tr[role="button"]')]
  expect(rows).toHaveLength(2)
  expect(rows[0].tabIndex).toBe(0)
  expect(rows[0].getAttribute('aria-pressed')).toBe('true')
  expect(rows[1].getAttribute('aria-pressed')).toBe('false')

  await act(async () => {
    rows[1].dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }))
  })
  await flush()
  expect(rows[1].getAttribute('aria-pressed')).toBe('true')
  expect(rows[1].className).toContain('ring-sky-400')

  await act(async () => {
    rows[0].dispatchEvent(new KeyboardEvent('keydown', { key: ' ', bubbles: true }))
  })
  await flush()
  expect(rows[0].getAttribute('aria-pressed')).toBe('true')
})

it('warns on backtest chart length mismatch and uses forecast timestamps for labels', async () => {
  const mismatched = { ...backtestWindow('2026-01-02', '2026-01-05') }
  mismatched.forecast = mismatched.forecast.slice(0, 1)
  await mountCustom(<BacktestWindowChart window={mismatched} />)
  expect(host.querySelector('[role="alert"]')?.textContent).toContain('长度不一致')

  const valid = backtestWindow('2026-01-02', '2026-01-05')
  valid.forecast = valid.forecast.map((bar, index) => ({
    ...bar,
    t: index === 0 ? '2026-02-01' : '2026-02-02',
  }))
  await mountCustom(<BacktestWindowChart window={valid} />)
  expect(host.querySelector('[role="alert"]')).toBeNull()
  expect(chartMocks.initCount).toBe(1)
  const latestOption = chartMocks.setOptionCalls.at(-1) as { xAxis: { data: string[] } }
  expect(latestOption.xAxis.data).toEqual(['2026-02-01', '2026-02-02'])
})
