/**
 * 仓位策略管理面板 — 设置 → 定义 → 仓位策略 (自定义仓位规则的创建入口)。
 *
 * 用户在这里「从模板新建」或编辑策略: 名称/说明/参数走表单, 规则只写一个
 * def compute(ctx) 函数; 保存即过三关 (AST 安全校验 → 结构解析 → 合成冒烟),
 * 全过才落盘并立即出现在回测设置的「自定义策略」下拉里。
 * 坏文件只标红禁用自身, 不影响其余条目 (插件隔离)。
 */
import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { FlaskConical, Pencil, Plus, Scale, ShieldAlert, Trash2, X } from 'lucide-react'
import { api, type PositionPolicyMeta, type PositionPolicyParam, type PositionPolicyTemplate } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { toast } from '@/components/Toast'
import { Modal } from '@/components/Modal'
import { PositionPolicyInput, paramProblem } from './PositionPolicyInput'

const LABEL_CLS = 'mb-1 block text-[11px] text-secondary'
const INPUT_CLS =
  'w-full min-w-0 rounded-input border border-border bg-base px-2.5 py-1.5 text-xs text-foreground outline-none transition-colors focus:border-accent'

interface EditorState extends PositionPolicyMeta {
  code: string
}

const BLANK_EDITOR: EditorState = { id: '', label: '我的仓位策略', description: '', params: [], code: '' }

function SectionTitle({ children, hint }: { children: React.ReactNode; hint?: string }) {
  return (
    <div className="flex flex-wrap items-baseline justify-between gap-x-2">
      <div className="text-xs font-medium text-foreground">{children}</div>
      {hint && <div className="text-[10px] text-muted">{hint}</div>}
    </div>
  )
}

