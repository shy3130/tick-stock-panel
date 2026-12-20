// @vitest-environment jsdom
import { act, lazy, type ReactNode } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { QK } from '@/lib/queryKeys'
import type { api, Preferences } from '@/lib/api'
import { normalizeStockPreviewPeriods } from '@/lib/kline-periods'
import type { ColumnConfig } from '@/lib/stock-info-fields'
import type { FrontendSlotContextMap, FrontendSlotRegistration } from '@/extensions/types'
import type { Props } from './StockPreviewDialogContent'
import type { StockPanelSideContext } from './StockPanel'

vi.mock('./StockPanel', () => ({
  StockPanel: ({
    symbol, dateRange, strategyDate, infoBarOnly, customIndicators, visibleBars, prefetchSymbols,
    onCustomizeInfoBar, showInfoBarCustomizer, period, rangeControl,
    showIntraday, onToggleSideIntraday, onLatestPrice, minuteDays, minuteQueryDays, sidePanel, embedded, showMarkerToggle = true,
  }: {
    symbol: string
    dateRange: { start: string; end: string }
    strategyDate?: string
    infoBarOnly?: boolean
    prefetchSymbols?: string[]
    customIndicators?: boolean
    visibleBars?: number | 'all'
    onCustomizeInfoBar?: () => void
    showInfoBarCustomizer?: boolean
    period?: { id: string; label: string }
    rangeControl?: ReactNode
    showIntraday?: boolean
    onToggleSideIntraday?: () => void
    onLatestPrice?: (price: number | null) => void
    minuteDays?: number
    minuteQueryDays?: number
    embedded?: boolean
    showMarkerToggle?: boolean
    sidePanel?: { visible: boolean; id: string; render: (ctx: StockPanelSideContext) => ReactNode }
  }) => (
    <>
      {infoBarOnly ? (
        <div data-testid="resident-quote-bar" data-quote-end={dateRange.end} data-prefetch={prefetchSymbols?.join(',')}>
          <span>行情 {symbol}</span>
          <button type="button" onClick={() => onLatestPrice?.(28.5)}>模拟现价</button>
        </div>
      ) : (<>
        <div
          data-end={dateRange.end}
          data-strategy-date={strategyDate}
          data-custom-indicators={!!customIndicators}
          data-visible-bars={visibleBars}
          data-period-id={period?.id ?? 'daily'}
          data-minute-days={minuteDays ?? ''}
          data-minute-query-days={minuteQueryDays ?? ''}
          data-embedded={embedded || undefined}
          data-marker-toggle={showMarkerToggle}
          data-side-intraday={String(!!showIntraday)}
        >
          <span>{period?.label ?? '日'} {symbol} {dateRange.start}</span>
          {rangeControl}
          {onToggleSideIntraday && (
            <button type="button" aria-label={showIntraday ? '收起分时图' : '展开分时图'} onClick={onToggleSideIntraday}>
              分时开关
            </button>
          )}
        </div>
        {sidePanel?.visible && <section aria-label="右侧副面板" data-side-id={sidePanel.id}>
            {sidePanel.render({
              selectedDate: strategyDate ?? dateRange.end,
              anchorDate: strategyDate,
              linkedPrice: 21,
              loading: false,
              onPriceHover: () => {},
            })}
        </section>}
      </>)}
      {showInfoBarCustomizer !== false && onCustomizeInfoBar && (
        <button type="button" aria-label="自定义信息条" onClick={onCustomizeInfoBar} />
      )}
    </>
  ),
}))
vi.mock('./StockMultiDayIntradayChart', () => ({
  StockMultiDayIntradayChart: ({ symbol, days, asOf, customIndicators }: {
    symbol: string; days: number; asOf?: string; customIndicators?: boolean
  }) => <span data-minute-as-of={asOf} data-custom-indicators={!!customIndicators}>分钟线 {symbol} {days}日</span>,
}))
vi.mock('./StockIntradayChart', () => ({
  StockIntradayChart: ({ symbol, date, toolbarStart }: { symbol: string; date: string; toolbarStart?: ReactNode }) =>
    <>{toolbarStart}<span>当日分时 {symbol} {date}</span></>,
}))
vi.mock('./monitor/RuleEditor', () => ({ RuleEditor: () => <div data-testid="mock-rule-editor">规则编辑器</div> }))

const first = { symbol: '600000.SH', name: '浦发银行' }
const second = { symbol: '000001.SZ' }
let host: HTMLDivElement, root: Root, client: QueryClient

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.spyOn(window, 'scrollTo').mockImplementation(() => {})
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
  localStorage.clear()
  client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } })
  client.setQueryData(QK.watchlist, { symbols: [] })
  client.setQueryData(QK.monitorRules, { rules: [] })
  client.setQueryData(QK.customSignals, { signals: [] })
  client.setQueryData(QK.preferences, {})
  client.setQueryData(QK.capabilityMatrix, { capabilities: [{ id: 'minute', usable: true }] })
})

