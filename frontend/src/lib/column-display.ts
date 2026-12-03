/**
 * 列显示规则与合成列的纯逻辑（无 JSX）：规则解析、数值格式化、合成模板切分。
 * 单元格渲染（primitives / 自选页 / 策略页）共用同一份，避免各处口径漂移。
 */

import type {
  ColumnConfig, ColumnDisplayRule, ColumnNumberFormat, ComputedColumnConfig, ComputedColumnPart,
} from './list-columns'
import { compileDisplayExpression } from './display-expression'
import { formatExtNumber } from './format'
import { getSortValue } from './stock-table'

/** 着色方向: pos=涨色(红), neg=跌色(绿)。A 股语义红涨绿跌 */
export type DisplayTone = 'pos' | 'neg'

export interface ResolvedDisplayValue {
  /** 变换后的显示值 */
  value: number
  text: string
  tone: DisplayTone | null
}

/** 规则是否生效：有表达式、有符号模板，或开启了着色 */
export function hasDisplayRule(rule: ColumnDisplayRule | undefined): boolean {
  if (!rule) return false
  const hasFormat = !!rule.format
    && Object.values(rule.format).some(v => !!v?.trim())
  return (
    !!rule.expression?.trim() || rule.color === 'sign' || rule.color === 'invert'
    || hasFormat || !!rule.plusSign || !!rule.arrows
  )
}

/** 按列的显示规则把原始数值变成文本与着色方向。
 *  返回 null = 规则不适用（无规则 / 非数值 / 结果非有限数），调用方走默认渲染。
 *  表达式非法时保留原值只做着色，不让一个手误把整列渲染打断。 */
export function resolveDisplayValue(
  raw: unknown,
  col: Pick<ColumnConfig, 'displayRule' | 'extDisplay'>,
): ResolvedDisplayValue | null {
  if (typeof raw !== 'number' || !Number.isFinite(raw)) return null
  const rule = col.displayRule
  if (!hasDisplayRule(rule)) return null
  let value = raw
  if (rule!.expression?.trim()) {
    const compiled = compileDisplayExpression(rule!.expression)
    if (compiled && 'fn' in compiled) value = compiled.fn(raw)
    if (!Number.isFinite(value)) return null
  }
  // "-x" 在 x=0 时得到 -0; 统一成 +0, 否则调用方 Object.is 比较会出意外
  if (value === 0) value = 0
  const decimals = rule!.decimals ?? (Number.isInteger(value) ? 0 : 2)
  return {
    value,
    text: formatRuleNumber(
      value, decimals, !!rule!.plusSign, !!col.extDisplay?.thousandSeparator,
      !!rule!.arrows, rule!.format,
    ),
    tone: toneOf(value, rule!.color),
  }
}

function toneOf(value: number, color: ColumnDisplayRule['color'] | undefined): DisplayTone | null {
  if (value === 0) return null
  const positive = value > 0
  if (color === 'sign') return positive ? 'pos' : 'neg'
  if (color === 'invert') return positive ? 'neg' : 'pos'
  return null
}

/** 着色方向 → tailwind 类 */
export function displayToneClass(tone: DisplayTone | null): string {
  if (tone === 'pos') return 'text-bull'
  if (tone === 'neg') return 'text-bear'
  return ''
}

/** 旧布尔开关 → 符号模板。format 未配置时用这里的映射保证旧配置继续工作。 */
function legacyFormat(plusSign: boolean, arrows: boolean): ColumnNumberFormat | null {
  if (arrows) return { positive: '↑{n}', negative: '↓{n}' }
  if (plusSign) return { positive: '+{n}' }
  return null
}

/** 把模板里的 {n} 换成实际数值; 没有 {n} 时按「前缀/后缀」语义补上数值,
 *  避免用户填 "↑" 结果数字消失。 */
function applyNumberFormat(template: string, magnitude: string): string {
  if (template.includes('{n}')) return template.replaceAll('{n}', magnitude)
  return `${template}${magnitude}`
}

