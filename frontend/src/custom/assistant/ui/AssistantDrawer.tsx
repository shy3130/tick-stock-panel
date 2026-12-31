/**
 * AI 助手面板 — 从页面最右缘滑入(right: 0), 默认 720px 宽,
 * 左缘拖拽可调宽并持久化到 localStorage。
 *
 * 打开时默认在页面主体上盖一层毛玻璃遮罩, 点击遮罩关闭助手 (聚焦提问);
 * 抽屉标题栏「助手设置」可关闭遮罩, 恢复非模态体验 (边看行情边问)。
 * 拖拽调宽沿用仓库 60fps 手法: 拖动期间直接改 DOM style.width, 松手才
 * 提交 React state + 持久化。视觉全部走设计令牌; 动画用全站统一缓动。
 */
import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { useNavigate } from 'react-router-dom'
import { AnimatePresence, motion } from 'framer-motion'
import {
  ArrowDown,
  Bot,
  Database,
  FlaskConical,
  Gift,
  History,
  Plus,
  Puzzle,
  SendHorizontal,
  Settings2,
  SlidersHorizontal,
  Sparkles,
  Square,
  Star,
  Trash2,
  TrendingUp,
  Video,
  X,
} from 'lucide-react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { cn } from '@/lib/cn'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { getPageScale } from '@/lib/pageZoom'
import { OPENDESIGN_GO_PROMO, OPENDESIGN_GO_URL } from '@/lib/sponsor-discount'
import { usePreferences } from '@/lib/useSharedQueries'
import {
  fetchAssistantStatus,
  fetchAssistantSuggests,
  type AssistantStatus,
  type QuickSuggest,
} from '../client'
import {
  closeAssistant,
  deleteSession,
  newSession,
  retryLast,
  selectSession,
  sendMessage,
  stopSending,
  useAssistantStore,
} from '../store'
import { AssistantMessageView } from './messages'
import './AssistantDrawer.css'

const EASE_SMOOTH: [number, number, number, number] = [0.16, 1, 0.3, 1]

const WIDTH_STORAGE_KEY = 'assistant.width.v2'
const MIN_WIDTH = 480

// 沿用已有的关闭记录，切换赞助内容时也遵循用户选择的隐藏时长。
const PROMO_DISMISS_KEY = 'assistant.rh_promo.dismissed_at.v1'
const PROMO_SNOOZE_MS = 7 * 24 * 60 * 60 * 1000

/** 读取桌面端常驻侧栏当前占用宽度（折算 #root 缩放后的布局像素）；移动端抽屉不扣除。 */
function getSidebarWidth(): number {
  const el = document.getElementById('tsp-sidebar')
  if (!el) return 0
  if (window.getComputedStyle(el).position === 'fixed') return 0
  const rect = el.getBoundingClientRect()
  if (rect.right <= 0 || rect.width <= 0) return 0
  return Math.max(0, Math.round(rect.right / getPageScale()))
}

/** 默认铺满侧栏右侧全部可用宽度（不覆盖侧边栏）。 */
function getAvailableWidth(): number {
  const rootWidth = document.getElementById('root')?.clientWidth
  const viewportWidth = rootWidth && rootWidth > 0 ? rootWidth : Math.round(window.innerWidth / getPageScale())
  return Math.max(320, viewportWidth - getSidebarWidth())
}

function loadSavedWidth(): number | null {
  try {
    const raw = localStorage.getItem(WIDTH_STORAGE_KEY)
    const value = raw ? Number.parseInt(raw, 10) : Number.NaN
    return Number.isFinite(value) && value >= MIN_WIDTH ? value : null
  } catch {
    return null
  }
}

function saveWidth(width: number) {
  try {
    localStorage.setItem(WIDTH_STORAGE_KEY, String(Math.round(width)))
  } catch { /* 存储不可用时仅内存态 */ }
}

function clampWidth(width: number): number {
  const maxWidth = getAvailableWidth()
  const minWidth = Math.min(MIN_WIDTH, maxWidth)
  return Math.min(Math.max(width, minWidth), maxWidth)
}

