// @vitest-environment node
import { describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import type { ColumnConfig, ColumnDisplayRule } from './list-columns'
import {
  buildExtColumnsParam, createComputedColumn, mergeColumns, restoreColumnsFromBaseline, supportsDisplayRule,
} from './list-columns'
import { resolveComputedPart, resolveDisplayValue, displayToneClass, parseComputedTemplate, hasDisplayRule, unmappedTemplateAliases } from './column-display'
import type { ComputedColumnPart } from './list-columns'
import { getSortValue } from './stock-table'
import { renderBuiltinDataCell, renderComputedCell } from '@/components/stock-table/primitives'
import { BUILTIN_COLUMNS } from './watchlist-columns'

function builtinCol(key: string, displayRule?: ColumnDisplayRule): ColumnConfig {
  return { id: `builtin:${key}`, source: { type: 'builtin', key }, label: key, visible: true, align: 'center', ...(displayRule ? { displayRule } : {}) }
}

function extCol(configId: string, fieldName: string, displayRule?: ColumnDisplayRule): ColumnConfig {
  return {
    id: `ext:${configId}:${fieldName}`,
    source: { type: 'ext', configId, fieldName, fieldType: 'BIGINT' },
    label: fieldName, visible: true, align: 'center',
    ...(displayRule ? { displayRule } : {}),
  }
}

// 通达信人气口径: rank_change = 当前名次 − 昨日名次 (负=上升)。
// 用户要求原值 −16 显示成红色 +16、原值 +20 显示成绿色 −20。
const RANK_CHANGE_RULE: ColumnDisplayRule = { expression: '-x', color: 'sign', plusSign: true }

describe('显示规则: resolveDisplayValue', () => {
  it('原值 −16 → "+16" 涨色(红); 原值 +20 → "−20" 跌色(绿)', () => {
    const col = extCol('tdx', 'rank_change', RANK_CHANGE_RULE)
    expect(resolveDisplayValue(-16, col)).toEqual({ value: 16, text: '+16', tone: 'pos' })
    expect(resolveDisplayValue(20, col)).toEqual({ value: -20, text: '-20', tone: 'neg' })
  })

  it('0 不着色也不带正号', () => {
    expect(resolveDisplayValue(0, extCol('tdx', 'rank_change', RANK_CHANGE_RULE))).toEqual({ value: 0, text: '0', tone: null })
  })

  it('只开着色不填表达式: 按原值正负着色', () => {
    const col = extCol('a', 'v', { color: 'invert' })
    expect(resolveDisplayValue(3, col)).toEqual({ value: 3, text: '3', tone: 'neg' })
    expect(resolveDisplayValue(-3, col)!.tone).toBe('pos')
  })

  it('只填表达式不开着色: 只变换', () => {
    const col = extCol('a', 'v', { expression: 'x * 100' })
    expect(resolveDisplayValue(0.5, col)).toEqual({ value: 50, text: '50', tone: null })
  })

  it('小数位: 缺省整数 0 位 / 小数 2 位, 可显式指定', () => {
    expect(resolveDisplayValue(2.3456, extCol('a', 'v', { expression: 'x' }))!.text).toBe('2.35')
    expect(resolveDisplayValue(2.3456, extCol('a', 'v', { expression: 'x', decimals: 3 }))!.text).toBe('2.346')
    expect(resolveDisplayValue(2.6, extCol('a', 'v', { expression: 'x', decimals: 0 }))!.text).toBe('3')
  })

  it('四舍五入到 0 时不出现 "-0"', () => {
    expect(resolveDisplayValue(-0.4, extCol('a', 'v', { expression: 'x', decimals: 0 }))!.text).toBe('0')
  })

  it('沿用扩展列的千分位设置', () => {
    const col = { ...extCol('a', 'v', { expression: 'x' }), extDisplay: { displayMode: 'text' as const, thousandSeparator: true } }
    expect(resolveDisplayValue(1234567, col)!.text).toBe('1,234,567')
  })

  it('无规则 / 非数值 / 结果非有限数 → null (调用方走默认渲染)', () => {
    expect(resolveDisplayValue(1, extCol('a', 'v'))).toBeNull()
    expect(resolveDisplayValue(1, extCol('a', 'v', { color: 'none' }))).toBeNull()
    expect(resolveDisplayValue(null, extCol('a', 'v', RANK_CHANGE_RULE))).toBeNull()
    expect(resolveDisplayValue('12', extCol('a', 'v', RANK_CHANGE_RULE))).toBeNull()
    expect(resolveDisplayValue(NaN, extCol('a', 'v', RANK_CHANGE_RULE))).toBeNull()
    expect(resolveDisplayValue(4, extCol('a', 'v', { expression: 'sqrt(-x)' }))).toBeNull()
    expect(resolveDisplayValue(1, extCol('a', 'v', { expression: '1/0' }))).toBeNull()
  })

  it('表达式非法时保留原值继续着色, 不打断渲染', () => {
    expect(resolveDisplayValue(-5, extCol('a', 'v', { expression: '-x +', color: 'sign' }))).toEqual({ value: -5, text: '-5', tone: 'neg' })
  })

  it('hasDisplayRule / displayToneClass', () => {
    expect(hasDisplayRule(undefined)).toBe(false)
    expect(hasDisplayRule({ color: 'none' })).toBe(false)
    expect(hasDisplayRule({ expression: ' ' })).toBe(false)
    expect(hasDisplayRule({ color: 'sign' })).toBe(true)
    expect(hasDisplayRule({ expression: 'x' })).toBe(true)
    expect(displayToneClass('pos')).toBe('text-bull')
    expect(displayToneClass('neg')).toBe('text-bear')
    expect(displayToneClass(null)).toBe('')
  })
})

describe('显示规则: 单元格渲染', () => {
  it('内置数值列配了规则后走规则渲染 (涨跌幅原值 0.0123 → +1.23), 着色随结果', () => {
    const col = builtinCol('pct', { expression: 'x * 100', color: 'sign', decimals: 2, plusSign: true })
    const html = renderToStaticMarkup(<table><tbody><tr>{renderBuiltinDataCell({ change_pct: 0.0123 }, col)}</tr></tbody></table>)
    expect(html).toContain('text-bull')
    expect(html).toContain('+1.23')
  })

  it('内置列没配规则时渲染不变 (涨跌幅仍是 +1.23%)', () => {
    const html = renderToStaticMarkup(<table><tbody><tr>{renderBuiltinDataCell({ change_pct: 0.0123 }, builtinCol('pct'))}</tr></tbody></table>)
    expect(html).toContain('+1.23%')
  })

  it('内置列值缺失时规则不适用, 仍显示 "—"', () => {
    const html = renderToStaticMarkup(<table><tbody><tr>{renderBuiltinDataCell({}, builtinCol('pct', { expression: 'x * 100' }))}</tr></tbody></table>)
    expect(html).toContain('—')
  })

  it('supportsDisplayRule: 图表/标签/文本类内置列不开放, 数值列与扩展列开放', () => {
    for (const key of ['symbol', 'signals', 'candle', 'intraday', 'strategies', 'score', 'added_at', 'action']) {
      expect(supportsDisplayRule(builtinCol(key)), key).toBe(false)
    }
    expect(supportsDisplayRule(builtinCol('pct'))).toBe(true)
    expect(supportsDisplayRule(extCol('a', 'v'))).toBe(true)
    expect(supportsDisplayRule(createComputedColumn([]))).toBe(false)
  })

  it('每个内置数值列的默认定义都不带规则 (规则是用户配置, 不内置)', () => {
    expect(BUILTIN_COLUMNS.some(c => c.displayRule)).toBe(false)
  })
})

describe('合成列', () => {
  const rank = extCol('tdx', 'rank')
  const rankChange = extCol('tdx', 'rank_change', RANK_CHANGE_RULE)
  const col: ColumnConfig = {
    ...createComputedColumn([], '人气(变化)'),
    computedConfig: {
      parts: [
        { alias: 'rank', columnId: rank.id, source: rank.source },
        { alias: 'rank_change', columnId: rankChange.id, source: rankChange.source },
      ],
      template: '{rank}({rank_change})',
    },
  }
  const columns = [rank, rankChange, col]
  const row = { symbol: '600000.SH', 'tdx__rank': 19, 'tdx__rank_change': -30 }

  it('createComputedColumn 生成唯一 id, key 为短名, 默认可见且无引用', () => {
    const a = createComputedColumn([])
    const b = createComputedColumn([a])
    const c = createComputedColumn([{ ...a, id: 'computed:c3', source: { type: 'computed', key: 'c3' } }, a])
    expect(a.id).toBe('computed:c1')
    expect(a.source).toEqual({ type: 'computed', key: 'c1' })
    expect(a.visible).toBe(true)
    expect(a.computedConfig).toEqual({ parts: [], template: '' })
    expect(b.id).toBe('computed:c2')
    expect(c.id).toBe('computed:c4')
  })

  it('parseComputedTemplate 切分文字与引用; 未登记的占位符按文字保留', () => {
    expect(parseComputedTemplate(col.computedConfig!)).toEqual([
      { kind: 'part', part: col.computedConfig!.parts[0] },
      { kind: 'text', text: '(' },
      { kind: 'part', part: col.computedConfig!.parts[1] },
      { kind: 'text', text: ')' },
    ])
    expect(parseComputedTemplate({ parts: [], template: '{a}{b}' })).toEqual([{ kind: 'text', text: '{a}' }, { kind: 'text', text: '{b}' }])
  })

  it('别名去空白后匹配; 别名重复时首个引用优先 (结果确定)', () => {
    const a = extCol('a', 'v')
    const b = extCol('b', 'v')
    const padded = { parts: [{ alias: ' x ', columnId: a.id, source: a.source }], template: '{x} { x }' }
    expect(parseComputedTemplate(padded).map(s => s.kind)).toEqual(['part', 'text', 'part'])
    const dup = {
      parts: [
        { alias: 'x', columnId: a.id, source: a.source },
        { alias: 'x', columnId: b.id, source: b.source },
      ],
      template: '{x}',
    }
    expect((parseComputedTemplate(dup)[0] as { part: ComputedColumnPart }).part.columnId).toBe(a.id)
  })

  it('unmappedTemplateAliases 列出模板里没有对应引用列的占位符', () => {
    const a = extCol('a', 'v')
    expect(unmappedTemplateAliases({ parts: [{ alias: 'a', columnId: a.id, source: a.source }], template: '{a}({b}){c}{ a }' })).toEqual(['b', 'c'])
    expect(unmappedTemplateAliases(col.computedConfig!)).toEqual([])
  })

  it('两张表的同名字段各取各的数据, 互不串扰 (绑定按表+字段, 不按字段名)', () => {
    // 实际场景: ext_tdxrq_shy313 与 ext_rqph_shy313 两张人气表都有 rank
    const tdxRank = extCol('ext_tdxrq_shy313', 'rank')
    const rqphRank = extCol('ext_rqph_shy313', 'rank')
    const both: ColumnConfig = {
      ...createComputedColumn([]),
      computedConfig: {
        parts: [
          { alias: 'rank', columnId: tdxRank.id, source: tdxRank.source },
          { alias: 'rqph.rank', columnId: rqphRank.id, source: rqphRank.source },
        ],
        template: '{rank}|{rqph.rank}',
      },
    }
    const row = { 'ext_tdxrq_shy313__rank': 19, 'ext_rqph_shy313__rank': 7 }
    const html = renderToStaticMarkup(<table><tbody><tr>{renderComputedCell(row, both, [tdxRank, rqphRank, both])}</tr></tbody></table>)
    expect(html.replace(/<[^>]+>/g, '')).toBe('19|7')
    expect(getSortValue(row, both)).toBe(19)
    expect(buildExtColumnsParam([both])).toBe('ext_tdxrq_shy313.rank,ext_rqph_shy313.rank')
  })

  it('引用段沿用被引用列的规则: 名次 19、变化原值 −30 → 19(+30), +30 为涨色', () => {
    const html = renderToStaticMarkup(<table><tbody><tr>{renderComputedCell(row, col, columns)}</tr></tbody></table>)
    expect(html).toContain('19')
    expect(html).toContain('(')
    expect(html).toContain('+30')
    expect(html).toContain('text-bull')
  })

  it('被引用列已不在列表里时按原值显示', () => {
    expect(resolveComputedPart(-30, undefined)).toEqual({ text: '-30', tone: null, missing: false })
    const html = renderToStaticMarkup(<table><tbody><tr>{renderComputedCell(row, col, [col])}</tr></tbody></table>)
    expect(html.replace(/<[^>]+>/g, '')).toBe('19(-30)')
  })

  it('引用值缺失显示 "—"; 文本列按文字拼接', () => {
    expect(resolveComputedPart(null, rankChange)).toEqual({ text: '—', tone: null, missing: true })
    expect(resolveComputedPart(undefined, rankChange).missing).toBe(true)
    expect(resolveComputedPart('概念A', undefined)).toEqual({ text: '概念A', tone: null, missing: false })
    expect(resolveComputedPart(2.5, undefined).text).toBe('2.50')
    expect(resolveComputedPart(true, undefined).text).toBe('是')
  })

  it('没配引用 / 空模板的合成列显示 "—"', () => {
    const empty = createComputedColumn([])
    const html = renderToStaticMarkup(<table><tbody><tr>{renderComputedCell({}, empty, [empty])}</tr></tbody></table>)
    expect(html).toContain('—')
    expect(renderComputedCell({}, rank, [rank])).toBeNull()
  })

  it('排序按首个引用列的原始值 (缺值与扩展列一致返回 undefined)', () => {
    expect(getSortValue(row, col)).toBe(19)
    expect(getSortValue({}, col)).toBeUndefined()
  })

  it('引用数量不限: 5 个引用 (扩展列 + 内置列混用) 全部渲染、全部取数', () => {
    const pct = builtinCol('pct', { expression: 'x * 100', decimals: 1, plusSign: true })
    const turnover = builtinCol('turnover')
    const concept = { ...extCol('gn', '概念'), source: { ...extCol('gn', '概念').source, fieldType: 'STRING' } }
    const many: ColumnConfig = {
      ...createComputedColumn([]),
      computedConfig: {
        parts: [
          { alias: 'rank', columnId: rank.id, source: rank.source },
          { alias: 'rank_change', columnId: rankChange.id, source: rankChange.source },
          { alias: 'pct', columnId: pct.id, source: pct.source },
          { alias: 'turnover', columnId: turnover.id, source: turnover.source },
          { alias: 'concept', columnId: concept.id, source: concept.source },
        ],
        template: '{rank}({rank_change}) {pct}% 换手{turnover} {concept}',
      },
    }
    const r = { 'tdx__rank': 19, 'tdx__rank_change': -30, change_pct: 0.0123, turnover_rate: 2.5, 'gn__概念': '算力' }
    const html = renderToStaticMarkup(<table><tbody><tr>{renderComputedCell(r, many, [rank, rankChange, pct, turnover, concept, many])}</tr></tbody></table>)
    // 无规则的引用沿用默认格式: 整数 0 位、小数 2 位
    expect(html.replace(/<[^>]+>/g, '')).toBe('19(+30) +1.2% 换手2.50 算力')
    expect(buildExtColumnsParam([many])).toBe('tdx.rank,tdx.rank_change,gn.概念')
  })

  it('buildExtColumnsParam 计入合成列引用的扩展字段, 即使引用列本身没显示; 已显示的不重复', () => {
    const hidden = columns.map(c => (c.source.type === 'ext' ? { ...c, visible: false } : c))
    expect(buildExtColumnsParam(hidden)).toBe('tdx.rank,tdx.rank_change')
    const rankShown = [rank, { ...rankChange, visible: false }, col]
    expect(buildExtColumnsParam(rankShown)).toBe('tdx.rank,tdx.rank_change')
    // 合成列隐藏时不再为它取数
    expect(buildExtColumnsParam([{ ...col, visible: false }, rank])).toBe('tdx.rank')
    // 引用列在列表里且配了取盘时刻: 沿用它的参数
    const snap = { ...extCol('jh', 'px'), visible: false, extDisplay: { displayMode: 'text' as const, snapshotAt: '09:20:00' } }
    const comp: ColumnConfig = {
      ...createComputedColumn([snap]),
      computedConfig: { parts: [{ alias: 'px', columnId: snap.id, source: snap.source }], template: '{px}' },
    }
    expect(buildExtColumnsParam([snap, comp])).toBe('jh.px@09:20:00')
  })

  it('mergeColumns 保留用户自建的合成列与内置列上的显示规则, 位置按用户保存顺序', () => {
    const saved = [col, builtinCol('pct', { expression: 'x * 100' }), { ...rankChange, visible: false }]
    const merged = mergeColumns(saved as ColumnConfig[], BUILTIN_COLUMNS, { pinnedFirstIds: [] })
    const byId = new Map(merged.map(c => [c.id, c]))
    expect(byId.get(col.id)).toBe(col)
    expect(byId.get('builtin:pct')!.displayRule).toEqual({ expression: 'x * 100' })
    expect(byId.get(rankChange.id)!.displayRule).toEqual(RANK_CHANGE_RULE)
    expect(merged[0]).toBe(col)
  })

  it('mergeColumns 丢弃没有 computedConfig 的坏合成列', () => {
    const broken: ColumnConfig = { ...col, computedConfig: undefined }
    expect(mergeColumns([broken], BUILTIN_COLUMNS).some(c => c.id === broken.id)).toBe(false)
  })

  it('restoreColumnsFromBaseline: 规则随快照恢复; 快照没有的合成列隐藏但保留定义', () => {
    const snapshot: ColumnConfig[] = [
      { ...col, visible: true },
      { ...rankChange, displayRule: { color: 'sign' } satisfies ColumnDisplayRule },
    ]
    const current: ColumnConfig[] = [
      { ...col, visible: false, computedConfig: { ...col.computedConfig!, template: '{rank}' } },
      { ...rankChange, displayRule: { expression: '-x', color: 'invert' }, visible: true },
      builtinCol('pct', { expression: 'x' }),
      createComputedColumn([col]),
    ]
    const restored = restoreColumnsFromBaseline(current, snapshot)!
    const byId = new Map(restored.map(c => [c.id, c]))
    expect(byId.get(col.id)!.visible).toBe(true)
    expect(byId.get(col.id)!.computedConfig!.template).toBe('{rank}({rank_change})')
    expect(byId.get(rankChange.id)!.displayRule).toEqual({ color: 'sign' })
    expect(byId.get(rankChange.id)!.visible).toBe(true)
    // 快照里没有: 内置列清掉规则; 新合成列隐藏但定义还在
    expect(byId.get('builtin:pct')!.displayRule).toBeUndefined()
    const extra = restored.find(c => c.source.type === 'computed' && c.id !== col.id)!
    expect(extra.visible).toBe(false)
    expect(extra.computedConfig).toEqual({ parts: [], template: '' })
  })
})
