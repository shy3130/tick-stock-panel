import { describe, expect, it } from 'vitest'
import type { KlineRow } from './api'
import { findPeriodSpec, normalizeStockPreviewPeriods } from './kline-periods'
import { mapDateToPeriodBar, resampleDailyBars, sliceDailyRowsWithWarmup } from './kline-resample'

function row(date: string, open: number, high: number, low: number, close: number, volume = 100, turnover_rate?: number): KlineRow {
  return { date, open, high, low, close, volume, amount: close * volume, turnover_rate }
}

const cfg = normalizeStockPreviewPeriods({
  custom: [{ id: 'custom:3d', unit: 'day', multiplier: 3, label: '3日' }],
})

describe('kline-resample', () => {
  it('按 ISO 自然周聚合周 K（跨节假日停牌自动落在最后交易日，合算量与换手并重算涨跌幅）', () => {
    const rows = [
      // 2026-09-28 (周一) ~ 2026-09-30 (周三)，周四周五国庆休市
      row('2026-09-28', 10, 11, 9.8, 10.5, 1000, 1.2),
      row('2026-09-29', 10.5, 11.4, 10.2, 11.0, 1500, 1.8),
      row('2026-09-30', 11.0, 11.2, 10.6, 10.8, 1200, 1.5),
      // 节后下一周: 2026-10-09 (周五，仅 1 个交易日)
      row('2026-10-09', 11.1, 11.6, 10.9, 11.5, 2000, 2.5),
    ]
    const weekly = resampleDailyBars(rows, findPeriodSpec(cfg, 'weekly'))
    expect(weekly).toHaveLength(2)
    expect(weekly[0]).toMatchObject({
      date: '2026-09-30',
      open: 10,
      high: 11.4,
      low: 9.8,
      close: 10.8,
      volume: 3700,
      bar_start_date: '2026-09-28',
      bar_end_date: '2026-09-30',
      bar_count: 3,
      prev_close: null,
    })
    expect(weekly[0].change_pct).toBeUndefined()
    expect(weekly[0].turnover_rate).toBeCloseTo(4.5, 6)
    expect(weekly[1]).toMatchObject({
      date: '2026-10-09',
      open: 11.1,
      high: 11.6,
      low: 10.9,
      close: 11.5,
      volume: 2000,
      prev_close: 10.8,
    })
    expect(weekly[1].change_pct).toBeCloseTo((11.5 - 10.8) / 10.8, 6)
  })

  it('盘中实时更新合并当周最后一天时保留本周前几天的高低点与成交量', () => {
    const base = [
      row('2026-12-07', 20, 22, 19.5, 21, 500, 1.0), // 周一
      row('2026-12-08', 21, 21.5, 20.2, 20.8, 600, 1.2), // 周二
      row('2026-12-09', 20.8, 21.1, 20.5, 21.0, 300, 0.6), // 周三盘中
    ]
    const spec = findPeriodSpec(cfg, 'weekly')
    const w1 = resampleDailyBars(base, spec)
    expect(w1).toHaveLength(1)
    expect(w1[0]).toMatchObject({ open: 20, high: 22, low: 19.5, close: 21.0, volume: 1400 })

    // SSE 推送周三最新值，只更新最后一日
    const updated = [...base.slice(0, 2), row('2026-12-09', 20.8, 21.3, 20.5, 21.25, 450, 0.9)]
    const w2 = resampleDailyBars(updated, spec)
    expect(w2[0]).toMatchObject({ open: 20, high: 22, low: 19.5, close: 21.25, volume: 1550 })
    expect(w2[0].turnover_rate).toBeCloseTo(3.1, 6)
  })

  it('支持月 K、季 K、年 K 聚合', () => {
    const rows = [
      row('2026-01-15', 10, 12, 9, 11, 100),
      row('2026-02-10', 11, 13, 10, 12, 200),
      row('2026-04-08', 12, 14, 11, 13, 300),
      row('2027-01-05', 13, 15, 12, 14, 400),
    ]
    expect(resampleDailyBars(rows, findPeriodSpec(cfg, 'monthly')).map(r => r.date)).toEqual([
      '2026-01-15',
      '2026-02-10',
      '2026-04-08',
      '2027-01-05',
    ])
    expect(resampleDailyBars(rows, findPeriodSpec(cfg, 'quarterly')).map(r => r.date)).toEqual([
      '2026-02-10',
      '2026-04-08',
      '2027-01-05',
    ])
    expect(resampleDailyBars(rows, findPeriodSpec(cfg, 'yearly')).map(r => r.date)).toEqual([
      '2026-04-08',
      '2027-01-05',
    ])
  })

  it('自定义 N 日按自然年首个交易日重置分桶，跨年不漂移', () => {
    const rows2025And2026 = [
      row('2025-12-30', 9, 9.5, 8.8, 9.1, 10),
      row('2025-12-31', 9.1, 9.6, 9.0, 9.4, 20),
      row('2026-01-05', 10, 10.5, 9.9, 10.2, 30),
      row('2026-01-06', 10.2, 10.6, 10.0, 10.4, 40),
      row('2026-01-07', 10.4, 10.8, 10.1, 10.7, 50),
      row('2026-01-08', 10.7, 11.0, 10.5, 10.9, 60),
    ]
    const spec = findPeriodSpec(cfg, 'custom:3d')
    const full = resampleDailyBars(rows2025And2026, spec)
    // 2025 年 2 天成 1 根，2026 年重置：前 3 天成 1 根，第 4 天成进行中 1 根
    expect(full.map(r => [r.bar_start_date, r.bar_end_date, r.bar_count])).toEqual([
      ['2025-12-30', '2025-12-31', 2],
      ['2026-01-05', '2026-01-07', 3],
      ['2026-01-08', '2026-01-08', 1],
    ])
    // 从 2026-01-01 起点拉取得到的 2026 分桶必须与全量完全一致
    const only2026 = resampleDailyBars(rows2025And2026.slice(2), spec)
    expect(only2026.map(r => [r.bar_start_date, r.bar_end_date])).toEqual([
      ['2026-01-05', '2026-01-07'],
      ['2026-01-08', '2026-01-08'],
    ])
    expect(mapDateToPeriodBar(full, '2026-01-06')).toBe('2026-01-07')
    expect(mapDateToPeriodBar(full, '2024-01-01')).toBeUndefined()
  })

  it('预热切片在展示起点前保留指定根数冗余', () => {
    const rows = Array.from({ length: 10 }, (_, i) =>
      row(`2026-01-${String(i + 10).padStart(2, '0')}`, 10, 11, 9, 10.5),
    )
    const sliced = sliceDailyRowsWithWarmup(rows, '2026-01-16', 3)
    expect(sliced.map(r => r.date)).toEqual([
      '2026-01-13', '2026-01-14', '2026-01-15',
      '2026-01-16', '2026-01-17', '2026-01-18', '2026-01-19',
    ])
  })

  it('周/多日重采样不残留源日 K 的静态预设指标列', () => {
    const spec = findPeriodSpec(cfg, 'weekly')
    const resampled = resampleDailyBars([
      { ...row('2026-11-02', 10, 11, 9.8, 10.5, 100), ma5: 9.9, macd_dif: 0.12, kdj_k: 55 },
      { ...row('2026-11-03', 10.5, 11.2, 10.2, 11.0, 150), ma5: 10.2, macd_dif: 0.18, kdj_k: 62 },
    ], spec)
    expect(resampled).toHaveLength(1)
    expect(resampled[0].ma5).toBeUndefined()
    expect(resampled[0].macd_dif).toBeUndefined()
    expect(resampled[0].kdj_k).toBeUndefined()
  })
})
