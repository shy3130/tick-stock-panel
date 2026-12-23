/**
 * 通用列表列自定义组件。
 *
 * 布局：
 * - 上半区「已启用」：已启用的列，@dnd-kit 拖拽排序
 * - 下半区「内置列」：按业务分组折叠
 * - 底部「扩展数据列」：复用 ext_data schema，按需添加字段
 */
import React, { useState, useCallback, useEffect, useMemo, useRef } from 'react'
import { motion, AnimatePresence } from 'framer-motion'
import {
  DndContext, closestCenter, KeyboardSensor, PointerSensor,
  useSensor, useSensors, type DragEndEvent,
} from '@dnd-kit/core'
import {
  arrayMove, SortableContext, sortableKeyboardCoordinates,
  useSortable, verticalListSortingStrategy,
} from '@dnd-kit/sortable'
import { CSS } from '@dnd-kit/utilities'
import { X, GripVertical, Plus, ChevronDown, ChevronRight, Database, Settings2, Search, Trash2 } from 'lucide-react'
import { api } from '@/lib/api'
import { useQuery } from '@tanstack/react-query'
import { QK } from '@/lib/queryKeys'
import type { ColumnConfig, ColumnGroup, ExtColumnDisplayConfig, CandleColumnConfig, IntradayColumnConfig, AuctionBarWidth, ChartLinkConfig, ColumnDisplayRule, ComputedColumnConfig, ComputedColumnPart } from '@/lib/list-columns'
import {
  resolveCandleConfig, resolveIntradayConfig, hasAuctionVolumeField, isAuctionActive, AUCTION_WIDTH_RATIOS,
  resolveChartLink, LINK_HEIGHT_BOUNDS, restoreColumnsFromBaseline, supportsDisplayRule, createComputedColumn,
  resolveExtBarColors, type ExtBarConfig,
} from '@/lib/list-columns'
import { resolveDisplayValue, displayToneClass, parseComputedTemplate, resolveComputedPart, unmappedTemplateAliases } from '@/lib/column-display'
import { compileDisplayExpression } from '@/lib/display-expression'
import { MiniIntraday } from '@/components/stock-table/MiniIntraday'
import { MiniCandlestick } from '@/components/stock-table/MiniCandlestick'
import { ExtSparkChart } from '@/components/screener/ExtSparkChart'
import { EVENT_COLORS, EVENT_LABELS } from '@/lib/daily-candle-events'
import { useTheme } from '@/lib/theme'
import type { MinuteKlineRow, KlineRow } from '@/lib/api'
import { useDialogBackdrop } from '@/lib/useDialogBackdrop'

export interface ListColumnCustomizerProps {
  columns: ColumnConfig[]
  groups: ColumnGroup[]
  onChange: (columns: ColumnConfig[]) => void
  open: boolean
  onClose: () => void
  title?: string
  builtinSectionLabel?: string
  extColumnAlign?: 'left' | 'center' | 'right'
  extFieldFilter?: (field: { name: string; label: string; type: string }) => boolean
  /** 是否显示扩展数据列区块（默认 true；信息条等无法渲染 ext 数据的场景设为 false）。 */
  showExtColumns?: boolean
  /** 是否显示「单独显示」勾选项（默认 false；仅信息条场景启用，让某列独占一行）。 */
  showStandaloneToggle?: boolean
  /**
   * 是否禁用遮罩背景模糊 (backdrop-blur)。默认 false。
   * 信息条场景 (宿主含 Canvas K线/分时图) 传 true：blur 会对 Canvas 做逐帧 GPU 合成，
   * 是抽屉打开/滑动卡顿的主因；改纯半透明遮罩后合成层锐减。
   * 策略/自选页背后是 DOM 表格，blur 开销可忽略，保持默认。
   */
  disableBackdropBlur?: boolean
  /**
   * 「默认方案」快照的读写接口 (可选)。传入后头部出现「保存为默认方案」按钮,
   * 且「恢复默认」回到这份快照 (未保存过时回退内置默认)。
   * 不传则只提供内置默认恢复 (兼容旧调用方)。
   */
  baselineStore?: {
    get: () => ColumnConfig[] | null
    set: (cols: ColumnConfig[]) => void
    /** 有多套方案时，将本地默认快照称为还原点，避免和全局方案混淆。 */
    profileDefaults?: ColumnConfig[]
  }
  toolbar?: React.ReactNode
  /** 需要显式保存的调用方可提供提交区。 */
  footer?: React.ReactNode
  submitting?: boolean
}

/** 判断扩展数据字段类型是否为数字(int/float/double/number/decimal 等)。
 * 旧列 source 无 fieldType 时默认 true(放宽), 让旧列也能配置数字格式 ——
 * 若列实际非数字, 渲染时 typeof val==='number' 判断会跳过格式化, 无副作用。 */
/** 数字输入: 聚焦期间完全自由编辑 (随意清空/输入中间态), 失焦时统一收敛 —
 *  合法数字钳制到 [min, max] 后提交; 空或非数字恢复聚焦前的数字。
 *  受控父值在聚焦期间不干扰草稿, 避免逐位输入被即时钳制/回填打断。 */
export function RangeNumberInput({
  value, min, max, step, onCommit, className,
}: {
  value: number
  min: number
  max: number
  step?: number
  onCommit: (v: number) => void
  className?: string
}) {
  const [draft, setDraft] = useState<string | null>(null)
  // 同步 ref: onBlur 在 setState 之后触发, 闭包里的 draft 会过期
  const draftRef = useRef<string | null>(null)
  const setDraftBoth = (v: string | null) => {
    draftRef.current = v
    setDraft(v)
  }

  return (
    <input
      type="number" min={min} max={max} step={step}
      value={draft ?? String(value)}
      onFocus={() => setDraftBoth(String(value))}
      onChange={e => setDraftBoth(e.target.value)}
      onBlur={() => {
        const raw = draftRef.current
        setDraftBoth(null)
        if (raw == null) return
        const num = Number(raw)
        // 空 / 非数字 → 不提交, 草稿清空后自动显示聚焦前的数字
        if (raw.trim() === '' || !Number.isFinite(num)) return
        onCommit(Math.max(min, Math.min(max, num)))
      }}
      onKeyDown={e => {
        if (e.key === 'Enter') e.currentTarget.blur()
        if (e.key === 'Escape') {
          setDraftBoth(null)  // 丢弃草稿 → onBlur 读到 null, 恢复原值
          e.currentTarget.blur()
        }
      }}
      className={className}
    />
  )
}

function isNumericFieldType(ft?: string): boolean {
  if (!ft) return true
  const t = ft.toLowerCase()
  // 明确是文本类则不显示
  if (['str', 'string', 'text', 'char', 'varchar', 'date', 'time', 'bool', 'boolean'].some(k => t.includes(k))) {
    return false
  }
  return true
}

/** 显示规则 / 合成列面板的输入框与下拉样式 */
const RULE_INPUT_CLS = 'flex-1 min-w-0 h-7 rounded bg-elevated border border-border text-foreground text-xs px-2 placeholder:text-muted focus:outline-none focus:border-accent/50'

/** 模块级空数组常量：extSchema 未加载时用，避免 `?? []` 每次创建新引用导致 useMemo 失效。 */
const EMPTY_EXT_TABLES: readonly { id: string; label: string; mode: string; columns: { name: string; label: string; type: string }[] }[] = []

/** 分时列「效果预览」固定样例数据 (零网络依赖): 6 根分钟K 围绕昨收 10 波动,
 *  竞价价格/匹配量/未匹配量各给少量点 — 配置面板据此即时反映当前配置效果 */
const PREVIEW_ROWS: MinuteKlineRow[] = [
  { datetime: '2026-10-20 09:31:00', open: 9.96, high: 9.97, low: 9.95, close: 9.96, volume: 320, amount: 318720 },
  { datetime: '2026-10-20 09:32:00', open: 9.90, high: 9.91, low: 9.89, close: 9.90, volume: 540, amount: 534600 },
  { datetime: '2026-10-20 09:33:00', open: 9.94, high: 9.95, low: 9.93, close: 9.94, volume: 210, amount: 208740 },
  { datetime: '2026-10-20 09:34:00', open: 10.02, high: 10.03, low: 10.01, close: 10.02, volume: 760, amount: 761520 },
  { datetime: '2026-10-20 09:35:00', open: 10.08, high: 10.09, low: 10.07, close: 10.08, volume: 900, amount: 907200 },
  { datetime: '2026-10-20 09:36:00', open: 10.05, high: 10.06, low: 10.04, close: 10.05, volume: 430, amount: 432150 },
]
/** 竞价预览序列: 价格 3 点 (<2 点会退化, 预览需要成线) + 匹配量/未匹配量各 2 点 */
const PREVIEW_AUCTION = {
  price: [['09:15:00', 9.92], ['09:20:00', 9.98], ['09:25:00', 10.02]] as [string, number][],
  match: [['09:15:00', 120], ['09:25:00', 480]] as [string, number][],
  unmatched: [['09:15:00', 260], ['09:25:00', -180]] as [string, number][],
}
/** 日k列「效果预览」固定样例数据 (零网络依赖): 12 根日 K, 涨跌交替、
 *  成交量有高有低 — 配置面板据此即时反映宽高与量带效果 */
const PREVIEW_KLINES: KlineRow[] = [
  { date: '2026-10-12', open: 9.85, high: 10.05, low: 9.74, close: 10.00, volume: 2100 },
  { date: '2026-10-13', open: 10.04, high: 10.14, low: 9.82, close: 10.10, volume: 3500 },
  { date: '2026-10-14', open: 10.14, high: 11.11, low: 10.06, close: 11.11, volume: 5200, signal_limit_up: true },
  { date: '2026-10-15', open: 11.85, high: 12.22, low: 11.40, close: 11.54, volume: 5800, signal_broken_limit_up: true },
  { date: '2026-10-16', open: 11.50, high: 11.80, low: 11.20, close: 11.32, volume: 3100 },
  { date: '2026-10-19', open: 11.20, high: 11.26, low: 10.19, close: 10.19, volume: 4300, signal_limit_down: true },
  { date: '2026-10-20', open: 9.33, high: 10.08, low: 9.17, close: 10.03, volume: 5800,
    raw_low: 9.17, raw_close: 10.03, limit_down_price: 9.175 },
  { date: '2026-10-21', open: 10.05, high: 10.28, low: 9.94, close: 10.21, volume: 2400 },
  { date: '2026-10-22', open: 10.19, high: 11.23, low: 10.12, close: 10.70, volume: 4600, signal_broken_limit_up: true },
  { date: '2026-10-23', open: 10.68, high: 10.76, low: 10.28, close: 10.34, volume: 2600 },
  { date: '2026-10-26', open: 10.10, high: 10.30, low: 9.31, close: 9.70, volume: 3200,
    raw_low: 9.31, raw_close: 9.70, limit_down_price: 9.315 },
  { date: '2026-10-27', open: 9.75, high: 10.15, low: 9.63, close: 10.05, volume: 1900 },
]

const PREVIEW_BARS: [string, number][] = [3, 5, -2, -4, -1, 2, 4, 7, 5, 8].map((v, i) => [String(i), v])

function ExtBarColorFields({ config, onUpdate }: {
  config: ExtBarConfig
  onUpdate: (patch: ExtBarConfig) => void
}) {
  const colors = resolveExtBarColors(config)
  return (
    <>
      <div className="flex items-center gap-2 text-xs">
        <label className="flex flex-1 min-w-0 items-center gap-2">
          <span className="text-secondary w-16 shrink-0">柱状图配色</span>
          <select aria-label="柱状图配色" className={RULE_INPUT_CLS}
            value={colors ? 'sign' : 'single'}
            onChange={e => onUpdate({ barColorMode: e.target.value === 'sign' ? 'sign' : 'single' })}>
            <option value="sign">按正负分色</option>
            <option value="single">单色（主题色）</option>
          </select>
        </label>
        {colors && (
          <button type="button" disabled={!config.barColors}
            onClick={() => onUpdate({ barColors: undefined })}
            className="h-7 shrink-0 text-[11px] text-accent disabled:text-muted disabled:cursor-default">
            恢复红绿
          </button>
        )}
      </div>
      {colors && (
        <div className="flex flex-wrap items-center gap-2 text-xs text-secondary">
          <div role="img" aria-label="柱状图配色预览" title="配色预览（示例数据）">
            <ExtSparkChart kind="bar" points={PREVIEW_BARS} width={64} height={32} barConfig={config} />
          </div>
          {([['positive', '正值'], ['negative', '负值']] as const).map(([key, label]) => (
            <label key={key} className="flex items-center gap-1.5 cursor-pointer">
              <input type="color" aria-label={label + '颜色'} value={colors[key]}
                onChange={e => onUpdate({ barColorMode: 'sign', barColors: { ...colors, [key]: e.target.value } })}
                className="h-7 w-8 cursor-pointer rounded border border-border bg-elevated p-0.5 focus-visible:outline-accent" />
              {label}
            </label>
          ))}
        </div>
      )}
    </>
  )
}

/** 显示规则字段组（表达式 / 着色 / 小数位 / 正号）。内置数值列与扩展列共用；
 *  示例原始值可改，右侧即时预览变换与着色效果（零网络依赖）。 */
