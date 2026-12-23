import { expect, it } from 'vitest'
import { copyChartIndicator, indicatorBars, indicatorPlotSeries, indicatorReadouts, indicatorSourceIdentity, newChartIndicator as createIndicator, resolveChartIndicators, type IndicatorEvaluation } from './custom-chart-indicators'
import { legacyChartIndicator as newChartIndicator } from './chart-indicator-fixtures'
import { indicatorSnapshot } from './chartIndicatorQuery'

it('keeps day/minute parameter choices separate and copies definitions without sharing state', () => {
  const definition = newChartIndicator()
  const library = { version: 1 as const, definitions: [definition], views: {
    daily: [{ id: definition.id, parameters: { N: 5 } }], minute: [{ id: definition.id, parameters: { N: 30 } }],
  } }
  expect(resolveChartIndicators(library, 'daily')[0].parameters[0].value).toBe(5)
  expect(resolveChartIndicators(library, 'minute')[0].parameters[0].value).toBe(30)
  expect(definition.parameters[0].value).toBe(20)
  const copy = copyChartIndicator(definition)
  expect(copy.id).not.toBe(definition.id)
  copy.outputs[0].formula = 'C'
  expect(definition.outputs[0].formula).toBe('MA(C,N)')
})

it('normalizes original bars without collapsing lunch endpoints or fabricating missing amounts', () => {
  const rows = [
    { datetime: '2026-01-01 11:30:00', close: 10 },
    { datetime: '2026-01-01 13:00:00', close: 20 },
    { datetime: '2026-01-01 09:25:00', close: 99 },
  ]
  const bars = indicatorBars(rows, 'minute')
  expect(bars.map(r => r.close)).toEqual([10, 20])
  expect(bars[0].amount).toBeNull()
  expect(rows).toHaveLength(3)
})

it('draws equal lunch x coordinates as separate series, keeps panes and null breaks', () => {
  const definition = newChartIndicator('macd')
  const evaluation: IndicatorEvaluation = { times: ['2026-01-01 11:29:00', '2026-01-01 11:30:00', '2026-01-01 13:00:00', '2026-01-01 13:01:00'],
    results: [{ ...definition, outputs: [{ ...definition.outputs[0], values: [1, 2, 3, null] }] }],
    errors: [], warnings: [], cache_hit: false, elapsed_ms: 1 }
  const series = indicatorPlotSeries(evaluation, 'minute', 2)
  expect(series).toHaveLength(2)
  expect(series.every(s => s.pane === 2)).toBe(true)
  expect(series[0].data).toHaveLength(2)
  expect(series[1].data).toHaveLength(1)
  expect(series[0].data.at(-1)!.time).toBe(series[1].data[0].time)
  const main = { ...evaluation, results: evaluation.results.map(r => ({ ...r, pane: 'main' as const })) }
  expect(indicatorPlotSeries(main, 'minute', 2)[0].pane).toBe(0)
})

it('holds the three intraday KDJ lines and identifies the original minute only on marked bars', () => {
  const times = ['09:59', '10:00', '10:01', '10:02', '10:03', '10:04'].map(t => `2026-01-06 ${t}:00`)
  const evaluation: IndicatorEvaluation = {
    times, errors: [], warnings: [], cache_hit: false, elapsed_ms: 1,
    results: [{
      ...newChartIndicator('blank'), id: 'preset_kdj', name: 'KDJ', held_from: { 2: 1, 3: 1 },
      outputs: ['K', 'D', 'J'].map((key, i) => ({
        key, label: key, style: 'line', color: '#abcdef',
        values: [null, [90, 80, 110][i], null, null, [60, 70, 40][i], null],
      })),
    }],
  }
  const lines = indicatorPlotSeries(evaluation, 'minute')
  expect(lines.map(line => line.data.map(p => 'value' in p && p.value))).toEqual([
    [90, 90, 90, 60], [80, 80, 80, 70], [110, 110, 110, 40],
  ])
  const read = (time?: string) => indicatorReadouts(evaluation, time)[0].map(r => r.text)
  expect(read(times[3])).toEqual(['K 90.00', 'D 80.00', 'J 110.00', '沿用 10:00'])
  expect(read(times[4])).toEqual(['K 60.00', 'D 70.00', 'J 40.00'])
  expect(read()).toEqual(['K —', 'D —', 'J —'])
  expect(evaluation.results[0].outputs[0].values[2]).toBeNull()
})

