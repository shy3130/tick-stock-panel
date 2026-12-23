/**
 * 外部推送渠道归一化工具 — 统一飞书多通道、企业微信、第三方 Webhook、邮件的列表与展示名。
 *
 * 所有消费方 (设置页、监控规则编辑器、规则列表、复盘页、点位提醒弹窗) 共用此模块,
 * 避免各页面各自硬编码 'feishu' 单通道逻辑。
 */
import type { FeishuWebhookItem, Preferences } from './api'

export const FEISHU_CHANNEL_DEFAULT = 'feishu'
export const FEISHU_CHANNEL_PREFIX = 'feishu:'
export const MAX_FEISHU_WEBHOOKS = 10
export const FEISHU_NAME_MAX_LEN = 40
export const FEISHU_WEBHOOK_URL_PREFIX = 'https://open.feishu.cn/open-apis/bot/v2/hook/'
export const PAPER_WEBHOOK_DEFAULT_CHANNELS: readonly string[] = ['feishu', 'wecom', 'custom']

export interface PushChannelOption {
  id: string
  kind: 'feishu' | 'wecom' | 'custom' | 'email'
  label: string
  subtitle: string
  configured: boolean
  /** 规则或配置中仍勾选着已被删除的飞书通道 ID */
  missing?: boolean
}

export function isFeishuChannel(channel: string): boolean {
  return channel === FEISHU_CHANNEL_DEFAULT || channel.startsWith(FEISHU_CHANNEL_PREFIX)
}

export function isEmailSmtpConfigured(prefs?: Preferences | null): boolean {
  const cfg = prefs?.email_smtp_config
  return !!(
    cfg?.host
    && cfg.from_address
    && cfg.to_addresses.length > 0
    && (!cfg.username || prefs?.email_smtp_password_set)
  )
}

/** 归一化飞书通道列表 (兼容老后端缺 feishu_webhooks 字段时自动从单值字段回填)。 */
export function resolveFeishuWebhooks(prefs?: Preferences | null): FeishuWebhookItem[] {
  const raw = prefs?.feishu_webhooks
  if (Array.isArray(raw) && raw.length > 0) {
    return raw.map((item, idx) => ({
      id: item.id || (idx === 0 ? FEISHU_CHANNEL_DEFAULT : `${FEISHU_CHANNEL_PREFIX}${idx + 1}`),
      name: (item.name || '').trim() || (idx === 0 ? '飞书' : `飞书 ${idx + 1}`),
      url: (item.url || '').trim(),
      secret: (item.secret || '').trim(),
    }))
  }
  return [
    {
      id: FEISHU_CHANNEL_DEFAULT,
      name: '飞书',
      url: (prefs?.feishu_webhook_url || '').trim(),
      secret: (prefs?.feishu_webhook_secret || '').trim(),
    },
  ]
}

export function resolvePaperWebhookChannels(prefs?: Preferences | null): string[] {
  if (Array.isArray(prefs?.paper_webhook_channels)) {
    return prefs.paper_webhook_channels
  }
  return [...PAPER_WEBHOOK_DEFAULT_CHANNELS]
}

/**
 * 构建完整外部推送渠道选项 (所有飞书通道 + 企业微信 + 第三方系统 + 邮件)。
 * 若 selectedChannels 里存在已被删除的飞书通道 ID, 会追加 missing=true 项供用户识别并取消勾选。
 */
export function buildPushChannelOptions(
  prefs?: Preferences | null,
  selectedChannels?: readonly string[] | null,
): PushChannelOption[] {
  const feishuItems = resolveFeishuWebhooks(prefs)
  const options: PushChannelOption[] = feishuItems.map(item => ({
    id: item.id,
    kind: 'feishu',
    label: item.name,
    subtitle: '飞书 Webhook',
    configured: !!item.url,
  }))

  options.push(
    {
      id: 'wecom',
      kind: 'wecom',
      label: '企业微信',
      subtitle: '群推送 Webhook',
      configured: !!prefs?.wecom_webhook_url,
    },
    {
      id: 'custom',
      kind: 'custom',
      label: '第三方系统',
      subtitle: 'JSON Webhook',
      configured: !!prefs?.custom_webhook_url,
    },
    {
      id: 'email',
      kind: 'email',
      label: '邮件',
      subtitle: 'SMTP',
      configured: isEmailSmtpConfigured(prefs),
    },
  )

  const known = new Set(options.map(item => item.id))
  for (const ch of selectedChannels ?? []) {
    if (!ch || known.has(ch)) continue
    known.add(ch)
    if (isFeishuChannel(ch)) {
      const slug = ch.slice(FEISHU_CHANNEL_PREFIX.length)
      options.push({
        id: ch,
        kind: 'feishu',
        label: `已删除飞书 (${slug})`,
        subtitle: '飞书 Webhook · 已删除',
        configured: false,
        missing: true,
      })
    }
  }
  return options
}

/** 按通道 ID 解析可读展示名与配置状态 (用于规则列表徽章、摘要提示等)。 */
export function resolvePushChannelMeta(
  channelId: string,
  prefs?: Preferences | null,
): PushChannelOption {
  const options = buildPushChannelOptions(prefs, [channelId])
  const found = options.find(item => item.id === channelId)
  if (found) return found
  return {
    id: channelId,
    kind: 'custom',
    label: channelId,
    subtitle: '',
    configured: false,
    missing: true,
  }
}

export function resolveChannelDisplay(
  channelId: string,
  prefs?: Preferences | null,
): { label: string; configured: boolean; missing: boolean } {
  const meta = resolvePushChannelMeta(channelId, prefs)
  return { label: meta.label, configured: meta.configured, missing: !!meta.missing }
}
