import { useState, useEffect, useRef } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { motion, AnimatePresence } from 'framer-motion'
import { KeyRound, Play, Plus, Save, Trash2, X, Zap, Check, ChevronDown } from 'lucide-react'
import { api, type CustomSourceConfig, type DatasetConfig } from '@/lib/api'
import { toast } from '@/components/Toast'

// 暗色适配的标准输入框样式 (与 AI 页统一, bg-base 在暗色下为深色, 不会白底白字)
const INPUT_CLS =
  'w-full h-9 px-2.5 rounded-lg bg-base border-0 ring-1 ring-border/40 text-xs text-foreground placeholder:text-muted/30 focus:outline-none focus:ring-2 focus:ring-accent/40 transition-shadow'

const DATASETS = ['daily', 'instruments', 'adj_factor', 'realtime', 'minute', 'depth5', 'full_minute', 'financial'] as const
type DatasetKey = typeof DATASETS[number]

const DATASET_LABEL: Record<DatasetKey, string> = {
  daily: '日K',
  instruments: '个股维表',
  adj_factor: '除权因子',
  realtime: '实时行情',
  minute: '分钟K',
  depth5: '五档盘口',
  full_minute: '全量分钟',
  financial: '财务数据',
}

// 财务 canonical 全列 (与前端财务页 FIELD_DEFS / fuyao provider 映射对齐)。
// 一个 financial 配置覆盖全部五表 (metrics/income/balance_sheet/cash_flow/shares),
// 上游每个外部字段分别映射到其所属表的 canonical 列。
const FINANCIAL_ALL_FIELDS = [
  // 报告期骨架 (五表通用)
  'symbol', 'period_end', 'announce_date',
  // metrics: 核心指标 (pct 百分点制: 12.3 表示 12.3%)
  'eps_basic', 'eps_diluted', 'bps', 'ocfps', 'roe', 'roe_diluted', 'roa',
  'gross_margin', 'net_margin', 'debt_to_asset_ratio', 'revenue_yoy',
  'net_income_yoy', 'operating_cash_to_revenue', 'inventory_turnover',
  // income: 利润表
  'revenue', 'operating_cost', 'operating_profit', 'selling_expense',
  'admin_expense', 'rd_expense', 'financial_expense', 'non_operating_income',
  'non_operating_expense', 'total_profit', 'income_tax', 'net_income',
  'net_income_attributable', 'net_income_deducted', 'basic_eps', 'diluted_eps',
  // balance_sheet: 资产负债表
  'total_assets', 'total_current_assets', 'total_non_current_assets',
  'cash_and_equivalents', 'accounts_receivable', 'inventory', 'fixed_assets',
  'intangible_assets', 'goodwill', 'total_liabilities', 'total_current_liabilities',
  'total_non_current_liabilities', 'short_term_borrowing', 'long_term_borrowing',
  'accounts_payable', 'total_equity', 'equity_attributable', 'retained_earnings',
  'minority_interest',
  // cash_flow: 现金流量表
  'net_operating_cash_flow', 'net_investing_cash_flow', 'net_financing_cash_flow',
  'capex', 'net_cash_change',
  // shares: 股本 (换手率历史股本用)
  'total_shares', 'float_shares',
] as const

const TARGET_FIELDS: Record<DatasetKey, string[]> = {
  daily: ['symbol', 'date', 'open', 'high', 'low', 'close', 'volume', 'amount'],
  // instruments 行结构原样透传 (源行本身是 symbol/name/... + ext 形态),
  // field_map 可选; 仅当源用不同命名时才需要映射到以下标准列
  instruments: ['symbol', 'name', 'code', 'exchange', 'region', 'type'],
  adj_factor: ['symbol', 'trade_date', 'ex_factor'],
  realtime: ['symbol', 'name', 'last_price', 'prev_close', 'open', 'high', 'low', 'volume', 'amount', 'change_pct', 'change_amount', 'amplitude', 'turnover_rate', 'timestamp', 'session'],
  minute: ['symbol', 'datetime', 'open', 'high', 'low', 'close', 'volume', 'amount'],
  depth5: ['symbol', 'asks', 'bids'],
  full_minute: ['symbol', 'datetime', 'open', 'high', 'low', 'close', 'volume', 'amount'],
  // 财务只预填骨架三列, 具体指标从"添加映射"下拉按表选择 (全预填 60 行太长)
  financial: ['symbol', 'period_end', 'announce_date'],
}