afterEach(() => {
  act(() => root.unmount())
  client.clear()
  host.remove()
  vi.restoreAllMocks()
  vi.resetModules()
})

async function setup(slots: FrontendSlotRegistration[] = [], strategyDate?: string, onClose = () => {}, navList = [first, second]) {
  const registry = await import('@/extensions/registry')
  if (slots.length) {
    await registry.loadFrontendExtensions({
      example: async () => ({ default: { id: 'example', apiVersion: 1, slots } }),
    })
  }
  registry.finalizeFrontendExtensions(new Set())
  expect(registry.getFrontendExtensionLoadErrors()).toEqual([])
  const { StockPreviewDialogContent } = await import('./StockPreviewDialogContent')
  const render = (stock: Pick<Props, 'symbol' | 'name'>) => {
    root.render(<MemoryRouter><QueryClientProvider client={client}>
      <StockPreviewDialogContent {...stock} strategyDate={strategyDate} onClose={onClose} navList={navList}
        onNavigate={(symbol, name) => render({ symbol, name })} />
    </QueryClientProvider></MemoryRouter>)
  }
  await act(async () => render(first))
  return (stock: Pick<Props, 'symbol' | 'name'>) => act(async () => render(stock))
}

function button(label: string, container: ParentNode = host) {
  const match = [...container.querySelectorAll('button')].find(el =>
    el.textContent?.trim() === label || el.title === label || el.getAttribute('aria-label') === label)
  if (!match) throw new Error(`找不到按钮 ${label}`)
  return match
}

function click(label: string) {
  act(() => button(label).click())
}

function menuButton(label: string) {
  const menu = host.querySelector('[role="menu"][aria-label="周期菜单"]')
  const match = [...(menu ?? host).querySelectorAll('button')].find(el => el.textContent?.trim() === label)
  if (!match) throw new Error(`找不到周期菜单按钮 ${label}`)
  return match
}

function tabs() {
  return [...host.querySelectorAll('[role=tab]')].map(el => el.textContent?.trim())
}

function panel() {
  return host.querySelector<HTMLElement>('[role=tabpanel]')!
}

function quoteBar() {
  return host.querySelector<HTMLElement>('[data-testid="resident-quote-bar"]')!
}

async function mockPreferenceSave() {
  const { api: clientApi } = await import('@/lib/api')
  vi.spyOn(clientApi, 'preferences').mockImplementation(async () => client.getQueryData<Preferences>(QK.preferences)!)
  return vi.spyOn(clientApi, 'updateStockPreviewPreferences').mockImplementation(async (
    patch: Parameters<typeof api.updateStockPreviewPreferences>[0],
  ) => {
    const prev = client.getQueryData<Preferences>(QK.preferences)!
    const updated = {
      ...patch,
      stock_preview_periods: normalizeStockPreviewPeriods({
        ...prev.stock_preview_periods,
        ...patch.stock_preview_periods,
      }),
    }
    client.setQueryData<Preferences>(QK.preferences, { ...prev, ...updated })
    return updated
  })
}

it('策略详情的日 K 覆盖较早的策略日并延伸到最新，切股和切换标签后分时仍使用策略日', async () => {
  const date = '2025-11-04'
  const today = '2026-11-06'
  vi.spyOn(Date, 'now').mockReturnValue(Date.parse(today + 'T04:00:00Z'))
  const render = await setup([], date)
  expect(panel().querySelector('[data-end]')?.getAttribute('data-end')).toBe(today)
  const start = panel().querySelector('[data-end]')!.textContent!.match(/\d{4}-\d{2}-\d{2}/)![0]
  expect(start <= date).toBe(true)
  expect(button('半年').getAttribute('aria-pressed')).toBe('false')
  expect(panel().querySelector('[data-strategy-date]')?.getAttribute('data-strategy-date')).toBe(date)

  click('分时')
  expect(quoteBar().getAttribute('data-quote-end')).toBe(date)
  expect(panel().textContent).toContain('当日分时 ' + first.symbol + ' ' + date)
  await render(second)
  expect(panel().textContent).toContain('当日分时 ' + second.symbol + ' ' + date)

  click('日')
  expect(panel().querySelector('[data-end]')?.getAttribute('data-end')).toBe(today)
  expect(panel().textContent).toContain(second.symbol + ' ' + start)
  click('半年')
  expect(panel().textContent).toContain(second.symbol + ' 2026-05-06')
  expect(button('半年').getAttribute('aria-pressed')).toBe('true')

  click('分时')
  expect(quoteBar().getAttribute('data-quote-end')).toBe(date)
  click('10日')
  expect(panel().textContent).toContain(`分钟线 ${second.symbol} 10日`)
  expect(panel().querySelector('[data-minute-as-of]')?.getAttribute('data-minute-as-of')).toBe(date)
  await render(first)
  expect(button('10日').getAttribute('aria-pressed')).toBe('true')
  expect(panel().textContent).toContain(`分钟线 ${first.symbol} 10日`)
  click('1日')
  expect(panel().textContent).toContain('当日分时 ' + first.symbol + ' ' + date)
})

