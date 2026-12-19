import { useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { DndContext, KeyboardSensor, PointerSensor, closestCenter, useSensor, useSensors, type DragEndEvent } from '@dnd-kit/core'
import { SortableContext, arrayMove, sortableKeyboardCoordinates, useSortable, verticalListSortingStrategy } from '@dnd-kit/sortable'
import { CSS } from '@dnd-kit/utilities'
import { Reorder, useDragControls } from 'framer-motion'
import { Archive, ArchiveRestore, ArrowDown, ArrowUp, ChevronDown, FolderOpen, GripVertical, Layers, ListOrdered, Loader2, Plus, Search, Settings2, Trash2, X } from 'lucide-react'
import { Modal } from '@/components/Modal'
import { toast } from '@/components/Toast'
import { api, type StrategyDetail, type StrategyPoolGroup } from '@/lib/api'
import { cn } from '@/lib/cn'
import { storage } from '@/lib/storage'
import type { StrategyPool } from '@/lib/useStrategyPool'
import './StrategyPoolDialog.css'

interface EmptyGroupDisplay {
  visible: ReadonlySet<string>
  onChange: (id: string, visible: boolean) => void
}

interface Props {
  pool: StrategyPool
  emptyGroups: EmptyGroupDisplay
  /** 新加入池的策略 ID (勾选/批量加入时回调, 页面决定是否立即扫描) */
  onAdded?: (ids: string[]) => void
  onClose: () => void
}

const SOURCE_LABEL: Record<string, string> = { ai: 'AI', composite: '叠加' }
const SOURCE_CLS: Record<string, string> = { ai: 'border-purple-500/25 text-purple-400', composite: 'border-teal-500/25 text-teal-500' }
const SELECT_CLS = 'h-9 min-w-0 rounded-btn border border-border bg-base px-2 text-xs text-secondary focus:border-accent focus:outline-none'
type SourceTab = 'all' | 'custom' | 'ai' | 'composite'
const TABS: { id: SourceTab; label: string }[] = [{ id: 'all', label: '全部' }, { id: 'custom', label: '自定义' }, { id: 'ai', label: 'AI' }, { id: 'composite', label: '叠加' }]

/** 策略池排序 (视图偏好, 本地持久化); default = 后端目录顺序 */
type LibrarySort = 'default' | 'added_desc' | 'added_asc' | 'name_asc' | 'name_desc'
const SORT_OPTIONS: { id: LibrarySort; label: string }[] = [
  { id: 'default', label: '默认排序' },
  { id: 'added_desc', label: '加入时间 新→旧' },
  { id: 'added_asc', label: '加入时间 旧→新' },
  { id: 'name_asc', label: '名称 A→Z' },
  { id: 'name_desc', label: '名称 Z→A' },
]

function loadLibrarySort(): LibrarySort {
  const saved = storage.screenerPoolSort.get('default')
  return SORT_OPTIONS.some(option => option.id === saved) ? saved as LibrarySort : 'default'
}

/** ISO 秒级时间 → 「MM-DD HH:mm」短显示 */
function fmtTime(iso: string | null | undefined): string {
  if (!iso) return ''
  return iso.length >= 16 ? `${iso.slice(5, 10)} ${iso.slice(11, 16)}` : iso
}

// ── 已选策略行 (纯顺序管理: 拖拽/上下移/移出; 分组与归档在左侧库管理) ──

function SelectedRow({ id, label, strategy, addedAt, groupName, index, count, disabled, resolved, onMove, onRemove, onLocate }: {
  id: string; label: string; strategy?: StrategyDetail; addedAt: string; groupName?: string
  index: number; count: number; disabled: boolean; resolved: boolean
  onLocate?: (id: string) => void; onMove: (from: number, offset: number) => void; onRemove: (id: string) => void
}) {
  const controls = useDragControls()
  const valid = strategy && !strategy.research_only
  return <Reorder.Item value={id} dragListener={false} dragControls={controls} data-strategy-id={id} tabIndex={-1}
    className={cn('flex items-center gap-1 rounded-btn px-1.5 py-2 focus:bg-accent/10 focus:outline-none', valid || !resolved ? 'hover:bg-elevated/60' : 'bg-danger/5')}
    whileDrag={{ zIndex: 1, boxShadow: '0 4px 12px rgba(0,0,0,.2)' }}>
    {!onLocate && <span onPointerDown={event => { if (!disabled) controls.start(event) }} title="拖动排序，也可使用右侧上下移动按钮" className="inline-flex h-8 w-5 shrink-0 touch-none select-none cursor-grab items-center justify-center text-muted active:cursor-grabbing"><GripVertical className="h-4 w-4" /></span>}
    <span className="w-5 shrink-0 text-center text-[11px] tabular-nums text-muted">{index + 1}</span>
    <div className="min-w-0 flex-1">
      <p className="truncate text-[13px] font-medium text-foreground" title={label}>{label}</p>
      <div className="mt-0.5 flex items-center gap-1.5 text-[11px] leading-4 text-muted">
        {groupName && <span className="max-w-[55%] shrink-0 truncate text-secondary" title={groupName}>{groupName}</span>}
        <span className="truncate" title={`${id}${addedAt ? ` · 加入于 ${addedAt}` : ''}`}>{id}</span>
      </div>
      {!valid && resolved && <p className="mt-1 text-[10px] text-danger">失效策略 · 已删除或尚未发布</p>}
    </div>
    <div className="flex shrink-0 items-center gap-0.5">
      {onLocate ? <button type="button" onClick={() => onLocate(id)} className="px-2 py-1 text-xs text-accent">定位</button> : <>
      <button type="button" aria-label={`上移：${label}`} title="上移" disabled={disabled || index === 0} onClick={() => onMove(index, -1)} className="inline-flex h-7 w-7 items-center justify-center rounded text-muted hover:bg-elevated hover:text-accent disabled:opacity-25"><ArrowUp className="h-3.5 w-3.5" /></button>
      <button type="button" aria-label={`下移：${label}`} title="下移" disabled={disabled || index === count - 1} onClick={() => onMove(index, 1)} className="inline-flex h-7 w-7 items-center justify-center rounded text-muted hover:bg-elevated hover:text-accent disabled:opacity-25"><ArrowDown className="h-3.5 w-3.5" /></button>
      </>}
      <button type="button" aria-label={`移出策略池：${label}`} title="移出策略池，不删除策略" disabled={disabled} onClick={() => onRemove(id)} className="inline-flex h-7 w-7 items-center justify-center rounded text-muted hover:bg-danger/10 hover:text-danger disabled:opacity-25"><X className="h-3.5 w-3.5" /></button>
    </div>
  </Reorder.Item>
}

/** 档案库行: 恢复回库 (不回池) / 移出记录 */
function ArchivedRow({ strategy, addedAt, archivedAt, groupName, disabled, onRestore, onDiscard }: {
  strategy: StrategyDetail; addedAt: string; archivedAt: string; groupName?: string
  disabled: boolean; onRestore: (id: string) => void; onDiscard: (id: string) => void
}) {
  return <div className="flex items-center gap-3 rounded-btn px-3 py-2.5 hover:bg-elevated/60">
    <Archive className="h-3.5 w-3.5 shrink-0 text-muted/70" />
    <div className="min-w-0 flex-1">
      <div className="flex items-center gap-1.5">
        <p className="truncate text-xs text-secondary" title={strategy.name}>{strategy.name}</p>
        {groupName && <span className="max-w-24 shrink-0 truncate rounded border border-border px-1 text-[9px] text-muted" title={groupName}>{groupName}</span>}
      </div>
      <p className="mt-1 truncate text-[10px] text-muted">
        归档于 {archivedAt || '—'}{addedAt && ` · 加入于 ${addedAt}`} · {strategy.id}
      </p>
    </div>
    <div className="flex shrink-0 items-center gap-1">
      <button type="button" disabled={disabled} onClick={() => onRestore(strategy.id)} title="恢复到策略库 (需重新勾选入池)"
        className="inline-flex h-7 items-center gap-1 rounded border border-accent/30 px-2 text-[10px] text-accent transition-colors hover:bg-accent/10">
        <ArchiveRestore className="h-3 w-3" />恢复
      </button>
      <button type="button" aria-label={`移出档案库：${strategy.name}`} disabled={disabled} onClick={() => onDiscard(strategy.id)}
        title="移出档案库记录 (策略本身不受影响)"
        className="inline-flex h-7 w-7 items-center justify-center rounded text-muted hover:bg-danger/10 hover:text-danger">
        <X className="h-3.5 w-3.5" />
      </button>
    </div>
  </div>
}

function EmptyGroupCheckbox({ id, name, emptyGroups, disabled, compact }: {
  id: string; name: string; emptyGroups: EmptyGroupDisplay; disabled: boolean; compact?: boolean
}) {
  return <label title="没有已选策略时也在策略页显示此分组"
    className={cn('inline-flex shrink-0 cursor-pointer items-center gap-1 text-[11px]', compact ? 'h-10 pl-2 pr-[11px]' : 'self-start py-0.5',
      emptyGroups.visible.has(id) ? 'text-accent' : 'text-secondary')}>
    {compact ? '显示' : '空组也显示'}
    <input type="checkbox" aria-label={`在策略页显示空分组：${name}`} disabled={disabled}
      checked={emptyGroups.visible.has(id)} onChange={event => emptyGroups.onChange(id, event.target.checked)}
      className="h-3.5 w-3.5 cursor-pointer accent-accent disabled:cursor-not-allowed disabled:opacity-40" />
  </label>
}

/** 分组管理弹窗: 新建/重命名/排序/删除 (即时生效; 删除分组不删除组内策略)。 */
function GroupsManagerModal({ groups, emptyGroups, active, onClose, onCreate, onRename, onReorder, onDelete }: {
  groups: StrategyPoolGroup[]; active: boolean; onClose: () => void
  emptyGroups: EmptyGroupDisplay
  onCreate: (name: string) => Promise<unknown>
  onRename: (groupId: string, name: string) => Promise<unknown>
  onReorder: (orderedIds: string[]) => Promise<unknown>
  onDelete: (groupId: string) => Promise<unknown>
}) {
  const [name, setName] = useState('')
  const [busy, setBusy] = useState(false)
  const [renamingId, setRenamingId] = useState<string | null>(null)
  const [renameDraft, setRenameDraft] = useState('')
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null)
  const guard = async (op: () => Promise<unknown>) => {
    setBusy(true)
    try { await op() } catch (error) { toast(`分组操作失败：${error instanceof Error ? error.message : '请重试'}`, 'error') } finally { setBusy(false) }
  }
  const submitCreate = () => {
    const trimmed = name.trim()
    if (!trimmed) return
    void guard(async () => { await onCreate(trimmed); setName('') })
  }
  const submitRename = (groupId: string) => {
    const trimmed = renameDraft.trim()
    if (!trimmed) return
    void guard(async () => { await onRename(groupId, trimmed); setRenamingId(null) })
  }
  const submitDelete = (groupId: string) => {
    void guard(async () => {
      await onDelete(groupId)
      if (emptyGroups.visible.has(groupId)) emptyGroups.onChange(groupId, false)
      setConfirmDeleteId(null)
    })
  }
  const move = (index: number, offset: number) => {
    const next = [...groups]
    const to = index + offset
    if (to < 0 || to >= next.length) return
    ;[next[index], next[to]] = [next[to], next[index]]
    void guard(() => onReorder(next.map(g => g.id)))
  }
  return <Modal ariaLabel="管理策略分组" active={active} onClose={onClose}
    panelClassName="flex max-h-[80%] w-[92%] max-w-md flex-col overflow-hidden rounded-card border border-border bg-surface shadow-2xl">
    <header className="flex items-center justify-between border-b border-border px-4 py-3">
      <h3 className="text-sm font-semibold text-foreground">管理分组</h3>
      <button type="button" aria-label="关闭" onClick={onClose} className="rounded p-1 text-muted hover:bg-elevated hover:text-foreground"><X className="h-4 w-4" /></button>
    </header>
    <div className="flex gap-2 border-b border-border px-4 py-3">
      <input value={name} onChange={event => setName(event.target.value)} maxLength={24} placeholder="新分组名称" aria-label="新分组名称"
        onKeyDown={event => { if (event.key === 'Enter') submitCreate() }}
        className="h-8 min-w-0 flex-1 rounded-input border border-border bg-base px-2.5 text-xs focus:border-accent focus:outline-none" />
      <button type="button" onClick={submitCreate} disabled={busy || !name.trim()}
        className="inline-flex h-8 shrink-0 items-center gap-1 rounded-btn border border-accent/40 px-2.5 text-xs text-accent hover:bg-accent/10 disabled:opacity-40">
        <Plus className="h-3.5 w-3.5" />新建
      </button>
    </div>
    <div className="min-h-0 flex-1 space-y-1.5 overflow-y-auto px-4 py-3">
      {groups.length === 0 && <p className="py-6 text-center text-xs text-muted">暂无分组。新建后可在策略池里把策略归入分组。</p>}
      {groups.map((group, index) => (
        <div key={group.id} className="flex items-center gap-2 rounded-btn border border-border bg-base/40 px-2.5 py-2">
          {renamingId === group.id ? (
            <>
              <input value={renameDraft} onChange={event => setRenameDraft(event.target.value)} maxLength={24} autoFocus aria-label="分组名称"
                onKeyDown={event => { if (event.key === 'Enter') submitRename(group.id); if (event.key === 'Escape') setRenamingId(null) }}
                className="h-7 min-w-0 flex-1 rounded border border-border bg-base px-2 text-xs focus:border-accent focus:outline-none" />
              <button type="button" onClick={() => submitRename(group.id)} disabled={busy} className="text-[11px] text-accent disabled:opacity-40">保存</button>
              <button type="button" onClick={() => setRenamingId(null)} className="text-[11px] text-muted">取消</button>
            </>
          ) : (
            <>
              <div className="flex min-w-0 flex-1 flex-col gap-1">
                <span className="break-words text-xs font-medium text-foreground">{group.name}</span>
                <EmptyGroupCheckbox id={group.id} name={group.name} emptyGroups={emptyGroups} disabled={busy} />
              </div>
              <button type="button" aria-label={`上移分组：${group.name}`} disabled={busy || index === 0} onClick={() => move(index, -1)} title="上移" className="inline-flex h-7 w-7 items-center justify-center rounded text-muted hover:bg-elevated hover:text-accent disabled:opacity-25"><ArrowUp className="h-3 w-3" /></button>
              <button type="button" aria-label={`下移分组：${group.name}`} disabled={busy || index === groups.length - 1} onClick={() => move(index, 1)} title="下移" className="inline-flex h-7 w-7 items-center justify-center rounded text-muted hover:bg-elevated hover:text-accent disabled:opacity-25"><ArrowDown className="h-3 w-3" /></button>
              <button type="button" onClick={() => { setRenamingId(group.id); setRenameDraft(group.name) }} title="重命名" className="rounded px-1.5 py-1 text-[11px] text-secondary hover:text-accent">改名</button>
              {confirmDeleteId === group.id ? (
                <button type="button" disabled={busy} onClick={() => submitDelete(group.id)}
                  className="rounded border border-danger/40 bg-danger/10 px-1.5 py-1 text-[11px] text-danger disabled:opacity-40">确认删除</button>
              ) : (
                <button type="button" onClick={() => setConfirmDeleteId(group.id)} title="删除分组 (组内策略保留, 转为未分组)"
                  className="rounded p-1 text-muted hover:bg-danger/10 hover:text-danger"><Trash2 className="h-3 w-3" /></button>
              )}
            </>
          )}
        </div>
      ))}
    </div>
    <footer className="border-t border-border px-4 py-2.5">
      <p className="text-[11px] text-muted">删除分组不会移除组内策略，策略会转为「未分组」。</p>
    </footer>
  </Modal>
}

