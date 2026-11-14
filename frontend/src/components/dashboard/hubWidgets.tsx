/**
 * 看板 data-hub 卡 — 自取数组件 (/api/hub 后端代理 → data-hub :3022)。
 *
 * 与 widgets.tsx 纯展示件不同: 这批数据来自 data-hub 在线接口 (不在 overviewMarket
 * 聚合内), 卡内 useQuery 自取; 失败/空数据一律降级为「数据暂不可用」,
 * 不弹错、不造数 (data-hub 铁律: 取不到即标不可用)。
 * 视觉沿用看板惯例: SectionTitle/KpiCell/MiniMetric + bull/bear 红涨绿跌。
 */
import { useEffect, useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Activity, Landmark, Loader2, Tags, Waves } from 'lucide-react'
import { api, type HubLhbStock, type HubUpdownPoint } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { cn } from '@/lib/cn'
import { KpiCell, MiniMetric, SectionTitle } from './shared'

/** func77 大盘码 — 2026-11-15 实测仅 881001.WI 有数据 (885431/885000/8811xx 均 0 点)。 */
const MF_SECTORS = [
  { code: '881001.WI', label: '全A' },
] as const

/** 任务口径: 机构=super(超大单) 主力=large(大单) 大户=mid(中单) 散户=small(小单)。 */
const MF_TIERS = [
  { key: 'super_net', label: '机构' },
  { key: 'large_net', label: '主力' },
  { key: 'mid_net', label: '大户' },
  { key: 'small_net', label: '散户' },
] as const
type MfTierKey = (typeof MF_TIERS)[number]['key']

/** 空态/降级态: 数据暂不可用 (附上游 error 原文小字, 方便排障)。 */
function HubUnavailable({ error }: { error?: string | null }) {
  return (
    <div className="flex h-full min-h-16 flex-col items-center justify-center gap-1 px-2 text-center">
      <span className="text-xs text-muted">数据暂不可用</span>
      {error && <span className="max-w-[95%] truncate text-[10px] text-muted/70">{error}</span>}
    </div>
  )
}

function HubLoading() {
  return (
    <div className="flex h-full min-h-16 items-center justify-center">
      <Loader2 className="h-4 w-4 animate-spin text-muted" />
    </div>
  )
}

/** 金额(元) → 带符号 万/亿。data-hub 四档资金流单位推测元, 待与手机端对拍。 */
function fmtSignedYuan(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return '—'
  const sign = v > 0 ? '+' : v < 0 ? '-' : ''
  const abs = Math.abs(v)
  if (abs >= 1e8) return `${sign}${(abs / 1e8).toFixed(1)}亿`
  if (abs >= 1e4) return `${sign}${(abs / 1e4).toFixed(0)}万`
  return `${sign}${abs.toFixed(0)}`
}

/** 龙虎榜金额(万) → 万/亿 显示。 */
function fmtWan(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return '—'
  const sign = v > 0 ? '+' : v < 0 ? '-' : ''
  const abs = Math.abs(v)
  return `${sign}${abs >= 1e4 ? `${(abs / 1e4).toFixed(1)}亿` : `${abs.toFixed(0)}万`}`
}

/** func77/func76 time(int hhmmss) → 'HH:MM'。 */
function fmtMinTime(t: number | undefined): string {
  if (t == null || !Number.isFinite(t)) return '—'
  const s = String(Math.floor(t)).padStart(6, '0')
  return `${s.slice(0, 2)}:${s.slice(2, 4)}`
}

/** summary.trade_date (int yyyymmdd) → 'YYYY-MM-DD'。 */
function fmtWindDate(d: unknown): string {
  const s = typeof d === 'number' ? String(d) : ''
  return s.length === 8 ? `${s.slice(0, 4)}-${s.slice(4, 6)}-${s.slice(6, 8)}` : ''
}

/** 轻量分钟曲线 (手写 SVG, 与情绪雷达同法): 零轴虚线 + 单色折线, 正红负绿。 */
function MinuteLine({ values, color }: { values: number[]; color: string }) {
  if (values.length < 2) return null
  const w = 100
  const h = 32
  const min = Math.min(...values, 0)
  const max = Math.max(...values, 0)
  const span = max - min || 1
  const x = (i: number) => (i / (values.length - 1)) * w
  const y = (v: number) => h - ((v - min) / span) * h
  const pts = values.map((v, i) => `${x(i).toFixed(2)},${y(v).toFixed(2)}`).join(' ')
  return (
    <svg viewBox={`0 0 ${w} ${h}`} preserveAspectRatio="none" className="h-14 w-full">
      <line x1={0} x2={w} y1={y(0)} y2={y(0)} stroke="hsl(var(--border))" strokeDasharray="2 2" strokeWidth={1} vectorEffect="non-scaling-stroke" />
      <polyline points={pts} fill="none" stroke={color} strokeWidth={1.4} vectorEffect="non-scaling-stroke" strokeLinejoin="round" />
    </svg>
  )
}

