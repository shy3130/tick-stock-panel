// @vitest-environment node
import { describe, expect, it } from 'vitest'
import { formatRuleNumber, hasDisplayRule, resolveDisplayValue } from './column-display'

/**
 * 名次类字段（如「人气变化」rank_change）的显示规则。
 *
 * 名次下降 = 人气上升，原始值方向与直觉相反，所以列配置用 expression: -x 把
 * 「上升为正」翻过来；再用 arrows 显示 ↑5 / ↓3，比 +5 / -3 更直观。
 */
describe('formatRuleNumber 箭头模式', () => {
  it('正数显示 ↑N，负数显示 ↓N，数值取绝对值', () => {
    expect(formatRuleNumber(5, 0, false, false, true)).toBe('↑5')
    expect(formatRuleNumber(-3, 0, false, false, true)).toBe('↓3')
  })

  it('0 不带箭头', () => {
    expect(formatRuleNumber(0, 0, false, false, true)).toBe('0')
  })

  it('四舍五入到 0 时不显示 -0 或箭头', () => {
    expect(formatRuleNumber(-0.4, 0, false, false, true)).toBe('0')
    expect(formatRuleNumber(0.4, 0, false, false, true)).toBe('0')
  })

  it('箭头优先于正号 (两者同时置位不出现 +↑5)', () => {
    expect(formatRuleNumber(5, 0, true, false, true)).toBe('↑5')
  })

  it('非箭头模式保持原有正负号行为', () => {
    expect(formatRuleNumber(5, 0, false, false, false)).toBe('5')
    expect(formatRuleNumber(-3, 0, false, false, false)).toBe('-3')
    expect(formatRuleNumber(5, 0, false, false, false)).toBe('5')
  })

  it('箭头模式下千分位仍生效', () => {
    expect(formatRuleNumber(1234, 0, false, true, true)).toBe('↑1,234')
    expect(formatRuleNumber(-1234, 0, false, true, true)).toBe('↓1,234')
  })

  it('小数位在箭头模式下保留', () => {
    expect(formatRuleNumber(1.26, 2, false, false, true)).toBe('↑1.26')
    expect(formatRuleNumber(-1.26, 2, false, false, true)).toBe('↓1.26')
  })
})

describe('resolveDisplayValue 与人气变化列配置', () => {
  const rankChangeRule = { expression: '-x', color: 'sign' as const, arrows: true }

  it('名次下降 (原始 +3) → 显示 ↓3 且着跌色', () => {
    const out = resolveDisplayValue(3, { displayRule: rankChangeRule })
    expect(out?.text).toBe('↓3')
    expect(out?.tone).toBe('neg')
  })

  it('名次上升 (原始 -5) → 显示 ↑5 且着涨色', () => {
    const out = resolveDisplayValue(-5, { displayRule: rankChangeRule })
    expect(out?.text).toBe('↑5')
    expect(out?.tone).toBe('pos')
  })

  it('名次不变 (原始 0) → 显示 0 不着色', () => {
    const out = resolveDisplayValue(0, { displayRule: rankChangeRule })
    expect(out?.text).toBe('0')
    expect(out?.tone).toBeNull()
  })

  it('非数字返回 null, 由调用方显示 —', () => {
    expect(resolveDisplayValue(null, { displayRule: rankChangeRule })).toBeNull()
    expect(resolveDisplayValue(Number.NaN, { displayRule: rankChangeRule })).toBeNull()
  })
})

describe('符号模板 format (取代 plusSign/arrows 布尔开关)', () => {
  it('自定义正负写法: 涨/跌文字', () => {
    const rule = { color: 'sign' as const,
      format: { positive: '涨{n}', negative: '跌{n}' } }
    expect(resolveDisplayValue(5, { displayRule: rule })?.text).toBe('涨5')
    expect(resolveDisplayValue(-3, { displayRule: rule })?.text).toBe('跌3')
  })

  it('后缀写法: {n}↑ / {n}↓', () => {
    const rule = { format: { positive: '{n}↑', negative: '{n}↓' } }
    expect(resolveDisplayValue(5, { displayRule: rule })?.text).toBe('5↑')
    expect(resolveDisplayValue(-3, { displayRule: rule })?.text).toBe('3↓')
  })

  it('零值可自定义 (如「持平」)', () => {
    const rule = { format: { zero: '持平' } }
    expect(resolveDisplayValue(0, { displayRule: rule })?.text).toBe('持平')
  })

  it('负数模板留空时回退默认带负号', () => {
    const rule = { format: { positive: '+{n}' } }
    expect(resolveDisplayValue(5, { displayRule: rule })?.text).toBe('+5')
    expect(resolveDisplayValue(-3, { displayRule: rule })?.text).toBe('-3')
  })

  it('模板不写 {n} 时数值仍拼上 (避免数字消失)', () => {
    const rule = { format: { positive: '↑' } }
    expect(resolveDisplayValue(5, { displayRule: rule })?.text).toBe('↑5')
  })

  it('format 优先于旧的 plusSign / arrows', () => {
    const rule = { plusSign: true, arrows: true, format: { positive: '{n}%' } }
    expect(resolveDisplayValue(5, { displayRule: rule })?.text).toBe('5%')
  })

  it('旧配置 plusSign=true 仍显示 +N (向后兼容)', () => {
    expect(resolveDisplayValue(16, { displayRule: { plusSign: true } })?.text).toBe('+16')
    expect(resolveDisplayValue(-20, { displayRule: { plusSign: true } })?.text).toBe('-20')
  })

  it('旧配置 arrows=true 仍显示 ↑N / ↓N (向后兼容)', () => {
    expect(resolveDisplayValue(5, { displayRule: { arrows: true } })?.text).toBe('↑5')
    expect(resolveDisplayValue(-3, { displayRule: { arrows: true } })?.text).toBe('↓3')
  })

  it('只配 format 也算规则生效 (会进 resolveDisplayValue)', () => {
    expect(hasDisplayRule({ format: { positive: '+{n}' } })).toBe(true)
    expect(hasDisplayRule({ format: {} })).toBe(false)
    expect(hasDisplayRule({ format: { positive: '  ' } })).toBe(false)
    expect(hasDisplayRule({ plusSign: true })).toBe(true)
    expect(hasDisplayRule({ arrows: true })).toBe(true)
  })

  it('千分位与小数位在模板下仍生效', () => {
    const rule = { format: { positive: '↑{n}' }, decimals: 2 }
    expect(resolveDisplayValue(1234.5, {
      displayRule: rule, extDisplay: { displayMode: 'text', thousandSeparator: true },
    })?.text).toBe('↑1,234.50')
  })
})
