// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { createRoot, type Root } from 'react-dom/client'
import { act } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { DataDirCard } from './DataDirCard'
import { api } from '@/lib/api'
import type { DataDirStatus, DataDirPreflightResult } from '@/lib/api'

vi.mock('@/components/Toast', () => ({
  toast: vi.fn(),
}))

function makeStatus(overrides: Partial<DataDirStatus> = {}): DataDirStatus {
  return {
    data_dir: '/Users/test/Library/Application Support/TSP',
    deployment_mode: 'desktop',
    source: 'default',
    pinned: false,
    env_overridden: false,
    can_modify_in_ui: true,
    can_auto_migrate: true,
    default_data_dir: '/Users/test/Library/Application Support/TSP',
    previous_data_dir: null,
    previous_cleanup_pending: false,
    previous_dir_stats: null,
    pending_migration: null,
    source_stats: { bytes: 2 * 1024 ** 3, files: 1200 },
    disk_stats: { free_bytes: 50 * 1024 ** 3, total_bytes: 256 * 1024 ** 3 },
    ...overrides,
  }
}

function makePreflight(overrides: Partial<DataDirPreflightResult> = {}): DataDirPreflightResult {
  return {
    ok: true,
    mode: 'migrate',
    requested_target: '/Volumes/SSD',
    resolved_target: '/Volumes/SSD/TSP-Data',
    auto_appended_subdir: true,
    errors: [],
    warnings: [],
    source_stats: { bytes: 2 * 1024 ** 3, files: 1200 },
    disk_stats: {
      target_free_bytes: 200 * 1024 ** 3,
      target_total_bytes: 1000 * 1024 ** 3,
      required_bytes: 3 * 1024 ** 3,
      same_device: false,
    },
    active_tasks: [],
    ...overrides,
  }
}

