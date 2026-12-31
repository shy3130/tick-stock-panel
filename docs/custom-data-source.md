# 自定义数据源接入

本项目默认使用 TickFlow。自定义数据源是一个可选扩展: 外部 HTTP 服务负责取数和整理, 本项目只把返回结果映射成内部标准字段, 然后复用现有存储、指标、enriched、策略和前端展示逻辑。

## 选用 YAML 的条件

要接管日 K、复权因子、实时行情等标准能力，使用本页的自定义数据源。专用 SDK、自定义签名或复杂请求可用 [Python Provider](./plugin-development.md)。只需向工作台增加一个研究字段、排名或自有数据表时，可以从 [扩展数据表配置](./extension-packages.md#单个扩展数据配置分享)开始。

让 AI 生成 YAML 时，给它一个脱敏的典型请求、当天真实响应、无数据响应与字段单位，再明确日期区间、分页和标的编码。用 [mock 示例](./examples/custom-data-source/README.md)先验证映射和能力路由。

## 支持范围

当前自定义源支持七类数据:

| 数据集 | 配置名 | 说明 |
| --- | --- | --- |
| 日K | `daily` | 批量返回指定区间的个股、指数或 ETF 日K。HTTP 源可配置 `asset_type_param` 向上游传入资产类型 |
| 除权因子 | `adj_factor` | 批量返回股票或 ETF 的除权事件，支持 `asset_type_param` |
| 实时行情 | `realtime` | 返回全市场快照,用于盘中 enriched 增量计算 |
| 分钟K | `minute` | 返回 1m 分钟K(需映射出 symbol / datetime / OHLC / 量; amount 成交额可缺省, 缺省时均价线降级显示 —) |
| 五档盘口 | `depth5` | 批量返回一组股票的买卖五档快照(逐批注入代码参数,无起止时间) |
| 全量分钟 | `full_minute` | 与 `minute` 同形;声明后可被路由为「全量分钟」生效源,内置服务盘中按当日窗口全市场批量落盘(仅修复轮语义,节奏下限 60s) |
| 财务数据 | `financial` | 一个配置覆盖全部五张财务表;请求时注入 `table` 参数由上游分发,五表按报告期累积落库(见下 `financial` 字段契约) |

`full_minute` 声明式源只提供修复轮(当日窗口批量);廉价增量端点
(`get_intraday_latest`)是 Python 插件契约,见
[plugin-development.md](./plugin-development.md)。

## 配置位置

把 YAML 放到运行数据目录下:

```text
data/data_sources/*.yaml
```

Dev 模式下，默认位置是项目根目录的 `data/`；Docker 部署中，项目的 `data/` 会挂载为容器内的 `/app/data`。可通过 `DATA_DIR` 覆盖。

Docker 里 URL 填 `127.0.0.1` 指的是容器自身：数据源服务跑在宿主机时，应改用 `host.docker.internal`（Linux `docker run` 需加 `--add-host=host.docker.internal:host-gateway` 才能解析，compose 已内置该映射；也可直接用宿主机内网 IP，如 `172.17.0.1`）。

修改 YAML 后可在「设置 -> 数据源」点击「重新加载」,或调用:

```bash
curl -X POST http://127.0.0.1:3018/api/settings/data-sources/reload
```

## 最小 YAML

```yaml
name: mock_source
display_name: "Mock 自定义数据源"
auth:
  type: none

datasets:
  daily:
    url: http://127.0.0.1:3021/daily
    method: POST
    batch: 100
    rpm: 200
    response_path: data
    field_map:
      ts_code: symbol
      trade_date: date
      open: open
      high: high
      low: low
      close: close
      vol: volume
      amt: amount
    transforms:
      date: "parse_date(value, '%Y-%m-%d')"

  adj_factor:
    url: http://127.0.0.1:3021/adj_factor
    method: POST
    batch: 100
    rpm: 200
    response_path: data
    field_map:
      ts_code: symbol
      trade_date: trade_date
      factor: ex_factor
    transforms:
      trade_date: "parse_date(value, '%Y-%m-%d')"

  realtime:
    url: http://127.0.0.1:3021/realtime
    method: GET
    rpm: 60
    response_path: data
    field_map:
      ts_code: symbol
      name: name
      last: last_price
      pre_close: prev_close
      open: open
      high: high
      low: low
      vol: volume
      amt: amount
      pct: change_pct
      amount_change: change_amount
      amplitude: amplitude
      turnover: turnover_rate
```

## 字段契约

### daily 必填

| 内部字段 | 含义 |
| --- | --- |
| `symbol` | 标准代码,如 `000001.SZ` |
| `date` | 交易日 |
| `open` / `high` / `low` / `close` | 不复权 OHLC |
| `volume` | 手，股票、ETF 和指数按每手 100 股或份换算。上游按股或份返回时先除以 100 |
| `amount` | 元。上游按千元返回时先乘 1000 |

上述单位适用于未复权日 K。自定义数据源负责显式换算，工作台不根据数值猜测单位。日 K 的 `asset_type_param` 同时适用于 GET、POST、整批与流式调用。批次请求失败会报错。已配置资产参数却整轮为空时，指数、ETF 同步会提示检查日期和路由。部分返回时按实际不同代码统计，缺失示例可用于区分上游历史范围、停牌和映射问题。

自定义源的指数和 ETF 日 K 在各批请求完成后才开始写入。覆盖结果中的 `received` 按本轮返回的不同代码统计，`missing_symbol_days` 按本地缺少的代码和交易日组合统计，`earliest_gap` 是最早的待核实日期。有逐日缺口时，即使代码齐全也会返回 `partial`。只核对同类资产已有行情、且该标的此前出现过的日期，无法仅据此判断整日断供、首条行情之前的缺失或停牌。盘后增量会向同一源重试最近 365 个自然日内的历史缺口，补拉结果中其他日期或代码的记录不会覆盖已有历史。

### adj_factor 必填

| 内部字段 | 含义 |
| --- | --- |
| `symbol` | 标准代码 |
| `trade_date` | 除权日期 |
| `ex_factor` | 复权因子 |

可选明细列 (提供即落库, 缺省为空): `dividend` 每股现金分红、`bonus` 每股送转比例、
`allot`/`allot_price` 配股比例与配股价、`prev_close` 除权前收盘 — 供等差显示投影
与全精度因子链重建。

### ETF 分红与折算明细（可选）

声明了 `adj_factor` 的 Python 插件可实现 `get_etf_actions(symbol: str) -> pl.DataFrame | list[dict]`。每次只返回指定 ETF 的完整场内历史，按登记日、除权日和事件类型区分记录。日期采用中国交易日历，提供日期对象或 `YYYY-MM-DD`。

| 字段 | 要求 |
| --- | --- |
| `symbol`、`record_date` | 必填。完整证券代码须与请求一致，如 `159399.SZ`。登记日按公告填写。 |
| `dividend` | 现金分红每份税前人民币金额，须同时给出 `ex_date` 除息日和 `payment_date` 发放日。公告如按每 10 份报价，先除以 10。 |
| `quantity_ratio` | 每份旧份额折为多少新份额，保留完整精度。优先给出 `ex_date` 生效交易日，未知时留空等待核对，不能用登记日代替。 |
| `fraction_policy` | 折算可按当次公告提供 `ceil`、`floor` 或 `half_up`。公告不明时留空。 |

每行仅填写一种事件，金额和比例使用正数，推荐十进制字符串。无事件返回空列表，请求或权限失败应抛出异常。请勿返回凭证、下载地址或客户信息。工作台只取上述字段，不从未选择的网站补查。未启用联网时可准备本地 `etf_actions`，见[跨除权日](./configuration.md#跨除权日)。

### realtime 必填

| 内部字段 | 含义 |
| --- | --- |
| `symbol` | 标准代码 |
| `last_price` | 最新价 |
| `prev_close` | 昨收 |
| `open` / `high` / `low` | 当日 OHLC |
| `volume` | 成交量 |

建议实时接口额外提供 `amount`、`change_pct`、`change_amount`、`amplitude`、`turnover_rate`、`name`。缺失时部分字段会由 pipeline 回算,但精度取决于可用输入。

`change_pct`、`amplitude`、`turnover_rate` 统一使用小数制,例如 `0.0366` 表示 `3.66%`。百分制单位必须在 realtime 数据集上**显式声明**,不做数值猜测(数值无法区分两种单位:`0.05` 既可能是 0.05% 也可能是 5%):

```yaml
datasets:
  realtime:
    url: https://api.example.com/snapshot
    pct_unit: percent   # 接口返回 3.66 表示 3.66%;小数制源声明 decimal 或省略
```

处理规则:

| 声明 | 行为 |
| --- | --- |
| `pct_unit: percent` | `change_pct` / `amplitude` / `turnover_rate` 无条件 `/100` |
| `pct_unit: decimal` | 三列原样透传 |
| 未声明 | `change_pct` 按截面中位数归一(A 股涨跌停 30% 上限使两种单位物理可分);`amplitude` / `turnover_rate` **置 `None`** 交由 pipeline 按价格与股本口径重算,并记录 WARNING |
| 列已配置 `transforms` | 视为用户已接管该列单位,原样透传 |

### depth5 必填

| 内部字段 | 含义 |
| --- | --- |
| `symbol` | 标准代码 |
| `asks` | 卖五档,嵌套数组 `[[价,量], ...]`,按卖一至卖五顺序 |
| `bids` | 买五档,嵌套数组 `[[价,量], ...]`,按买一至买五顺序 |

`asks` / `bids` 每档取前两个元素按数值解析为 `[价格, 手数]`,无法解析的价或量保留为空，后续档位不会前移。负数和非有限挂单量按未知处理，保留真实的零和小数。挂单量单位为手，前端计算封单额时再乘 100 换算为股。示例响应行:

```json
{ "code": "000001.SZ", "sell": [[10.01, 1200], [10.02, 800], [10.03, 500], [10.04, 300], [10.05, 200]],
  "buy":  [[10.00, 900], [9.99, 700], [9.98, 400], [9.97, 350], [9.96, 150]] }
```

对应映射 `code→symbol`、`sell→asks`、`buy→bids`。声明 depth5 后即可在设置 → 数据源 → 能力路由把五档生效源切到该自定义源;五档独立路由,失败不跨源回退。

五档的字段筛选与转换与其他数据集同一口径:显式映射 `源字段→目标列` 优先于响应里的同名原始键,同一份盘口换 JSON 键顺序读到的是同一个值;两个源字段同时映射到同一目标列且都出现在响应里时,因无法消歧整条盘口会被拒绝(不会按键顺序选值)。显式来源缺失时不会回退到已显式分配给另一目标列的原始键(同一原始值不会同时赋给买卖两侧,缺失侧保持未知)。时间/买卖档只映射一个字段或显式同名映射(如 `timestamp→timestamp`)时视为用户已选定该族字段,该族其余原始键(如未映射的 `datetime`、原始 `asks`)不再透传,不会被误读。`transforms` 同样生效,例如 `time→datetime` 配 `parse_datetime('%Y/%m/%d %H:%M:%S')` 可解析 `2026/12/21 10:00:00`。通过 YAML 或设置页注册五档源时，必须映射 `symbol`、`asks` 和 `bids` 三个字段。上游已使用标准字段名时填写同名映射。

个股封板按北京时间核对盘口与涨跌停名单的交易日。推荐映射 `timestamp`（Unix 毫秒）或 `datetime`（ISO 日期时间，无时区时按北京时间）。跨日、时间解析失败或已映射的时间缺失时，该股票本轮不参与判定。完全不提供时间的旧源仅可用于接收当天的名单。

工作台 ETF 盘中采集要求实时行情携带原始时间。请额外映射 `timestamp`（Unix 毫秒数）或 `datetime`（ISO 日期时间，无时区时按北京时间）。只有当前价格、缺少原始时间的源不能用于自动采集。

支持历史盘口的 Python 五档插件可额外实现 `get_etf_depth_history(symbol: str, day: date) -> pl.DataFrame | list[dict]`。每次只返回指定证券一个交易日的真实快照。每行含 `symbol`（如 `518880.SH`）、`datetime`（北京时间或带时区的时间）、`bid1`、`bid_volume1`、`ask1`、`ask_volume1` 至第 5 档。价格单位为元，数量为手，1 手等于 100 份。无挂单的档位价量都填 0，整天无数据返回空列表。工作台按决策时点保留当时可见的最近有效快照。已保存的手工数据优先，详见[五档与分红自动同步](./configuration.md#五档与分红自动同步)。

### financial 必填

| 内部字段 | 含义 |
| --- | --- |
| `symbol` | 标准代码(唯一硬性要求,缺 symbol 的帧被丢弃) |
| `period_end` | 报告期 `YYYY-MM-DD`;缺此列的帧不参与报告期合并,页面按时间排序失效 |
| `announce_date` | 公告日期 `YYYY-MM-DD`;缺省时按报告期排序,换手率用公告日判业务可用性 |

一个 `financial` 配置覆盖全部五张表,每次请求自动注入 `table`
参数(`metrics` / `income` / `balance_sheet` / `cash_flow` / `shares`)
由上游分发返回对应表数据;`shares` 表额外注入 `latest`(当期 `True` /
全历史 `False`)。映射为「外部字段 → 内部列」一对一:同一外部字段名只能
映射到一个内部列 — 若两张表存在同名字段且含义不同(如 `total` 在
balance_sheet 是资产、在 shares 是股本),无法分别映射,需要上游区分字段名
或只映射其一。两个外部字段映射同一内部列会在保存时被校验拒绝。某批响应
里完全缺失(而非为 null)的字段该批不落该列,跨批/跨轮合并会自动补 null。

每表 canonical 列(前端财务页与回测基本面因子按此消费;不映射的列在
页面显示为 —,不影响其他列):

- `metrics` 核心指标: `eps_basic` / `eps_diluted` / `bps`(每股净资产) /
  `ocfps`(每股经营现金流) / `roe` / `roe_diluted` / `roa` /
  `gross_margin`(毛利率) / `net_margin`(净利率) / `debt_to_asset_ratio`(资产负债率) /
  `revenue_yoy`(营收同比) / `net_income_yoy`(净利同比) /
  `operating_cash_to_revenue`(经营现金/营收) / `inventory_turnover`(存货周转率)
  —— 注意: 百分比列存**百分点**(12.3 表示 12.3%),与 realtime 的小数制不同
- `income` 利润表: `revenue`(营收) / `operating_cost`(营业成本) /
  `operating_profit`(营业利润) / `selling_expense`(销售费用) /
  `admin_expense`(管理费用) / `rd_expense`(研发费用) /
  `financial_expense`(财务费用) / `non_operating_income`(营业外收入) /
  `non_operating_expense`(营业外支出) / `total_profit`(利润总额) /
  `income_tax`(所得税) / `net_income`(净利润) /
  `net_income_attributable`(归母净利) / `net_income_deducted`(扣非净利) /
  `basic_eps` / `diluted_eps` —— 金额单位元
- `balance_sheet` 资产负债表: `total_assets`(资产总计) /
  `total_current_assets`(流动资产) / `total_non_current_assets`(非流动资产) /
  `cash_and_equivalents`(货币资金) / `accounts_receivable`(应收账款) /
  `inventory`(存货) / `fixed_assets`(固定资产) / `intangible_assets`(无形资产) /
  `goodwill`(商誉) / `total_liabilities`(负债合计) /
  `total_current_liabilities`(流动负债) / `total_non_current_liabilities`(非流动负债) /
  `short_term_borrowing`(短期借款) / `long_term_borrowing`(长期借款) /
  `accounts_payable`(应付账款) / `total_equity`(所有者权益) /
  `equity_attributable`(归母权益) / `retained_earnings`(未分配利润) /
  `minority_interest`(少数股东权益) —— 金额单位元
- `cash_flow` 现金流量表: `net_operating_cash_flow`(经营净额) /
  `net_investing_cash_flow`(投资净额) / `net_financing_cash_flow`(筹资净额) /
  `capex`(资本开支) / `net_cash_change`(现金净增加) —— 金额单位元
- `shares` 股本: `total_shares`(总股本,股) / `float_shares`(流通股本,股) —
  历史换手率按公告日(缺则报告期)取有效股本,无 `float_shares` 时回退维表最新股本

财务数据每周同步指标，也可手动同步全部表。首次请求各标的的历史，之后为已有标的取最新公告，为新增标的取历史。`latest_only` 仅控制请求范围。写入时只剔除全列相同的重复行，保留不同公告和同日差异，空值不跨版本补齐。切换源或上游返回空表时，本地历史保留。

财务分析、个股分析和助手按表、标的和报告期选取截至查询日已发布的最新整行，再取最近若干个不同报告期。同日有多份相互冲突的最新公告时提示核对。分析数据中的 `selected_announce_date`、`versions_available`、`restated` 分别表示所选公告日、可见版本数和是否存在多个版本。没有公告日的旧表只用于当前摘要，不用于指定历史日期的查询。回测因子从公告日之后的交易日起生效。

旧版本同步已合并掉的公告无法从现有行还原。若需重建历史，请先备份，再从能提供原始公告的源重新获取。

## 请求约定

- `daily` / `adj_factor` 会按 `batch` 切分 symbols。
- `minute` 由 HTTP Provider 自己按 `batch` 发请求并流式返回，核心不再额外按 50 只拆批。
  `rpm` 在同一源实例的连续调用之间继续限速，避免每次首批都跳过等待；`timeout` 沿用原配置。
  历史落盘逐帧保存，后续请求失败会明确标记未完成，已写入数据保留，不切换数据源。
- POST 请求会发送 JSON body: `symbols`、`start_time`、`end_time`。
- GET 请求会发送 query 参数: `symbols=000001.SZ,600000.SH`。
- `realtime` 必须是全市场快照接口,不支持逐个 symbol 拉实时行情。
- `depth5` 会按 `batch` 切分 symbols 逐批请求,只注入代码参数(无 `start_time` / `end_time`)。
- `financial` 同样按 `batch` 切分逐批请求,只注入代码参数 + `table` 表名(无起止时间);`shares` 表额外注入 `latest`。

可通过这些字段改参数名:

```yaml
symbols_param: symbols
start_param: start_time
end_param: end_time
```

日 K 和除权因子可分别设置 `asset_type_param`。例如在 `datasets.daily` 下填写 `asset_type_param: kind`，获取 ETF 时 GET 查询参数为 `kind=etf`，POST 的 JSON 请求体包含 `"kind": "etf"`。日 K 支持 `stock`、`index`、`etf`，因子支持 `stock` 和 `etf`。留空时不额外发送此参数。参数名不能与代码或起止时间重名。设置页的连通性测试使用 `stock`。

盘后同步遇到自定义日 K 源对指数或 ETF 整轮返回空数据时，会尝试 TickFlow。单独获取 ETF 历史时，请求区间可能完全早于上市日期，空结果会提示核对历史范围，不自动切换日 K 源。若请求批次报错，任务会报告失败。自定义除权因子源整批或部分未返回 ETF 记录时，只有 TickFlow 自身具备除权因子权限，程序才会向它补查缺少记录的代码。插件提供股票因子不会赋予这项权限。

分钟数据源还可配置资产类型和周期。

```yaml
asset_type_param: asset_type
freq_param: period
```

配置后，分钟请求会分别传入 `stock` / `etf` / `index` 和 `1m`；留空时不向上游发送这两个参数，以兼容已有数据源。

现有 YAML、Key 和本地分钟分区无需迁移。更新已注册的源配置时，在途流式拉取使用原实例，
结束后才释放旧连接；新调用使用新实例。盘中 `full_minute` 仍由独立刷新服务调度。

分时实时补拉仅使用请求标的、请求窗口内的整分钟数据。支持 09:25 的竞价记录及
上午和下午连续交易时段的起止分钟。量价须为有限数值，布尔值和其他无效量价只影响对应行。
分时补拉缺少必填量价列时使用已有本地数据兜底。零成交量可保留，无法提供有效成交额时留空。

### 请求超时

每个数据集可单独配置请求超时（秒），默认 30：

```yaml
timeout: 60
```

留空或省略时用默认 30 秒，可配置范围为大于 0 且不超过 300 秒；该值对数据同步与「试拉测试」均生效。在设置页编辑数据源时可在「超时」输入框修改（与 批量 / RPM / 响应路径 同行）。「试拉测试」直接使用当前表单内容，新建数据源或尚未保存的修改也可测试。

## 鉴权

支持三种简单鉴权:

```yaml
auth:
  type: bearer
  token_env: MY_DATA_TOKEN
```

```yaml
auth:
  type: header
  header: X-Token
  token_env: MY_DATA_TOKEN
```

```yaml
auth:
  type: query
  param: token
  token_env: MY_DATA_TOKEN
```

Token 可以放在系统环境变量或项目 `.env` 中。首次绑定凭据时，在服务器的 `data/data_sources/` YAML 中配置数据源、凭据变量、鉴权方式和数据集地址，然后重新加载。管理页面可试拉及保存同一数据源已授权的来源（协议、主机和端口）；新增来源或更换凭据时，请先更新本地 YAML。无鉴权数据源仍可直接在页面创建。

## 联调流程

1. 启动 mock 数据源:

```bash
cd docs/examples/custom-data-source
python mock_server.py
```

2. 复制示例配置:

```bash
mkdir -p data/data_sources
cp docs/examples/custom-data-source/mock_source.yaml data/data_sources/mock_source.yaml
```

3. 在「设置 -> 数据源」点击「重新加载」。

4. 使用「试拉测试」选择 `mock_source` 和 `daily` / `adj_factor` / `realtime`。

5. 保存数据源选择:

- 日K: `mock_source`
- 除权因子: `mock_source` (或保持默认 `tickflow`)
- 实时行情: `mock_source`

6. 触发同步或开启实时行情。

## 常见错误

| 现象 | 处理 |
| --- | --- |
| 列表里没有 custom 源 | 检查 YAML 是否放在 `data/data_sources/` 并点击重新加载 |
| errors 提示 missing mapped fields | `field_map` 没映射到必填内部字段 |
| 试拉 rows 为 0 | 检查 `response_path` 是否指向数组 |
| 日期列全为空 | 检查 `parse_date` 的格式是否和返回值一致 |
| 实时行情没刷新 | 确认实时数据源已保存为 custom,且返回全市场快照 |

## 用 AI 生成映射配置

接入沪深股票除权因子时，可让 AI 从现成的研究口径与样例开始。请提供脱敏的事件样例、供应商如何证明某只证券没有事件、是否分页，以及接口对开始日和结束日的定义。确认返回的是单次除权前价与除权后价之比后，在除权因子配置中选择对应的研究口径。若上游提供的是累计数列，先在供应商适配端依据其文档还原单次事件。[可直接试跑的样例](../packages/tivelo-data/README.md#从数据源直接采集沪深除权因子)

这个声明式接口要求一次响应返回本次证券和日期范围内的全部事件。数据引擎会拆分证券和日期窗口。若上游另有翻页游标或单页截断，插件应在返回本次响应前读完上游分页，并在任一页失败时返回错误。试拉时可选一只有多次除权的证券，核对首尾事件及累计因子。[请求与覆盖用例](../packages/tivelo-data/tests/test_cn_http.py)

```text
请为我的 adj_factor 接口生成可供 TSP 和独立 Tivelo Data 共用的 YAML。
核对单次事件方向、北京时间除权日、完整响应范围、凭据引用和供应商限流。
在测试中放入发生除权、已证实无事件、响应中缺席的三只股票。
通过 plan-http-factors 保存计划，再锁定导入，核对覆盖数和各自的累计因子。
最后改动一个来源字段，验证旧计划拒绝该变化，原快照仍可读取。
```

如果还需把同一源用于独立研究快照，先核对可用的采集入口及日期、原价和成交量依据。扩展表、供应商 ZIP 和 AI 客户端各有相应入口。[扩展数据与 AI 接入](secondary-development.md#扩展数据与供应商接入)

如果你的数据源 API 文档比较复杂,可以把 API 文档和返回示例丢给 AI,让它帮你生成 `field_map` 和 YAML 配置。

### 操作步骤

1. 从你的数据源获取 API 文档(接口地址、请求方式、返回字段说明)
2. 试拉一次,拿到返回的 JSON 示例
3. 把下面的 prompt 模板 + API 文档 + JSON 示例一起发给 AI
4. 把 AI 生成的 YAML 贴到 `data/data_sources/xxx.yaml`
5. 在设置页点「重新加载」,再「试拉测试」验证

### Prompt 模板

复制以下内容发给 AI(替换方括号部分):

```text
我在配置一个自定义数据源接入股票面板。请根据我的 API 文档和返回示例,生成 YAML 配置。

要求:
1. 输出标准 YAML 配置,包含 name / display_name / auth / datasets
2. 每个数据集的 field_map 把我的接口字段名映射到内部字段名
3. 日期类字段如果格式不是 YYYY-MM-DD, 加上 transforms 里的 parse_date
4. 只配置我能提供的接口, 不存在的数据集不要写

内部字段对照表:

日K (daily):
  symbol = 股票代码, 格式 000001.SZ / 600000.SH
  date = 交易日期
  open / high / low / close = OHLC
  volume = 成交量
  amount = 成交额

除权因子 (adj_factor):
  symbol = 股票代码
  trade_date = 除权日期
  ex_factor = 复权因子

实时行情 (realtime):
  symbol = 股票代码
  last_price = 最新价
  prev_close = 昨收价
  open / high / low = 当日 OHLC
  volume = 成交量
  amount = 成交额 (可缺省)
  change_pct = 涨跌幅 (小数, 0.0366 = 3.66%)
  change_amount = 涨跌额
  amplitude = 振幅 (小数, 0.024 = 2.4%)
  turnover_rate = 换手率 (小数, 0.05 = 5%)
  # 上游若返回百分数值 (3.66 表示 3.66%), 在 realtime 数据集声明 pct_unit: percent,
  # 不要依赖数值自动识别; 逐列转换也可用 transforms: turnover_rate: "value / 100"

分钟K (minute) 与 全量分钟 (full_minute, 字段同 minute):
  symbol = 股票代码
  # datetime 必须是北京时间墙钟 (如 2026-08-28 09:35:00), 不要返回 UTC;
  # 入口守卫会自动纠偏 UTC 特征帧, 但契约仍要求源头写对
  datetime = 北京时间墙钟 (YYYY-MM-DD HH:MM:SS)
  open / high / low / close = OHLC
  volume = 成交量
  amount = 成交额 (可缺省: 无法提供可靠成交额时不要映射, 前端均价线降级显示 —)

=== 我的 API 文档 ===
[把你的接口文档贴这里: URL / 请求方式 / 参数 / 返回字段说明]

=== 返回 JSON 示例 ===
[把试拉的 JSON 返回贴这里]
```

AI 会输出类似这样的结果:

```yaml
name: my_source
display_name: "我的数据源"
auth:
  type: bearer
  token_env: MY_API_TOKEN

datasets:
  daily:
    url: https://api.example.com/kline
    method: POST
    batch: 100
    rpm: 200
    response_path: data.list
    field_map:
      ts_code: symbol
      trade_date: date
      open: open
      vol: volume
    transforms:
      date: "parse_date(value, '%Y%m%d')"
```

把这段 YAML 保存为 `data/data_sources/my_source.yaml`,然后在设置页重新加载即可。
