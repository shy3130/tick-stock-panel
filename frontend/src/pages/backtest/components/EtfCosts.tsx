import type { EtfCosts, EtfOrders, ExecutionCosts, SlippageOptions } from '@/lib/api'
import { fmtPct, priceColorClass } from '@/lib/format'

const modes = { bps: '按成交额', ticks: '固定档数', rounded: '按比例取整' }
const input = 'mt-1 w-full min-w-0 rounded-btn border border-border bg-base px-2 py-1.5 text-xs text-foreground'
const money = new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })

export function validEtfTime(t: string) {
  return /^\d\d:[0-5]\d$/.test(t) && ((t >= '09:30' && t <= '11:30') || (t >= '13:00' && t <= '14:55'))
}

export function costProblem(orders: SlippageOptions, fees: string, slippage: string, stamp?: string) {
  const rateValid = (v: string) => v.trim() && Number(v) >= 0 && Number(v) < 10000
  if (!rateValid(fees)) return '佣金应在 0 至 10000 基点之间，不含上限。'
  if (stamp != null && (!rateValid(stamp) || Number(stamp) >= 1000)) return '印花税应在 0 至 1000‰ 之间，不含上限。'
  if (orders.slippage_model === 'ticks') {
    const ticks = orders.slippage_ticks ?? 1
    if (!Number.isInteger(ticks) || ticks < 0 || ticks > 10000) return '滑点档数需为 0 至 10000 的整数。'
  } else if (!rateValid(slippage)) return '滑点应在 0 至 10000 基点之间，不含上限。'
  if (stamp != null && Number(fees) + 10 * Number(stamp) + (orders.slippage_model === 'ticks' ? 0 : Number(slippage)) >= 10000)
    return '佣金、印花税和滑点合计须小于 100%。'
  return null
}

export function CostSettings({ orders, onChange, fees, setFees, slippage, setSlippage, asset, stamp, setStamp, fixedModel }: {
  orders: EtfOrders
  onChange: (orders: EtfOrders) => void
  fees: string
  setFees: (value: string) => void
  slippage: string
  setSlippage: (value: string) => void
  asset: 'stock' | 'etf' | 'etf-minute'
  stamp?: string
  setStamp?: (value: string) => void
  fixedModel?: boolean
}) {
  const etfMinute = asset === 'etf-minute'
  const stock = asset === 'stock'
  const prefix = stock ? 'A 股' : 'ETF'
  const tick = stock ? '0.01' : '0.001'
  const mode = orders.slippage_model ?? (etfMinute ? 'rounded' : 'bps')
  const fixed = mode === 'ticks'
  const problem = costProblem(orders, fees, slippage, stamp)
  return (
    <div className={`space-y-2 text-[11px] text-secondary ${etfMinute ? 'rounded-btn border border-border bg-surface p-2.5' : 'mt-2'}`}>
      {etfMinute && <div className="flex items-center justify-between gap-1">
        <span className="text-xs font-medium text-foreground">交易费率与滑点</span>
        <span>单边计费 · 印花税 0</span>
      </div>}
      <label className="block">滑点模型
        <select aria-label={`${prefix} 滑点模型`} className={input} value={mode} disabled={fixedModel} onChange={e => {
          const next = { ...orders, slippage_model: e.target.value as EtfOrders['slippage_model'] }
          if (next.slippage_model !== 'ticks') delete next.slippage_ticks
          onChange(next)
        }}>
          {Object.entries(modes).map(([id, label]) => <option key={id} value={id}>{label}{etfMinute && id === 'rounded' ? '（旧版）' : ''}</option>)}
        </select>
      </label>
      <div className={`grid gap-2 ${stock ? 'grid-cols-3' : 'grid-cols-2'}`}>
        <label>佣金（基点）
          <input type="number" min={0} step="any" value={fees} onChange={e => setFees(e.target.value)} className={input} />
        </label>
        {stock && <label>印花税 ‰
          <input type="number" min={0} step="any" value={stamp} onChange={e => setStamp?.(e.target.value)} className={input} />
        </label>}
        {fixed ? <label>滑点（档）
          <input type="number" aria-label={`${prefix} 滑点档数`} min={0} max={10000} step={1}
            value={orders.slippage_ticks === -1 ? '' : orders.slippage_ticks ?? 1}
            onChange={e => onChange({ ...orders, slippage_ticks: e.target.value === '' ? -1 : Number(e.target.value) })} className={input} />
        </label> : <label>滑点（基点）
          <input type="number" aria-label={`${prefix} 滑点基点`} min={0} step="any" value={slippage} onChange={e => setSlippage(e.target.value)} className={input} />
        </label>}
      </div>
      {problem ? <p role="alert" className="text-danger">{problem}</p> : (
        <p className="leading-4">{stock ? '印花税只在卖出时收取。' : 'ETF 印花税为 0。'}
          {fixedModel ? '该策略由专用撮合器定价，仅支持按成交额计费。'
            : mode === 'bps' ? '买卖两侧按成交额计费，1 基点 = 0.01%。'
            : fixed ? `每档 ${tick} 元，买价上调、卖价下调。`
              : `买价向上、卖价向下取整至 ${tick} 元。低价标的的实际滑点可能显著放大。`}
        </p>
      )}
    </div>
  )
}