// 财务的映射下拉选项 = 五表 canonical 全列 (预填只给骨架, 下拉覆盖全部)
// 维表/除权同样保留基础预填, 下拉补齐后端 _flatten_instruments / ADJ_DETAIL_COLS 支持的字段
const TARGET_OPTIONS: Record<DatasetKey, string[]> = {
  ...Object.fromEntries(
    (['daily', 'realtime', 'minute', 'depth5', 'full_minute'] as DatasetKey[]).map(
      k => [k, TARGET_FIELDS[k]],
    ),
  ),
  instruments: [
    ...TARGET_FIELDS.instruments,
    'listing_date', 'total_shares', 'float_shares', 'tick_size', 'limit_up', 'limit_down', 'limit_date',
  ],
  adj_factor: [
    ...TARGET_FIELDS.adj_factor,
    'event_status', 'dividend', 'bonus', 'allot', 'allot_price', 'prev_close',
  ],
  financial: [...FINANCIAL_ALL_FIELDS],
} as Record<DatasetKey, string[]>

// 内部字段的中文说明 (下拉选项展示用)
const FIELD_LABELS: Record<string, string> = {
  symbol: '股票代码 (如 000001.SZ / 600000.SH)',
  code: '交易所原始代码 (如 600000)',
  exchange: '交易所 (SH/SZ/BJ)',
  region: '市场区域 (如 CN)',
  type: '标的类型 (stock/etf/index)',
  date: '交易日期 (YYYY-MM-DD)',
  datetime: '时间戳 (YYYY-MM-DD HH:MM:SS)',
  open: '开盘价',
  high: '最高价',
  low: '最低价',
  close: '收盘价',
  volume: '成交量 (手)',
  amount: '成交额 (元)',
  trade_date: '除权日期 (YYYY-MM-DD)',
  ex_factor: '复权因子',
  event_status: '除权事件状态（event / no_events）',
  dividend: '每股现金分红 (元)',
  bonus: '每股送转比例',
  allot: '每股配股比例',
  allot_price: '配股价 (元)',
  listing_date: '上市日期 (YYYY-MM-DD)',
  tick_size: '最小价差 (元)',
  limit_date: '涨跌停价生效日 (YYYY-MM-DD)',
  limit_up: '涨停价 (元)',
  limit_down: '跌停价 (元)',
  name: '股票名称',
  last_price: '最新价',
  prev_close: '昨收价 / 除权前收盘价 (元)',
  change_pct: '涨跌幅 (小数 0.0366=3.66%)',
  change_amount: '涨跌额',
  amplitude: '振幅 (小数)',
  turnover_rate: '换手率 (小数 0.05=5%)',
  timestamp: '时间戳',
  session: '交易时段',
  asks: '卖五档 [[价,量]×5] (量:手)',
  bids: '买五档 [[价,量]×5] (量:手)',
  // 财务骨架
  period_end: '报告期 (YYYY-MM-DD)',
  announce_date: '公告日期 (YYYY-MM-DD)',
  // 财务 metrics
  eps_basic: '基本每股收益 EPS',
  eps_diluted: '稀释每股收益 EPS',
  bps: '每股净资产 BPS',
  ocfps: '每股经营现金流',
  roe: '净资产收益率 ROE (%)',
  roe_diluted: '稀释 ROE (%)',
  roa: '总资产收益率 ROA (%)',
  gross_margin: '销售毛利率 (%)',
  net_margin: '销售净利率 (%)',
  debt_to_asset_ratio: '资产负债率 (%)',
  revenue_yoy: '营收同比增长 (%)',
  net_income_yoy: '净利润同比增长 (%)',
  operating_cash_to_revenue: '经营现金/营收 (%)',
  inventory_turnover: '存货周转率',
  // 财务 income (金额:元)
  revenue: '营业收入 (元)',
  operating_cost: '营业成本 (元)',
  operating_profit: '营业利润 (元)',
  selling_expense: '销售费用 (元)',
  admin_expense: '管理费用 (元)',
  rd_expense: '研发费用 (元)',
  financial_expense: '财务费用 (元)',
  non_operating_income: '营业外收入 (元)',
  non_operating_expense: '营业外支出 (元)',
  total_profit: '利润总额 (元)',
  income_tax: '所得税 (元)',
  net_income: '净利润 (元)',
  net_income_attributable: '归母净利润 (元)',
  net_income_deducted: '扣非净利润 (元)',
  basic_eps: '基本每股收益 (元)',
  diluted_eps: '稀释每股收益 (元)',
  // 财务 balance_sheet (金额:元)
  total_assets: '资产总计 (元)',
  total_current_assets: '流动资产合计 (元)',
  total_non_current_assets: '非流动资产合计 (元)',
  cash_and_equivalents: '货币资金 (元)',
  accounts_receivable: '应收账款 (元)',
  inventory: '存货 (元)',
  fixed_assets: '固定资产 (元)',
  intangible_assets: '无形资产 (元)',
  goodwill: '商誉 (元)',
  total_liabilities: '负债合计 (元)',
  total_current_liabilities: '流动负债合计 (元)',
  total_non_current_liabilities: '非流动负债合计 (元)',
  short_term_borrowing: '短期借款 (元)',
  long_term_borrowing: '长期借款 (元)',
  accounts_payable: '应付账款 (元)',
  total_equity: '所有者权益合计 (元)',
  equity_attributable: '归母所有者权益 (元)',
  retained_earnings: '未分配利润 (元)',
  minority_interest: '少数股东权益 (元)',
  // 财务 cash_flow (金额:元)
  net_operating_cash_flow: '经营现金流净额 (元)',
  net_investing_cash_flow: '投资现金流净额 (元)',
  net_financing_cash_flow: '筹资现金流净额 (元)',
  capex: '固定资产/无形资产投资 (元)',
  net_cash_change: '现金净增加额 (元)',
  // 财务 shares (股)
  total_shares: '总股本 (股)',
  float_shares: '流通股本 (股)',
}