export function AssistantDrawer() {
  const { open, sending, sessions, activeId } = useAssistantStore()
  const { data: prefs } = usePreferences()
  const active = sessions.find(s => s.id === activeId) ?? null
  const messages = active?.messages ?? []
  // 毛玻璃遮罩默认开启; 偏好未加载完成前按默认渲染, 避免开合闪变。
  const maskEnabled = prefs?.assistant_mask_enabled ?? true

  return createPortal(
    <AnimatePresence>
      {open && maskEnabled && <DrawerBackdrop key="assistant-backdrop" />}
      {open && (
        <DrawerPanel key="assistant-drawer" sending={sending} messages={messages} />
      )}
    </AnimatePresence>,
    // #root (缩放层): 抽屉随界面缩放, 且与 Modal 同层叠上下文保持 z 序设计。
    document.getElementById('root') ?? document.body,
  )
}

type DrawerMessages = ReturnType<typeof useAssistantStore>['sessions'][number]['messages']

/** 毛玻璃遮罩: 盖住页面主体, 点击任意处关闭助手。
 *  与抽屉同 portal (随界面缩放), z 序低于抽屉一级 (z-[59] < z-[60])。 */
function DrawerBackdrop() {
  return (
    <motion.div
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      exit={{ opacity: 0 }}
      transition={{ duration: 0.26, ease: EASE_SMOOTH }}
      onClick={closeAssistant}
      className="fixed inset-0 z-[59] bg-black/40 backdrop-blur-sm"
      aria-hidden="true"
    />
  )
}

function DrawerPanel({
  sending,
  messages,
}: {
  sending: boolean
  messages: DrawerMessages
}) {
  const { sessions, activeId } = useAssistantStore()
  const [status, setStatus] = useState<AssistantStatus | null>(null)
  const [suggests, setSuggests] = useState<QuickSuggest[]>([])
  const customWidthRef = useRef(loadSavedWidth() !== null)
  const [width, setWidth] = useState(() => {
    const saved = loadSavedWidth()
    return clampWidth(saved ?? getAvailableWidth())
  })
  const panelRef = useRef<HTMLElement>(null)
  const dragRef = useRef<{ active: boolean; startX: number; startWidth: number }>({
    active: false,
    startX: 0,
    startWidth: 0,
  })

  useEffect(() => {
    let cancelled = false
    fetchAssistantStatus().then(s => { if (!cancelled) setStatus(s) }).catch(() => {})
    fetchAssistantSuggests().then(list => { if (!cancelled) setSuggests(list) }).catch(() => {})
    return () => { cancelled = true }
  }, [])

  // 窗口缩放或侧栏展开/收起时同步宽度: 未手动拖拽过则始终铺满侧栏右侧, 否则按新上限夹取。
  useEffect(() => {
    const syncWidth = () => {
      setWidth(prev => (customWidthRef.current ? clampWidth(prev) : getAvailableWidth()))
    }
    window.addEventListener('resize', syncWidth)
    const sidebar = document.getElementById('tsp-sidebar')
    const observer = sidebar && typeof ResizeObserver !== 'undefined' ? new ResizeObserver(syncWidth) : null
    if (sidebar && observer) observer.observe(sidebar)
    return () => {
      window.removeEventListener('resize', syncWidth)
      observer?.disconnect()
    }
  }, [])

  // 拖拽期间用相对位移 Δx ÷ getPageScale() 直接改 DOM(60fps), 松手才提交 state + 持久化。
  // 相比直接用 window.innerWidth - clientX, 能同时避免页面缩放偏移、滚动条误差和抓取点跳变。
  const calcDragWidth = (clientX: number) => {
    const delta = (dragRef.current.startX - clientX) / getPageScale()
    return clampWidth(Math.round(dragRef.current.startWidth + delta))
  }
  const onHandlePointerDown = (event: React.PointerEvent<HTMLDivElement>) => {
    event.preventDefault()
    event.currentTarget.setPointerCapture(event.pointerId)
    const currentWidth = panelRef.current?.offsetWidth ?? width
    dragRef.current = { active: true, startX: event.clientX, startWidth: currentWidth }
  }
  const onHandlePointerMove = (event: React.PointerEvent<HTMLDivElement>) => {
    if (!dragRef.current.active) return
    const el = panelRef.current
    if (el) el.style.width = `${calcDragWidth(event.clientX)}px`
  }
  const onHandlePointerEnd = (event: React.PointerEvent<HTMLDivElement>) => {
    if (!dragRef.current.active) return
    dragRef.current.active = false
    const finalWidth = calcDragWidth(event.clientX)
    customWidthRef.current = true
    setWidth(finalWidth)
    saveWidth(finalWidth)
  }

  return (
    <motion.aside
      ref={panelRef}
      initial={{ x: 32, opacity: 0 }}
      animate={{ x: 0, opacity: 1 }}
      exit={{ x: 32, opacity: 0 }}
      transition={{ duration: 0.26, ease: EASE_SMOOTH }}
      style={{ right: 0, width }}
      className={cn(
        'fixed inset-y-0 z-[60] flex min-w-0 flex-col border-l border-border',
        'bg-surface/95 shadow-2xl backdrop-blur-xl',
      )}
      role="complementary"
      aria-label="AI 助手"
    >
      <DrawerHeader status={status} sessions={sessions} activeId={activeId} sending={sending} />
      <MessageList messages={messages} sending={sending} status={status} suggests={suggests} />
      <InputArea sending={sending} blocked={status ? !status.supports_tools : false} />

      {/* 左缘拖拽调宽: 12px 命中区居中跨在 1px 左边框两侧, 避免仅靠内侧导致触发点偏右 */}
      <div
        role="separator"
        aria-orientation="vertical"
        aria-label="调整宽度"
        onPointerDown={onHandlePointerDown}
        onPointerMove={onHandlePointerMove}
        onPointerUp={onHandlePointerEnd}
        onLostPointerCapture={onHandlePointerEnd}
        className="group/handle absolute inset-y-0 -left-1.5 z-10 w-3 cursor-col-resize touch-none"
        title="拖拽调整宽度"
      >
        <span className="absolute left-1/2 top-1/2 h-10 w-[3px] -translate-x-1/2 -translate-y-1/2 rounded-full bg-accent/50 opacity-0 transition-opacity duration-150 ease-smooth group-hover/handle:opacity-100" />
      </div>
    </motion.aside>
  )
}

