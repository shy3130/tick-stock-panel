import { useId, useMemo, useRef, useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { ArrowDown, ArrowUp, ChevronRight, Plus, Trash2, X } from 'lucide-react'
import { Modal } from '@/components/Modal'
import { api, type Preferences } from '@/lib/api'
import {
  buildCustomPeriodDef,
  listPeriodSpecs,
  normalizeStockPreviewPeriods,
  type SideIntradayMode,
  type StockPreviewPeriodsConfig,
} from '@/lib/kline-periods'
import { QK } from '@/lib/queryKeys'

type SettingsTab = 'general' | 'periods'
type Placement = 'pinned' | 'menu' | 'hidden'

export function StockPreviewSettingsDialog({
  dailyVisibleBars,
  prefetchEnabled,
  periodConfig,
  sideExtensions = [],
  initialTab = 'general',
  onClose,
  onCustomizeInfoBar,
}: {
  dailyVisibleBars: number
  prefetchEnabled: boolean
  periodConfig?: StockPreviewPeriodsConfig
  sideExtensions?: ReadonlyArray<{ id: string; label: string }>
  initialTab?: SettingsTab
  onClose: () => void
  onCustomizeInfoBar: () => void
}) {
  const fieldId = useId()
  const inputRef = useRef<HTMLInputElement>(null)
  const queryClient = useQueryClient()
  const [tab, setTab] = useState<SettingsTab>(initialTab)
  const [draft, setDraft] = useState(String(dailyVisibleBars))
  const [prefetch, setPrefetch] = useState(prefetchEnabled)

  const initialPeriods = useMemo(() => normalizeStockPreviewPeriods(periodConfig), [periodConfig])
  const [periodsDraft, setPeriodsDraft] = useState<StockPreviewPeriodsConfig>(initialPeriods)
  const [customUnit, setCustomUnit] = useState<'day' | 'minute'>('day')
  const [customMult, setCustomMult] = useState('3')
  const [customLabel, setCustomLabel] = useState('')
  const [customError, setCustomError] = useState<string | null>(null)

  const bars = Number(draft)
  const valid = Number.isSafeInteger(bars) && bars > 0
  const periodsDirty = JSON.stringify(periodsDraft) !== JSON.stringify(initialPeriods)

  const save = useMutation({
    mutationFn: async (barsValue: number) =>
      periodsDirty || prefetch !== prefetchEnabled
        ? api.updateStockPreviewPreferences({
            ...(barsValue !== dailyVisibleBars && { stock_preview_daily_bars: barsValue }),
            ...(periodsDirty && { stock_preview_periods: periodsDraft }),
            ...(prefetch !== prefetchEnabled && { stock_preview_prefetch: prefetch }),
          })
        : api.updateStockPreviewDailyBars(barsValue),
    onSuccess: async (updated) => {
      await queryClient.cancelQueries({ queryKey: QK.preferences, exact: true })
      queryClient.setQueryData<Preferences>(QK.preferences, current =>
        current ? { ...current, ...updated } : current)
      void queryClient.invalidateQueries({ queryKey: QK.preferences, exact: true })
      onClose()
    },
  })
  const close = () => { if (!save.isPending) onClose() }

  const allSpecs = useMemo(() => listPeriodSpecs(periodsDraft), [periodsDraft])
  const enabledSpecs = useMemo(
    () => allSpecs.filter(s => periodsDraft.pinned.includes(s.id) || periodsDraft.menu.includes(s.id)),
    [allSpecs, periodsDraft],
  )

  const placementOf = (id: string): Placement => {
    if (periodsDraft.pinned.includes(id)) return 'pinned'
    if (periodsDraft.menu.includes(id)) return 'menu'
    return 'hidden'
  }

  const setPlacement = (id: string, next: Placement) => {
    setPeriodsDraft(prev => {
      let pinned = prev.pinned.filter(x => x !== id)
      let menu = prev.menu.filter(x => x !== id)
      if (next === 'pinned') {
        pinned = [...pinned, id]
      } else if (next === 'menu') {
        if (prev.pinned.includes(id) && pinned.length === 0) return prev
        menu = [...menu, id]
      } else {
        if (prev.pinned.includes(id) && pinned.length === 0) return prev
      }
      const enabled = new Set([...pinned, ...menu])
      const defaultPeriod = enabled.has(prev.default_period) ? prev.default_period : pinned[0]
      return { ...prev, pinned, menu, default_period: defaultPeriod }
    })
  }

  const movePinned = (id: string, delta: -1 | 1) => {
    setPeriodsDraft(prev => {
      const idx = prev.pinned.indexOf(id)
      const target = idx + delta
      if (idx < 0 || target < 0 || target >= prev.pinned.length) return prev
      const pinned = [...prev.pinned]
      ;[pinned[idx], pinned[target]] = [pinned[target], pinned[idx]]
      return { ...prev, pinned }
    })
  }

  const addCustomPeriod = () => {
    const mult = Number(customMult)
    const built = buildCustomPeriodDef(customUnit, mult, customLabel)
    if ('error' in built) {
      setCustomError(built.error)
      return
    }
    if (periodsDraft.custom.some(c => c.id === built.id)) {
      setCustomError(`已存在周期 ${built.label}`)
      return
    }
    setCustomError(null)
    setPeriodsDraft(prev => ({
      ...prev,
      custom: [...prev.custom, built],
      menu: prev.pinned.includes(built.id) || prev.menu.includes(built.id) ? prev.menu : [...prev.menu, built.id],
    }))
    setCustomLabel('')
  }

  const removeCustomPeriod = (id: string) => {
    setPeriodsDraft(prev => {
      const custom = prev.custom.filter(c => c.id !== id)
      const pinned = prev.pinned.filter(x => x !== id)
      const safePinned = pinned.length > 0 ? pinned : ['daily']
      const menu = prev.menu.filter(x => x !== id)
      const defaultPeriod = prev.default_period === id ? safePinned[0] : prev.default_period
      return normalizeStockPreviewPeriods({ ...prev, custom, pinned: safePinned, menu, default_period: defaultPeriod })
    })
  }

  return (
    <Modal ariaLabel="默认配置" onClose={close} initialFocusRef={tab === 'general' ? inputRef : undefined}
      overlayClassName="fixed inset-0 z-[60] flex items-center justify-center bg-black/40"
      panelClassName="max-h-[90vh] w-[94vw] max-w-md overflow-y-auto rounded-card border border-border bg-surface shadow-xl">
      <header className="flex items-center justify-between border-b border-border/60 px-4 py-3">
        <div className="flex items-center gap-3">
          <h2 className="text-sm font-semibold text-foreground">默认配置</h2>
          <div role="tablist" aria-label="配置分类" className="inline-flex rounded border border-border/60 bg-base/60 p-0.5 text-[11px]">
            <button
              type="button"
              role="tab"
              aria-selected={tab === 'general'}
              onClick={() => setTab('general')}
              className={`rounded px-2 py-0.5 transition-colors ${tab === 'general' ? 'bg-accent/20 text-accent font-medium' : 'text-secondary hover:text-foreground'}`}
            >
              基础
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={tab === 'periods'}
              onClick={() => setTab('periods')}
              className={`rounded px-2 py-0.5 transition-colors ${tab === 'periods' ? 'bg-accent/20 text-accent font-medium' : 'text-secondary hover:text-foreground'}`}
            >
              周期管理
            </button>
          </div>
        </div>
        <button type="button" aria-label="关闭默认配置" onClick={close} disabled={save.isPending}
          className="rounded-btn p-1 text-secondary hover:bg-elevated hover:text-foreground disabled:opacity-50">
          <X className="h-4 w-4" />
        </button>
      </header>

      <form className="space-y-4 p-4" onSubmit={event => {
        event.preventDefault()
        if (valid && !save.isPending) save.mutate(bars)
      }}>
        {tab === 'general' ? (
          <div className="space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
              <label htmlFor={fieldId} className="text-secondary">日 K 首屏根数</label>
              <div className="flex items-center gap-2">
                <input ref={inputRef} id={fieldId} type="number" min={1} step={1} required value={draft}
                  aria-invalid={!valid} disabled={save.isPending}
                  onChange={event => {
                    setDraft(event.target.value)
                    if (save.isError) save.reset()
                  }}
                  className="h-8 w-20 rounded-input border border-border bg-elevated px-2 font-mono text-sm text-foreground focus:border-accent focus:outline-none" />
                <span className="text-muted">根</span>
              </div>
            </div>

            <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
              <label htmlFor={`${fieldId}-default-period`} className="text-secondary">默认打开周期</label>
              <select
                id={`${fieldId}-default-period`}
                value={periodsDraft.default_period}
                disabled={save.isPending}
                onChange={e => setPeriodsDraft(prev => ({ ...prev, default_period: e.target.value }))}
                className="h-8 rounded-input border border-border bg-elevated px-2 text-xs text-foreground focus:border-accent focus:outline-none"
              >
                {enabledSpecs.map(s => (
                  <option key={s.id} value={s.id}>{s.label}</option>
                ))}
              </select>
            </div>

            <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
              <label htmlFor={`${fieldId}-side-intraday`} className="text-secondary">副面板展开方式</label>
              <select
                id={`${fieldId}-side-intraday`}
                value={periodsDraft.side_intraday}
                disabled={save.isPending}
                onChange={e => setPeriodsDraft(prev => ({ ...prev, side_intraday: e.target.value as SideIntradayMode }))}
                className="h-8 rounded-input border border-border bg-elevated px-2 text-xs text-foreground focus:border-accent focus:outline-none"
              >
                <option value="daily_only">仅日 K 默认展开</option>
                <option value="always">所有 K 线周期展开</option>
                <option value="off">默认收起（按需展开）</option>
              </select>
            </div>
            <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
              <label htmlFor={`${fieldId}-side-panel`} className="text-secondary">默认副面板</label>
              <select id={`${fieldId}-side-panel`} value={periodsDraft.side_panel} disabled={save.isPending}
                onChange={e => setPeriodsDraft(prev => ({ ...prev, side_panel: e.target.value }))}
                className="h-8 rounded-input border border-border bg-elevated px-2 text-xs text-foreground focus:border-accent focus:outline-none">
                <option value="auto">智能配对</option>
                {allSpecs.map(spec => <option key={spec.id} value={spec.id}>{spec.label}</option>)}
                {sideExtensions.map(item => <option key={item.id} value={`extension:${item.id}`}>{item.label}</option>)}
                {periodsDraft.side_panel.startsWith('extension:')
                  && !sideExtensions.some(item => periodsDraft.side_panel === `extension:${item.id}`)
                  && <option value={periodsDraft.side_panel}>已保存的扩展（未加载）</option>}
              </select>
            </div>
            <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
              <label htmlFor={`${fieldId}-side-indicators`} className="text-secondary">副面板 K 线指标</label>
              <select id={`${fieldId}-side-indicators`} value={periodsDraft.side_indicator_mode} disabled={save.isPending}
                onChange={e => setPeriodsDraft(prev => ({ ...prev, side_indicator_mode: e.target.value === 'custom' ? 'custom' : 'compact' }))}
                className="h-8 rounded-input border border-border bg-elevated px-2 text-xs text-foreground focus:border-accent focus:outline-none">
                <option value="compact">均线与成交量</option>
                <option value="custom">同步自定义指标</option>
              </select>
            </div>
            <div className="space-y-1.5 border-t border-border/60 pt-3 text-xs">
              <div className="flex items-center justify-between gap-2">
                <label htmlFor={`${fieldId}-prefetch`} className="cursor-pointer text-secondary">预加载相邻股票</label>
                <button type="button" id={`${fieldId}-prefetch`} role="switch" aria-checked={prefetch}
                  aria-describedby={`${fieldId}-prefetch-help`} disabled={save.isPending}
                  onClick={() => { setPrefetch(value => !value); save.reset() }}
                  className={`relative h-5 w-9 shrink-0 rounded-full transition-colors focus-visible:outline-accent disabled:opacity-50 ${prefetch ? 'bg-accent' : 'bg-muted/50'}`}>
                  <span className={`absolute left-0 top-0.5 h-4 w-4 rounded-full bg-white transition-transform ${prefetch ? 'translate-x-[18px]' : 'translate-x-0.5'}`} />
                </button>
              </div>
              <p id={`${fieldId}-prefetch-help`} className="text-[11px] leading-relaxed text-muted">
                当前股票加载后，提前加载列表前后各一只的行情和指标，左右切换时等待更短。会增加网络流量、内存占用和服务端计算量，网络慢或设备负载高时建议关闭。
              </p>
            </div>
          </div>
        ) : (
          <div className="space-y-3">
            <p className="text-[11px] text-muted">将常用周期钉在顶栏（默认极简仅日 K/分时），低频周期放进「更多▾」。</p>
            <div className="max-h-56 space-y-1.5 overflow-y-auto pr-1">
              {allSpecs.map(spec => {
                const place = placementOf(spec.id)
                const pinnedIndex = periodsDraft.pinned.indexOf(spec.id)
                const isLastPinned = place === 'pinned' && periodsDraft.pinned.length <= 1
                return (
                  <div key={spec.id} className="flex items-center justify-between gap-2 rounded border border-border/50 bg-base/40 px-2.5 py-1.5 text-xs">
                    <div className="flex min-w-0 items-center gap-1.5">
                      <span className="truncate font-medium text-foreground">{spec.label}</span>
                      {!spec.builtin && <span className="rounded bg-accent/15 px-1 text-[10px] text-accent">自定义</span>}
                    </div>
                    <div className="flex shrink-0 items-center gap-1">
                      {place === 'pinned' && (
                        <>
                          <button type="button" onClick={() => movePinned(spec.id, -1)} disabled={pinnedIndex === 0}
                            aria-label={`上移 ${spec.label}`} className="rounded p-0.5 text-muted hover:bg-elevated hover:text-foreground disabled:opacity-30">
                            <ArrowUp className="h-3 w-3" />
                          </button>
                          <button type="button" onClick={() => movePinned(spec.id, 1)} disabled={pinnedIndex === periodsDraft.pinned.length - 1}
                            aria-label={`下移 ${spec.label}`} className="rounded p-0.5 text-muted hover:bg-elevated hover:text-foreground disabled:opacity-30">
                            <ArrowDown className="h-3 w-3" />
                          </button>
                        </>
                      )}
                      <select
                        aria-label={`${spec.label} 显示位置`}
                        value={place}
                        disabled={save.isPending}
                        onChange={e => setPlacement(spec.id, e.target.value as Placement)}
                        className="h-6 rounded border border-border bg-elevated px-1.5 text-[11px] text-foreground outline-none"
                      >
                        <option value="pinned">顶栏</option>
                        <option value="menu" disabled={isLastPinned}>更多▾</option>
                        <option value="hidden" disabled={isLastPinned}>隐藏</option>
                      </select>
                      {!spec.builtin && (
                        <button type="button" onClick={() => removeCustomPeriod(spec.id)} aria-label={`删除 ${spec.label}`}
                          className="rounded p-1 text-muted hover:bg-danger/15 hover:text-danger">
                          <Trash2 className="h-3 w-3" />
                        </button>
                      )}
                    </div>
                  </div>
                )
              })}
            </div>

            <div className="space-y-1.5 rounded border border-border/60 bg-elevated/30 p-2.5">
              <div className="text-[11px] font-medium text-secondary">新增自定义周期</div>
              <div className="flex flex-wrap items-center gap-1.5 text-xs">
                <input
                  type="number"
                  min={2}
                  max={customUnit === 'day' ? 120 : 240}
                  value={customMult}
                  onChange={e => { setCustomMult(e.target.value); setCustomError(null) }}
                  aria-label="自定义周期数值"
                  className="h-7 w-16 rounded border border-border bg-base px-2 font-mono text-xs text-foreground outline-none focus:border-accent"
                />
                <select
                  value={customUnit}
                  onChange={e => { setCustomUnit(e.target.value as 'day' | 'minute'); setCustomError(null) }}
                  aria-label="自定义周期单位"
                  className="h-7 rounded border border-border bg-base px-1.5 text-xs text-foreground outline-none"
                >
                  <option value="day">交易日</option>
                  <option value="minute">分钟</option>
                </select>
                <input
                  type="text"
                  maxLength={16}
                  placeholder="简称(可选)"
                  value={customLabel}
                  onChange={e => { setCustomLabel(e.target.value); setCustomError(null) }}
                  aria-label="自定义周期名称"
                  className="h-7 min-w-0 flex-1 rounded border border-border bg-base px-2 text-xs text-foreground outline-none focus:border-accent"
                />
                <button
                  type="button"
                  onClick={addCustomPeriod}
                  className="inline-flex h-7 items-center gap-1 rounded bg-accent/20 px-2.5 text-xs font-medium text-accent hover:bg-accent/30"
                >
                  <Plus className="h-3 w-3" />添加
                </button>
              </div>
              {customError && <p role="alert" className="text-[11px] text-danger">{customError}</p>}
            </div>
          </div>
        )}

        {!valid && <p role="alert" className="text-xs text-danger">请输入有效的正整数。</p>}
        {save.isError && <p role="alert" className="text-xs text-danger">{save.error.message || '保存失败，请重试。'}</p>}
        <div className="flex justify-end gap-2 text-xs">
          <button type="button" onClick={close} disabled={save.isPending}
            className="rounded-btn px-3 py-2 text-secondary hover:bg-elevated disabled:opacity-50">取消</button>
          <button type="submit" disabled={!valid || save.isPending}
            className="rounded-btn bg-accent px-3 py-2 font-medium text-white disabled:opacity-50">
            {save.isPending ? '保存中…' : '保存'}
          </button>
        </div>
      </form>

      <button
        type="button"
        onClick={onCustomizeInfoBar}
        disabled={save.isPending}
        aria-haspopup="dialog"
        className="flex w-full items-center justify-between border-t border-border/60 px-4 py-3 text-left text-xs text-secondary hover:bg-elevated hover:text-foreground disabled:opacity-50"
      >
        自定义信息条 <ChevronRight className="h-3.5 w-3.5 text-muted" aria-hidden="true" />
      </button>
    </Modal>
  )
}
