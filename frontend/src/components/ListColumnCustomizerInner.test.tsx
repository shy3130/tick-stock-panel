// @vitest-environment jsdom
import { act, useState } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { buildExtColumnsParam, mergeColumns, refreshExtColumns, resolveExtBarColors, serializeColumns, type ColumnConfig } from '@/lib/list-columns'
import { ListColumnCustomizerInner } from './ListColumnCustomizerInner'

let root: Root | undefined
let host: HTMLDivElement
let client: QueryClient
let columns: ColumnConfig[]

const column = (fieldName = 'net'): ColumnConfig => ({
  id: `ext:flow:${fieldName}`, label: fieldName, visible: true, align: 'center',
  source: { type: 'ext', configId: 'flow', fieldName, fieldType: 'DOUBLE' },
  extDisplay: { displayMode: 'text', snapshotRender: 'bar', snapshotAt: '09:20:00', chartDays: 5 },
})

interface ExtraTable {
  id: string
  label: string
  columns: { name: string; label: string; type: string }[]
}

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.spyOn(window, 'scrollTo').mockImplementation(() => {})
  host = document.createElement('div')
  document.body.appendChild(host)
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
})

afterEach(async () => {
  if (root) await act(async () => root!.unmount())
  root = undefined
  client.clear()
  host.remove()
  vi.restoreAllMocks()
})

async function render({ granularity = 'intraday', timeField = 'ts', mode = 'timeseries', initial = [column()], openConfig = true, extraTables = [] }: {
  granularity?: 'daily' | 'intraday'; timeField?: string | null; mode?: string; initial?: ColumnConfig[]
  /** false=不自动展开首列配置 (初始没有可见列, 或要先点别处的场景) */
  openConfig?: boolean
  /** 追加到扩展表 schema 的额外表 (默认只有 flow.net 一张) */
  extraTables?: ExtraTable[]
} = {}) {
  const items = [
    {
      id: 'flow', label: '资金流', mode, time_field: timeField, granularity,
      columns: [{ name: 'net', label: 'net', type: 'DOUBLE' }],
    },
    ...(extraTables ?? []).map(t => ({ ...t, mode, time_field: timeField, granularity })),
  ]
  vi.spyOn(api, 'extDataSchemaAll').mockResolvedValue({ items })
  client.setQueryData(QK.extDataSchemaAll, { items })
  function Harness() {
    const [value, setValue] = useState(initial)
    columns = value
    return <ListColumnCustomizerInner open columns={value} groups={[]} onChange={setValue} onClose={() => {}} />
  }
  root = createRoot(host)
  await act(async () => {
    root!.render(<QueryClientProvider client={client}><Harness /></QueryClientProvider>)
  })
  if (!openConfig) return
  await act(async () => {
    host.querySelector<HTMLButtonElement>('[data-col-row] button[title="点击配置"]')!.click()
  })
}

async function select(label: string, value: string) {
  const input = host.querySelector<HTMLSelectElement>(`select[aria-label="${label}"]`)
  expect(input, `应能配置${label}`).not.toBeNull()
  await act(async () => {
    input!.value = value
    input!.dispatchEvent(new Event('change', { bubbles: true }))
  })
}

it('日 K 配色即时预览，保存后可恢复常规涨跌', async () => {
  await render({ initial: [{ id: 'builtin:candle', label: '日k', visible: true, source: { type: 'builtin', key: 'candle' } }] })
  const colors = () => [...host.querySelectorAll('rect:not([opacity])')].map(r => r.getAttribute('fill'))
  expect(colors()).not.toContain('#FACC15')
  await select('日 K 配色', 'events')
  expect(colors()).toEqual(expect.arrayContaining(['#FACC15', '#22D3EE', '#8B5CF6', '#2DD4BF']))
  expect(serializeColumns(columns)[0].candleConfig?.eventColors).toBe(true)
  await select('日 K 配色', 'direction')
  expect(colors()).not.toContain('#FACC15')
  expect(serializeColumns(columns)[0].candleConfig?.eventColors).toBe(false)
})

it('多盘列可按日展示并保存, 切回日内保留原取盘时刻与图形设置', async () => {
  await render()
  await select('显示周期', 'daily')
  expect(host.textContent).toContain('天数')
  expect(host.textContent).not.toContain('取盘时刻')
  expect(serializeColumns(columns)[0].extDisplay).toMatchObject({ seriesGranularity: 'daily', chartDays: 5 })
  expect(buildExtColumnsParam(columns)).toBe('flow.net')
  await select('显示周期', 'intraday')
  const kind = [...host.querySelectorAll('select')].find(el => [...el.options].some(o => o.value === 'bar'))!
  await act(async () => { kind.value = 'text'; kind.dispatchEvent(new Event('change', { bubbles: true })) })
  expect(host.textContent).toContain('取盘时刻')
  expect(columns[0].extDisplay).toMatchObject({ snapshotAt: '09:20:00', chartDays: 5 })
  expect(buildExtColumnsParam(columns)).toBe('flow.net@09:20:00')
})

