import { describe, expect, it } from 'vitest'
import type { MinuteKlineRow, MinuteKlineSession } from './api'
import { resampleMinuteSessions } from './minute-resample'

function mrow(datetime: string, open: number, high: number, low: number, close: number, volume = 100): MinuteKlineRow {
  return { datetime, open, high, low, close, volume, amount: close * volume }
}

describe('minute-resample', () => {
  it('按 A 股上午(09:30~11:30)与下午(13:00~15:00)严格切桶，不跨午休', () => {
    const session: MinuteKlineSession = {
      date: '2026-12-09',
      prev_close: 10,
      rows: [
        mrow('2026-12-09 09:30:00', 10.0, 10.2, 9.9, 10.1, 500),
        mrow('2026-12-09 09:31:00', 10.1, 10.3, 10.0, 10.2, 300),
        mrow('2026-12-09 10:30:00', 10.2, 10.5, 10.1, 10.4, 200),
        mrow('2026-12-09 10:31:00', 10.4, 10.6, 10.3, 10.5, 150),
        mrow('2026-12-09 11:30:00', 10.5, 10.7, 10.4, 10.6, 250),
        mrow('2026-12-09 13:00:00', 10.6, 10.65, 10.55, 10.62, 100),
        mrow('2026-12-09 13:01:00', 10.62, 10.8, 10.5, 10.75, 400),
        mrow('2026-12-09 14:59:00', 10.75, 10.9, 10.7, 10.85, 300),
        mrow('2026-12-09 15:00:00', 10.85, 10.95, 10.8, 10.9, 600),
      ],
    }

    const bars60 = resampleMinuteSessions([session], 60)
    expect(bars60.map(b => b.date)).toEqual([
      '2026-12-09 10:30:00',
      '2026-12-09 11:30:00',
      '2026-12-09 14:00:00',
      '2026-12-09 15:00:00',
    ])
    expect(bars60[0]).toMatchObject({ open: 10.0, high: 10.5, low: 9.9, close: 10.4, volume: 1000, bar_count: 3 })
    expect(bars60[1]).toMatchObject({ open: 10.4, high: 10.7, low: 10.3, close: 10.6, volume: 400, bar_count: 2 })
    expect(bars60[2]).toMatchObject({ open: 10.6, high: 10.8, low: 10.5, close: 10.75, volume: 500, bar_count: 2 })
    expect(bars60[3]).toMatchObject({ open: 10.75, high: 10.95, low: 10.7, close: 10.9, volume: 900, bar_count: 2 })
  })

  it('支持自定义分钟周期（如 45 分）且段尾对齐到休市时刻', () => {
    const session: MinuteKlineSession = {
      date: '2026-12-09',
      prev_close: 10,
      rows: [
        mrow('2026-12-09 09:30:00', 10.0, 10.1, 9.9, 10.05, 10),
        mrow('2026-12-09 10:15:00', 10.05, 10.2, 10.0, 10.15, 20),
        mrow('2026-12-09 10:16:00', 10.15, 10.3, 10.1, 10.25, 30),
        mrow('2026-12-09 11:01:00', 10.25, 10.4, 10.2, 10.35, 40),
      ],
    }
    const bars45 = resampleMinuteSessions([session], 45)
    expect(bars45.map(b => b.date)).toEqual([
      '2026-12-09 10:15:00',
      '2026-12-09 11:00:00',
      '2026-12-09 11:30:00',
    ])
  })

  it('跨多天聚合保持日期升序并过滤盘外或无效行', () => {
    const sessions: MinuteKlineSession[] = [
      {
        date: '2026-12-08',
        prev_close: 10,
        rows: [
          mrow('2026-12-08 09:25:00', 10, 10, 10, 10, 50), // 集合竞价过滤
          mrow('2026-12-08 09:31:00', 10, 10.2, 9.9, 10.1, 100),
          mrow('2026-12-08 09:35:00', 10.1, 10.3, 10.0, 0, 100), // 无效价格过滤
        ],
      },
      {
        date: '2026-12-07',
        prev_close: 9.8,
        rows: [mrow('2026-12-07 14:58:00', 9.8, 10.0, 9.7, 9.9, 200)],
      },
    ]
    const bars5 = resampleMinuteSessions(sessions, 5)
    expect(bars5.map(b => b.date)).toEqual([
      '2026-12-07 15:00:00',
      '2026-12-08 09:35:00',
    ])
  })

  it('1 分钟周期保留每根交易时段原始 K 线，不合并 09:30 与 09:31 或 13:00 与 13:01', () => {
    const session: MinuteKlineSession = {
      date: '2026-12-09',
      prev_close: 10,
      rows: [
        mrow('2026-12-09 09:25:00', 9.9, 9.9, 9.9, 9.9, 50),
        mrow('2026-12-09 09:30:00', 10.0, 10.1, 9.95, 10.05, 100),
        mrow('2026-12-09 09:31:00', 10.05, 10.2, 10.0, 10.15, 200),
        mrow('2026-12-09 11:30:00', 10.3, 10.35, 10.25, 10.32, 150),
        mrow('2026-12-09 12:00:00', 10.32, 10.32, 10.32, 10.32, 10),
        mrow('2026-12-09 13:00:00', 10.32, 10.4, 10.3, 10.38, 120),
        mrow('2026-12-09 13:01:00', 10.38, 10.45, 10.35, 10.42, 180),
        mrow('2026-12-09 15:00:00', 10.5, 10.55, 10.48, 10.52, 300),
      ],
    }

    const bars1 = resampleMinuteSessions([session], 1)
    expect(bars1.map(b => b.date)).toEqual([
      '2026-12-09 09:30:00',
      '2026-12-09 09:31:00',
      '2026-12-09 11:30:00',
      '2026-12-09 13:00:00',
      '2026-12-09 13:01:00',
      '2026-12-09 15:00:00',
    ])
    expect(bars1[0]).toMatchObject({
      open: 10.0,
      close: 10.05,
      volume: 100,
      bar_start_time: '2026-12-09 09:30:00',
      bar_end_time: '2026-12-09 09:30:00',
      bar_count: 1,
    })
    expect(bars1[1]).toMatchObject({
      open: 10.05,
      close: 10.15,
      volume: 200,
      prev_close: 10.05,
      bar_count: 1,
    })
    expect(bars1[0].prev_close).toBe(10)
  })

  it('保留 open 为 null 的历史分钟行并填充 prev_close', () => {
    const session: MinuteKlineSession = {
      date: '2026-12-08',
      prev_close: 9.8,
      rows: [
        { datetime: '2026-12-08 09:30:00', open: null, high: 10.1, low: 9.9, close: 10.0, volume: 100, amount: 1000 },
        { datetime: '2026-12-08 09:35:00', open: null, high: 10.2, low: 10.0, close: 10.15, volume: 200, amount: 2030 },
      ],
    }
    const bars5 = resampleMinuteSessions([session], 5)
    expect(bars5).toHaveLength(1)
    expect(bars5[0]).toMatchObject({
      date: '2026-12-08 09:35:00',
      open: 10.0,
      high: 10.2,
      low: 9.9,
      close: 10.15,
      volume: 300,
      prev_close: 9.8,
      bar_count: 2,
    })
  })
})