function SearchBox({ label, placeholder, value, onChange }: {
  label: string; placeholder?: string; value: string; onChange: (value: string) => void
}) {
  const input = useRef<HTMLInputElement>(null)
  return <div className="relative min-w-0">
    <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted" />
    <input ref={input} aria-label={label} placeholder={placeholder ?? label} value={value}
      onChange={event => onChange(event.target.value)}
      className="h-9 w-full rounded-btn border border-border bg-base pl-8 pr-7 text-xs placeholder:text-muted focus:border-accent focus:outline-none" />
    {value && <button type="button" aria-label={`清除${label}`} onClick={() => { onChange(''); input.current?.focus() }}
      className="absolute inset-y-0 right-0 grid w-8 place-items-center text-muted hover:text-foreground">
      <X className="h-3.5 w-3.5" />
    </button>}
  </div>
}

function SortableGroup({ group, disabled, children }: {
  group: StrategyPoolGroup; disabled: boolean; children: ReactNode
}) {
  const { setNodeRef, setActivatorNodeRef, listeners, attributes, transform, transition, isDragging } =
    useSortable({ id: group.id, disabled })
  return <div ref={setNodeRef} style={{ transform: CSS.Translate.toString(transform), transition }}
    className={cn('relative flex min-w-0 items-center rounded-btn', isDragging && 'z-10 bg-elevated shadow-lg ring-1 ring-accent/50')}>
    <button type="button" ref={setActivatorNodeRef} {...attributes} {...listeners} disabled={disabled}
      aria-label={`拖动分组排序：${group.name}`} title="拖动调整分组顺序"
      className="grid h-10 w-6 shrink-0 touch-none cursor-grab place-items-center rounded text-muted hover:bg-elevated hover:text-accent active:cursor-grabbing disabled:cursor-not-allowed disabled:opacity-30">
      <GripVertical className="h-4 w-4" aria-hidden="true" />
    </button>
    {children}
  </div>
}