it('invalidates changed earlier bars even when the last bar is identical', () => {
  const first = [{ close: 10 }, { close: 20 }]
  const corrected = [{ close: 11 }, first[1]]
  expect(indicatorSourceIdentity(first)).toBe(indicatorSourceIdentity(first))
  expect(indicatorSourceIdentity(corrected)).not.toBe(indicatorSourceIdentity(first))
})

it('copies server presets and draws candle-coloured volume without intermediate variables', () => {
  const preset = newChartIndicator('macd')
  preset.id = 'preset_volume'; preset.name = '成交量'; preset.format = 'volume'
  preset.outputs = [
    { key: 'BASE', label: '中间值', formula: 'V', style: 'line', color: '#abcdef', hidden: true },
    { key: 'BARS', label: '成交量', formula: 'BASE', style: 'volume', color: '#C74040', color_mode: 'candle' },
  ]
  const created = newChartIndicator('volume', [preset])
  expect(created.id).not.toBe(preset.id)
  created.name = '编辑副本'
  expect(preset.name).toBe('成交量')
  const evaluation: IndicatorEvaluation = { times: ['2026-01-01', '2026-01-02'], results: [{ ...created,
    outputs: created.outputs.map(o => ({ ...o, values: [10, 20], colors: ['#C74040', '#2D9B65'] })),
  }], errors: [], warnings: [], cache_hit: false, elapsed_ms: 0 }
  const series = indicatorPlotSeries(evaluation, 'daily')
  expect(series).toHaveLength(1)
  expect(series[0].type).toBe('Volume')
  expect(series[0].data).toEqual([{ time: '2026-01-01', value: 10, color: '#C74040' }, { time: '2026-01-02', value: 20, color: '#2D9B65' }])
  expect(indicatorReadouts(evaluation)[0]).toHaveLength(1)
})

it('keeps rank labels and line points in original units across gaps on an inverted axis', () => {
  const rank = { ...createIndicator(), precision: 0, invert_scale: true }
  const times = ['2026-01-05', '2026-01-06', '2026-01-07', '2026-01-08']
  const evaluation: IndicatorEvaluation = { times, errors: [], warnings: [], cache_hit: false, elapsed_ms: 1,
    results: [{ ...rank, outputs: [{ ...rank.outputs[0], label: '名次', values: [148, null, 28, 11] }] }] }
  const lines = indicatorPlotSeries(evaluation, 'daily')
  expect(lines).toHaveLength(2)
  expect(lines.every(s => s.invertScale && s.type === 'Line')).toBe(true)
  expect(lines[1].data).toEqual([{ time: times[2], value: 28 }, { time: times[3], value: 11 }])
  expect(indicatorReadouts(evaluation, times[0])[0][0].text).toBe('名次 148')
  expect(indicatorReadouts(evaluation)[0][0].text).toBe('名次 11')
})

