// @vitest-environment node
import { describe, expect, it } from 'vitest'
import { compileDisplayExpression } from './display-expression'

function run(expr: string, x: number): number {
  const compiled = compileDisplayExpression(expr)
  if (!compiled || !('fn' in compiled)) throw new Error(compiled && 'error' in compiled ? compiled.error : '未编译')
  return compiled.fn(x)
}

describe('显示表达式求值器', () => {
  it('空表达式不编译 (null), 非空编译成函数', () => {
    expect(compileDisplayExpression('')).toBeNull()
    expect(compileDisplayExpression('   ')).toBeNull()
    expect(compileDisplayExpression(undefined)).toBeNull()
    const compiled = compileDisplayExpression('-x')
    expect(compiled && 'fn' in compiled).toBe(true)
  })

  it('x 与四则运算、取模、括号、优先级', () => {
    expect(run('-x', -16)).toBe(16)
    expect(run('-x', 20)).toBe(-20)
    expect(run('x * 100', 0.1234)).toBeCloseTo(12.34)
    expect(run('x / 2 + 1', 10)).toBe(6)
    expect(run('1 + 2 * 3', 0)).toBe(7)
    expect(run('(1 + 2) * 3', 0)).toBe(9)
    expect(run('x % 7', 20)).toBe(6)
    expect(run('2 * -x', 3)).toBe(-6)
    expect(run('--x', 3)).toBe(3)
  })

  it('数字字面量: 小数 / 前导小数点 / 科学计数', () => {
    expect(run('1.5', 0)).toBe(1.5)
    expect(run('.5 + x', 1)).toBe(1.5)
    expect(run('1e3', 0)).toBe(1000)
    expect(run('2.5e-1', 0)).toBe(0.25)
  })

  it('纯函数: abs round floor ceil sqrt log log10 min max pow', () => {
    expect(run('abs(x)', -3)).toBe(3)
    expect(run('round(x, 2)', 3.14159)).toBe(3.14)
    expect(run('round(x)', 3.6)).toBe(4)
    expect(run('floor(x)', 3.9)).toBe(3)
    expect(run('ceil(x)', 3.1)).toBe(4)
    expect(run('sqrt(x)', 16)).toBe(4)
    expect(run('log(x)', Math.E)).toBeCloseTo(1)
    expect(run('log10(x)', 100)).toBe(2)
    expect(run('min(x, 5)', 9)).toBe(5)
    expect(run('max(x, 5, 7)', 9)).toBe(9)
    expect(run('pow(x, 2)', 3)).toBe(9)
  })

  it('函数可嵌套, 参数里可用 x; round 取整一半向正无穷 (Math.round 语义)', () => {
    expect(run('abs(x) * 10 + round(x)', -2.4)).toBe(22)
    expect(run('abs(x) * 10 + round(x / 3)', -2.4)).toBe(23) // round(-0.8) = -1
    expect(run('abs(x) * 10 + round(x / 3)', 2.4)).toBe(25)  // round(0.8) = 1
  })

  it('非法表达式返回错误原因而非抛错或求值', () => {
    const cases = [
      'x +', 'x y', '(x', 'x)', 'foo(x)', 'abs()', 'pow(x)', 'min(x,)', '1..2', 'x;', 'x ? 1 : 2',
      'x = 1', 'x[0]',
    ]
    for (const expr of cases) {
      const compiled = compileDisplayExpression(expr)
      expect(compiled, expr).not.toBeNull()
      expect(compiled && 'error' in compiled, `${expr} 应报错`).toBe(true)
    }
  })

  it('函数白名单只认自有属性: Object.prototype 上的成员名字不算函数', () => {
    for (const name of ['constructor', 'toString', 'valueOf', 'hasOwnProperty', '__proto__', 'isPrototypeOf', 'propertyIsEnumerable']) {
      const compiled = compileDisplayExpression(`${name}(x)`)
      expect(compiled && 'error' in compiled, `${name}(x) 应报错`).toBe(true)
    }
  })

  it('不含 x 的常量表达式也是合法的', () => {
    expect(run('0', 123)).toBe(0)
    expect(run('3 * 4', 123)).toBe(12)
  })

  it('超长表达式被拒绝', () => {
    const compiled = compileDisplayExpression('x'.repeat(200))
    expect(compiled && 'error' in compiled).toBe(true)
  })

  it('非 ASCII 字符 (全角减号等) 一律拒绝', () => {
    for (const expr of ['－x', 'ｘ', 'x × 2', 'x // 2']) {
      const compiled = compileDisplayExpression(expr)
      expect(compiled && 'error' in compiled, `${expr} 应报错`).toBe(true)
    }
  })
})
