import { useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { Check, ChevronDown, Clock, Folder, Loader2, RefreshCw, Search, Sparkles, X } from 'lucide-react'
import { Modal } from './Modal'
import {
  selectableStrategies,
  strategyChoiceGroups,
  strategyOptionLabel,
  STRATEGY_SOURCE_BADGE_CLASSES,
  STRATEGY_SOURCE_LABELS,
  type StrategyChoice,
} from '@/lib/strategyLibrary'

export interface StrategyPickerItem extends StrategyChoice {
  source?: 'custom' | 'ai' | 'composite' | string
  description?: string | null
  tags?: string[] | null
  timeframes?: string[] | null
  execution_backend?: string | null
}

type SourceFilter = 'all' | 'custom' | 'ai' | 'composite'
type TimeframeFilter = 'all' | '1d' | '1m'

const SOURCE_FILTERS: { id: SourceFilter; label: string }[] = [
  { id: 'all', label: '全部' },
  { id: 'custom', label: '自定义' },
  { id: 'ai', label: 'AI' },
  { id: 'composite', label: '叠加' },
]

function isMinuteStrategy(item: StrategyPickerItem): boolean {
  return Boolean(item.timeframes?.includes('1m') || item.execution_backend === 'minute_filter')
}

function escapeRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

function HighlightText({ text, tokens }: { text: string; tokens: readonly string[] }) {
  if (!text || tokens.length === 0) return <>{text}</>
  const pattern = tokens.map(escapeRegExp).filter(Boolean).join('|')
  if (!pattern) return <>{text}</>
  const regex = new RegExp(`(${pattern})`, 'gi')
  const parts = text.split(regex)
  const lowerTokens = tokens.map(t => t.toLowerCase())
  return (
    <>
      {parts.map((part, idx) => (
        lowerTokens.includes(part.toLowerCase())
          ? <mark key={idx} className="rounded bg-accent/20 px-0.5 text-accent">{part}</mark>
          : <span key={idx}>{part}</span>
      ))}
    </>
  )
}

function matchesSearch(item: StrategyPickerItem, tokens: readonly string[]): boolean {
  if (tokens.length === 0) return true
  const sourceLabel = item.source ? (STRATEGY_SOURCE_LABELS[item.source] ?? item.source) : ''
  const timeframeText = isMinuteStrategy(item) ? '分钟 1m' : '日线 1d'
  const haystack = [
    item.name,
    item.id,
    item.description ?? '',
    item.library?.group_name ?? '',
    ...(item.tags ?? []),
    sourceLabel,
    timeframeText,
  ].join(' ').toLowerCase()
  return tokens.every(token => haystack.includes(token))
}

export interface StrategyPickerProps<T extends StrategyPickerItem = StrategyPickerItem> {
  strategies: readonly T[]
  value: string | null | undefined
  onChange: (id: string) => void
  /** card: 策略回测侧栏卡片触发器; input: 表单内单行输入框触发器 */
  variant?: 'card' | 'input'
  placeholder?: string
  ariaLabel?: string
  loading?: boolean
  error?: boolean
  onRetry?: () => void
  disabled?: boolean
  emptyText?: string
}

/**
 * 策略选择器 — 紧凑触发器 + 居中搜索/分组选择弹窗。
 * 解决侧栏胶囊按钮与原生 select 无法搜索、缺少描述和层次混乱的问题。
 */
export function StrategyPicker<T extends StrategyPickerItem = StrategyPickerItem>({
  strategies,
  value,
  onChange,
  variant = 'card',
  placeholder,
  ariaLabel = '选择策略',
  loading = false,
  error = false,
  onRetry,
  disabled = false,
  emptyText = '暂无可选策略',
}: StrategyPickerProps<T>) {
  const [open, setOpen] = useState(false)
  const [query, setQuery] = useState('')
  const [sourceFilter, setSourceFilter] = useState<SourceFilter>('all')
  const [timeframeFilter, setTimeframeFilter] = useState<TimeframeFilter>('all')
  const [libraryGroup, setLibraryGroup] = useState('all')
  const [activeIndex, setActiveIndex] = useState(0)

  const searchInputRef = useRef<HTMLInputElement>(null)
  const itemRefs = useRef<(HTMLButtonElement | null)[]>([])
  const prevOpenRef = useRef(false)
  const prevFilterKeyRef = useRef('')

  const selectedId = value ?? ''
  const selectedItem = useMemo(
    () => strategies.find(item => item.id === selectedId) ?? null,
    [strategies, selectedId],
  )

  const availableStrategies = useMemo(
    () => selectableStrategies(strategies, selectedId ? [selectedId] : []),
    [strategies, selectedId],
  )

  const libraryGroups = useMemo(
    () => strategyChoiceGroups(availableStrategies),
    [availableStrategies],
  )
  const hasNamedLibraryGroups = useMemo(
    () => libraryGroups.some(group => group.id !== ''),
    [libraryGroups],
  )
  const effectiveLibraryGroup = libraryGroup === 'all' || libraryGroups.some(group => group.id === libraryGroup)
    ? libraryGroup
    : 'all'

  const hasMinute = useMemo(() => availableStrategies.some(isMinuteStrategy), [availableStrategies])
  const hasDaily = useMemo(() => availableStrategies.some(item => !isMinuteStrategy(item)), [availableStrategies])
  const showTimeframeFilter = hasMinute && hasDaily

  const sourceCounts = useMemo(() => {
    const counts: Record<SourceFilter, number> = {
      all: availableStrategies.length,
      custom: 0,
      ai: 0,
      composite: 0,
    }
    for (const item of availableStrategies) {
      if (item.source === 'custom' || item.source === 'ai' || item.source === 'composite') {
        counts[item.source] += 1
      }
    }
    return counts
  }, [availableStrategies])

  const searchTokens = useMemo(
    () => query.trim().toLowerCase().split(/\s+/).filter(Boolean),
    [query],
  )

  const filteredStrategies = useMemo(() => {
    return availableStrategies.filter(item => {
      if (sourceFilter !== 'all' && item.source !== sourceFilter) return false
      if (timeframeFilter === '1m' && !isMinuteStrategy(item)) return false
      if (timeframeFilter === '1d' && isMinuteStrategy(item)) return false
      if (effectiveLibraryGroup !== 'all' && (item.library?.group ?? '') !== effectiveLibraryGroup) return false
      return matchesSearch(item, searchTokens)
    })
  }, [availableStrategies, sourceFilter, timeframeFilter, effectiveLibraryGroup, searchTokens])

  const showGroupedSections = hasNamedLibraryGroups && effectiveLibraryGroup === 'all' && searchTokens.length === 0
  const groupedSections = useMemo(
    () => showGroupedSections ? strategyChoiceGroups(filteredStrategies) : [],
    [showGroupedSections, filteredStrategies],
  )

  const flatItems = useMemo(
    () => showGroupedSections ? groupedSections.flatMap(group => group.items) : filteredStrategies,
    [showGroupedSections, groupedSections, filteredStrategies],
  )

  const openPicker = () => {
    if (disabled) return
    setQuery('')
    setSourceFilter('all')
    setTimeframeFilter('all')
    setLibraryGroup('all')
    setOpen(true)
  }

  const filterKey = `${query}|${sourceFilter}|${timeframeFilter}|${effectiveLibraryGroup}`

  useEffect(() => {
    const justOpened = open && !prevOpenRef.current
    const filterChanged = filterKey !== prevFilterKeyRef.current
    prevOpenRef.current = open
    prevFilterKeyRef.current = filterKey
    if (!open) return

    if (flatItems.length === 0) {
      setActiveIndex(-1)
      return
    }
    if (justOpened) {
      const idx = flatItems.findIndex(item => item.id === selectedId)
      setActiveIndex(idx >= 0 ? idx : 0)
      return
    }
    if (filterChanged) {
      setActiveIndex(0)
      return
    }
    setActiveIndex(prev => (prev >= 0 && prev < flatItems.length ? prev : 0))
  }, [open, filterKey, flatItems, selectedId])

  useEffect(() => {
    if (!open || activeIndex < 0) return
    itemRefs.current[activeIndex]?.scrollIntoView?.({ block: 'nearest' })
  }, [open, activeIndex])

  const selectItem = (id: string) => {
    onChange(id)
    setOpen(false)
  }

  const handleModalKeyDown = (event: React.KeyboardEvent) => {
    if (flatItems.length === 0) return
    if (event.key === 'ArrowDown') {
      event.preventDefault()
      setActiveIndex(prev => (prev + 1) % flatItems.length)
    } else if (event.key === 'ArrowUp') {
      event.preventDefault()
      setActiveIndex(prev => (prev - 1 + flatItems.length) % flatItems.length)
    } else if (event.key === 'Enter') {
      // 仅在搜索框聚焦或未聚焦到特定筛选按钮时直接选定高亮项
      const target = event.target as HTMLElement | null
      const isControlButton = target?.tagName === 'BUTTON' && !target.dataset.strategyOption
      if (!isControlButton && activeIndex >= 0 && activeIndex < flatItems.length) {
        event.preventDefault()
        selectItem(flatItems[activeIndex].id)
      }
    }
  }

  const hasActiveFilter = query.trim() !== '' || sourceFilter !== 'all' || timeframeFilter !== 'all' || effectiveLibraryGroup !== 'all'
  const resetFilters = () => {
    setQuery('')
    setSourceFilter('all')
    setTimeframeFilter('all')
    setLibraryGroup('all')
    searchInputRef.current?.focus()
  }

  const triggerPlaceholder = placeholder ?? (variant === 'input' ? '选择策略…' : '点击搜索并选择策略…')

  const renderTrigger = () => {
    if (variant === 'input') {
      return (
        <button
          type="button"
          aria-label={ariaLabel}
          aria-haspopup="dialog"
          aria-expanded={open}
          disabled={disabled}
          onClick={openPicker}
          className="flex min-h-[34px] w-full items-center justify-between gap-2 rounded-input border border-border bg-surface px-2.5 py-1.5 text-left text-xs transition-colors hover:border-accent/50 focus:border-accent focus:outline-none disabled:cursor-not-allowed disabled:opacity-50"
        >
          {loading && !selectedItem ? (
            <span className="flex items-center gap-1.5 text-muted">
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
              <span>加载策略…</span>
            </span>
          ) : selectedItem ? (
            <span className="flex min-w-0 flex-1 items-center gap-1.5">
              <span className="truncate font-medium text-foreground" title={strategyOptionLabel(selectedItem)}>
                {strategyOptionLabel(selectedItem)}
              </span>
              {isMinuteStrategy(selectedItem) && (
                <span className="shrink-0 rounded border border-sky-500/30 bg-sky-500/10 px-1 py-px text-[9px] text-sky-400">
                  分钟
                </span>
              )}
              {selectedItem.source && STRATEGY_SOURCE_LABELS[selectedItem.source] && (
                <span className={`shrink-0 rounded border px-1 py-px text-[9px] ${STRATEGY_SOURCE_BADGE_CLASSES[selectedItem.source] ?? ''}`}>
                  {STRATEGY_SOURCE_LABELS[selectedItem.source]}
                </span>
              )}
            </span>
          ) : (
            <span className="truncate text-muted">{triggerPlaceholder}</span>
          )}
          <ChevronDown className="h-3.5 w-3.5 shrink-0 text-muted" />
        </button>
      )
    }

    return (
      <div className="space-y-1.5">
        <button
          type="button"
          aria-label={ariaLabel}
          aria-haspopup="dialog"
          aria-expanded={open}
          disabled={disabled}
          onClick={openPicker}
          className={`group w-full rounded-btn border px-2.5 py-2 text-left transition-colors focus:outline-none focus-visible:border-accent disabled:cursor-not-allowed disabled:opacity-55 ${
            selectedItem
              ? 'border-border bg-surface hover:border-accent/45 hover:bg-elevated/50'
              : 'border-dashed border-accent/40 bg-accent/5 hover:border-accent hover:bg-accent/10'
          }`}
        >
          {loading && !selectedItem ? (
            <div className="flex items-center gap-2 py-0.5 text-xs text-muted">
              <Loader2 className="h-3.5 w-3.5 animate-spin text-accent" />
              <span>加载策略列表…</span>
            </div>
          ) : selectedItem ? (
            <>
              <div className="flex items-center justify-between gap-2">
                <span className="min-w-0 truncate text-xs font-semibold text-foreground" title={strategyOptionLabel(selectedItem)}>
                  {strategyOptionLabel(selectedItem)}
                </span>
                <span className="inline-flex shrink-0 items-center gap-1 rounded bg-elevated/80 px-1.5 py-0.5 text-[10px] font-medium text-secondary transition-colors group-hover:bg-accent/15 group-hover:text-accent">
                  <Search className="h-2.5 w-2.5" />
                  <span>切换</span>
                </span>
              </div>
              <div className="mt-1.5 flex flex-wrap items-center gap-1">
                {selectedItem.source && STRATEGY_SOURCE_LABELS[selectedItem.source] && (
                  <span className={`rounded border px-1.5 py-px text-[9px] font-medium ${STRATEGY_SOURCE_BADGE_CLASSES[selectedItem.source] ?? ''}`}>
                    {STRATEGY_SOURCE_LABELS[selectedItem.source]}
                  </span>
                )}
                {isMinuteStrategy(selectedItem) && (
                  <span className="inline-flex items-center gap-0.5 rounded border border-sky-500/30 bg-sky-500/10 px-1.5 py-px text-[9px] text-sky-400">
                    <Clock className="h-2.5 w-2.5" />
                    分钟
                  </span>
                )}
                {selectedItem.library?.group_name && (
                  <span className="inline-flex items-center gap-0.5 rounded border border-border/80 bg-base/60 px-1.5 py-px text-[9px] text-secondary">
                    <Folder className="h-2.5 w-2.5 text-muted" />
                    {selectedItem.library.group_name}
                  </span>
                )}
                {!selectedItem.description && (
                  <span className="truncate font-mono text-[9px] text-muted">{selectedItem.id}</span>
                )}
              </div>
              {selectedItem.description && (
                <p className="mt-1 line-clamp-1 text-[10px] leading-4 text-muted" title={selectedItem.description}>
                  {selectedItem.description}
                </p>
              )}
            </>
          ) : (
            <div className="flex items-center justify-between gap-2 py-0.5">
              <div className="flex min-w-0 items-center gap-2">
                <Search className="h-3.5 w-3.5 shrink-0 text-accent" />
                <div className="min-w-0">
                  <div className="truncate text-xs font-medium text-foreground">{triggerPlaceholder}</div>
                  {availableStrategies.length > 0 && (
                    <div className="text-[10px] text-muted">共 {availableStrategies.length} 个可用策略，支持关键词搜索</div>
                  )}
                </div>
              </div>
              <ChevronDown className="h-3.5 w-3.5 shrink-0 text-muted group-hover:text-accent" />
            </div>
          )}
        </button>
        {error && (
          <div className="flex items-center justify-between rounded-btn border border-danger/30 bg-danger/10 px-2.5 py-1.5 text-[11px] text-danger">
            <span>策略列表加载失败</span>
            {onRetry && (
              <button type="button" onClick={onRetry} className="inline-flex items-center gap-1 underline">
                <RefreshCw className="h-3 w-3" />
                重试
              </button>
            )}
          </div>
        )}
      </div>
    )
  }

  let runningFlatIndex = 0

  const renderStrategyRow = (item: T) => {
    const idx = runningFlatIndex++
    const isSelected = item.id === selectedId
    const isActive = idx === activeIndex
    const isMinute = isMinuteStrategy(item)
    const idOrTagMatched = searchTokens.length > 0 && (
      searchTokens.some(t => item.id.toLowerCase().includes(t))
      || (item.tags ?? []).some(tag => searchTokens.some(t => tag.toLowerCase().includes(t)))
    )

    return (
      <button
        key={item.id}
        ref={el => { itemRefs.current[idx] = el }}
        type="button"
        role="option"
        aria-selected={isSelected}
        data-strategy-option={item.id}
        onMouseEnter={() => setActiveIndex(idx)}
        onClick={() => selectItem(item.id)}
        className={`flex w-full items-start justify-between gap-3 rounded-btn border px-3 py-2 text-left transition-colors ${
          isSelected
            ? 'border-accent/50 bg-accent/10'
            : isActive
              ? 'border-accent/35 bg-elevated/80'
              : 'border-transparent hover:bg-elevated/60'
        }`}
      >
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className={`truncate text-xs font-medium ${isSelected ? 'text-accent' : 'text-foreground'}`}>
              <HighlightText text={strategyOptionLabel(item)} tokens={searchTokens} />
            </span>
            {item.source && STRATEGY_SOURCE_LABELS[item.source] && (
              <span className={`shrink-0 rounded border px-1.5 py-px text-[9px] font-medium ${STRATEGY_SOURCE_BADGE_CLASSES[item.source] ?? ''}`}>
                {STRATEGY_SOURCE_LABELS[item.source]}
              </span>
            )}
            {isMinute && (
              <span className="inline-flex shrink-0 items-center gap-0.5 rounded border border-sky-500/30 bg-sky-500/10 px-1.5 py-px text-[9px] text-sky-400">
                <Clock className="h-2.5 w-2.5" />
                分钟
              </span>
            )}
            {!showGroupedSections && item.library?.group_name && (
              <span className="inline-flex shrink-0 items-center gap-0.5 rounded border border-border/70 bg-base/70 px-1.5 py-px text-[9px] text-secondary">
                <Folder className="h-2.5 w-2.5 text-muted" />
                <HighlightText text={item.library.group_name} tokens={searchTokens} />
              </span>
            )}
          </div>
          {(item.description || idOrTagMatched) && (
            <div className="mt-1 flex items-center gap-2 text-[11px] leading-4 text-muted">
              {item.description && (
                <span className="min-w-0 truncate">
                  <HighlightText text={item.description} tokens={searchTokens} />
                </span>
              )}
              {idOrTagMatched && (
                <span className="shrink-0 font-mono text-[10px] text-secondary/80">
                  <HighlightText text={item.id} tokens={searchTokens} />
                </span>
              )}
            </div>
          )}
        </div>
        <div className="flex shrink-0 items-center gap-1.5 pt-0.5">
          {isSelected ? (
            <span className="inline-flex items-center gap-1 rounded-full bg-accent/15 px-2 py-0.5 text-[10px] font-medium text-accent">
              <Check className="h-3 w-3" />
              当前
            </span>
          ) : isActive ? (
            <span className="hidden rounded border border-border/80 bg-base px-1.5 py-px text-[10px] text-muted sm:inline">
              Enter
            </span>
          ) : null}
        </div>
      </button>
    )
  }

  return (
    <>
      {renderTrigger()}
      {open && createPortal(
        <Modal
          onClose={() => setOpen(false)}
          ariaLabel="选择策略"
          initialFocusRef={searchInputRef}
          overlayClassName="fixed inset-0 z-[60] flex items-center justify-center bg-black/55 p-3 backdrop-blur-sm sm:p-4"
          panelClassName="flex max-h-[82vh] w-[94vw] max-w-xl flex-col overflow-hidden rounded-2xl border border-border/70 bg-surface shadow-2xl"
        >
          <div className="flex min-h-0 flex-1 flex-col" onKeyDown={handleModalKeyDown}>
            {/* 头部：标题 + 搜索框 */}
            <div className="space-y-2.5 border-b border-border/60 px-4 pb-3 pt-3.5">
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <Sparkles className="h-4 w-4 text-accent" />
                  <h2 className="text-sm font-semibold text-foreground">选择策略</h2>
                  <span className="rounded-full bg-elevated px-2 py-0.5 text-[10px] tabular-nums text-muted">
                    {availableStrategies.length} 个
                  </span>
                </div>
                <button
                  type="button"
                  aria-label="关闭策略选择"
                  onClick={() => setOpen(false)}
                  className="rounded-btn p-1 text-muted transition-colors hover:bg-elevated hover:text-foreground"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>

              <div className="flex h-9 items-center gap-2 rounded-input border border-border bg-base px-3 focus-within:border-accent">
                <Search className="h-4 w-4 shrink-0 text-muted" />
                <input
                  ref={searchInputRef}
                  type="text"
                  aria-label="搜索策略"
                  value={query}
                  onChange={e => setQuery(e.target.value)}
                  placeholder="搜索策略名称、简介、分组、标签或 ID…"
                  className="min-w-0 flex-1 bg-transparent text-xs text-foreground placeholder:text-muted focus:outline-none"
                />
                {query && (
                  <button
                    type="button"
                    aria-label="清空搜索"
                    onClick={() => { setQuery(''); searchInputRef.current?.focus() }}
                    className="rounded p-0.5 text-muted hover:text-foreground"
                  >
                    <X className="h-3.5 w-3.5" />
                  </button>
                )}
              </div>

              {/* 筛选行：来源 + 周期 */}
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-1" role="tablist" aria-label="策略来源">
                  {SOURCE_FILTERS.map(tab => {
                    const count = sourceCounts[tab.id]
                    if (tab.id !== 'all' && count === 0) return null
                    const active = sourceFilter === tab.id
                    return (
                      <button
                        key={tab.id}
                        type="button"
                        role="tab"
                        aria-selected={active}
                        onClick={() => setSourceFilter(tab.id)}
                        className={`rounded-btn px-2 py-1 text-[11px] font-medium transition-colors ${
                          active
                            ? 'bg-accent/15 text-accent'
                            : 'text-secondary hover:bg-elevated hover:text-foreground'
                        }`}
                      >
                        {tab.label}
                        <span className="ml-1 tabular-nums text-[10px] opacity-70">{count}</span>
                      </button>
                    )
                  })}
                </div>

                {showTimeframeFilter && (
                  <div className="inline-flex items-center rounded-btn border border-border/70 bg-base/60 p-0.5" role="group" aria-label="策略周期">
                    {([
                      ['all', '全周期'],
                      ['1d', '日线'],
                      ['1m', '分钟'],
                    ] as const).map(([id, label]) => (
                      <button
                        key={id}
                        type="button"
                        onClick={() => setTimeframeFilter(id)}
                        className={`rounded-[5px] px-2 py-0.5 text-[10px] font-medium transition-colors ${
                          timeframeFilter === id
                            ? 'bg-accent text-white'
                            : 'text-muted hover:text-foreground'
                        }`}
                      >
                        {label}
                      </button>
                    ))}
                  </div>
                )}
              </div>

              {/* 自定义分组过滤（仅当存在自定义分组时显示） */}
              {hasNamedLibraryGroups && (
                <div className="flex flex-wrap items-center gap-1" role="tablist" aria-label="策略分组">
                  <button
                    type="button"
                    role="tab"
                    aria-selected={effectiveLibraryGroup === 'all'}
                    onClick={() => setLibraryGroup('all')}
                    className={`rounded-full border px-2.5 py-0.5 text-[11px] transition-colors ${
                      effectiveLibraryGroup === 'all'
                        ? 'border-accent/40 bg-accent/12 font-medium text-accent'
                        : 'border-border/70 bg-base/50 text-secondary hover:border-accent/30 hover:text-foreground'
                    }`}
                  >
                    全部分组
                  </button>
                  {libraryGroups.map(group => {
                    const active = effectiveLibraryGroup === group.id
                    return (
                      <button
                        key={group.id || '__ungrouped__'}
                        type="button"
                        role="tab"
                        aria-selected={active}
                        onClick={() => setLibraryGroup(group.id)}
                        className={`inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 text-[11px] transition-colors ${
                          active
                            ? 'border-accent/40 bg-accent/12 font-medium text-accent'
                            : 'border-border/70 bg-base/50 text-secondary hover:border-accent/30 hover:text-foreground'
                        }`}
                      >
                        <span>{group.name}</span>
                        <span className="tabular-nums text-[10px] opacity-70">{group.items.length}</span>
                      </button>
                    )
                  })}
                </div>
              )}
            </div>

            {/* 策略列表 */}
            <div className="min-h-0 flex-1 overflow-y-auto p-2.5" role="listbox" aria-label="策略列表">
              {loading && availableStrategies.length === 0 ? (
                <div className="flex items-center justify-center gap-2 py-12 text-xs text-muted">
                  <Loader2 className="h-4 w-4 animate-spin text-accent" />
                  <span>正在加载策略列表…</span>
                </div>
              ) : flatItems.length === 0 ? (
                <div className="py-10 text-center">
                  <p className="text-xs text-muted">
                    {availableStrategies.length === 0 ? emptyText : '没有符合当前搜索或筛选条件的策略'}
                  </p>
                  {hasActiveFilter && availableStrategies.length > 0 && (
                    <button
                      type="button"
                      onClick={resetFilters}
                      className="mt-2 rounded-btn border border-border bg-base px-2.5 py-1 text-[11px] text-secondary hover:border-accent/40 hover:text-accent"
                    >
                      清空搜索与筛选
                    </button>
                  )}
                </div>
              ) : showGroupedSections ? (
                <div className="space-y-3">
                  {groupedSections.map(group => (
                    <div key={group.id || '__ungrouped__'} className="space-y-1">
                      <div className="flex items-center gap-1.5 px-2 py-0.5 text-[10px] font-medium text-muted">
                        <Folder className="h-3 w-3" />
                        <span>{group.name}</span>
                        <span className="tabular-nums opacity-70">({group.items.length})</span>
                      </div>
                      <div className="space-y-0.5">
                        {group.items.map(renderStrategyRow)}
                      </div>
                    </div>
                  ))}
                </div>
              ) : (
                <div className="space-y-0.5">
                  {flatItems.map(renderStrategyRow)}
                </div>
              )}
            </div>

            {/* 底部状态与快捷键提示 */}
            <div className="flex items-center justify-between border-t border-border/60 bg-base/40 px-4 py-2 text-[10px] text-muted">
              <span className="tabular-nums">
                {hasActiveFilter
                  ? `匹配 ${flatItems.length} / ${availableStrategies.length} 个策略`
                  : `共 ${availableStrategies.length} 个策略`}
              </span>
              <span className="hidden sm:inline">↑↓ 移动 · Enter 选定 · Esc 关闭</span>
            </div>
          </div>
        </Modal>,
        document.body,
      )}
    </>
  )
}