function signed(n: number) {
  return (n > 0 ? '+' : '') + money.format(n || 0)
}

export function CostBreakdown({ costs, orders, bps }: {
  costs: EtfCosts | ExecutionCosts
  orders?: EtfOrders
  bps?: number
}) {
  const execution = 'scope' in costs ? costs : null
  const full = execution?.scope === 'candidates'
  const mode = execution?.slippage_model ?? orders?.slippage_model ?? 'rounded'
  const rows: [string, number][] = [
    ['毛损益', costs.gross_pnl], ['佣金', -costs.commission],
  ]
  if (execution) rows.push(['印花税', -execution.stamp_tax])
  rows.push(['滑点', -costs.slippage], ['净损益', costs.net_pnl])
  return (
    <section aria-label={execution ? '损益拆分' : 'ETF 损益拆分'} className="min-w-0 rounded-btn border border-border bg-surface px-3 py-2.5 text-xs text-secondary">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
        <h3 className="font-medium text-foreground">{full ? '候选样本损益（每笔一手，元）' : '损益拆分（元）'}</h3>
        <div className="text-[11px]">{modes[mode]} {mode === 'ticks' ? `${execution?.slippage_ticks ?? orders?.slippage_ticks ?? 1} 档` : bps != null ? `${bps} 基点` : ''}
          <span className="ml-2 text-foreground">实际单边滑点 {costs.reference_notional ? `${costs.effective_slippage_bps.toFixed(2)} 基点` : '—'}</span>
        </div>
      </div>
      <dl className="my-2 grid grid-cols-[repeat(auto-fit,minmax(min(100%,8rem),1fr))] gap-x-3 gap-y-2 border-y border-border/60 py-2.5">
        {rows.map(([label, amount], i) => (
          <div key={label} className="min-w-0">
            <dt className="text-[11px]">{label}{i === 0 && !full && ` · ${fmtPct(costs.gross_return)}`}</dt>
            <dd className={`num mt-0.5 break-all text-sm font-medium ${i === rows.length - 1 ? priceColorClass(amount) : 'text-foreground'}`}>{signed(amount)}</dd>
          </div>
        ))}
      </dl>
      {costs.overnight_pnl == null || costs.intraday_pnl == null
        ? <p className="text-warning">有 {costs.overnight_missing} 个持仓标的日缺少有效行情，无法完整拆分日内和隔夜损益。</p>
        : <div className="flex flex-wrap gap-x-4 gap-y-1 tabular-nums">
            <span>日内毛损益 {signed(costs.intraday_pnl)}</span>
            <span>隔夜毛损益 {signed(costs.overnight_pnl)}</span>
            {execution && (execution.overnight_missing > 0 || execution.unattributed_positions > 0) &&
              <span className="text-warning">未拆分 {signed(execution.unattributed_pnl)}（{[
                execution.overnight_missing > 0 && `缺价 ${execution.overnight_missing} 个持仓日`,
                execution.unattributed_positions > 0 && `缺少 ${execution.unattributed_positions} 只期末持仓明细`,
              ].filter(Boolean).join('，')}）</span>}
          </div>}
      {full && <p className="mt-1.5">金额为独立成交样本的合计。上方收益率按每日等权盯市计算。</p>}
      <details className="mt-1.5 text-[11px] leading-4">
        <summary className="cursor-pointer text-accent">计算口径</summary>
        {execution ? <>
          毛损益按参考价计算，扣除双边佣金、滑点和卖出印花税得到净损益。{!full && '期末持仓按市值计入，不预扣卖出费用。'}
          隔夜按持仓前收至次日开盘的价差计算。缺价或缺少期末明细时，将对应交易的毛损益单列为未拆分。
        </> : <>
          毛损益按原价计算，包含期末浮动盈亏和应收分红。减去买卖两侧的佣金、滑点即为净损益。
          隔夜从前收算到次日首个有成交的连续竞价分钟开盘，包含除息与份额变动。其余归入日内。
        </>}
        实际单边滑点为全部滑点金额除以双边原价成交额（{money.format(costs.reference_notional)} 元）。
      </details>
    </section>
  )
}
