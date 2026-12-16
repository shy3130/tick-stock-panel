import { memo, useMemo, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Copy, Link2, Pencil, Plus, Trash2 } from 'lucide-react'
import { ListColumnCustomizerInner } from '@/components/ListColumnCustomizerInner'
import { Modal } from '@/components/Modal'
import { api, ApiError, type ScreenerStrategy, type StrategyLibraryMeta, type StrategyPoolGroup } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { storage } from '@/lib/storage'
import {
  SCREENER_BUILTIN_COLUMNS, SCREENER_COLUMN_GROUPS, mergeColumns, refreshExtColumns, serializeColumns,
  type ColumnConfig,
} from '@/lib/screener-columns'
import {
  DEFAULT_PROFILE_NAME, bindStrategies, deleteProfile, editProfileColumns, type ScreenerColumnProfiles,
} from '@/lib/screenerColumnProfiles'

type Actions = '新建' | '复制' | '重命名' | '删除' | '绑定策略' | '放弃更改'
interface Props {
  initial: ScreenerColumnProfiles
  currentId: string | null
  strategies: ScreenerStrategy[]
  pool: string[]
  groups: StrategyPoolGroup[]
  metaMap: Map<string, StrategyLibraryMeta>
  onClose: () => void
}

const button = 'inline-flex shrink-0 items-center justify-center gap-1.5 h-7 px-2 rounded-btn text-xs text-secondary hover:bg-elevated hover:text-foreground disabled:opacity-50 disabled:pointer-events-none'
const primary = 'h-8 px-4 shrink-0 rounded-btn text-xs font-medium bg-accent text-white hover:brightness-110 disabled:opacity-50'
const field = 'h-8 px-2 min-w-0 rounded-input border border-border bg-elevated text-xs text-foreground outline-none focus:border-accent'
const overlay = 'fixed inset-0 z-[60] flex items-center justify-center bg-black/60 p-4'
const panel = 'flex flex-col gap-4 w-full max-h-[86dvh] rounded-card bg-surface border border-border shadow-xl p-4 text-xs text-secondary'

