import { useState, useEffect, useRef, type ReactNode } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import {
  Save, Loader2, Check, Wifi, Eye, EyeOff, Shield,
  Shuffle, ExternalLink, Trash2, FileCog, RefreshCw,
  ChevronDown, Sparkles, Copy, SlidersHorizontal,
} from 'lucide-react'
import { useSettings } from '@/lib/useSharedQueries'
import { api, type SettingsState, type SponsorModelItem } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { AnchorWrap } from '@/lib/useCardFlash'
import { copyText } from '@/lib/clipboard'
import { DEEPSEEK_FALLBACK_RANGE, MAX_DISCOUNT_FALLBACK_PCT, bandDiscountLabel, discountRangeLabel, loadSponsorModelItems, maxDiscountPct, useSponsorModelItems } from '@/lib/sponsor-discount'
import codexLogo from './ai-logos/codex.svg'
import deepseekLogo from './ai-logos/deepseek.svg'
import glmLogo from './ai-logos/glm.png'
import modelflareLogo from './ai-logos/modelflare.png'
import modelgoLogo from './ai-logos/modelgo.svg'
import openDesignLogo from './ai-logos/opendesign.svg'
import qwenLogo from './ai-logos/qwen.svg'
import runningHubLogo from './ai-logos/runninghub.png'
import x6Logo from './ai-logos/x6.png'

// 折扣率 → 中文折数: 0.6→"6折", 0.35→"3.5折", 0.2→"2折"
const fmtDiscount = (rate: number) => {
  const fold = Math.round(rate * 100) / 10
  return `${Number.isInteger(fold) ? fold : fold.toFixed(1)}折`
}

// 上下文长度 → 紧凑显示: 1050000→"1M", 262144→"256K"
const fmtContext = (n?: number | null) => {
  if (!n || n <= 0) return ''
  if (n >= 1_000_000) return `${+(n / 1_000_000).toFixed(1)}M`
  if (n >= 1_000) return `${Math.round(n / 1_000)}K`
  return String(n)
}

// 统一的输入框样式(与项目其他设置页一致)
const INPUT_CLS =
  'w-full h-9 px-2.5 rounded-lg bg-base border-0 ring-1 ring-border/30 text-xs font-mono text-foreground placeholder:text-muted/30 focus:outline-none focus:ring-2 focus:ring-accent/30 transition-shadow'

// 空/非法输入 → undefined (后端保持原值), 合法正整数 → int
const toPositiveInt = (v: string) => {
  const n = parseInt(v, 10)
  return Number.isInteger(n) && n > 0 ? n : undefined
}

// 允许 0 (0=关闭): 轮次检查点等"0 有语义"的数值输入
const toIntAllowZero = (v: string) => {
  const n = parseInt(v, 10)
  return Number.isInteger(n) && n >= 0 ? n : undefined
}

const CODEX_PROVIDER = 'codex_cli'
const OPENAI_PROVIDER = 'openai'
const OPENAI_COMPAT_PROVIDER = 'openai_compat'
const CODEX_COMMAND = 'codex'
const DEFAULT_CODEX_MODEL = 'gpt-5.6-sol'
const DEFAULT_CODEX_REASONING_EFFORT = 'xhigh'
const DEFAULT_REASONING_EFFORT = 'high'
const EMPTY_CUSTOM_DRAFT = { provider: OPENAI_COMPAT_PROVIDER, baseUrl: '', model: '', protocol: 'chat_completions' }
const SAVED_CODEX_OPTION_VALUE = '__saved_codex_config__'
const CODEX_REASONING_LABELS: Record<string, string> = {
  high: '高',
  xhigh: '极高',
}

type CodexModelOption = { label: string; value: string; model: string; effort: string; hint: string }

const CODEX_MODEL_OPTIONS: CodexModelOption[] = [
  { label: 'GPT-5.6 Sol · 极高（推荐）', value: 'gpt-5.6-sol:xhigh', model: 'gpt-5.6-sol', effort: 'xhigh', hint: '旗舰档，适合复杂金融分析与专业任务' },
  { label: 'GPT-5.6 Terra · 极高', value: 'gpt-5.6-terra:xhigh', model: 'gpt-5.6-terra', effort: 'xhigh', hint: '平衡智能、速度与使用成本' },
  { label: 'GPT-5.6 Luna · 极高', value: 'gpt-5.6-luna:xhigh', model: 'gpt-5.6-luna', effort: 'xhigh', hint: '适合成本敏感与高频分析任务' },
  { label: 'gpt-5.5 · 高', value: 'gpt-5.5:high', model: 'gpt-5.5', effort: 'high', hint: '使用 gpt-5.5 + high 推理档' },
  { label: 'gpt-5.5 · 极高', value: 'gpt-5.5:xhigh', model: 'gpt-5.5', effort: 'xhigh', hint: '使用 gpt-5.5 + xhigh 推理档' },
  { label: '跟随本机 Codex 默认', value: '', model: '', effort: '', hint: '使用本机 Codex CLI 配置的默认模型与推理强度' },
]

const codexModelLabel = (model?: string, effort?: string) => {
  if (!model && !effort) return '默认模型'
  const modelLabel = model || '默认模型'
  const effortLabel = effort ? CODEX_REASONING_LABELS[effort] ?? effort : ''
  return effortLabel ? `${modelLabel} · ${effortLabel}` : modelLabel
}

type AiPreset = {
  label: string
  logo: string | null
  logoClassName?: string
  keyPlaceholder?: string
  provider?: string
  url: string
  model: string
  protocol?: 'chat_completions' | 'responses'
  codexCommand?: string
  website: string
  websiteLabel: string
  description: ReactNode
  custom?: boolean
  sponsor?: boolean
  modelCatalog?: 'runninghub'
}

// 预设卡副行: 服务端点一眼可辨 (自定义/本机 CLI 无域名时给语义文案)
const presetMeta = (p: AiPreset) => {
  if (p.custom) return '手动配置'
  if (p.provider === CODEX_PROVIDER) return '本机 codex exec'
  try {
    return new URL(p.url).hostname
  } catch {
    return p.url
  }
}

/** Modelflare 优惠码: 点击一键复制, 保持 code 节点纯文本便于选中与测试。 */
function ModelflareCoupon({ code }: { code: string }) {
  const [copied, setCopied] = useState(false)
  const handleCopy = async () => {
    if (await copyText(code)) {
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1800)
    }
  }
  return (
    <span className="mt-2 inline-flex flex-wrap items-center gap-x-2 gap-y-1">
      <span className="font-medium text-foreground/80">优惠码</span>
      <button
        type="button"
        onClick={handleCopy}
        title="点击复制优惠码"
        className="inline-flex items-center gap-1.5 rounded-md border border-amber-500/25 bg-amber-500/10 px-2 py-0.5 transition-colors hover:border-amber-500/45 hover:bg-amber-500/15"
      >
        <code className="max-w-full select-all break-all font-mono text-[11px] text-amber-600 dark:text-amber-400">{code}</code>
        {copied
          ? <Check className="h-3 w-3 shrink-0 text-bear" />
          : <Copy className="h-3 w-3 shrink-0 text-amber-600/70 dark:text-amber-400/70" />}
      </button>
      <span className="text-[11px] text-muted">{copied ? '已复制' : '每位用户限用一次'}</span>
    </span>
  )
}