it('整表默认按日, 有时间列时仍可让单列按日内展示', async () => {
  await render({ granularity: 'daily' })
  await select('显示周期', 'intraday')
  expect(host.textContent).not.toContain('天数')
  expect(columns[0].extDisplay?.seriesGranularity).toBe('intraday')
  await select('显示周期', 'auto')
  expect(host.textContent).toContain('天数')
  expect(columns[0].extDisplay?.seriesGranularity).toBeUndefined()
  expect(buildExtColumnsParam(columns, [{ id: 'flow', granularity: 'daily' }])).toBe('flow.net')
  expect(buildExtColumnsParam(columns, [{ id: 'flow', granularity: 'intraday' }])).toBe('flow.net@09:20:00')
})

it('每列单独选择周期, 不改同表的其他列或拉取配置', async () => {
  const savePull = vi.spyOn(api, 'extDataPullConfig')
  await render({ initial: [column(), column('ratio')] })
  await select('显示周期', 'daily')
  expect(columns[1].extDisplay?.seriesGranularity).toBeUndefined()
  expect(savePull).not.toHaveBeenCalled()
})

it('没有时间列时禁用日内选项, 按日仍然可选', async () => {
  await render({ granularity: 'daily', timeField: null })
  const input = host.querySelector<HTMLSelectElement>('select[aria-label="显示周期"]')
  expect(input).not.toBeNull()
  expect(input!.querySelector<HTMLOptionElement>('option[value="intraday"]')!.disabled).toBe(true)
  expect(input!.querySelector<HTMLOptionElement>('option[value="daily"]')!.disabled).toBe(false)
})

it('快照表不提供不存在的历史序列选项', async () => {
  await render({ mode: 'snapshot', timeField: null })
  expect(host.querySelector('select[aria-label="显示周期"]')).toBeNull()
  expect(host.querySelector('select[aria-label="柱状图配色"]')).toBeNull()
})

// 显示规则 (表达式 / 着色 / 小数位 / 正号): 每个数值列都能配, 存在列配置里而不是写死在代码里
async function type(selector: string, value: string) {
  const input = host.querySelector<HTMLInputElement>(selector)
  expect(input, `应能配置 ${selector}`).not.toBeNull()
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
  await act(async () => {
    setter.call(input, value)
    input!.dispatchEvent(new Event('input', { bubbles: true }))
  })
}

it('扩展数据柱状图可按列配置正负色，改名、切换周期或形态后仍保留配色', async () => {
  await render({ granularity: 'daily', initial: [column(), column('ratio')] })
  expect(host.querySelector<HTMLSelectElement>('select[aria-label="柱状图配色"]')?.value).toBe('sign')
  const preview = () => [...host.querySelectorAll('[aria-label="柱状图配色预览"] rect')].map(r => r.getAttribute('fill'))
  expect(preview()).toEqual(expect.arrayContaining(['#C74040', '#2D9B65']))
  await type('input[aria-label="正值颜色"]', '#ff8800')
  await type('input[aria-label="负值颜色"]', '#1188ff')
  expect(preview()).toEqual(expect.arrayContaining(['#ff8800', '#1188ff']))
  const saved = mergeColumns(JSON.parse(JSON.stringify(serializeColumns(columns))), [])
  const [renamed] = refreshExtColumns(saved, [{ id: 'flow', columns: [{ name: 'net', label: '偏差值' }] }])
  expect(renamed.label).toBe('偏差值')
  expect(renamed.extDisplay).toMatchObject({ chartDays: 5, barColorMode: 'sign' })
  expect(resolveExtBarColors(renamed.extDisplay)).toEqual({ positive: '#ff8800', negative: '#1188ff' })
  expect(columns[1]).toEqual(column('ratio'))
  await select('显示周期', 'intraday')
  await select('展示形态', 'line')
  expect(host.querySelector('input[type="color"]')).toBeNull()
  await select('展示形态', 'bar')
  expect(preview()).toEqual(expect.arrayContaining(['#ff8800', '#1188ff']))
  await act(async () => { [...host.querySelectorAll('button')].find(b => b.textContent === '恢复红绿')!.click() })
  expect(preview()).toEqual(expect.arrayContaining(['#C74040', '#2D9B65']))
  expect(columns[0].extDisplay).toMatchObject({ chartDays: 5, snapshotRender: 'bar', seriesGranularity: 'intraday' })
  expect(buildExtColumnsParam(columns)).toBe('flow.net@09:20:00,flow.ratio@09:20:00')
})

