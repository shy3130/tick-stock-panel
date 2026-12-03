/**
 * AI 助手右缘磁吸标签 — 贴靠视口右侧边缘, 可沿纵轴拖动, 位置持久化(localStorage)。
 *
 * 交互约定: 按住纵向移动超过阈值(6px)进入拖拽, 拖拽期间直接改 DOM style.top
 * (60fps 手法, 与仓库 AiReportBubble 一致), 松手才提交 state + 持久化;
 * 未超过阈值视为点击, 切换助手面板。生成中显示脉冲状态点。
 */
import { useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { motion } from 'framer-motion'
import { Sparkles } from 'lucide-react'
import { cn } from '@/lib/cn'
import { getPageScale } from '@/lib/pageZoom'
import { toggleAssistant, useAssistantStore } from '../store'

const POS_STORAGE_KEY = 'assistant.dock.y.v1'
const TAB_HEIGHT = 54
const MARGIN_TOP = 64
const MARGIN_BOTTOM = 24
const DRAG_THRESHOLD = 6

/** 页面缩放 (#root transform scale): 视觉坐标(getBoundingClientRect/clientY) 与
 * 布局坐标(style.top) 在 scale≠1 时相差 scale 倍, 拖拽换算必须经过它,
 * 否则 90% 缩放下每次拖动标签会向上跳约 11%。 */
function pageZoom(): number {
  return getPageScale()
}

function clampY(y: number): number {
  // innerHeight 是视觉像素, y 是布局坐标 (style.top) — 边界须除以 zoom 换算。
  const z = pageZoom()
  const maxY = Math.max(MARGIN_TOP, window.innerHeight / z - TAB_HEIGHT - MARGIN_BOTTOM)
  return Math.min(Math.max(y, MARGIN_TOP), maxY)
}

function loadY(): number {
  try {
    const raw = localStorage.getItem(POS_STORAGE_KEY)
    if (raw) {
      const parsed = JSON.parse(raw) as unknown
      if (typeof parsed === 'number' && Number.isFinite(parsed)) {
        return clampY(parsed)
      }
    }
  } catch { /* 存储不可用时用默认位置 */ }
  const z = pageZoom()
  return clampY(Math.round((window.innerHeight / z) * 0.62))
}

function saveY(y: number) {
  try {
    localStorage.setItem(POS_STORAGE_KEY, JSON.stringify(Math.round(y)))
  } catch { /* 存储不可用时仅内存态 */ }
}

export function AssistantFloatingButton() {
  const { open, sending, fabVisible } = useAssistantStore()
  const [y, setY] = useState<number>(() => loadY())
  const tabRef = useRef<HTMLButtonElement>(null)
  const dragRef = useRef({ active: false, moved: false, offsetY: 0 })
  const suppressClickRef = useRef(false)

  // 视口变化后把右缘标签夹回可见区域。
  useEffect(() => {
    const onResize = () => setY(prev => clampY(prev))
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])

  // 关闭显示时不渲染 (须在全部 hooks 之后 return, 避免 hooks 数量变化)。
  if (!fabVisible) return null

  const onPointerDown = (event: React.PointerEvent<HTMLButtonElement>) => {
    const rect = tabRef.current?.getBoundingClientRect()
    if (!rect) return
    event.currentTarget.setPointerCapture(event.pointerId)
    const z = pageZoom()
    dragRef.current = {
      active: true,
      moved: false,
      offsetY: (event.clientY - rect.top) / z,
    }
  }
  const onPointerMove = (event: React.PointerEvent<HTMLButtonElement>) => {
    const drag = dragRef.current
    if (!drag.active) return
    const el = tabRef.current
    if (!el) return
    const z = pageZoom()
    const nextY = clampY(event.clientY / z - drag.offsetY)
    if (!drag.moved) {
      if (Math.abs(nextY - y) <= DRAG_THRESHOLD) return
      drag.moved = true
    }
    // 拖拽期间直接改 DOM, 不触发 React 渲染。
    el.style.top = `${nextY}px`
  }
  const onPointerUp = () => {
    const drag = dragRef.current
    if (!drag.active) return
    drag.active = false
    if (!drag.moved) return
    suppressClickRef.current = true
    const rect = tabRef.current?.getBoundingClientRect()
    if (rect) {
      const z = pageZoom()
      const finalY = clampY(rect.top / z)
      setY(finalY)
      saveY(finalY)
    }
  }
  const onClick = () => {
    if (suppressClickRef.current) {
      suppressClickRef.current = false
      return
    }
    toggleAssistant()
  }

  // Portal 到 #root (缩放层): 与 Modal 同层叠上下文, z 序不变 (弹窗 z-50 盖住标签 z-30)。
  // 挂载点在侧栏 aside 内, 移动端 aside 带 transform 会让 fixed 相对 aside 定位并被
  // overflow-hidden 裁剪; #root 的 transform 同理, 但 #root 占满视口且不裁剪, 等价于视口。
  return createPortal(
    <motion.button
      ref={tabRef}
      type="button"
      initial={{ x: 16, opacity: 0 }}
      animate={{ x: 0, opacity: 1 }}
      transition={{ duration: 0.2, ease: [0.16, 1, 0.3, 1] }}
      onClick={onClick}
      onPointerDown={onPointerDown}
      onPointerMove={onPointerMove}
      onPointerUp={onPointerUp}
      onLostPointerCapture={onPointerUp}
      title="AI 助手 (⌘K / Ctrl+K · 可上下拖动)"
      aria-label="AI 助手"
      style={{ top: y }}
      className={cn(
        // z-30 = 常驻入口层: 在页面内容之上, 但低于 z-40 遮罩与 z-50 弹窗 —
        // 弹窗打开时标签被盖住, 不再遮挡弹窗内容 (与 AiConfigEntry 同层)。
        'group fixed right-0 z-30 flex w-7 touch-none cursor-pointer flex-col items-center justify-center gap-1',
        'rounded-l-btn border border-r-0 border-border/90 bg-surface/95 py-2.5 backdrop-blur-md',
        'shadow-[0_2px_10px_rgba(0,0,0,0.08)] dark:shadow-[0_2px_12px_rgba(0,0,0,0.35)]',
        'transition-colors duration-150 ease-smooth',
        'hover:border-[#8B5CF6]/50 hover:bg-elevated',
        'focus-visible:outline focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-[#8B5CF6]',
        open && 'border-[#8B5CF6]/60 bg-elevated',
      )}
    >
      {/* 左侧品牌紫细指示条: 与主界面电光蓝区分, 强化 AI 能力视觉识别 */}
      <span
        aria-hidden="true"
        className={cn(
          'pointer-events-none absolute inset-y-2 left-0 w-[2px] rounded-r-full transition-colors duration-150',
          open ? 'bg-[#8B5CF6]' : 'bg-[#8B5CF6]/35 group-hover:bg-[#8B5CF6]',
        )}
      />
      <Sparkles className="h-3.5 w-3.5 text-[#7C3AED] transition-transform duration-150 ease-smooth group-hover:scale-110 dark:text-[#A78BFA]" />
      <span className="select-none font-mono text-[9px] font-medium leading-none tracking-wider text-secondary transition-colors group-hover:text-foreground">
        AI
      </span>
      {/* 悬停左侧滑出快捷提示 (按下拖拽时自动隐藏, 不干扰命中区) */}
      <span
        aria-hidden="true"
        className={cn(
          'pointer-events-none absolute right-full mr-2 flex items-center gap-1.5 whitespace-nowrap',
          'rounded-btn border border-border bg-surface/95 px-2 py-1 text-[11px] font-medium text-foreground shadow-md backdrop-blur-md',
          'translate-x-1 opacity-0 transition-all duration-150 ease-smooth',
          'group-hover:translate-x-0 group-hover:opacity-100 group-focus-visible:translate-x-0 group-focus-visible:opacity-100',
          'group-active:opacity-0',
        )}
      >
        <span>AI 助手</span>
        <kbd className="rounded border border-border bg-elevated px-1 py-px font-mono text-[10px] text-muted">⌘K</kbd>
      </span>
      {sending && (
        <span
          className="absolute -left-1 -top-1 h-2.5 w-2.5 animate-pulse rounded-full border-2 border-surface bg-warning"
          title="生成中"
        />
      )}
    </motion.button>,
    document.getElementById('root') ?? document.body,
  )
}