function normalizeConfig(config: CustomSourceConfig): CustomSourceConfig {
  return {
    ...config,
    name: config.name.toLowerCase().trim(),
    display_name: config.display_name.trim() || config.name.toLowerCase().trim(),
    datasets: Object.fromEntries(
      Object.entries(config.datasets).map(([key, dataset]) => {
        const normalized = { ...dataset }
        if (key === 'realtime') {
          delete normalized.symbols_param
          delete normalized.start_param
          delete normalized.end_param
        }
        // 五档/财务为逐批快照: 只注入代码参数(财务另注入 table 表名), 起止时间不参与请求
        if (key === 'depth5' || key === 'financial') {
          delete normalized.start_param
          delete normalized.end_param
        }
        return [
          key,
          {
            ...normalized,
            field_map: Object.fromEntries(
              Object.entries(dataset.field_map).filter(([source]) => !source.startsWith('__pending_'))
            ),
          },
        ]
      })
    ),
  }
}

function emptyConfig(): CustomSourceConfig {
  return { name: '', display_name: '', auth: { type: 'none' }, datasets: {} }
}

export function DataSourceEditor({
  existingName,
  initial,
  onCancel,
  onSaved,
  activeName,
  onActivate,
  onDelete,
}: {
  existingName?: string
  initial?: CustomSourceConfig | null
  onCancel: () => void
  onSaved: () => void
  activeName: string
  onActivate: (name: string) => void
  onDelete?: () => void
}) {
  const isNew = !existingName
  const [config, setConfig] = useState<CustomSourceConfig>(() => initial ? structuredClone(initial) : emptyConfig())
  const [activeTab, setActiveTab] = useState<DatasetKey>('daily')

  // 编辑现有源: 从后端拉完整配置 (每次挂载都重新拉, 不用缓存, 确保拿到最新保存的配置)
  const fetchCfg = useQuery({
    queryKey: ['data-source-detail', existingName],
    queryFn: () => api.dataSource(existingName!),
    enabled: !!existingName && !initial,
    staleTime: 0,
  })

  useEffect(() => {
    if (fetchCfg.data) {
      setConfig(structuredClone(fetchCfg.data))
    }
  }, [fetchCfg.data])

  const save = useMutation({
    mutationFn: () => {
      // 提交前校验: 每个已启用数据集必须填了 URL
      for (const [key, ds] of Object.entries(config.datasets)) {
        if (!ds.url.trim()) {
          throw new Error(`数据集「${DATASET_LABEL[key as DatasetKey] || key}」未填写接口 URL`)
        }
        if (
          ds.timeout != null &&
          (!Number.isFinite(ds.timeout) || ds.timeout <= 0 || ds.timeout > 300)
        ) {
          throw new Error(
            `数据集「${DATASET_LABEL[key as DatasetKey] || key}」超时必须在 0 到 300 秒之间`
          )
        }
      }
      return api.saveDataSource(normalizeConfig(config))
    },
    onSuccess: () => {
      toast(isNew ? '数据源已创建' : '数据源已更新', 'success')
      // 保存后强制重新拉取最新配置, 让数据集开关状态正确刷新
      fetchCfg.refetch()
      onSaved()
    },
    onError: (e: Error) => {
      toast(e.message, 'error')
    },
  })

  const setDatasetEnabled = (key: DatasetKey, enabled: boolean) => {
    setConfig(prev => {
      const next = { ...prev, datasets: { ...prev.datasets } }
      if (enabled) {
        if (!next.datasets[key]) {
          next.datasets[key] = { url: '', method: 'POST', response_path: 'data', field_map: {} }
        }
      } else {
        delete next.datasets[key]
      }
      return next
    })
  }

  const updateDataset = (key: DatasetKey, patch: Partial<DatasetConfig>) => {
    setConfig(prev => ({
      ...prev,
      datasets: { ...prev.datasets, [key]: { ...prev.datasets[key], ...patch } as DatasetConfig },
    }))
  }

  const canSave = !!config.name.trim() && !save.isPending
  const loading = !!existingName && !initial && fetchCfg.isLoading
  const isActive = !isNew && activeName === existingName

  return (
    <section className="rounded-card border border-border bg-surface overflow-hidden">
      {/* 头部 */}
      <div className="px-6 py-4 border-b border-border/60 flex items-center justify-between">
        <div className="flex items-center gap-3">
          <div className={`h-9 w-9 rounded-lg flex items-center justify-center ${isNew ? 'bg-accent/10' : 'bg-elevated'}`}>
            {isNew ? <Plus className="h-4 w-4 text-accent" /> : <KeyRound className="h-4 w-4 text-secondary" />}
          </div>
          <div>
            <h2 className="text-sm font-semibold text-foreground">{isNew ? '新增数据源' : '编辑数据源'}</h2>
            <p className="text-[11px] text-muted">{isNew ? '配置一个自定义 HTTP 数据源' : config.display_name || existingName}</p>
          </div>
        </div>
        <div className="flex items-center gap-2">
          {!isNew && isActive && (
            <span className="inline-flex items-center gap-1 text-[10px] text-accent bg-accent/10 px-2 py-1 rounded">
              <Check className="h-2.5 w-2.5" /> 使用中
            </span>
          )}
          {!isNew && !isActive && config.name.trim() && (
            <button
              onClick={() => onActivate(config.name.toLowerCase().trim())}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-btn bg-accent/10 text-accent text-xs font-medium hover:bg-accent/20 transition-colors"
            >
              <Zap className="h-3.5 w-3.5" /> 切换为当前数据源
            </button>
          )}
          {!isNew && onDelete && (
            <button
              onClick={onDelete}
              className="inline-flex items-center gap-1 px-3 py-1.5 rounded-btn text-xs text-muted hover:text-danger hover:bg-danger/10 transition-colors"
            >
              <Trash2 className="h-3 w-3" /> 删除
            </button>
          )}
        </div>
      </div>

      {loading ? (
        <div className="p-12 text-center text-sm text-muted">加载配置...</div>
      ) : (
        <div className="grid grid-cols-1 lg:grid-cols-[260px_1fr]">
          {/* 左: 基本信息 + 鉴权 + 数据集开关 */}
          <div className="p-5 space-y-4 border-r border-border/40">
            <Field label="名称" hint="小写字母/数字/下划线">
              <input
                value={config.name}
                onChange={e => setConfig({ ...config, name: e.target.value })}
                placeholder="my_tushare"
                disabled={!isNew}
                className={`${INPUT_CLS} w-full disabled:opacity-60`}
              />
            </Field>
            <Field label="显示名">
              <input
                value={config.display_name}
                onChange={e => setConfig({ ...config, display_name: e.target.value })}
                placeholder="我的 Tushare"
                className={`${INPUT_CLS} w-full`}
              />
            </Field>
            <Field label="鉴权">
              <div className="space-y-2">
                <select
                  value={config.auth.type}
                  onChange={e => setConfig({ ...config, auth: { ...config.auth, type: e.target.value } })}
                  className={`${INPUT_CLS} w-full`}
                >
                  <option value="none">无需鉴权</option>
                  <option value="bearer">Bearer Token</option>
                  <option value="header">自定义 Header</option>
                  <option value="query">Query 参数</option>
                </select>
                {config.auth.type !== 'none' && (
                  <input
                    value={config.auth.token_env ?? ''}
                    onChange={e => setConfig({ ...config, auth: { ...config.auth, token_env: e.target.value } })}
                    placeholder="环境变量名 (MY_TOKEN)"
                    className={`${INPUT_CLS} w-full`}
                  />
                )}
              </div>
            </Field>

            <div className="pt-2 border-t border-border/30 space-y-1.5">
              <div className="text-[10px] uppercase tracking-widest text-muted">数据集</div>
              {DATASETS.map(key => {
                const enabled = !!config.datasets[key]
                return (
                  <button
                    key={key}
                    onClick={() => setActiveTab(key)}
                    className={`w-full flex items-center gap-2 px-2.5 py-2 rounded-btn text-sm transition-colors ${
                      activeTab === key ? 'bg-elevated text-foreground' : 'text-secondary hover:bg-elevated/50'
                    }`}
                  >
                    <span className={`h-1.5 w-1.5 rounded-full shrink-0 ${enabled ? 'bg-accent' : 'bg-muted/30'}`} />
                    <span className="flex-1 text-left">{DATASET_LABEL[key]}</span>
                    {enabled
                      ? <span className="text-[9px] text-accent">已配置</span>
                      : <span className="text-[9px] text-muted/50">回退 TF</span>
                    }
                    <Toggle
                      checked={enabled}
                      onChange={(e) => { e?.stopPropagation(); setDatasetEnabled(key, !enabled) }}
                    />
                  </button>
                )
              })}
            </div>
          </div>

          {/* 右: 当前数据集详情 */}
          <div className="p-5">
            <DatasetDetail
              key={activeTab}
              config={config}
              datasetKey={activeTab}
              cfg={config.datasets[activeTab]}
              providerName={config.name.toLowerCase().trim() || existingName || ''}
              onUpdate={(patch) => updateDataset(activeTab, patch)}
              onFieldMap={(fm) => updateDataset(activeTab, { field_map: fm })}
              onToggle={(v) => setDatasetEnabled(activeTab, v)}
            />
          </div>
        </div>
      )}

      {/* 底部保存栏 */}
      <div className="px-6 py-3.5 border-t border-border/60 flex items-center justify-between bg-elevated/20">
        <div className="text-[11px] text-muted">
          {Object.keys(config.datasets).length} 个数据集已配置
        </div>
        <div className="flex items-center gap-2">
          <button onClick={onCancel} className="px-3 py-1.5 rounded-btn text-sm text-secondary hover:text-foreground transition-colors">
            取消
          </button>
          <button
            onClick={() => save.mutate()}
            disabled={!canSave}
            className="inline-flex items-center gap-1.5 px-4 py-1.5 rounded-btn bg-accent text-white text-sm font-medium hover:bg-accent/90 disabled:opacity-50 transition-colors"
          >
            <Save className="h-3.5 w-3.5" />
            {save.isPending ? '保存中...' : '保存'}
          </button>
        </div>
      </div>
    </section>
  )
}