/** 涨停/跌停/开板 三线 (红/绿/灰虚)。 */
function UpdownLines({ points }: { points: HubUpdownPoint[] }) {
  if (points.length < 2) return null
  const w = 100
  const h = 32
  const vals = points.flatMap(p => [p.limit_up ?? 0, p.limit_down ?? 0, p.open_limit ?? 0])
  const max = Math.max(...vals, 1)
  const x = (i: number) => (i / (points.length - 1)) * w
  const y = (v: number) => h - (v / max) * (h - 2) - 1
  const line = (key: 'limit_up' | 'limit_down' | 'open_limit') =>
    points.map((p, i) => `${x(i).toFixed(2)},${y(p[key] ?? 0).toFixed(2)}`).join(' ')
  return (
    <svg viewBox={`0 0 ${w} ${h}`} preserveAspectRatio="none" className="h-14 w-full">
      <polyline points={line('limit_up')} fill="none" stroke="hsl(var(--bull))" strokeWidth={1.4} vectorEffect="non-scaling-stroke" />
      <polyline points={line('limit_down')} fill="none" stroke="hsl(var(--bear))" strokeWidth={1.4} vectorEffect="non-scaling-stroke" />
      <polyline points={line('open_limit')} fill="none" stroke="hsl(var(--fg-muted))" strokeWidth={1} strokeDasharray="3 2" vectorEffect="non-scaling-stroke" />
    </svg>
  )
}

// ===== 卡1: 大盘四档资金流 =====
export function HubMoneyflowBody() {
  const [sector, setSector] = useState<string>(MF_SECTORS[0].code)
  const [tier, setTier] = useState<MfTierKey>('super_net')
  const q = useQuery({
    queryKey: QK.hubMoneyflow(sector),
    queryFn: () => api.hubMarketMoneyflow(sector),
    staleTime: 30_000,
    refetchInterval: 60_000,
    placeholderData: prev => prev,
  })
  const points = q.data?.data?.points ?? []
  const latest = points[points.length - 1]
  const series = points.map(p => p[tier]).filter((v): v is number => typeof v === 'number')
  const tierMeta = MF_TIERS.find(t => t.key === tier) ?? MF_TIERS[0]
  const lastVal = latest?.[tier]
  const curColor = (lastVal ?? 0) >= 0 ? 'hsl(var(--bull))' : 'hsl(var(--bear))'

  return (
    <div className="flex h-full flex-col">
      <SectionTitle
        icon={Waves}
        title="大盘四档资金流"
        hint={
          <span className="inline-flex items-center gap-1.5">
            {MF_SECTORS.map(s => (
              <button
                key={s.code}
                type="button"
                onClick={() => setSector(s.code)}
                className={cn('rounded px-1.5 py-0.5 text-[10px] transition-colors', s.code === sector ? 'bg-accent/15 text-accent' : 'text-muted hover:text-foreground')}
              >
                {s.label}
              </button>
            ))}
            <span className="rounded bg-yellow-500/10 px-1 text-[9px] text-yellow-600 dark:text-yellow-500">待对拍</span>
          </span>
        }
      />
      {q.isPending && points.length === 0 ? (
        <HubLoading />
      ) : !latest ? (
        <HubUnavailable error={q.data?.error ?? q.error?.message} />
      ) : (
        <div className="flex min-h-0 flex-1 flex-col gap-2">
          <div className="grid grid-cols-4 gap-1.5">
            {MF_TIERS.map(t => (
              <KpiCell
                key={t.key}
                label={t.label}
                value={fmtSignedYuan(latest?.[t.key])}
                tone={(latest?.[t.key] ?? 0) > 0 ? 'bull' : (latest?.[t.key] ?? 0) < 0 ? 'bear' : 'neutral'}
              />
            ))}
          </div>
          <div className="min-h-0 flex-1">
            <MinuteLine values={series} color={curColor} />
            <div className="mt-0.5 flex items-center justify-between text-[9px] text-muted">
              <span>{fmtMinTime(points[0]?.time)}</span>
              <span>{`${tierMeta.label} · 当日累计`}</span>
              <span>{fmtMinTime(points[points.length - 1]?.time)}</span>
            </div>
          </div>
          <div className="flex items-center gap-1">
            {MF_TIERS.map(t => (
              <button
                key={t.key}
                type="button"
                onClick={() => setTier(t.key)}
                className={cn('flex-1 rounded px-1 py-0.5 text-[10px] transition-colors', t.key === tier ? 'bg-accent/15 text-accent' : 'text-muted hover:text-foreground')}
              >
                {t.label}
              </button>
            ))}
          </div>
        </div>
      )}
    </div>
  )
}