function DisplayRuleFields({ col, onUpdate }: {
  col: ColumnConfig
  onUpdate: (patch: Partial<ColumnDisplayRule>) => void
}) {
  const rule = col.displayRule ?? {}
  const [sample, setSample] = useState('-16')
  const sampleNum = Number(sample)
  const sampleOk = sample.trim() !== '' && Number.isFinite(sampleNum)
  const compiled = compileDisplayExpression(rule.expression)
  const error = compiled && 'error' in compiled ? compiled.error : null
  // 规则未生效 (还没填表达式也没开着色) 时预览原值, 让人看得到起点
  const preview = sampleOk
    ? resolveDisplayValue(sampleNum, col) ?? { text: String(sampleNum), tone: null }
    : null
  return (
    <>
      <label className="flex items-center gap-2 text-xs">
        <span className="text-secondary w-16 shrink-0">表达式</span>
        <input
          type="text"
          aria-label="显示表达式"
          value={rule.expression ?? ''}
          onChange={e => onUpdate({ expression: e.target.value.trim() ? e.target.value : undefined })}
          placeholder="x 为原始值，如 -x"
          className={RULE_INPUT_CLS}
        />
      </label>
      {error && <p className="text-[10px] text-warning pl-[72px]">{error}，保存前按原值显示</p>}
      <label className="flex items-center gap-2 text-xs">
        <span className="text-secondary w-16 shrink-0">着色</span>
        <select
          aria-label="着色"
          value={rule.color ?? 'none'}
          onChange={e => onUpdate({ color: e.target.value as NonNullable<ColumnDisplayRule['color']> })}
          className={RULE_INPUT_CLS}
        >
          <option value="none">不着色</option>
          <option value="sign">按正负（正=红，负=绿）</option>
          <option value="invert">反向（正=绿，负=红）</option>
        </select>
      </label>
      <label className="flex items-center gap-2 text-xs">
        <span className="text-secondary w-16 shrink-0">小数位</span>
        <select
          aria-label="小数位"
          value={rule.decimals ?? 'auto'}
          onChange={e => onUpdate({ decimals: e.target.value === 'auto' ? undefined : Number(e.target.value) })}
          className={RULE_INPUT_CLS}
        >
          <option value="auto">自动（整数 0 位，小数 2 位）</option>
          {[0, 1, 2, 3, 4].map(d => <option key={d} value={d}>{d}</option>)}
        </select>
      </label>
      {/* 符号模板: 一次机制覆盖所有符号需求 (箭头/正号/涨跌/自定义文字)。
          旧配置的 plusSign / arrows 仍生效 —— 展示时回退到对应模板。 */}
      <div className="flex items-start gap-2 text-xs">
        <span className="text-secondary w-16 shrink-0 pt-1.5">符号</span>
        <div className="flex-1 space-y-1.5">
          {([
            ['positive', '正', '+{n}', '如 +16 / ↑5 / 涨5 / 5↑'],
            ['negative', '负', '-{n}', '留空 = 默认带负号'],
            ['zero', '零', '0', '留空 = 原样 0'],
          ] as const).map(([key, label, placeholder, hint]) => (
            <div key={key} className="flex items-center gap-1.5">
              <span className="text-[10px] text-muted w-3 shrink-0">{label}</span>
              <input
                type="text"
                aria-label={`符号模板 ${label}`}
                value={rule.format?.[key] ?? ''}
                onChange={e => {
                  const next = { ...(rule.format ?? {}), [key]: e.target.value || undefined }
                  const hasAny = Object.values(next).some(v => !!v?.trim())
                  // 三项都清空时移除 format, 回到默认写法
                  onUpdate({ format: hasAny ? next : undefined })
                }}
                placeholder={placeholder}
                title="{n} 代表数值绝对值，小数位由上面的「小数位」控制"
                className={RULE_INPUT_CLS}
              />
              <span className="text-[9px] text-muted/60 shrink-0">{hint}</span>
            </div>
          ))}
          <p className="text-[10px] text-muted pl-4">
            {'{n}'} 代表数值，如 <code className="text-accent">↑{'{n}'}</code> → ↑5
          </p>
        </div>
      </div>
      <div className="flex items-center gap-2 text-xs">
        <span className="text-secondary w-16 shrink-0">示例预览</span>
        <input
          type="number"
          aria-label="示例原始值"
          value={sample}
          onChange={e => setSample(e.target.value)}
          className="w-20 h-7 rounded bg-elevated border border-border text-foreground text-xs px-2 text-center focus:outline-none focus:border-accent/50"
        />
        <span className="text-[10px] text-muted">→</span>
        <span className={`font-mono text-xs tabular-nums ${displayToneClass(preview?.tone ?? null)}`}>{preview ? preview.text : '—'}</span>
      </div>
      <p className="text-[10px] text-muted leading-relaxed">
        表达式支持 x、数字、+ - * / %、括号及 abs/round/floor/ceil/sqrt/log/log10/min/max/pow；着色按变换后的值判断。合成列引用本列时沿用这里的规则。
      </p>
    </>
  )
}

/** 合成列预览的示例原始值（按引用顺序取前几项的预设，再多按序号递增）；每项可改，即时看到拼接效果 */
const COMPUTED_SAMPLE_VALUES = ['19', '-30', '2.5', '1234']

function ComputedPreview({ col, columns }: { col: ColumnConfig; columns: ColumnConfig[] }) {
  const cfg = col.computedConfig
  const [samples, setSamples] = useState<Record<string, string>>({})
  if (!cfg) return null
  const sampleOf = (alias: string, idx: number): { raw: number | null; text: string } => {
    const s = samples[alias] ?? (COMPUTED_SAMPLE_VALUES[idx] ?? String(100 + idx))
    const n = Number(s)
    return s.trim() === '' || !Number.isFinite(n) ? { raw: null, text: s } : { raw: n, text: s }
  }
  const segments = parseComputedTemplate(cfg)
  return (
    <>
      {cfg.parts.length > 0 && (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs">
          <span className="text-secondary w-16 shrink-0">示例数据</span>
          {cfg.parts.map((p, i) => (
            <label key={p.columnId} className="flex items-center gap-1">
              <span className="text-[10px] text-muted">{p.alias}</span>
              <input
                type="number"
                aria-label={`示例 ${p.alias}`}
                value={sampleOf(p.alias, i).text}
                onChange={e => setSamples(prev => ({ ...prev, [p.alias]: e.target.value }))}
                className="w-16 h-6 rounded bg-elevated border border-border text-foreground text-[11px] px-1.5 text-center focus:outline-none focus:border-accent/50"
              />
            </label>
          ))}
        </div>
      )}
      <div className="flex items-center gap-2 text-xs">
        <span className="text-secondary w-16 shrink-0">效果预览</span>
        <span className="px-2 py-1 rounded bg-base border border-border/60 font-mono tabular-nums">
          {segments.map((seg, i) => {
            if (seg.kind === 'text') return <span key={i}>{seg.text}</span>
            const idx = cfg.parts.findIndex(p => p.columnId === seg.part.columnId)
            const refCol = columns.find(c => c.id === seg.part.columnId)
            const resolved = resolveComputedPart(sampleOf(seg.part.alias, idx).raw, refCol)
            return <span key={i} className={displayToneClass(resolved.tone)}>{resolved.text}</span>
          })}
        </span>
      </div>
    </>
  )
}

function SortableActiveCol({ col, onRemove, onConfig, configOpen, extTableLabel, extConfig, candleConfig: candlePanel, intradayConfig: intradayPanel, strategiesConfig, computedConfig, ruleConfig, showStandaloneToggle, onToggleStandalone }: {
  col: ColumnConfig
  onRemove: (id: string) => void
  onConfig: (id: string | null) => void
  configOpen: boolean
  extTableLabel: string
  extConfig: () => React.ReactNode
  candleConfig: () => React.ReactNode
  intradayConfig: () => React.ReactNode
  strategiesConfig: () => React.ReactNode
  computedConfig: () => React.ReactNode
  ruleConfig: () => React.ReactNode
  showStandaloneToggle?: boolean
  onToggleStandalone?: (id: string) => void
}) {
  const {
    attributes, listeners, setNodeRef, transform, transition, isDragging,
  } = useSortable({ id: col.id })
  const isExt = col.source.type === 'ext'
  const isCandle = col.source.type === 'builtin' && col.source.key === 'candle'
  const isIntraday = col.source.type === 'builtin' && col.source.key === 'intraday'
  const isStrategies = col.source.type === 'builtin' && col.source.key === 'strategies'
  const isComputed = col.source.type === 'computed'
  // 内置列里只有承载单一数值的才开放显示规则 (图表/标签/文本列不适用)
  const hasRule = col.source.type === 'builtin' && supportsDisplayRule(col)
  const hasConfig = isExt || isCandle || isIntraday || isStrategies || isComputed || hasRule
  const label = isComputed
    ? `${col.label}（合成列）`
    : isExt
      ? `${col.label}（${extTableLabel}）`
      : col.label

  return (
    <>
      <div
        ref={setNodeRef}
        data-col-row={col.id}
        style={{
          transform: CSS.Transform.toString(transform),
          transition,
          opacity: isDragging ? 0.5 : 1,
          zIndex: isDragging ? 10 : undefined,
        }}
        className={`flex items-center gap-2 px-2 py-1.5 rounded-lg group border ${
          isDragging ? 'bg-elevated shadow-lg border-transparent'
            : configOpen ? 'bg-accent/8 border-accent/30'
              : 'border-transparent hover:bg-elevated/50'
        }`}
      >
        <span
          {...attributes}
          {...listeners}
          className="cursor-grab active:cursor-grabbing text-muted hover:text-foreground transition-colors shrink-0"
        >
          <GripVertical className="h-3.5 w-3.5" />
        </span>
        <button
          onClick={() => hasConfig && onConfig(configOpen ? null : col.id)}
          disabled={!hasConfig}
          className={`flex-1 min-w-0 text-left ${hasConfig ? 'cursor-pointer' : 'cursor-default'}`}
          title={hasConfig ? '点击配置' : undefined}
        >
          <span className="block text-xs text-foreground truncate">{label}</span>
        </button>
        {showStandaloneToggle && (
          <button
            onClick={() => onToggleStandalone?.(col.id)}
            className={`flex items-center gap-0.5 px-1.5 py-0.5 rounded text-[10px] transition-colors shrink-0 ${
              col.standalone
                ? 'text-accent bg-accent/10'
                : 'text-muted hover:text-secondary opacity-0 group-hover:opacity-100'
            }`}
            title={col.standalone ? '取消单独显示' : '单独一行显示'}
          >
            {col.standalone ? '单独' : '单行'}
          </button>
        )}
        {hasConfig && (
          <button
            onClick={() => onConfig(configOpen ? null : col.id)}
            className={`shrink-0 p-1 rounded transition-colors ${configOpen ? 'text-accent bg-accent/10' : 'text-muted hover:text-accent hover:bg-elevated'}`}
            title={configOpen ? '收起配置' : '配置'}
          >
            <Settings2 className="h-3.5 w-3.5" />
          </button>
        )}
        <button
          onClick={() => onRemove(col.id)}
          className="shrink-0 p-1 rounded text-muted hover:text-danger hover:bg-elevated transition-colors"
          title="移出列表"
        >
          <X className="h-3.5 w-3.5" />
        </button>
      </div>
      {hasConfig && configOpen && (
        <div className="mb-1">
          {isExt ? extConfig()
            : isCandle ? candlePanel()
              : isIntraday ? intradayPanel()
                : isStrategies ? strategiesConfig()
                  : isComputed ? computedConfig()
                    : ruleConfig()}
        </div>
      )}
    </>
  )
}