function DatasetDetail({
  config,
  datasetKey,
  cfg,
  providerName,
  onUpdate,
  onFieldMap,
  onToggle,
}: {
  config: CustomSourceConfig
  datasetKey: DatasetKey
  cfg?: DatasetConfig
  providerName: string
  onUpdate: (patch: Partial<DatasetConfig>) => void
  onFieldMap: (fm: Record<string, string>) => void
  onToggle: (v: boolean) => void
}) {
  const enabled = !!cfg
  const [testSymbols, setTestSymbols] = useState('000001.SZ,600000.SH')
  const [showParams, setShowParams] = useState(false)
  // realtime 为全市场快照不注入任何参数; depth5/financial 逐批注入代码参数但无起止时间
  const showSymbolsParam = datasetKey !== 'realtime' && datasetKey !== 'instruments'
  const showTimeParams = datasetKey !== 'realtime' && datasetKey !== 'depth5' && datasetKey !== 'financial' && datasetKey !== 'instruments'
  const test = useMutation({
    mutationFn: () => api.testDataSource(
      providerName,
      datasetKey,
      testSymbols.split(/[,\s]+/).map(s => s.trim()).filter(Boolean),
      normalizeConfig({
        ...config,
        datasets: cfg ? { [datasetKey]: cfg } : {},
      }),
    ),
  })

  return (
    <div>
      <div className="flex items-center justify-between mb-4">
        <div className="flex items-center gap-2">
          <h3 className="text-sm font-medium text-foreground">{DATASET_LABEL[datasetKey]}</h3>
          <span className="text-[10px] text-muted/50 font-mono">{datasetKey}</span>
        </div>
        <Toggle checked={enabled} onChange={() => onToggle(!enabled)} />
      </div>

      <AnimatePresence mode="wait">
        {enabled && cfg ? (
          <motion.div
            key="content"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.12 }}
            className="space-y-4"
          >
            <div className="grid grid-cols-1 md:grid-cols-[1fr_90px] gap-2">
              <Field label="接口 URL">
                <input
                  value={cfg.url}
                  onChange={e => onUpdate({ url: e.target.value })}
                  placeholder="https://my.api/daily"
                  className={`${INPUT_CLS} w-full`}
                />
              </Field>
              <Field label="方法">
                <select
                  value={cfg.method}
                  onChange={e => onUpdate({ method: e.target.value })}
                  className={`${INPUT_CLS} w-full`}
                >
                  <option value="GET">GET</option>
                  <option value="POST">POST</option>
                </select>
              </Field>
            </div>

            <div className="grid grid-cols-2 lg:grid-cols-4 gap-2">
              <Field label="批量">
                <input
                  value={cfg.batch ?? ''}
                  onChange={e => onUpdate({ batch: e.target.value ? Number(e.target.value) : null })}
                  placeholder="100"
                  className={`${INPUT_CLS} w-full`}
                />
              </Field>
              <Field label="RPM">
                <input
                  value={cfg.rpm ?? ''}
                  onChange={e => onUpdate({ rpm: e.target.value ? Number(e.target.value) : null })}
                  placeholder="200"
                  className={`${INPUT_CLS} w-full`}
                />
              </Field>
              <Field label="超时">
                <input
                  type="number"
                  min="0.1"
                  max="300"
                  step="any"
                  value={cfg.timeout ?? ''}
                  onChange={e => onUpdate({ timeout: e.target.value ? Number(e.target.value) : null })}
                  onWheel={e => e.currentTarget.blur()}
                  placeholder="30"
                  className={`${INPUT_CLS} w-full`}
                />
              </Field>
              <Field label="响应路径">
                <input
                  value={cfg.response_path}
                  onChange={e => onUpdate({ response_path: e.target.value })}
                  placeholder="data.list"
                  className={`${INPUT_CLS} w-full`}
                />
              </Field>
            </div>

            {datasetKey === 'daily' && (
              <Field label="日线研究口径">
                <select
                  aria-label="日线研究口径"
                  className={INPUT_CLS}
                  value={cfg.research_profile ?? ''}
                  onChange={e => onUpdate({ research_profile: e.target.value ? 'cn.equity.regular.raw.lot100.v1' : null })}
                >
                  <option value="">未声明</option>
                  <option value="cn.equity.regular.raw.lot100.v1">沪深 A 股常规竞价 · 未复权 · 手 / 元</option>
                </select>
                <p className="mt-1 text-xs text-muted">选择前请核对上游日线。此口径包含收盘竞价，每手 100 股，成交额以人民币元计。</p>
              </Field>
            )}

            {datasetKey === 'minute' && (
              <Field label="分钟研究口径">
                <select
                  aria-label="分钟研究口径"
                  aria-describedby="minute-research-help"
                  className={INPUT_CLS}
                  value={cfg.research_profile ?? ''}
                  onChange={e => onUpdate({ research_profile: (e.target.value || null) as DatasetConfig['research_profile'] })}
                >
                  <option value="">未声明</option>
                  <option value="cn.equity.regular.1m.raw.lot100.start.v1">时间戳为分钟开始（首根 09:30）</option>
                  <option value="cn.equity.regular.1m.raw.lot100.end.v1">时间戳为分钟结束（首根 09:31）</option>
                </select>
                <p id="minute-research-help" className="mt-1 text-xs text-muted">仅用于沪深股票的未复权 1 分钟线。时间为北京时间，映射后的成交量以手计，每手 100 股。成交额以人民币元计，缺失可留空。</p>
              </Field>
            )}

            {datasetKey === 'adj_factor' && (
              <Field label="除权因子研究口径">
                <select
                  aria-label="除权因子研究口径"
                  className={INPUT_CLS}
                  value={cfg.research_profile ?? ''}
                  onChange={e => onUpdate({ research_profile: e.target.value ? 'cn.equity.ex-factor.events.v1' : null })}
                >
                  <option value="">未声明</option>
                  <option value="cn.equity.ex-factor.events.v1">沪深 A 股 · 单次除权前价 / 除权后价</option>
                </select>
                <p className="mt-1 text-xs text-muted">每次请求须返回区间内完整的除权事件。供应商能确认无事件时，可映射 event_status 为 no_events。</p>
              </Field>
            )}

            {/* 请求参数字段映射 — 折叠区 */}
            <div>
              <button
                type="button"
                onClick={() => setShowParams(v => !v)}
                className="w-full flex items-center gap-1.5 mb-2"
              >
                <span className="text-[10px] uppercase tracking-widest text-muted">请求参数字段映射</span>
                <ChevronDown className={`h-3 w-3 text-muted transition-transform ${showParams ? 'rotate-180' : ''}`} />
              </button>
              <div className="text-[10px] text-muted/50 mb-1.5">
                改外部接口的参数名（留空用默认）
              </div>
              {datasetKey === 'financial' && (
                <div className="text-[10px] text-muted/50 mb-1.5">
                  一个财务配置覆盖全部五表；请求时自动附带 <span className="font-mono">table</span> 参数
                  (metrics/income/balance_sheet/cash_flow/shares)，上游据此返回对应表数据。
                  shares 表额外附带 <span className="font-mono">latest</span> 参数（当期/历史）。
                </div>
              )}
              <AnimatePresence initial={false}>
                {showParams && (
                  <motion.div
                    initial={{ height: 0, opacity: 0 }}
                    animate={{ height: 'auto', opacity: 1 }}
                    exit={{ height: 0, opacity: 0 }}
                    transition={{ duration: 0.15 }}
                    className="overflow-hidden"
                  >
                    <div className="grid grid-cols-1 sm:grid-cols-3 gap-2 pt-1">
                      {showSymbolsParam && (
                        <Field label="代码参数">
                          <input
                            value={cfg.symbols_param ?? ''}
                            onChange={e => onUpdate({ symbols_param: e.target.value || undefined })}
                            placeholder="symbols"
                            className={`${INPUT_CLS} w-full`}
                          />
                        </Field>
                      )}
                      {showTimeParams && (
                        <>
                          <Field label="起始时间参数">
                            <input
                              value={cfg.start_param ?? ''}
                              onChange={e => onUpdate({ start_param: e.target.value || undefined })}
                              placeholder="start_time"
                              className={`${INPUT_CLS} w-full`}
                            />
                          </Field>
                          <Field label="结束时间参数">
                            <input
                              value={cfg.end_param ?? ''}
                              onChange={e => onUpdate({ end_param: e.target.value || undefined })}
                              placeholder="end_time"
                              className={`${INPUT_CLS} w-full`}
                            />
                          </Field>
                          <Field label="资产类型参数（可选）">
                            <input
                              value={cfg.asset_type_param ?? ''}
                              onChange={e => onUpdate({ asset_type_param: e.target.value || null })}
                              placeholder="asset_type"
                              className={`${INPUT_CLS} w-full`}
                            />
                          </Field>
                        </>
                      )}
                      {(datasetKey === 'minute' || datasetKey === 'full_minute') && (
                        <Field label="周期参数">
                          <input
                            value={cfg.freq_param ?? ''}
                            onChange={e => onUpdate({ freq_param: e.target.value || null })}
                            placeholder="period"
                            className={`${INPUT_CLS} w-full`}
                          />
                        </Field>
                      )}
                      {datasetKey === 'realtime' && (
                        <div className="col-span-full text-[10px] text-muted/50">
                          实时行情为全市场快照接口，不逐标的拉取，无需配置请求参数名。
                        </div>
                      )}
                      {datasetKey === 'instruments' && (
                        <div className="col-span-full text-[10px] text-muted/50">
                          个股维表为全表接口，一次返回全市场标的，无需配置请求参数名。
                        </div>
                      )}
                    </div>
                  </motion.div>
                )}
              </AnimatePresence>
            </div>

            <div>
              <div className="flex items-center justify-between mb-2">
                <div className="text-[10px] uppercase tracking-widest text-muted">响应参数字段映射</div>
                <a
                  href="https://github.com/shy3130/tickflow-stock-panel/blob/main/docs/custom-data-source.md#用-ai-生成映射配置"
                  target="_blank"
                  rel="noreferrer"
                  className="text-[10px] text-accent/70 hover:text-accent hover:underline"
                >
                  AI 帮你整理映射 →
                </a>
              </div>
              <div className="text-[10px] text-muted/50 mb-1.5">
                {datasetKey === 'instruments'
                  ? '不设置映射时保留原始字段。映射涨跌停价时，请同时把上游交易日期映射到 limit_date，只有当日限价会写入。'
                  : '外部字段 → 内部字段 · 不知道怎么填? 点上方链接用 AI 整理'}
              </div>
              <FieldMapEditor
                key={datasetKey}
                fieldMap={cfg.field_map}
                targets={TARGET_FIELDS[datasetKey]}
                options={TARGET_OPTIONS[datasetKey]}
                autoPrefill={datasetKey !== 'instruments'}
                onChange={onFieldMap}
              />
            </div>

            <div className="pt-3 border-t border-border/30">
              <div className="flex items-center gap-2 mb-2">
                <Play className="h-3 w-3 text-muted" />
                <span className="text-[11px] font-medium text-secondary">测试连接</span>
              </div>
              <div className="flex items-center gap-2">
                <input
                  value={testSymbols}
                  onChange={e => setTestSymbols(e.target.value)}
                  className={`${INPUT_CLS} flex-1 text-xs`}
                  placeholder="测试标的, 逗号分隔"
                />
                <button
                  onClick={() => test.mutate()}
                  disabled={test.isPending || !cfg.url}
                  className="inline-flex items-center gap-1 px-3 py-1.5 rounded-btn bg-elevated text-secondary hover:text-foreground text-xs disabled:opacity-40 transition-colors"
                >
                  {test.isPending ? '测试中...' : '测试'}
                </button>
              </div>
              {test.data && (
                <div className="mt-2 rounded-lg border border-accent/20 bg-accent/5 px-3 py-2 text-xs">
                  <span className="text-accent font-medium">{test.data.rows}</span> 行
                  <span className="text-muted mx-1.5">·</span>
                  列: <span className="text-secondary">{test.data.columns.join(', ')}</span>
                </div>
              )}
              {test.isError && (
                <div className="mt-2 text-xs text-danger">测试失败, 请检查接口和映射</div>
              )}
            </div>
          </motion.div>
        ) : (
          <motion.div
            key="empty"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            className="py-12 text-center"
          >
            <div className="text-sm text-muted mb-1">{DATASET_LABEL[datasetKey]} 未启用</div>
            <div className="text-[11px] text-muted/60">启用后此数据集将由该自定义源提供, 未启用则回退 TickFlow</div>
            <button
              onClick={() => onToggle(true)}
              className="mt-3 inline-flex items-center gap-1 px-3 py-1.5 rounded-btn bg-accent/10 text-accent text-xs font-medium hover:bg-accent/20 transition-colors"
            >
              <Plus className="h-3 w-3" /> 启用{DATASET_LABEL[datasetKey]}
            </button>
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  )
}

