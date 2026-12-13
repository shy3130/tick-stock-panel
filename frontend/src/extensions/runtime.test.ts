// @vitest-environment node
import { describe, expect, it, vi } from 'vitest'
import { loadRuntimePageExtensions, packToExtension, runtimeBundleUrl, type PagePackExtension, type RuntimePageMeta } from './runtime'
import type { FrontendExtensionModule } from './types'

function pack(over: Partial<PagePackExtension> = {}): PagePackExtension {
  return {
    id: 'demo.hello',
    apiVersion: 1,
    routes: [{ id: 'hello', path: '/demo-hello', mount: () => {} }],
    navigation: [{ id: 'hello', routeId: 'hello', label: '演示' }],
    ...over,
  }
}

function recorder() {
  const calls: Record<string, () => Promise<FrontendExtensionModule>>[] = []
  return {
    calls,
    loadInto: async (m: Record<string, () => Promise<FrontendExtensionModule>>) => { calls.push(m) },
  }
}

describe('packToExtension: 契约校验与转换', () => {
  it('合法清单转换为注册表扩展: mount 包装为组件、图标解析为白名单组件', () => {
    const ext = packToExtension(pack({ navigation: [{ id: 'hello', routeId: 'hello', label: '演示', icon: 'Zap' }] }))
    expect(ext.id).toBe('demo.hello')
    expect(ext.routes?.[0].path).toBe('/demo-hello')
    expect(typeof ext.routes?.[0].component).toBe('function')
    expect(ext.navigation?.[0].label).toBe('演示')
  })

  it('非法形态抛出可定位错误(版本/id/路由/mount)', () => {
    expect(() => packToExtension(null)).toThrow('default 导出')
    expect(() => packToExtension({ ...pack(), apiVersion: 2 } as unknown as PagePackExtension)).toThrow('apiVersion')
    expect(() => packToExtension({ ...pack(), id: 'no-namespace' })).toThrow('命名空间')
    expect(() => packToExtension({ ...pack(), routes: [] })).toThrow('routes')
    expect(() => packToExtension({ ...pack(), navigation: [] })).toThrow('navigation')
    expect(() => packToExtension({ ...pack(), routes: [{ id: 'x', path: 'relative', mount: () => {} }] })).toThrow('绝对路径')
    expect(() => packToExtension({ ...pack(), routes: [{ id: 'x', path: '/x' }] as never })).toThrow('mount')
    expect(() => packToExtension({
      id: 'demo.slot', apiVersion: 1, slots: [{ name: 'invalid.slot' as never, id: 's1', mount: () => {} }],
    })).toThrow('插槽名不受支持')
    expect(() => packToExtension({
      id: 'demo.slot', apiVersion: 1, slots: [{ name: 'stock-preview.tabs', id: 'tab1', mount: () => {} }],
    })).toThrow('label')
    expect(() => packToExtension({
      id: 'demo.slot', apiVersion: 1,
      slots: [{ name: 'stock-preview.side-panels', id: 'side', label: ' ', mount: () => {} }],
    })).toThrow('label')
  })

  it('支持纯插槽 Page Pack（无需 routes/navigation）与混合包', () => {
    const pureSlot = packToExtension({
      id: 'demo.slot-only',
      apiVersion: 1,
      slots: [
        { name: 'abnormal.auction.extra', id: 's1', order: 20, mount: () => {} },
        { name: 'stock-preview.tabs', id: 't1', label: '自定义标签', mount: () => {} },
        { name: 'stock-preview.side-panels', id: 'side', label: '竞价', mount: () => {} },
      ],
    })
    expect(pureSlot.routes).toBeUndefined()
    expect(pureSlot.navigation).toBeUndefined()
    expect(pureSlot.slots).toHaveLength(3)
    expect(pureSlot.slots?.[0].name).toBe('abnormal.auction.extra')
    expect(pureSlot.slots?.[0].order).toBe(20)
    expect(typeof pureSlot.slots?.[0].component).toBe('function')
    expect((pureSlot.slots?.[1] as { label?: string }).label).toBe('自定义标签')
    expect(pureSlot.slots?.[2]).toMatchObject({ name: 'stock-preview.side-panels', label: '竞价' })
  })
})

