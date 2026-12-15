import { useEffect, useState } from 'react'
import { AlertTriangle, Info, Table2, Target } from 'lucide-react'
import type { KronosBacktest } from '@/lib/api'
import { BacktestWindowChart } from './BacktestWindowChart'

export function BacktestResult({ result }: { result: KronosBacktest }) {
  const aggregate = result.aggregate
  const [selected, setSelected] = useState(0)
  useEffect(() => { setSelected(0) }, [result])
  const window = result.windows[Math.min(selected, result.windows.length - 1)]

  return (
    <div className="space-y-5">
      <section className="rounded-card border border-border/60 bg-surface/40 overflow-hidden">
        <div className="px-4 py-3 border-b border-border/40 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2 min-w-0">
            <Target className="h-4 w-4 text-sky-400 shrink-0" />
            <span className="text-sm font-medium text-foreground truncate">{result.name || result.symbol}</span>
            <span className="text-[10px] font-mono text-muted">{result.symbol}</span>
            <span className="text-[10px] rounded border border-border/60 px-1.5 py-0.5 text-muted">日线回测</span>
          </div>
          <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1 text-[10px] text-muted">
            <span>评估 {result.start_date} ~ {result.end_date}</span>
            <span>数据 {result.data_start} ~ {result.data_end}</span>
            <span>上下文 {result.lookback} 根</span>
            <span>预测 {result.pred_len} 根</span>
            <span>步长 {result.step} 根</span>
            <span>{result.model.device}</span>
          </div>
        </div>

        <div className="p-4 space-y-4">
          <div className="grid grid-cols-2 md:grid-cols-4 gap-2">
            <SummaryCard label="评估窗口" value={`${aggregate.windows}`} hint={`候选 ${result.candidate_windows} 个`} />
            <SummaryCard label="模型 MAPE" value={fmtPctPlain(aggregate.mape_pct)} hint="收盘价平均绝对百分比误差" />
            <SummaryCard label="随机游走基准" value={fmtPctPlain(aggregate.baseline_mape_pct)} hint="始终预测起点收盘" />
            <SummaryCard
              label="相对基准"
              value={fmtSigned(aggregate.skill_pct)}
              hint={aggregate.skill_pct != null && aggregate.skill_pct < 0 ? '低于基准，未体现预测优势' : '正数表示优于基准'}
              tone={aggregate.skill_pct == null ? undefined : aggregate.skill_pct >= 0 ? 'good' : 'bad'}
            />
            <SummaryCard label="区间方向准确率" value={fmtPctPlain(aggregate.direction_accuracy_pct)} hint="最终收盘涨跌方向" />
            <SummaryCard label="逐根方向准确率" value={fmtPctPlain(aggregate.bar_direction_accuracy_pct)} hint="每根 K 线自身涨跌方向" />
            <SummaryCard label="收益相关系数" value={fmtNum(aggregate.return_pearson, 3)} hint="预测/实际区间收益 Pearson" />
            <SummaryCard label="量能 MAPE" value={fmtPctPlain(aggregate.volume_mape_pct)} hint="成交量误差，仅供参考" />
          </div>

          <div className="flex flex-wrap gap-x-5 gap-y-1 text-[10px] text-muted">
            <span>MAE {fmtNum(aggregate.mae)}</span>
            <span>RMSE {fmtNum(aggregate.rmse)}</span>
            <span>基准 MAE {fmtNum(aggregate.baseline_mae)}</span>
            <span>基准 RMSE {fmtNum(aggregate.baseline_rmse)}</span>
            <span>逐根样本 {aggregate.bars} 根</span>
            {result.sampled && <span className="text-amber-300">已抽样</span>}
          </div>

          {result.warnings.length > 0 && (
            <div className="rounded-lg border border-amber-400/25 bg-amber-400/[0.06] px-3 py-2.5 space-y-1">
              {result.warnings.map((warning, index) => (
                <div key={index} className="flex items-start gap-1.5 text-[11px] text-amber-200/80 leading-relaxed">
                  <AlertTriangle className="h-3 w-3 mt-0.5 shrink-0" />
                  <span>{warning}</span>
                </div>
              ))}
            </div>
          )}

          <div className="flex items-start gap-1.5 text-[10px] text-muted/80 leading-relaxed">
            <Info className="h-3 w-3 mt-0.5 shrink-0" />
            <span>{result.disclaimer}</span>
          </div>
        </div>
      </section>

      <div className="grid grid-cols-1 xl:grid-cols-[minmax(0,1fr)_360px] gap-5 items-start">
        <section className="rounded-card border border-border/60 bg-surface/40 overflow-hidden">
          <div className="px-4 py-2.5 border-b border-border/40 flex items-center gap-2">
            <Table2 className="h-3.5 w-3.5 text-sky-400" />
            <span className="text-xs font-medium text-foreground">逐窗口误差</span>
            <span className="ml-auto text-[10px] text-muted">点击或按 Enter / Space 查看预测 vs 实际</span>
          </div>
          <div className="max-h-[430px] overflow-auto">
            <table className="w-full text-[11px]">
              <thead className="sticky top-0 bg-surface z-10">
                <tr className="text-muted border-b border-border/40">
                  <th className="text-left font-normal px-3 py-2">起点</th>
                  <th className="text-left font-normal px-2 py-2">终点</th>
                  <th className="text-right font-normal px-2 py-2">实际收益</th>
                  <th className="text-right font-normal px-2 py-2">预测收益</th>
                  <th className="text-center font-normal px-2 py-2">方向</th>
                  <th className="text-right font-normal px-2 py-2">MAPE</th>
                  <th className="text-right font-normal px-3 py-2">基准 MAPE</th>
                </tr>
              </thead>
              <tbody>
                {result.windows.map((item, index) => {
                  const active = index === selected
                  return (
                    <tr
                      key={`${item.origin_date}-${index}`}
                      role="button"
                      tabIndex={0}
                      aria-pressed={active}
                      onClick={() => setSelected(index)}
                      onKeyDown={event => {
                        if (event.key === 'Enter' || event.key === ' ') {
                          event.preventDefault()
                          setSelected(index)
                        }
                      }}
                      className={`cursor-pointer border-b border-border/20 transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-sky-400/60 ${
                        active
                          ? 'bg-sky-400/[0.12] ring-1 ring-inset ring-sky-400/30'
                          : 'hover:bg-elevated/30'
                      }`}
                    >
                      <td className="px-3 py-1.5 font-mono text-secondary">{item.origin_date}</td>
                      <td className="px-2 py-1.5 font-mono text-muted">{item.target_end_date}</td>
                      <td className={`px-2 py-1.5 text-right font-mono ${retTone(item.actual_return_pct)}`}>
                        {fmtPct(item.actual_return_pct)}
                      </td>
                      <td className={`px-2 py-1.5 text-right font-mono ${retTone(item.predicted_return_pct)}`}>
                        {fmtPct(item.predicted_return_pct)}
                      </td>
                      <td className="px-2 py-1.5 text-center">
                        {item.direction_hit == null ? '—' : item.direction_hit
                          ? <span className="text-emerald-400">命中</span>
                          : <span className="text-danger">未中</span>}
                      </td>
                      <td className="px-2 py-1.5 text-right font-mono text-secondary">{fmtPctPlain(item.mape_pct)}</td>
                      <td className="px-3 py-1.5 text-right font-mono text-muted">{fmtPctPlain(item.baseline_mape_pct)}</td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        </section>

        <section className="rounded-card border border-border/60 bg-surface/40 overflow-hidden">
          <div className="px-4 py-2.5 border-b border-border/40 flex items-center gap-2">
            <Target className="h-3.5 w-3.5 text-sky-400" />
            <span className="text-xs font-medium text-foreground">选中窗口</span>
            <span className="ml-auto text-[10px] text-muted font-mono">{window?.origin_date}</span>
          </div>
          {window && (
            <div className="p-3 space-y-3">
              <BacktestWindowChart window={window} height={250} />
              <div className="grid grid-cols-2 gap-2">
                <Detail label="实际收益" value={fmtPct(window.actual_return_pct)} tone={retTone(window.actual_return_pct)} />
                <Detail label="预测收益" value={fmtPct(window.predicted_return_pct)} tone={retTone(window.predicted_return_pct)} />
                <Detail label="窗口 MAPE" value={fmtPctPlain(window.mape_pct)} />
                <Detail label="基准 MAPE" value={fmtPctPlain(window.baseline_mape_pct)} />
                <Detail label="逐根方向" value={`${window.bar_direction_hits} / ${window.bars}`} />
                <Detail label="涨跌停修正" value={window.limit_clipped ? '已修正' : window.price_limit_pct == null ? '不适用' : `±${window.price_limit_pct.toFixed(2)}%`} />
              </div>
              <div className="text-[10px] text-muted">
                起点收盘 {fmtNum(window.origin_close)} · 目标终点 {window.target_end_date}
              </div>
            </div>
          )}
        </section>
      </div>

      <section className="rounded-card border border-border/60 bg-surface/40 overflow-hidden">
        <div className="px-4 py-2.5 border-b border-border/40 flex items-center gap-2">
          <Target className="h-3.5 w-3.5 text-sky-400" />
          <span className="text-xs font-medium text-foreground">误差随预测步长变化</span>
        </div>
        <div className="p-3 overflow-auto">
          <table className="w-full text-[11px]">
            <thead>
              <tr className="text-muted border-b border-border/40">
                <th className="text-left font-normal px-2 py-1.5">步长</th>
                {aggregate.step_mape.map(item => <th key={item.step} className="text-right font-normal px-2 py-1.5">T+{item.step}</th>)}
              </tr>
            </thead>
            <tbody>
              <tr>
                <td className="px-2 py-1.5 text-muted">模型 MAPE</td>
                {aggregate.step_mape.map(item => <td key={item.step} className="px-2 py-1.5 text-right font-mono text-secondary">{fmtPctPlain(item.mape_pct)}</td>)}
              </tr>
              <tr>
                <td className="px-2 py-1.5 text-muted">基准 MAPE</td>
                {aggregate.step_mape.map(item => <td key={item.step} className="px-2 py-1.5 text-right font-mono text-muted">{fmtPctPlain(item.baseline_mape_pct)}</td>)}
              </tr>
            </tbody>
          </table>
        </div>
      </section>
    </div>
  )
}

function SummaryCard({ label, value, hint, tone }: {
  label: string
  value: string
  hint?: string
  tone?: 'good' | 'bad'
}) {
  const toneClass = tone === 'good' ? 'text-emerald-400' : tone === 'bad' ? 'text-danger' : 'text-foreground'
  return (
    <div className="rounded-lg border border-border/40 bg-elevated/20 px-2.5 py-2 min-w-0">
      <div className="text-[10px] text-muted truncate">{label}</div>
      <div className={`mt-0.5 font-mono font-semibold text-[15px] truncate ${toneClass}`}>{value}</div>
      {hint && <div className="text-[9px] text-muted/70 truncate" title={hint}>{hint}</div>}
    </div>
  )
}

function Detail({ label, value, tone }: { label: string; value: string; tone?: string }) {
  return (
    <div className="rounded-lg border border-border/40 bg-elevated/20 px-2.5 py-2">
      <div className="text-[10px] text-muted">{label}</div>
      <div className={`mt-0.5 font-mono text-xs ${tone ?? 'text-foreground'}`}>{value}</div>
    </div>
  )
}

function retTone(value: number | null | undefined): string {
  if (value == null) return 'text-muted'
  return value >= 0 ? 'text-bull' : 'text-bear'
}

function fmtPct(value: number | null | undefined): string {
  return value == null || !Number.isFinite(value) ? '—' : `${value >= 0 ? '+' : ''}${value.toFixed(2)}%`
}

function fmtPctPlain(value: number | null | undefined): string {
  return value == null || !Number.isFinite(value) ? '—' : `${value.toFixed(2)}%`
}

function fmtSigned(value: number | null | undefined): string {
  return value == null || !Number.isFinite(value) ? '—' : `${value >= 0 ? '+' : ''}${value.toFixed(2)}%`
}

function fmtNum(value: number | null | undefined, digits = 2): string {
  return value == null || !Number.isFinite(value) ? '—' : value.toFixed(digits)
}