export function formatRuleNumber(
  value: number,
  decimals: number,
  plusSign: boolean,
  thousandSeparator: boolean,
  arrows = false,
  format?: ColumnNumberFormat,
): string {
  // 先按小数位取整再判断符号: (-0.4).toFixed(0) 会得到 "-0", 应显示 "0"
  const rounded = Number(value.toFixed(decimals))
  const normalized = rounded === 0 ? 0 : rounded
  const magnitude = formatExtNumber(Math.abs(normalized), {
    thousandSeparator, unitConvert: 'none', unitDecimals: decimals,
  })
  // 显式 format 优先; 否则回退旧布尔开关 (向后兼容既有列配置)
  const effective = format ?? legacyFormat(plusSign, arrows)
  if (!effective) {
    if (normalized < 0) return `-${magnitude}`
    return plusSign && normalized > 0 ? `+${magnitude}` : magnitude
  }
  if (normalized > 0) {
    return effective.positive?.trim()
      ? applyNumberFormat(effective.positive, magnitude)
      : magnitude
  }
  if (normalized < 0) {
    return effective.negative?.trim()
      ? applyNumberFormat(effective.negative, magnitude)
      : `-${magnitude}`
  }
  return effective.zero?.trim() ? effective.zero : magnitude
}

export type ComputedSegment =
  | { kind: 'text'; text: string }
  | { kind: 'part'; part: ComputedColumnPart }

/** 把合成列模板切成文字段与引用段；模板里没登记的 {别名} 按文字原样保留。
 *  别名按去空白后匹配 (输入时不小心带空格也不至于断开绑定); 别名重复时首个引用
 *  优先, 结果确定 (面板会提示重复)。 */
export function parseComputedTemplate(cfg: ComputedColumnConfig): ComputedSegment[] {
  const byAlias = new Map<string, ComputedColumnPart>()
  for (const p of cfg.parts) {
    const key = p.alias.trim()
    if (key && !byAlias.has(key)) byAlias.set(key, p)
  }
  const segments: ComputedSegment[] = []
  let last = 0
  for (const m of cfg.template.matchAll(/\{([^{}]+)\}/g)) {
    const idx = m.index!
    if (idx > last) segments.push({ kind: 'text', text: cfg.template.slice(last, idx) })
    const part = byAlias.get(m[1].trim())
    segments.push(part ? { kind: 'part', part } : { kind: 'text', text: m[0] })
    last = idx + m[0].length
  }
  if (last < cfg.template.length) segments.push({ kind: 'text', text: cfg.template.slice(last) })
  return segments
}

/** 模板里写了、却没有对应引用列的占位符 (按文字显示, 面板用来提示) */
export function unmappedTemplateAliases(cfg: ComputedColumnConfig): string[] {
  const bound = new Set(cfg.parts.map(p => p.alias.trim()).filter(Boolean))
  const names = new Set<string>()
  for (const m of cfg.template.matchAll(/\{([^{}]+)\}/g)) {
    const name = m[1].trim()
    if (name && !bound.has(name)) names.add(name)
  }
  return [...names]
}

/** 合成列引用段的原始值（排序与渲染共用；引用 source 存在 part 里，不依赖引用列是否在列表里） */
export function computedPartValue(r: any, part: ComputedColumnPart): any {
  return getSortValue(r, { id: part.columnId, source: part.source, label: '', visible: true })
}

/** 合成列一个引用段的显示内容：沿用被引用列自己的显示规则（引用列已不在列表里时按原值） */
export function resolveComputedPart(
  raw: unknown,
  refCol: ColumnConfig | undefined,
): { text: string; tone: DisplayTone | null; missing: boolean } {
  const ruled = resolveDisplayValue(raw, refCol ?? {})
  if (ruled) return { text: ruled.text, tone: ruled.tone, missing: false }
  if (typeof raw === 'number' && Number.isFinite(raw)) {
    // 引用列没有规则: 与扩展数值列默认格式一致 (整数不带小数, 其余 2 位)
    return { text: Number.isInteger(raw) ? raw.toFixed(0) : raw.toFixed(2), tone: null, missing: false }
  }
  if (typeof raw === 'boolean') return { text: raw ? '是' : '否', tone: null, missing: false }
  if (raw == null || raw === '') return { text: '—', tone: null, missing: true }
  return { text: String(raw), tone: null, missing: false }
}