function GroupBrowser({ groups, active, onPick, onManage, onReorder, onDragging, members, poolSet, onToggle, disabled, emptyGroups }: {
  groups: StrategyPoolGroup[]; active: string; onPick: (id: string) => void; onManage: () => void
  onReorder: (ids: string[]) => Promise<void>; onDragging: (dragging: boolean) => void
  emptyGroups?: EmptyGroupDisplay
  members: Map<string, string[]>; poolSet: Set<string>; onToggle: (ids: string[]) => void; disabled: boolean
}) {
  const [open, setOpen] = useState(false)
  const [search, setSearch] = useState('')
  const showSearch = groups.length > 7
  const query = showSearch ? search.trim().toLowerCase() : ''
  const current = active === 'none' ? '未分组' : groups.find(g => g.id === active)?.name ?? '全部分组'
  const [pendingOrder, setPendingOrder] = useState<StrategyPoolGroup[] | null>(null)
  const matches = (pendingOrder ?? groups).filter(g => g.name.toLowerCase().includes(query))
  const sortDisabled = disabled || !!pendingOrder || !!query || groups.length < 2
  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 4 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  )
  const dropGroup = async ({ active: dragged, over }: DragEndEvent) => {
    onDragging(false)
    if (sortDisabled || !over || dragged.id === over.id) return
    const from = groups.findIndex(group => group.id === dragged.id)
    const to = groups.findIndex(group => group.id === over.id)
    if (from < 0 || to < 0) return
    const next = arrayMove(groups, from, to)
    setPendingOrder(next)
    try {
      await onReorder(next.map(group => group.id))
    } catch (error) {
      toast(`分组排序失败：${error instanceof Error ? error.message : '请重试'}`, 'error')
    } finally {
      setPendingOrder(null)
    }
  }
  const trigger = useRef<HTMLButtonElement>(null)
  const activeButton = useRef<HTMLButtonElement>(null)
  // 搜索选中分组后会恢复完整列表，保持当前分组可见。
  useEffect(() => {
    if (!query) activeButton.current?.scrollIntoView?.({ block: 'nearest' })
  }, [active, query, open])
  const close = () => {
    setOpen(false)
    setSearch('')
    if (trigger.current?.offsetParent) trigger.current.focus()
  }
  const groupRow = (id: string, name: string) => {
    const ids = members.get(id) ?? []
    const selected = ids.filter(sid => poolSet.has(sid)).length
    const checked = ids.length > 0 && selected === ids.length
    const action = checked ? '移出' : '加入'
    return <div key={id} role="group" aria-label={`分组：${name}`}
      className={cn('flex min-w-0 flex-1 items-center rounded-btn', active === id ? 'bg-accent/10 text-accent' : 'text-secondary hover:bg-elevated')}>
      <button type="button" aria-pressed={active === id} aria-label={`查看分组：${name}`}
        ref={active === id ? activeButton : undefined} onClick={() => { onPick(id); close() }}
        className={cn('flex min-h-10 min-w-0 flex-1 items-center justify-between gap-2 py-2 text-left text-[13px]',
          id === 'all' || id === 'none' ? 'pl-2.5' : 'pl-1')}>
        <span className={cn('min-w-0 break-words leading-5', active === id && 'font-semibold')}>{name}</span>
        <span className="shrink-0 text-[11px] tabular-nums" title={`已选 ${selected} 项，共 ${ids.length} 项`}>
          <span className={cn(selected > 0 && 'text-accent')}>{selected}</span><span className="mx-0.5 text-muted">/</span><span>{ids.length}</span>
        </span>
      </button>
      {emptyGroups && !ids.length && id !== 'all' && id !== 'none'
        ? <EmptyGroupCheckbox id={id} name={name} emptyGroups={emptyGroups} disabled={disabled} compact />
        : <label className="grid h-10 w-9 shrink-0 cursor-pointer place-items-center rounded-btn hover:bg-accent/10"
            title={ids.length ? `${action}当前筛选下的${checked ? selected : ids.length - selected}个策略` : '当前筛选下没有可选策略'}>
            <input type="checkbox" aria-label={`${name}全选反选`} checked={checked} disabled={disabled || !ids.length}
              ref={el => { if (el) el.indeterminate = selected > 0 && !checked }}
              onChange={() => onToggle(ids)} className="h-3.5 w-3.5 cursor-pointer accent-accent disabled:cursor-not-allowed disabled:opacity-40" />
          </label>}
    </div>
  }
  return <aside aria-label="策略分组" className="strategy-library-groups flex min-h-0 min-w-0 flex-col bg-base/25" data-open={open}>
    <div className="flex shrink-0 items-center justify-between gap-2 px-3 py-2.5">
      <h3 className="strategy-library-groups-heading text-[13px] font-semibold">策略分组</h3>
      <button type="button" ref={trigger} aria-expanded={open} aria-label="切换分组"
        onClick={() => open ? close() : setOpen(true)}
        className="strategy-library-picker min-w-0 flex-1 items-center gap-2 rounded-btn border border-border bg-surface px-3 py-2 text-xs font-medium text-accent">
        <FolderOpen className="h-4 w-4 shrink-0" /><span className="truncate">{current}</span>
        <ChevronDown className={cn('ml-auto h-4 w-4 shrink-0', open && 'rotate-180')} />
      </button>
      <button type="button" onClick={onManage} disabled={disabled || !!pendingOrder}
        className="inline-flex h-8 shrink-0 items-center gap-1 rounded-btn px-1.5 text-xs text-secondary hover:bg-elevated hover:text-accent disabled:opacity-40">
        <Settings2 className="h-3.5 w-3.5" />管理分组
      </button>
    </div>
    <div className="strategy-library-group-body min-h-0 flex-1 flex-col">
      {showSearch && <div className="px-3 pb-2"><SearchBox label="搜索分组" value={search} onChange={setSearch} /></div>}
      <div className="flex items-center justify-between gap-2 px-4 py-1.5 text-[11px] text-secondary">
        <span>分组名称</span><span>已选 / 总数<span className="ml-3">全选</span></span>
      </div>
      <div role="region" aria-label="分组列表" tabIndex={0} className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-2 pb-2">
        {groupRow('all', '全部')}
        {groupRow('none', '未分组')}
        {groups.length > 0 && <div className="mx-2 my-1 border-t border-border" />}
        <DndContext sensors={sensors} collisionDetection={closestCenter} modifiers={[({ transform }) => ({ ...transform, x: 0 })]}
          onDragStart={() => onDragging(true)} onDragCancel={() => onDragging(false)} onDragEnd={dropGroup}
          accessibility={{
            screenReaderInstructions: { draggable: '按空格开始排序，上下键移动，再按空格放下，按 Esc 取消。' },
            announcements: {
              onDragStart: () => '开始调整分组顺序。',
              onDragOver: ({ over }) => over ? `移至第 ${groups.findIndex(g => g.id === over.id) + 1} 位。` : undefined,
              onDragEnd: () => '结束分组排序。',
              onDragCancel: () => '已取消排序。',
            },
          }}>
          <SortableContext items={matches} strategy={verticalListSortingStrategy}>
            {matches.map(group => (
              <SortableGroup key={group.id} group={group} disabled={sortDisabled}>
                {groupRow(group.id, group.name)}
              </SortableGroup>
            ))}
          </SortableContext>
        </DndContext>
        {query && !matches.length && <p className="py-5 text-center text-xs text-secondary">未找到分组</p>}
      </div>
      {groups.length > 1 && <p className="shrink-0 border-t border-border px-3 py-2 text-[11px] text-secondary">
        {pendingOrder ? '正在保存分组顺序…' : query ? '清除分组搜索后可拖动排序' : '拖动手柄调整分组顺序'}
      </p>}
    </div>
  </aside>
}