const PROMO_HIGHLIGHT = 'whitespace-nowrap font-semibold text-amber-700 dark:text-amber-400'

function AssistantPromoMessage({ duplicate = false }: { duplicate?: boolean }) {
  const { monthly, models, video } = OPENDESIGN_GO_PROMO
  return (
    <span
      aria-hidden={duplicate}
      className="flex flex-auto flex-wrap items-center justify-center gap-x-4 gap-y-0.5 motion-safe:px-3"
    >
      <span className="flex flex-wrap items-center justify-center gap-x-1.5">
        <strong className={PROMO_HIGHLIGHT}>OpenDesign Go · {monthly}</strong>
        <span>月用量最高折合</span>
        <span className="flex flex-wrap justify-center">
          {models.map((model, i) => (
            <span key={model.name} className="whitespace-nowrap">
              {i > 0 && '或 '}
              <strong className={PROMO_HIGHLIGHT}>{model.value}</strong>（{model.name}）
            </span>
          ))}
        </span>
      </span>
      <span className="flex flex-wrap items-center justify-center">
        <strong className={cn(PROMO_HIGHLIGHT, 'inline-flex items-center gap-1')}>
          <Video aria-hidden="true" className="h-3.5 w-3.5" />
          {video.headline}
        </strong>
        <span className="whitespace-nowrap">（{video.spec}）</span>
        <strong className={cn(PROMO_HIGHLIGHT, 'ml-1')}>查看套餐 ↗</strong>
      </span>
    </span>
  )
}