it('当天策略默认打开当日分时，并可切换 5 日和 10 日', async () => {
  const date = '2026-11-06'
  vi.spyOn(Date, 'now').mockReturnValue(Date.parse(date + 'T04:00:00Z'))
  await setup([], date)
  expect(button('半年').getAttribute('aria-pressed')).toBe('true')
  expect(panel().textContent).toContain(first.symbol + ' 2026-05-06')
  click('分时')
  expect(panel().textContent).toContain('当日分时 ' + first.symbol + ' ' + date)
  expect(button('1日').getAttribute('aria-pressed')).toBe('true')
  for (const days of [5, 10]) {
    click(`${days}日`)
    expect(button(`${days}日`).getAttribute('aria-pressed')).toBe('true')
    expect(panel().textContent).toContain(`分钟线 ${first.symbol} ${days}日`)
    expect(panel().querySelector('[data-minute-as-of]')).toBeNull()
  }
})

it('没有扩展时，日 K 和分时正常切换，保留各自区间并刷新对应行情', async () => {
  await setup()
  const invalidate = vi.spyOn(client, 'invalidateQueries')
  expect(tabs()).toEqual(['日', '分时'])
  expect(button('日').getAttribute('aria-selected')).toBe('true')
  click('1年')
  const daily = panel().querySelector('[data-end]')!.textContent
  expect(daily).toContain('600000.SH')
  click('刷新')
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ['kline', first.symbol] })
  click('分时')
  click('5日')
  expect(panel().textContent).toContain('分钟线 600000.SH 5日')
  click('刷新')
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ['kline-minute-range', first.symbol] })
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ['kline-minute', first.symbol] })
  click('日')
  expect(panel().querySelector('[data-end]')!.textContent).toBe(daily)
  click('分时')
  expect(button('5日').getAttribute('aria-pressed')).toBe('true')
})

it('个股详情的日 K 首屏保持 60 根，半年和一年只控制加载区间', async () => {
  const render = await setup()
  const initial = panel().querySelector('[data-end]')!.textContent
  const visibleBars = () => panel().querySelector('[data-visible-bars]')?.getAttribute('data-visible-bars')
  expect(button('半年').getAttribute('aria-pressed')).toBe('true')
  expect(host.textContent).not.toContain('近60根')
  expect(visibleBars()).toBe('60')

  click('1年')
  const year = panel().querySelector('[data-end]')!.textContent
  expect(year).not.toBe(initial)
  expect(visibleBars()).toBe('60')
  await render(second)
  expect(panel().querySelector('[data-end]')!.textContent).toBe(year?.replace(first.symbol, second.symbol))
  expect(visibleBars()).toBe('60')

  click('半年')
  expect(panel().querySelector('[data-end]')!.textContent).toBe(initial?.replace(first.symbol, second.symbol))
  expect(visibleBars()).toBe('60')
  click('1年')
  await render({ symbol: null })
  await render(first)
  expect(panel().querySelector('[data-end]')!.textContent).toBe(initial)
  expect(button('半年').getAttribute('aria-pressed')).toBe('true')
  expect(visibleBars()).toBe('60')
})

