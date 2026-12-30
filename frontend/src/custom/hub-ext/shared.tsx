/**
 * 个股下钻 hub 扩展页签共享件 — 加载/失败/空态 + 金额格式化。
 *
 * 降级口径 (任务铁律: 单数据源失败页面降级不崩):
 * 失败 → 「取数失败: {error}」; 上游无 error 但无数据 → 「暂无数据」。
 * 与看板 hubWidgets 的「数据暂不可用」区分: 这里是页签内明确取数失败原因。
 */
import { Loader2 } from 'lucide-react'

export function TabLoading({ label = '取数中…' }: { label?: string }) {
  return (
    <div className="flex h-40 items-center justify-center gap-2 text-xs text-muted">
      <Loader2 className="h-4 w-4 animate-spin" />
      <span>{label}</span>
    </div>
  )
}

export function TabError({ error }: { error?: string | null }) {
  return (
    <div className="flex h-40 flex-col items-center justify-center gap-1 px-4 text-center">
      <span className="text-xs text-danger">取数失败: {error || '未知原因'}</span>
      <span className="text-[10px] text-muted/70">数据源 data-hub (:3022) 暂不可用或上游异常, 稍后可重试</span>
    </div>
  )
}

export function TabEmpty({ hint = '暂无数据' }: { hint?: string }) {
  return (
    <div className="flex h-40 items-center justify-center text-xs text-muted">{hint}</div>
  )
}

/** 金额(元) → 带符号 万/亿 (资金流五档单位元)。 */
export function fmtSignedYuan(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return '—'
  const sign = v > 0 ? '+' : v < 0 ? '-' : ''
  const abs = Math.abs(v)
  if (abs >= 1e8) return `${sign}${(abs / 1e8).toFixed(2)}亿`
  if (abs >= 1e4) return `${sign}${(abs / 1e4).toFixed(0)}万`
  return `${sign}${abs.toFixed(0)}元`
}

/** 金额(万, 龙虎榜口径) → 万/亿。 */
export function fmtWan(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return '—'
  const sign = v > 0 ? '+' : v < 0 ? '-' : ''
  const abs = Math.abs(v)
  return `${sign}${abs >= 1e4 ? `${(abs / 1e4).toFixed(2)}亿` : `${abs.toFixed(0)}万`}`
}

/** 股数(股) → 万股/亿股。 */
export function fmtShares(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return '—'
  const abs = Math.abs(v)
  if (abs >= 1e8) return `${(abs / 1e8).toFixed(2)}亿股`
  if (abs >= 1e4) return `${(abs / 1e4).toFixed(0)}万股`
  return `${abs.toFixed(0)}股`
}

/** 红涨绿跌 (全站口径): 净流入红 / 净流出绿。 */
export const FLOW_IN_COLOR = 'rgba(240,68,56,0.75)'
export const FLOW_OUT_COLOR = 'rgba(18,183,106,0.75)'
