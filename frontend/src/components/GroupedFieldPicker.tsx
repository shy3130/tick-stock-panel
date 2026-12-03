import { useMemo, useState } from 'react'
import { createPortal } from 'react-dom'
import { AnimatePresence, motion } from 'framer-motion'
import { Database, Search, SlidersHorizontal, X } from 'lucide-react'
import { useDialogBackdrop } from '@/lib/useDialogBackdrop'

export interface FieldPickerOption {
  id: string
  label: string
  sublabel?: string
  typeTag?: '数值' | '文本'
  kind?: 'ext' | 'builtin'
}

export interface FieldPickerGroup {
  key: string
  label: string
  badge?: string
  kind?: 'ext' | 'builtin'
  options: FieldPickerOption[]
}

export interface GroupedFieldPickerProps {
  selectedId: string
  selectedLabel: string
  selectedIsExt?: boolean
  groups: readonly FieldPickerGroup[]
  onSelect: (id: string) => void
  title?: string
  searchPlaceholder?: string
  triggerClassName?: string
}

/**
 * 通用分组字段选择器（搜索 + 分组居中弹窗）。
 * 策略列表「条件过滤」与策略设置/信号库「ConditionEditor」共用，保持一致的视觉层级与交互。
 */
export function GroupedFieldPicker({
  selectedId,
  selectedLabel,
  selectedIsExt = false,
  groups,
  onSelect,
  title = '选择字段',
  searchPlaceholder = '搜索扩展表或指标名，如 人气 / 概念 / 涨幅…',
  triggerClassName = 'min-w-[140px] max-w-[240px]',
}: GroupedFieldPickerProps) {
  const [open, setOpen] = useState(false)
  const [query, setQuery] = useState('')
  const backdrop = useDialogBackdrop(() => setOpen(false))

  const filteredGroups = useMemo(() => {
    const q = query.trim().toLowerCase()
    if (!q) return groups
    return groups
      .map(g => {
        const groupMatch = g.label.toLowerCase().includes(q)
        const opts = groupMatch
          ? g.options
          : g.options.filter(o =>
              o.label.toLowerCase().includes(q)
              || (o.sublabel?.toLowerCase().includes(q) ?? false)
              || o.id.toLowerCase().includes(q),
            )
        return { ...g, options: opts }
      })
      .filter(g => g.options.length > 0)
  }, [groups, query])

  return (
    <>
      <button
        type="button"
        data-field-picker-trigger="true"
        onClick={() => { setQuery(''); setOpen(true) }}
        title={selectedLabel}
        className={`inline-flex items-center gap-1.5 ${triggerClassName} h-7 px-2 rounded-btn bg-base border border-border text-[11px] text-foreground text-left hover:border-accent/50 transition-colors cursor-pointer`}
      >
        {selectedIsExt
          ? <Database className="h-3 w-3 shrink-0 text-accent" />
          : <SlidersHorizontal className="h-3 w-3 shrink-0 text-muted" />}
        <span className="truncate">{selectedLabel}</span>
      </button>
      {createPortal(
        <AnimatePresence>
          {open && (
            <motion.div
              initial={{ opacity: 0 }}
              animate={{ opacity: 1 }}
              exit={{ opacity: 0 }}
              className="fixed inset-0 z-[9999] flex items-center justify-center bg-black/50 backdrop-blur-sm p-4"
              {...backdrop}
            >
              <motion.div
                initial={{ opacity: 0, scale: 0.96, y: 8 }}
                animate={{ opacity: 1, scale: 1, y: 0 }}
                exit={{ opacity: 0, scale: 0.96, y: 8 }}
                transition={{ duration: 0.14, ease: [0.16, 1, 0.3, 1] }}
                className="w-full max-w-sm bg-surface border border-border/50 rounded-2xl shadow-2xl flex flex-col overflow-hidden max-h-[72vh]"
                onClick={e => e.stopPropagation()}
              >
                <div className="p-3 border-b border-border/50 space-y-2.5">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-medium text-foreground">{title}</span>
                    <button
                      type="button"
                      onClick={() => setOpen(false)}
                      aria-label="关闭字段选择"
                      className="rounded p-1 text-muted hover:bg-elevated hover:text-foreground transition-colors cursor-pointer"
                    >
                      <X className="h-3.5 w-3.5" />
                    </button>
                  </div>
                  <div className="flex items-center gap-2 px-2.5 h-8 rounded-btn bg-base border border-border">
                    <Search className="h-3.5 w-3.5 text-muted shrink-0" />
                    <input
                      autoFocus
                      value={query}
                      onChange={e => setQuery(e.target.value)}
                      placeholder={searchPlaceholder}
                      className="flex-1 bg-transparent text-xs text-foreground focus:outline-none"
                    />
                    {query && (
                      <button
                        type="button"
                        onClick={() => setQuery('')}
                        aria-label="清空搜索"
                        className="text-muted hover:text-foreground cursor-pointer"
                      >
                        <X className="h-3 w-3" />
                      </button>
                    )}
                  </div>
                </div>
                <div className="flex-1 overflow-y-auto p-2 space-y-1">
                  {filteredGroups.length > 0 ? filteredGroups.map(g => (
                    <div key={g.key} className="mb-1.5">
                      {g.label && (
                        <div className="flex items-center gap-1.5 px-2 py-1 text-[10px] font-medium text-muted/80">
                          {g.kind === 'ext' && <Database className="h-2.5 w-2.5 text-accent/80" />}
                          <span>{g.label}</span>
                          {g.badge && (
                            <span className="rounded bg-elevated px-1 py-px text-[9px] text-muted">{g.badge}</span>
                          )}
                        </div>
                      )}
                      {g.options.map(opt => {
                        const selected = opt.id === selectedId
                        return (
                          <button
                            key={opt.id}
                            type="button"
                            data-field-option-id={opt.id}
                            onClick={() => { onSelect(opt.id); setOpen(false) }}
                            className={`w-full flex items-center justify-between gap-2 text-left px-2.5 py-1.5 rounded text-xs transition-colors cursor-pointer ${
                              selected ? 'bg-accent/10 text-accent' : 'text-foreground/85 hover:bg-elevated'
                            }`}
                          >
                            <span data-field-option-label="true" className="truncate">{opt.label}</span>
                            <span className="flex items-center gap-1.5 shrink-0">
                              {opt.sublabel && <span className="text-[10px] font-mono text-muted/60">{opt.sublabel}</span>}
                              {opt.typeTag && <span className="text-[10px] text-muted/60">{opt.typeTag}</span>}
                            </span>
                          </button>
                        )
                      })}
                    </div>
                  )) : (
                    <div className="px-3 py-8 text-center text-xs text-muted">无匹配字段</div>
                  )}
                </div>
              </motion.div>
            </motion.div>
          )}
        </AnimatePresence>,
        document.body,
      )}
    </>
  )
}