export function ListColumnCustomizerInner({
  columns,
  groups,
  onChange,
  open,
  onClose,
  title = '自定义列',
  builtinSectionLabel = '内置列',
  extColumnAlign = 'center',
  extFieldFilter,
  showExtColumns = true,
  showStandaloneToggle = false,
  disableBackdropBlur = false,
  baselineStore,
  toolbar,
  footer,
  submitting = false,
}: ListColumnCustomizerProps) {
  const theme = useTheme()
  const extSchema = useQuery({
    queryKey: QK.extDataSchemaAll,
    queryFn: api.extDataSchemaAll,
    enabled: open && showExtColumns,
    staleTime: 60_000,
  })
  const backdrop = useDialogBackdrop(onClose)

  /** 时序扩展表的生效粒度: schema 透出值优先; 旧后端无该字段时退回 time_field 判定。
 *  snapshot 表 (无历史分区) 与未知表 → null, 不提供序列形态配置。 */
function extGranularityOf(
  tables: readonly { id: string; mode?: string; time_field?: string | null; granularity?: 'intraday' | 'daily' | null }[],
  configId: string,
): 'intraday' | 'daily' | null {
  const t = tables.find(x => x.id === configId)
  if (!t || t.mode !== 'timeseries') return null
  return t.granularity ?? (t.time_field ? 'intraday' : 'daily')
}

// 多盘表识别用 ref 镜像 (schema 查询数据), 让 addExtColumn 保持稳定引用
  const extTablesRef = useRef<readonly { id: string; time_field?: string | null; granularity?: 'intraday' | 'daily' | null }[]>([])
  extTablesRef.current = extSchema.data?.items ?? []

  // columns/onChange 用 ref 镜像，让下方多数 useCallback 空依赖（addExtColumn 例外，
  // 依赖 props.extColumnAlign）。callback 引用稳定后，columns 变更不再导致
  // SortableActiveCol 等子组件因 props 变化而无谓重渲染。
  const columnsRef = useRef(columns)
  columnsRef.current = columns
  const onChangeRef = useRef(onChange)
  onChangeRef.current = onChange

  const [searchQuery, setSearchQuery] = useState('')
  const [expandedGroups, setExpandedGroups] = useState<Set<string>>(new Set())
  const [configOpenId, setConfigOpenId] = useState<string | null>(null)
  const [expandedTables, setExpandedTables] = useState<Set<string>>(new Set())
  /** 「保存为默认方案」成功时刻 — 只用于给按钮一个短暂的成功反馈 */
  const [baselineSavedAt, setBaselineSavedAt] = useState<number | null>(null)
  /** 恢复默认的二次确认弹窗 */
  const [confirmReset, setConfirmReset] = useState(false)
  const hasBaseline = !!baselineStore?.get()

  const colById = useMemo(() => new Map(columns.map(c => [c.id, c])), [columns])
  const keyToId = useMemo(() => {
    const m = new Map<string, string>()
    for (const c of columns) {
      if (c.source.type === 'builtin' || c.source.type === 'computed') m.set(c.source.key, c.id)
    }
    return m
  }, [columns])

  const activeCols = useMemo(() => columns.filter(c => !c.pinned && c.visible), [columns])

  const toggleVisible = useCallback((colId: string) => {
    const cols = columnsRef.current
    onChangeRef.current(cols.map(c =>
      c.id === colId && !c.pinned ? { ...c, visible: !c.visible } : c
    ))
  }, [])

  const toggleStandalone = useCallback((colId: string) => {
    const cols = columnsRef.current
    onChangeRef.current(cols.map(c =>
      c.id === colId ? { ...c, standalone: !c.standalone } : c
    ))
  }, [])

  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 5 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  )

  const handleDragEnd = useCallback((event: DragEndEvent) => {
    const { active, over } = event
    if (!over || active.id === over.id) return
    const cols = columnsRef.current
    const reorderCols = cols.filter(c => !c.pinned)
    const pinnedCols = cols.filter(c => c.pinned)
    const ids = reorderCols.map(c => c.id)
    const oldIdx = ids.indexOf(active.id as string)
    const newIdx = ids.indexOf(over.id as string)
    if (oldIdx < 0 || newIdx < 0) return
    const reordered = arrayMove(reorderCols, oldIdx, newIdx)
    onChangeRef.current([...pinnedCols, ...reordered])
  }, [])

  const addExtColumn = useCallback((configId: string, fieldName: string, fieldLabel?: string, fieldType?: string) => {
    const cols = columnsRef.current
    const colId = `ext:${configId}:${fieldName}`
    if (cols.some(c => c.id === colId)) {
      toggleVisible(colId)
      return
    }
    // 日内多盘表 (生效粒度 intraday, 如集合竞价) 的数值列: 添加即默认分时式迷你图
    // (与「分时」列同尺寸 150×80), 文字形态在列配置里按需切换; 日级表默认文字值
    const multiSnapshot = !!extTablesRef.current.find(
      t => t.id === configId
        && (t.granularity === 'intraday' || (t.granularity == null && t.time_field)),
    )
    const newCol: ColumnConfig = {
      id: colId,
      source: { type: 'ext', configId, fieldName, fieldLabel, fieldType },
      label: fieldLabel || fieldName,
      visible: true,
      align: multiSnapshot && isNumericFieldType(fieldType) ? 'center' : extColumnAlign,
      ...(multiSnapshot && isNumericFieldType(fieldType)
        ? { extDisplay: { displayMode: 'text' as const, snapshotRender: 'line' as const, chartWidth: 150, chartHeight: 80 } }
        : {}),
    }
    const actionIdx = cols.findIndex(c => c.id === 'builtin:action')
    if (actionIdx >= 0) {
      const next = [...cols]
      next.splice(actionIdx, 0, newCol)
      onChangeRef.current(next)
    } else {
      onChangeRef.current([...cols, newCol])
    }
  }, [extColumnAlign, toggleVisible])

  const hideColumn = useCallback((colId: string) => {
    const cols = columnsRef.current
    onChangeRef.current(cols.map(c => c.id === colId ? { ...c, visible: false } : c))
  }, [])

  const updateExtDisplay = useCallback((colId: string, patch: Partial<ExtColumnDisplayConfig>) => {
    const cols = columnsRef.current
    onChangeRef.current(cols.map(c => {
      if (c.id !== colId) return c
      return { ...c, extDisplay: { displayMode: 'tag', ...(c.extDisplay || {}), ...patch } }
    }))
  }, [])

  const resetExtDisplay = useCallback((colId: string) => {
    const cols = columnsRef.current
    onChangeRef.current(cols.map(c => {
      if (c.id !== colId) return c
      const { extDisplay, displayRule, ...rest } = c
      return rest
    }))
  }, [])

  const updateDisplayRule = useCallback((colId: string, patch: Partial<ColumnDisplayRule>) => {
    const cols = columnsRef.current
    onChangeRef.current(cols.map(c => {
      if (c.id !== colId) return c
      return { ...c, displayRule: { ...(c.displayRule || {}), ...patch } }
    }))
  }, [])

  const resetDisplayRule = useCallback((colId: string) => {
    const cols = columnsRef.current
    onChangeRef.current(cols.map(c => {
      if (c.id !== colId) return c
      const { displayRule, ...rest } = c
      return rest
    }))
  }, [])

  /** 可被合成列引用的列: 承载单一数值的内置列与全部扩展列 (不含固定列与合成列自身一类) */
  const referenceableCols = useMemo(
    () => columns.filter(c => !c.pinned && c.source.type !== 'computed' && supportsDisplayRule(c)),
    [columns],
  )
  const computedCols = useMemo(() => columns.filter(c => c.source.type === 'computed'), [columns])

  /** 新建合成列并直接展开它的配置面板 */
  const addComputedColumn = useCallback(() => {
    const cols = columnsRef.current
    const newCol = createComputedColumn(cols)
    const next = [...cols]
    const actionIdx = next.findIndex(c => c.id === 'builtin:action')
    if (actionIdx >= 0) next.splice(actionIdx, 0, newCol)
    else next.push(newCol)
    onChangeRef.current(next)
    setConfigOpenId(newCol.id)
  }, [])

  const updateComputedConfig = useCallback((colId: string, patch: Partial<ComputedColumnConfig>) => {
    const cols = columnsRef.current
    onChangeRef.current(cols.map(c => {
      if (c.id !== colId) return c
      return { ...c, computedConfig: { parts: [], template: '', ...(c.computedConfig || {}), ...patch } }
    }))
  }, [])

  /** 加一条引用: 别名默认取扩展字段名 / 内置 key; 撞名 (常见于两张表的同名字段) 时
   *  默认改用「表id.字段名」, 与后端 ext_columns 的写法一致, 看得出是哪张表; 模板还空着时顺手填上 {别名} */
  const addComputedPart = useCallback((colId: string, columnId: string) => {
    const target = columnsRef.current.find(c => c.id === columnId)
    if (!target || target.source.type === 'computed') return
    const base = target.source.type === 'ext' ? target.source.fieldName : target.source.key
    onChangeRef.current(columnsRef.current.map(c => {
      if (c.id !== colId || !c.computedConfig) return c
      const parts = c.computedConfig.parts
      if (parts.some(p => p.columnId === columnId)) return c
      let alias = base
      if (parts.some(p => p.alias.trim() === alias) && target.source.type === 'ext') {
        alias = `${target.source.configId}.${target.source.fieldName}`
      }
      for (let n = 2; parts.some(p => p.alias.trim() === alias); n += 1) alias = `${base}${n}`
      return {
        ...c,
        computedConfig: {
          parts: [...parts, { alias, columnId, source: target.source }],
          template: c.computedConfig.template.trim() ? c.computedConfig.template : `{${alias}}`,
        },
      }
    }))
  }, [])

  /** 改一条引用。改别名时模板里的 {旧别名} 一并换成 {新别名} —— 别名和占位符是一份绑定的两端,
   *  不能让改个名字就把绑定弄断 (清空再重打的过程也跟着走, 用允许空名的匹配)。 */
  const updateComputedPart = useCallback((colId: string, columnId: string, patch: Partial<ComputedColumnPart>) => {
    onChangeRef.current(columnsRef.current.map(c => {
      if (c.id !== colId || !c.computedConfig) return c
      const prev = c.computedConfig
      let template = prev.template
      if (patch.alias !== undefined) {
        const old = prev.parts.find(p => p.columnId === columnId)?.alias ?? ''
        template = template.replace(/\{([^{}]*)\}/g, (m, name: string) =>
          (name as string).trim() === old.trim() ? `{${patch.alias}}` : m)
      }
      return { ...c, computedConfig: { ...prev, template, parts: prev.parts.map(p => p.columnId === columnId ? { ...p, ...patch } : p) } }
    }))
  }, [])

  /** 永久删除列。「移出列表」只是隐藏; 合成列是用户自建的, 删除即移除定义 */
  const deleteColumn = useCallback((colId: string, label: string) => {
    if (!window.confirm(`删除合成列「${label}」？`)) return
    setConfigOpenId(cur => (cur === colId ? null : cur))
    onChangeRef.current(columnsRef.current.filter(c => c.id !== colId))
  }, [])

  const renameColumn = useCallback((colId: string, label: string) => {
    onChangeRef.current(columnsRef.current.map(c => (c.id === colId ? { ...c, label } : c)))
  }, [])

  /** 恢复默认: 优先回到用户保存的「默认方案」快照; 没保存过才回退内置默认。
   *  快照恢复规则见 restoreColumnsFromBaseline (纯函数, 已单测)。 */
  const resetAllColumns = useCallback(() => {
    const prev = columnsRef.current
    setConfigOpenId(null)

    const restored = restoreColumnsFromBaseline(prev, baselineStore?.get() ?? baselineStore?.profileDefaults)
    if (restored) {
      onChangeRef.current(restored)
      return
    }

    // 无快照: 内置列回到 groups 声明的默认显隐, 清空所有列级配置
    const defaultVisible = new Set<string>()
    for (const g of groups) for (const k of g.keys) {
      const id = keyToId.get(k)
      if (id) defaultVisible.add(id)
    }
    const next = prev.map(c => {
      const { candleConfig, intradayConfig, extDisplay, standalone, displayRule, ...rest } = c
      if (c.pinned) return c
      // 扩展列与合成列移出列表 (隐藏但保留定义, 左栏仍可重新勾选)
      if (c.source.type === 'ext' || c.source.type === 'computed') return { ...rest, visible: false }
      return { ...rest, visible: defaultVisible.has(c.id) }
    })
    onChangeRef.current(next)
  }, [groups, keyToId, baselineStore])

  /** 把当前列配置存为新的「默认方案」快照 */
  const saveAsBaseline = useCallback(() => {
    if (!baselineStore) return
    baselineStore.set(columnsRef.current.filter(c => !c.pinned))
    setBaselineSavedAt(Date.now())
  }, [baselineStore])

  const updateCandleConfig = useCallback((colId: string, patch: Partial<CandleColumnConfig>) => {
    const cols = columnsRef.current
    onChangeRef.current(cols.map(c => {
      if (c.id !== colId) return c
      return { ...c, candleConfig: { ...c.candleConfig, ...patch } }
    }))
  }, [])

  const resetCandleConfig = useCallback((colId: string) => {
    const cols = columnsRef.current
    onChangeRef.current(cols.map(c => {
      if (c.id !== colId) return c
      const { candleConfig, ...rest } = c
      return rest
    }))
  }, [])

  const updateIntradayConfig = useCallback((colId: string, patch: Partial<IntradayColumnConfig>) => {
    const cols = columnsRef.current
    onChangeRef.current(cols.map(c => {
      if (c.id !== colId) return c
      return { ...c, intradayConfig: { ...c.intradayConfig, ...patch } }
    }))
  }, [])

  // 联动配置写入: 只 map 分时一列 (link 的唯一宿主), 一次 onChange; 不改 visible
  const updateChartLink = useCallback((patch: Partial<ChartLinkConfig>) => {
    const cols = columnsRef.current
    onChangeRef.current(cols.map(c => {
      if (!(c.source.type === 'builtin' && c.source.key === 'intraday')) return c
      return { ...c, intradayConfig: { ...c.intradayConfig, link: { ...c.intradayConfig?.link, ...patch } } }
    }))
  }, [])

  const resetIntradayConfig = useCallback((colId: string) => {
    const cols = columnsRef.current
    onChangeRef.current(cols.map(c => {
      if (c.id !== colId) return c
      // 保留 link: 联动是配对级意图, 重置分时自身字段不应静默改变日k渲染。
      // 仅剩 {link} 时 intradayConfig 仍为真值, 「恢复默认」按钮继续显示且幂等
      // (与既有空对象保留行为一致); 彻底取消联动走共享块的高度联动开关。
      const link = c.intradayConfig?.link
      if (link) return { ...c, intradayConfig: { link } }
      const { intradayConfig, ...rest } = c
      return rest
    }))
  }, [])

  const toggleGroup = useCallback((groupId: string) => {
    setExpandedGroups(prev => {
      const next = new Set(prev)
      if (next.has(groupId)) next.delete(groupId)
      else next.add(groupId)
      return next
    })
  }, [])

  const toggleTableExpand = useCallback((tableId: string) => {
    setExpandedTables(prev => {
      const next = new Set(prev)
      if (next.has(tableId)) next.delete(tableId)
      else next.add(tableId)
      return next
    })
  }, [])

  const extTables = extSchema.data?.items ?? EMPTY_EXT_TABLES
  const extTableLabelMap = useMemo(() => new Map(extTables.map(t => [t.id, t.label])), [extTables])

  const query = searchQuery.trim().toLowerCase()
  const filteredGroups = useMemo(() => {
    if (!query) return groups
    return groups.filter(g =>
      g.label.includes(query) ||
      g.keys.some(k => {
        const id = keyToId.get(k)
        return id && (colById.get(id)?.label ?? '').toLowerCase().includes(query)
      })
    )
  }, [groups, query, keyToId, colById])

  useEffect(() => {
    if (!open) { setConfigOpenId(null); setSearchQuery('') }
  }, [open])

  useEffect(() => {
    if (query) setExpandedGroups(new Set(filteredGroups.map(g => g.id)))
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [query])

  const renderExtConfig = (col: ColumnConfig) => {
    const source = col.source
    const table = source.type === 'ext' ? extTablesRef.current.find(t => t.id === source.configId) : undefined
    const defaultGranularity = source.type === 'ext' ? extGranularityOf(extTables, source.configId) : null
    const displayGranularity = defaultGranularity ? col.extDisplay?.seriesGranularity ?? defaultGranularity : null
    return (
    <motion.div
      initial={{ height: 0, opacity: 0 }}
      animate={{ height: 'auto', opacity: 1 }}
      exit={{ height: 0, opacity: 0 }}
      transition={{ duration: 0.15 }}
      className="overflow-hidden"
    >
      <div className="pl-10 pr-3 py-2 space-y-2 border-l-2 border-accent/20 ml-[18px]">
        <label className="flex items-center gap-2 text-xs">
          <span className="text-secondary w-16 shrink-0">显示模式</span>
          <select
            value={col.extDisplay?.displayMode ?? 'tag'}
            onChange={e => updateExtDisplay(col.id, { displayMode: e.target.value as 'tag' | 'text' })}
            className="flex-1 h-7 rounded bg-elevated border border-border text-foreground text-xs px-2 focus:outline-none focus:border-accent/50"
          >
            <option value="tag">标签</option>
            <option value="text">纯文本</option>
          </select>
        </label>
        {(col.extDisplay?.displayMode ?? 'tag') === 'tag' && (
          <label className="flex items-center gap-2 text-xs">
            <span className="text-secondary w-16 shrink-0">分隔符</span>
            <input
              type="text"
              value={col.extDisplay?.separator ?? ''}
              onChange={e => updateExtDisplay(col.id, { separator: e.target.value })}
              placeholder="默认：、,，;；-"
              className="flex-1 h-7 rounded bg-elevated border border-border text-foreground text-xs px-2 placeholder:text-muted focus:outline-none focus:border-accent/50"
            />
          </label>
        )}
        <label className="flex items-center gap-2 text-xs">
          <span className="text-secondary w-16 shrink-0">最大列宽</span>
          <input
            type="text"
            value={col.extDisplay?.maxWidth ?? ''}
            onChange={e => updateExtDisplay(col.id, { maxWidth: e.target.value })}
            placeholder="如 200px"
            className="flex-1 h-7 rounded bg-elevated border border-border text-foreground text-xs px-2 placeholder:text-muted focus:outline-none focus:border-accent/50"
          />
        </label>
        {(col.extDisplay?.displayMode ?? 'tag') === 'tag' && (
          <label className="flex items-center gap-2 text-xs">
            <span className="text-secondary w-16 shrink-0">显示前N个</span>
            <input
              type="number" min={0}
              value={col.extDisplay?.maxTags ?? ''}
              onChange={e => {
                const v = e.target.value ? Number(e.target.value) : undefined
                updateExtDisplay(col.id, { maxTags: v, ...(v ? {} : { hiddenIndices: undefined }) })
              }}
              placeholder="0=全部"
              className="flex-1 h-7 rounded bg-elevated border border-border text-foreground text-xs px-2 placeholder:text-muted focus:outline-none focus:border-accent/50"
            />
          </label>
        )}
        {(col.extDisplay?.displayMode ?? 'tag') === 'tag' && (col.extDisplay?.maxTags ?? 0) > 0 && (
          <div className="flex items-center gap-2 text-xs">
            <span className="text-secondary w-16 shrink-0">显示位置</span>
            <div className="flex flex-wrap gap-1">
              {Array.from({ length: col.extDisplay!.maxTags! }, (_, i) => {
                const hidden = col.extDisplay?.hiddenIndices?.includes(i)
                return (
                  <button
                    key={i}
                    onClick={() => {
                      const cur = col.extDisplay?.hiddenIndices ?? []
                      const next = hidden ? cur.filter(x => x !== i) : [...cur, i]
                      updateExtDisplay(col.id, { hiddenIndices: next.length ? next : undefined })
                    }}
                    className={`w-6 h-6 rounded text-[10px] font-medium transition-colors ${
                      hidden ? 'bg-elevated text-muted line-through' : 'bg-accent/15 text-accent'
                    }`}
                  >
                    {i + 1}
                  </button>
                )
              })}
            </div>
          </div>
        )}
        {(col.extDisplay?.displayMode ?? 'tag') === 'tag' && (
          <label className="flex items-center gap-2 text-xs">
            <span className="text-secondary w-16 shrink-0">排列方向</span>
            <div className="flex rounded overflow-hidden border border-border">
              <button
                onClick={() => updateExtDisplay(col.id, { tagLayout: 'horizontal' })}
                className={`px-3 py-1 text-xs transition-colors ${
                  (col.extDisplay?.tagLayout ?? 'horizontal') === 'horizontal'
                    ? 'bg-accent/15 text-accent' : 'bg-elevated text-secondary hover:text-foreground'
                }`}
              >横向</button>
              <button
                onClick={() => updateExtDisplay(col.id, { tagLayout: 'vertical' })}
                className={`px-3 py-1 text-xs transition-colors border-l border-border ${
                  col.extDisplay?.tagLayout === 'vertical'
                    ? 'bg-accent/15 text-accent' : 'bg-elevated text-secondary hover:text-foreground'
                }`}
              >竖向</button>
            </div>
          </label>
        )}
        {defaultGranularity && (
          <div className="border-t border-border/40 pt-2 mt-1 space-y-1.5">
            <label className="flex items-center gap-2 text-xs">
              <span className="text-secondary w-16 shrink-0">显示周期</span>
              <select
                aria-label="显示周期"
                value={col.extDisplay?.seriesGranularity ?? 'auto'}
                onChange={e => updateExtDisplay(col.id, {
                  seriesGranularity: e.target.value === 'auto' ? undefined : e.target.value as 'daily' | 'intraday',
                })}
                className="flex-1 min-w-0 h-7 rounded bg-elevated border border-border text-foreground text-xs px-2 focus:outline-none focus:border-accent/50"
              >
                <option value="auto">跟随数据表（当前按{defaultGranularity === 'daily' ? '日' : '日内'}）</option>
                <option value="daily">按日（近 N 日，每天一值）</option>
                <option value="intraday" disabled={!table?.time_field}>按日内（当天全部盘次）</option>
              </select>
            </label>
            <p className="text-[10px] text-muted leading-relaxed">
              仅影响本列展示，原始多盘记录保留。{!table?.time_field && '按日内展示需先在扩展数据拉取设置中配置时间字段。'}
            </p>
          </div>
        )}
        {/* 同一份多盘记录可按日或按日内读取, 不修改整表配置。 */}
        {displayGranularity === 'intraday' && (
          <>
            <div className="border-t border-border/40 pt-2 mt-1 text-[10px] text-muted">日内多盘</div>
            <label className="flex items-center gap-2 text-xs">
              <span className="text-secondary w-16 shrink-0">展示形态</span>
              <select
                aria-label="展示形态"
                value={col.extDisplay?.snapshotRender ?? 'text'}
                onChange={e => updateExtDisplay(col.id, { snapshotRender: e.target.value as 'text' | 'bar' | 'line' })}
                className="flex-1 h-7 rounded bg-elevated border border-border text-foreground text-xs px-2 focus:outline-none focus:border-accent/50"
              >
                <option value="line">折线图 (分时式)</option>
                <option value="bar">柱状图 (逐盘幅度)</option>
                <option value="text">文字 (选定时刻值)</option>
              </select>
            </label>
            {(col.extDisplay?.snapshotRender ?? 'text') === 'text' ? (
              <label className="flex items-center gap-2 text-xs">
                <span className="text-secondary w-16 shrink-0">取盘时刻</span>
                <input
                  type="time"
                  value={(col.extDisplay?.snapshotAt ?? '').slice(0, 5)}
                  onChange={e => updateExtDisplay(col.id, { snapshotAt: e.target.value ? `${e.target.value}:00` : undefined })}
                  title="取该时刻或之前最近一盘的值; 留空=末盘定型值"
                  className="flex-1 h-7 rounded bg-elevated border border-border text-foreground text-xs px-2 focus:outline-none focus:border-accent/50"
                />
                <span className="text-[10px] text-muted shrink-0">留空=末盘</span>
              </label>
            ) : (
              <div className="flex flex-wrap items-center gap-2 text-xs">
                <label className="flex items-center gap-1">
                  <span className="text-secondary shrink-0">宽</span>
                  <RangeNumberInput
                    value={col.extDisplay?.chartWidth ?? 150}
                    min={60} max={300} step={10}
                    onCommit={v => updateExtDisplay(col.id, { chartWidth: v })}
                    className="w-16 h-7 rounded bg-elevated border border-border text-foreground text-xs px-2 text-center focus:outline-none focus:border-accent/50"
                  />
                </label>
                <label className="flex items-center gap-1">
                  <span className="text-secondary shrink-0">高</span>
                  <RangeNumberInput
                    value={col.extDisplay?.chartHeight ?? 80}
                    min={24} max={160} step={4}
                    onCommit={v => updateExtDisplay(col.id, { chartHeight: v })}
                    className="w-16 h-7 rounded bg-elevated border border-border text-foreground text-xs px-2 text-center focus:outline-none focus:border-accent/50"
                  />
                </label>
                <span className="text-[10px] text-muted">px · 当天全序列</span>
              </div>
            )}
          </>
        )}
        {displayGranularity === 'daily' && (
          <>
            <div className="border-t border-border/40 pt-2 mt-1 text-[10px] text-muted">日级序列</div>
            <label className="flex items-center gap-2 text-xs">
              <span className="text-secondary w-16 shrink-0">展示形态</span>
              <select
                aria-label="展示形态"
                value={col.extDisplay?.snapshotRender ?? 'text'}
                onChange={e => updateExtDisplay(col.id, { snapshotRender: e.target.value as 'text' | 'bar' | 'line' })}
                className="flex-1 h-7 rounded bg-elevated border border-border text-foreground text-xs px-2 focus:outline-none focus:border-accent/50"
              >
                <option value="bar">柱状图 (近N日每日值)</option>
                <option value="line">折线图 (近N日)</option>
                <option value="text">文字 (最新值)</option>
              </select>
            </label>
            {(col.extDisplay?.snapshotRender ?? 'text') !== 'text' && (
              <div className="flex flex-wrap items-center gap-2 text-xs">
                <label className="flex items-center gap-1">
                  <span className="text-secondary shrink-0">天数</span>
                  <RangeNumberInput
                    value={col.extDisplay?.chartDays ?? 10}
                    min={3} max={60} step={1}
                    onCommit={v => updateExtDisplay(col.id, { chartDays: v })}
                    className="w-16 h-7 rounded bg-elevated border border-border text-foreground text-xs px-2 text-center focus:outline-none focus:border-accent/50"
                  />
                </label>
                <label className="flex items-center gap-1">
                  <span className="text-secondary shrink-0">宽</span>
                  <RangeNumberInput
                    value={col.extDisplay?.chartWidth ?? 150}
                    min={60} max={300} step={10}
                    onCommit={v => updateExtDisplay(col.id, { chartWidth: v })}
                    className="w-16 h-7 rounded bg-elevated border border-border text-foreground text-xs px-2 text-center focus:outline-none focus:border-accent/50"
                  />
                </label>
                <label className="flex items-center gap-1">
                  <span className="text-secondary shrink-0">高</span>
                  <RangeNumberInput
                    value={col.extDisplay?.chartHeight ?? 80}
                    min={24} max={160} step={4}
                    onCommit={v => updateExtDisplay(col.id, { chartHeight: v })}
                    className="w-16 h-7 rounded bg-elevated border border-border text-foreground text-xs px-2 text-center focus:outline-none focus:border-accent/50"
                  />
                </label>
                <span className="text-[10px] text-muted">px · 近N日全序列</span>
              </div>
            )}
          </>
        )}
        {displayGranularity && col.extDisplay?.snapshotRender === 'bar' && !showStandaloneToggle && (
          <ExtBarColorFields config={col.extDisplay} onUpdate={patch => updateExtDisplay(col.id, patch)} />
        )}
        {/* 数字格式化配置: 千分位 + 单位换算 + 小数位(仅 number 类型字段) */}
        {col.source.type === 'ext' && isNumericFieldType(col.source.fieldType) && (
          <>
            <div className="border-t border-border/40 pt-2 mt-1 text-[10px] text-muted">数字格式</div>
            <label className="flex items-center gap-2 text-xs">
              <span className="text-secondary w-16 shrink-0">千分位</span>
              <button
                type="button"
                onClick={() => updateExtDisplay(col.id, { thousandSeparator: !col.extDisplay?.thousandSeparator })}
                className={`relative inline-flex h-4 w-7 items-center rounded-full transition-colors duration-200 cursor-pointer ${
                  col.extDisplay?.thousandSeparator ? 'bg-accent' : 'bg-elevated'
                }`}
                aria-pressed={!!col.extDisplay?.thousandSeparator}
              >
                <span className={`inline-block h-3 w-3 rounded-full bg-white shadow-sm transition-transform duration-200 ${
                  col.extDisplay?.thousandSeparator ? 'translate-x-[14px]' : 'translate-x-0.5'
                }`} />
              </button>
              <span className="text-[10px] text-muted">如 1,234,567</span>
            </label>
            <label className="flex items-center gap-2 text-xs">
              <span className="text-secondary w-16 shrink-0">单位换算</span>
              <select
                value={col.extDisplay?.unitConvert ?? 'none'}
                onChange={e => updateExtDisplay(col.id, { unitConvert: e.target.value as 'none' | 'wan' | 'yi' | 'auto' })}
                className="flex-1 h-7 rounded bg-elevated border border-border text-foreground text-xs px-2 focus:outline-none focus:border-accent/50"
              >
                <option value="none">不换算</option>
                <option value="wan">万 (÷1万)</option>
                <option value="yi">亿 (÷1亿)</option>
                <option value="auto">自动 (≥亿用亿, ≥万用万)</option>
              </select>
            </label>
            {(col.extDisplay?.unitConvert ?? 'none') !== 'none' && (
              <label className="flex items-center gap-2 text-xs">
                <span className="text-secondary w-16 shrink-0">小数位</span>
                <input
                  type="number" min={0} max={6} step={1}
                  value={col.extDisplay?.unitDecimals ?? 2}
                  onChange={e => updateExtDisplay(col.id, { unitDecimals: Math.max(0, Math.min(6, Number(e.target.value) || 0)) })}
                  className="w-16 h-7 rounded bg-elevated border border-border text-foreground text-xs px-2 text-center focus:outline-none focus:border-accent/50"
                />
                <span className="text-[10px] text-muted">换算后保留几位</span>
              </label>
            )}
          </>
        )}
        {/* 显示规则 (表达式/着色): 与内置数值列共用同一组字段; 生效时优先于上方的数字格式 */}
        {col.source.type === 'ext' && isNumericFieldType(col.source.fieldType) && (
          <>
            <div className="border-t border-border/40 pt-2 mt-1 text-[10px] text-muted">文字显示规则</div>
            <DisplayRuleFields col={col} onUpdate={patch => updateDisplayRule(col.id, patch)} />
          </>
        )}
        {(col.extDisplay || col.displayRule) && (
          <div className="flex justify-end pt-1">
            <button onClick={() => resetExtDisplay(col.id)} className="text-[10px] text-muted hover:text-foreground transition-colors">
              恢复默认
            </button>
          </div>
        )}
      </div>
    </motion.div>
    )
  }

  // 策略列配置（精简版：仅显示数量/位置/排列方向，复用 extDisplay 存储）
  const renderStrategiesConfig = (col: ColumnConfig) => (
    <motion.div
      initial={{ height: 0, opacity: 0 }}
      animate={{ height: 'auto', opacity: 1 }}
      exit={{ height: 0, opacity: 0 }}
      transition={{ duration: 0.15 }}
      className="overflow-hidden"
    >
      <div className="pl-10 pr-3 py-2 space-y-2 border-l-2 border-accent/20 ml-[18px]">
        <label className="flex items-center gap-2 text-xs">
          <span className="text-secondary w-16 shrink-0">显示前N个</span>
          <input
            type="number" min={0}
            value={col.extDisplay?.maxTags ?? ''}
            onChange={e => {
              const v = e.target.value ? Number(e.target.value) : undefined
              updateExtDisplay(col.id, { maxTags: v, ...(v ? {} : { hiddenIndices: undefined }) })
            }}
            placeholder="0=全部"
            className="flex-1 h-7 rounded bg-elevated border border-border text-foreground text-xs placeholder:text-muted focus:outline-none focus:border-accent/50"
          />
        </label>
        {(col.extDisplay?.maxTags ?? 0) > 0 && (
          <div className="flex items-center gap-2 text-xs">
            <span className="text-secondary w-16 shrink-0">显示位置</span>
            <div className="flex flex-wrap gap-1">
              {Array.from({ length: col.extDisplay!.maxTags! }, (_, i) => {
                const hidden = col.extDisplay?.hiddenIndices?.includes(i)
                return (
                  <button
                    key={i}
                    onClick={() => {
                      const cur = col.extDisplay?.hiddenIndices ?? []
                      const next = hidden ? cur.filter(x => x !== i) : [...cur, i]
                      updateExtDisplay(col.id, { hiddenIndices: next.length ? next : undefined })
                    }}
                    className={`w-6 h-6 rounded text-[10px] font-medium transition-colors ${
                      hidden ? 'bg-elevated text-muted line-through' : 'bg-accent/15 text-accent'
                    }`}
                  >
                    {i + 1}
                  </button>
                )
              })}
            </div>
          </div>
        )}
        <label className="flex items-center gap-2 text-xs">
          <span className="text-secondary w-16 shrink-0">排列方向</span>
          <div className="flex rounded overflow-hidden border border-border">
            <button
              onClick={() => updateExtDisplay(col.id, { tagLayout: 'horizontal' })}
              className={`px-3 py-1 text-xs transition-colors ${
                (col.extDisplay?.tagLayout ?? 'horizontal') === 'horizontal'
                  ? 'bg-accent/15 text-accent' : 'bg-elevated text-secondary hover:text-foreground'
              }`}
            >横向</button>
            <button
              onClick={() => updateExtDisplay(col.id, { tagLayout: 'vertical' })}
              className={`px-3 py-1 text-xs transition-colors border-l border-border ${
                col.extDisplay?.tagLayout === 'vertical'
                  ? 'bg-accent/15 text-accent' : 'bg-elevated text-secondary hover:text-foreground'
              }`}
            >竖向</button>
          </div>
        </label>
        {col.extDisplay && (
          <div className="flex justify-end pt-1">
            <button onClick={() => resetExtDisplay(col.id)} className="text-[10px] text-muted hover:text-foreground transition-colors">
              恢复默认
            </button>
          </div>
        )}
      </div>
    </motion.div>
  )

  // 内置数值列配置（目前只有显示规则：表达式 / 着色）
  const renderRuleConfig = (col: ColumnConfig) => (
    <motion.div
      initial={{ height: 0, opacity: 0 }}
      animate={{ height: 'auto', opacity: 1 }}
      exit={{ height: 0, opacity: 0 }}
      transition={{ duration: 0.15 }}
      className="overflow-hidden"
    >
      <div className="pl-10 pr-3 py-2 space-y-2 border-l-2 border-accent/20 ml-[18px]">
        <div className="text-[10px] text-muted">显示规则</div>
        <DisplayRuleFields col={col} onUpdate={patch => updateDisplayRule(col.id, patch)} />
        {col.displayRule && (
          <div className="flex justify-end pt-1">
            <button onClick={() => resetDisplayRule(col.id)} className="text-[10px] text-muted hover:text-foreground transition-colors">
              恢复默认
            </button>
          </div>
        )}
      </div>
    </motion.div>
  )

  // 合成列配置: 列名 + 引用列 (别名) + 模板, 附示例数据的效果预览
  const renderComputedConfig = (col: ColumnConfig) => {
    const cfg = col.computedConfig
    if (!cfg) return null
    /** 引用目标的完整名字: 「表 · 字段名（字段标签）」。两张表的同名字段 (如两张人气表都有 rank)
     *  靠表名和字段名区分 —— 标签可能一样, 只看标签分不出来。 */
    const refLabel = (c: ColumnConfig): string => {
      if (c.source.type !== 'ext') return `${c.label} (${c.source.key})`
      const table = extTableLabelMap.get(c.source.configId) || c.source.configId
      return c.label && c.label !== c.source.fieldName
        ? `${table} · ${c.source.fieldName}（${c.label}）`
        : `${table} · ${c.source.fieldName}`
    }
    const unusedRefs = referenceableCols.filter(c => !cfg.parts.some(p => p.columnId === c.id))
    const unmapped = unmappedTemplateAliases(cfg)
    const trimmedAliases = cfg.parts.map(p => p.alias.trim())
    const dupAliases = trimmedAliases.filter((a, i) => a && trimmedAliases.indexOf(a) !== i)
    return (
      <motion.div
        initial={{ height: 0, opacity: 0 }}
        animate={{ height: 'auto', opacity: 1 }}
        exit={{ height: 0, opacity: 0 }}
        transition={{ duration: 0.15 }}
        className="overflow-hidden"
      >
        <div className="pl-10 pr-3 py-2 space-y-2 border-l-2 border-accent/20 ml-[18px]">
          <label className="flex items-center gap-2 text-xs">
            <span className="text-secondary w-16 shrink-0">列名</span>
            <input
              type="text"
              aria-label="合成列列名"
              value={col.label}
              onChange={e => renameColumn(col.id, e.target.value)}
              className={RULE_INPUT_CLS}
            />
          </label>
          <div className="border-t border-border/40 pt-2 mt-1 text-[10px] text-muted">引用列：模板占位符 {'{别名}'} ← 取自哪一列</div>
          {cfg.parts.map(p => {
            const refCol = columns.find(c => c.id === p.columnId)
            return (
              <div key={p.columnId} className="flex items-center gap-1.5 text-xs">
                <input
                  type="text"
                  aria-label="引用别名"
                  value={p.alias}
                  onChange={e => updateComputedPart(col.id, p.columnId, { alias: e.target.value })}
                  className="w-24 h-7 shrink-0 rounded bg-elevated border border-border text-foreground text-xs px-2 focus:outline-none focus:border-accent/50"
                />
                <span className="text-muted shrink-0" title="占位符的值取自右侧这一列">←</span>
                <span className="flex-1 min-w-0 truncate text-secondary" title={refCol ? refLabel(refCol) : p.columnId}>
                  {refCol ? refLabel(refCol) : p.columnId}
                </span>
                <button
                  type="button"
                  onClick={() => updateComputedConfig(col.id, { parts: cfg.parts.filter(x => x.columnId !== p.columnId) })}
                  className="shrink-0 p-1 rounded text-muted hover:text-danger hover:bg-elevated transition-colors"
                  title="移除引用"
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              </div>
            )
          })}
          <label className="flex items-center gap-2 text-xs">
            <span className="text-secondary w-16 shrink-0">添加引用</span>
            <select
              aria-label="添加引用列"
              value=""
              disabled={unusedRefs.length === 0}
              onChange={e => { if (e.target.value) addComputedPart(col.id, e.target.value) }}
              className={RULE_INPUT_CLS}
            >
              <option value="">{unusedRefs.length === 0 ? '没有可引用的列' : '选择一列…'}</option>
              {unusedRefs.map(c => <option key={c.id} value={c.id}>{refLabel(c)}</option>)}
            </select>
          </label>
          <label className="flex items-center gap-2 text-xs">
            <span className="text-secondary w-16 shrink-0">模板</span>
            <input
              type="text"
              aria-label="合成列模板"
              value={cfg.template}
              onChange={e => updateComputedConfig(col.id, { template: e.target.value })}
              placeholder="如 {rank}({rank_change})"
              className={RULE_INPUT_CLS}
            />
          </label>
          {unmapped.length > 0 && (
            <p className="text-[10px] text-warning pl-[72px]">
              模板里的 {unmapped.map(n => `{${n}}`).join('、')} 没有对应的引用列，会按文字原样显示
            </p>
          )}
          {dupAliases.length > 0 && (
            <p className="text-[10px] text-warning pl-[72px]">别名重复：{dupAliases.join('、')}，模板里只会取第一个</p>
          )}
          <p className="text-[10px] text-muted leading-relaxed">
            {'{别名}'} 处显示该引用列的值，其余文字原样显示；引用列沿用它自己的显示规则（表达式/着色），到被引用列的配置里改。点击表头按第一个引用列排序。
          </p>
          <ComputedPreview col={col} columns={columns} />
          <div className="flex justify-end pt-1">
            <button onClick={() => deleteColumn(col.id, col.label)} className="text-[10px] text-muted hover:text-danger transition-colors">
              删除合成列
            </button>
          </div>
        </div>
      </motion.div>
    )
  }

  // 日k / 分时 高度联动共享块: 在两个面板各渲染一次, 状态同读 resolveChartLink(columns)、
  // 同写分时一列的 intradayConfig.link —— 单一副本, 两面板不可能显示不一致。
  // host 决定开启联动时的种子高度取哪个面板列的当前高度 (不静默改另一列)。
  // 只管高度: 量带各列自管 (开关在哪个面板就管哪个图), 不做跨列共享开关。
  const renderLinkControls = (host: 'candle' | 'intraday') => {
    const link = resolveChartLink(columns)
    const candleCol = columns.find(c => c.source.type === 'builtin' && c.source.key === 'candle')
    const intradayCol = columns.find(c => c.source.type === 'builtin' && c.source.key === 'intraday')
    const candleRes = resolveCandleConfig(candleCol?.candleConfig, link)
    const intradayRes = resolveIntradayConfig(intradayCol?.intradayConfig, link)
    const linkOn = link?.linkHeight === true
    const seedHeight = host === 'candle' ? candleRes.enabledHeight : intradayRes.height
    // 统一高度显示值: link.height 为有限数时钳制显示; 脏值回退种子 (提交后恢复统一)
    const unifiedHeight = typeof link?.height === 'number' && Number.isFinite(link.height)
      ? Math.min(LINK_HEIGHT_BOUNDS.max, Math.max(LINK_HEIGHT_BOUNDS.min, link.height))
      : seedHeight

    const toggleCls = (on: boolean) => `relative inline-flex h-4 w-7 items-center rounded-full transition-colors duration-200 cursor-pointer ${
      on ? 'bg-accent' : 'bg-elevated'
    }`
    const knobCls = (on: boolean) => `inline-block h-3 w-3 rounded-full bg-white shadow-sm transition-transform duration-200 ${
      on ? 'translate-x-[14px]' : 'translate-x-0.5'
    }`

    return (
      <>
        <div className="border-t border-border/40 pt-2 mt-1 text-[10px] text-muted">
          {host === 'candle' ? '与分时联动' : '与日k联动'}
        </div>
        <div className="flex items-center justify-between">
          <div className="text-[10px] text-muted">统一高度</div>
          <button
            type="button"
            onClick={() => updateChartLink(linkOn ? { linkHeight: false } : { linkHeight: true, height: seedHeight })}
            className={toggleCls(linkOn)}
            aria-pressed={linkOn}
            aria-label="统一日k与分时的展开高度"
          >
            <span className={knobCls(linkOn)} />
          </button>
        </div>
        {linkOn ? (
          <>
            <label className="flex items-center gap-2 text-xs">
              <span className="text-secondary w-16 shrink-0">统一高度</span>
              <RangeNumberInput
                value={unifiedHeight}
                min={LINK_HEIGHT_BOUNDS.min} max={LINK_HEIGHT_BOUNDS.max}
                onCommit={v => updateChartLink({ height: v })}
                className="flex-1 h-7 rounded bg-elevated border border-border text-foreground text-xs px-2 focus:outline-none focus:border-accent/50 tabular-nums"
              />
            </label>
            <div className="text-[10px] text-muted leading-relaxed">
              两列共用展开高度；宽度与收起高度仍在各自列设置。
            </div>
          </>
        ) : (
          <div className="text-[10px] text-muted leading-relaxed">
            当前 日k {candleRes.enabledHeight} · 分时 {intradayRes.height}，开启后统一。
          </div>
        )}
        {host === 'candle' && !intradayCol?.visible && (
          <div className="text-[10px] text-muted leading-relaxed">分时列当前未显示，联动配置仍会保存。</div>
        )}
        {host === 'intraday' && !candleCol?.visible && (
          <div className="text-[10px] text-muted leading-relaxed">日k列当前未显示，联动配置仍会保存。</div>
        )}
      </>
    )
  }

  const renderCandleConfig = (col: ColumnConfig) => {
    // resolved 值必须传入 link: 「开启高度」显示 / 预览高度 / 联动 off 态提示都
    // 需要 link 生效后的值 (漏传会显示旧高度而非联动高度)
    const link = resolveChartLink(columns)
    const linkOn = link?.linkHeight === true
    const cfg = resolveCandleConfig(col.candleConfig, link)
    // 数值输入: onChange 存原始值(不钳制, 允许自由输入), onBlur 钳制边界
    const numInput = (
      field: 'enabledWidth' | 'enabledHeight' | 'disabledWidth' | 'disabledHeight' | 'days',
      label: string,
    ) => {
      // 高度联动开启时「开启高度」只读 (由联动统一设置, 旧值未删, 关闭即还原)
      const locked = field === 'enabledHeight' && linkOn
      return (
        <label key={field} className="flex items-center gap-2 text-xs">
          <span className="text-secondary w-16 shrink-0">{label}</span>
          <input
            type="number"
            value={locked ? cfg.enabledHeight : col.candleConfig?.[field] ?? cfg[field]}
            readOnly={locked}
            title={locked ? '由联动统一设置' : undefined}
            onChange={e => {
              if (locked) return // 只读态不提交: 显示值是联动高度, 写入会覆盖旧 enabledHeight
              const raw = e.target.value
              // 空字符串 → 存 undefined (回退到默认值显示); 否则存原始数字 (不钳制)
              updateCandleConfig(col.id, { [field]: raw === '' ? undefined : Number(raw) } as Partial<CandleColumnConfig>)
            }}
            onBlur={e => {
              if (locked) return // 只读 input 失焦仍触发 blur: 不跳过会把联动高度写进旧字段, 关闭联动后无法无损还原
              const raw = e.target.value
              // 失焦时钳制: 过大取上限、过小取最小值
              const merged = resolveCandleConfig({ ...col.candleConfig, [field]: raw === '' ? undefined : Number(raw) }, link)
              updateCandleConfig(col.id, { [field]: merged[field] } as Partial<CandleColumnConfig>)
            }}
            className={`flex-1 h-7 rounded bg-elevated border border-border text-foreground text-xs px-2 focus:outline-none focus:border-accent/50 tabular-nums${locked ? ' opacity-60' : ''}`}
          />
        </label>
      )
    }
    return (
      <motion.div
        initial={{ height: 0, opacity: 0 }}
        animate={{ height: 'auto', opacity: 1 }}
        exit={{ height: 0, opacity: 0 }}
        transition={{ duration: 0.15 }}
        className="overflow-hidden"
      >
        <div className="pl-10 pr-3 py-2 space-y-2 border-l-2 border-accent/20 ml-[18px]">
          {numInput('days', '日k天数')}
          {numInput('enabledWidth', '开启宽度')}
          {numInput('enabledHeight', '开启高度')}
          {numInput('disabledWidth', '收起宽度')}
          {numInput('disabledHeight', '收起高度')}
          <div className="text-[10px] text-muted leading-relaxed pt-0.5">
            宽度 40–300 / 高度 32–200 / 天数 1–60，越界自动钳制到边界
          </div>
          {renderLinkControls('candle')}
          <label className="flex items-center gap-2 border-t border-border/40 pt-2 text-xs">
            <span className="text-secondary w-16 shrink-0">日 K 配色</span>
            <select
              aria-label="日 K 配色"
              value={cfg.eventColors ? 'events' : 'direction'}
              onChange={e => updateCandleConfig(col.id, { eventColors: e.target.value === 'events' })}
              className="min-w-0 flex-1 h-7 rounded bg-elevated border border-border text-foreground px-2 focus-visible:outline-accent"
            >
              <option value="direction">常规涨跌</option>
              <option value="events">异动着色（同个股详情）</option>
            </select>
          </label>
          {cfg.eventColors && (
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-secondary">
              {(['limit_up', 'limit_down', 'broken_limit_up', 'limit_down_recovery'] as const).map(event => {
                const colors = EVENT_COLORS[event]
                return (
                  <span key={event} className="inline-flex items-center gap-1">
                    <span aria-hidden="true" className="inline-flex h-2.5 w-2.5 overflow-hidden rounded-sm">
                      <span className="flex-1" style={{ backgroundColor: colors.body[theme] }} />
                      {'bullBody' in colors && <span className="flex-1" style={{ backgroundColor: colors.bullBody[theme] }} />}
                    </span>
                    {EVENT_LABELS[event]}
                  </span>
                )
              })}
            </div>
          )}
          {/* 成交量副图: 本列自管 (与分时各自独立) */}
          <div className="border-t border-border/40 pt-2 mt-1 flex items-center justify-between">
            <div className="text-[10px] text-muted">成交量副图</div>
            <button
              type="button"
              onClick={() => updateCandleConfig(col.id, { volume: !cfg.volume })}
              className={`relative inline-flex h-4 w-7 items-center rounded-full transition-colors duration-200 cursor-pointer ${cfg.volume ? 'bg-accent' : 'bg-elevated'}`}
              aria-pressed={cfg.volume}
              aria-label="显示成交量副图"
            >
              <span className={`inline-block h-3 w-3 rounded-full bg-white shadow-sm transition-transform duration-200 ${cfg.volume ? 'translate-x-[14px]' : 'translate-x-0.5'}`} />
            </button>
          </div>
          <div className="text-[10px] text-muted leading-relaxed">
            开启后在价格区下方显示成交量柱；分时副图在分时列单独设置。
          </div>
          {/* 效果预览: 固定样例 K, 宽高与量带即时反映 (阈值与列表同源: 带宽 ≥3px 即画) */}
          <div className="border-t border-border/40 pt-2 mt-1">
            <div className="text-[10px] text-muted mb-1.5">效果预览（示例日K，配置改动即时反映）</div>
            <div className="rounded bg-base border border-border/60 flex items-center justify-center overflow-hidden">
              <MiniCandlestick
                rows={PREVIEW_KLINES}
                width={Math.min(cfg.enabledWidth, 260)}
                height={cfg.enabledHeight}
                volume={cfg.volume}
                eventTheme={cfg.eventColors ? theme : undefined}
              />
            </div>
          </div>
          {col.candleConfig && (
            <div className="flex justify-end pt-1">
              <button onClick={() => resetCandleConfig(col.id)} className="text-[10px] text-muted hover:text-foreground transition-colors">
                恢复默认
              </button>
            </div>
          )}
        </div>
      </motion.div>
    )
  }

  const renderIntradayConfig = (col: ColumnConfig) => {
    // 传 link 让高度/量带显示联动生效值 (link 宿主就是本列, 同一副本)
    const link = resolveChartLink(columns)
    const linkOn = link?.linkHeight === true
    const cfg = resolveIntradayConfig(col.intradayConfig, link)
    const numInput = (
      field: 'width' | 'height',
      label: string,
    ) => {
      // 高度联动开启时「高度」只读 (由联动统一设置, 旧值未删, 关闭即还原)
      const locked = field === 'height' && linkOn
      return (
        <label key={field} className="flex items-center gap-2 text-xs">
          <span className="text-secondary w-16 shrink-0">{label}</span>
          <input
            type="number"
            value={locked ? cfg.height : col.intradayConfig?.[field] ?? cfg[field]}
            readOnly={locked}
            title={locked ? '由联动统一设置' : undefined}
            onChange={e => {
              if (locked) return // 只读态不提交: 显示值是联动高度, 写入会覆盖旧 height
              const raw = e.target.value
              updateIntradayConfig(col.id, { [field]: raw === '' ? undefined : Number(raw) } as Partial<IntradayColumnConfig>)
            }}
            onBlur={e => {
              if (locked) return // 只读 input 失焦仍触发 blur: 不跳过会把联动高度写进旧字段, 关闭联动后无法无损还原
              const raw = e.target.value
              const merged = resolveIntradayConfig({ ...col.intradayConfig, [field]: raw === '' ? undefined : Number(raw) }, link)
              updateIntradayConfig(col.id, { [field]: merged[field] } as Partial<IntradayColumnConfig>)
            }}
            className={`flex-1 h-7 rounded bg-elevated border border-border text-foreground text-xs px-2 focus:outline-none focus:border-accent/50 tabular-nums${locked ? ' opacity-60' : ''}`}
          />
        </label>
      )
    }

    // 竞价叠加: 仅「时序 + 配置了时间列」的表可选 (竞价是日内多盘序列,
    // 每日截面表没有时间轴, 无法画轨迹)。
    const auction = col.intradayConfig?.auction
    const updateAuction = (patch: Partial<NonNullable<IntradayColumnConfig['auction']>>) =>
      updateIntradayConfig(col.id, { auction: { ...auction, ...patch } })
    // R2 强制联动: 竞价已配量字段 → 量带本身恒显示 (渲染侧竞价量柱本就不受
    // volume 开关控制)。开关只控制分钟量柱, 保持可用; forced 用于开关提示与预览
    const forced = hasAuctionVolumeField(auction)
    const multiTables = extTables.filter(t => (t as { time_field?: string | null }).time_field != null)
    const auctionTable = multiTables.find(t => t.id === auction?.configId)
    // schema-all 的列类型键是 dtype (api.ts 的 type 标注为历史遗留), 两者都认
    const numericFields = (auctionTable?.columns ?? []).filter(c =>
      isNumericFieldType((c as { dtype?: string; type?: string }).dtype ?? (c as { type?: string }).type))
    const fieldSelect = (
      label: string,
      key: 'priceField' | 'matchField' | 'unmatchedField',
      hint?: string,
    ) => (
      <label className="flex items-center gap-2 text-xs">
        <span className="text-secondary w-16 shrink-0">{label}</span>
        <select
          value={auction?.[key] ?? ''}
          onChange={e => updateAuction({ [key]: e.target.value || undefined })}
          className="flex-1 h-7 rounded bg-elevated border border-border text-foreground text-xs px-2 focus:outline-none focus:border-accent/50"
        >
          <option value="">{hint ?? '不显示'}</option>
          {numericFields.map(f => (
            <option key={f.name} value={f.name}>{f.label || f.name}</option>
          ))}
        </select>
      </label>
    )

    // 预览竞价序列: 按当前字段选择裁剪样例数据 (未启用/未配表/未配价格 → null,
    // 预览无窄栏; 只配价格 → 窄栏价格线无量带)
    const previewAuction = isAuctionActive(auction)
      ? {
          price: PREVIEW_AUCTION.price,
          ...(auction?.matchField ? { match: PREVIEW_AUCTION.match } : {}),
          ...(auction?.unmatchedField ? { unmatched: PREVIEW_AUCTION.unmatched } : {}),
        }
      : null

    // 一键添加竞价数据列 (已配字段的 chip): 复用 addExtColumn — 去重(已存在则切换
    // 显示)、插入位置、时序表默认迷你图都现成。叠加窄栏看形态, 数据列扫全场/排序。
    const fieldMeta = new Map((auctionTable?.columns ?? []).map(c => [c.name, c]))
    const auctionDataCols = ([
      ['priceField', '价格'],
      ['matchField', '匹配量'],
      ['unmatchedField', '未匹配量'],
    ] as const).flatMap(([key, name]) => {
      const field = auction?.[key]
      if (!field || !auction?.configId) return []
      const meta = fieldMeta.get(field) as { label?: string; dtype?: string; type?: string } | undefined
      const colId = `ext:${auction.configId}:${field}`
      return [{
        key, name, field, colId,
        label: meta?.label || field,
        type: meta?.dtype ?? meta?.type,
        added: columns.some(c => c.id === colId && c.visible),
      }]
    })

    return (
      <motion.div
        initial={{ height: 0, opacity: 0 }}
        animate={{ height: 'auto', opacity: 1 }}
        exit={{ height: 0, opacity: 0 }}
        transition={{ duration: 0.15 }}
        className="overflow-hidden"
      >
        <div className="pl-10 pr-3 py-2 space-y-2 border-l-2 border-accent/20 ml-[18px]">
          {numInput('width', '宽度')}
          {numInput('height', '高度')}
          <div className="text-[10px] text-muted leading-relaxed pt-0.5">
            宽度 60–300 / 高度 32–200，越界自动钳制到边界
          </div>
          {renderLinkControls('intraday')}

          {/* 成交量副图: 本列自管 (与日k各自独立)。R2: 竞价配了量字段时量带本身
              恒显示 — 开关只控制分钟量柱, 不禁用 */}
          <div className="border-t border-border/40 pt-2 mt-1 flex items-center justify-between">
            <div className="text-[10px] text-muted">成交量副图</div>
            <button
              type="button"
              onClick={() => updateIntradayConfig(col.id, { volume: !cfg.volume })}
              className={`relative inline-flex h-4 w-7 items-center rounded-full transition-colors duration-200 cursor-pointer ${cfg.volume ? 'bg-accent' : 'bg-elevated'}`}
              aria-pressed={cfg.volume}
              aria-label="显示成交量副图"
            >
              <span className={`inline-block h-3 w-3 rounded-full bg-white shadow-sm transition-transform duration-200 ${cfg.volume ? 'translate-x-[14px]' : 'translate-x-0.5'}`} />
            </button>
          </div>
          <div className="text-[10px] text-muted leading-relaxed">
            开启后在价格区下方显示分钟成交量柱；日k量带在日k列单独设置。
            {forced && ' 已配竞价量字段时量带始终显示（竞价量柱不受此开关影响）。'}
          </div>

          <div className="border-t border-border/40 pt-2 mt-1 flex items-center justify-between">
            <div className="text-[10px] text-muted">集合竞价叠加</div>
            <button
              type="button"
              onClick={() => updateAuction({ enabled: !auction?.enabled })}
              className={`relative inline-flex h-4 w-7 items-center rounded-full transition-colors duration-200 cursor-pointer ${
                auction?.enabled ? 'bg-accent' : 'bg-elevated'
              }`}
              aria-pressed={!!auction?.enabled}
              aria-label="显示集合竞价窄栏"
            >
              <span className={`inline-block h-3 w-3 rounded-full bg-white shadow-sm transition-transform duration-200 ${
                auction?.enabled ? 'translate-x-[14px]' : 'translate-x-0.5'
              }`} />
            </button>
          </div>
          {auction?.enabled && (
            <>
              <label className="flex items-center gap-2 text-xs">
                <span className="text-secondary w-16 shrink-0">扩展表</span>
                <select
                  value={auction?.configId ?? ''}
                  onChange={e => {
                    const next = e.target.value || undefined
                    // 仅切换表时才清空字段; 选回同一张表不动已有配置
                    if (next === auction?.configId) return
                    updateAuction({ configId: next, priceField: undefined, matchField: undefined, unmatchedField: undefined })
                  }}
                  className="flex-1 h-7 rounded bg-elevated border border-border text-foreground text-xs px-2 focus:outline-none focus:border-accent/50"
                >
                  <option value="">选择时序扩展表</option>
                  {multiTables.map(t => (
                    <option key={t.id} value={t.id}>{t.label}</option>
                  ))}
                </select>
              </label>
              {multiTables.length === 0 && (
                <div className="text-[10px] text-amber-500 leading-relaxed">
                  暂无可用的日内多盘扩展表 — 需先在「数据 → 扩展数据」创建时序表并配置时间列（如集合竞价）。
                </div>
              )}
              {auction?.configId && (
                <>
                  {fieldSelect('价格字段', 'priceField', '选择价格字段')}
                  {fieldSelect('匹配量', 'matchField')}
                  {fieldSelect('未匹配量', 'unmatchedField')}
                  {/* 栏宽三档 (R3): 只改窄栏占宽, 分桶数随宽度自适应 */}
                  <div className="flex items-center gap-2 text-xs">
                    <span className="text-secondary w-16 shrink-0">栏宽</span>
                    <div className="flex rounded overflow-hidden border border-border">
                      {([['narrow', '窄'], ['standard', '标准'], ['wide', '宽']] as [AuctionBarWidth, string][]).map(([v, text], i) => (
                        <button
                          key={v}
                          onClick={() => updateAuction({ width: v })}
                          className={`px-3 py-1 text-xs transition-colors ${i > 0 ? 'border-l border-border' : ''} ${
                            cfg.auctionWidth === v
                              ? 'bg-accent/15 text-accent' : 'bg-elevated text-secondary hover:text-foreground'
                          }`}
                        >{text}</button>
                      ))}
                    </div>
                  </div>
                  <div className="text-[10px] text-muted leading-relaxed">
                    竞价栏约占总宽 {Math.round(AUCTION_WIDTH_RATIOS[cfg.auctionWidth] * 100)}%，价格与分时共用同一纵轴；配置量字段后竞价量柱画在底部量带。
                  </div>
                  {/* 竞价数据列: 一键把已配字段加为独立可排序列 (chip 态=列已显示,
                      再点隐藏; 复用 addExtColumn 的去重与插入逻辑) */}
                  {auctionDataCols.length > 0 && (
                    <div className="border-t border-border/40 pt-2 mt-1">
                      <div className="text-[10px] text-muted mb-1.5">竞价数据列（可排序，取末盘值）</div>
                      <div className="flex flex-wrap gap-1.5">
                        {auctionDataCols.map(c => (
                          <button
                            key={c.key}
                            type="button"
                            onClick={() => addExtColumn(auction!.configId!, c.field, c.label, c.type)}
                            className={`px-2 py-1 rounded border text-[10px] transition-colors cursor-pointer ${
                              c.added
                                ? 'bg-accent/15 border-accent/40 text-accent'
                                : 'bg-elevated border-border text-secondary hover:text-foreground'
                            }`}
                            aria-pressed={c.added}
                          >
                            {c.added ? `✓ ${c.name}列` : `＋ ${c.name}列`}
                          </button>
                        ))}
                      </div>
                      <div className="text-[10px] text-muted leading-relaxed mt-1">
                        窄栏叠加看竞价形态与价格对比；数据列可排序、可拖到任意位置，适合盘前扫全市场。再次点击显示/隐藏该列。
                      </div>
                    </div>
                  )}
                </>
              )}
            </>
          )}

          {/* 效果预览 (R4): 固定样例数据渲染真组件, 配置改动即时反映 (所见即所得) */}
          <div className="border-t border-border/40 pt-2 mt-1">
            <div className="text-[10px] text-muted mb-1.5">效果预览（示例数据，配置改动即时反映）</div>
            <div className="rounded bg-base border border-border/60 flex items-center justify-center overflow-hidden">
              <MiniIntraday
                rows={PREVIEW_ROWS}
                prevClose={10}
                width={Math.min(cfg.width, 260)}
                height={cfg.height}
                volume={cfg.volume || forced}
                auctionWidth={cfg.auctionWidth}
                auction={previewAuction}
              />
            </div>
          </div>

          {col.intradayConfig && (
            <div className="flex justify-end pt-1">
              <button onClick={() => resetIntradayConfig(col.id)} className="text-[10px] text-muted hover:text-foreground transition-colors">
                恢复默认
              </button>
            </div>
          )}
        </div>
      </motion.div>
    )
  }

  const renderCheckbox = (checked: boolean) => (
    <span className={`shrink-0 w-4 h-4 rounded flex items-center justify-center transition-colors ${
      checked ? 'bg-accent text-white' : 'border border-border text-transparent group-hover:border-muted'
    }`}>
      <svg viewBox="0 0 16 16" className="w-2.5 h-2.5" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round">
        <path d="M3 8.5L6.5 12L13 4" />
      </svg>
    </span>
  )

  const renderBuiltinRow = (col: ColumnConfig) => (
    <div
      key={col.id}
      className="flex items-center gap-2 w-full px-2 py-1.5 rounded hover:bg-elevated/50 text-left group transition-colors"
    >
      <button onClick={() => toggleVisible(col.id)} className="flex items-center gap-2 flex-1 min-w-0">
        {renderCheckbox(col.visible)}
        <span className={`flex-1 text-xs truncate ${col.visible ? 'text-foreground' : 'text-muted'}`}>{col.label}</span>
      </button>
      {showStandaloneToggle && col.visible && (
        <button
          onClick={() => toggleStandalone(col.id)}
          className={`flex items-center gap-0.5 px-1.5 py-0.5 rounded text-[10px] transition-colors shrink-0 ${
            col.standalone
              ? 'text-accent bg-accent/10'
              : 'text-muted hover:text-secondary'
          }`}
          title={col.standalone ? '取消单独显示' : '单独一行显示'}
        >
          {col.standalone ? '单独' : '单行'}
        </button>
      )}
    </div>
  )

  const renderExtFieldRow = (configId: string, field: { name: string; label: string; type: string }) => {
    const colId = `ext:${configId}:${field.name}`
    const existing = columns.find(c => c.id === colId)
    const checked = !!existing?.visible
    return (
      <button
        key={field.name}
        onClick={() => addExtColumn(configId, field.name, field.label, field.type)}
        className="flex items-center gap-2 w-full px-2 py-1.5 rounded hover:bg-elevated/50 text-left group transition-colors"
      >
        {renderCheckbox(checked)}
        <span className={`flex-1 text-xs truncate ${checked ? 'text-foreground' : 'text-muted'}`}>{field.label || field.name}</span>
        <span className="text-[10px] text-muted shrink-0">{field.type}</span>
      </button>
    )
  }

  return (
    <AnimatePresence>
      {open && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
          <motion.div
            initial={{ opacity: 0 }} animate={{ opacity: 1 }} exit={{ opacity: 0 }}
            transition={{ duration: 0.15 }}
            className={`absolute inset-0 bg-black/50 ${disableBackdropBlur ? '' : 'backdrop-blur-sm'}`}
            {...backdrop}
          />
          <motion.div
            initial={{ scale: 0.97, opacity: 0 }} animate={{ scale: 1, opacity: 1 }} exit={{ scale: 0.97, opacity: 0 }}
            transition={{ duration: 0.18, ease: [0.16, 1, 0.3, 1] }}
            role="dialog"
            aria-label={title}
            aria-modal="true"
            aria-busy={submitting || undefined}
            className={`relative w-[900px] max-w-[94vw] bg-base border border-border rounded-card shadow-2xl flex flex-col overflow-hidden
              ${toolbar ? 'h-[min(780px,92dvh)]' : 'max-h-[min(720px,82vh)]'}`}
          >
            {/* 头部: 标题 + 全局搜索 + 已选计数 + 关闭 */}
            <div className="flex flex-wrap sm:flex-nowrap items-center gap-3 px-4 py-2.5 border-b border-border shrink-0">
              <h3 className="text-sm font-medium text-foreground shrink-0">{title}</h3>
              <div className="relative order-last sm:order-none basis-full sm:basis-auto flex-1 min-w-0 sm:max-w-[300px]">
                <Search className="absolute left-2.5 top-1/2 -translate-y-1/2 h-3.5 w-3.5 text-muted" />
                <input
                  type="text"
                  autoFocus={!!footer}
                  value={searchQuery}
                  onChange={e => setSearchQuery(e.target.value)}
                  placeholder="搜索列名 / 扩展字段…"
                  className="w-full h-8 pl-8 pr-3 rounded-lg bg-elevated border border-border text-xs text-foreground placeholder:text-muted focus:outline-none focus:border-accent/50 transition-colors"
                />
              </div>
              <span className="hidden sm:inline ml-auto text-[10px] text-muted tabular-nums shrink-0">已选 {activeCols.length} 列</span>
              {baselineStore && (
                <button
                  onClick={saveAsBaseline}
                  disabled={submitting}
                  className="ml-auto sm:ml-0 shrink-0 h-7 px-2.5 rounded-btn bg-elevated border border-border text-[11px] text-secondary hover:text-foreground hover:border-accent/50 transition-colors disabled:opacity-50"
                  title={baselineStore.profileDefaults ? '保存后在本机记住当前方案的列配置，供以后还原' : '把当前列配置设为默认方案；之后「恢复默认」回到这份设置'}
                >
                  {baselineSavedAt && Date.now() - baselineSavedAt < 2000
                    ? (baselineStore.profileDefaults ? '✓ 已标记' : footer ? '✓ 已设为默认' : '✓ 已保存')
                    : (baselineStore.profileDefaults ? '设为还原点' : footer ? '设为默认方案' : '保存为默认方案')}
                </button>
              )}
              <button onClick={onClose} disabled={submitting} aria-label="关闭列设置" className="p-1 rounded hover:bg-elevated text-muted hover:text-foreground transition-colors shrink-0 disabled:opacity-50">
                <X className="h-4 w-4" />
              </button>
            </div>

            {toolbar}
            {/* 两栏: 左=所有可选列, 右=已选择 (配置在已选行下方就地展开)。
                弹窗高度自适应内容: min-h 下限防列少时过扁, 超过 max-h 时本行
                收缩、两栏列表各自滚动。 */}
            <div className={`flex-1 flex flex-col sm:flex-row ${toolbar ? 'min-h-0' : 'min-h-[260px]'}`}>
              {/* ── 左栏: 所有列 ── */}
              <div className="w-full sm:w-[340px] max-h-40 sm:max-h-none shrink-0 border-b sm:border-b-0 sm:border-r border-border flex flex-col min-h-0 bg-surface/20">
                <div className="flex items-center justify-between px-3 py-1.5 border-b border-border/50 shrink-0">
                  <span className="text-[10px] font-semibold text-muted uppercase tracking-wider">{builtinSectionLabel}</span>
                  <span className="text-[10px] text-muted">勾选即加入</span>
                </div>
                <div className="flex-1 overflow-y-auto px-2 py-1.5 space-y-1">
              <div>
                <div className="flex items-center gap-1.5 px-1 py-1.5">
                  <Plus className="h-3 w-3 text-muted" />
                  <span className="text-[10px] font-semibold text-muted uppercase tracking-wider">{builtinSectionLabel}</span>
                </div>

                {filteredGroups.map(group => {
                  const isExpanded = expandedGroups.has(group.id)
                  const groupCols = group.keys
                    .map(k => keyToId.get(k))
                    .filter((id): id is string => !!id)
                    .map(id => colById.get(id))
                    .filter((c): c is ColumnConfig => !!c)
                  if (groupCols.length === 0) return null
                  const visCount = groupCols.filter(c => c.visible).length

                  return (
                    <div key={group.id}>
                      <button
                        onClick={() => toggleGroup(group.id)}
                        className="flex items-center gap-1.5 w-full px-1 py-1.5 rounded hover:bg-elevated/30 text-left transition-colors"
                      >
                        {isExpanded ? <ChevronDown className="h-3 w-3 text-muted" /> : <ChevronRight className="h-3 w-3 text-muted" />}
                        {group.icon && <span className="text-[11px]">{group.icon}</span>}
                        <span className="text-[11px] font-medium text-secondary">{group.label}</span>
                        <span className="text-[10px] text-muted ml-auto">{visCount}/{groupCols.length}</span>
                      </button>
                      <AnimatePresence>
                        {isExpanded && (
                          <motion.div
                            initial={{ height: 0, opacity: 0 }} animate={{ height: 'auto', opacity: 1 }}
                            exit={{ height: 0, opacity: 0 }} transition={{ duration: 0.12 }}
                            className="overflow-hidden"
                          >
                            <div className="space-y-0.5 pb-0.5">
                              {groupCols.map(col => renderBuiltinRow(col))}
                            </div>
                          </motion.div>
                        )}
                      </AnimatePresence>
                    </div>
                  )
                })}
              </div>

              {showExtColumns && extTables.length > 0 && (
                <div className="pt-1 border-t border-border mt-1">
                  <div className="flex items-center gap-1.5 px-1 py-1.5">
                    <Database className="h-3 w-3 text-accent/70" />
                    <span className="text-[10px] font-semibold text-accent/80 uppercase tracking-wider">扩展数据列</span>
                  </div>
                  <div className="space-y-0.5">
                    {extTables.map(table => {
                      const isExpanded = expandedTables.has(table.id)
                      const dataFields = table.columns
                        .filter(c => !['symbol', 'code', 'date'].includes(c.name))
                        .filter(c => extFieldFilter ? extFieldFilter(c) : true)
                      const activeCount = dataFields.filter(f => {
                        const colId = `ext:${table.id}:${f.name}`
                        return columns.some(c => c.id === colId && c.visible)
                      }).length
                      return (
                        <div key={table.id}>
                          <button
                            onClick={() => toggleTableExpand(table.id)}
                            className="flex items-center gap-1.5 w-full px-1 py-1.5 rounded hover:bg-elevated/30 text-left transition-colors"
                          >
                            {isExpanded ? <ChevronDown className="h-3 w-3 text-muted" /> : <ChevronRight className="h-3 w-3 text-muted" />}
                            <Database className="h-3 w-3 text-accent shrink-0" />
                            <span className="text-[11px] font-medium text-secondary flex-1 truncate">{table.label}</span>
                            <span className="text-[10px] text-muted px-1.5 py-0.5 rounded bg-elevated shrink-0">
                              {table.mode === 'snapshot' ? '快照' : '时序'}
                            </span>
                            <span className="text-[10px] text-muted tabular-nums w-8 text-right shrink-0">
                              {activeCount}/{dataFields.length}
                            </span>
                          </button>
                          <AnimatePresence>
                            {isExpanded && (
                              <motion.div
                                initial={{ height: 0, opacity: 0 }} animate={{ height: 'auto', opacity: 1 }}
                                exit={{ height: 0, opacity: 0 }} transition={{ duration: 0.15 }}
                                className="overflow-hidden"
                              >
                                <div className="space-y-0.5 pb-0.5">
                                  {dataFields.map(field => renderExtFieldRow(table.id, field))}
                                </div>
                              </motion.div>
                            )}
                          </AnimatePresence>
                        </div>
                      )
                    })}
                  </div>
                </div>
              )}

              {showExtColumns && extTables.length === 0 && extSchema.isSuccess && (
                <div className="text-xs text-muted text-center py-4">
                  暂无扩展数据表，可在「数据」页面创建
                </div>
              )}

              {/* 合成列: 用户自建的拼接列, 可引用内置数值列与扩展列 */}
              <div className="pt-1 border-t border-border mt-1">
                <div className="flex items-center gap-1.5 px-1 py-1.5">
                  <Plus className="h-3 w-3 text-muted" />
                  <span className="text-[10px] font-semibold text-muted uppercase tracking-wider">合成列</span>
                  <button
                    type="button"
                    onClick={addComputedColumn}
                    className="ml-auto text-[10px] text-accent hover:text-accent/80 transition-colors"
                  >
                    ＋ 新建
                  </button>
                </div>
                {computedCols.length === 0 ? (
                  <div className="text-[10px] text-muted px-1 pb-1.5 leading-relaxed">
                    把几列拼进一格，如 名次(变化)。新建后选引用列、填模板。
                  </div>
                ) : (
                  <div className="space-y-0.5 pb-1">
                    {computedCols.map(c => (
                      <div key={c.id} className="flex items-center gap-1 pr-1 rounded hover:bg-elevated/50 group">
                        <button onClick={() => toggleVisible(c.id)} className="flex items-center gap-2 flex-1 min-w-0 py-1.5 text-left">
                          {renderCheckbox(c.visible)}
                          <span className={`flex-1 text-xs truncate ${c.visible ? 'text-foreground' : 'text-muted'}`}>{c.label}</span>
                        </button>
                        <button
                          type="button"
                          onClick={() => deleteColumn(c.id, c.label)}
                          className="shrink-0 p-1 rounded text-muted opacity-0 group-hover:opacity-100 hover:text-danger hover:bg-elevated transition-colors"
                          title="删除合成列"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      </div>
                    ))}
                  </div>
                )}
              </div>
                </div>
              </div>

              {/* ── 右栏: 已选择 (拖拽排序 + 就地配置) ── */}
              <div className="flex-1 flex flex-col min-w-0 min-h-0">
                <div className="flex items-center justify-between px-3 py-1.5 border-b border-border/50 shrink-0">
                  <span className="text-[10px] font-semibold text-accent/80 uppercase tracking-wider">已选择 · 拖拽排序</span>
                  <div className="flex items-center gap-2">
                    <span className="text-[10px] text-muted tabular-nums">{activeCols.length} 列</span>
                    <button
                      onClick={() => setConfirmReset(true)}
                      className="text-[10px] text-muted hover:text-foreground transition-colors"
                    >
                      {baselineStore?.profileDefaults && hasBaseline ? '还原列配置' : '恢复默认'}
                    </button>
                  </div>
                </div>
                <div className="flex-1 overflow-y-auto px-2 py-1.5 space-y-0.5">
                  {activeCols.length === 0 && (
                    <div className="text-xs text-muted text-center py-10">还没有选择任何列，从左侧勾选加入</div>
                  )}
                  <DndContext sensors={sensors} collisionDetection={closestCenter} onDragEnd={handleDragEnd}>
                    <SortableContext items={activeCols.map(c => c.id)} strategy={verticalListSortingStrategy}>
                      {activeCols.map(col => (
                        <SortableActiveCol
                          key={col.id}
                          col={col}
                          onRemove={hideColumn}
                          onConfig={setConfigOpenId}
                          configOpen={configOpenId === col.id}
                          extTableLabel={col.source.type === 'ext' ? (extTableLabelMap.get(col.source.configId) || col.source.configId) : ''}
                          extConfig={() => renderExtConfig(col)}
                          candleConfig={() => renderCandleConfig(col)}
                          intradayConfig={() => renderIntradayConfig(col)}
                          strategiesConfig={() => renderStrategiesConfig(col)}
                          computedConfig={() => renderComputedConfig(col)}
                          ruleConfig={() => renderRuleConfig(col)}
                          showStandaloneToggle={showStandaloneToggle}
                          onToggleStandalone={toggleStandalone}
                        />
                      ))}
                    </SortableContext>
                  </DndContext>
                </div>
              </div>
            </div>

            {footer}

            {/* 恢复默认二次确认: 覆盖在主弹窗内 (不叠第二层遮罩), 明确说清恢复目标。
                用条件渲染而非 AnimatePresence — 嵌套在弹窗 motion 树里时退出动画
                不保证完成, 曾出现点取消后弹窗不关闭。 */}
            {confirmReset && (
              <div
                className="absolute inset-0 z-10 flex items-center justify-center bg-black/55"
                onClick={() => setConfirmReset(false)}
              >
                <div
                  className="w-[360px] rounded-card border border-border bg-base p-4 shadow-2xl"
                  onClick={e => e.stopPropagation()}
                >
                  <h4 className="text-sm font-medium text-foreground mb-1.5">{baselineStore?.profileDefaults ? '确认还原当前列方案？' : '确认恢复默认？'}</h4>
                  <p className="text-[11px] text-secondary leading-relaxed">
                    {baselineStore?.profileDefaults
                      ? (hasBaseline ? '将恢复到此方案在本机设置的还原点。' : '本机尚未设置还原点，将恢复内置列并隐藏扩展列和合成列。')
                      : hasBaseline
                      ? '将回到你保存的「默认方案」——列的顺序、显隐和所有列配置都会恢复成保存时的样子。'
                      : '还没有保存过默认方案，将回到内置默认：清空所有列配置、扩展列移出列表。'}
                  </p>
                  <p className="text-[11px] text-warning mt-1.5">
                    当前未保存的调整会丢失{hasBaseline ? '' : '，且无法撤销'}。
                  </p>
                  <div className="flex justify-end gap-2 mt-3.5">
                    <button
                      onClick={() => setConfirmReset(false)}
                      className="px-3 py-1.5 rounded-btn bg-elevated text-secondary hover:bg-elevated/80 text-xs transition-colors"
                    >
                      取消
                    </button>
                    <button
                      onClick={() => { resetAllColumns(); setConfirmReset(false) }}
                      className="px-3 py-1.5 rounded-btn bg-danger/90 text-white text-xs font-medium hover:bg-danger transition-colors"
                    >
                      {hasBaseline ? (baselineStore?.profileDefaults ? '还原列配置' : '恢复到默认方案') : '恢复内置默认'}
                    </button>
                  </div>
                </div>
              </div>
            )}
          </motion.div>
        </div>
      )}
    </AnimatePresence>
  )
}