it('日 K 自定义区间翻月和选日时保持打开，点击外部或按 Esc 可关闭', async () => {
  vi.spyOn(await import('@/lib/useQuoteClock'), 'useQuoteClock').mockReturnValue(Date.parse('2026-11-20T04:00:00Z'))
  await setup()
  const range = button('自定义日期区间')
  const mouseDown = (target: HTMLElement) => {
    act(() => { target.dispatchEvent(new MouseEvent('mousedown', { bubbles: true })) })
  }
  const clickCalendar = (label: string) => {
    // 日历挂在 body 上，单独调用 click() 会跳过关闭菜单的 mousedown。
    const target = button(label, document.body)
    mouseDown(target)
    act(() => target.click())
    expect(range.getAttribute('aria-expanded')).toBe('true')
  }

  click('自定义日期区间')
  click('2026-05-20')
  clickCalendar('上个月')
  clickCalendar('16')
  expect(panel().textContent).toContain(`${first.symbol} 2026-04-16`)
  mouseDown(quoteBar())
  expect(range.getAttribute('aria-expanded')).toBe('false')

  click('自定义日期区间')
  click('2026-11-20')
  clickCalendar('17')
  expect(panel().querySelector('[data-end]')?.getAttribute('data-end')).toBe('2026-11-17')
  expect(panel().textContent).toContain(`${first.symbol} 2026-04-16`)
  act(() => { document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' })) })
  expect(range.getAttribute('aria-expanded')).toBe('false')
})

it('首尾循环预加载相邻两只，保存关闭后仍能切股，重新打开设置保留选择', async () => {
  const save = await mockPreferenceSave()
  const list = [first, second, ...Array.from({ length: 8 }, (_, i) => ({ symbol: `stock-${i + 3}` }))]
  await setup([], undefined, undefined, list)
  expect(quoteBar().dataset.prefetch).toBe(`stock-10,${second.symbol}`)
  const toggle = () => host.querySelector<HTMLButtonElement>('[role="switch"][id$="-prefetch"]')!
  click('默认配置')
  expect(toggle().getAttribute('aria-checked')).toBe('true')
  expect(host.textContent).toContain('网络流量')
  act(() => toggle().click())
  click('取消')
  expect(quoteBar().dataset.prefetch).toBe(`stock-10,${second.symbol}`)
  click('默认配置')
  act(() => toggle().click())
  await act(async () => button('保存').click())
  expect(save).toHaveBeenCalledWith({ stock_preview_prefetch: false })
  await vi.waitFor(async () => {
    await act(async () => {})
    expect(quoteBar().dataset.prefetch).toBe('')
  })
  await act(async () => host.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowLeft', bubbles: true })))
  expect(quoteBar().textContent).toContain('stock-10')
  expect(quoteBar().dataset.prefetch).toBe('')
  click('默认配置')
  expect(toggle().getAttribute('aria-checked')).toBe('false')
  act(() => toggle().click())
  await act(async () => button('保存').click())
  await vi.waitFor(async () => {
    await act(async () => {})
    expect(quoteBar().dataset.prefetch).toBe(`stock-9,${first.symbol}`)
  })
})

it('两只股票时前后是同一只，只预加载一次', async () => {
  await setup()
  expect(quoteBar().dataset.prefetch).toBe(second.symbol)
})

it('在默认配置中保存首屏根数，失败保留草稿且加载区间不变', async () => {
  const { api } = await import('@/lib/api')
  vi.spyOn(api, 'preferences').mockImplementation(async () => client.getQueryData<Preferences>(QK.preferences)!)
  const save = vi.spyOn(api, 'updateStockPreviewDailyBars')
    .mockRejectedValueOnce(new Error('请重试'))
    .mockResolvedValue({ stock_preview_daily_bars: 85 })
  await setup()
  const display = () => panel().querySelector('[data-visible-bars]')?.getAttribute('data-visible-bars')
  const dialog = () => host.querySelector('[role="dialog"][aria-label="默认配置"]')
  const field = () => dialog()!.querySelector('input')!
  const initial = panel().querySelector('[data-end]')!.textContent

  click('默认配置')
  expect(field().value).toBe('60')
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(field(), '85')
    field().dispatchEvent(new Event('input', { bubbles: true }))
  })
  await act(async () => button('保存').click())
  expect(save).toHaveBeenCalledWith(85)
  await vi.waitFor(async () => {
    await act(async () => {})
    expect(dialog()!.querySelector('[role="alert"]')?.textContent).toBe('请重试')
  })
  expect(field().value).toBe('85')
  expect(display()).toBe('60')

  await act(async () => button('保存').click())
  expect(save).toHaveBeenLastCalledWith(85)
  await vi.waitFor(async () => {
    await act(async () => {})
    expect(dialog()).toBeNull()
    expect(display()).toBe('85')
  })
  expect(panel().querySelector('[data-end]')!.textContent).toBe(initial)
  click('默认配置')
  expect(field().value).toBe('85')
  await act(async () => document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })))
  expect(dialog()).toBeNull()
  expect(panel().querySelector('[data-end]')!.textContent).toBe(initial)
})

it('常驻报价条可打开扩展字段编辑器，且切分时与扩展标签时持续保留现价区', async () => {
  client.setQueryData(QK.extDataSchemaAll, { items: [] })
  await setup([{ name: 'stock-preview.tabs', id: 'auction', label: '竞价', component: () => <span>竞价内容</span> }])
  const dialog = () => host.querySelector('[role="dialog"][aria-label="信息条指标"]')

  for (const view of ['日', '分时', '竞价']) {
    if (view === '日' && button('日').getAttribute('aria-selected') === 'true') {
      // 已在日视图不重复触发菜单，直接检查常驻报价条
    } else {
      click(view)
    }
    expect(quoteBar()).not.toBeNull()
    const shortcut = host.querySelector<HTMLButtonElement>('button[aria-label="自定义信息条"]')
    expect(shortcut).not.toBeNull()
    await act(async () => {
      shortcut!.click()
      await import('./ListColumnCustomizerInner')
    })
    expect(dialog()).not.toBeNull()

    await act(async () => document.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true })))
    expect(host.textContent).toContain(first.symbol)
    await act(async () => document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })))
    expect(dialog()).toBeNull()
    expect(button(view).getAttribute('aria-selected')).toBe('true')
  }
})