it('扩展柱状图可在正负分色和单色间切换，不影响文字着色规则', async () => {
  await render()
  expect(host.querySelectorAll('input[type="color"]')).toHaveLength(2)
  await select('着色', 'invert')
  await type('input[aria-label="正值颜色"]', '#ff8800')
  await select('柱状图配色', 'single')
  expect(host.querySelector('input[type="color"]')).toBeNull()
  expect(columns[0].extDisplay?.barColorMode).toBe('single')
  expect(columns[0].displayRule).toEqual({ color: 'invert' })
  await select('柱状图配色', 'sign')
  expect(host.querySelector<HTMLInputElement>('input[aria-label="正值颜色"]')?.value).toBe('#ff8800')
  await select('展示形态', 'text')
  expect(host.querySelector('select[aria-label="柱状图配色"]')).toBeNull()
})

it('扩展数值列可配显示规则: 原值 −16 经 -x 变 +16 并按正负着色, 预览同步', async () => {
  await render()
  expect(host.textContent).toContain('显示规则')
  await type('input[aria-label="显示表达式"]', '-x')
  await select('着色', 'sign')
  // 符号模板: 正数写 "+{n}" → 显示 +16
  await type('input[aria-label="符号模板 正"]', '+{n}')
  expect(columns[0].displayRule).toEqual({ expression: '-x', color: 'sign', format: { positive: '+{n}' } })
  // 示例原始值默认 −16 → 预览 +16 (涨色)
  const preview = host.querySelector('span.font-mono.tabular-nums')!
  expect(preview.textContent).toBe('+16')
  expect(preview.className).toContain('text-bull')
  // 面板里的「恢复默认」清掉规则 (连同扩展列的显示配置); 表头的同名按钮是整表恢复, 不在此列
  const panel = host.querySelector('input[aria-label="显示表达式"]')!.closest('div.space-y-2')!
  await act(async () => { [...panel.querySelectorAll('button')].find(b => b.textContent === '恢复默认')!.click() })
  expect(columns[0].displayRule).toBeUndefined()
  expect(columns[0].extDisplay).toBeUndefined()
})

it('内置数值列也开放配置齿轮与显示规则; 标签类列不开放', async () => {
  const pct: ColumnConfig = { id: 'builtin:pct', source: { type: 'builtin', key: 'pct' }, label: '涨跌幅', visible: true, align: 'center' }
  const signals: ColumnConfig = { id: 'builtin:signals', source: { type: 'builtin', key: 'signals' }, label: '信号', visible: true, align: 'center' }
  await render({ initial: [pct, signals] })
  const rows = [...host.querySelectorAll<HTMLElement>('[data-col-row]')]
  expect(rows[0].querySelector<HTMLButtonElement>('button.flex-1')!.disabled).toBe(false)
  expect(rows[1].querySelector<HTMLButtonElement>('button.flex-1')!.disabled).toBe(true)
  await type('input[aria-label="显示表达式"]', 'x * 100')
  expect(columns[0].displayRule).toEqual({ expression: 'x * 100' })
})

it('新建合成列 → 添加引用自动填别名与模板 → 改名改模板; 隐藏引用列时仍为其取数', async () => {
  const net = { ...column(), visible: false }
  await render({ initial: [net], openConfig: false })
  expect(host.textContent).toContain('合成列')
  await act(async () => { [...host.querySelectorAll('button')].find(b => b.textContent === '＋ 新建')!.click() })
  const createdId = columns.find(c => c.source.type === 'computed')!.id
  const created = () => columns.find(c => c.id === createdId)!
  expect(created()).toMatchObject({ id: 'computed:c1', visible: true, computedConfig: { parts: [], template: '' } })
  // 新建后配置面板直接展开
  expect(host.querySelector('select[aria-label="添加引用列"]')).not.toBeNull()
  await select('添加引用列', net.id)
  expect(created().computedConfig).toEqual({ parts: [{ alias: 'net', columnId: net.id, source: net.source }], template: '{net}' })
  await type('input[aria-label="合成列列名"]', '资金(净额)')
  await type('input[aria-label="合成列模板"]', '净{net}')
  expect(created().label).toBe('资金(净额)')
  expect(created().computedConfig!.template).toBe('净{net}')
  // 引用列本身隐藏: 合成列可见时后端仍需返回该字段, 且沿用引用列的取盘时刻
  expect(buildExtColumnsParam(columns)).toBe('flow.net@09:20:00')
  // 删除需确认: 取消保留, 确认移除
  vi.spyOn(window, 'confirm').mockReturnValue(false)
  const del = [...host.querySelectorAll('button')].find(b => b.textContent === '删除合成列')!
  await act(async () => { del.click() })
  expect(columns.some(c => c.id === createdId)).toBe(true)
  vi.mocked(window.confirm).mockReturnValue(true)
  await act(async () => { del.click() })
  expect(columns.some(c => c.id === createdId)).toBe(false)
})

