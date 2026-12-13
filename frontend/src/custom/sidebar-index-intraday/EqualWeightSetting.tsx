import { useMutation, useQueryClient } from '@tanstack/react-query'
import { api, type Preferences } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { usePreferences } from '@/lib/useSharedQueries'
import { cn } from '@/lib/cn'
import { toast } from '@/components/Toast'

/**
 * 设置→系统「界面」区的「指数分时等权黄线」开关 — 经 settings.system.section 插槽渲染。
 */
export function EqualWeightSetting() {
  const qc = useQueryClient()
  const { data: prefs } = usePreferences()
  const enabled = prefs?.index_intraday_equal_weight_enabled ?? true

  const toggle = useMutation({
    mutationFn: (next: boolean) => api.updateIndexIntradayEqualWeight(next),
    onSuccess: (res) => {
      qc.setQueryData<Preferences>(QK.preferences, old =>
        old ? { ...old, index_intraday_equal_weight_enabled: res.index_intraday_equal_weight_enabled } : old,
      )
      qc.invalidateQueries({ queryKey: QK.preferences })
      qc.invalidateQueries({ queryKey: QK.indexMinutes })
    },
    onError: (e: Error) => toast(`保存失败：${e.message}`, 'error'),
  })

  return (
    <div className="flex items-center justify-between gap-4 py-2">
      <div className="min-w-0">
        <div className="text-sm text-foreground">指数分时黄白线计算</div>
        <div className="text-[11px] text-muted">
          黄线显示对应市场或板块内个股的平均涨跌幅，计算需要本地分钟数据。关闭后只显示指数走势。
        </div>
      </div>
      <button
        type="button"
        role="switch"
        aria-checked={enabled}
        aria-label="开启指数分时黄白线计算"
        disabled={toggle.isPending}
        onClick={() => toggle.mutate(!enabled)}
        className={cn(
          'relative inline-flex h-5 w-9 shrink-0 items-center rounded-full border transition-colors duration-200 disabled:opacity-50 cursor-pointer',
          enabled ? 'border-accent/50 bg-accent' : 'border-border bg-elevated hover:border-muted',
        )}
      >
        <span
          className={cn(
            'inline-block h-3.5 w-3.5 rounded-full border border-black/5 bg-white shadow-sm transition-transform duration-200',
            enabled ? 'translate-x-[18px]' : 'translate-x-0.5',
          )}
        />
      </button>
    </div>
  )
}