describe('DataDirCard', () => {
  let host: HTMLDivElement
  let root: Root
  let client: QueryClient

  beforeEach(() => {
    Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
    vi.useFakeTimers()
    host = document.createElement('div')
    document.body.appendChild(host)
    root = createRoot(host)
    client = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    })
  })

  afterEach(async () => {
    await act(async () => {
      root.unmount()
    })
    client.clear()
    host.remove()
    vi.clearAllTimers()
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  async function tick() {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30)
    })
  }

  async function renderCard() {
    await act(async () => {
      root.render(
        <QueryClientProvider client={client}>
          <DataDirCard />
        </QueryClientProvider>,
      )
    })
    await tick()
  }

  it('renders current data directory, cleanup banner, and requires warning confirmation before apply', async () => {
    vi.spyOn(api, 'dataDirStatus').mockResolvedValue(
      makeStatus({
        pinned: true,
        source: 'desktop_config',
        previous_data_dir: '/Users/test/old-tsp',
        previous_cleanup_pending: true,
        cleanup_ticket: 'verified-1',
        previous_dir_stats: { bytes: 1024 ** 3, files: 500 },
      }),
    )
    const preflightSpy = vi.spyOn(api, 'dataDirPreflight').mockResolvedValue(
      makePreflight({
        warnings: [{ code: 'EXFAT_OR_NO_HARDLINK', message: '目标磁盘不支持硬链接' }],
      }),
    )
    const applySpy = vi.spyOn(api, 'dataDirApply').mockResolvedValue({
      ok: true,
      action: 'migrate',
      migration_id: 'mig_1',
      target: '/Volumes/SSD/TSP-Data',
      restarting: true,
      message: '正在优雅停服并切入离线迁移窗口',
    })

    await renderCard()
    expect(host.textContent).toContain('/Users/test/Library/Application Support/TSP')
    expect(host.textContent).toContain('清理旧目录释放空间')

    // Open migration dialog
    const openBtn = [...host.querySelectorAll('button')].find((b) =>
      b.textContent?.includes('迁移 / 更改目录'),
    )
    expect(openBtn).toBeTruthy()
    await act(async () => {
      openBtn!.click()
    })
    await tick()

    // Type path and click preflight
    const input = host.querySelector('input[type="text"]') as HTMLInputElement
    expect(input).toBeTruthy()
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set
      setter?.call(input, '/Volumes/SSD')
      input.dispatchEvent(new Event('input', { bubbles: true }))
    })
    const checkBtn = [...host.querySelectorAll('button')].find((b) => b.textContent?.includes('开始预检'))
    await act(async () => {
      checkBtn!.click()
    })
    await tick()

    expect(preflightSpy).toHaveBeenCalledWith({
      target_dir: '/Volumes/SSD',
      mode: 'migrate',
      auto_append_subdir: true,
    })
    expect(host.textContent).toContain('已自动隔离到 TSP-Data 子目录')

    // Confirm button disabled until warning checkbox is ticked
    const confirmBtn = [...host.querySelectorAll('button')].find((b) =>
      b.textContent?.includes('确认停服并开始离线迁移'),
    ) as HTMLButtonElement
    expect(confirmBtn.disabled).toBe(true)

    const checkbox = host.querySelector('input[type="checkbox"]') as HTMLInputElement
    await act(async () => {
      checkbox.click()
    })
    await tick()
    expect(confirmBtn.disabled).toBe(false)

    await act(async () => {
      confirmBtn.click()
    })
    await tick()

    expect(applySpy).toHaveBeenCalledWith({
      target_dir: '/Volumes/SSD/TSP-Data',
      mode: 'migrate',
      auto_append_subdir: false,
      confirmed_warnings: ['EXFAT_OR_NO_HARDLINK'],
    })
    expect(host.textContent).toContain('正在优雅停服并切入离线迁移窗口')
  })

  it('shows read-only Docker guidance without modify button', async () => {
    vi.spyOn(api, 'dataDirStatus').mockResolvedValue(
      makeStatus({
        data_dir: '/app/data',
        deployment_mode: 'docker',
        source: 'env',
        env_overridden: true,
        can_modify_in_ui: false,
        can_auto_migrate: false,
      }),
    )

    await renderCard()
    expect(host.textContent).toContain('HOST_DATA_DIR')
    expect(host.textContent).not.toContain('迁移 / 更改目录')
  })

  function button(label: string) {
    return [...host.querySelectorAll('button')].find((b) => b.textContent?.includes(label))!
  }

  async function click(label: string) {
    await act(async () => button(label).click())
    await tick()
  }

  async function edit(value: string) {
    const input = host.querySelector('input[type="text"]') as HTMLInputElement
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, value)
      input.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await tick()
  }

  it.each(['path', 'mode', 'same path again'])('ignores late preflight after changing %s', async (change) => {
    vi.spyOn(api, 'dataDirStatus').mockResolvedValue(makeStatus())
    let release!: (r: DataDirPreflightResult) => void
    vi.spyOn(api, 'dataDirPreflight').mockReturnValue(new Promise((resolve) => { release = resolve }))
    const apply = vi.spyOn(api, 'dataDirApply')
    await renderCard()
    await click('迁移 / 更改目录')
    await edit('/Volumes/SSD')
    await click('开始预检')
    if (change === 'mode') {
      await click('直接绑定已有目录')
    } else {
      await edit('/Volumes/new')
      if (change === 'same path again') await edit('/Volumes/SSD')
    }
    await act(async () => release(makePreflight()))
    await tick()
    const label = change === 'mode' ? '确认绑定并重启' : '确认停服并开始离线迁移'
    expect(button(label).disabled).toBe(true)
    expect(host.textContent).not.toContain('已自动隔离到 TSP-Data 子目录')
    await click(label)
    expect(apply).not.toHaveBeenCalled()
  })

  it.each([false, true])('hides cleanup without a verified ticket even if pending is %s', async (pending) => {
    vi.spyOn(api, 'dataDirStatus').mockResolvedValue(
      makeStatus({ previous_data_dir: '/old', previous_cleanup_pending: pending }),
    )
    await renderCard()
    expect(host.textContent).not.toContain('清理旧目录释放空间')
  })

  it('requires fresh confirmation for each backup and sends its ticket', async () => {
    const backup = { previous_data_dir: '/old', previous_cleanup_pending: true }
    const status = vi.spyOn(api, 'dataDirStatus').mockResolvedValue(
      makeStatus({ ...backup, cleanup_ticket: 'first' }),
    )
    const cleanup = vi.spyOn(api, 'dataDirCleanupPrevious').mockResolvedValue({ ok: true, action: 'deleted' })
    await renderCard()
    await click('清理旧目录释放空间')
    expect(cleanup).not.toHaveBeenCalled()
    status.mockResolvedValue(makeStatus({ ...backup, cleanup_ticket: 'next' }))
    await act(async () => { await client.invalidateQueries() })
    await tick()
    expect(host.textContent).not.toContain('确认永久删除旧目录')
    await click('清理旧目录释放空间')
    await click('确认永久删除旧目录')
    expect(cleanup).toHaveBeenCalledExactlyOnceWith('delete', 'next')
  })

  it('keeps a persistent notice with backup path when cleanup returns partial', async () => {
    const status = vi.spyOn(api, 'dataDirStatus').mockResolvedValue(
      makeStatus({
        pinned: true,
        source: 'desktop_config',
        previous_data_dir: '/Users/test/old-tsp',
        previous_cleanup_pending: true,
        cleanup_ticket: 'ticket-partial-1',
      }),
    )
    vi.spyOn(api, 'dataDirCleanupPrevious').mockResolvedValue({
      ok: false,
      action: 'partial',
      previous_data_dir: '/Users/test/.tsp-cleanup-abc/backup',
      message: '清理中止（发现新文件），剩余文件保留在 /Users/test/.tsp-cleanup-abc/backup',
    })

    await renderCard()
    await click('清理旧目录释放空间')
    // Once partial cleanup runs, backend clears previous_cleanup_pending
    status.mockResolvedValue(
      makeStatus({
        pinned: true,
        source: 'desktop_config',
        previous_data_dir: '/Users/test/old-tsp',
        previous_cleanup_pending: false,
        cleanup_ticket: null,
      }),
    )
    await click('确认永久删除旧目录')

    expect(host.textContent).not.toContain('清理旧目录释放空间')
    expect(host.textContent).toContain('旧目录清理未完全完成，剩余文件已保留')
    expect(host.textContent).toContain('/Users/test/.tsp-cleanup-abc/backup')

    const closeBtn = host.querySelector('button[aria-label="关闭残留备份提示"]') as HTMLButtonElement
    expect(closeBtn).toBeTruthy()
    await act(async () => closeBtn.click())
    await tick()
    expect(host.textContent).not.toContain('/Users/test/.tsp-cleanup-abc/backup')
  })

  it('does not abort delete cleanup at the default 30s request timeout', async () => {
    let seenSignal: AbortSignal | null | undefined
    vi.spyOn(globalThis, 'fetch').mockImplementation((_url, init) => {
      seenSignal = init?.signal
      return Promise.resolve(
        new Response(JSON.stringify({ ok: true, action: 'deleted' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      )
    })

    const res = await api.dataDirCleanupPrevious('delete', 'a'.repeat(32))
    expect(res.ok).toBe(true)
    expect(seenSignal).toBeUndefined()
  })
})