function FieldMapEditor({
  fieldMap,
  targets,
  options,
  autoPrefill = true,
  onChange,
}: {
  fieldMap: Record<string, string>
  targets: string[]
  // 下拉可选列; 缺省 = targets。财务预填仅骨架三列, 下拉给五表全列。
  options?: string[]
  // fieldMap 为空时是否预填全部内部字段的空行; 透传型数据集(instruments)无需映射, 关掉避免误导
  autoPrefill?: boolean
  onChange: (fm: Record<string, string>) => void
}) {
  const choices = options ?? targets
  // 内部用数组维护行的稳定身份, 避免 Record 在编辑空行时 key 漂移导致输入框失焦
  const [rows, setRows] = useState<Array<{ src: string; target: string; id: number }>>(() => {
    const entries = Object.entries(fieldMap)
    // 有意义的映射 (src 非空且非 pending)
    const real = entries.filter(([s, t]) => s.trim() && t.trim() && !s.startsWith('__pending_'))
    // pending 行 (外部字段名还没填, 但 target 已选)
    const pending = entries.filter(([s]) => s.startsWith('__pending_'))
    if (real.length > 0 || pending.length > 0) {
      return [
        ...real.map(([src, target], i) => ({ src, target, id: i + 1 })),
        ...pending.map(([, target], i) => ({ src: '', target, id: real.length + i + 1 })),
      ]
    }
    // fieldMap 为空时自动预填该数据集的所有内部字段 (外部字段名留空待填)
    return autoPrefill ? targets.map((target, i) => ({ src: '', target, id: i + 1 })) : []
  })
  const nextId = useRef(targets.length + 1)

  // rows 变化时立即同步到父级 (含空 src 的草稿行, 用 __pending_ 前缀保留)
  // 这样切换 tab 再切回来, 未填完的映射行不会丢
  useEffect(() => {
    const out: Record<string, string> = {}
    let pendingIdx = 0
    for (const r of rows) {
      const s = r.src.trim()
      if (s && r.target.trim()) {
        out[s] = r.target.trim()
      } else if (r.target.trim()) {
        // 外部字段名还没填, 用临时 key 保留 target 选择
        out[`__pending_${pendingIdx++}`] = r.target.trim()
      }
    }
    onChange(out)
  }, [rows])  // eslint-disable-line react-hooks/exhaustive-deps

  const emit = (newRows: typeof rows) => {
    setRows(newRows)
  }

  const updateRow = (id: number, patch: Partial<{ src: string; target: string }>) => {
    emit(rows.map(r => (r.id === id ? { ...r, ...patch } : r)))
  }

  const removeRow = (id: number) => {
    const filtered = rows.filter(r => r.id !== id)
    emit(filtered.length > 0 ? filtered : [{ src: '', target: '', id: nextId.current++ }])
  }

  const addRow = () => {
    emit([...rows, { src: '', target: '', id: nextId.current++ }])
  }

  const hasValid = rows.some(r => r.src.trim() && r.target.trim())

  return (
    <div className="space-y-1.5">
      {!hasValid && (
        <div className="text-[11px] text-muted/60 py-1">填写外部字段名后自动生效, 无需的字段可删除</div>
      )}
      {rows.map((row) => (
        <div key={row.id} className="grid grid-cols-[1fr_auto_1.2fr_auto] gap-1.5 items-center">
          <input
            value={row.src}
            onChange={e => updateRow(row.id, { src: e.target.value })}
            placeholder="外部字段名"
            className={`${INPUT_CLS} text-xs`}
          />
          <span className="text-muted/50 text-[10px]">→</span>
          <select
            value={choices.includes(row.target) ? row.target : ''}
            onChange={e => updateRow(row.id, { target: e.target.value })}
            className={`${INPUT_CLS} text-xs ${row.target && !choices.includes(row.target) ? 'text-warning' : ''}`}
          >
            <option value="">{row.target || '(选择)'}</option>
            {choices.map(t => (
              <option key={t} value={t}>
                {t}（{FIELD_LABELS[t] || t}）
              </option>
            ))}
          </select>
          <button
            onClick={() => removeRow(row.id)}
            className="text-muted hover:text-danger p-0.5 transition-colors"
          >
            <X className="h-3 w-3" />
          </button>
        </div>
      ))}
      <button
        onClick={addRow}
        className="inline-flex items-center gap-1 text-xs text-accent hover:text-accent/80 mt-1"
      >
        <Plus className="h-3 w-3" /> 添加映射
      </button>
    </div>
  )
}

function Field({ label, hint, children }: { label: string; hint?: string; children: React.ReactNode }) {
  return (
    <div className="space-y-1.5">
      <div className="flex items-center justify-between">
        <span className="text-[10px] uppercase tracking-widest text-muted">{label}</span>
        {hint && <span className="text-[9px] text-muted/50 normal-case">{hint}</span>}
      </div>
      {children}
    </div>
  )
}

function Toggle({ checked, onChange }: { checked: boolean; onChange: (e?: React.MouseEvent) => void }) {
  return (
    <button
      type="button"
      onClick={onChange}
      className={`relative inline-flex h-4 w-7 items-center rounded-full transition-colors ${checked ? 'bg-accent' : 'bg-elevated'}`}
      aria-pressed={checked}
    >
      <span className={`inline-block h-3 w-3 rounded-full bg-white shadow-sm transition-transform ${checked ? 'translate-x-[14px]' : 'translate-x-[2px]'}`} />
    </button>
  )
}
