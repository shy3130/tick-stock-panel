/**
 * 列显示表达式求值器（受限、无 eval）。
 *
 * 语法: x、数字、+ - * / %、括号、一元正负，以及一组纯函数
 * (abs round floor ceil sqrt log log10 min max pow)。
 * 词法/语法之外的一切都判非法 → 编译结果带错误原因，调用方按「不应用规则」
 * 回退原值。只做算术，不访问任何全局对象。
 */

export type DisplayExpressionFn = (x: number) => number

const MAX_EXPR_LENGTH = 120

interface FuncSpec {
  minArgs: number
  maxArgs: number
  call: (args: number[]) => number
}

const FUNCS: Record<string, FuncSpec> = {
  abs:    { minArgs: 1, maxArgs: 1, call: ([a]) => Math.abs(a) },
  round:  { minArgs: 1, maxArgs: 2, call: ([a, d = 0]) => { const p = 10 ** d; return Math.round(a * p) / p } },
  floor:  { minArgs: 1, maxArgs: 1, call: ([a]) => Math.floor(a) },
  ceil:   { minArgs: 1, maxArgs: 1, call: ([a]) => Math.ceil(a) },
  sqrt:   { minArgs: 1, maxArgs: 1, call: ([a]) => Math.sqrt(a) },
  log:    { minArgs: 1, maxArgs: 1, call: ([a]) => Math.log(a) },
  log10:  { minArgs: 1, maxArgs: 1, call: ([a]) => Math.log10(a) },
  min:    { minArgs: 1, maxArgs: 9, call: args => Math.min(...args) },
  max:    { minArgs: 1, maxArgs: 9, call: args => Math.max(...args) },
  pow:    { minArgs: 2, maxArgs: 2, call: ([a, b]) => a ** b },
}

type Token = { t: 'num'; v: number } | { t: 'id'; v: string } | { t: 'op'; v: string }

function tokenize(src: string): Token[] | string {
  const tokens: Token[] = []
  let i = 0
  while (i < src.length) {
    const ch = src[i]
    if (ch === ' ' || ch === '\t') { i += 1; continue }
    if ((ch >= '0' && ch <= '9') || ch === '.') {
      const m = /^(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?/.exec(src.slice(i))
      if (!m) return `位置 ${i + 1}: 数字不合法`
      tokens.push({ t: 'num', v: Number(m[0]) })
      i += m[0].length
      continue
    }
    if (/[A-Za-z_]/.test(ch)) {
      const m = /^[A-Za-z_][A-Za-z0-9_]*/.exec(src.slice(i))!
      tokens.push({ t: 'id', v: m[0] })
      i += m[0].length
      continue
    }
    if ('+-*/%(),'.includes(ch)) {
      tokens.push({ t: 'op', v: ch })
      i += 1
      continue
    }
    return `位置 ${i + 1}: 不支持的字符 "${ch}"`
  }
  return tokens
}

/** 递归下降解析，直接产出组合后的求值函数 */
class Parser {
  private i = 0
  constructor(private readonly tokens: Token[]) {}

  private peek(): Token | undefined { return this.tokens[this.i] }
  private next(): Token | undefined { return this.tokens[this.i++] }

  private expectOp(v: string) {
    const t = this.next()
    if (!t || t.t !== 'op' || t.v !== v) throw new Error(`缺少 "${v}"`)
  }

  parse(): DisplayExpressionFn {
    const fn = this.expr()
    if (this.i < this.tokens.length) throw new Error('存在多余的内容')
    return fn
  }

  // expr := term (('+'|'-') term)*
  private expr(): DisplayExpressionFn {
    let left = this.term()
    for (;;) {
      const t = this.peek()
      if (t?.t === 'op' && (t.v === '+' || t.v === '-')) {
        this.next()
        const right = this.term()
        const l = left
        const add = t.v === '+'
        left = x => (add ? l(x) + right(x) : l(x) - right(x))
      } else {
        return left
      }
    }
  }

  // term := unary (('*'|'/'|'%') unary)*
  private term(): DisplayExpressionFn {
    let left = this.unary()
    for (;;) {
      const t = this.peek()
      if (t?.t === 'op' && (t.v === '*' || t.v === '/' || t.v === '%')) {
        this.next()
        const right = this.unary()
        const l = left
        const op = t.v
        left = x => (op === '*' ? l(x) * right(x) : op === '/' ? l(x) / right(x) : l(x) % right(x))
      } else {
        return left
      }
    }
  }

  private unary(): DisplayExpressionFn {
    const t = this.next()
    if (!t) throw new Error('表达式不完整')
    if (t.t === 'op' && t.v === '-') {
      const inner = this.unary()
      return x => -inner(x)
    }
    if (t.t === 'op' && t.v === '+') return this.unary()
    return this.primary(t)
  }

  private primary(t: Token): DisplayExpressionFn {
    if (t.t === 'num') {
      const v = t.v
      return () => v
    }
    if (t.t === 'id') {
      if (t.v === 'x') return x => x
      // 必须是自有属性: 普通对象上 FUNCS['constructor'] / ['toString'] 能取到原型成员
      if (!Object.prototype.hasOwnProperty.call(FUNCS, t.v)) throw new Error(`未知名称 "${t.v}"`)
      const spec = FUNCS[t.v]
      this.expectOp('(')
      const args: DisplayExpressionFn[] = []
      const closing = this.peek()
      if (!(closing?.t === 'op' && closing.v === ')')) {
        args.push(this.expr())
        while (this.peek()?.t === 'op' && this.peek()!.v === ',') {
          this.next()
          args.push(this.expr())
        }
      }
      this.expectOp(')')
      if (args.length < spec.minArgs || args.length > spec.maxArgs) {
        throw new Error(`${t.v}() 需要 ${spec.minArgs === spec.maxArgs ? spec.minArgs : `${spec.minArgs}–${spec.maxArgs}`} 个参数`)
      }
      return x => spec.call(args.map(a => a(x)))
    }
    if (t.t === 'op' && t.v === '(') {
      const inner = this.expr()
      this.expectOp(')')
      return inner
    }
    throw new Error(`意外的 "${t.v}"`)
  }
}

export type CompiledDisplayExpression = { fn: DisplayExpressionFn } | { error: string }

/** 编译显示表达式。空表达式返回 null；非法表达式返回 { error } 供配置面板提示。 */
export function compileDisplayExpression(expr: string | null | undefined): CompiledDisplayExpression | null {
  const src = expr?.trim()
  if (!src) return null
  if (src.length > MAX_EXPR_LENGTH) return { error: `表达式过长（上限 ${MAX_EXPR_LENGTH} 字符）` }
  const tokens = tokenize(src)
  if (typeof tokens === 'string') return { error: tokens }
  if (tokens.length === 0) return null
  try {
    return { fn: new Parser(tokens).parse() }
  } catch (e) {
    return { error: e instanceof Error ? e.message : '表达式不合法' }
  }
}