/** 只滚动链接文案，礼物图标和关闭按钮固定。 */
function AssistantPromoBanner() {
  const offer = OPENDESIGN_GO_PROMO
  const { video } = offer
  const [dismissed, setDismissed] = useState(() => {
    try {
      const ts = Number(localStorage.getItem(PROMO_DISMISS_KEY))
      return Number.isFinite(ts) && Date.now() - ts < PROMO_SNOOZE_MS
    } catch { return false }
  })
  if (dismissed) return null
  const usage = offer.models.map(model => `${model.value}（${model.name}）`).join('或 ')
  const snooze = () => {
    setDismissed(true)
    try { localStorage.setItem(PROMO_DISMISS_KEY, String(Date.now())) } catch { /* 存储不可用时仅本次关闭 */ }
  }
  return (
    <div className="assistant-promo flex min-w-0 flex-1 items-center gap-1 rounded-btn border border-amber-400/30 bg-amber-400/15 py-1 pl-1.5 pr-1 dark:border-amber-400/25 dark:bg-amber-400/10">
      <Gift role="img" aria-label="推广" className="h-3 w-3 shrink-0 text-amber-600 dark:text-amber-400" />
      <a
        href={OPENDESIGN_GO_URL}
        target="_blank"
        rel="noopener noreferrer sponsored"
        title={`OpenDesign Go · ${offer.monthly}，${offer.monthlyRenewal}。月用量最高折合 ${usage}。${offer.usageNote}。\n${video.headline}（${video.spec}）。${video.features}${video.alternatives}`}
        className="min-w-0 flex-1 overflow-clip text-[11px] leading-4 text-secondary transition-colors hover:text-foreground focus-visible:-outline-offset-2"
      >
        <span className="assistant-promo-track flex motion-safe:w-max motion-safe:min-w-[200%] motion-safe:whitespace-nowrap">
          <AssistantPromoMessage />
          <AssistantPromoMessage duplicate />
        </span>
      </a>
      <button
        onClick={snooze}
        title="关闭推广 (一周内不再显示)"
        aria-label="关闭推广 (一周内不再显示)"
        className="shrink-0 rounded-btn p-0.5 text-muted transition-colors hover:bg-elevated hover:text-foreground"
      >
        <X className="h-3 w-3" />
      </button>
    </div>
  )
}

function DrawerHeader({
  status,
  sessions,
  activeId,
  sending,
}: {
  status: AssistantStatus | null
  sessions: ReturnType<typeof useAssistantStore>['sessions']
  activeId: string
  sending: boolean
}) {
  const [menuOpen, setMenuOpen] = useState(false)
  const [settingsOpen, setSettingsOpen] = useState(false)

  return (
    <div className="assistant-header relative flex min-h-14 shrink-0 flex-wrap items-center gap-x-2 gap-y-1 border-b border-border px-4 py-2">
      <Sparkles className="h-4 w-4 shrink-0 text-accent" />
      <span className="shrink-0 text-sm font-semibold text-foreground">AI 助手</span>
      {status?.model && (
        <span
          className="min-w-0 max-w-[min(30%,calc(100%_-_232px))] truncate rounded-btn bg-elevated px-1.5 py-0.5 font-mono text-[10px] text-muted"
          title={`模型: ${status.model}\n供应商: ${status.provider ?? '-'}`}
        >
          {status.model}
        </span>
      )}
      <AssistantPromoBanner />
      <div className="ml-auto flex shrink-0 items-center gap-0.5">
        <div className="relative">
          <IconButton title="助手设置" onClick={() => { setSettingsOpen(v => !v); setMenuOpen(false) }} disabled={sending}>
            <SlidersHorizontal className="h-4 w-4" />
          </IconButton>
          {settingsOpen && <AssistantSettingsMenu onDone={() => setSettingsOpen(false)} />}
        </div>
        <div className="relative">
          <IconButton title="历史会话" onClick={() => { setMenuOpen(v => !v); setSettingsOpen(false) }} disabled={sending}>
            <History className="h-4 w-4" />
          </IconButton>
          {menuOpen && <SessionMenu sessions={sessions} activeId={activeId} onDone={() => setMenuOpen(false)} />}
        </div>
        <IconButton title="新对话" onClick={() => { newSession(); setMenuOpen(false); setSettingsOpen(false) }} disabled={sending}>
          <Plus className="h-4 w-4" />
        </IconButton>
        <IconButton title="关闭 (Esc)" onClick={closeAssistant}>
          <X className="h-4 w-4" />
        </IconButton>
      </div>
    </div>
  )
}

/** 助手设置: 毛玻璃遮罩 + 动作工具免确认开关。
 *
 * 毛玻璃遮罩默认开启: 打开时页面盖遮罩, 点击遮罩关闭助手; 关闭后恢复
 * 非模态 (边看行情边问)。免确认打开后 create_signal_strategy /
 * create_strategy / run_backtest / add_to_watchlist / sync_data 不再逐次
 * 弹确认卡, 直接执行。偏好存后端 preferences, 与设置页同源。
 */