/** 在独立草稿里切换和编辑多套方案；只在保存成功后更新策略页和本机还原点。 */
function ColumnProfilesDialog({ initial, currentId, strategies, pool, groups, metaMap, onClose }: Props) {
  const qc = useQueryClient()
  const [draft, setDraft] = useState(initial)
  const [editing, setEditing] = useState(() => currentId ? initial.bindings[currentId] ?? '' : '')
  const [action, setAction] = useState<Actions | null>(null)
  const [name, setName] = useState('')
  const [applyHere, setApplyHere] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')
  const [conflict, setConflict] = useState(false)
  const [baselines] = useState(() => ({
    ...storage.screenerProfileBaselines.get({}), '': storage.screenerResultColumnsBaseline.get(null),
  } as Record<string, ColumnConfig[] | null>))
  const [marked, setMarked] = useState<Record<string, ColumnConfig[]>>({})
  const dirty = draft !== initial || Object.keys(marked).length > 0
  const current = strategies.find(s => s.id === currentId)
  const selected = draft.profiles.find(p => p.id === editing)
  const selectedName = selected?.name ?? DEFAULT_PROFILE_NAME
  const bound = draft.profiles.find(p => currentId && p.id === draft.bindings[currentId])
  const assigned = useMemo(() => Object.keys(draft.bindings).filter(key => draft.bindings[key] === editing), [draft.bindings, editing])
  const count = assigned.length
  const scopeLabel = !selected ? '未单独绑定的策略和「全部」视图共用此方案。想单独调整，请先复制。'
    : count === 0 ? '尚未绑定策略，保存后可随时使用。'
    : count === 1 ? `仅用于「${strategies.find(s => s.id === assigned[0])?.name ?? assigned[0]}」。`
    : `修改将同步到绑定的 ${count} 个策略。想单独调整，请先复制。`
  const rawColumns = selected?.columns ?? draft.columns
  const schema = useQuery({ queryKey: QK.extDataSchemaAll, queryFn: api.extDataSchemaAll, enabled: false })
  const columns = useMemo(() => refreshExtColumns(
    mergeColumns(rawColumns, SCREENER_BUILTIN_COLUMNS), schema.data?.items,
  ), [rawColumns, schema.data])
  const nameTaken = name.trim() === DEFAULT_PROFILE_NAME || draft.profiles.some(p =>
    !(action === '重命名' && p.id === editing) && p.name.toLowerCase() === name.trim().toLowerCase())

  function start(next: Actions) {
    setAction(next)
    setName(next === '重命名' ? selectedName : next === '复制' ? selectedName.slice(0, 60) + ' 副本' : '')
    setApplyHere(!!currentId)
  }

  function confirmAction() {
    if (action === '放弃更改') return onClose()
    if (action !== '删除' && (!name.trim() || nameTaken)) return
    if (action === '删除') {
      setDraft(deleteProfile(draft, editing))
      setEditing('')
    } else if (action === '重命名') {
      setDraft({ ...draft, profiles: draft.profiles.map(p => p.id === editing ? { ...p, name: name.trim() } : p) })
    } else {
      const id = crypto.randomUUID?.() ?? `p_${Date.now()}_${Math.random().toString(36).slice(2)}`
      const source = action === '复制' ? columns : SCREENER_BUILTIN_COLUMNS
      const profile = { id, name: name.trim(), columns: structuredClone(serializeColumns(source)) }
      setDraft({
        ...draft, profiles: [...draft.profiles, profile],
        bindings: currentId && applyHere ? bindStrategies(draft.bindings, [currentId], id) : draft.bindings,
      })
      setEditing(id)
    }
    setAction(null)
  }

  async function save() {
    if (submitting || conflict) return
    setSubmitting(true)
    setError('')
    try {
      const payload = { ...draft, columns: draft.columns?.length ? draft.columns : serializeColumns(SCREENER_BUILTIN_COLUMNS) }
      const { revision } = await api.updateScreenerColumnProfiles(payload)
      qc.setQueryData(QK.screenerColumnProfiles, { ...payload, revision })
      storage.screenerResultColumns.set(payload.columns)
      const { '': globalBaseline, ...points } = marked
      if (globalBaseline) storage.screenerResultColumnsBaseline.set(globalBaseline)
      const saved = storage.screenerProfileBaselines.get({})
      const remaining = new Set(draft.profiles.map(p => p.id))
      for (const p of initial.profiles) if (!remaining.has(p.id)) delete saved[p.id]
      for (const [id, point] of Object.entries(points)) if (remaining.has(id)) saved[id] = point
      storage.screenerProfileBaselines.set(saved)
      onClose()
    } catch (err) {
      setConflict(err instanceof ApiError && err.status === 409)
      setError(err instanceof Error ? err.message : '保存失败，请重试。')
      setSubmitting(false)
    }
  }

  return <>
    <fieldset disabled={submitting} className="contents">
      <ListColumnCustomizerInner
        key={editing}
        open
        title="策略列表配置"
        builtinSectionLabel="策略内置列"
        columns={columns}
        groups={SCREENER_COLUMN_GROUPS}
        submitting={submitting}
        onChange={next => setDraft(previous => editProfileColumns(previous, editing, next))}
        onClose={() => {
          if (submitting) return
          if (dirty) start('放弃更改')
          else onClose()
        }}
        baselineStore={{
          profileDefaults: SCREENER_BUILTIN_COLUMNS,
          get: () => marked[editing] ?? baselines[editing] ?? null,
          set: next => setMarked({ ...marked, [editing]: next }),
        }}
        toolbar={
          <div className="shrink-0 px-4 py-2 space-y-1.5 border-b border-border bg-surface/50 text-xs">
            <div className="flex flex-wrap items-center gap-1">
              <label className="flex items-center gap-2 text-secondary mr-2 min-w-0">
                列方案
                <select aria-label="列方案" value={editing} onChange={e => setEditing(e.target.value)}
                  className={field + ' w-44 max-w-[48vw] font-medium'} title={selectedName}>
                  <option value="">{DEFAULT_PROFILE_NAME}</option>
                  {draft.profiles.map(p => <option key={p.id} value={p.id}>{p.name}</option>)}
                </select>
              </label>
              <button className={button} onClick={() => start('新建')}><Plus size={13} />新建</button>
              <button className={button} onClick={() => start('复制')}><Copy size={13} />复制</button>
              {selected && <>
                <button className={button} onClick={() => start('重命名')}><Pencil size={12} />重命名</button>
                <button className={button + ' hover:text-danger'} onClick={() => start('删除')}><Trash2 size={13} />删除</button>
              </>}
              <button aria-label="绑定策略" className={button + ' ml-auto border border-accent/30 bg-accent/10 text-accent'} onClick={() => start('绑定策略')}>
                <Link2 size={14} />绑定策略{selected && <span className="num">{count}</span>}
              </button>
            </div>
            <p className="text-[11px] leading-4 line-clamp-2 text-muted" title={scopeLabel}>{scopeLabel}</p>
          </div>
        }
        footer={
          <div className="shrink-0 border-t border-border px-4 py-2.5 text-xs text-secondary">
            {error && <div role="alert" className="mb-2 max-h-16 overflow-auto text-warning break-words">{error}</div>}
            <div className="flex items-center flex-wrap gap-2">
              {currentId ? <>
                <span className="min-w-0 max-w-[45%] truncate" title={current?.name ?? currentId}>{current?.name ?? currentId}</span>
                <span className="text-muted">使用</span>
                <span className="truncate max-w-36 text-foreground" title={bound?.name}>{bound?.name ?? DEFAULT_PROFILE_NAME}</span>
                {bound?.id !== selected?.id &&
                  <button className={button + ' border border-accent/40 text-accent'}
                    onClick={() => setDraft({ ...draft, bindings: bindStrategies(draft.bindings, [currentId], editing) })}>
                    用于当前策略
                  </button>}
              </> : <span>「全部」视图使用全局默认</span>}
              <div className="flex items-center gap-2 ml-auto">
                <button className={button} disabled={submitting} onClick={onClose}>取消</button>
                {conflict ?
                  <button className={primary} onClick={() => {
                    onClose()
                    void qc.invalidateQueries({ queryKey: QK.screenerColumnProfiles })
                  }}>放弃更改并重新加载</button>
                  : <button className={primary} disabled={!dirty || submitting} onClick={save}>{submitting ? '保存中…' : '保存更改'}</button>}
              </div>
            </div>
          </div>
        }
      />
    </fieldset>
    {action === '绑定策略' ? (
      <BindingDialog {...{ strategies, groups, metaMap, pool, draft, editing, selectedName }}
        onClose={() => setAction(null)}
        onConfirm={bindings => { setDraft({ ...draft, bindings }); setAction(null) }} />
    ) : action && (
      <Modal onClose={() => setAction(null)} overlayClassName={overlay} panelClassName={panel + ' max-w-sm'} labelledBy="column-profile-action">
        <form className="space-y-3" onSubmit={e => { e.preventDefault(); confirmAction() }}>
          <h3 className="text-sm text-foreground font-medium" id="column-profile-action">{action}{action !== '放弃更改' && '列方案'}</h3>
          {action === '删除' ? (
            <p className="break-words">删除「{selectedName}」后，绑定的 {count} 个策略将回到全局默认。保存后生效。</p>
          ) : action === '放弃更改' ? (
            <p>关闭后将丢失本次修改的列配置和策略绑定。</p>
          ) : <>
            <input aria-label="方案名称" placeholder="输入方案名称" className={field + ' w-full'} value={name}
              maxLength={64} onChange={e => setName(e.target.value)} onFocus={e => e.target.select()} />
            {nameTaken && <p role="alert" className="text-warning">方案名称已存在</p>}
            {action !== '重命名' && <>
              <p className="text-muted break-words">{action === '新建' ? '从内置列开始配置。' : `保留「${selectedName}」的列和显示规则，副本可独立修改。`}</p>
              {currentId && <label className="flex gap-2 items-center">
                <input type="checkbox" checked={applyHere} onChange={e => setApplyHere(e.target.checked)} />
                <span className="truncate">同时用于「{current?.name ?? currentId}」</span>
              </label>}
            </>}
          </>}
          <div className="flex justify-end items-center gap-2 pt-1">
            <button type="button" className={button} onClick={() => setAction(null)}>取消</button>
            {action === '删除' || action === '放弃更改'
              ? <button className={primary + ' !bg-danger'}>确认{action}</button>
              : <button disabled={!name.trim() || nameTaken} className={primary}>确定</button>}
          </div>
        </form>
      </Modal>
    )}
    {submitting && <div className="fixed inset-0 z-[60] cursor-wait" />}
  </>
}

