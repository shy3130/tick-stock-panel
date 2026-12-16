import { describe, expect, it } from 'vitest'
import type { Preferences } from '@/lib/api'
import {
  buildPushChannelOptions,
  resolveChannelDisplay,
  resolveFeishuWebhooks,
} from './pushChannels'

const makePrefs = (patch: Partial<Preferences> = {}): Preferences => ({
  ...patch,
} as Preferences)

describe('pushChannels', () => {
  it('老配置仅含 feishu_webhook_url 时自动归一化为默认飞书槽位', () => {
    const items = resolveFeishuWebhooks(makePrefs({
      feishu_webhook_url: 'https://open.feishu.cn/open-apis/bot/v2/hook/legacy',
      feishu_webhook_secret: 'sec',
    }))
    expect(items).toEqual([{
      id: 'feishu',
      name: '飞书',
      url: 'https://open.feishu.cn/open-apis/bot/v2/hook/legacy',
      secret: 'sec',
    }])
  })

  it('多飞书自定义名称在选项与徽章展示中实时生效且保持稳定 ID', () => {
    const prefs = makePrefs({
      feishu_webhooks: [
        { id: 'feishu', name: '总控主群', url: 'https://open.feishu.cn/open-apis/bot/v2/hook/a', secret: '' },
        { id: 'feishu:short', name: '短线异动群', url: 'https://open.feishu.cn/open-apis/bot/v2/hook/b', secret: '' },
        { id: 'feishu:etf', name: 'ETF群', url: '', secret: '' },
      ],
      wecom_webhook_url: 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=12345678901234567890',
    })

    const options = buildPushChannelOptions(prefs)
    expect(options.map(o => [o.id, o.label, o.configured])).toEqual([
      ['feishu', '总控主群', true],
      ['feishu:short', '短线异动群', true],
      ['feishu:etf', 'ETF群', false],
      ['wecom', '企业微信', true],
      ['custom', '第三方系统', false],
      ['email', '邮件', false],
    ])
    expect(resolveChannelDisplay('feishu:short', prefs)).toEqual({
      label: '短线异动群',
      configured: true,
      missing: false,
    })
  })

  it('历史规则引用已删除飞书通道时显式标出 missing 便于取消勾选', () => {
    const prefs = makePrefs({
      feishu_webhooks: [
        { id: 'feishu', name: '主群', url: 'https://open.feishu.cn/open-apis/bot/v2/hook/a', secret: '' },
      ],
    })
    const options = buildPushChannelOptions(prefs, ['feishu', 'feishu:deleted_1'])
    const missing = options.find(o => o.id === 'feishu:deleted_1')
    expect(missing).toMatchObject({
      id: 'feishu:deleted_1',
      configured: false,
      missing: true,
    })
    expect(resolveChannelDisplay('feishu:deleted_1', prefs).missing).toBe(true)
  })
})