it('表达式写错时面板给出原因, 列配置照常保存', async () => {
  await render()
  await type('input[aria-label="显示表达式"]', '-x +')
  expect(host.textContent).toContain('表达式不完整')
  expect(columns[0].displayRule).toEqual({ expression: '-x +' })
})

// 引用绑定: 别名是占位符与「表+字段」之间的桥, 两端要保持联动
async function newComputedThenRef(initial: ColumnConfig[], columnId: string, extraTables: ExtraTable[] = []) {
  await render({ initial, openConfig: false, extraTables })
  await act(async () => { [...host.querySelectorAll('button')].find(b => b.textContent === '＋ 新建')!.click() })
  await select('添加引用列', columnId)
  return columns.find(c => c.source.type === 'computed')!
}

it('改别名时模板里的占位符跟着改 (含清空重打), 绑定不会断', async () => {
  const net = { ...column(), visible: false }
  const created = await newComputedThenRef([net], net.id)
  const id = created.id
  await type('input[aria-label="合成列模板"]', '前{net}后')
  await type('input[aria-label="引用别名"]', '金额')
  expect(columns.find(c => c.id === id)!.computedConfig!.template).toBe('前{金额}后')
  // 清空别名再重打: 中间的空占位符也算同一处, 继续跟着走
  await type('input[aria-label="引用别名"]', '')
  expect(columns.find(c => c.id === id)!.computedConfig!.template).toBe('前{}后')
  await type('input[aria-label="引用别名"]', 'x')
  expect(columns.find(c => c.id === id)!.computedConfig!.template).toBe('前{x}后')
  expect(columns.find(c => c.id === id)!.computedConfig!.parts[0].alias).toBe('x')
})

it('两张表的同名字段: 第二个引用默认别名用「表id.字段名」, 引用行显示表 · 字段名', async () => {
  const net2: ColumnConfig = {
    id: 'ext:flow2:net', label: '净额2', visible: false, align: 'center',
    source: { type: 'ext', configId: 'flow2', fieldName: 'net', fieldType: 'DOUBLE' },
  }
  const created = await newComputedThenRef([column(), net2], 'ext:flow:net', [
    { id: 'flow2', label: '资金流2', columns: [{ name: 'net', label: 'net', type: 'DOUBLE' }] },
  ])
  await select('添加引用列', net2.id)
  const cfg = columns.find(c => c.id === created.id)!.computedConfig!
  expect(cfg.parts.map(p => p.alias)).toEqual(['net', 'flow2.net'])
  // 标签相同分不出表, 引用行按「表 · 字段名（标签）」显示
  expect(host.textContent).toContain('资金流 · net')
  expect(host.textContent).toContain('资金流2 · net（净额2）')
})

it('模板里写了没有对应引用列的占位符、或别名重复时给出提示', async () => {
  const net = { ...column(), visible: false }
  const net2 = { ...column('net2'), visible: false }
  const created = await newComputedThenRef([net, net2], net.id)
  await select('添加引用列', net2.id)
  await type('input[aria-label="合成列模板"]', '{net}({other})')
  expect(host.textContent).toContain('模板里的 {other} 没有对应的引用列')
  await type('input[aria-label="合成列模板"]', '{net}')
  expect(host.textContent).not.toContain('没有对应的引用列')
  // 第二条引用的别名改成和第一条一样 → 提示重复
  const secondAlias = host.querySelectorAll<HTMLInputElement>('input[aria-label="引用别名"]')[1]
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
  await act(async () => {
    setter.call(secondAlias, 'net')
    secondAlias.dispatchEvent(new Event('input', { bubbles: true }))
  })
  expect(columns.find(c => c.id === created.id)!.computedConfig!.parts.map(p => p.alias)).toEqual(['net', 'net'])
  expect(host.textContent).toContain('别名重复：net')
})