export default memo(ColumnProfilesDialog)

interface BindingProps extends Pick<Props, 'strategies' | 'pool' | 'groups' | 'metaMap' | 'onClose'> {
  draft: ScreenerColumnProfiles
  editing: string
  selectedName: string
  onConfirm: (bindings: Record<string, string>) => void
}

function BindingDialog({ strategies, pool, groups, metaMap, draft, editing, selectedName, onClose, onConfirm }: BindingProps) {
  const [search, setSearch] = useState('')
  const [scope, setScope] = useState('all')
  const [bindings, setBindings] = useState(draft.bindings)
  const names = new Map(draft.profiles.map(p => [p.id, p.name]))
  const groupNames = new Map(groups.map(g => [g.id, g.name]))
  const nameCounts = useMemo(() => {
    const counts = new Map<string, number>()
    for (const s of strategies) counts.set(s.name, (counts.get(s.name) ?? 0) + 1)
    return counts
  }, [strategies])
  const inPool = new Set(pool)
  const query = search.trim().toLowerCase()
  const matches = strategies.filter(s => {
    const group = metaMap.get(s.id)?.group
    if (scope === 'pool' && !inPool.has(s.id)) return false
    if (scope === 'bound' && (draft.bindings[s.id] ?? '') !== editing) return false
    if (scope === 'none' && group) return false
    if (scope.startsWith('group:') && group !== scope.slice(6)) return false
    return !query || [s.name, s.id, groupNames.get(group ?? '')].some(text => text?.toLowerCase().includes(query))
  })
  const changed = strategies.filter(s => bindings[s.id] !== draft.bindings[s.id]).length
  const checked = (id: string) => (bindings[id] ?? '') === editing
  const allChecked = matches.length > 0 && matches.every(s => checked(s.id))
  function update(ids: string[], enabled: boolean) {
    if (enabled) return setBindings(bindStrategies(bindings, ids, editing))
    // 取消本次移入时恢复原方案，取消原有绑定才回到全局。
    const next = { ...bindings }
    for (const id of ids) {
      const previous = draft.bindings[id]
      if (previous && previous !== editing) next[id] = previous
      else delete next[id]
    }
    setBindings(next)
  }

  return (
    <Modal onClose={onClose} labelledBy="column-profile-bind" overlayClassName={overlay} panelClassName={panel + ' max-w-xl h-[min(620px,86dvh)]'}>
      <div>
        <h3 id="column-profile-bind" className="text-sm font-medium text-foreground truncate">绑定策略 · {selectedName}</h3>
        <p className="mt-1 text-muted">勾选后将替换原方案。{editing && '取消已有绑定会回到全局默认。'}仅影响所选策略。</p>
      </div>
      <div className="flex gap-2">
        <input className={field + ' flex-1'} aria-label="搜索策略" value={search} onChange={e => setSearch(e.target.value)} placeholder="搜索策略名、ID 或分组" />
        <select className={field + ' max-w-[45%]'} aria-label="筛选策略" value={scope} onChange={e => setScope(e.target.value)}>
          <option value="all">全部策略</option>
          <option value="pool">已选策略</option>
          <option value="bound">原先使用本方案</option>
          {groups.map(g => <option key={g.id} value={'group:' + g.id}>{g.name}</option>)}
          <option value="none">未分组</option>
        </select>
      </div>
      <div className="flex-1 min-h-0 overflow-y-auto border border-border rounded-input">
        <div className="sticky top-0 bg-elevated flex items-center justify-between px-3 py-2 text-muted">
          <label className="flex items-center gap-2">
            <input type="checkbox" checked={allChecked} disabled={!matches.length}
              onChange={e => update(matches.map(s => s.id), e.target.checked)} />
            全选筛选结果（{matches.length}）
          </label>
          <span>原方案</span>
        </div>
        {!matches.length && <p className="p-6 text-center text-muted">没有符合条件的策略</p>}
        {matches.map(s => (
          <label key={s.id} className="flex gap-2 px-3 py-2.5 items-center hover:bg-elevated/60 cursor-pointer border-t border-border/60">
            <input type="checkbox" aria-label={s.name} checked={checked(s.id)} disabled={!editing && !draft.bindings[s.id]}
              onChange={e => update([s.id], e.target.checked)} />
            <span className="flex-1 min-w-0 text-foreground" title={s.name + ' · ' + s.id}>
              <span className="block truncate">{s.name}</span>
              {(nameCounts.get(s.name) ?? 0) > 1 && <span className="block truncate num text-[10px] text-muted">{s.id}</span>}
            </span>
            <span className="truncate text-muted max-w-[25%]">{groupNames.get(metaMap.get(s.id)?.group ?? '')}</span>
            <span className={'w-1/4 text-right truncate ' + (draft.bindings[s.id] !== bindings[s.id] ? 'text-accent' : 'text-muted')}>
              {names.get(draft.bindings[s.id]) ?? DEFAULT_PROFILE_NAME}
            </span>
          </label>
        ))}
      </div>
      <div className="flex items-center justify-end gap-2">
        <span className="mr-auto text-muted">将变更 {changed} 个策略</span>
        <button className={button} onClick={onClose}>取消</button>
        <button className={primary} disabled={!changed} onClick={() => onConfirm(bindings)}>确认绑定</button>
      </div>
    </Modal>
  )
}
