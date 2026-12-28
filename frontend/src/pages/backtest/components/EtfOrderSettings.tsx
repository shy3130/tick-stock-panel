import { useEffect } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api, type EtfOrders } from '@/lib/api'
import { QK } from '@/lib/queryKeys'

export function validEtfOrders(orders: EtfOrders) {
  for (const side of [orders.buy, orders.sell]) {
    if (!side || 'signal' in side) continue
    if ('ticks' in side) {
      if (!Number.isInteger(side.ticks) || Math.abs(side.ticks) > 10000) return false
    } else if (!(side.price > 0 && side.price <= 100000) || Math.round(side.price * 1000) / 1000 !== side.price) return false
  }
  if (!orders.queue || orders.queue === 'off') return true
  const pct = orders.participation_pct ?? 10
  const ahead = orders.ahead_lots ?? 0
  return !!(orders.buy || orders.sell) && pct > 0 && pct <= 100 && Number.isInteger(ahead) && ahead >= 0 && ahead <= 100000000
}

interface Props {
  value: EtfOrders
  nextMinute: boolean
  onChange: (value: EtfOrders) => void
  queryActions: boolean
  onQueryActions: (value: boolean) => void
}

const input = 'mt-1 w-full rounded-btn border border-border bg-base px-2 py-1.5 text-xs text-foreground'

export function EtfOrderSettings({ value, nextMinute, onChange, queryActions, onQueryActions }: Props) {
  const sync = useQuery({ queryKey: QK.etfSyncStatus, queryFn: api.etfSyncStatus, retry: false })
  const source = sync.data?.config.actions_source
  const provider = sync.data?.routes?.adj_factor
  const noPlugin = source === 'route' && provider === 'tickflow'
  const allowed = !sync.isError && !!sync.data?.config.allow_network &&
    (source === 'route' ? !noPlugin : source === 'eastmoney' && !!sync.data?.direct_sources?.includes('eastmoney'))
  useEffect(() => { onQueryActions(false) }, [allowed, source, provider, onQueryActions])
  const limits = !!(value.buy || value.sell)
  const queue = value.queue ?? 'off'
  const patch = (part: Partial<EtfOrders>) => {
    const next = { ...value, ...part }
    if (!next.buy && !next.sell) next.queue = 'off'
    onChange(next)
  }

  return (
    <details className="mt-2 rounded-btn border border-border bg-base/40 px-2.5 py-2 text-[11px] text-secondary">
      <summary className="cursor-pointer font-medium text-foreground">
        ETF 委托与分红
        <span className="ml-2 font-normal text-muted">
          {value.buy ? '限价买' : '开盘价买'} · {value.sell ? '限价卖' : '开盘价卖'}
          {queue === 'depth' ? ' · 盘中五档' : queue === 'estimate' ? ' · 分钟量估算' : ''}
        </span>
      </summary>
      <div className="mt-2 space-y-2">
        {(['buy', 'sell'] as const).map(side => {
          const limit = value[side]
          const label = side === 'buy' ? '买入' : '卖出'
          const relative = limit && 'ticks' in limit
          const fromSignal = limit && 'signal' in limit
          return (
            <div key={side} className="grid grid-cols-2 items-end gap-2">
              <label>{label}委托
                <select aria-label={label + '委托'} className={input} value={!limit ? 'open' : relative ? 'ticks' : fromSignal ? 'signal' : 'price'}
                  onChange={e => patch({ [side]: e.target.value === 'open' ? null : e.target.value === 'price' ? { price: 0 } : e.target.value === 'signal' ? { signal: true } : { ticks: 0 } })}>
                  {!(nextMinute && side === 'buy') && <option value="open">下一有效分钟开盘</option>}
                  <option value="ticks">相对限价</option>
                  <option value="price">固定限价</option>
                  <option value="signal">策略信号限价</option>
                </select>
              </label>
              {fromSignal && <p className="break-all pb-1">信号行需返回未复权的 {side === 'buy' ? 'limit_price' : 'sell_limit_price'}</p>}
              {limit && !fromSignal && (
                <label>{relative ? '加减档数' : '价格（元）'}
                  <input type="number" aria-label={label + (relative ? '加减档数' : '限价')} className={input}
                    min={relative ? -10000 : 0.001} max={relative ? 10000 : 100000} step={relative ? 1 : 0.001}
                    value={relative ? limit.ticks : limit.price || ''}
                    onChange={e => patch({ [side]: relative ? { ticks: Number(e.target.value) } : { price: Number(e.target.value) } })} />
                </label>
              )}
            </div>
          )
        })}
        {limits && <>
          <p>每档 0.001 元，相对限价按信号分钟原价收盘价加减。{nextMinute ? '买单只在下一分钟有效。' : '买单当日有效，T+0 到定时离场时撤单。'}未卖完的份额次日重新挂单，相对限价改用当日除权参考价。</p>
          <label className="block">盘口排队
            <select className={input} aria-label="盘口排队" value={queue} onChange={e => patch({ queue: e.target.value as EtfOrders['queue'] })}>
              <option value="off">不排队，触价即可成交</option>
              <option value="estimate">按分钟成交量估算</option>
              <option value="depth">按盘中五档模拟</option>
            </select>
          </label>
          {queue !== 'off' && <>
            <div className="grid grid-cols-2 gap-2">
              <label>可参与成交量（%）
                <input type="number" className={input} min={0.01} max={100} step={0.01}
                  value={value.participation_pct ?? 10} onChange={e => patch({ participation_pct: Number(e.target.value) })} />
              </label>
              {queue === 'estimate' && <label>前方排队（手）
                <input type="number" className={input} min={0} step={1} aria-label="前方排队手数"
                  value={value.ahead_lots ?? 0} onChange={e => patch({ ahead_lots: Number(e.target.value) })} />
              </label>}
            </div>
            <p>{queue === 'depth' ? '需 etf_depth5 盘中历史快照，缺失时停止回测。' : '前方手数由你设定。'}同价触及时先消耗前方数量，穿价后按可参与量分批成交。无法还原逐笔撤单。</p>
          </>}
        </>}
        <label className="flex items-center gap-1.5">
          <input type="checkbox" checked={allowed && queryActions} disabled={!allowed} onChange={e => onQueryActions(e.target.checked)} />
          仅本次联网补查分红与拆分
        </label>
        <p>默认使用本地权益明细。{allowed
          ? `勾选后会向${source === 'route' ? provider || '除权因子插件' : '天天基金'}发送相关基金代码，补查结果不写入行情库。`
          : sync.isError ? '未能读取联网设置，仍可离线回测。'
            : noPlugin ? '内置 TickFlow 未接入分红与折算明细，联网补查需要支持该功能的除权因子插件或已授权的其他来源。'
              : '需在「数据 → ETF → 五档与分红」核对授权并开启联网。'}</p>
        <p>模拟成交仅供历史研究。排队及成交量为估算，实际成交和收益可能不同。</p>
        {!validEtfOrders(value) && <p role="alert" className="text-danger">请检查价格、档数、排队手数和成交比例。</p>}
      </div>
    </details>
  )
}