/** RunningHub 预设描述: 折扣区间取自实时模型定价; 取不到时回退到集中的兜底文案。 */
function RunningHubIntro() {
  const items = useSponsorModelItems()
  const range = (items && discountRangeLabel(items)) ?? DEEPSEEK_FALLBACK_RANGE
  const maxPct = (items && maxDiscountPct(items)) ?? MAX_DISCOUNT_FALLBACK_PCT
  return (
    <>
      本项目赞助商 · OpenAI 兼容中转，单一接口直连 400+ 主流大模型，<span className="font-medium text-amber-600 dark:text-amber-400">Claude、ChatGPT、Gemini</span> 等国际模型直连稳定不掉线。
      <span className="font-medium text-amber-600 dark:text-amber-400">DeepSeek v4.1 Flash {range}</span>，
      <span className="text-muted">全场最高</span><span className="font-medium text-amber-600 dark:text-amber-400">优惠 {maxPct}%</span>，
      <span>邀请链接注册享</span><span className="font-medium text-amber-600 dark:text-amber-400">首充满减</span><span className="text-muted">(满减额度以官网邀请页为准)</span>。
    </>
  )
}

// 未配置、清空和未匹配的服务都归入自定义，不依赖服务商的展示顺序。
const CUSTOM_PRESET: AiPreset = {
  label: '自定义', logo: null, url: '', model: '', website: '', websiteLabel: '',
  description: '不自动填充任何配置，完全手动填写 API 地址、模型和密钥。', custom: true,
}

const PRESETS: AiPreset[] = [
  CUSTOM_PRESET,
  {
    label: 'ModelGo',
    logo: modelgoLogo,
    keyPlaceholder: 'mgk_...',
    url: 'https://api.modelgo.ai/v1',
    model: 'deepseek-flash',
    protocol: 'chat_completions',
    website: 'https://modelgo.ai/?utm_source=tick-stock-panel&utm_medium=sponsorship&utm_content=app&campaign_id=tick-stock-panel&ad_group_id=app',
    websiteLabel: '前往 ModelGo 注册',
    sponsor: true,
    description: (
      <>
        本项目赞助商 · 一个 ModelGo API Key 可调用 Claude、GPT、Gemini、DeepSeek 等模型，支持逐笔查账、预算和消费上限管理。
        <span className="mt-1 block">
          注册后，<strong className="font-medium text-amber-600 dark:text-amber-400">DeepSeek V4.1 Flash 1214 享 5 折</strong>，首次充值最高可获 <strong className="font-medium text-amber-600 dark:text-amber-400">25 美元</strong>奖励。
        </span>
      </>
    ),
  },
  {
    label: 'Modelflare',
    logo: modelflareLogo,
    url: 'https://modelflare.dev/v1',
    model: 'gpt-5.6-sol',
    protocol: 'chat_completions',
    website: 'https://modelflare.dev/sign-up?partner=CFYSN0AM2APC',
    websiteLabel: 'modelflare.dev · 赞助',
    sponsor: true,
    description: (
      <>
        本项目赞助商 · OpenAI 兼容接口，支持 GPT、Claude、Gemini、Grok 等模型。请在支持目标模型的分组下创建 API Key。
        <span className="mt-1 block">
          单笔充值满 US$20 解锁 <strong className="font-medium text-amber-600 dark:text-amber-400">GPT 0.015x</strong> 分组，满 US$50 解锁 <strong className="font-medium text-amber-600 dark:text-amber-400">Claude 0.1x</strong> 分组。
          指定 OpenAI 分组提供 <strong className="font-medium text-amber-600 dark:text-amber-400">65% / 75% / 85%</strong> 每日缓存命中率保障。
        </span>
        <ModelflareCoupon code="f1cc942c2f674f568106bb244f0f1ac0" />
      </>
    ),
  },
  { label: 'RunningHub', logo: runningHubLogo, url: 'https://llm.runninghub.ai/v1', model: 'openai/gpt-6-astra-saver', website: 'https://www.runninghub.ai/zh-cn/call-api/llm/models?source=github&inviteCode=edt5wh7c', websiteLabel: 'www.runninghub.ai · 赞助', sponsor: true, modelCatalog: 'runninghub', description: <RunningHubIntro /> },
  {
    label: 'x6.ai',
    logo: x6Logo,
    url: 'https://api.x6.ai/v1',
    model: 'openai/gpt-6.2-sol-discount',
    protocol: 'chat_completions',
    website: 'https://console.x6.ai/register?code=tuSkEebA',
    websiteLabel: '专属链接注册 · 领 8 折、9 折优惠券',
    sponsor: true,
    description: '合作伙伴 · 一个 API Key 通过 OpenAI 兼容接口接入 Claude、GPT、Gemini、Grok 等模型。请填写 x6.ai API Key，并按 Key 的可用范围选择模型。',
  },
  { label: 'DeepSeek', logo: deepseekLogo, url: 'https://api.deepseek.com', model: 'deepseek-v4-pro', website: 'https://www.deepseek.com/', websiteLabel: 'deepseek.com', description: 'DeepSeek 官方 OpenAI 兼容接口。' },
  { label: '通义千问', logo: qwenLogo, url: 'https://dashscope.aliyuncs.com/compatible-mode/v1', model: 'qwen-3.6plus', website: 'https://tongyi.aliyun.com/', websiteLabel: 'tongyi.aliyun.com', description: '阿里云 DashScope 兼容模式接口。' },
  { label: '智谱 GLM', logo: glmLogo, url: 'https://open.bigmodel.cn/api/paas/v4', model: 'glm-5.2', website: 'https://open.bigmodel.cn/', websiteLabel: 'open.bigmodel.cn', description: '智谱 AI 官方 OpenAI 兼容接口。' },
  { label: 'OpenDesign Go', logo: openDesignLogo, logoClassName: 'dark:invert', url: 'https://amr-link.open-design.ai/v1', model: 'deepseek-v4.1-flash', protocol: 'chat_completions', website: 'https://go.open-design.ai/', websiteLabel: 'go.open-design.ai', description: 'OpenDesign Go OpenAI 兼容接口，支持 DeepSeek 等主流语言模型，接口地址已预设。' },
  { label: 'Codex CLI', logo: codexLogo, provider: CODEX_PROVIDER, url: '', model: DEFAULT_CODEX_MODEL, codexCommand: CODEX_COMMAND, website: 'https://developers.openai.com/codex/noninteractive', websiteLabel: 'codex exec', description: '调用本机 Codex CLI 的 codex exec, 适合已登录 ChatGPT/Codex 的本地环境。' },
]

const findPreset = (provider: string, baseUrl: string, codexCommand: string) => PRESETS.find(p => {
  if (p.custom || (p.provider ?? OPENAI_COMPAT_PROVIDER) !== provider) return false
  return provider === CODEX_PROVIDER ? p.codexCommand === codexCommand : p.url === baseUrl
}) ?? CUSTOM_PRESET