it('从齿轮添加和隐藏扩展字段，保存失败可重试并保留旧默认方案与日 K 首屏', async () => {
  const { api } = await import('@/lib/api')
  const old: ColumnConfig = {
    id: 'ext:sector:industry', label: '行业', visible: true,
    source: { type: 'ext', configId: 'sector', fieldName: 'industry' },
  }
  const layout = { fields: [old], baseline: [old] }
  client.setQueryData(QK.preferences, { stock_info_bar_layout: layout })
  vi.spyOn(api, 'preferences').mockImplementation(async () => client.getQueryData<Preferences>(QK.preferences)!)
  const schema = { items: [{
    id: 'sector', label: '行业与题材', mode: 'snapshot',
    columns: [
      { name: 'industry', label: '行业', type: 'TEXT' },
      { name: 'theme', label: '题材', type: 'TEXT' },
    ],
  }] }
  client.setQueryData(QK.extDataSchemaAll, schema)
  vi.spyOn(api, 'extDataSchemaAll').mockResolvedValue(schema)
  const save = vi.spyOn(api, 'updateStockInfoBarLayout')
    .mockRejectedValueOnce(new Error('保存失败，请重试'))
    .mockImplementation(async next => ({ stock_info_bar_layout: next }))

  await setup()
  const dialog = () => host.querySelector('[role="dialog"][aria-label="信息条指标"]')
  const row = (id: string) => dialog()?.querySelector<HTMLElement>('[data-col-row="' + id + '"]')
  const openCustomizer = async () => {
    click('默认配置')
    await act(async () => button('自定义信息条').click())
    await vi.waitFor(async () => {
      await act(async () => {})
      expect(dialog()).not.toBeNull()
    })
  }
  await openCustomizer()
  expect(row(old.id)).not.toBeNull()
  act(() => row(old.id)!.querySelector<HTMLButtonElement>('button[title="移出列表"]')!.click())
  expect(row(old.id)).toBeNull()
  act(() => [...dialog()!.querySelectorAll('button')].find(el => el.textContent?.includes('行业与题材'))!.click())
  click('题材TEXT')
  expect(row('ext:sector:theme')).not.toBeNull()
  expect(save).not.toHaveBeenCalled()

  await act(async () => button('保存').click())
  await vi.waitFor(async () => {
    await act(async () => {})
    expect(dialog()?.querySelector('[role="alert"]')?.textContent).toBe('保存失败，请重试')
  })
  expect(row('ext:sector:theme')).not.toBeNull()
  expect(client.getQueryData<Preferences>(QK.preferences)?.stock_info_bar_layout).toEqual(layout)

  await act(async () => button('保存').click())
  await vi.waitFor(async () => {
    await act(async () => {})
    expect(dialog()).toBeNull()
  })
  const saved = client.getQueryData<Preferences>(QK.preferences)?.stock_info_bar_layout
  expect(saved?.fields).toEqual(expect.arrayContaining([
    { ...old, visible: false }, expect.objectContaining({ id: 'ext:sector:theme', visible: true }),
  ]))
  expect(saved?.baseline).toEqual([old])
  expect(panel().querySelector('[data-visible-bars]')?.getAttribute('data-visible-bars')).toBe('60')
  await openCustomizer()
  expect(row(old.id)).toBeNull()
  expect(row('ext:sector:theme')).not.toBeNull()
})

it('扩展按 order 和 id 追加，只有选中面板挂载，切股和重开遵循详情视图生命周期', async () => {
  const Research = vi.fn(({ symbol, name }: FrontendSlotContextMap['stock-preview.tabs']) =>
    <label>{symbol} {name ?? '无简称'}<input aria-label="草稿" /></label>)
  const Other = vi.fn(() => <div>其他面板</div>)
  const render = await setup([
    { name: 'stock-preview.tabs', id: 'daily', label: '研究', component: Research },
    { name: 'stock-preview.tabs', id: 'z', label: '附录', component: Other },
    { name: 'stock-preview.tabs', id: 'first', label: '概览', order: 1, component: Other },
    { name: 'stock-preview.footer', id: 'status', component: ({ view, periodId }) => <footer>{view}:{periodId}</footer> },
  ])
  expect(tabs()).toEqual(['日', '分时', '概览', '研究', '附录'])
  expect(Research).not.toHaveBeenCalled()
  expect(host.querySelector('footer')?.textContent).toBe('daily:daily')
  click('研究')
  expect(panel().getAttribute('aria-labelledby')).toBe(button('研究').id)
  expect(panel().textContent).toBe('600000.SH 浦发银行')
  expect(host.querySelector('footer, [aria-label="分时周期"], [title="刷新"]')).toBeNull()
  expect(host.querySelector('[aria-label="自定义日期区间"]')).toBeNull()
  panel().querySelector('input')!.value = '仅限第一只股票'
  await act(async () => {
    button('研究').dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }))
  })
  expect(button('研究').getAttribute('aria-selected')).toBe('true')
  expect(panel().textContent).toBe('000001.SZ 无简称')
  expect(panel().querySelector('input')!.value).toBe('')
  expect(Other).not.toHaveBeenCalled()
  click('分时')
  expect(panel().textContent).toContain('分钟线 000001.SZ')
  expect(host.querySelector('footer')?.textContent).toBe('intraday:intraday')
  click('日')
  expect(panel().textContent).toContain('日 000001.SZ')
  click('附录')
  expect(panel().textContent).toBe('其他面板')
  await render({ symbol: null })
  await render(first)
  expect(button('日').getAttribute('aria-selected')).toBe('true')
})