function AssistantSettingsMenu({ onDone }: { onDone: () => void }) {
  const prefs = usePreferences()
  const qc = useQueryClient()
  const enabled = prefs.data?.assistant_auto_approve_actions ?? false
  const save = useMutation({
    mutationFn: (next: boolean) => api.updateAssistantAutoApprove(next),
    onSuccess: () => { qc.invalidateQueries({ queryKey: QK.preferences }) },
  })
  const maskEnabled = prefs.data?.assistant_mask_enabled ?? true
  const saveMask = useMutation({
    mutationFn: (next: boolean) => api.updateAssistantMask(next),
    onSuccess: () => { qc.invalidateQueries({ queryKey: QK.preferences }) },
  })

  return (
    <div className="absolute right-0 top-9 z-20 w-72 rounded-card border border-border bg-surface p-3 shadow-xl">
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="text-xs font-medium text-foreground">动作工具免确认</div>
          <div className="mt-1 text-[11px] leading-relaxed text-muted">
            打开后创建信号或策略、回测、加自选、数据补全可直接执行。向 AI 发送自选、持仓提醒、信号、扩展表目录或记录仍需逐次确认。
          </div>
        </div>
        <button
          type="button"
          role="switch"
          aria-checked={enabled}
          aria-label="动作工具免确认"
          disabled={save.isPending}
          onClick={() => save.mutate(!enabled)}
          className={cn(
            'relative mt-0.5 inline-flex h-5 w-9 shrink-0 cursor-pointer items-center rounded-full transition-colors duration-200 disabled:opacity-50',
            enabled ? 'bg-accent' : 'bg-border',
          )}
        >
          <span
            className={cn(
              'inline-block h-3.5 w-3.5 transform rounded-full bg-white shadow-sm transition-transform duration-200',
              enabled ? 'translate-x-[18px]' : 'translate-x-0.5',
            )}
          />
        </button>
      </div>
      {enabled && (
        <div className="mt-2 rounded-btn bg-warning/10 px-2 py-1.5 text-[10px] leading-relaxed text-warning">
          已开启: 助手会不经确认直接写入。轮次检查点仍然有效 (防止单轮无限调用)。
        </div>
      )}
      <div className="mt-3 flex items-start justify-between gap-2 border-t border-border/50 pt-3">
        <div className="min-w-0">
          <div className="text-xs font-medium text-foreground">毛玻璃遮罩</div>
          <div className="mt-1 text-[11px] leading-relaxed text-muted">
            打开时页面盖毛玻璃遮罩, 点击遮罩处关闭助手; 关闭后非模态, 可边看行情边问。
          </div>
        </div>
        <button
          type="button"
          role="switch"
          aria-checked={maskEnabled}
          aria-label="毛玻璃遮罩"
          disabled={saveMask.isPending}
          onClick={() => saveMask.mutate(!maskEnabled)}
          className={cn(
            'relative mt-0.5 inline-flex h-5 w-9 shrink-0 cursor-pointer items-center rounded-full transition-colors duration-200 disabled:opacity-50',
            maskEnabled ? 'bg-accent' : 'bg-border',
          )}
        >
          <span
            className={cn(
              'inline-block h-3.5 w-3.5 transform rounded-full bg-white shadow-sm transition-transform duration-200',
              maskEnabled ? 'translate-x-[18px]' : 'translate-x-0.5',
            )}
          />
        </button>
      </div>
      <div className="mt-2 flex items-center justify-between border-t border-border/50 pt-2">
        <span className="text-[10px] text-muted">更多 AI 配置在设置页</span>
        <button
          type="button"
          onClick={onDone}
          className="cursor-pointer rounded-btn px-2 py-0.5 text-[10px] text-muted transition-colors hover:bg-elevated hover:text-foreground"
        >
          关闭
        </button>
      </div>
    </div>
  )
}