function StrategyRow({ strategy, group, addedAt, groups, checked, disabled, onToggle, onGroup, onArchive }: {
  strategy: StrategyDetail; group: string | null; addedAt: string; groups: StrategyPoolGroup[]
  checked: boolean; disabled: boolean; onToggle: () => void; onGroup: (value: string | null) => void; onArchive: () => void
}) {
  const [expanded, setExpanded] = useState(false)
  const { name, source, id, description } = strategy
  return <div className={cn('strategy-library-strategy-row grid min-w-0 gap-x-3 gap-y-1 px-3 py-2.5 hover:bg-elevated/60', checked && 'bg-accent/5')}>
    <div className="flex min-w-0 items-start gap-2.5">
      <label className="flex min-w-0 cursor-pointer items-start gap-2.5">
        <input type="checkbox" aria-label={`选择策略：${name}`} checked={checked} disabled={disabled}
          onChange={onToggle} className="mt-[3px] h-3.5 w-3.5 shrink-0 cursor-pointer accent-accent disabled:cursor-not-allowed" />
        <span className="min-w-0 break-words text-[13px] font-semibold leading-5" title={id}>{name}</span>
      </label>
      {source !== 'custom' && <span className={cn('shrink-0 rounded border px-1 text-[10px] leading-[18px]', SOURCE_CLS[source])}>{SOURCE_LABEL[source] ?? source}</span>}
      <span className="shrink-0 text-[11px] leading-5 text-secondary">{strategy.timeframes?.includes('1m') ? '分钟' : '日线'}</span>
    </div>
    <div className="strategy-library-row-actions flex min-w-0 items-center justify-end gap-1.5">
      <select aria-label={`分组：${name}`} value={group ?? ''} disabled={disabled || groups.length === 0}
        onChange={event => onGroup(event.target.value || null)}
        title={groups.length ? groups.find(g => g.id === group)?.name ?? '未分组' : '请先在管理分组中创建分组'}
        className="h-8 w-36 min-w-0 max-w-full cursor-pointer truncate rounded-btn border border-border bg-surface px-1.5 text-xs text-secondary hover:border-accent/50 disabled:cursor-not-allowed disabled:opacity-50">
        <option value="">未分组</option>
        {groups.map(g => <option key={g.id} value={g.id}>{g.name}</option>)}
      </select>
      <button type="button" aria-label={`归档：${name}`} disabled={disabled} onClick={onArchive} title="归档到档案库，可恢复"
        className="grid h-8 w-8 shrink-0 place-items-center rounded-btn text-muted hover:bg-warning/10 hover:text-warning disabled:opacity-40">
        <Archive className="h-4 w-4" />
      </button>
    </div>
    <button type="button" aria-expanded={expanded} aria-label={`${expanded ? '收起' : '展开'}详情：${name}`}
      onClick={() => setExpanded(v => !v)}
      className="strategy-library-description ml-6 flex min-w-0 items-start gap-1.5 rounded text-left text-xs leading-5 text-secondary hover:text-foreground">
      <span className="min-w-0 flex-1">
        {description && <span className={cn('block', expanded ? 'whitespace-pre-line break-words' : 'truncate')}>{description}</span>}
        {!description && !expanded && <span>查看详情</span>}
        {expanded && <span className={cn('block break-all text-[11px] text-secondary', description && 'mt-1')}>
          {id}{addedAt && <span className="ml-2 inline-block">加入于 {addedAt}</span>}
        </span>}
      </span>
      <ChevronDown className={cn('mt-0.5 h-4 w-4 shrink-0 text-muted', expanded && 'rotate-180')} />
    </button>
  </div>
}

