/** 赞助商链接与 RunningHub 折扣文案。模型列表只展示服务商本次返回的数据。
 *
 * /api/settings/ai/sponsor-models 返回每个模型的 discountRate
 * (1 = 原价, 0.3 = 3 折, 0.6 = 6 折)。这里按模型族聚合出真实折扣区间：
 * DeepSeek 各档模型折扣不同时显示 "3-6折"，相同时显示 "6折"。
 * 首次获取目录前，RunningHub 预设使用已核对的参考定价，不主动联网。
 *
 * 60s TTL + 单飞：只在用户主动查询后缓存，不重复打上游。
 */
import { useSyncExternalStore } from 'react'
import { api, type SponsorModelItem } from '@/lib/api'

export const OPENDESIGN_GO_URL = 'https://go.open-design.ai/?utm_source=affiliate&utm_medium=creator&utm_campaign=affiliate_evergreen&utm_content=aff_034&ref=61341905f15d4d15b32e225810ddfc7a'

// https://router.open-design.ai/zh/go/#pricing 同一份 Go 额度，分别按两款 Eco 模型折算。
export const OPENDESIGN_GO_PROMO = {
  monthly: '月付首月 $8',
  monthlyRenewal: '次月起 $10/月',
  usageNote: '按单一模型折算，额度不叠加',
  models: [
    { name: 'DeepSeek V4.1 Flash Eco', value: '$220', multiple: '27.5 倍' },
    { name: 'Kimi K3.2 Flash Eco', value: '$140', multiple: '17.5 倍' },
  ],
  // https://router.open-design.ai/zh/models/happywan-lite/ 480p 固定 5 秒，按 $0.002/秒计费。
  video: {
    headline: '视频生成低至 $0.01/条',
    spec: 'HappyWan Lite · 5 秒 · 480p',
    features: '支持文生视频和图生视频。',
    alternatives: '另有 Magi-2、HappyWan 可选。',
  },
} as const

const RUNNINGHUB_BASE = 'https://www.runninghub.ai/zh-cn/call-api'
const REFERRAL = '?source=github&inviteCode=edt5wh7c'
export const RUNNINGHUB_MODELS_URL = `${RUNNINGHUB_BASE}/llm/models${REFERRAL}`
export const RUNNINGHUB_MEDIA_URL = `${RUNNINGHUB_BASE}/search-api/standard-model${REFERRAL}`

// 赞助物料中的视频报价仅适用于 720p 在线工具，独立于对话模型的分时折扣。
export const RUNNINGHUB_PROMO = {
  catalog: '400+ 主流模型、8,000+ 版本',
  videoTool: 'Seedance 2.6 720p 在线工具',
  videoPrice: '0.15 元/秒',
  image: 'Seedream 5.5 文生图最高 4K',
} as const

const TTL_MS = 60_000

let cache: { at: number; items: SponsorModelItem[] } | null = null
let inflight: Promise<SponsorModelItem[]> | null = null
const listeners = new Set<() => void>()

function subscribe(listener: () => void) {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

/** 拉取模型定价 (带 TTL 缓存与并发合并)。失败直接抛出，由调用方决定回退。 */
export function loadSponsorModelItems(): Promise<SponsorModelItem[]> {
  if (cache && Date.now() - cache.at < TTL_MS) return Promise.resolve(cache.items)
  if (inflight) return inflight
  inflight = api.sponsorModels()
    .then(data => {
      const items = data.items ?? data.models.map(id => ({ id }))
      cache = { at: Date.now(), items }
      listeners.forEach(listener => listener())
      return items
    })
    .finally(() => { inflight = null })
  return inflight
}

/** 测试用: 清空模块级缓存 */
export function resetSponsorModelCache(): void {
  cache = null
  inflight = null
}

const fold = (rate: number) => Math.round(rate * 100) / 10

// 2026-12-23 核对自 https://llm.runninghub.ai/v1/models 的 pricing.timePricing.timeBands。
// 只用于首次展示。用户查过目录后，以最新成功响应为准，型号缺失时不补价格。
const flashReference = {
  id: 'deepseek/deepseek-v4.1-flash',
  offpeak_discount_rate: 0.3,
  busy_discount_rate: 0.6,
}

function flashOffer(): string | null {
  const model = cache ? cache.items.find(item => item.id === flashReference.id) : flashReference
  const off = model?.offpeak_discount_rate
  const busy = model?.busy_discount_rate
  if (off == null || busy == null || !(off > 0 && off < 1 && busy > 0 && busy < 1)) return null
  return `DeepSeek V4.1 Flash 闲时 ${fold(off)} 折，忙时 ${fold(busy)} 折`
}

export function useDeepSeekFlashOffer() {
  return useSyncExternalStore(subscribe, flashOffer)
}

/** 折扣率 → 中文折数: 0.6 → "6折", 0.35 → "3.5折", 0.3 → "3折" */
export function fmtFold(rate: number): string {
  return `${fold(rate)}折`
}

/** 模型族折扣区间: 0.3/0.6 → "3-6折"; 单一 0.6 → "6折"; 无折扣数据 → null
 *
 * 有忙闲时定价的模型取两档折扣 (忙时最高、闲时最低) 一并计入区间,
 * 例如忙时 6 折 / 闲时 3 折 → "3-6折"。
 */
export function discountRangeLabel(items: SponsorModelItem[], family = 'deepseek'): string | null {
  const needle = family.toLowerCase()
  const rates: number[] = []
  for (const m of items) {
    if (!m.id.toLowerCase().includes(needle)) continue
    for (const rate of [m.busy_discount_rate, m.offpeak_discount_rate, m.discount_rate]) {
      if (rate != null && Number.isFinite(rate) && rate > 0 && rate < 1) rates.push(rate)
    }
  }
  if (!rates.length) return null
  const lo = Math.min(...rates)
  const hi = Math.max(...rates)
  if (lo === hi) return fmtFold(lo)
  return `${fold(lo)}-${fmtFold(hi)}`
}

/** 某模型的忙闲时折扣文案: "忙时6折 · 闲时3折"; 无忙闲时定价 → null */
export function bandDiscountLabel(m: SponsorModelItem): string | null {
  const busy = m.busy_discount_rate
  const off = m.offpeak_discount_rate
  if (busy == null || off == null) return null
  return `忙时${fmtFold(busy)} · 闲时${fmtFold(off)}`
}

/** 全站最大优惠百分比: 最低折扣 0.3 → 70; 无折扣数据 → null */
export function maxDiscountPct(items: SponsorModelItem[]): number | null {
  const rates: number[] = []
  for (const m of items) {
    for (const rate of [m.busy_discount_rate, m.offpeak_discount_rate, m.discount_rate]) {
      if (rate != null && Number.isFinite(rate) && rate > 0 && rate < 1) rates.push(rate)
    }
  }
  if (!rates.length) return null
  return Math.round((1 - Math.min(...rates)) * 100)
}