describe('loadRuntimePageExtensions', () => {
  it('页面脚本不响应时仍完成启动，隔离故障且不迟到注册', async () => {
    vi.resetModules()
    const registry = await import('./registry')
    let finish!: (value: { default: PagePackExtension }) => void
    const pending = new Promise<{ default: PagePackExtension }>(resolve => { finish = resolve })
    try {
      await Promise.race([
        loadRuntimePageExtensions({
          fetchList: async () => [{ id: 'slow', enabled: true }, { id: 'ok', enabled: true }],
          importModule: url => url.includes('/slow/') ? pending : Promise.resolve({ default: pack() }),
          loadInto: registry.loadFrontendExtensions,
          timeoutMs: 10,
        }),
        new Promise((_, reject) => setTimeout(() => reject(new Error('启动被页面脚本阻塞')), 250)),
      ])
      registry.finalizeFrontendExtensions(new Set())
      expect(registry.getFrontendExtensionRoutes().map(r => r.path)).toEqual(['/demo-hello'])
      expect(registry.getFrontendExtensionLoadErrors()).toEqual([
        expect.objectContaining({ source: 'runtime:slow', error: 'timeout' }),
      ])
    } finally {
      finish({ default: pack({ id: 'late.page' }) })
    }
    await pending
    expect(registry.getFrontendExtensionRoutes()).toHaveLength(1)
  })
  it('整包页面必须属于已就绪的配套后端，不能注册其他扩展 ID', async () => {
    const rec = recorder()
    await loadRuntimePageExtensions({
      fetchList: async () => [{ id: 'package:demo.backend', managed_by: 'demo.backend', enabled: true }],
      importModule: async () => ({ default: pack() }),
      loadInto: rec.loadInto,
    })
    await expect(rec.calls[0]['runtime:package:demo.backend']()).rejects.toThrow('配套后端')
  })
  it('只加载已启用页面插件, loader 键带 runtime: 前缀且完成契约转换', async () => {
    const rec = recorder()
    await loadRuntimePageExtensions({
      fetchList: async () => [
        { id: 'a', enabled: true },
        { id: 'b', enabled: false },
      ] as RuntimePageMeta[],
      importModule: async () => ({ default: pack() }),
      loadInto: rec.loadInto,
    })
    expect(Object.keys(rec.calls[0])).toEqual(['runtime:a'])
    const m = await rec.calls[0]['runtime:a']()
    expect(m.default.id).toBe('demo.hello') // 已是注册表扩展形态
    expect(runtimeBundleUrl('a')).toBe('/api/ext-pages/a/bundle.js')
  })

  it('契约非法的包在 loader 内抛错 → 由注册表记入 loadErrors 而非炸启动', async () => {
    const rec = recorder()
    await loadRuntimePageExtensions({
      fetchList: async () => [{ id: 'bad', enabled: true }],
      importModule: async () => ({ default: { id: 'x' } }),
      loadInto: rec.loadInto,
    })
    await expect(rec.calls[0]['runtime:bad']()).rejects.toThrow('apiVersion')
  })

  it('清单为空时不触发注册', async () => {
    const rec = recorder()
    await loadRuntimePageExtensions({ fetchList: async () => [], importModule: async () => ({ default: pack() }), loadInto: rec.loadInto })
    expect(rec.calls).toHaveLength(0)
  })

  it('fail-open: 后端不可达/401/超时均静默返回, 不抛错', async () => {
    const rec = recorder()
    await loadRuntimePageExtensions({ fetchList: async () => { throw new Error('backend down') }, loadInto: rec.loadInto })
    await loadRuntimePageExtensions({ fetchList: async () => { throw new Error('401 未登录') }, loadInto: rec.loadInto })
    await loadRuntimePageExtensions({
      fetchList: () => new Promise(() => {}), // 永不 resolve
      timeoutMs: 10,
      loadInto: rec.loadInto,
    })
    expect(rec.calls).toHaveLength(0)
  })

  it('注册器抛错也不拖垮启动 (兜底 catch)', async () => {
    await expect(loadRuntimePageExtensions({
      fetchList: async () => [{ id: 'a', enabled: true }],
      importModule: async () => ({ default: pack() }),
      loadInto: async () => { throw new Error('boom') },
    })).resolves.toBeUndefined()
  })

  it('清单里的畸形条目被跳过', async () => {
    const rec = recorder()
    await loadRuntimePageExtensions({
      fetchList: async () => [null, { enabled: true }, { id: 'ok', enabled: true }] as unknown as RuntimePageMeta[],
      importModule: async () => ({ default: pack() }),
      loadInto: rec.loadInto,
    })
    expect(Object.keys(rec.calls[0])).toEqual(['runtime:ok'])
  })
})