/** 会话时间: 今天/昨天 + HH:MM, 年内 MM-DD HH:MM, 跨年带年份 */
function formatSessionTime(ts: number): string {
  const d = new Date(ts)
  const now = new Date()
  const hm = `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
  if (d.toDateString() === now.toDateString()) return `今天 ${hm}`
  const yesterday = new Date(now.getTime() - 86_400_000)
  if (d.toDateString() === yesterday.toDateString()) return `昨天 ${hm}`
  const md = `${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
  return d.getFullYear() === now.getFullYear() ? `${md} ${hm}` : `${d.getFullYear()}-${md}`
}

function SessionMenu({
  sessions,
  activeId,
  onDone,
}: {
  sessions: ReturnType<typeof useAssistantStore>['sessions']
  activeId: string
  onDone: () => void
}) {
  return (
    <>
      <div className="fixed inset-0 z-[61]" onClick={onDone} />
      <div className="absolute right-0 top-full z-[62] mt-1 max-h-72 w-60 overflow-y-auto rounded-card border border-border bg-surface p-1 shadow-xl">
        {sessions.length === 0 && (
          <div className="px-2 py-1.5 text-xs text-muted">暂无历史会话</div>
        )}
        {sessions.map(session => (
          <div
            key={session.id}
            className={cn(
              'group flex items-center gap-1 rounded-btn px-2 py-1.5 text-xs transition-colors duration-150 ease-smooth',
              session.id === activeId ? 'bg-elevated text-foreground' : 'text-secondary hover:bg-elevated/60 hover:text-foreground',
            )}
          >
            <button
              type="button"
              className="min-w-0 flex-1 cursor-pointer text-left"
              onClick={() => { selectSession(session.id); onDone() }}
              title={session.title}
            >
              <span className="block truncate">{session.title || '新对话'}</span>
              <span className="block text-[10px] leading-tight text-muted">
                {formatSessionTime(session.createdAt)}
              </span>
            </button>
            <button
              type="button"
              className="hidden cursor-pointer text-muted transition-colors duration-150 ease-smooth hover:text-danger group-hover:block"
              onClick={() => deleteSession(session.id)}
              title="删除会话"
            >
              <Trash2 className="h-3.5 w-3.5" />
            </button>
          </div>
        ))}
      </div>
    </>
  )
}

function IconButton({
  title,
  onClick,
  disabled,
  children,
}: {
  title: string
  onClick: () => void
  disabled?: boolean
  children: React.ReactNode
}) {
  return (
    <button
      type="button"
      title={title}
      aria-label={title}
      disabled={disabled}
      onClick={onClick}
      className="flex h-8 w-8 cursor-pointer items-center justify-center rounded-btn text-secondary transition-colors duration-150 ease-smooth hover:bg-elevated hover:text-foreground disabled:cursor-not-allowed disabled:opacity-40"
    >
      {children}
    </button>
  )
}

function MessageList({
  messages,
  sending,
  status,
  suggests,
}: {
  messages: DrawerMessages
  sending: boolean
  status: AssistantStatus | null
  suggests: QuickSuggest[]
}) {
  const scrollRef = useRef<HTMLDivElement>(null)
  const pinnedRef = useRef(true)
  const [showJump, setShowJump] = useState(false)

  useLayoutEffect(() => {
    const el = scrollRef.current
    if (el && pinnedRef.current) el.scrollTop = el.scrollHeight
  }, [messages])

  const onScroll = () => {
    const el = scrollRef.current
    if (!el) return
    const distance = el.scrollHeight - el.scrollTop - el.clientHeight
    pinnedRef.current = distance < 80
    setShowJump(distance >= 240)
  }

  const jumpToBottom = () => {
    const el = scrollRef.current
    if (el) el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' })
  }

  return (
    <div className="relative min-h-0 flex-1">
      <div ref={scrollRef} onScroll={onScroll} className="h-full space-y-4 overflow-y-auto px-5 py-4">
        {messages.length === 0 ? (
          <EmptyState status={status} suggests={suggests} />
        ) : (
          messages.map(message => (
            <AssistantMessageView key={message.id} message={message} onRetry={sending ? undefined : retryLast} />
          ))
        )}
      </div>
      <AnimatePresence>
        {showJump && (
          <motion.button
            type="button"
            initial={{ opacity: 0, y: 4 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0, y: 4 }}
            transition={{ duration: 0.15, ease: EASE_SMOOTH }}
            onClick={jumpToBottom}
            className="absolute bottom-3 left-1/2 flex h-7 w-7 -translate-x-1/2 cursor-pointer items-center justify-center rounded-full border border-border bg-elevated text-secondary shadow-md transition-colors duration-150 ease-smooth hover:text-foreground"
            title="回到底部"
          >
            <ArrowDown className="h-3.5 w-3.5" />
          </motion.button>
        )}
      </AnimatePresence>
    </div>
  )
}

/** 空会话建议分组的图标 (后端 suggests 的 group 字段驱动, 未匹配时兜底)。 */
const SUGGEST_GROUP_ICONS: Record<string, typeof TrendingUp> = {
  行情与大盘: TrendingUp,
  我的与个股: Star,
  策略与信号: FlaskConical,
  数据与扩展: Database,
}

function EmptyState({ status, suggests }: { status: AssistantStatus | null; suggests: QuickSuggest[] }) {
  const navigate = useNavigate()

  if (status && !status.configured) {
    return (
      <div className="rounded-card border border-warning/30 bg-warning/5 p-4 text-sm">
        <div className="flex items-center gap-1.5 font-medium text-warning">
          <Settings2 className="h-4 w-4" />
          AI 未配置
        </div>
        <p className="mt-1.5 text-secondary">AI 助手需要先配置 AI 供应商和 API Key 才能对话。</p>
        <button
          type="button"
          onClick={() => navigate('/settings?tab=ai')}
          className="mt-2 cursor-pointer rounded-btn bg-accent px-3 py-1.5 text-xs text-white transition-colors duration-150 ease-smooth hover:bg-accent/90"
        >
          去设置页配置
        </button>
      </div>
    )
  }

  if (status && !status.supports_tools) {
    return (
      <div className="rounded-card border border-warning/30 bg-warning/5 p-4 text-sm">
        <div className="flex items-center gap-1.5 font-medium text-warning">
          <Settings2 className="h-4 w-4" />
          当前供应商不支持工具调用
        </div>
        <p className="mt-1.5 text-secondary">
          AI 助手依赖工具调用能力({status.provider} 不支持), 请在设置页切换为 OpenAI 兼容模型。
        </p>
        <button
          type="button"
          onClick={() => navigate('/settings?tab=ai')}
          className="mt-2 cursor-pointer rounded-btn bg-accent px-3 py-1.5 text-xs text-white transition-colors duration-150 ease-smooth hover:bg-accent/90"
        >
          去设置页调整
        </button>
      </div>
    )
  }

  if (!suggests.length) {
    return (
      <p className="pt-8 text-center text-xs text-muted">
        问我任何关于行情、个股、策略、扩展数据或数据能力的问题。
      </p>
    )
  }

  // 按后端 group 字段分区, 保持原始顺序; 未分组的建议归入「更多」。
  const groups = new Map<string, QuickSuggest[]>()
  for (const suggest of suggests) {
    const key = suggest.group || '更多'
    groups.set(key, [...(groups.get(key) ?? []), suggest])
  }

  return (
    <div className="space-y-4 pb-2 pt-2">
      <div className="rounded-card border border-border bg-gradient-to-b from-accent/10 to-transparent px-4 py-4 text-center">
        <div className="mx-auto flex h-9 w-9 items-center justify-center rounded-full bg-accent/15 text-accent">
          <Bot className="h-4.5 w-4.5" />
        </div>
        <p className="mt-2 text-sm font-medium text-foreground">有什么可以帮你？</p>
        <p className="mt-1 text-xs text-muted">基于本地真实数据回答 · 每次取数都可展开核对</p>
      </div>

      {[...groups.entries()].map(([group, items]) => {
        const GroupIcon = SUGGEST_GROUP_ICONS[group] ?? Sparkles
        return (
          <div key={group} className="space-y-2">
            <div className="flex items-center gap-1.5 px-0.5 text-[11px] font-medium text-muted">
              <GroupIcon className="h-3.5 w-3.5" />
              {group}
            </div>
            <div className="flex flex-wrap gap-2">
              {items.map(suggest => (
                <button
                  key={suggest.id}
                  type="button"
                  onClick={() => sendMessage(suggest.prompt)}
                  className="max-w-full shrink-0 cursor-pointer rounded-card border border-border bg-base/60 px-3 py-2 text-left text-xs text-secondary transition-all duration-150 ease-smooth hover:border-accent/40 hover:bg-elevated hover:text-foreground"
                >
                  {suggest.label}
                </button>
              ))}
            </div>
          </div>
        )
      })}

      <div className="rounded-card border border-dashed border-border bg-base/40 px-3.5 py-3 text-xs">
        <div className="flex items-center gap-1.5 font-medium text-foreground">
          <Puzzle className="h-3.5 w-3.5 text-accent" />
          扩展内容同样可以问
        </div>
        <p className="mt-1 leading-relaxed text-secondary">
          扩展数据表、自定义策略与信号等扩展内容都能问答互动, 比如「我的扩展数据表里有什么」「看看最新一张的数据」。
          AI 助手本身也是一个 custom 扩展模块。
        </p>
      </div>
    </div>
  )
}

function InputArea({ sending, blocked }: { sending: boolean; blocked: boolean }) {
  const [text, setText] = useState('')
  const textareaRef = useRef<HTMLTextAreaElement>(null)

  const canSend = !sending && !blocked && text.trim().length > 0

  const submit = () => {
    if (!canSend) return
    sendMessage(text)
    setText('')
    if (textareaRef.current) textareaRef.current.style.height = 'auto'
  }

  const onKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault()
      submit()
    }
  }

  const autoGrow = () => {
    const el = textareaRef.current
    if (!el) return
    el.style.height = 'auto'
    el.style.height = `${Math.min(el.scrollHeight, 144)}px`
  }

  return (
    <div className="shrink-0 border-t border-border/60 bg-surface px-4 pb-3 pt-3">
      <div
        className={cn(
          'flex items-end gap-1.5 rounded-card border bg-base/60 p-1.5',
          'transition-[border-color,background-color,box-shadow] duration-200 ease-smooth',
          'focus-within:border-accent/50 focus-within:bg-base focus-within:ring-[3px] focus-within:ring-accent/10',
          blocked ? 'border-warning/30' : 'border-border',
        )}
      >
        <textarea
          ref={textareaRef}
          value={text}
          rows={1}
          disabled={blocked}
          placeholder={blocked ? '请先在设置页配置 AI' : '问点什么…'}
          onChange={e => { setText(e.target.value); autoGrow() }}
          onKeyDown={onKeyDown}
          className="max-h-36 min-h-[40px] flex-1 resize-none rounded-btn bg-transparent px-3 py-2 text-sm text-foreground outline-none placeholder:text-muted/80 disabled:cursor-not-allowed"
        />
        {sending ? (
          <button
            type="button"
            onClick={stopSending}
            title="停止生成"
            aria-label="停止生成"
            className="mr-0.5 mb-0.5 flex h-8 w-8 shrink-0 cursor-pointer items-center justify-center rounded-full border border-border bg-elevated text-secondary transition-all duration-150 ease-smooth hover:border-danger/40 hover:text-danger active:scale-95"
          >
            <Square className="h-3 w-3 fill-current" />
          </button>
        ) : (
          <button
            type="button"
            onClick={submit}
            disabled={!canSend}
            title="发送"
            aria-label="发送"
            className={cn(
              'mr-0.5 mb-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-full transition-all duration-150 ease-smooth active:scale-95',
              canSend
                ? 'cursor-pointer bg-accent text-white shadow-sm hover:bg-accent/90'
                // 空输入时退为幽灵态而非褪色实心块, 视觉重心不被锁死在右下角
                : 'cursor-default bg-elevated/60 text-muted',
            )}
          >
            <SendHorizontal className="h-4 w-4" />
          </button>
        )}
      </div>
      <div className="mt-2 flex items-center justify-between gap-2 px-1">
        <p className="text-[10px] leading-relaxed text-muted">
          消息和工具结果交给所选 AI 服务处理。AI 生成内容仅供研究，不构成投资建议。
        </p>
        <span className="shrink-0 text-[10px] text-muted/70">
          Enter 发送 · ⌘K 呼出 · 左缘拖拽调宽
        </span>
      </div>
    </div>
  )
}