// ===== 卡2: 涨停梯队/情绪 =====
export function HubUpdownBody() {
  const q = useQuery({
    queryKey: QK.hubUpdown(MF_SECTORS[0].code),
    queryFn: () => api.hubUpdownStat(MF_SECTORS[0].code),
    staleTime: 30_000,
    refetchInterval: 60_000,
    placeholderData: prev => prev,
  })
  const points = q.data?.data?.points ?? []
  const last = points[points.length - 1]
  const diff = last ? (last.limit_up ?? 0) - (last.limit_down ?? 0) : null
  const tradeDate = fmtWindDate(q.data?.data?.summary?.trade_date)

  return (
    <div className="flex h-full flex-col">
      <SectionTitle
        icon={Activity}
        title="涨停跌停情绪"
        hint={<span>{tradeDate ? `${tradeDate} ` : ''}{last ? `截至 ${fmtMinTime(last.time)}` : ''}</span>}
      />
      {q.isPending && points.length === 0 ? (
        <HubLoading />
      ) : !last ? (
        <HubUnavailable error={q.data?.error ?? q.error?.message} />
      ) : (
        <div className="flex min-h-0 flex-1 flex-col gap-2">
          <div className="grid grid-cols-2 gap-1.5">
            <KpiCell
              label="涨停-跌停差"
              value={diff == null ? '—' : String(diff)}
              tone={diff == null || diff === 0 ? 'neutral' : diff > 0 ? 'bull' : 'bear'}
            />
            <KpiCell label="炸板数" value={last.open_limit ?? '—'} tone="accent" />
          </div>
          <div className="grid grid-cols-3 gap-1.5">
            <MiniMetric label="涨停" value={last.limit_up == null ? '—' : String(last.limit_up)} cls="text-bull" />
            <MiniMetric label="跌停" value={last.limit_down == null ? '—' : String(last.limit_down)} cls="text-bear" />
            <MiniMetric label="开板" value={last.open_limit == null ? '—' : String(last.open_limit)} />
          </div>
          <div className="min-h-0 flex-1">
            <UpdownLines points={points} />
            <div className="mt-0.5 flex items-center justify-between text-[9px] text-muted">
              <span>{fmtMinTime(points[0]?.time)}</span>
              <span>涨停 / 跌停 / 开板</span>
              <span>{fmtMinTime(points[points.length - 1]?.time)}</span>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}

// ===== 卡3: 龙虎榜 =====
/** data-hub lhb 域全市场返回只有榜单汇总 (无席位明细), 三栏按真实字段取:
 *  净买额 / 净卖额 / 上榜额(买+卖合计)。 */
function lhbColumns(stocks: HubLhbStock[]) {
  const byNet = [...stocks].sort((a, b) => b.net_buy_wan - a.net_buy_wan)
  return [
    { label: '净买额榜 TOP5', rows: byNet.slice(0, 5), pick: (r: HubLhbStock) => r.net_buy_wan, tone: 'bull' },
    { label: '净卖额榜 TOP5', rows: [...byNet].reverse().slice(0, 5), pick: (r: HubLhbStock) => r.net_buy_wan, tone: 'bear' },
    { label: '上榜额榜 TOP5', rows: [...stocks].sort((a, b) => b.buy_wan + b.sell_wan - (a.buy_wan + a.sell_wan)).slice(0, 5), pick: (r: HubLhbStock) => r.buy_wan + r.sell_wan, tone: 'accent' },
  ] as const
}

export function HubLhbBody({ onStock }: { onStock?: (symbol: string, name?: string, navList?: { symbol: string; name?: string }[]) => void }) {
  const q = useQuery({
    queryKey: QK.hubLhb,
    queryFn: () => api.hubLhb(),
    staleTime: 5 * 60_000,
    refetchInterval: 5 * 60_000,
    placeholderData: prev => prev,
  })
  const stocks = q.data?.data?.stocks ?? []
  const cols = useMemo(() => lhbColumns(stocks), [stocks])
  const navList = useMemo(() => stocks.slice(0, 8).map(s => ({ symbol: s.code, name: s.name })), [stocks])
  const date = q.data?.data?.date

  return (
    <div className="flex h-full flex-col">
      <SectionTitle icon={Landmark} title="龙虎榜" hint={<span>{date ? `${date} ` : ''}{stocks.length ? `共${stocks.length}只` : ''}</span>} />
      {q.isPending && stocks.length === 0 ? (
        <HubLoading />
      ) : stocks.length === 0 ? (
        <HubUnavailable error={q.data?.error ?? q.error?.message} />
      ) : (
        <div className="grid min-h-0 flex-1 grid-cols-3 gap-x-3 gap-y-1 overflow-hidden">
          {cols.map(col => (
            <div key={col.label} className="min-w-0">
              <div className="mb-1 text-[10px] font-medium text-muted">{col.label}</div>
              <div className="space-y-0.5">
                {col.rows.map(row => (
                  <button
                    key={`${col.label}-${row.code}`}
                    type="button"
                    onClick={() => onStock?.(row.code, row.name, navList)}
                    className="flex w-full items-center justify-between gap-1.5 rounded px-1 py-0.5 text-left transition-colors hover:bg-elevated"
                    title={row.reason}
                  >
                    <span className="min-w-0 truncate text-[11px] text-foreground">{row.name}</span>
                    <span className={cn('shrink-0 font-mono text-[10px] tabular-nums', col.tone === 'bull' ? 'text-bull' : col.tone === 'bear' ? 'text-bear' : 'text-accent')}>
                      {fmtWan(col.pick(row))}
                    </span>
                  </button>
                ))}
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  )
}

// ===== 卡4: 自选股概念标签 =====
/** 自选逐票取概念 (东财 1.2s/票串行限流, 必须串行取), 取回的标签 24h 缓存;
 *  单票失败降级为隐藏标签, 不报红 (任务要求)。 */
const CONCEPT_STOCK_LIMIT = 10

export function HubConceptsBody() {
  const wl = useQuery({
    queryKey: QK.watchlist,
    queryFn: () => api.watchlistList(),
    staleTime: 60_000,
  })
  const stocks = useMemo(() => (wl.data?.symbols ?? []).slice(0, CONCEPT_STOCK_LIMIT), [wl.data])
  const [cursor, setCursor] = useState(0)
  const [tags, setTags] = useState<Record<string, string[]>>({})
  const current = stocks[cursor]
  const cq = useQuery({
    queryKey: QK.hubConcepts(current?.symbol ?? ''),
    queryFn: () => api.hubConcepts(current!.symbol),
    enabled: !!current,
    staleTime: 24 * 3600_000,
  })
  // 自选列表变化 (增删) 时重新排队; 已取回的标签按 symbol 保留 (内容不变不闪)
  useEffect(() => { setCursor(0) }, [stocks])
  useEffect(() => {
    const sym = current?.symbol
    if (!sym || !cq.isSuccess) return
    const code6 = sym.match(/\d{6}/)?.[0] ?? ''
    const names = (cq.data?.data?.[code6] ?? [])
      .map(i => i.name)
      .filter((x): x is string => !!x)
    setTags(prev => ({ ...prev, [sym]: names }))
    setCursor(c => c + 1)
  }, [cq.isSuccess, cq.data, current?.symbol])

  const total = wl.data?.symbols?.length ?? 0
  const pendingSymbol = cq.isFetching ? current?.symbol : undefined

  return (
    <div className="flex h-full flex-col">
      <SectionTitle icon={Tags} title="自选股概念标签" hint={<span>{total ? `${total > CONCEPT_STOCK_LIMIT ? `前${CONCEPT_STOCK_LIMIT}/` : ''}${total}只` : ''}</span>} />
      {wl.isPending ? (
        <HubLoading />
      ) : stocks.length === 0 ? (
        <div className="flex flex-1 items-center justify-center px-2 text-center text-xs text-muted">自选为空, 添加自选后展示概念标签</div>
      ) : (
        <div className="min-h-0 flex-1 space-y-1 overflow-y-auto pr-0.5">
          {stocks.map(s => {
            const t = tags[s.symbol]
            return (
              <div key={s.symbol} className="flex items-center justify-between gap-2 rounded-md bg-elevated/45 px-2 py-1">
                <div className="flex min-w-0 items-baseline gap-1.5">
                  <span className="truncate text-[11px] font-medium text-foreground">{s.name || s.symbol}</span>
                  <span className="shrink-0 font-mono text-[10px] text-muted">{s.symbol}</span>
                </div>
                <div className="flex shrink-0 items-center gap-1">
                  {s.symbol === pendingSymbol && t === undefined && <Loader2 className="h-3 w-3 animate-spin text-muted" />}
                  {(t ?? []).slice(0, 4).map(name => (
                    <span key={name} className="max-w-28 truncate rounded bg-accent/10 px-1.5 py-0.5 text-[10px] text-accent">{name}</span>
                  ))}
                </div>
              </div>
            )
          })}
        </div>
      )}
    </div>
  )
}