export function PositionPoliciesPanel({ onSelect, onClose }: {
  onSelect?: (id: string) => void
  onClose?: () => void
} = {}) {
  const queryClient = useQueryClient()
  const [editor, setEditor] = useState<EditorState | null>(null)
  const [tplKey, setTplKey] = useState('')
  const [advanced, setAdvanced] = useState(false)
  const [issues, setIssues] = useState<string[]>([])
  const [smoke, setSmoke] = useState<string | null>(null)

  const listQ = useQuery({ queryKey: QK.positionPolicies, queryFn: api.positionPolicyList })
  const templatesQ = useQuery({
    queryKey: QK.positionPolicyTemplates,
    queryFn: api.positionPolicyTemplates,
    staleTime: 600_000,
  })

  const invalidate = () => queryClient.invalidateQueries({ queryKey: QK.positionPolicies })

  const saveMut = useMutation({
    mutationFn: (payload: Parameters<typeof api.positionPolicySave>[0]) => api.positionPolicySave(payload),
    onSuccess: async r => {
      await invalidate()
      toast(onSelect ? '仓位策略已保存并选用' : '仓位策略已保存', 'success')
      setEditor(null)
      setIssues([])
      setSmoke(null)
      onSelect?.(r.id)
    },
    onError: e => setIssues([e.message]),
  })
  const validateMut = useMutation({
    mutationFn: (payload: Parameters<typeof api.positionPolicyValidate>[0]) => api.positionPolicyValidate(payload),
    onSuccess: r => {
      setIssues(r.issues)
      setSmoke(
        r.ok
          ? `试算通过 · ${r.smoke?.weights.length ?? 0} 只模拟候选 · 使用预算 ${Number(((r.smoke?.budget_scale ?? 0) * 100).toFixed(2))}%`
          : null,
      )
    },
    onError: e => setIssues([e.message]),
  })
  const deleteMut = useMutation({
    mutationFn: (id: string) => api.positionPolicyDelete(id),
    onSuccess: () => {
      toast('已删除', 'success')
      invalidate()
    },
    onError: (e: any) => toast(String(e?.message ?? e)),
  })

  const openNew = (tpl?: PositionPolicyTemplate) => {
    setEditor(tpl ? { ...tpl.meta, id: '', code: tpl.code } : BLANK_EDITOR)
    setTplKey(tpl?.key ?? '')
    setAdvanced(false)
    setIssues([])
    setSmoke(null)
  }

  const openEdit = async (id: string) => {
    try {
      const got = await api.positionPolicyGet(id)
      setEditor({
        id,
        label: got.meta.label,
        description: got.meta.description,
        params: got.meta.params ?? [],
        code: got.code,
      })
      setTplKey('')
      setIssues([])
      setSmoke(null)
    } catch (e: any) {
      toast(String(e?.message ?? e))
    }
  }

  const applyTemplate = (key: string) => {
    const tpl = templatesQ.data?.templates.find(t => t.key === key)
    if (!tpl) return
    setEditor(prev => prev ? { ...tpl.meta, id: prev.id, code: tpl.code } : prev)
    setTplKey(key)
    setAdvanced(false)
    setIssues([])
    setSmoke(null)
  }

  const setParam = (idx: number, patch: Partial<PositionPolicyParam>) => {
    setEditor(prev => {
      if (!prev) return prev
      const params = prev.params.map((p, i) => (i === idx ? { ...p, ...patch } : p))
      return { ...prev, params }
    })
  }

  const simple = !editor?.id && !!tplKey && tplKey !== 'blank' && !advanced
  const problem = simple && editor?.params.map(p => paramProblem(p, p.default)).find(Boolean)
  const policies = listQ.data?.policies ?? []
  const errors = listQ.data?.errors ?? {}
  const editorTitle = editor?.id ? '编辑仓位策略' : '新建仓位策略'

  const list = (
    <div className="rounded-card border border-border bg-surface p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="mr-auto text-sm font-medium text-foreground">仓位策略</div>
        <button
          onClick={() => openNew(templatesQ.data?.templates[0])}
          className="flex shrink-0 items-center gap-1 rounded-btn bg-accent px-2.5 py-1.5 text-xs text-white transition-opacity hover:opacity-90"
        >
          <Plus className="h-3.5 w-3.5" /> 新建仓位策略
        </button>
        {onClose && <button type="button" onClick={onClose} aria-label="关闭仓位策略管理" className="rounded-btn p-1.5 text-secondary hover:bg-elevated"><X className="size-4" /></button>}
      </div>
      <p className="mt-2 text-xs leading-5 text-secondary">
        {onSelect ? '选择模板新建，保存后即可用于本次回测。编辑已有策略会更新共享定义。' : '在回测的「买入权重」选择「自定义策略」即可使用。'}
      </p>
      {onSelect && (
        <div className="mt-3 grid gap-2 sm:grid-cols-3">
          {templatesQ.data?.templates.filter(t => t.key !== 'blank').map(t =>
            <button key={t.key} type="button" onClick={() => openNew(t)}
              className="flex flex-col gap-1 rounded-btn border border-border bg-base p-3 text-left hover:border-accent">
              <span className="text-xs font-medium text-accent">{t.label}</span>
              <span className="text-[11px] leading-4 text-secondary">{t.description}</span>
            </button>)}
        </div>
      )}
      {templatesQ.isError && <button onClick={() => void templatesQ.refetch()} className="text-xs text-danger">模板加载失败，点击重试</button>}

      <div className="mt-3 space-y-1.5">
        {listQ.isLoading && <p className="text-xs text-secondary">正在读取仓位策略…</p>}
        {listQ.isError && <button onClick={() => void listQ.refetch()} className="text-xs text-danger">仓位策略读取失败，点击重试</button>}
        {listQ.isSuccess && policies.length === 0 && Object.keys(errors).length === 0 && (
          <div className="rounded-btn border border-dashed border-border px-3 py-4 text-center text-[11px] text-muted">
            暂无已保存的仓位策略，可从模板新建。
          </div>
        )}
        {policies.map(p => (
          <div key={p.id} className="flex items-center gap-2 rounded-btn border border-border px-3 py-2">
            <div className="min-w-0 flex-1">
              <div className="break-words text-xs font-medium text-foreground">{p.label}</div>
              <div className="break-words text-[11px] text-secondary">
                {p.id}
                {p.params.length > 0 ? ` · ${p.params.length} 个参数` : ''}
                {p.description ? ` · ${p.description}` : ''}
              </div>
            </div>
            {onSelect && <button type="button" onClick={() => onSelect(p.id)} className="shrink-0 rounded-btn px-2 py-1 text-xs text-accent hover:bg-accent/10">选用</button>}
            <button
              onClick={() => openEdit(p.id)}
              className="rounded-btn border border-border p-1.5 text-secondary transition-colors hover:text-accent"
              title="编辑"
            >
              <Pencil className="h-3.5 w-3.5" />
            </button>
            <button
              onClick={() => {
                if (window.confirm(`删除仓位策略「${p.label}」? 引用它的回测配置将报错。`)) deleteMut.mutate(p.id)
              }}
              className="rounded-btn border border-border p-1.5 text-secondary transition-colors hover:text-danger"
              title="删除"
            >
              <Trash2 className="h-3.5 w-3.5" />
            </button>
          </div>
        ))}
        {Object.entries(errors).map(([file, msg]) => (
          <div key={file} className="flex items-start gap-2 rounded-btn border border-danger/30 bg-danger/5 px-3 py-2">
            <ShieldAlert className="mt-0.5 h-3.5 w-3.5 shrink-0 text-danger" />
            <div className="min-w-0 text-[11px] text-danger">
              <span className="font-medium">{file}</span> — 加载失败: {msg}
            </div>
          </div>
        ))}
      </div>
    </div>
  )

  return (
    <>
      {onClose ? !editor && (
        <Modal ariaLabel="管理仓位策略" onClose={onClose}
          panelClassName="max-h-[90%] w-[94%] max-w-2xl overflow-y-auto rounded-dialog bg-surface shadow-2xl">
          {list}
        </Modal>
      ) : list}
      {editor && (
        <Modal
          onClose={() => setEditor(null)}
          ariaLabel={editorTitle}
          panelClassName="flex max-h-[92%] w-[94%] max-w-2xl flex-col overflow-hidden rounded-dialog border border-border bg-surface shadow-2xl [container-type:inline-size]"
        >
          {/* 头部 */}
          <div className="flex shrink-0 items-center justify-between gap-2 border-b border-border px-4 py-3 sm:px-5">
            <div className="flex min-w-0 items-center gap-2.5">
              <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-btn bg-accent/10 text-accent">
                <Scale className="h-4 w-4" />
              </div>
              <div className="min-w-0">
                <div className="text-sm font-medium text-foreground">{editorTitle}</div>
                <div className="truncate text-[11px] text-muted">{editor.id || '保存后自动分配 id'}</div>
              </div>
            </div>
            <button
              onClick={() => setEditor(null)}
              className="rounded-btn p-1.5 text-secondary transition-colors hover:bg-elevated hover:text-foreground"
              title="关闭"
            >
              <X className="h-4 w-4" />
            </button>
          </div>

          {/* 主体 (可滚动) */}
          <div className="min-h-0 flex-1 space-y-4 overflow-y-auto overscroll-contain p-4 [overflow-wrap:anywhere] sm:px-5"
            onChangeCapture={() => { setIssues([]); setSmoke(null) }}>
            <div className="space-y-2">
              <SectionTitle hint="模板会覆盖名称、参数与代码">基本信息</SectionTitle>
              <div className="grid gap-2 [@container(min-width:30rem)]:grid-cols-2">
                <label className="min-w-0">
                  <span className={LABEL_CLS}>名称</span>
                  <input className={INPUT_CLS} value={editor.label} onChange={e => setEditor({ ...editor, label: e.target.value })} />
                </label>
                <label className="min-w-0">
                  <span className={LABEL_CLS}>从模板开始</span>
                  <select className={INPUT_CLS} value={tplKey} onChange={e => applyTemplate(e.target.value)}>
                    <option value="">选择模板…</option>
                    {(templatesQ.data?.templates ?? []).map(t => (
                      <option key={t.key} value={t.key}>
                        {t.label}
                      </option>
                    ))}
                  </select>
                </label>
              </div>
              <label className="block">
                <span className={LABEL_CLS}>说明</span>
                <input
                  className={INPUT_CLS}
                  value={editor.description}
                  placeholder="这个策略用什么思路分配仓位"
                  onChange={e => setEditor({ ...editor, description: e.target.value })}
                />
              </label>
            </div>

            {simple ? (
              <div className="space-y-3">
                <SectionTitle hint="回测时可单独调整">默认参数</SectionTitle>
                {editor.params.map((p, i) => (
                  <PositionPolicyInput key={p.id} param={p} value={p.default} onChange={value => setParam(i, { default: value })} />
                ))}
                {problem && <p role="alert" className="text-xs text-danger">{problem}</p>}
                <button type="button" className="text-xs text-accent hover:underline" onClick={() => setAdvanced(true)}>
                  编辑参数定义和规则代码
                </button>
              </div>
            ) : (
              <>
                <div className="space-y-2">
                  <SectionTitle hint="回测设置里可调">参数</SectionTitle>
                  {editor.params.length === 0 ? (
                    <div className="rounded-btn border border-dashed border-border px-3 py-2.5 text-[11px] text-muted">
                      暂无参数 — 规则里的固定数字建议提成参数, 方便回测时调优。
                    </div>
                  ) : (
                    <div className="space-y-3 [@container(min-width:34rem)]:space-y-1.5">
                      {editor.params.map((pd, i) => {
                        // 宽屏共用首行表头，窄屏按参数分组，每个字段保留标签。
                        const labelClass = i === 0 ? LABEL_CLS : `${LABEL_CLS} [@container(min-width:34rem)]:sr-only`
                        return (
                          <div key={i} className="grid grid-cols-[minmax(0,1fr)_minmax(0,1fr)_1.75rem] items-end gap-1.5 [@container(min-width:34rem)]:grid-cols-[minmax(0,1fr)_minmax(0,1.2fr)_4.5rem_5rem_1.75rem]">
                            <label>
                              <span className={labelClass}>标识 (代码里引用)</span>
                              <input
                                className={INPUT_CLS}
                                placeholder="window"
                                value={pd.id}
                                onChange={e => setParam(i, { id: e.target.value })}
                              />
                            </label>
                            <label>
                              <span className={labelClass}>显示名称</span>
                              <input
                                className={INPUT_CLS}
                                placeholder="波动率窗口"
                                value={pd.label ?? ''}
                                onChange={e => setParam(i, { label: e.target.value })}
                              />
                            </label>
                            <label>
                              <span className={labelClass}>类型</span>
                              <select
                                className={INPUT_CLS}
                                value={pd.type}
                                onChange={e => {
                                  const type = e.target.value as PositionPolicyParam['type']
                                  setParam(i, { type, default: type === 'bool' ? true : 1 })
                                }}
                              >
                                <option value="float">小数</option>
                                <option value="int">整数</option>
                                <option value="bool">开关</option>
                                {['date', 'select', 'string'].includes(pd.type) && <option value={pd.type}>文本或选项</option>}
                              </select>
                            </label>
                            <label>
                              <span className={labelClass}>默认值</span>
                              {pd.type === 'bool' ? (
                                <select className={INPUT_CLS} value={String(pd.default)} onChange={e => setParam(i, { default: e.target.value === 'true' })}>
                                  <option value="true">开</option><option value="false">关</option>
                                </select>
                              ) : (
                                <input className={INPUT_CLS} value={String(pd.default ?? '')}
                                  type={pd.type === 'float' || pd.type === 'int' ? 'number' : 'text'}
                                  min={pd.min} max={pd.max} step={pd.step ?? (pd.type === 'int' ? 1 : 'any')}
                                  onChange={e => setParam(i, { default: e.target.value })} />
                              )}
                            </label>
                            <button
                              className="col-start-3 row-start-1 justify-self-center rounded-btn p-1.5 text-secondary transition-colors hover:text-danger [@container(min-width:34rem)]:col-start-5"
                              title="删除参数"
                              onClick={() => setEditor({ ...editor, params: editor.params.filter((_, j) => j !== i) })}
                            >
                              <Trash2 className="h-3.5 w-3.5" />
                            </button>
                          </div>
                        )
                      })}
                    </div>
                  )}
                  <button
                    disabled={editor.params.length >= 8}
                    className="text-[11px] text-accent transition-opacity hover:underline disabled:opacity-50"
                    onClick={() =>
                      setEditor({
                        ...editor,
                        params: [
                          ...editor.params,
                          { id: `p${editor.params.length + 1}`, label: '新参数', type: 'float', default: 1 },
                        ],
                      })
                    }
                  >
                    + 添加参数
                  </button>
                </div>

                <div className="space-y-2">
                  <SectionTitle hint="只需写这一个函数">规则代码 · def compute(ctx)</SectionTitle>
                  <textarea
                    aria-label="规则代码"
                    className="block h-44 w-full resize-y rounded-input border border-border bg-base px-3 py-2 font-mono text-[11px] leading-relaxed text-foreground outline-none transition-colors focus:border-accent"
                    value={editor.code}
                    onChange={e => setEditor({ ...editor, code: e.target.value })}
                    spellCheck={false}
                  />
                  <div className="rounded-btn bg-accent/5 px-3 py-2 font-mono text-[10px] leading-relaxed text-muted">
                    ctx.selected 当日候选(按信号降序) · ctx.recent_returns 近60日收益 · ctx.closed_trades 已平仓快照 ·
                    ctx.portfolio 现金/权益/回撤 · ctx.params 上面的参数
                    <br />
                    return PositionSizingResult(weights=[...], budget_scale=1.0)
                    <br />
                    预算比例需大于 0 且不超过 1。运行时计算异常会按等权分配本批预算。
                  </div>
                </div>
              </>
            )}

            {(issues.length > 0 || smoke) && (
              <div
                className={`rounded-btn border px-3 py-2 text-[11px] leading-relaxed ${
                  issues.length > 0
                    ? 'border-danger/30 bg-danger/5 text-danger'
                    : 'border-emerald-500/30 bg-emerald-500/5 text-emerald-500'
                }`}
              >
                {issues.length > 0 ? (
                  issues.map((it, i) => (
                    <div key={i}>
                      ✗ {it}
                    </div>
                  ))
                ) : (
                  <div className="flex items-center gap-1.5">
                    <FlaskConical className="h-3.5 w-3.5 shrink-0" />
                    {smoke}
                  </div>
                )}
              </div>
            )}
          </div>

          {/* 底部操作栏 */}
          <div className="flex shrink-0 flex-wrap items-center gap-x-3 gap-y-1.5 border-t border-border px-4 py-3 sm:px-5">
            <div className="text-[10px] text-muted">保存时自动校验并用模拟样本试算</div>
            <div className="ml-auto flex shrink-0 items-center gap-2">
              <button
                className="rounded-btn border border-border px-3 py-1.5 text-xs text-secondary transition-colors hover:text-foreground disabled:opacity-50"
                disabled={validateMut.isPending || saveMut.isPending || !!problem || !editor.code.trim()}
                onClick={() =>
                  validateMut.mutate({
                    id: editor.id || undefined,
                    label: editor.label,
                    description: editor.description,
                    params: editor.params,
                    code: editor.code,
                  })
                }
              >
                {validateMut.isPending ? '试算中…' : '校验并试算'}
              </button>
              <button
                className="rounded-btn bg-accent px-4 py-1.5 text-xs text-white transition-opacity hover:opacity-90 disabled:opacity-50"
                disabled={saveMut.isPending || validateMut.isPending || !!problem || !editor.code.trim() || !editor.label.trim()}
                onClick={() =>
                  saveMut.mutate({
                    id: editor.id || undefined,
                    label: editor.label,
                    description: editor.description,
                    params: editor.params,
                    code: editor.code,
                  })
                }
              >
                {saveMut.isPending ? '保存中…' : onSelect ? '保存并使用' : '保存'}
              </button>
            </div>
          </div>
        </Modal>
      )}
    </>
  )
}
