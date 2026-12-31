import { useMutation, useQueryClient } from '@tanstack/react-query'
import { api, ApiError, type Preferences } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { usePreferences } from '@/lib/useSharedQueries'

export function SystemNotifications() {
  const qc = useQueryClient()
  const prefs = usePreferences()
  const enabled = prefs.data?.system_notify_enabled
  const ready = typeof enabled === 'boolean' && !prefs.isError

  const test = useMutation({
    mutationFn: api.testSystemNotify,
    retry: false,
    onError: (error) => {
      if (error instanceof ApiError && error.status === 409) {
        void qc.invalidateQueries({ queryKey: QK.preferences })
      }
    },
  })
  const save = useMutation({
    mutationFn: api.updateSystemNotify,
    onMutate: () => test.reset(),
    onSuccess: (saved) => {
      qc.setQueryData<Preferences>(QK.preferences, old => old && { ...old, ...saved })
    },
    onSettled: () => qc.invalidateQueries({ queryKey: QK.preferences }),
  })

  const busy = save.isPending || test.isPending
  const unavailable = !ready && !prefs.isPending
  const error = save.error || test.error
  const status = prefs.isPending ? '读取中…' : !ready ? '状态未知'
    : save.isPending ? '保存中…' : enabled ? '已开启' : '已关闭'

  function feedback() {
    if (unavailable) return '无法读取系统通知设置，请检查连接和登录状态。'
    if (error) return error instanceof ApiError ? error.message : '操作未确认，请检查连接后重试。'
    if (!ready || busy) return ''
    if (!enabled) return '开启后可测试。面板内弹窗独立设置。'
    if (!test.isSuccess) return '仅发送一条自检消息，不触发买卖或修改持仓。'
    return test.data?.accepted === true
      ? '已提交系统。若没有横幅，请检查电脑的通知权限和专注模式。'
      : '未确认提交，请检查后端版本和系统通知权限。'
  }

  return (
    <div className="border-b border-border pb-3 mb-2" id="system-notifications">
      <div className="flex items-center justify-between gap-3 py-2">
        <div className="min-w-0">
          <div className="text-sm text-foreground">系统通知</div>
          <p className="text-[11px] text-muted leading-relaxed mt-0.5">
            向运行面板后端的电脑发送监控提醒。浏览器关闭后仍可接收，后端需保持运行。
          </p>
        </div>
        <button type="button" role="switch" aria-checked={!!enabled} aria-label="系统通知"
          disabled={!ready || busy} onClick={() => save.mutate(!enabled)}
          className="inline-flex shrink-0 items-center gap-2 py-1 text-xs text-muted disabled:opacity-60">
          {status}
          <span aria-hidden="true" className={`inline-flex items-center h-5 w-9 rounded-full transition-colors ${enabled ? 'bg-accent' : 'bg-elevated'}`}>
            <span className={`h-3.5 w-3.5 rounded-full bg-white shadow-sm transition-transform ${enabled ? 'translate-x-[18px]' : 'translate-x-[3px]'}`} />
          </span>
        </button>
      </div>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5">
        <button type="button"
          className="rounded-btn border border-border bg-base px-3 py-1.5 text-xs text-foreground hover:border-accent/50 disabled:opacity-50"
          disabled={!ready || !enabled || busy} onClick={() => test.mutate()}>
          {test.isPending ? '正在发送…' : '发送测试通知'}
        </button>
        {unavailable && (
          <button type="button" disabled={prefs.isFetching} onClick={() => void prefs.refetch()}
            className="text-xs text-accent disabled:opacity-50">重新读取</button>
        )}
        <span role="status" className={`min-w-0 flex-1 basis-44 text-[11px] leading-relaxed ${error || unavailable ? 'text-danger' : 'text-muted'}`}>
          {feedback()}
        </span>
      </div>
    </div>
  )
}