function apiOrigin(baseUrl = '') {
  try {
    const { protocol, origin } = new URL(baseUrl)
    return protocol === 'http:' || protocol === 'https:' ? origin : ''
  } catch {
    return ''
  }
}

export function SettingsAIPanel({ highlight }: { highlight?: string } = {}) {
  const qc = useQueryClient()
  const settings = useSettings()
  const s = settings.data

  const [provider, setProvider] = useState(OPENAI_COMPAT_PROVIDER)
  const [protocol, setProtocol] = useState('chat_completions')
  const [baseUrl, setBaseUrl] = useState('')
  const [apiKey, setApiKey] = useState('')
  const [model, setModel] = useState('')
  const [reasoningEffort, setReasoningEffort] = useState(DEFAULT_REASONING_EFFORT)
  const [codexModel, setCodexModel] = useState('')
  const [codexReasoningEffort, setCodexReasoningEffort] = useState('')
  const [codexCommand, setCodexCommand] = useState(CODEX_COMMAND)
  const [customUa, setCustomUa] = useState(false)
  const [userAgent, setUserAgent] = useState('')
  const [maxOutputTokens, setMaxOutputTokens] = useState('')
  const [contextWindow, setContextWindow] = useState('')
  const [roundCheckpoint, setRoundCheckpoint] = useState('')
  const [showKey, setShowKey] = useState(false)
  const [saved, setSaved] = useState(false)
  const [confirmClear, setConfirmClear] = useState(false)
  const [advancedOpen, setAdvancedOpen] = useState(false)
  const [pathCopied, setPathCopied] = useState(false)
  const [reloaded, setReloaded] = useState(false)
  // RunningHub 预设的模型列表下拉（/models 接口 + 关键词过滤）
  const [modelsOpen, setModelsOpen] = useState(false)
  const [modelsLoading, setModelsLoading] = useState(false)
  const [modelsError, setModelsError] = useState('')
  const [modelItems, setModelItems] = useState<SponsorModelItem[]>([])
  const [modelFilter, setModelFilter] = useState('')
  const modelBoxRef = useRef<HTMLDivElement | null>(null)
  const [testing, setTesting] = useState(false)
  const [testResult, setTestResult] = useState<{ ok: boolean; msg: string } | null>(null)
  const [selectedPresetLabel, setSelectedPresetLabel] = useState(CUSTOM_PRESET.label)
  const customDraft = useRef({ ...EMPTY_CUSTOM_DRAFT })
  const draftsInitialized = useRef(false)
  // 用户一旦手动交互过(选预设/改字段), settings 快照到达或刷新时不再整段重置表单 —
  // 否则晚到的 s 会把选中的赞助商预设冲回保存态, 正在显示的模型下拉被直接卸载
  // (表现为「刷新后要点两次模型按钮才出列表」)。
  const userEditedRef = useRef(false)

  const isCodexProvider = provider === CODEX_PROVIDER
  const isOpenAIProvider = provider === OPENAI_PROVIDER
  const savedCodexProvider = s?.ai_provider === CODEX_PROVIDER
  const configured = s?.ai_configured ?? (savedCodexProvider ? !!(s?.ai_codex_command ?? CODEX_COMMAND) : s?.has_ai_key)
  const selectedPreset = PRESETS.find(p => p.label === selectedPresetLabel) ?? CUSTOM_PRESET
  const showModelPicker = selectedPreset.modelCatalog === 'runninghub'
  const savedCodexModel = s?.ai_codex_model ?? (savedCodexProvider ? (s?.ai_model ?? '') : '')
  const savedCodexEffort = s?.ai_codex_reasoning_effort ?? ''
  const savedCodexOptionKnown = CODEX_MODEL_OPTIONS.some(option =>
    option.model === savedCodexModel && option.effort === savedCodexEffort,
  )
  const savedCodexOption: CodexModelOption | null =
    (savedCodexModel || savedCodexEffort) && !savedCodexOptionKnown
      ? {
          label: `${codexModelLabel(savedCodexModel, savedCodexEffort)}（当前配置）`,
          value: SAVED_CODEX_OPTION_VALUE,
          model: savedCodexModel,
          effort: savedCodexEffort,
          hint: '保留项目中已保存的模型与推理档；此兼容项不可编辑',
        }
      : null
  const codexModelOptions = savedCodexOption
    ? [savedCodexOption, ...CODEX_MODEL_OPTIONS]
    : CODEX_MODEL_OPTIONS
  const selectedCodexModelOption = codexModelOptions.find(option =>
    option.model === codexModel && option.effort === codexReasoningEffort,
  ) ?? CODEX_MODEL_OPTIONS[0]
  const codexModelSelectValue = selectedCodexModelOption.value
  const draftApiKey = apiKey.trim()
  const activeOrigin = apiOrigin(baseUrl)
  // 留空复用已保存的 Key 只适用于同一 API 主机，否则可能把旧 Key 发给另一个服务商。
  const canReuseSavedKey = !!s?.has_ai_key && !!activeOrigin && activeOrigin === apiOrigin(s.ai_base_url)
  const needsNewKey = !!s?.has_ai_key && !canReuseSavedKey
  const hasApiConfig = !!baseUrl.trim() && !!model.trim()
  const canSave = isCodexProvider || (hasApiConfig && (!!draftApiKey || (!!s && !needsNewKey)))
  const canTest = isCodexProvider || (hasApiConfig && (!!draftApiKey || canReuseSavedKey))

  // 表单 ← settings 快照的单向同步 (初次加载与「从文件重新加载」共用)
  const syncFormFromSettings = (st: SettingsState) => {
    // 未配置过 AI (无 api_key): 字段留空, 默认选中"自定义"预设, 不预填充后端默认值
    const unconfigured = !st.has_ai_key && !st.ai_configured
    const savedProvider = unconfigured ? EMPTY_CUSTOM_DRAFT.provider : (st.ai_provider ?? OPENAI_COMPAT_PROVIDER)
    const savedBaseUrl = unconfigured ? '' : (st.ai_base_url ?? '')
    const savedOpenAIModel = unconfigured ? '' : (st.ai_openai_model ?? (savedProvider !== CODEX_PROVIDER ? st.ai_model : '') ?? '')
    const savedProtocol = st.ai_protocol ?? 'chat_completions'
    const savedPreset = unconfigured ? CUSTOM_PRESET : findPreset(savedProvider, savedBaseUrl, st.ai_codex_command ?? CODEX_COMMAND)
    if (!draftsInitialized.current) {
      const apiProvider = savedProvider === CODEX_PROVIDER
        ? (savedBaseUrl === 'https://api.openai.com/v1' ? OPENAI_PROVIDER : OPENAI_COMPAT_PROVIDER)
        : savedProvider
      if (findPreset(apiProvider, savedBaseUrl, CODEX_COMMAND).custom) {
        customDraft.current = { provider: apiProvider, baseUrl: savedBaseUrl, model: savedOpenAIModel, protocol: savedProtocol }
      }
      draftsInitialized.current = true
    }
    setProvider(savedProvider)
    setSelectedPresetLabel(savedPreset.label)
    setProtocol(savedProvider === CODEX_PROVIDER ? 'chat_completions' : savedProtocol)
    setBaseUrl(savedBaseUrl)
    setModel(savedOpenAIModel)
    setReasoningEffort(st.ai_reasoning_effort ?? DEFAULT_REASONING_EFFORT)
    setCodexModel(st.ai_codex_model ?? (savedProvider === CODEX_PROVIDER ? st.ai_model : '') ?? '')
    setCodexReasoningEffort(st.ai_codex_reasoning_effort ?? '')
    setCodexCommand(st.ai_codex_command ?? CODEX_COMMAND)
    const ua = st.ai_user_agent ?? ''
    setCustomUa(!!ua)
    setUserAgent(ua)
    setMaxOutputTokens(String(st.ai_max_output_tokens ?? 16384))
    setContextWindow(String(st.ai_context_window ?? 128000))
    setRoundCheckpoint(String(st.ai_round_checkpoint ?? 100))
    setApiKey('')
  }

  useEffect(() => {
    if (!s) return
    // 用户已交互: 表单是用户草稿, 晚到/重复的 settings 快照不得覆盖
    // (保存成功后的字段同步由 save onSuccess 负责, 清空由 clear 负责)。
    if (userEditedRef.current) return
    syncFormFromSettings(s)
  }, [s])

  // 「从文件重新加载」: 用户外部编辑 secrets.json 后, 显式重读磁盘并覆盖表单。
  // 后端按 mtime 签名缓存失效, refetch 即取到最新文件内容, 无需重启服务。
  const reloadFromFile = async () => {
    userEditedRef.current = false
    draftsInitialized.current = false
    setTestResult(null)
    try {
      const fresh = await settings.refetch()
      if (fresh.data) syncFormFromSettings(fresh.data)
      setReloaded(true)
      window.setTimeout(() => setReloaded(false), 2000)
    } finally {
      draftsInitialized.current = true
    }
  }

  const copySecretsPath = async () => {
    if (!s?.secrets_path) return
    if (await copyText(s.secrets_path)) {
      setPathCopied(true)
      window.setTimeout(() => setPathCopied(false), 2000)
    }
  }

  const payload = () => ({
    provider,
    base_url: baseUrl,
    api_key: draftApiKey || undefined,
    model: isCodexProvider ? codexModel : model,
    ...( !isCodexProvider ? { protocol } : {}),
    ...(isOpenAIProvider ? { reasoning_effort: reasoningEffort } : {}),
    codex_command: isCodexProvider ? CODEX_COMMAND : codexCommand,
    codex_reasoning_effort: isCodexProvider ? codexReasoningEffort : '',
    user_agent: customUa ? userAgent : '',
    max_output_tokens: toPositiveInt(maxOutputTokens),
    context_window: toPositiveInt(contextWindow),
    round_checkpoint: toIntAllowZero(roundCheckpoint),
  })

  const save = useMutation({
    mutationFn: () => api.saveAiSettings(payload()),
    onSuccess: (result) => {
      setSaved(true)
      setApiKey('')
      qc.setQueryData<SettingsState>(QK.settings, prev => prev ? {
        ...prev,
        ai_provider: result.ai_provider ?? provider,
        ai_protocol: result.ai_protocol ?? (!isCodexProvider ? protocol : 'chat_completions'),
        ai_base_url: baseUrl,
        ai_model: result.ai_model ?? (isCodexProvider ? codexModel : model),
        ai_openai_model: result.ai_openai_model ?? model,
        ai_reasoning_effort: result.ai_reasoning_effort ?? reasoningEffort,
        ai_codex_model: result.ai_codex_model ?? codexModel,
        ai_codex_command: result.ai_codex_command ?? (isCodexProvider ? CODEX_COMMAND : codexCommand),
        ai_codex_reasoning_effort: result.ai_codex_reasoning_effort ?? (isCodexProvider ? codexReasoningEffort : ''),
        ai_configured: result.ai_configured ?? (isCodexProvider || !!draftApiKey ? true : prev.ai_configured),
        ai_max_output_tokens: result.ai_max_output_tokens ?? toPositiveInt(maxOutputTokens),
        ai_context_window: result.ai_context_window ?? toPositiveInt(contextWindow),
        ai_round_checkpoint: result.ai_round_checkpoint ?? toIntAllowZero(roundCheckpoint),
        ...(draftApiKey ? {
          has_ai_key: true,
          ai_api_key_masked: `${draftApiKey.slice(0, 4)}......${draftApiKey.slice(-4)}`,
        } : {}),
      } : prev)
      qc.invalidateQueries({ queryKey: QK.settings })
      setTimeout(() => setSaved(false), 2000)
    },
  })

  const clear = useMutation({
    mutationFn: () => api.clearAiSettings(),
    onSuccess: () => {
      setConfirmClear(false)
      userEditedRef.current = false
      setProvider(OPENAI_COMPAT_PROVIDER)
      setSelectedPresetLabel(CUSTOM_PRESET.label)
      setProtocol('chat_completions')
      setBaseUrl('')
      setApiKey('')
      setModel('')
      setReasoningEffort(DEFAULT_REASONING_EFFORT)
      setCodexModel('')
      setCodexReasoningEffort('')
      setCodexCommand(CODEX_COMMAND)
      customDraft.current = { ...EMPTY_CUSTOM_DRAFT }
      setMaxOutputTokens('16384')
      setContextWindow('128000')
      setRoundCheckpoint('100')
      setTestResult(null)
      qc.setQueryData<SettingsState>(QK.settings, prev => prev ? {
        ...prev,
        ai_provider: OPENAI_COMPAT_PROVIDER,
        ai_protocol: 'chat_completions',
        ai_base_url: '',
        ai_model: '',
        ai_openai_model: '',
        ai_reasoning_effort: DEFAULT_REASONING_EFFORT,
        ai_codex_model: '',
        ai_codex_command: CODEX_COMMAND,
        ai_codex_reasoning_effort: '',
        ai_max_output_tokens: 16384,
        ai_context_window: 128000,
        has_ai_key: false,
        ai_configured: false,
        ai_api_key_masked: '',
      } : prev)
      qc.invalidateQueries({ queryKey: QK.settings })
    },
  })

  const genRandomUa = () => {
    const major = 128 + Math.floor(Math.random() * 8)
    const platforms = [
      'Windows NT 10.0; Win64; x64',
      'Macintosh; Intel Mac OS X 10_15_7',
      'X11; Linux x86_64',
    ]
    const pf = platforms[Math.floor(Math.random() * platforms.length)]
    setUserAgent(`Mozilla/5.0 (${pf}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/${major}.0.0.0 Safari/537.36`)
  }

  const handlePreset = (p: AiPreset) => {
    userEditedRef.current = true
    setSelectedPresetLabel(p.label)
    setTestResult(null)
    if (p.provider === CODEX_PROVIDER) {
      setProvider(CODEX_PROVIDER)
      setCodexModel(p.model)
      setCodexReasoningEffort(DEFAULT_CODEX_REASONING_EFFORT)
      setCodexCommand(CODEX_COMMAND)
      return
    }
    const nextDraft = p.custom ? customDraft.current : {
      provider: p.provider ?? OPENAI_COMPAT_PROVIDER,
      baseUrl: p.url,
      model: p.model,
      protocol: p.protocol,
    }
    if (apiOrigin(nextDraft.baseUrl) !== activeOrigin) setApiKey('')
    setProvider(nextDraft.provider)
    setBaseUrl(nextDraft.baseUrl)
    setModel(nextDraft.model)
    if (nextDraft.protocol) setProtocol(nextDraft.protocol)
  }

  const handleBaseUrlChange = (value: string) => {
    userEditedRef.current = true
    setBaseUrl(value)
    if (selectedPreset.custom) customDraft.current.baseUrl = value
  }

  const handleModelChange = (value: string) => {
    userEditedRef.current = true
    setModel(value)
    if (selectedPreset.custom) customDraft.current.model = value
  }

  const handleProtocolChange = (value: string) => {
    userEditedRef.current = true
    setProtocol(value)
    if (selectedPreset.custom) customDraft.current.protocol = value
  }

  // 经后端代理拉取 RunningHub 的 /models 全量列表供下拉选择
  // (浏览器直连会被 RunningHub 网关按 Origin 过滤, 只返回国产模型)
  const fetchModelOptions = async () => {
    setModelsError('')
    setModelFilter('')
    setModelsOpen(true)
    setModelsLoading(true)
    try {
      // 共享加载器自带 60s TTL 与并发合并, 与赞助商介绍条共用同一份数据
      const items = await loadSponsorModelItems()
      setModelItems(items)
    } catch (error) {
      setModelItems([])
      setModelsError(error instanceof Error ? error.message : '获取模型列表失败')
    } finally {
      setModelsLoading(false)
    }
  }

  const filteredModelItems = modelFilter.trim()
    ? modelItems.filter(m => m.id.toLowerCase().includes(modelFilter.trim().toLowerCase()))
    : modelItems
  // 有折扣的排前面(同组按名称), 优惠一目了然; 无定价数据时退化为纯 id 列表
  const sortedModelItems = [...filteredModelItems].sort((a, b) => {
    const da = a.discount_rate != null && a.discount_rate < 1 ? 0 : 1
    const db = b.discount_rate != null && b.discount_rate < 1 ? 0 : 1
    return da - db || a.id.localeCompare(b.id)
  })

  // 下拉打开时点击外部关闭
  useEffect(() => {
    if (!modelsOpen) return
    const onDocMouseDown = (e: MouseEvent) => {
      if (modelBoxRef.current && !modelBoxRef.current.contains(e.target as Node)) setModelsOpen(false)
    }
    document.addEventListener('mousedown', onDocMouseDown)
    return () => document.removeEventListener('mousedown', onDocMouseDown)
  }, [modelsOpen])

  const handleTest = async () => {
    setTesting(true)
    setTestResult(null)
    try {
      // 只探测当前表单值, 绝不保存 — 测试失败不能把坏配置写进已保存配置。
      const r = await api.testAiSettings(
        {
          provider,
          ...(isCodexProvider ? {} : { base_url: baseUrl.trim(), protocol }),
          model: (isCodexProvider ? codexModel : model).trim(),
          ...(draftApiKey ? { api_key: draftApiKey } : {}),
        },
        // codex 探测是真实最小 exec (CLI 启动+一次生成), 默认 30s 会掐断
        isCodexProvider ? { timeoutMs: 90_000 } : undefined,
      )
      setTestResult({
        ok: r.ok,
        msg: r.ok ? `连通成功 · ${r.model ?? provider}` : (r.error ?? '未知错误'),
      })
    } catch (e: any) {
      setTestResult({ ok: false, msg: String(e?.message ?? '测试失败') })
    } finally {
      setTesting(false)
    }
  }

  return (
    <div className="max-w-3xl">
      <AnchorWrap highlight={highlight} anchor="ai-connection">
      {/* 拆成多张卡 (与 数据源 页同构): 原先 7 个区块挤在一张卡里, 只靠细分割线
          区分, 视觉上是一堵「行墙」, 且各区块留白不一致。 */}
      <div className="space-y-4">
      {/* 面板页眉 (非卡片): 标题 / 当前状态 / 连接测试。
          这三者是在描述「当前配置处于什么状态」, 不是可编辑的配置项 ——
          套卡片会得到一个只有标题和一行字的空框, 且把本该属于「接口配置」
          的请求方式开关顶到了页面最上方。 */}
      <div className="flex items-start gap-4">
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2.5">
            <Sparkles className="h-4 w-4 shrink-0 text-secondary" />
            <h2 className="text-sm font-medium text-foreground">AI 设置</h2>
          </div>
          <div className="mt-2 flex items-center gap-2">
            <span className={`h-1.5 w-1.5 shrink-0 rounded-full ${configured ? 'bg-bear' : 'bg-warning'}`} />
            <span className="min-w-0 truncate text-xs text-secondary">
              <span className="font-medium text-foreground">{configured ? '已配置' : '未配置'}</span>
              {' · '}
              {configured ? (
                savedCodexProvider
                  ? <><span className="font-mono">{s?.ai_codex_command ?? CODEX_COMMAND}</span> · <span className="font-mono">{codexModelLabel(s?.ai_model, s?.ai_codex_reasoning_effort)}</span></>
                  : <><span className="font-mono">{s?.ai_model}</span><span className="text-muted"> · {s?.ai_api_key_masked}</span></>
              ) : (
                <span className="text-muted">{isCodexProvider ? '使用本机 codex exec, 无需填写 Key' : '填写下方参数并保存即可启用'}</span>
              )}
            </span>
          </div>
        </div>
        <div className="flex shrink-0 items-center gap-2 pt-0.5">
          {testResult && (
            <span role="status" title="测试只验证当前表单, 不会保存配置; 通过后请点「保存配置」生效"
              className={`inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 text-[10px] ${testResult.ok ? 'border-bear/25 bg-bear/[0.06] text-bear' : 'border-danger/25 bg-danger/[0.06] text-danger'}`}>
              <span className={`h-1 w-1 rounded-full ${testResult.ok ? 'bg-bear' : 'bg-danger'}`} />
              {testResult.ok ? testResult.msg : '测试失败'}
            </span>
          )}
          {(configured || canTest) && (
            <button onClick={handleTest} disabled={testing || !canTest}
              title="测试当前表单的连接, 不保存配置"
              className="inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1 text-xs text-secondary transition-colors hover:bg-elevated hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 focus-visible:ring-offset-1 focus-visible:ring-offset-surface active:scale-[0.98] disabled:opacity-50">
              {testing ? <Loader2 className="h-3 w-3 animate-spin" /> : <Wifi className="h-3 w-3" />}
              {testing ? '测试中' : '测试'}
            </button>
          )}
        </div>
      </div>

      <section className="overflow-hidden rounded-card border border-border bg-surface">
        {/* 服务商: 统一简洁自适应宽度胶囊, 保持自然流式排布 */}
        <div className="px-5 py-4">
          <div className="mb-3 flex items-center justify-between gap-3">
            <SectionHeader label="服务商" inline />
            {selectedPreset && (
              <span className="truncate font-mono text-[11px] text-muted">
                {presetMeta(selectedPreset)}
              </span>
            )}
          </div>
          <div className="flex flex-wrap gap-2">
            {PRESETS.map(p => {
              const active = selectedPreset?.label === p.label
              return (
                <button
                  key={p.label}
                  type="button"
                  onClick={() => handlePreset(p)}
                  aria-pressed={active}
                  title={presetMeta(p)}
                  className={`inline-flex h-9 items-center gap-1 rounded-full border px-2 text-[13px] transition-all duration-150 sm:gap-1.5 sm:px-3 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 active:scale-[0.97] ${
                    active
                      ? 'border-accent bg-accent/10 font-medium text-accent'
                      : 'border-border/50 bg-elevated/45 text-secondary hover:border-border hover:bg-elevated hover:text-foreground'
                  }`}
                >
                  {p.logo
                    ? <img src={p.logo} alt="" className={`h-[18px] w-5 shrink-0 object-contain ${p.logoClassName ?? ''}`} />
                    : <SlidersHorizontal aria-hidden="true" className="h-4 w-4 shrink-0" />}
                  <span className="whitespace-nowrap">{p.label}</span>
                  {p.sponsor && (
                    <span className={`rounded-full px-1 py-0.5 text-[10px] font-medium leading-none sm:px-1.5 ${
                      active
                        ? 'bg-amber-500/20 text-amber-600 dark:text-amber-400'
                        : 'bg-amber-500/12 text-amber-600/90 dark:text-amber-400/90'
                    }`}>
                      优惠
                    </span>
                  )}
                </button>
              )
            })}
          </div>
        </div>

        {/* 选中服务商说明条: 统一左侧上下结构与琥珀色官网按钮 */}
        {selectedPreset && (
          <div className="border-y border-border/40 bg-elevated/35 px-5 py-3 dark:bg-base/45">
            <p className="text-xs leading-relaxed text-secondary">{selectedPreset.description}</p>
            {selectedPreset.website && (
              <a
                href={selectedPreset.website}
                target="_blank"
                rel="noreferrer"
                className="mt-2 inline-flex items-center gap-1 rounded-md border border-amber-500/25 bg-amber-500/10 px-2.5 py-1 text-[11px] font-medium text-amber-600 transition-colors hover:border-amber-500/45 hover:bg-amber-500/15 dark:text-amber-400"
              >
                {selectedPreset.websiteLabel}
                <ExternalLink className="h-3 w-3" />
              </a>
            )}
          </div>
        )}

        {/* 接口配置 */}
        <div className="px-5 py-4">
          {/* 标题行: 左侧区段名, 右侧请求方式 (属于本区段内可编辑项, 与下方表单同组) */}
          <div className="mb-3 flex items-center gap-3">
            <SectionHeader label={isCodexProvider ? '本地 CLI 配置' : '接口配置'} inline />
            {!isCodexProvider && (
              <div className="ml-auto flex items-center rounded-full border border-border/40 bg-base/50 p-0.5"
                title="Chat Completions 兼容面最广; Responses 为 OpenAI 官方新协议, 仅官方及少数网关支持。不确定就保持默认。">
                {(['chat_completions', 'responses'] as const).map(p => (
                  <button key={p} type="button" onClick={() => handleProtocolChange(p)} aria-pressed={protocol === p}
                    className={`rounded-full px-2.5 py-1 font-mono text-[10px] leading-none transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 ${
                      protocol === p ? 'bg-accent/15 text-accent' : 'text-muted hover:text-secondary'
                    }`}>
                    {p === 'chat_completions' ? 'Chat Completions' : 'Responses'}
                  </button>
                ))}
              </div>
            )}
            {isCodexProvider && (
              <span className="ml-auto inline-flex items-center gap-1.5 text-[10px] text-muted" title="Use local Codex CLI via codex exec">
                <span className="rounded-full border border-border/40 bg-base/50 px-1.5 py-px font-mono">codex exec</span>
                CLI
              </span>
            )}
          </div>
          <div className="space-y-4">
          {isCodexProvider ? (
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
              <Field label="CLI 命令" hint="固定使用默认 codex 命令, 由后端自动解析本机 Codex Desktop/CLI, 不支持自定义可执行路径。">
                <div className={`${INPUT_CLS} flex items-center text-muted/80 select-none`} aria-label="Codex CLI command">
                  {CODEX_COMMAND}
                </div>
              </Field>
              <Field
                label="模型 / 推理档"
                hint={selectedCodexModelOption.hint}
              >
                <select
                  value={codexModelSelectValue}
                  onChange={e => {
                    const value = e.target.value
                    const option = codexModelOptions.find(item => item.value === value) ?? CODEX_MODEL_OPTIONS[0]
                    setCodexModel(option.model)
                    setCodexReasoningEffort(option.effort)
                  }}
                  className={INPUT_CLS}
                >
                  {codexModelOptions.map(option => (
                    <option key={option.value || 'codex-local-default'} value={option.value}>{option.label}</option>
                  ))}
                </select>
              </Field>
            </div>
          ) : (
            <>
              <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                <Field label="API 地址">
                  <input type="text" value={baseUrl} onChange={e => handleBaseUrlChange(e.target.value)} placeholder="https://llm.runninghub.ai/v1" className={INPUT_CLS} />
                </Field>
                <Field label="模型">
                  <div ref={modelBoxRef} className="relative">
                    <input type="text" value={model} onChange={e => handleModelChange(e.target.value)} placeholder="gpt-5.6-sol" className={`${INPUT_CLS} ${showModelPicker ? 'pr-9' : ''}`} />
                    {showModelPicker && (
                      <button type="button" onClick={fetchModelOptions} aria-label="获取模型列表"
                        className="absolute right-1.5 top-1/2 flex h-6 w-7 -translate-y-1/2 items-center justify-center rounded-md border border-border/40 bg-base text-muted transition-colors hover:border-accent/40 hover:text-accent">
                        {modelsLoading ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <ChevronDown className="h-3.5 w-3.5" />}
                      </button>
                    )}
                    {showModelPicker && modelsOpen && (
                      <div className="absolute z-20 mt-1 w-full rounded-lg border border-border/40 bg-base shadow-lg">
                        <div className="border-b border-border/30 p-2">
                          <input type="text" value={modelFilter} onChange={e => setModelFilter(e.target.value)}
                            placeholder="搜索模型..." autoFocus
                            className="h-7 w-full rounded-md bg-base px-2 text-xs ring-1 ring-border/30 focus:outline-none focus:ring-accent/40" />
                        </div>
                        <div className="max-h-56 overflow-y-auto py-1">
                          {modelsLoading ? (
                            <div className="flex items-center justify-center gap-1.5 py-6 text-xs text-muted">
                              <Loader2 className="h-3.5 w-3.5 animate-spin" />加载中...
                            </div>
                          ) : modelsError ? (
                            <div className="px-3 py-4 text-center text-xs text-muted">获取失败: {modelsError}</div>
                          ) : sortedModelItems.length === 0 ? (
                            <div className="px-3 py-4 text-center text-xs text-muted">{modelItems.length ? '无匹配模型' : '未获取到模型'}</div>
                          ) : sortedModelItems.map(m => {
                            const discounted = m.discount_rate != null && m.discount_rate < 1
                            const bands = bandDiscountLabel(m)
                            const priceHint = [
                              bands ?? undefined,
                              m.offpeak_label ? `闲时时段: ${m.offpeak_label}` : undefined,
                              [m.input_price, m.output_price].some(v => v != null)
                                ? `输入 $${m.input_price ?? '-'}/1K tokens · 输出 $${m.output_price ?? '-'}/1K tokens`
                                : undefined,
                            ].filter(Boolean).join('\n') || undefined
                            const isOffPeak = m.current_band === 'OFF_PEAK'
                            return (
                              <button key={m.id} type="button" onClick={() => { handleModelChange(m.id); setModelsOpen(false) }} title={priceHint}
                                className={`flex w-full items-center gap-2 px-3 py-1.5 text-left transition-colors hover:bg-accent/10 ${model === m.id ? 'text-accent' : 'text-secondary'}`}>
                                <span className="truncate font-mono text-xs">{m.id}</span>
                                <span className="ml-auto flex shrink-0 items-center gap-1.5">
                                  {fmtContext(m.context_length) && (
                                    <span className="text-[10px] text-muted">{fmtContext(m.context_length)}</span>
                                  )}
                                  {bands ? (
                                    <span
                                      className={`rounded-full px-1.5 py-px text-[10px] font-medium ${
                                        isOffPeak
                                          ? 'bg-emerald-400/15 text-emerald-600 dark:text-emerald-400'
                                          : 'bg-amber-400/15 text-amber-600 dark:text-amber-400'
                                      }`}
                                      title={m.offpeak_label ? `闲时时段: ${m.offpeak_label}` : undefined}
                                    >
                                      {bands}{isOffPeak ? ' · 当前闲时' : ' · 当前忙时'}
                                    </span>
                                  ) : discounted && (
                                    <span className="rounded-full bg-amber-400/15 px-1.5 py-px text-[10px] font-medium text-amber-600 dark:text-amber-400">
                                      {fmtDiscount(m.discount_rate!)}
                                    </span>
                                  )}
                                </span>
                              </button>
                            )
                          })}
                        </div>
                      </div>
                    )}
                  </div>
                </Field>
              </div>

              {isOpenAIProvider && (
                <div className="max-w-[220px]">
                  <Field label="推理强度" hint="模型支持的推理档位 (如 high / xhigh); 非推理模型留空即可。">
                    <input type="text" value={reasoningEffort} onChange={e => setReasoningEffort(e.target.value)} placeholder={DEFAULT_REASONING_EFFORT} className={INPUT_CLS} />
                  </Field>
                </div>
              )}

              <Field label="API Key" hint={needsNewKey ? '切换 API 主机后，请填写该服务商的 API Key。' : undefined}>
                <div className="relative">
                  <input type={showKey ? 'text' : 'password'} value={apiKey} onChange={e => setApiKey(e.target.value)} placeholder={canReuseSavedKey ? `${s?.ai_api_key_masked} · 留空不修改` : selectedPreset.keyPlaceholder ?? 'sk-...'} className={`${INPUT_CLS} pr-9`} />
                  <button onClick={() => setShowKey(v => !v)} className="absolute right-2 top-1/2 -translate-y-1/2 text-muted/40 hover:text-muted" tabIndex={-1} aria-label={showKey ? '隐藏' : '显示'}>
                    {showKey ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
                  </button>
                </div>
              </Field>

              <div className="flex items-center gap-2 border-t border-border/30 pt-3.5">
                <span className="text-xs font-medium text-secondary">自定义 User-Agent</span>
                <span className="text-[10px] text-muted">绕过 CDN/WAF 的 Bot 拦截</span>
                <div className="ml-auto"><Toggle checked={customUa} onChange={() => setCustomUa(v => !v)} /></div>
              </div>
              {customUa && (
                <div className="flex gap-2">
                  <input type="text" value={userAgent} onChange={e => setUserAgent(e.target.value)} placeholder="粘贴浏览器 User-Agent" className={`${INPUT_CLS} flex-1`} />
                  <button type="button" onClick={genRandomUa} title="随机生成浏览器 User-Agent" className="h-9 px-2.5 rounded-lg border border-border/50 text-xs text-secondary hover:text-accent hover:border-accent/30 transition-all flex items-center gap-1.5 shrink-0 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 active:scale-[0.98]">
                    <Shuffle className="h-3 w-3" /> 随机
                  </button>
                </div>
              )}
            </>
          )}
          </div>
        </div>
      </section>

      <section className="overflow-hidden rounded-card border border-border bg-surface">
        {/* 高级参数 (折叠) */}
        <div>
          <button type="button" onClick={() => setAdvancedOpen(v => !v)} aria-expanded={advancedOpen}
            className="flex w-full items-center gap-2 px-5 py-3.5 text-left transition-colors hover:bg-elevated/30 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/60">
            <SectionHeader label="高级参数" inline />
            <ChevronDown className={`ml-auto h-3.5 w-3.5 text-muted transition-transform duration-200 ${advancedOpen ? 'rotate-180' : ''}`} />
          </button>
          {advancedOpen && (
            <div className="grid grid-cols-1 gap-4 px-5 pb-4 md:grid-cols-3">
              <Field label="输出上限 max_tokens" hint="任务请求会被钳制到此值; 默认 16384">
                <input type="number" min={1} value={maxOutputTokens} onChange={e => setMaxOutputTokens(e.target.value)} placeholder="16384" className={INPUT_CLS} />
              </Field>
              <Field label="上下文窗口 (输入上限)" hint="超出时报错提示调大; 默认 128000">
                <input type="number" min={1} value={contextWindow} onChange={e => setContextWindow(e.target.value)} placeholder="128000" className={INPUT_CLS} />
              </Field>
              <Field label="助手工具轮数检查点" hint="连续 N 轮未完成时询问; 0 = 不检查; 默认 100">
                <input type="number" min={0} value={roundCheckpoint} onChange={e => setRoundCheckpoint(e.target.value)} placeholder="100" className={INPUT_CLS} />
              </Field>
            </div>
          )}
        </div>
      </section>

      {/* 操作卡: 安全说明 + 保存/清空 + 配置文件入口。
          独立成卡让「保存」始终在视觉收尾处, 不必滚过长表单才找到。 */}
      <section className="overflow-hidden rounded-card border border-border bg-surface">
        <div className="flex flex-col gap-3 px-5 py-4 sm:flex-row sm:items-center">
          <div className="flex min-w-0 items-start gap-2 sm:flex-1">
            <Shield className="mt-px h-3.5 w-3.5 shrink-0 text-muted/70" />
            <p className="text-[11px] leading-relaxed text-muted">
              {isCodexProvider
                ? 'Codex CLI 会复用本机已登录账户, 分析上下文将发送给 OpenAI/Codex。'
                : 'API Key 仅保存在本机项目文件, 不会上传到任何服务器。'}
            </p>
          </div>
          <div className="flex shrink-0 flex-wrap items-center justify-end gap-2">
            {testResult?.ok && (
              <span title="测试只验证当前表单, 不会保存配置; 通过后请点「保存配置」生效"
                className="inline-flex max-w-[280px] items-center gap-1.5 rounded-full border border-bear/25 bg-bear/[0.06] px-2 py-0.5 text-[10px] text-bear">
                <span className="h-1 w-1 shrink-0 rounded-full bg-bear" />
                <span className="min-w-0 truncate">{testResult.msg}</span>
              </span>
            )}
            {configured && (
              <button onClick={() => setConfirmClear(true)} disabled={clear.isPending} className="h-9 px-3.5 rounded-lg text-secondary hover:bg-danger/10 hover:text-danger text-sm flex items-center justify-center gap-1.5 disabled:opacity-50 transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-danger/60 focus-visible:ring-offset-1 focus-visible:ring-offset-surface active:scale-[0.98]" title="Clear AI provider configuration">
                <Trash2 className="h-3.5 w-3.5" />
                清空
              </button>
            )}
            <button onClick={handleTest} disabled={testing || !canTest} className="h-9 px-3.5 rounded-lg text-secondary hover:bg-elevated hover:text-foreground text-sm flex items-center justify-center gap-1.5 disabled:opacity-50 transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 focus-visible:ring-offset-1 focus-visible:ring-offset-surface active:scale-[0.98]" title="测试当前表单的连接, 不保存配置">
              {testing ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Wifi className="h-3.5 w-3.5" />}
              {testing ? '测试中' : '测试连接'}
            </button>
            <button onClick={() => save.mutate()} disabled={save.isPending || !canSave} className="h-9 px-5 rounded-lg bg-accent text-white text-sm font-medium flex items-center justify-center gap-2 hover:bg-accent/90 disabled:opacity-40 transition-all focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 focus-visible:ring-offset-1 focus-visible:ring-offset-surface active:scale-[0.98]">
              {save.isPending ? <Loader2 className="h-4 w-4 animate-spin" /> : saved ? <Check className="h-4 w-4" /> : <Save className="h-4 w-4" />}
              {save.isPending ? '保存中...' : saved ? '已保存' : '保存配置'}
            </button>
          </div>
        </div>

        {testResult && !testResult.ok && (
          <div role="alert" className="mx-5 mb-4 whitespace-pre-wrap rounded-lg bg-danger/10 px-3 py-2 text-sm leading-6 text-danger [overflow-wrap:anywhere]">
            {testResult.msg}
          </div>
        )}

        {/* 配置文件: Key 统一存放位置, 支持外部编辑后热加载 */}
        {s?.secrets_path && (
          <div className="border-t border-border/40 px-5 py-3" title="AI 与数据源 Key 统一存放在此文件; 外部编辑保存后点「重新加载」即生效, 无需重启。">
            <div className="flex items-center gap-2">
              <FileCog className="h-3.5 w-3.5 shrink-0 text-muted/70" />
              <span className="shrink-0 text-[11px] text-muted">配置文件</span>
              <code className="min-w-0 truncate rounded bg-base/70 px-1.5 py-0.5 font-mono text-[11px] text-secondary" title={s.secrets_path}>
                {s.secrets_path}
              </code>
              <span className="ml-auto flex shrink-0 items-center gap-1">
                <button type="button" onClick={copySecretsPath}
                  className="inline-flex items-center gap-1 rounded-lg px-2 py-1 text-[11px] text-muted transition-colors hover:bg-elevated hover:text-secondary">
                  {pathCopied ? <Check className="h-3 w-3 text-bear" /> : null}
                  {pathCopied ? '已复制' : '复制路径'}
                </button>
                <button type="button" onClick={reloadFromFile} disabled={settings.isFetching}
                  className="inline-flex items-center gap-1 rounded-lg px-2 py-1 text-[11px] text-muted transition-colors hover:bg-elevated hover:text-secondary disabled:opacity-50">
                  {reloaded ? <Check className="h-3 w-3 text-bear" /> : <RefreshCw className={`h-3 w-3 ${settings.isFetching ? 'animate-spin' : ''}`} />}
                  {reloaded ? '已同步' : '重新加载'}
                </button>
              </span>
            </div>
            <p className="mt-1.5 pl-[22px] text-[10px] leading-relaxed text-muted/80">
              可直接用编辑器修改本文件, 保存后点「重新加载」同步; 所有 AI 与数据源 Key 均在此统一管理。
            </p>
          </div>
        )}
      </section>
      </div>
      </AnchorWrap>

      {confirmClear && (
        <div className="fixed inset-0 z-50 flex items-center justify-center">
          <div className="absolute inset-0 bg-black/60 backdrop-blur-sm" onClick={() => setConfirmClear(false)} />
          <div className="relative w-[90vw] max-w-[380px] rounded-card border border-border bg-base shadow-2xl p-6">
            <h3 className="text-sm font-medium text-foreground mb-2">清空 AI 配置</h3>
            <p className="text-xs text-secondary mb-5 leading-relaxed">
              这会清空已保存的 provider、API Key、API 地址、模型和 Codex CLI 命令。之后可以重新配置。
            </p>
            <div className="flex items-center justify-end gap-2">
              <button onClick={() => setConfirmClear(false)} className="px-3 py-1.5 rounded-btn bg-elevated text-secondary hover:bg-elevated/80 text-sm transition-colors">
                取消
              </button>
              <button onClick={() => clear.mutate()} disabled={clear.isPending} className="px-3 py-1.5 rounded-btn bg-danger/15 text-danger hover:bg-danger/25 text-sm font-medium transition-colors disabled:opacity-50">
                {clear.isPending ? '清空中...' : '确认'}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}

// ===== 分区小标题 =====

function SectionHeader({ label, inline }: { label: string; inline?: boolean }) {
  return (
    <div className={`${inline ? '' : 'mb-3'} text-[10px] font-medium uppercase tracking-[0.14em] text-muted`}>
      {label}
    </div>
  )
}

// ===== 表单字段(统一 label + 输入框样式) =====

function Field({ label, hint, inline, children }: {
  label: string
  hint?: string
  inline?: boolean
  children: React.ReactNode
}) {
  if (inline) {
    return (
      <div className="flex items-center justify-between gap-3">
        <div>
          <div className="text-[10px] font-medium text-muted">{label}</div>
          {hint && <div className="text-[10px] text-muted/70 mt-0.5">{hint}</div>}
        </div>
        {children}
      </div>
    )
  }
  return (
    <div className="space-y-1.5">
      <div className="text-[10px] font-medium tracking-wide text-muted">{label}</div>
      {children}
      {hint && <div className="text-[10px] text-muted/80">{hint}</div>}
    </div>
  )
}

// ===== 开关 =====

function Toggle({ checked, onChange }: { checked: boolean; onChange: () => void }) {
  return (
    <button
      type="button"
      onClick={onChange}
      className={`relative inline-flex h-5 w-9 items-center rounded-full shrink-0 transition-colors duration-200 ${checked ? 'bg-accent' : 'bg-elevated'}`}
      aria-pressed={checked}
    >
      <span className={`inline-block h-3.5 w-3.5 rounded-full bg-white shadow-sm transition-transform duration-200 ${checked ? 'translate-x-[18px]' : 'translate-x-[3px]'}`} />
    </button>
  )
}