it('日 K 和分时直接提供自定义指标，并可切换到扩展标签', async () => {
  const render = await setup([{ name: 'stock-preview.tabs', id: 'research', label: '研究', component: () => <span>扩展面板</span> }])
  const modeSwitch = () => [...host.querySelectorAll('button')].find(button => button.textContent?.trim() === '自定义指标')
  expect(modeSwitch()).toBeUndefined()
  expect(panel().querySelector('[data-custom-indicators="true"]')).not.toBeNull()
  click('研究')
  expect(panel().textContent).toBe('扩展面板')
  click('分时')
  expect(modeSwitch()).toBeUndefined()
  expect(panel().querySelector('[data-custom-indicators="true"]')).not.toBeNull()
  await render(second)
  expect(panel().querySelector('[data-custom-indicators="true"]')).not.toBeNull()
  await render({ symbol: null })
  await render(first)
  expect(button('日').getAttribute('aria-selected')).toBe('true')
  expect(panel().querySelector('[data-custom-indicators="true"]')).not.toBeNull()
})

it('从历史策略打开时将交易日传给扩展页签，切股后仍用同一天', async () => {
  const component = ({ symbol, strategyDate }: FrontendSlotContextMap['stock-preview.tabs']) =>
    <span>{symbol} {strategyDate}</span>
  const date = '2026-12-04'
  const render = await setup([{ name: 'stock-preview.tabs', id: 'auction', label: '竞价', component }], date)
  click('竞价')
  expect(panel().textContent).toBe(`600000.SH ${date}`)
  await render(second)
  expect(panel().textContent).toBe(`000001.SZ ${date}`)
})

it('单个懒加载扩展的加载和渲染失败局限于面板，仍能切回内置图表', async () => {
  let fail!: (error: Error) => void
  const load = vi.fn(() => new Promise<{ default: () => null }>((_, reject) => { fail = reject }))
  await setup([{ name: 'stock-preview.tabs', id: 'broken', label: '研究', component: lazy(load) }])
  expect(load).not.toHaveBeenCalled()
  click('研究')
  expect(panel().querySelector('[role=status]')).not.toBeNull()
  const log = vi.spyOn(console, 'error').mockImplementation(() => {})
  await act(async () => fail(new Error('测试加载失败')))
  expect(panel().textContent).toContain('扩展 example 暂时不可用')
  expect(log).toHaveBeenCalled()
  click('分时')
  expect(panel().textContent).toContain('分钟线 600000.SH')
})

it('顶栏点击点位提醒按钮带入最新价与数量角标，且打开监控弹层按 ESC 只关监控弹层', async () => {
  client.setQueryData(QK.monitorRules, {
    rules: [{
      id: 'pa_1', name: '提醒1', enabled: true, scope: 'symbols', symbols: ['600000.SH'],
      type: 'price', logic: 'and',
      conditions: [{ field: 'close', op: '>=', value: 30 }],
    }],
  })
  const onClose = vi.fn()
  await setup([], undefined, onClose)

  expect(host.querySelector('[data-testid="price-alert-badge"]')?.textContent).toBe('1')

  click('模拟现价')
  const alertBtn = host.querySelector<HTMLButtonElement>('button[aria-label="点位提醒"]')
  expect(alertBtn).not.toBeNull()
  await act(async () => alertBtn!.click())

  const alertDialog = () => host.querySelector('[role="dialog"][aria-labelledby="price-alert-title"]')
  expect(alertDialog()).not.toBeNull()
  expect(alertDialog()!.textContent).toContain('28.50')

  await act(async () => document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })))
  expect(alertDialog()).toBeNull()
  expect(onClose).not.toHaveBeenCalled()

  click('加监控')
  expect(host.querySelector('[data-testid="mock-rule-editor"]')).not.toBeNull()
  await act(async () => document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })))
  await vi.waitFor(async () => {
    await act(async () => {})
    expect(host.querySelector('[data-testid="mock-rule-editor"]')).toBeNull()
  })
  expect(onClose).not.toHaveBeenCalled()

  await act(async () => document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })))
  expect(onClose).toHaveBeenCalledOnce()
})

