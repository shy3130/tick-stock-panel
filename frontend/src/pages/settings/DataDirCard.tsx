/**
 * 数据存储目录管理卡片 — 查看、预检、桌面端一键离线迁移并绑定、旧目录备份清理。
 */
import { useState, useCallback, useEffect, useRef } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  HardDrive,
  FolderOpen,
  Copy,
  AlertTriangle,
  CheckCircle2,
  XCircle,
  Trash2,
  X,
  ArrowRightLeft,
  RefreshCw,
} from 'lucide-react'
import { api } from '@/lib/api'
import type {
  DataDirChangeMode,
  DataDirPreflightResult,
} from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { toast } from '@/components/Toast'

interface DesktopPywebviewApi {
  is_desktop?: () => Promise<boolean>
  pick_data_directory?: (initialDir?: string) => Promise<string | null>
  open_directory?: (path: string) => Promise<boolean>
}

function getDesktopApi(): DesktopPywebviewApi | null {
  const w = window as unknown as { pywebview?: { api?: DesktopPywebviewApi } }
  return w.pywebview?.api ?? null
}

function formatBytes(bytes: number | null | undefined): string {
  if (bytes == null || !Number.isFinite(bytes)) return '—'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
  return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`
}

const SOURCE_LABELS: Record<string, string> = {
  desktop_config: '桌面已绑定',
  env: '环境变量 DATA_DIR',
  dotenv: '.env 配置',
  default: '默认路径',
}

export function DataDirCard() {
  const qc = useQueryClient()
  const { data: st, isLoading, error, refetch } = useQuery({
    queryKey: QK.dataDirStatus,
    queryFn: api.dataDirStatus,
    staleTime: 30_000,
    retry: 1,
  })

  const [dialogOpen, setDialogOpen] = useState(false)
  const [cleanupBusy, setCleanupBusy] = useState<'delete' | 'dismiss' | null>(null)
  const [confirmedTicket, setConfirmedTicket] = useState<string | null>(null)
  const [partialCleanupNotice, setPartialCleanupNotice] = useState<{
    message: string
    backupPath: string | null
  } | null>(null)

  const desktopBridge = getDesktopApi()
  const hasNativeOpen = typeof desktopBridge?.open_directory === 'function'

  const handleCopyPath = useCallback(async (text: string) => {
    try {
      await navigator.clipboard.writeText(text)
      toast('已复制目录路径', 'success')
    } catch {
      toast('复制失败，请手动选中复制', 'error')
    }
  }, [])

  const handleOpenFolder = useCallback(async (dir: string) => {
    const bridge = getDesktopApi()
    if (!bridge?.open_directory) return
    try {
      const ok = await bridge.open_directory(dir)
      if (!ok) toast('无法打开该目录，请检查路径是否存在', 'error')
    } catch {
      toast('打开目录失败', 'error')
    }
  }, [])

  const handleCleanupPrevious = useCallback(async (action: 'delete' | 'dismiss') => {
    const ticket = st?.cleanup_ticket
    if (!ticket || (action === 'delete' && ticket !== confirmedTicket)) return
    setCleanupBusy(action)
    try {
      const res = await api.dataDirCleanupPrevious(action, ticket)
      if (action === 'dismiss') {
        setPartialCleanupNotice(null)
        toast('已保留旧目录备份并隐藏提示', 'success')
      } else if (res.ok) {
        setPartialCleanupNotice(null)
        toast('旧数据目录已清理完成', 'success')
      } else {
        const msg = res.message || '部分旧文件未能清理，请手动检查残留备份目录'
        setPartialCleanupNotice({
          message: msg,
          backupPath: res.previous_data_dir ?? null,
        })
        toast(msg, 'error')
      }
    } catch (e: unknown) {
      toast(`操作失败：${e instanceof Error ? e.message : String(e)}`, 'error')
    } finally {
      setConfirmedTicket(null)
      setCleanupBusy(null)
      void qc.invalidateQueries({ queryKey: QK.dataDirStatus })
    }
  }, [qc, st?.cleanup_ticket, confirmedTicket])

  const sourceLabel = st ? (SOURCE_LABELS[st.source] ?? st.source) : '—'

  return (
    <section className="rounded-card border border-border bg-surface p-5 mt-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <HardDrive className="h-4 w-4 text-secondary shrink-0" />
            <h3 className="text-sm font-medium text-foreground">数据存储目录</h3>
            {st && (
              <span className="rounded-full border border-border bg-elevated px-2 py-0.5 text-[10px] text-secondary">
                {sourceLabel}
              </span>
            )}
          </div>
          <p className="mt-1.5 text-[11px] leading-relaxed text-muted">
            行情数据、策略、回测、财务与配置统一存放在该目录。系统盘空间不足时可迁移到外置硬盘或其他分区。
          </p>
        </div>

        <div className="flex shrink-0 items-center gap-2">
          <button
            type="button"
            onClick={() => refetch()}
            disabled={isLoading}
            className="inline-flex items-center gap-1 rounded-btn border border-border bg-base px-2.5 py-1.5 text-xs text-secondary hover:text-foreground transition-colors disabled:opacity-50"
            title="刷新空间占用"
          >
            <RefreshCw className={`h-3 w-3 ${isLoading ? 'animate-spin' : ''}`} />
            刷新
          </button>
          {st?.can_modify_in_ui && (
            <button
              type="button"
              onClick={() => setDialogOpen(true)}
              className="inline-flex items-center gap-1.5 rounded-btn bg-accent px-3 py-1.5 text-xs font-medium text-white hover:bg-accent/90 transition-colors"
            >
              <ArrowRightLeft className="h-3.5 w-3.5" />
              {st.can_auto_migrate ? '迁移 / 更改目录' : '更改目录'}
            </button>
          )}
        </div>
      </div>

      {isLoading && (
        <div className="mt-3 text-xs text-muted">正在读取数据目录状态…</div>
      )}

      {error && !isLoading && (
        <div className="mt-3 rounded-btn border border-danger/30 bg-danger/10 px-3 py-2 text-xs text-danger">
          无法读取数据目录状态：{error instanceof Error ? error.message : '请确认具备管理访问权限'}
        </div>
      )}

      {st && !isLoading && (
        <div className="mt-4 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-btn border border-border bg-base/60 px-3 py-2">
            <code className="min-w-0 flex-1 break-all font-mono text-xs text-foreground">
              {st.data_dir}
            </code>
            <div className="flex shrink-0 items-center gap-1.5">
              <button
                type="button"
                onClick={() => handleCopyPath(st.data_dir)}
                className="inline-flex items-center gap-1 rounded px-2 py-1 text-[11px] text-secondary hover:bg-elevated hover:text-foreground transition-colors"
              >
                <Copy className="h-3 w-3" />
                复制
              </button>
              {hasNativeOpen && (
                <button
                  type="button"
                  onClick={() => handleOpenFolder(st.data_dir)}
                  className="inline-flex items-center gap-1 rounded px-2 py-1 text-[11px] text-secondary hover:bg-elevated hover:text-foreground transition-colors"
                >
                  <FolderOpen className="h-3 w-3" />
                  打开目录
                </button>
              )}
            </div>
          </div>

          <div className="grid grid-cols-1 gap-2 sm:grid-cols-3 text-xs">
            <div className="rounded-btn border border-border/70 bg-base/40 px-3 py-2">
              <div className="text-[11px] text-muted">当前数据占用</div>
              <div className="mt-0.5 font-mono text-sm text-foreground tabular-nums">
                {formatBytes(st.source_stats.bytes)}
                <span className="ml-1.5 text-[11px] text-muted">
                  ({st.source_stats.files.toLocaleString()} 个文件)
                </span>
              </div>
            </div>
            <div className="rounded-btn border border-border/70 bg-base/40 px-3 py-2">
              <div className="text-[11px] text-muted">所在磁盘可用空间</div>
              <div className="mt-0.5 font-mono text-sm text-foreground tabular-nums">
                {formatBytes(st.disk_stats.free_bytes)}
                {st.disk_stats.total_bytes != null && (
                  <span className="ml-1.5 text-[11px] text-muted">
                    / {formatBytes(st.disk_stats.total_bytes)}
                  </span>
                )}
              </div>
            </div>
            <div className="rounded-btn border border-border/70 bg-base/40 px-3 py-2">
              <div className="text-[11px] text-muted">运行形态与保护</div>
              <div className="mt-0.5 text-xs text-foreground">
                {st.deployment_mode === 'desktop'
                  ? (st.pinned ? '桌面版 · 已绑定外部目录（断盘拦截已开启）' : '桌面版 · 平台默认目录')
                  : st.deployment_mode === 'docker'
                    ? 'Docker 容器 · 固定 /app/data'
                    : '源码运行模式'}
              </div>
            </div>
          </div>

          {st.deployment_mode === 'docker' && (
            <div className="rounded-btn border border-border bg-base/40 px-3 py-2 text-[11px] leading-relaxed text-muted">
              Docker 部署请不要修改容器内路径：在宿主机 <code className="text-secondary">.env</code> 中设置{' '}
              <code className="text-secondary">HOST_DATA_DIR=/你的新盘/data</code> 并重启容器即可把卷挂载到其他硬盘。
            </div>
          )}

          {st.env_overridden && st.deployment_mode !== 'docker' && (
            <div className="rounded-btn border border-warning/30 bg-warning/10 px-3 py-2 text-[11px] leading-relaxed text-warning">
              当前由进程环境变量 <code className="font-mono">DATA_DIR</code> 接管，页面修改已禁用。请修改启动环境或去掉该环境变量后再使用页面切换。
            </div>
          )}

          {st.previous_cleanup_pending && st.previous_data_dir && st.cleanup_ticket && (
            <div className="rounded-btn border border-warning/30 bg-warning/[0.06] p-3">
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div className="min-w-0 flex-1 text-xs">
                  <div className="flex items-center gap-1.5 font-medium text-foreground">
                    <CheckCircle2 className="h-3.5 w-3.5 text-emerald-600 dark:text-emerald-400 shrink-0" />
                    已完成迁移并切换到新目录，旧目录备份仍保留在原位置
                  </div>
                  <div className="mt-1 break-all font-mono text-[11px] text-secondary">
                    {st.previous_data_dir}
                    {st.previous_dir_stats && ` (${formatBytes(st.previous_dir_stats.bytes)})`}
                  </div>
                  <div className="mt-1 text-[11px] text-muted">
                    {cleanupBusy === 'delete'
                      ? '正在校验旧备份完整性并逐项清理，大目录可能需要数分钟，请勿关闭窗口…'
                      : '请先确认行情、策略与配置正常。清理前会核对旧备份未被修改且新目录健康可读，发现异常时会保留备份。'}
                  </div>
                </div>
                <div className="flex shrink-0 flex-wrap items-center gap-2">
                  {confirmedTicket === st.cleanup_ticket ? (
                    <>
                      <button
                        type="button"
                        disabled={cleanupBusy !== null}
                        onClick={() => handleCleanupPrevious('delete')}
                        className="inline-flex items-center gap-1 rounded-btn bg-danger px-2.5 py-1.5 text-xs font-medium text-white hover:bg-danger/90 disabled:opacity-50"
                      >
                        <Trash2 className="h-3 w-3" />
                        {cleanupBusy === 'delete' ? '校验并清理中…' : '确认永久删除旧目录'}
                      </button>
                      <button
                        type="button"
                        disabled={cleanupBusy !== null}
                        onClick={() => setConfirmedTicket(null)}
                        className="rounded-btn border border-border bg-base px-2.5 py-1.5 text-xs text-secondary hover:text-foreground"
                      >
                        取消
                      </button>
                    </>
                  ) : (
                    <>
                      <button
                        type="button"
                        disabled={cleanupBusy !== null}
                        onClick={() => setConfirmedTicket(st.cleanup_ticket ?? null)}
                        className="inline-flex items-center gap-1 rounded-btn border border-danger/40 bg-danger/10 px-2.5 py-1.5 text-xs text-danger hover:bg-danger/20 disabled:opacity-50"
                      >
                        <Trash2 className="h-3 w-3" />
                        清理旧目录释放空间
                      </button>
                      <button
                        type="button"
                        disabled={cleanupBusy !== null}
                        onClick={() => handleCleanupPrevious('dismiss')}
                        className="rounded-btn border border-border bg-base px-2.5 py-1.5 text-xs text-secondary hover:text-foreground disabled:opacity-50"
                      >
                        {cleanupBusy === 'dismiss' ? '处理中…' : '保留备份并隐藏'}
                      </button>
                    </>
                  )}
                </div>
              </div>
            </div>
          )}

          {partialCleanupNotice && (
            <div className="rounded-btn border border-danger/35 bg-danger/[0.06] p-3">
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div className="min-w-0 flex-1 text-xs">
                  <div className="flex items-center gap-1.5 font-medium text-danger">
                    <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                    旧目录清理未完全完成，剩余文件已保留
                  </div>
                  <div className="mt-1 leading-relaxed text-[11px] text-foreground">
                    {partialCleanupNotice.message}
                  </div>
                  {partialCleanupNotice.backupPath && (
                    <div className="mt-1.5 flex flex-wrap items-center gap-2 rounded border border-border bg-base/70 px-2.5 py-1.5">
                      <code className="min-w-0 flex-1 break-all font-mono text-[11px] text-secondary">
                        {partialCleanupNotice.backupPath}
                      </code>
                      <button
                        type="button"
                        onClick={() => handleCopyPath(partialCleanupNotice.backupPath!)}
                        className="inline-flex items-center gap-1 rounded px-2 py-0.5 text-[11px] text-secondary hover:bg-elevated hover:text-foreground"
                      >
                        <Copy className="h-3 w-3" />
                        复制路径
                      </button>
                      {hasNativeOpen && (
                        <button
                          type="button"
                          onClick={() => handleOpenFolder(partialCleanupNotice.backupPath!)}
                          className="inline-flex items-center gap-1 rounded px-2 py-0.5 text-[11px] text-secondary hover:bg-elevated hover:text-foreground"
                        >
                          <FolderOpen className="h-3 w-3" />
                          打开目录
                        </button>
                      )}
                    </div>
                  )}
                </div>
                <button
                  type="button"
                  onClick={() => setPartialCleanupNotice(null)}
                  className="rounded p-1 text-muted hover:bg-elevated hover:text-foreground"
                  aria-label="关闭残留备份提示"
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              </div>
            </div>
          )}
        </div>
      )}

      {dialogOpen && st && (
        <DataDirDialog
          currentDir={st.data_dir}
          canAutoMigrate={st.can_auto_migrate}
          deploymentMode={st.deployment_mode}
          onClose={() => setDialogOpen(false)}
          onApplied={() => {
            qc.invalidateQueries({ queryKey: QK.dataDirStatus })
          }}
        />
      )}
    </section>
  )
}

function DataDirDialog({
  currentDir,
  canAutoMigrate,
  deploymentMode,
  onClose,
  onApplied,
}: {
  currentDir: string
  canAutoMigrate: boolean
  deploymentMode: 'desktop' | 'source' | 'docker'
  onClose: () => void
  onApplied: () => void
}) {
  const [mode, setMode] = useState<DataDirChangeMode>(canAutoMigrate ? 'migrate' : 'rebind')
  const [targetInput, setTargetInput] = useState('')
  const [preflighting, setPreflighting] = useState(false)
  const [preflight, setPreflight] = useState<DataDirPreflightResult | null>(null)
  const [preflightError, setPreflightError] = useState<string | null>(null)
  const [warningsAccepted, setWarningsAccepted] = useState(false)
  const [applying, setApplying] = useState(false)
  const [restartingBanner, setRestartingBanner] = useState<string | null>(null)

  const desktopBridge = getDesktopApi()
  const hasNativePicker = typeof desktopBridge?.pick_data_directory === 'function'

  const requestId = useRef(0)
  const invalidatePreflight = useCallback(() => {
    requestId.current++
    setPreflighting(false)
    setPreflight(null)
    setPreflightError(null)
    setWarningsAccepted(false)
  }, [])
  useEffect(() => () => { requestId.current++ }, [])

  const runPreflight = useCallback(async (overridePath?: string) => {
    const path = (overridePath ?? targetInput).trim()
    if (!path) {
      setPreflightError('请先选择或输入目标目录绝对路径')
      return
    }
    const id = ++requestId.current
    setPreflight(null)
    setPreflighting(true)
    setPreflightError(null)
    setWarningsAccepted(false)
    try {
      const res = await api.dataDirPreflight({
        target_dir: path,
        mode,
        auto_append_subdir: true,
      })
      if (id !== requestId.current) return
      if (res.mode !== mode || res.requested_target !== path) {
        setPreflightError('目录或操作已变化，请重新预检')
        return
      }
      setPreflight(res)
    } catch (e: unknown) {
      if (id !== requestId.current) return
      setPreflight(null)
      setPreflightError(e instanceof Error ? e.message : '预检请求失败')
    } finally {
      if (id === requestId.current) setPreflighting(false)
    }
  }, [mode, targetInput])

  const handlePickNative = useCallback(async () => {
    const bridge = getDesktopApi()
    if (!bridge?.pick_data_directory) return
    try {
      invalidatePreflight()
      const id = requestId.current
      const picked = await bridge.pick_data_directory(targetInput || currentDir)
      if (picked && id === requestId.current) {
        setTargetInput(picked)
        await runPreflight(picked)
      }
    } catch (e: unknown) {
      toast(`打开目录选择器失败：${e instanceof Error ? e.message : String(e)}`, 'error')
    }
  }, [currentDir, invalidatePreflight, runPreflight, targetInput])

  const hasWarnings = (preflight?.warnings?.length ?? 0) > 0
  const canConfirm = Boolean(
    preflight?.ok &&
    !preflighting &&
    preflight.mode === mode &&
    preflight.requested_target === targetInput.trim() &&
    (!hasWarnings || warningsAccepted) &&
    !applying &&
    !restartingBanner &&
    (mode === 'rebind' || canAutoMigrate),
  )

  const handleApply = useCallback(async () => {
    if (!preflight?.ok || !canConfirm) return
    setApplying(true)
    try {
      const res = await api.dataDirApply({
        target_dir: preflight.resolved_target,
        mode,
        auto_append_subdir: false,
        confirmed_warnings: preflight.warnings.map((w) => w.code),
      })
      if (res.restarting) {
        setRestartingBanner(res.message)
      } else {
        toast(res.message, 'success')
        onApplied()
        onClose()
      }
    } catch (e: unknown) {
      toast(`提交失败：${e instanceof Error ? e.message : String(e)}`, 'error')
    } finally {
      setApplying(false)
    }
  }, [canConfirm, mode, onApplied, onClose, preflight])

  const sourceMigrateCmd = preflight?.resolved_target
    ? `uv run python -m app.services.data_dir_migration --to "${preflight.resolved_target}" --update-env`
    : ''

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4 backdrop-blur-xs">
      <div
        role="dialog"
        aria-modal="true"
        aria-label="迁移 / 更改数据存储目录"
        className="flex max-h-[85vh] w-full max-w-xl flex-col rounded-card border border-border bg-surface shadow-2xl"
      >
        <div className="flex items-center justify-between border-b border-border px-5 py-3.5">
          <div className="flex items-center gap-2">
            <HardDrive className="h-4 w-4 text-accent" />
            <h4 className="text-sm font-medium text-foreground">迁移 / 更改数据存储目录</h4>
          </div>
          {!restartingBanner && (
            <button
              type="button"
              onClick={onClose}
              className="rounded p-1 text-muted hover:bg-elevated hover:text-foreground"
              aria-label="关闭"
            >
              <X className="h-4 w-4" />
            </button>
          )}
        </div>

        <div className="flex-1 space-y-4 overflow-y-auto px-5 py-4">
          {restartingBanner ? (
            <div className="rounded-btn border border-accent/30 bg-accent/10 p-4 text-center">
              <RefreshCw className="mx-auto h-6 w-6 animate-spin text-accent" />
              <div className="mt-2 text-sm font-medium text-foreground">{restartingBanner}</div>
              <p className="mt-1 text-xs text-muted">
                桌面端正在优雅关闭当前服务并切入离线流程，完成后将自动重启，请勿强杀进程或拔出硬盘。
              </p>
            </div>
          ) : (
            <>
              <div>
                <div className="mb-1.5 text-xs font-medium text-foreground">操作模式</div>
                <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                  <button
                    type="button"
                    disabled={applying}
                    onClick={() => { invalidatePreflight(); setMode('migrate') }}
                    className={`rounded-btn border p-3 text-left transition-colors ${
                      mode === 'migrate'
                        ? 'border-accent bg-accent/10'
                        : 'border-border bg-base/40 hover:border-border/80'
                    }`}
                  >
                    <div className="text-xs font-medium text-foreground">迁移并绑定（推荐）</div>
                    <div className="mt-0.5 text-[11px] leading-relaxed text-muted">
                      {canAutoMigrate
                        ? '停服后完整拷贝并校验数据到新盘，成功后自动绑定并重启，默认保留旧目录作备份。'
                        : '预检目标盘并生成离线迁移命令（源码模式需先停止开发服务后在终端执行）。'}
                    </div>
                  </button>
                  <button
                    type="button"
                    disabled={applying}
                    onClick={() => { invalidatePreflight(); setMode('rebind') }}
                    className={`rounded-btn border p-3 text-left transition-colors ${
                      mode === 'rebind'
                        ? 'border-accent bg-accent/10'
                        : 'border-border bg-base/40 hover:border-border/80'
                    }`}
                  >
                    <div className="text-xs font-medium text-foreground">直接绑定已有目录</div>
                    <div className="mt-0.5 text-[11px] leading-relaxed text-muted">
                      不拷贝文件，直接切换到目标路径（适用于硬盘里已有数据、换盘符或重新接回外置盘）。
                    </div>
                  </button>
                </div>
              </div>

              <div>
                <label className="mb-1.5 block text-xs font-medium text-foreground">
                  目标目录路径（绝对路径）
                </label>
                <div className="flex flex-wrap gap-2">
                  <input
                    type="text"
                    value={targetInput}
                    disabled={applying}
                    onChange={(e) => { invalidatePreflight(); setTargetInput(e.target.value) }}
                    placeholder={
                      /win/i.test(`${navigator.userAgent} ${navigator.platform ?? ''}`)
                        ? '例如 E:\\TSP-Data'
                        : '例如 /Volumes/SSD/TSP-Data'
                    }
                    className="min-w-0 flex-1 rounded-btn border border-border bg-base px-3 py-2 font-mono text-xs text-foreground placeholder:text-muted focus:border-accent/60 focus:outline-none"
                  />
                  {hasNativePicker && (
                    <button
                      type="button"
                      disabled={applying}
                      onClick={handlePickNative}
                      className="inline-flex shrink-0 items-center gap-1.5 rounded-btn border border-border bg-elevated px-3 py-2 text-xs text-foreground hover:bg-elevated/80"
                    >
                      <FolderOpen className="h-3.5 w-3.5" />
                      选择文件夹
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={() => runPreflight()}
                    disabled={applying || preflighting || !targetInput.trim()}
                    className="inline-flex shrink-0 items-center gap-1 rounded-btn bg-accent/15 px-3 py-2 text-xs font-medium text-accent hover:bg-accent/25 disabled:opacity-50"
                  >
                    {preflighting ? '预检中…' : '开始预检'}
                  </button>
                </div>
              </div>

              {preflightError && (
                <div className="rounded-btn border border-danger/30 bg-danger/10 px-3 py-2 text-xs text-danger">
                  {preflightError}
                </div>
              )}

              {preflight && (
                <div className="space-y-3 rounded-btn border border-border bg-base/40 p-3.5">
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0">
                      <div className="text-[11px] text-muted">
                        最终目标路径
                        {preflight.auto_appended_subdir && (
                          <span className="ml-1.5 rounded bg-accent/15 px-1.5 py-0.5 text-[10px] text-accent">
                            已自动隔离到 TSP-Data 子目录
                          </span>
                        )}
                      </div>
                      <code className="mt-0.5 block break-all font-mono text-xs text-foreground">
                        {preflight.resolved_target}
                      </code>
                    </div>
                    {preflight.ok ? (
                      <span className="inline-flex shrink-0 items-center gap-1 rounded-full bg-emerald-500/15 px-2 py-0.5 text-[11px] font-medium text-emerald-700 dark:text-emerald-300">
                        <CheckCircle2 className="h-3 w-3" />
                        预检通过
                      </span>
                    ) : (
                      <span className="inline-flex shrink-0 items-center gap-1 rounded-full bg-danger/15 px-2 py-0.5 text-[11px] font-medium text-danger">
                        <XCircle className="h-3 w-3" />
                        预检未通过
                      </span>
                    )}
                  </div>

                  {preflight.disk_stats && preflight.disk_stats.target_free_bytes != null && (
                    <div className="flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-muted">
                      {mode === 'migrate' && preflight.source_stats && (
                        <span>待迁移数据：{formatBytes(preflight.source_stats.bytes)}</span>
                      )}
                      {mode === 'migrate' && preflight.disk_stats.required_bytes != null && (
                        <span>建议需留空间：{formatBytes(preflight.disk_stats.required_bytes)}</span>
                      )}
                      <span>目标盘剩余：{formatBytes(preflight.disk_stats.target_free_bytes)}</span>
                    </div>
                  )}

                  {preflight.errors.length > 0 && (
                    <div className="space-y-1.5">
                      {preflight.errors.map((err) => (
                        <div
                          key={`${err.code}-${err.message}`}
                          className="flex items-start gap-2 rounded border border-danger/30 bg-danger/10 px-2.5 py-2 text-xs text-danger"
                        >
                          <XCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                          <span className="leading-relaxed">{err.message}</span>
                        </div>
                      ))}
                    </div>
                  )}

                  {preflight.warnings.length > 0 && (
                    <div className="space-y-2">
                      {preflight.warnings.map((w) => (
                        <div
                          key={`${w.code}-${w.message}`}
                          className="flex items-start gap-2 rounded border border-warning/30 bg-warning/10 px-2.5 py-2 text-xs text-warning"
                        >
                          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                          <span className="leading-relaxed">{w.message}</span>
                        </div>
                      ))}
                      {preflight.ok && (mode === 'rebind' || canAutoMigrate) && (
                        <label className="flex cursor-pointer items-center gap-2 pt-1 text-xs text-foreground">
                          <input
                            type="checkbox"
                            checked={warningsAccepted}
                            onChange={(e) => setWarningsAccepted(e.target.checked)}
                            className="h-3.5 w-3.5 rounded border-border accent-accent"
                          />
                          我已了解上述风险提示，确认继续执行
                        </label>
                      )}
                    </div>
                  )}

                  {preflight.ok && mode === 'migrate' && deploymentMode === 'source' && (
                    <div className="rounded border border-border bg-base p-3 text-xs">
                      <div className="font-medium text-foreground">
                        源码模式离线迁移步骤（请先停止开发服务 ./dev.sh 或 dev.ps1，再在 backend 目录执行）：
                      </div>
                      <div className="mt-1.5 flex items-center gap-2">
                        <code className="min-w-0 flex-1 break-all font-mono text-[11px] text-secondary">
                          {sourceMigrateCmd}
                        </code>
                        <button
                          type="button"
                          onClick={async () => {
                            try {
                              await navigator.clipboard.writeText(sourceMigrateCmd)
                              toast('已复制离线迁移命令', 'success')
                            } catch {
                              toast('复制失败', 'error')
                            }
                          }}
                          className="inline-flex shrink-0 items-center gap-1 rounded border border-border bg-elevated px-2 py-1 text-[11px] text-foreground hover:bg-elevated/80"
                        >
                          <Copy className="h-3 w-3" />
                          复制命令
                        </button>
                      </div>
                    </div>
                  )}
                </div>
              )}
            </>
          )}
        </div>

        {!restartingBanner && (
          <div className="flex items-center justify-end gap-2 border-t border-border px-5 py-3">
            <button
              type="button"
              onClick={onClose}
              disabled={applying}
              className="rounded-btn border border-border bg-base px-3.5 py-1.5 text-xs text-secondary hover:text-foreground disabled:opacity-50"
            >
              取消
            </button>
            {(mode === 'rebind' || canAutoMigrate) && (
              <button
                type="button"
                onClick={handleApply}
                disabled={!canConfirm}
                className="rounded-btn bg-accent px-4 py-1.5 text-xs font-medium text-white hover:bg-accent/90 disabled:opacity-40"
              >
                {applying
                  ? '提交中…'
                  : mode === 'migrate'
                    ? '确认停服并开始离线迁移'
                    : deploymentMode === 'desktop'
                      ? '确认绑定并重启'
                      : '写入 .env（重启后生效）'}
              </button>
            )}
          </div>
        )}
      </div>
    </div>
  )
}