it('plots signed daily inflows in a separate pane and leaves missing trading days blank', () => {
  const output = { key: 'NET', label: '净额(万元)', formula: 'FLOW/10000',
    style: 'histogram' as const, color: '#C74040', color_mode: 'sign' as const, down_color: '#2D9B65' }
  const flow = { ...createIndicator(), name: '主力净流入', outputs: [output],
    external_fields: [{ alias: 'FLOW', config_id: 'money', field: '净额' }] }
  const times = ['2026-01-05', '2026-01-06', '2026-01-07']
  const evaluation: IndicatorEvaluation = { times, errors: [], warnings: [], cache_hit: false, elapsed_ms: 1,
    results: [{ ...flow, outputs: [{ ...output, values: [100, null, -25.1] }] }] }
  const series = indicatorPlotSeries(evaluation, 'daily', 2)
  expect(series.every(s => s.type === 'Histogram' && s.pane === 2)).toBe(true)
  expect(series.flatMap(s => s.data)).toEqual([
    { time: times[0], value: 100, color: '#C74040' },
    { time: times[2], value: -25.1, color: '#2D9B65' },
  ])
  expect(indicatorReadouts(evaluation, times[1])[0][0].text).toBe('净额(万元) —')
  expect(indicatorReadouts(evaluation)[0][0]).toEqual({ text: '净额(万元) -25.10', color: '#2D9B65' })
  const ma = newChartIndicator()
  const snapshot = (period: number) => indicatorSnapshot('000001.SZ', period === 0 ? 'minute' : 'daily',
    [flow, ma], [], 'test', period)
  expect(snapshot(5).body.definitions).toEqual([flow, ma])
  expect(snapshot(5).options.staleTime).toBeLessThan(Infinity)
  for (const code of [0, 6, 7, 9]) expect(snapshot(code).body.definitions).toEqual([ma])
  const saved = { ...flow, external_fields: [], outputs: [{ ...output, key: 'FLOW', formula: 'C', hidden: true }, output] }
  expect(indicatorSnapshot('000001.SZ', 'minute', [saved], [], 'test').body.definitions).toEqual([saved])
})

it('starts with a blank expression and copies saved source verbatim', () => {
  const definition = createIndicator()
  expect(definition).toMatchObject({ syntax: 'expression', parameters: [],
    outputs: [{ key: 'LINE1', formula: '', style: 'line' }] })
  const legacy = { ...definition, syntax: 'tdx' as const, source: '{源码}\n中文:MA(C,5),NODRAW;', outputs: [] }
  expect(copyChartIndicator(legacy)).toMatchObject({ syntax: 'tdx', source: legacy.source })
})

it('keeps NODRAW readouts, plots drawing extents on the native scale and never turns them into visible price lines', async () => {
  const { indicatorPaneDrawings } = await import('./custom-chart-indicators')
  const result: IndicatorEvaluation = { times: ['2026-01-01', '2026-01-02'], results: [{ ...newChartIndicator('blank'),
    outputs: [{ key: 'N', label: '读数', style: 'line', color: '#FF0000', nodraw: true, values: [10, 11] }],
    drawings: [{ kind: 'stick', color: '#FF0000', width: 2, points: [{ time: '2026-01-01', value: 15, end_value: 5 }] }],
  }], errors: [], warnings: [], cache_hit: false, elapsed_ms: 0 }
  const series = indicatorPlotSeries(result, 'daily', 2)
  expect(series).toHaveLength(2)
  expect(series.every(line => line.pane === 2 && line.lineVisible === false)).toBe(true)
  expect(series.map(line => line.data[0])).toEqual([{ time: '2026-01-01', value: 5 }, { time: '2026-01-01', value: 15 }])
  expect(indicatorReadouts(result)[0][0].text).toBe('读数 11.00')
  expect(indicatorPaneDrawings(result, 'daily', 2)[2][0].points[0]).toMatchObject({ value: 15, end_value: 5 })
})

it('extracts minute bars from resampled rows whose timestamp field is date rather than datetime', () => {
  const resampledRows = [
    { date: '2026-12-09 09:35:00', open: 10.0, high: 10.3, low: 9.95, close: 10.2, volume: 1200, amount: 12240 },
    { date: '2026-12-09 13:05:00', open: 10.2, high: 10.5, low: 10.1, close: 10.4, volume: 800, amount: 8320 },
  ]
  const bars = indicatorBars(resampledRows, 'minute')
  expect(bars).toHaveLength(2)
  expect(bars.map(b => b.time)).toEqual(['2026-12-09 09:35:00', '2026-12-09 13:05:00'])
  expect(bars.map(b => b.close)).toEqual([10.2, 10.4])
})