it('主图周期菜单支持自定义试看、存为常用和分钟回看，并按配置默认展开副面板', async () => {
  const savePrefs = await mockPreferenceSave()

  await setup()
  // 默认极简顶栏为「日」「分时」，无孤立 ▾
  expect(tabs()).toEqual(['日', '分时'])
  expect(sidePanel()).not.toBeNull()

  // 激活态下直接点「日」即可展开分组胶囊面板，切到「周」后顶栏标签变为「周」且右侧分时默认收起
  click('日')
  act(() => menuButton('周').click())
  expect(panel().querySelector('[data-period-id="weekly"]')).not.toBeNull()
  expect(sidePanel()).toBeNull()
  expect(tabs()).toEqual(['周', '分时'])
  expect(button('5年').getAttribute('aria-pressed')).toBe('true')

  // 切到 1分（默认 5日，支持切换 1日）再切到 60分（默认 20日，支持切换 10日）
  click('更多周期')
  act(() => menuButton('1分').click())
  expect(panel().querySelector('[data-period-id="m1"]')).not.toBeNull()
  expect(panel().querySelector('[data-minute-days]')?.getAttribute('data-minute-days')).toBe('5')
  click('1日')
  expect(panel().querySelector('[data-minute-days]')?.getAttribute('data-minute-days')).toBe('1')

  click('更多周期')
  act(() => menuButton('60分').click())
  expect(panel().querySelector('[data-period-id="m60"]')).not.toBeNull()
  expect(panel().querySelector('[data-minute-days]')?.getAttribute('data-minute-days')).toBe('20')
  click('10日')
  expect(panel().querySelector('[data-minute-days]')?.getAttribute('data-minute-days')).toBe('10')

  // 就地临时查看 7 交易日：不自动写服务端，点击「存为常用」才持久化
  click('更多周期')
  const quickInput = host.querySelector<HTMLInputElement>('input[aria-label="临时周期数值"]')!
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(quickInput, '7')
    quickInput.dispatchEvent(new Event('input', { bubbles: true }))
  })
  await act(async () => button('查看').click())
  expect(panel().querySelector('[data-period-id="custom:7d"]')).not.toBeNull()
  expect(tabs()).toEqual(['7日', '分时'])
  expect(savePrefs).not.toHaveBeenCalled()

  click('更多周期')
  await act(async () => button('存为常用').click())
  expect(savePrefs).toHaveBeenCalledOnce()

  // 无分钟能力时分钟周期在胶囊面板置灰不可点
  await act(async () => {
    client.setQueryData(QK.capabilityMatrix, { capabilities: [{ id: 'minute', usable: false }] })
  })
  if (!host.querySelector('[role="menu"][aria-label="周期菜单"]')) {
    click('更多周期')
  }
  await vi.waitFor(async () => {
    await act(async () => {})
    expect((menuButton('60分') as HTMLButtonElement).disabled).toBe(true)
  })

  // 从面板底部进周期管理，把「周」钉上顶栏（平铺并排 + K 线组内保留 ▾）
  click('管理周期 / 钉选到顶栏…')
  const dialog = () => host.querySelector('[role="dialog"][aria-label="默认配置"]')!
  const placeSelect = dialog().querySelector<HTMLSelectElement>('select[aria-label="周 显示位置"]')!
  await act(async () => {
    placeSelect.value = 'pinned'
    placeSelect.dispatchEvent(new Event('change', { bubbles: true }))
  })
  await act(async () => button('保存').click())
  await vi.waitFor(async () => {
    await act(async () => {})
    expect(tabs()).toEqual(['日', '周', '分时'])
  })
})

function sidePanel() {
  return host.querySelector<HTMLElement>('section[aria-label="右侧副面板"]')
}

async function selectSide(label: string) {
  click('切换副面板')
  const option = await vi.waitFor(() => {
    const menu = host.querySelector('[role="menu"][aria-label="副面板内容"]')!
    const item = [...menu.querySelectorAll('button')].find(button => button.textContent?.trim() === label)
    expect(item?.disabled).toBe(false)
    return item!
  })
  await act(async () => option.click())
}

it('收起时保留顶栏入口，切换主图周期后仍可直接选副面板并展开', async () => {
  const onClose = vi.fn()
  await mockPreferenceSave()
  await setup([], undefined, onClose)
  const selector = button('切换副面板')
  const controls = host.querySelector('[role="group"][aria-label="副面板"]')
  expect(controls?.contains(selector)).toBe(true)
  expect(panel().contains(selector)).toBe(false)
  expect(panel().querySelector('[aria-label="收起分时图"], [aria-label="关闭副面板"]')).toBeNull()

  click('收起副面板')
  expect(sidePanel()).toBeNull()
  expect(button('展开副面板').getAttribute('aria-expanded')).toBe('false')
  expect(button('切换副面板')).toBe(selector)
  click('更多周期')
  act(() => menuButton('周').click())
  click('更多周期')
  act(() => menuButton('日').click())
  expect(sidePanel()).toBeNull()

  click('切换副面板')
  act(() => document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })))
  expect(selector.getAttribute('aria-expanded')).toBe('false')
  expect(onClose).not.toHaveBeenCalled()

  await selectSide('15分')
  await vi.waitFor(() => expect(sidePanel()?.querySelector('[data-period-id="m15"]')).not.toBeNull())
  expect(button('收起副面板').getAttribute('aria-expanded')).toBe('true')
  expect(document.activeElement).toBe(selector)
  click('收起副面板')
  click('展开副面板')
  expect(sidePanel()?.querySelector('[data-period-id="m15"]')).not.toBeNull()
})