export function StrategyPoolDialog({ pool, emptyGroups, onAdded, onClose }: Props) {
  const { pool: poolIds, groups, groupNames, metaMap, archivedIds } = pool
  const [allStrategies, setAllStrategies] = useState<StrategyDetail[]>([])
  const [loading, setLoading] = useState(true)
  const [loaded, setLoaded] = useState(false)
  const [loadError, setLoadError] = useState('')
  const [message, setMessage] = useState('')
  const [publishError, setPublishError] = useState('')
  const [publishingId, setPublishingId] = useState<string | null>(null)
  const [activeTab, setActiveTab] = useState<SourceTab>('all')
  const [selectedGroup, setGroupFilter] = useState<string>('all')
  const groupFilter = selectedGroup === 'none' || groupNames.has(selectedGroup) ? selectedGroup : 'all'
  const [sort, setSort] = useState<LibrarySort>(loadLibrarySort)
  const [search, setSearch] = useState('')
  const [timeframe, setTimeframe] = useState('all')
  // 宽屏常驻已选栏，窄屏通过顶部标签切换到已选栏。
  const [leftPane, setLeftPane] = useState<'library' | 'archive'>('library')
  const [mobilePane, setMobilePane] = useState<'library' | 'selected' | 'archive'>('library')
  const [showGroups, setShowGroups] = useState(false)
  const [draggingGroup, setDraggingGroup] = useState(false)
  const [clearedPool, setClearedPool] = useState<string[] | null>(null)

  const changeSort = (mode: LibrarySort) => {
    setSort(mode)
    storage.screenerPoolSort.set(mode)
  }

  const loadStrategies = async () => {
    setLoading(true); setLoadError('')
    try {
      const data = await api.strategyList(undefined, 'all', true)
      setAllStrategies(data.strategies); setLoaded(true)
      return true
    } catch (error) { setLoadError(error instanceof Error ? error.message : '请检查连接后重试'); return false }
    finally { setLoading(false) }
  }
  useEffect(() => { void loadStrategies() }, [])

  const stratMap = useMemo(() => new Map(allStrategies.map(strategy => [strategy.id, strategy])), [allStrategies])
  const poolSet = useMemo(() => new Set(poolIds), [poolIds])
  const archivedSet = useMemo(() => new Set(archivedIds), [archivedIds])
  const ready = loaded && !loading && !loadError
  const disabled = !ready || pool.isLoading || pool.isError || publishingId !== null

  // 策略库: 只列未归档的公开策略 (归档的在左侧档案库视图)
  const publicStrategies = useMemo(
    () => allStrategies.filter(strategy => !strategy.research_only && !archivedSet.has(strategy.id)),
    [allStrategies, archivedSet],
  )
  const query = search.trim().toLowerCase()
  const matches = (strategy: StrategyDetail) => (activeTab === 'all' || strategy.source === activeTab)
    && (timeframe === 'all' || (strategy.timeframes?.length ? strategy.timeframes : ['1d']).includes(timeframe))
    && `${strategy.name} ${strategy.id} ${strategy.description}`.toLowerCase().includes(query)
  const matchesGroup = (strategy: StrategyDetail, filter: string) => filter === 'all'
    || (filter === 'none' ? !metaMap.get(strategy.id)?.group : metaMap.get(strategy.id)?.group === filter)
  // 列表与分组批量操作共用筛选结果, 分组之间的数量不受当前选中分组限制。
  const matchingStrategies = useMemo(() => publicStrategies.filter(matches), [publicStrategies, activeTab, timeframe, query])
  const visible = useMemo(() => {
    const list = matchingStrategies.filter(strategy => matchesGroup(strategy, groupFilter))
    if (sort === 'default') return list
    const nameOf = (s: StrategyDetail) => s.name
    const addedOf = (s: StrategyDetail) => metaMap.get(s.id)?.added_at ?? ''
    const sorted = [...list]
    if (sort === 'added_desc') sorted.sort((a, b) => addedOf(b).localeCompare(addedOf(a)))
    else if (sort === 'added_asc') sorted.sort((a, b) => addedOf(a).localeCompare(addedOf(b)))
    else if (sort === 'name_asc') sorted.sort((a, b) => nameOf(a).localeCompare(nameOf(b), 'zh-Hans-CN'))
    else sorted.sort((a, b) => nameOf(b).localeCompare(nameOf(a), 'zh-Hans-CN'))
    return sorted
  }, [matchingStrategies, groupFilter, sort, metaMap])
  const drafts = allStrategies.filter(strategy => strategy.research_only && strategy.source === 'ai'
    && !archivedSet.has(strategy.id) && matches(strategy) && matchesGroup(strategy, groupFilter))

  // 分组数量、勾选状态与批量操作均按当前来源/周期/搜索范围计算。
  const members = useMemo(() => {
    const result = new Map<string, string[]>([['all', matchingStrategies.map(s => s.id)]])
    for (const strategy of matchingStrategies) {
      const key = metaMap.get(strategy.id)?.group ?? 'none'
      if (!result.has(key)) result.set(key, [])
      result.get(key)!.push(strategy.id)
    }
    return result
  }, [matchingStrategies, metaMap])
  /** 全选/反选: 有未入池的 → 补齐全部; 已全在池中 → 整组移出 */
  const toggleGroupPool = (ids: string[]) => {
    const fresh = ids.filter(id => !poolSet.has(id))
    if (fresh.length > 0) {
      pool.reorderPool([...poolIds, ...fresh])
      notifyAdded(fresh)
    } else {
      pool.reorderPool(poolIds.filter(id => !ids.includes(id)))
    }
  }

  // 档案库: 有策略详情的归档条目 (记录在但策略已删除的不再展示, 记录由 prune/删除级联清理)
  const archivedRows = useMemo(
    () => archivedIds
      .map(id => ({ id, strategy: stratMap.get(id) }))
      .filter((row): row is { id: string; strategy: StrategyDetail } =>
        !!row.strategy && !row.strategy.research_only),
    [archivedIds, stratMap],
  )

  // ── 实时操作 (无草稿/保存): 勾选即入池, 归档/分组即时生效 ──
  const notifyAdded = (ids: string[]) => { if (ids.length > 0) onAdded?.(ids) }
  const toggle = (id: string) => {
    if (poolSet.has(id)) { pool.removeFromPool(id); return }
    pool.addToPool(id)
    notifyAdded([id])
  }
  const move = (from: number, offset: number) => {
    const next = [...poolIds], to = from + offset
    if (to < 0 || to >= next.length) return
    ;[next[from], next[to]] = [next[to], next[from]]
    pool.reorderPool(next)
  }
  const clearSelected = () => {
    setClearedPool([...poolIds])
    pool.reorderPool([])
  }
  const undoClear = () => {
    if (clearedPool) pool.reorderPool(clearedPool.filter(id => !archivedSet.has(id)))
    setClearedPool(null)
  }

  const publish = async (strategy: StrategyDetail) => {
    setPublishingId(strategy.id); setPublishError(''); setMessage('')
    try {
      await api.strategyPublish(strategy.id)
      if (await loadStrategies()) setMessage(`已发布「${strategy.name}」，可勾选加入策略池。`)
    } catch (error) { setPublishError(error instanceof Error ? error.message : '发布失败，请重试') }
    finally { setPublishingId(null) }
  }

  const labelOf = (id: string) => stratMap.get(id)?.name ?? id
  const [selectedSearch, setSelectedSearch] = useState('')
  const [archiveSearch, setArchiveSearch] = useState('')
  const contains = (id: string, text: string) => {
    const group = metaMap.get(id)?.group
    return [labelOf(id), id, group ? groupNames.get(group) : '未分组'].some(value => value?.toLowerCase().includes(text.trim().toLowerCase()))
  }
  const archiveResults = archivedRows.filter(row => contains(row.id, archiveSearch))
  const finding = !!selectedSearch.trim()
  const selectedList = useRef<HTMLOListElement>(null)
  const locateTarget = useRef<string | null>(null)
  const selectedIds = finding ? poolIds.filter(id => contains(id, selectedSearch)) : poolIds
  const locate = (id: string) => {
    locateTarget.current = id
    setSelectedSearch('')
  }
  useLayoutEffect(() => {
    const id = locateTarget.current
    if (finding || !id) return
    locateTarget.current = null
    const row = Array.from(selectedList.current?.children ?? []).find(el => el.getAttribute('data-strategy-id') === id)
    if (row instanceof HTMLElement) {
      row.scrollIntoView?.({ block: 'center' })
      row.focus({ preventScroll: true })
    }
  }, [finding])
  const filteringMembers = !!query || activeTab !== 'all' || timeframe !== 'all'
  const filtered = filteringMembers || groupFilter !== 'all'
  const resetFilters = () => {
    setSearch(''); setTimeframe('all'); setActiveTab('all'); setGroupFilter('all')
  }
  const listRef = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (listRef.current) listRef.current.scrollTop = 0
  }, [query, activeTab, groupFilter, timeframe, sort])
  const draftCount = allStrategies.filter(s => s.research_only && s.source === 'ai' && !archivedSet.has(s.id)).length
  const tabs = [
    { id: 'library', label: '策略库', count: publicStrategies.length, Icon: Layers },
    { id: 'selected', label: '已选', count: poolIds.length, Icon: ListOrdered },
    { id: 'archive', label: '档案库', count: archivedRows.length, Icon: Archive },
  ] as const

  return <>
    <Modal ariaLabel="策略库" active={!showGroups && !draggingGroup} onClose={() => { if (!publishingId) onClose() }} closeOnBackdrop={!publishingId}
      panelClassName="strategy-library-dialog flex h-[92%] w-[96%] max-w-[1440px] max-h-[900px] flex-col overflow-hidden rounded-dialog border border-border bg-surface shadow-2xl">
      <header className="strategy-library-header flex shrink-0 items-center gap-2 border-b border-border">
        <nav className="flex min-w-0 flex-1 self-stretch" aria-label="策略池视图">
          {tabs.map(({ id, label, count, Icon }) => (
            <button type="button" key={id} aria-pressed={mobilePane === id} data-pane={id}
              data-catalog-active={leftPane === id}
              onClick={() => { setMobilePane(id); if (id !== 'selected') setLeftPane(id) }}
              className="flex items-center justify-center gap-1 border-b-2 border-transparent font-medium text-secondary hover:text-foreground">
              <Icon className="h-4 w-4" />{label} <span className="text-xs tabular-nums">{count}</span>
            </button>
          ))}
        </nav>
        <p className="strategy-library-hint mr-2 text-xs text-secondary">勾选参与扫描，修改即时生效</p>
        <button type="button" disabled={!!publishingId} onClick={onClose}
          className="h-8 shrink-0 rounded-btn bg-blue-600 px-3 text-xs font-medium text-white hover:bg-blue-700 disabled:opacity-40">完成</button>
      </header>
      {pool.isError && <p role="alert" className="border-b border-border px-4 py-2 text-xs text-danger">策略池加载失败，请关闭后重试。</p>}
      {loadError && <div role="alert" className="flex shrink-0 items-center gap-3 border-b border-danger/20 bg-danger/5 px-4 py-3 text-xs text-danger"><span className="min-w-0 flex-1 break-words">策略列表加载失败：{loadError}</span><button type="button" onClick={() => void loadStrategies()} className="shrink-0 underline">重试</button></div>}
      {publishError && <p role="alert" className="shrink-0 border-b border-danger/20 bg-danger/5 px-4 py-2 text-xs text-danger">发布失败：{publishError}</p>}
      {message && <p role="status" className="shrink-0 border-b border-border bg-accent/5 px-4 py-2 text-xs text-accent">{message}</p>}
      <div className="strategy-library-panels grid min-h-0 flex-1 overflow-hidden">
        <section aria-label="策略库与档案库" className={cn('strategy-library-pane min-h-0 min-w-0 flex-col overflow-hidden', mobilePane === 'selected' ? 'hidden' : 'flex')}>
          <div className={cn('strategy-library-workspace min-h-0 flex-1 overflow-hidden', leftPane === 'library' ? 'grid' : 'hidden')} aria-label="策略池">
            <GroupBrowser groups={groups} active={groupFilter} onPick={setGroupFilter} onManage={() => setShowGroups(true)}
              onReorder={pool.reorderGroups} onDragging={setDraggingGroup}
              emptyGroups={ready && !filteringMembers ? emptyGroups : undefined}
              members={members} poolSet={poolSet} onToggle={toggleGroupPool} disabled={disabled} />
            <section className="strategy-library-results flex min-h-0 min-w-0 flex-col" aria-label="可选策略">
              <div aria-label="策略筛选" className="strategy-library-tools shrink-0 space-y-2 border-b border-border px-3 py-3">
                <div className="strategy-library-filter-fields grid gap-2">
                  <SearchBox label="搜索策略" placeholder="搜索名称、ID 或描述" value={search} onChange={setSearch} />
                  <select aria-label="策略周期" value={timeframe} onChange={event => setTimeframe(event.target.value)} className={SELECT_CLS}>
                    <option value="all">全部周期</option><option value="1d">日线</option><option value="1m">分钟</option>
                  </select>
                  <select aria-label="策略池排序" value={sort} onChange={event => changeSort(event.target.value as LibrarySort)} className={SELECT_CLS}>
                    {SORT_OPTIONS.map(option => <option key={option.id} value={option.id}>{option.label}</option>)}
                  </select>
                </div>
                <div className="flex flex-wrap items-center gap-x-1 gap-y-1 text-xs" aria-label="策略来源分类">
                  {TABS.map(tab => {
                    const count = publicStrategies.filter(s => tab.id === 'all' || s.source === tab.id).length
                    const showDrafts = tab.id === 'ai' && draftCount > 0
                    return <button type="button" key={tab.id} aria-pressed={activeTab === tab.id}
                      onClick={() => { setActiveTab(tab.id); setGroupFilter('all') }}
                      className={cn('rounded-btn px-2 py-1.5', activeTab === tab.id ? 'bg-accent/10 font-medium text-accent' : 'text-secondary hover:bg-elevated')}>
                      {tab.label}
                      {(!showDrafts || count > 0) && <span className="ml-1 tabular-nums">{count}</span>}
                      {showDrafts && <span className="ml-1 text-[11px]">{count > 0 && '+'}{draftCount} 草稿</span>}
                    </button>
                  })}
                  {filtered && <button type="button" onClick={resetFilters} className="ml-auto rounded-btn px-1.5 py-1 text-accent hover:bg-accent/10">重置筛选</button>}
                </div>
              </div>
              <div ref={listRef} role="region" aria-label="策略列表" tabIndex={0} aria-busy={loading}
                className="scrollbar-gutter-stable min-h-0 flex-1 overflow-y-auto overscroll-contain">
                {loading && <p role="status" className="flex items-center justify-center gap-2 py-8 text-xs text-muted"><Loader2 className="h-4 w-4 animate-spin" />策略列表加载中…</p>}
                {!loading && !loadError && !visible.length && !drafts.length && (
                  <div className="px-3 py-10 text-center text-xs leading-6 text-secondary">
                    {filtered ? <>没有符合条件的策略。<button type="button" onClick={resetFilters} className="text-accent hover:underline">查看全部策略</button></>
                      : '暂无策略，可先创建或导入策略。'}
                  </div>
                )}
                <div className="divide-y divide-border/60">
                  {visible.map(strategy => {
                    const meta = metaMap.get(strategy.id)
                    return <StrategyRow key={strategy.id} strategy={strategy} addedAt={fmtTime(meta?.added_at)}
                      groups={groups} group={meta?.group ?? null} checked={poolSet.has(strategy.id)} disabled={disabled}
                      onToggle={() => toggle(strategy.id)} onGroup={group => pool.setStrategyGroup(strategy.id, group)}
                      onArchive={() => pool.archiveStrategy(strategy.id)} />
                  })}
                </div>
                {drafts.length > 0 && <div className="mt-4 border-t border-border px-3 py-3">
                  <h4 className="text-xs font-medium text-secondary">AI 草稿 · 发布后可加入</h4>
                  <div className="mt-2 space-y-1">
                    {drafts.map(strategy => (
                      <div key={strategy.id} className="flex items-center gap-3 rounded-btn border border-purple-500/15 bg-purple-500/5 p-3">
                        <div className="min-w-0 flex-1">
                          <p className="break-words text-xs text-foreground">{strategy.name}</p>
                          <p className="mt-1 break-all text-[11px] text-muted">{strategy.id}</p>
                        </div>
                        <button type="button" disabled={disabled} onClick={() => void publish(strategy)}
                          className="inline-flex shrink-0 items-center gap-1 rounded-btn border border-purple-500/25 px-2 py-1 text-xs text-purple-400 disabled:opacity-40">
                          {publishingId === strategy.id && <Loader2 className="h-3 w-3 animate-spin" />}发布
                        </button>
                      </div>
                    ))}
                  </div>
                </div>}
              </div>
            </section>
          </div>
          <div className={cn('min-h-0 flex-1 flex-col', leftPane === 'archive' ? 'flex' : 'hidden')} aria-label="档案库">
            <div className="border-b border-border p-3">
              <SearchBox label="搜索档案库" placeholder="搜索归档策略名称、ID 或分组" value={archiveSearch} onChange={setArchiveSearch} />
            </div>
            <div className="scrollbar-gutter-stable min-h-0 flex-1 divide-y divide-border/60 overflow-y-auto overscroll-contain p-2">
              {!loading && !loadError && !archiveResults.length && <p className="px-2 py-10 text-center text-xs leading-6 text-secondary">
                {archiveSearch ? '没有匹配的归档策略' : '档案库为空。已归档的策略可以在这里恢复。'}
              </p>}
              {archiveResults.map(({ id, strategy }) => {
                const meta = metaMap.get(id)
                return <ArchivedRow key={id} strategy={strategy}
                  addedAt={fmtTime(meta?.added_at)} archivedAt={fmtTime(meta?.archived_at)}
                  groupName={meta?.group ? groupNames.get(meta.group) : undefined}
                  disabled={disabled} onRestore={pool.unarchiveStrategy} onDiscard={pool.discardRecord} />
              })}
            </div>
          </div>
        </section>
        <section aria-label="已选策略" className={cn('strategy-library-pane min-h-0 min-w-0 flex-col overflow-hidden bg-base/25', mobilePane === 'selected' ? 'flex' : 'hidden')}>
          <div className="shrink-0 border-b border-border px-3 py-2.5">
            <div className="flex h-8 items-center justify-between gap-2">
              <h3 className="text-[13px] font-semibold">已选策略 <span className="ml-1 tabular-nums text-accent">{poolIds.length}</span></h3>
              {finding ? <span className="text-xs text-secondary">匹配 {selectedIds.length} 项</span>
                : clearedPool && poolIds.length === 0
                  ? <button type="button" disabled={disabled} onClick={undoClear} className="text-xs text-accent disabled:opacity-40">撤销清空</button>
                  : <button type="button" disabled={disabled || !poolIds.length} onClick={clearSelected} className="rounded-btn px-1.5 py-1 text-xs text-secondary hover:text-danger disabled:opacity-40">清空所选</button>}
            </div>
            <div className="mt-2"><SearchBox label="搜索已选策略" placeholder="搜索已选名称、ID 或分组" value={selectedSearch} onChange={setSelectedSearch} /></div>
          </div>
          {/* 切换搜索结果与完整列表时重建排序容器，避免排序动画让定位滚到搜索时的旧位置。 */}
          <Reorder.Group key={finding ? 'matches' : 'all'} ref={selectedList} as="ol" axis="y" layoutScroll aria-label="已选策略列表" tabIndex={0}
            values={selectedIds} onReorder={next => { if (!disabled && !finding) pool.reorderPool(next) }}
            className="scrollbar-gutter-stable min-h-0 flex-1 divide-y divide-border/60 overflow-y-auto overscroll-contain px-1 py-1">
            {!selectedIds.length && <li className="px-2 py-10 text-center text-xs leading-6 text-secondary">
              {finding ? '没有匹配的已选策略' : '尚未选择策略，在策略库勾选后会出现在这里。'}
            </li>}
            {selectedIds.map((id, index) => {
              const meta = metaMap.get(id)
              return <SelectedRow key={id} id={id} label={labelOf(id)} strategy={stratMap.get(id)}
                addedAt={fmtTime(meta?.added_at)} groupName={meta?.group ? groupNames.get(meta.group) : undefined}
                index={finding ? poolIds.indexOf(id) : index} count={poolIds.length} disabled={disabled} resolved={!!ready}
                onLocate={finding ? locate : undefined} onMove={move} onRemove={pool.removeFromPool} />
            })}
          </Reorder.Group>
          {poolIds.length > 1 && <p className="shrink-0 border-t border-border px-3 py-2 text-[11px] text-secondary">
            {finding ? '点击定位，回到完整列表调整顺序' : '拖动手柄排序，或用上下箭头微调'}
          </p>}
        </section>
      </div>
    </Modal>
    {showGroups && <GroupsManagerModal groups={groups} emptyGroups={emptyGroups} active onClose={() => setShowGroups(false)}
      onCreate={pool.createGroup} onRename={pool.renameGroup} onReorder={pool.reorderGroups} onDelete={pool.deleteGroup} />}
  </>
}
