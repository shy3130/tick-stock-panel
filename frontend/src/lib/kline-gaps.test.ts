import { describe, expect, it } from 'vitest'
import type { OHLC } from './chart-types'
import { computeUnfilledGaps } from './kline-gaps'

function bar(date: string, open: number, high: number, low: number, close: number): OHLC {
  return { date, open, high, low, close }
}

describe('kline-gaps', () => {
  it('识别向上与向下跳空缺口并记录原始边界', () => {
    const rows: OHLC[] = [
      bar('2026-11-02', 10.0, 10.5, 9.8, 10.2),
      bar('2026-11-03', 10.8, 11.2, 10.7, 11.1), // 向上缺口: 10.5 ~ 10.7
      bar('2026-11-04', 11.0, 11.3, 10.8, 10.9),
      bar('2026-11-05', 10.4, 10.45, 10.1, 10.2), // 完全回补 11-03 且未形成向下缺口(10.45 < 10.8) -> 等价于 11-04 低点 10.8 到 10.45
    ]

    const gaps = computeUnfilledGaps(rows)
    expect(gaps).toEqual([
      {
        id: 'down:2026-11-05',
        direction: 'down',
        startDate: '2026-11-05',
        prevDate: '2026-11-04',
        low: 10.45,
        high: 10.8,
        originalLow: 10.45,
        originalHigh: 10.8,
        partiallyFilled: false,
      },
    ])
  })

  it('部分回补时向未回补侧收窄剩余真空区间，完全回补后移除', () => {
    const rows: OHLC[] = [
      bar('2026-11-02', 10.0, 10.5, 9.9, 10.3),
      bar('2026-11-03', 10.9, 11.2, 10.8, 11.1), // 向上缺口: 10.5 ~ 10.8
      bar('2026-11-04', 10.7, 11.0, 10.62, 10.9), // 部分回补到 10.62 -> 剩余 10.5 ~ 10.62
      bar('2026-11-05', 10.75, 11.1, 10.7, 11.0), // 未再下破，保持收窄状态
    ]
    const partial = computeUnfilledGaps(rows)
    expect(partial).toHaveLength(1)
    expect(partial[0]).toMatchObject({
      direction: 'up',
      startDate: '2026-11-03',
      low: 10.5,
      high: 10.62,
      originalLow: 10.5,
      originalHigh: 10.8,
      partiallyFilled: true,
    })

    const filled = computeUnfilledGaps([
      ...rows,
      bar('2026-11-06', 10.6, 10.8, 10.5, 10.75), // 触及下沿 10.5 -> 完全回补
    ])
    expect(filled).toEqual([])
  })

  it('向下缺口部分回补时上移下沿，完全回补时消失', () => {
    const rows: OHLC[] = [
      bar('2026-11-02', 12.0, 12.2, 11.8, 11.9),
      bar('2026-11-03', 11.4, 11.5, 11.1, 11.2), // 向下缺口: 11.5 ~ 11.8
      bar('2026-11-04', 11.3, 11.65, 11.2, 11.4), // 部分回补到 11.65 -> 剩余 11.65 ~ 11.8
    ]
    const partial = computeUnfilledGaps(rows)
    expect(partial).toHaveLength(1)
    expect(partial[0]).toMatchObject({
      direction: 'down',
      low: 11.65,
      high: 11.8,
      partiallyFilled: true,
    })

    const filled = computeUnfilledGaps([
      ...rows,
      bar('2026-11-05', 11.5, 11.8, 11.4, 11.7),
    ])
    expect(filled).toEqual([])
  })

  it('按方向截断保留最近 maxPerDirection 个未回补缺口并保持时间升序', () => {
    const rows: OHLC[] = [bar('2026-11-01', 10, 10.5, 9.8, 10.2)]
    for (let i = 1; i <= 7; i++) {
      const base = 10 + i * 2
      rows.push(bar(`2026-11-0${i + 1}`, base, base + 0.5, base - 0.1, base + 0.3))
    }
    const gaps = computeUnfilledGaps(rows, 3)
    expect(gaps.map(g => g.startDate)).toEqual(['2026-11-06', '2026-11-07', '2026-11-08'])
  })

  it('忽略无效 K 线数据', () => {
    const rows: OHLC[] = [
      bar('2026-11-01', 10, 10.5, 9.8, 10.2),
      bar('2026-11-02', NaN, 12, 11, 11.5),
      bar('2026-11-03', 10.1, 10.4, 10.0, 10.3),
    ]
    expect(computeUnfilledGaps(rows)).toEqual([])
  })
})