it('默认并排显示单日分时，固定选项、指标模式和换位结果保存并跟随切股', async () => {
  const save = await mockPreferenceSave()
  const render = await setup()
  expect(sidePanel()?.textContent).toContain(`当日分时 ${first.symbol}`)
  await selectSide('15分')
  expect(save).toHaveBeenLastCalledWith({ stock_preview_periods: { side_panel: 'm15' } })
  expect(sidePanel()?.querySelector('[data-period-id="m15"]')).not.toBeNull()
  expect(sidePanel()?.querySelector('[data-period-id="m15"]')?.getAttribute('data-marker-toggle')).toBe('true')

  await selectSide('同步自定义指标')
  expect(save).toHaveBeenLastCalledWith({ stock_preview_periods: { side_indicator_mode: 'custom' } })
  await vi.waitFor(() => expect(sidePanel()?.querySelector('[data-custom-indicators="true"]')).not.toBeNull())
  await vi.waitFor(() => expect(button('互换主副周期').disabled).toBe(false))
  await act(async () => button('互换主副周期').click())
  expect(tabs()).toEqual(['15分', '分时'])
  await vi.waitFor(() => expect(sidePanel()?.querySelector('[data-period-id="daily"]')).not.toBeNull())
  expect(save).toHaveBeenLastCalledWith({ stock_preview_periods: { side_panel: 'daily' } })
  await render(second)
  expect(sidePanel()?.textContent).toContain(second.symbol)
  expect(sidePanel()?.querySelector('[data-period-id="daily"]')).not.toBeNull()
})

it('智能配对随主周期更新，双分钟图共用同一回看查询窗口', async () => {
  await mockPreferenceSave()
  await setup()
  await selectSide('智能配对')
  await vi.waitFor(() => expect(button('切换副面板').textContent).toContain('自动'))
  click('更多周期')
  act(() => menuButton('周').click())
  expect(sidePanel()?.querySelector('[data-period-id="daily"]')).not.toBeNull()

  click('更多周期')
  act(() => menuButton('60分').click())
  expect(sidePanel()?.querySelector('[data-period-id="m15"]')).not.toBeNull()
  await selectSide('5分')
  await vi.waitFor(() => {
    expect(panel().querySelector('[data-period-id="m60"]')?.getAttribute('data-minute-query-days')).toBe('20')
    const comparison = sidePanel()?.querySelector('[data-period-id="m5"]')
    expect(comparison?.getAttribute('data-minute-query-days')).toBe('20')
    expect(comparison?.getAttribute('data-minute-days')).toBe('10')
  })
})

it('冷启动等待默认周期，随后以同一窗口渲染两张分钟 K 线', async () => {
  const { api: clientApi } = await import('@/lib/api')
  let resolvePreferences!: (prefs: Preferences) => void
  vi.spyOn(clientApi, 'preferences').mockImplementation(() => new Promise(resolve => { resolvePreferences = resolve }))
  client.removeQueries({ queryKey: QK.preferences, exact: true })
  await setup()
  expect(panel().textContent).toContain('正在读取图表配置')
  expect(panel().querySelector('[data-period-id]')).toBeNull()
  await act(async () => resolvePreferences({
    stock_preview_periods: normalizeStockPreviewPeriods({ default_period: 'm60', side_panel: 'm5', side_intraday: 'always' }),
  } as Preferences))
  await vi.waitFor(() => {
    expect(panel().querySelector('[data-period-id="m60"]')?.getAttribute('data-minute-query-days')).toBe('20')
    expect(sidePanel()?.querySelector('[data-period-id="m5"]')?.getAttribute('data-minute-query-days')).toBe('20')
  })
})

it('按注册顺序显示副面板，传递日期与价格上下文，故障时仍可切回分时', async () => {
  const Research = vi.fn(({ symbol }: FrontendSlotContextMap['stock-preview.side-panels']) => <span>并排研究 {symbol}</span>)
  const date = '2025-11-04'
  await mockPreferenceSave()
  vi.spyOn(console, 'error').mockImplementation(() => {})
  const render = await setup([
    { name: 'stock-preview.side-panels', id: 'research', label: '研究', order: 10, component: Research },
    { name: 'stock-preview.side-panels', id: 'broken', label: '故障扩展', order: 20, component: () => { throw new Error('test') } },
  ], date)
  click('收起副面板')
  expect(sidePanel()).toBeNull()
  click('切换副面板')
  const extensionGroup = host.querySelector('[role="group"][aria-label="扩展面板"]')!
  expect([...extensionGroup.querySelectorAll('button')].map(item => item.textContent)).toEqual(['研究', '故障扩展'])
  await act(async () => button('研究').click())
  expect(Research.mock.lastCall?.[0]).toMatchObject({
    apiVersion: 1,
    symbol: first.symbol,
    name: first.name,
    strategyDate: date,
    selectedDate: date,
    linkedPrice: 21,
    onPriceHover: expect.any(Function),
    compact: true,
    height: 420,
  })
  await render(second)
  expect(sidePanel()?.textContent).toContain(`并排研究 ${second.symbol}`)
  await selectSide('故障扩展')
  await vi.waitFor(() => expect(sidePanel()?.textContent).toContain('扩展 example 暂时不可用'))
  expect(quoteBar().textContent).toContain(second.symbol)
  await selectSide('分时')
  await vi.waitFor(() => expect(sidePanel()?.textContent).toContain(`当日分时 ${second.symbol} ${date}`))
})
