import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { ArrowLeftRight, Check, ChevronDown, PanelRightClose, PanelRightOpen } from 'lucide-react'
import type { ChartPeriodSpec } from '@/lib/kline-periods'

interface Props {
  selected: string
  label: string
  periods: readonly ChartPeriodSpec[]
  extensions: ReadonlyArray<{ id: string; label: string }>
  primaryId: string
  minuteUsable: boolean
  customIndicators: boolean
  saving: boolean
  expanded: boolean
  panelId: string
  onSelect: (id: string) => void
  onIndicatorModeChange: (custom: boolean) => void
  onSwap?: () => void
  onToggle: () => void
}

const itemClass = 'flex min-h-7 min-w-0 items-center gap-1 rounded px-2 py-1 text-left text-xs hover:bg-elevated focus-visible:outline focus-visible:outline-accent disabled:opacity-40'
const toolClass = 'inline-flex h-6 shrink-0 items-center justify-center rounded px-1.5 text-[11px] text-secondary hover:bg-elevated hover:text-foreground focus-visible:outline focus-visible:outline-accent disabled:opacity-40'

export function StockPreviewSideControls({
  selected, label, periods, extensions, primaryId, minuteUsable, customIndicators, saving,
  expanded, panelId, onSelect, onIndicatorModeChange, onSwap, onToggle,
}: Props) {
  const [open, setOpen] = useState(false)
  const menuId = useId()
  const anchor = useRef<HTMLDivElement>(null)
  const trigger = useRef<HTMLButtonElement>(null)
  const menu = useRef<HTMLDivElement>(null)
  const closeMenu = () => {
    setOpen(false)
    trigger.current?.focus()
  }

  useLayoutEffect(() => {
    if (!open) return
    const placeMenu = () => {
      const anchorElement = anchor.current
      const menuElement = menu.current
      if (!anchorElement || !menuElement) return
      const rect = anchorElement.getBoundingClientRect()
      const dialog = anchorElement.closest('[role="dialog"]')?.getBoundingClientRect()
      const width = menuElement.getBoundingClientRect().width
      const scale = width / menuElement.offsetWidth || 1
      const left = Math.max(8, (dialog?.left ?? 0) + 8)
      const right = Math.min(window.innerWidth, dialog?.right ?? window.innerWidth) - 8
      const bottom = Math.min(window.innerHeight, dialog?.bottom ?? window.innerHeight)
      const menuLeft = Math.max(left, Math.min(rect.left, right - width))
      menuElement.style.left = `${(menuLeft - rect.left) / scale}px`
      menuElement.style.maxHeight = `min(20rem, ${Math.max(0, (bottom - rect.bottom - 10) / scale)}px)`
    }
    placeMenu()
    window.addEventListener('resize', placeMenu)
    return () => window.removeEventListener('resize', placeMenu)
  }, [open])

  useEffect(() => {
    if (!open) return
    const closeOutside = (event: MouseEvent) => {
      if (event.target instanceof Node && !anchor.current?.contains(event.target)) setOpen(false)
    }
    const escape = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return
      event.preventDefault()
      event.stopPropagation()
      closeMenu()
    }
    document.addEventListener('mousedown', closeOutside)
    window.addEventListener('keydown', escape, true)
    const active = menu.current?.querySelector<HTMLButtonElement>('[aria-checked="true"]:not(:disabled)')
    const first = active ?? menu.current?.querySelector<HTMLButtonElement>('button:not(:disabled)')
    first?.focus()
    return () => {
      document.removeEventListener('mousedown', closeOutside)
      window.removeEventListener('keydown', escape, true)
    }
  }, [open])

  const option = (id: string, title: string, disabled = false) => (
    <button
      key={id}
      type="button"
      role="menuitemradio"
      aria-checked={selected === id}
      title={title}
      disabled={saving || disabled}
      onClick={() => { onSelect(id); closeMenu() }}
      className={`${itemClass} ${selected === id ? 'bg-accent/15 text-accent' : 'text-secondary'}`}
    >
      {selected === id && <Check aria-hidden="true" className="h-3 w-3 shrink-0" />}
      <span className="truncate">{title}</span>
    </button>
  )
  const periodGroup = (title: string, items: readonly ChartPeriodSpec[]) => items.length > 0 && (
    <div role="group" aria-label={title} className="border-t border-border/60 px-1 py-1.5">
      <div className="px-1.5 pb-1 text-[10px] text-muted">{title}</div>
      <div className="grid grid-cols-5 gap-0.5">
        {items.map(spec => option(spec.id, spec.label, spec.id === primaryId || (spec.requiresMinuteCap && !minuteUsable)))}
      </div>
    </div>
  )
  const PanelIcon = expanded ? PanelRightClose : PanelRightOpen

  return (
    <div role="group" aria-label="副面板"
      className="inline-flex max-w-full items-center gap-0.5 rounded border border-border/60 bg-base/60 p-0.5">
      <span className="shrink-0 px-1.5 text-[11px] text-secondary">副面板</span>
      <div ref={anchor} className="relative min-w-0"
        onBlur={event => {
          if (event.relatedTarget instanceof Node && !event.currentTarget.contains(event.relatedTarget)) setOpen(false)
        }}>
        <button
          ref={trigger}
          type="button"
          aria-label="切换副面板"
          aria-haspopup="menu"
          aria-expanded={open}
          aria-controls={open ? menuId : undefined}
          onClick={() => setOpen(prev => !prev)}
          onKeyDown={event => {
            if (event.key !== 'ArrowDown' || open) return
            event.preventDefault()
            setOpen(true)
          }}
          className="inline-flex h-6 max-w-full items-center gap-1 rounded bg-elevated/60 px-1.5 text-[11px] font-medium text-foreground hover:bg-elevated focus-visible:outline focus-visible:outline-accent"
        >
          <span className="max-w-28 truncate">{selected === 'auto' ? `自动 · ${label}` : label}</span>
          <ChevronDown aria-hidden="true" className="h-3 w-3 shrink-0 text-muted" />
        </button>
        {open && (
          <div
            ref={menu}
            id={menuId}
            role="menu"
            aria-label="副面板内容"
            className="absolute left-0 top-full z-30 mt-1 grid max-h-80 w-64 max-w-[calc(100vw-2.5rem)] overflow-auto rounded-card border border-border bg-surface p-1 shadow-xl"
            onKeyDown={event => {
              if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return
              const items = Array.from(menu.current?.querySelectorAll<HTMLButtonElement>('button:not(:disabled)') ?? [])
              if (!items.length) return
              event.preventDefault()
              event.stopPropagation()
              const index = items.indexOf(document.activeElement as HTMLButtonElement)
              if (event.key === 'Home') items[0].focus()
              else if (event.key === 'End') items[items.length - 1].focus()
              else items[(index + (event.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length].focus()
            }}
          >
            <div className="grid grid-cols-2 gap-0.5 px-1 pb-1">
              {option('auto', '智能配对')}
              {option('intraday', '分时', !minuteUsable)}
            </div>
            {periodGroup('日线及以上', periods.filter(spec => spec.builtin && spec.family === 'daily_plus'))}
            {periodGroup(minuteUsable ? '分钟 K' : '分钟 K · 需配置分钟源', periods.filter(spec => spec.builtin && spec.family === 'minute'))}
            {periodGroup('自定义周期', periods.filter(spec => !spec.builtin))}
            {extensions.length > 0 && (
              <div role="group" aria-label="扩展面板" className="grid border-t border-border/60 p-1">
                {extensions.map(item => option(`extension:${item.id}`, item.label))}
              </div>
            )}
            <button type="button" role="menuitemcheckbox" aria-checked={customIndicators} disabled={saving} title="应用于副面板 K 线"
              onClick={() => onIndicatorModeChange(!customIndicators)}
              className={`${itemClass} border-t border-border/60 ${customIndicators ? 'text-accent' : 'text-secondary'}`}>
              <span className="flex h-3.5 w-3.5 items-center justify-center rounded border border-current">
                {customIndicators && <Check aria-hidden="true" className="h-3 w-3" />}
              </span>
              同步自定义指标
            </button>
          </div>
        )}
      </div>
      <button type="button" className={`${toolClass} gap-1`}
        aria-label={expanded ? '收起副面板' : '展开副面板'}
        aria-expanded={expanded} aria-controls={expanded ? panelId : undefined} onClick={onToggle}>
        <PanelIcon aria-hidden="true" className="h-3 w-3" />
        {expanded ? '收起' : '展开'}
      </button>
      {expanded && onSwap && <button type="button" className={toolClass} disabled={saving}
        aria-label="互换主副周期" title="互换主副周期" onClick={onSwap}>
        <ArrowLeftRight aria-hidden="true" className="h-3.5 w-3.5" />
      </button>}
    </div>
  )
}
