# local_datasource 设计（先设计后编码）

本机通达信系数据 → DuckDB 统一库 → FastAPI:3021（tickflow 自定义数据源契约）。
全流程**无客户端**：只允许 ① vipdoc 离线文件直读 ② tdx_down 裸协议 7709 直连。
禁止 TQ / 17709 / TdxW / 任何需要打开客户端的通道（代码里不出现这些路径）。

## 0. 实测标定（本设计的数据依据，2026-11-08 本机）

| 事实 | 证据 |
| --- | --- |
| vipdoc 日线 | `D:/new_tdx_mock/vipdoc/{sh,sz,bj}/lday/*.day`，sh 4844 / sz 4377 / bj 358 个文件，共 18,343,964 条记录，全量文件读 31.9s |
| `.day` 记录布局 | 32B `<IIIIIfII` = date(YYYYMMDD), open/high/low/close(**×100 整数**), amount(**元** float32), volume(**股** uint32), reserved |
| `.day` 量纲证明 | sz000001 2026-11-03：amount 2,488,701,696 / close 11.77 = 211,444,494 股 ≈ volume 213,967,424 → volume 单位=**股**，入库需 ÷100 换「手」 |
| vipdoc 5分 | `fzline/*.lc5` 各市场 4844/4380/356 个，每文件 12528 根（≈261 交易日），日期编码 `year=2004+(d>>11)`, `rem=d&0x7FF`, `month=rem//100`, `day=rem%100`（十进制拆分，非位域）；实测覆盖 2025-09-15 → **2026-10-19**（比日线旧） |
| `.lc5` 记录布局 | 32B `<HHfffffII` = dateenc, minute(HH*60+MM), open/high/low/close(**元** float32), amount(元), volume(**股**), reserved；证明：sh600519 15:00 amount 63,171,136 / close 1324.97 = 47,676 股 ≈ volume 47,700 |
| vipdoc 1分 | `minline/*.lc1` = **0 个文件** → 1 分钟线离线不可得，只能走 7709 协议 |
| 日线新鲜度 | 多数文件到 2026-11-06，但 sz000001.day 停在 2026-11-03 → 逐文件不齐，增量必须用协议补 |
| 7709 直连 | `_hq_api()` 连接 0.13s；`code_list(markets=(0,1),kind="stock")` 7.9s/5225 只；全市场逐 80 只批量报价 3.1s/5200 条（周日仍返回上一交易日快照） |
| 市场号 | 0=深 1=沪 **2=北**（`920000` 在 market 0 返回空、market 2 有数据；`get_security_count(2)=393`，但 `get_security_list(2)` 无返回 → BJ 代码表只能从 vipdoc bj 目录拿） |
| 同花顺 realhead 量纲 | `hs_600519` 实测 `10`=现价 1453.00、`6`=昨收 1452.00、`7`/`8`/`9`=开/高/低、`13`=成交量 **4284772 股**、`19`=成交额 6199528300 元、`69`/`70`=涨/跌停；与 tdx_down 同日快照逐项对齐（÷100 后 volume 42847.72 手 vs 协议 42847 手，比值 1.0000，201 只全市场 top 成交额样本 max_rel_diff=0） |
| 同花顺代码↔symbol | 沪深北统一 `hs_` 前缀；`marketid` 17=SH 33=SZ **151=BJ**（`marketType` 只有 HS_stock_sh/sz/gem，BJ 为空）→ 交易所判据 marketid 优先，其次 marketType 后缀，最后回落本地前缀规则 |
| 同花顺会话 | `runtime/session.json` 的 `expires` 由纯协议 RSA 登录脚本维护（实测余量 24h）；`docookie2.php` 返回 Set-Cookie 与 base cookie 合并后可访问 d./basic. 数据域；无 cookie 时 realhead 也返回 200（不依赖鉴权，仍带 cookie 以走已验证链路） |
| 同花顺概念 | `pc_concept/subordinate/v1/total_list` 实测 200：`data[]` 是**概念树**（8 个一级 + children，展平 47 个，字段 index_code/concept_name/degree/market_id），**不含成分股清单**；已试 6 个猜测的"成分"子路径全部 404（`.../stock_list`、`.../list`、`.../detail`、`member/v1/list`、`constituent`、`sub_stock`）→ 不编造接口，只落概念层级表 |
| 万得 REST | `wmstock.wind.com.cn` 会话头只认 `windsessionid`（实测缺头 401/10010、无效 403/10011）；四个 cmdCode 的真实响应结构取自 wind-data 落盘证据（0101001 `resultObject=[YYYYMMDD,[{windCode,name,chg,seats,onBillNum}]]`、0100001 `["20261106",...]` 65 天、0246001 10 条预告、0501001 单个 dict）；`chg`/`growth*` 是百分数 → 入库 ÷100 |
| 万得会话现状（2026-11-08 实测） | 三条历史 sid 全部 403/10011；`cosmos_client.py` 纯协议 TCP 重铸 P81 回包解密明文 `Session Auth fail.`（`runtime/logs/cosmos_client_run1/run_20261108_1035*.log`）→ **拿不到会话**，四个数据集 `status=skipped` 记原委；解析器改用 wind-data 存档真实响应做离线自检（`sync_log` 的 `wind_*.parser` 行，1/62/65/10 行） |
| 万得 checkKey | `MD5(windCode+tradeDate+userId+seed)` 大写；实测向量 `600519.SH|20261106|100820805|test` → `81265723D521548DA3460E223E502F60`（取自 wind-data `wmstock_e2e6a` 200 响应请求），selfcheck 守住该公式 |
| 报价量纲 | `get_security_quotes`：600519 vol=42847、amount=6,199,528,448、price=1453 → 42847×100×1453≈amount → 报价 vol 单位=**手**，amount=**元** |
| K线量纲(日线) | `get_security_bars(9,1,"600519")` vol=42847、amount=6,199,528,448、close=1453 → amount/(vol×100×close)=1.000 → 协议**日线** vol 单位=**手**，入库不换算 |
| K线量纲(分钟) | `get_security_bars(8,...)` 600519 2026-11-05 09:31 vol=224900、amount=327,090,112、close=1455.99 → amount/(vol×close)=1.001 → 协议**分钟线** vol 单位=**股**（与日线不同！）；入库 ÷100 换「手」 |
| 分钟量纲闭环校验 | 修正后 600519.SH 1m 日成交量之和 = 46,712 / 42,848 手，同日日线 = 46,712 / 42,847 手（差 <0.01%）；000001.SZ 1,228,997 / 1,640,276 手 = 日线完全一致。selfcheck 已加同量纲断言防回归 |
| 财务包 | `vipdoc/cw/gpcwYYYYMMDD.dat` 148 期；头 `<hI1H3L`=(ver, report_date, max_count, table_size, report_size=2336)；记录表 `<6s1c1L`(code, ch, offset)，每条 584 个 float32 |
| 财务字段对齐 | 中文列名表（mootdx `financial/columns.py`，581 项）第 k 项 = 该记录数组第 **k-1** 个 float（与 tdx_down 用 308/238 列的口径一致）；校验：茅台 资产总计 3.091e11 = 负债 4.695e10 + 权益 2.621e11（比值 1.0000）、eps 35.57×总股本 1.2500817e9 = 4.447e10 ≈ 归母净利润 4.452e10（比 0.999）、毛利率 89.6%；宁德 营收 2.769e11/毛利率 23.9%；平安银行 营收 7.062e10 |
| 除权除息 | `get_xdxr_info` category==1：600519 2026-06-26 fenhong=280.2423（每 10 股派 280.24 元 → 每股 28.024 元） |
| tickflow 内部口径 | `indicators/pipeline.py:745` 注释 `换手率(%) = volume(手) * 10000 / float_shares(股)` → **daily/minute 的 volume 内部单位是「手」**；`_apply_adj_factor` 注释 → `ex_factor` = 单次除权事件的 **pre/post 比值（个股级、非累积）** |
| DuckDB 文件锁 | Windows 下 read-only 连接持独占文件锁：reader 打开时 writer `IO Error: 另一个程序正在使用此文件`；且只读连接打开后看不到后续写入（快照语义）→ 服务端必须「每次请求短连接 + 用完即关」 |

## 1. 服务接口表（FastAPI, 127.0.0.1:3021）

只读 DuckDB；除 realtime 外不在请求路径打外部接口。统一响应 `{"data": [...], "error": null|"..."}`，
`data` 即 tickflow YAML 的 `response_path: data`。**取不到 → `data: []` + `error`，绝不编造。**

| 端点 | 方法 | 入参 | data 行字段 | 空/错条件 |
| --- | --- | --- | --- | --- |
| `/healthz` | GET | – | `{ok, db, symbols, kline_daily_rows, snapshot_age_sec}` | DB 不可用 → 503 |
| `/daily` | POST | `symbols[], start_time, end_time` | `symbol,date,open,high,low,close,volume,amount` | 参数缺失/DB 无行 |
| `/adj_factor` | POST | 同上 | `symbol,trade_date,ex_factor` | 同上 |
| `/realtime` | GET | `symbols`（忽略） | `symbol,name,last_price,prev_close,open,high,low,volume,amount,change_pct,change_amount,amplitude,turnover_rate,snap_time` | 库空且协议失败 |
| `/minute` | POST | `symbols[],start_time,end_time,asset_type,period` | `symbol,datetime,open,high,low,close,volume,amount` | 库无该 period 行 |
| `/financial` | POST | `table,symbols[],latest` | 见 §3 financial 列族 | 表名不认/库无财务 |

符号标准化（入口与出口都做）：接受 `000001.SZ` / `sz000001` / `000001`；输出恒为 `000001.SZ`、`600519.SH`、`833171.BJ`。
裸 6 位代码按前缀推断交易所：`5/6/9→SH`，`0/1/2/3→SZ`，`4/8→BJ`（带后缀时后缀优先，前缀与后缀冲突以后缀为准）。

时间参数容错：接受 `2024-01-01`、`2024-01-01T00:00:00`（tickflow 用 `datetime.isoformat()`）、`20240101`，一律截到日期。

## 2. 取数链路（多源 + 优先级）

| 数据集 | 主源（优先级 1） | 补充源（优先级 2） | 3/4 | 备注 |
| --- | --- | --- | --- | --- |
| instruments | vipdoc 目录文件名 | tdx_down `code_list`（带名称） | – | BJ 代码只能来自 vipdoc bj 目录 |
| kline_daily | **vipdoc .day**（离线、全历史） | tdx_down `get_security_bars(9)` 补最近缺口 | – | 量纲：vipdoc 股→手；协议本来就是手。缺口判据：标的 `max(trade_date)` 落后库内最新交易日且落后不超过 `daily.lag_window_days`(30) 天，只取 `gap_bars`(15) 根、只插晚于该标的最后日期的行 |
| kline_minute(5m) | **vipdoc .lc5** | – | – | 离线 bulk，只到 2026-10-19 |
| kline_minute(1m) | – | **tdx_down `get_security_bars(8)`** | – | 离线无 .lc1，1m 必须联网；协议 vol=股 → 入库 ÷100（见 §0） |
| adj_factor | – | tdx_down `get_xdxr_info` + 库内日线收盘价算 ex_factor | – | 离线文件无除权表 |
| realtime_snapshot | – | tdx_down 批量 `get_security_quotes`（全市场） | – | 唯一在请求路径允许打协议的端点 |
| financial / share_capital | **vipdoc cw/gpcwYYYYMMDD.dat** | tdx_down `financial`（GP 服务器，按需） | – | 默认离线包解析 |
| ths_snapshot | **同花顺 realhead**（无客户端 HTTP） | – | – | 旁路表，不进 tickflow `/realtime`；universe=`realtime_snapshot` 成交额 top `ths.snapshot_limit`(200)；单只失败只计数跳过 |
| ths_concept | **同花顺概念树 total_list** | – | – | 只有概念层级，无成分股（实测 6 个成分接口路径 404，不编造） |
| wind_lhb / wind_calendar / wind_stockcheck / wind_forecast | **万得 wmstock REST expoHttp** | – | – | 会话可用才写；会话死 → skipped + 离线真实响应解析自检；`trade_date` 做分区键 |
| wind_moneyflow | – | – | – | 0102001 账号权益死锁（wmstock_api.md §9.6/§9.8 两次终审）→ **不请求**，仅建表留位 |

> 同花顺/万得是**旁路源**：只进自己的表，tickflow 五端点与 `local_tdx.yaml` 不变，下游直接查库。
> 两者的登录/会话铸造都不在本仓库实现、不依赖任何客户端：同花顺引用 `ths-data/src/scripts/mint_session.py`
> （纯协议 RSA，剩余有效期 < `ths.refresh_hours`(2h) 时续票），万得引用 `wind-data/src/scripts/cosmos_client.py`
> （纯协议 TCP 握手，失败即 skipped 且带 `mint_cooldown_sec`(1800s) 冷却，不每次同步都重打上游）。

realtime 的超龄策略：`snap_time` 距今 > `realtime.max_age_sec`(60s) → 服务端进程内直接走一次协议刷新（结果缓存在内存 60s，不回写 DB，保持「服务层只读」）；协议失败 → 返回库里旧快照 + `error`；库也空 → `{"data": [], "error": "..."}`。

## 3. DuckDB 表结构 DDL

`local_datasource/data/local.duckdb`（gitignore，D 盘）。金额单位元、volume 单位手、change_pct/amplitude/turnover_rate 小数制。

```sql
CREATE TABLE IF NOT EXISTS instruments(
  symbol VARCHAR PRIMARY KEY, code VARCHAR, name VARCHAR, exchange VARCHAR,
  market TINYINT, asset_type VARCHAR, source VARCHAR, updated_at TIMESTAMP);

CREATE TABLE IF NOT EXISTS kline_daily(               -- 不复权 OHLC
  symbol VARCHAR, trade_date DATE, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
  volume DOUBLE, amount DOUBLE, source VARCHAR, synced_at TIMESTAMP,
  PRIMARY KEY(symbol, trade_date));

CREATE TABLE IF NOT EXISTS kline_minute(
  symbol VARCHAR, period VARCHAR, bar_time TIMESTAMP,
  open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, volume DOUBLE, amount DOUBLE,
  source VARCHAR, synced_at TIMESTAMP,
  PRIMARY KEY(symbol, period, bar_time));             -- period: 1m | 5m

CREATE TABLE IF NOT EXISTS adj_factor(
  symbol VARCHAR, trade_date DATE, ex_factor DOUBLE, source VARCHAR, synced_at TIMESTAMP,
  PRIMARY KEY(symbol, trade_date));                   -- ex_factor = 除权前收/除权价，非累积

CREATE TABLE IF NOT EXISTS realtime_snapshot(
  symbol VARCHAR PRIMARY KEY, name VARCHAR, snap_time TIMESTAMP,
  last_price DOUBLE, prev_close DOUBLE, open DOUBLE, high DOUBLE, low DOUBLE,
  volume DOUBLE, amount DOUBLE, change_pct DOUBLE, change_amount DOUBLE,
  amplitude DOUBLE, turnover_rate DOUBLE, market TINYINT, source VARCHAR);

CREATE TABLE IF NOT EXISTS financial_report(
  symbol VARCHAR, report_date DATE,
  eps DOUBLE, eps_deducted DOUBLE, retained_per_share DOUBLE, bvps DOUBLE,
  cap_reserve_per_share DOUBLE, roe DOUBLE, ocf_per_share DOUBLE,
  revenue DOUBLE, operating_cost DOUBLE, net_profit DOUBLE, net_profit_attrib DOUBLE,
  total_assets DOUBLE, total_liab DOUBLE, equity DOUBLE, cash DOUBLE,
  ocf_net DOUBLE, icf_net DOUBLE, fcf_net DOUBLE,
  source VARCHAR, synced_at TIMESTAMP,
  PRIMARY KEY(symbol, report_date));

CREATE TABLE IF NOT EXISTS share_capital(
  symbol VARCHAR, report_date DATE, total_share DOUBLE, float_share DOUBLE,
  source VARCHAR, synced_at TIMESTAMP,
  PRIMARY KEY(symbol, report_date));

CREATE TABLE IF NOT EXISTS sync_log(
  seq BIGINT PRIMARY KEY, ts TIMESTAMP, dataset VARCHAR, source VARCHAR,
  status VARCHAR, rows INTEGER, seconds DOUBLE, message VARCHAR);
```

financial 列族 ↔ gpcw 中文列名索引（约定：名称表第 k 项 = 记录数组第 k-1 个 float）：

| 输出列 | gpcw 列名 | k | 单位 |
| --- | --- | --- | --- |
| eps | 基本每股收益 | 1 | 元 |
| eps_deducted | 扣除非经常性损益每股收益 | 2 | 元 |
| retained_per_share | 每股未分配利润 | 3 | 元 |
| bvps | 每股净资产 | 4 | 元 |
| cap_reserve_per_share | 每股资本公积金 | 5 | 元 |
| roe | 净资产收益率 | 6 | % |
| ocf_per_share | 每股经营现金流量 | 7 | 元 |
| cash | 货币资金 | 8 | 元 |
| total_assets | 资产总计 | 40 | 元 |
| total_liab | 负债合计 | 63 | 元 |
| equity | 所有者权益（或股东权益）合计 | 72 | 元 |
| revenue | 其中：营业收入 | 74 | 元 |
| operating_cost | 其中：营业成本 | 75 | 元 |
| net_profit | 五、净利润 | 95 | 元 |
| net_profit_attrib | 归属于母公司所有者的净利润 | 96 | 元 |
| ocf_net | 经营活动产生的现金流量净额 | 107 | 元 |
| icf_net | 投资活动产生的现金流量净额 | 119 | 元 |
| fcf_net | 筹资活动产生的现金流量净额 | 128 | 元 |
| total_share | 总股本 | 238 | 股 |
| float_share | 已上市流通A股 | 239 | 股 |

tickflow `table` 取值 → 列族的分发：`metrics`→每股指标+roe；`income`→利润 4 列；`balance_sheet`→资产负债 4 列；
`cash_flow`→现金流 3 列；`shares`→`share_capital`。都带 `symbol, report_date`。

### 3b. 旁路源表（同花顺 / 万得）

```sql
CREATE TABLE IF NOT EXISTS ths_snapshot(
  symbol VARCHAR PRIMARY KEY, ths_code VARCHAR, name VARCHAR, snap_time TIMESTAMP,
  last_price DOUBLE, prev_close DOUBLE, open DOUBLE, high DOUBLE, low DOUBLE,
  volume DOUBLE, amount DOUBLE, change_pct DOUBLE, limit_up DOUBLE, limit_down DOUBLE,
  source VARCHAR, synced_at TIMESTAMP);          -- 独立表：/realtime 契约仍只有 tdx_down 一个源

CREATE TABLE IF NOT EXISTS ths_concept(
  concept_code VARCHAR PRIMARY KEY, concept_name VARCHAR, parent_code VARCHAR, depth TINYINT,
  degree VARCHAR, concept_degree VARCHAR, market_id VARCHAR, source VARCHAR, synced_at TIMESTAMP);

CREATE TABLE IF NOT EXISTS wind_lhb(
  trade_date DATE, symbol VARCHAR, name VARCHAR, chg_pct DOUBLE, seats VARCHAR,
  on_bill_num INTEGER, source VARCHAR, synced_at TIMESTAMP, PRIMARY KEY(trade_date, symbol));

CREATE TABLE IF NOT EXISTS wind_calendar(
  trade_date DATE PRIMARY KEY, source VARCHAR, synced_at TIMESTAMP);   -- 0100001 复盘日历（交易日清单）

CREATE TABLE IF NOT EXISTS wind_stockcheck(
  trade_date DATE, symbol VARCHAR, report_date DATE, payload JSON,
  source VARCHAR, synced_at TIMESTAMP, PRIMARY KEY(trade_date, symbol));

CREATE TABLE IF NOT EXISTS wind_forecast(
  trade_date DATE, symbol VARCHAR, name VARCHAR, report_year VARCHAR, report_period VARCHAR,
  pre_alert_type VARCHAR, net_profit_range VARCHAR, net_profit_changing VARCHAR,
  growth_lower_pct DOUBLE, growth_upper_pct DOUBLE, alert_date DATE, prepare_date DATE,
  source VARCHAR, synced_at TIMESTAMP, PRIMARY KEY(trade_date, symbol));

CREATE TABLE IF NOT EXISTS wind_moneyflow(      -- 留位：0102001 不请求
  trade_date DATE, symbol VARCHAR, money_type VARCHAR, net_inflow DOUBLE,
  source VARCHAR, synced_at TIMESTAMP, PRIMARY KEY(trade_date, symbol, money_type));
```

字段映射（ths realhead / wind expoHttp → 库列；价格元、volume 手、ratio 小数制、wind `trade_date` 为分区键）：

| 上游 | 上游键 | 库列 | 换算 |
| --- | --- | --- | --- |
| ths | `items["10"]/["6"]/["7"]/["8"]/["9"]` | last_price / prev_close / open / high / low | 原值（元） |
| ths | `items["13"]` | volume | **÷100**（股→手，实测与协议同日一致） |
| ths | `items["19"]` | amount | 原值（元） |
| ths | `items["69"]/["70"]` | limit_up / limit_down | 原值；占位 `-1`/空串 → NULL |
| ths | `items.updateTime` | snap_time | 行情时刻（闭市=最后成交时刻）；`items.time` 仅兜底 |
| ths total_list | `data[].index_code / concept_name / children_concepts` | concept_code / concept_name / parent_code+depth | 树展平，实测 47 节点 |
| wind 0101001 | `resultObject[0]` / `[].windCode/name/chg/seats/onBillNum` | trade_date / symbol / name / chg_pct / seats / on_bill_num | chg **÷100** |
| wind 0100001 | `resultObject[]` | wind_calendar.trade_date | YYYYMMDD → DATE |
| wind 0501001 | `resultObject`（整体） | payload JSON + report_date=achievementTime | 字段不固定，原样存 JSON |
| wind 0246001 | `resultObject[].windCode/windName/preAlertType/…Limit/recentAlertDate/prepareDaylightDate` | symbol/name/pre_alert_type/growth_lower_pct·upper_pct/alert_date/prepare_date | growth ÷100 |

单位与判重：`ths_snapshot` 用 `INSERT OR REPLACE`（同源重复跑幂等覆盖）；`wind_*` 走 §4 的
「暂存 + 优先级条件删除 + 插入」，`src_prio('wind')=1`，不会覆盖任何 tdx/vipdoc 行。

## 4. 多源合并去重策略

优先级：`vipdoc(4) > tdx_down(3) > ths(2) > wind(1)`，数值列存列 + `source` 列。

写库统一走「暂存表 + 两段 SQL」，可重入、幂等：

```sql
CREATE TEMP TABLE stage AS SELECT ...;                                   -- 本次批次
DELETE FROM kline_daily t USING stage s                                  -- 只在高优先级或同源时覆盖
 WHERE t.symbol=s.symbol AND t.trade_date=s.trade_date
   AND priority(t.source) <= priority(s.source);
INSERT INTO kline_daily SELECT * FROM stage;
```

- 同源重复跑：后写覆盖前写（`<=`），因此增量可安全重放。
- 低优先级源不得覆盖高优先级源（协议补的 11-06 日线不会被 vipdoc 的 11-03 数据回退；反之一旦 vipdoc 更新到 11-06，vipdoc 覆盖协议行）。
- `realtime_snapshot` 只有 tdx_down 一个源，直接 `INSERT OR REPLACE`。
- `instruments` 名称：协议有名称就用协议，vipdoc-only 代码（BJ）名称留空由协议补，主键 symbol 去重。
 - `ths_snapshot` 同理走 `INSERT OR REPLACE`（自己一张表，不与 `realtime_snapshot` 抢优先级）；
   `ths_concept` / `wind_*` 用「暂存 + 优先级条件删除 + 插入」，`source` 恒为 `ths`/`wind`，
   因此**永远覆盖不到** vipdoc/tdx_down 的行（`src_prio` 2/1 < 3/4）。
- 每个数据集每次写入落一行 `sync_log(dataset, source, status, rows, seconds, message)`，冲突/降级信息写在 message。

## 5. 失败回退策略

| 故障 | 行为 |
| --- | --- |
| vipdoc 目录/文件缺失 | 该 symbol 该 period 无行；不报错、不造数；`sync_log=failed/skipped` 记原委 |
| vipdoc 文件长度非 32B 整数倍 | 截断到整条记录，尾部残字节丢弃并记 `sync_log.message` |
| 上游脏日期（实测协议侧返回过 `64214548` 这种 year=6421 的 bar） | `valid_ymd` 掩码丢弃（年 1900~2100 / 月 1~12 / 日 1~31），不入库、不猜测；丢弃条数写进 `sync_log.message` |
| gpcw 包 < 1MB（未发布的占位包，实测 20B/35KB） | 跳过该期，`status=skipped` |
| 7709 连不上（`RuntimeError: 无法连接行情服务器`） | realtime：内存缓存 → 库内旧快照 → `{"data": [], "error": "..."}`；daily/adj/minute-live：`sync_log=failed`，服务照常返回库内已有数据 |
| 报价批次部分失败 | 只保留成功批次；返回行数 < universe 时在 error 里说明部分失败 |
| DuckDB 被 sync 进程占用（文件独占锁） | 服务端只读连接 3 次退避重试（50/100/200ms）；仍失败 → `{"data": [], "error": "db busy"}`。sync 侧写入前重试获取写锁（最多 20 次 × 0.5s），拿不到就 `status=failed` 退出非零 |
| 参数为空 / 表名未知 | 400 + `{"data": [], "error": "..."}` |
| symbol 无法识别 | 忽略该 symbol 并在 error 列出 `unresolved` |
| 上游整体无数据 | 一律空数组 + error，**不做任何插值/填充/借价** |
| 同花顺 `session.json` 缺失/过期 | 调 `mint_session.py` 续票一次；仍失败 → `sync_log(ths_snapshot/ths_concept, ths, skipped)` 记原因，其它源照跑；单只 realhead 失败只计数跳过（note 里写 `%d/%d 只失败`） |
| 同花顺 cookie 被拒（401/403） | 强制重做一次 `docookie2.php` 后重试该只；再失败计入失败数 |
| 万得无会话（缓存 sid 403 / 重铸 `Session Auth fail.`） | 四个 `wind_*` 全部 `skipped` + 原因；重铸带 1800s 冷却；**不写任何行**，改用存档真实响应跑 `wind_*.parser` 自检行证明映射可用 |
| 万得 `resultObject` 缺失/结构异常（含 0102001 那类"200 但空"） | 视为该数据集无数据：`skipped`/`failed` 记 resultCode/resultMessage 摘要，绝不用空值或旧值补 |

## 6. 命令行与运行

```text
python sync.py --full            # instruments + vipdoc 全历史日线 + vipdoc 财务包（约 2~3 分钟，18M 行）
python sync.py --daily           # 协议补最近 N 天日线缺口 + adj_factor + 全市场快照
python sync.py --realtime        # 只刷 realtime_snapshot
python sync.py --minute          # vipdoc .lc5 批量入库（5m，约 120M 行，可选）
python sync.py --minute-live --symbols 600519.SH,000001.SZ   # 协议拉 1m 入库
python sync.py --ths                 # 同花顺无客户端：ths_snapshot(成交额 top N) + ths_concept
python sync.py --wind                # 万得 REST：wind_lhb/calendar/stockcheck/forecast（会话不可用→skipped）
python sync.py --extra               # 上面两个一起（--full/--daily 末尾也会自动带一次）
python sync.py --loop            # 常驻：盘中 30s 刷快照，收盘后跑一次 --daily
python server.py                 # FastAPI 127.0.0.1:3021
python selfcheck.py              # 起服务 → 实调五端点 → 断言字段/量纲/单位 → 打印证据
```

依赖：`backend/.venv`（fastapi/uvicorn/duckdb/pandas/pyarrow 已有）+ `pytdx`（tdx_down 底层，`uv pip install pytdx` 装进同一 venv，见 requirements.txt）。
`tdx_down` 通过 `config.tdx_down_path` 加入 `sys.path` 直接 import 复用，不重写协议层。
`sync.py --wind` 的会话铸造子进程需要 `pycryptodome`+`cryptography`，backend/.venv 只有后者 → 用
`config.optional_sources.wind.mint_python` 指定解释器（本机实测 `C:/Python314/python.exe`）。
凭据/会话一律留在本机 secrets（`ths-data/runtime/session.json`、`wind-data/runtime/session/`），
代码不写死、日志只记长度与前缀、不进 git。

## 7. tickflow 侧

`data/data_sources/local_tdx.yaml`：五数据集全配，`response_path: data`、`batch: 100`、`rpm: 200`、`auth.type: none`，
字段与本服务返回同名（identity 映射），日期字段加 `parse_date`/`parse_datetime` transform。
生效后调用 `POST http://127.0.0.1:3018/api/settings/data-sources/reload`（本机运行实例 `config_dir` 实测为 `D:\9router\data_sources`，两处都放）。

## 8. 已知限制

1. vipdoc `.lc1` 为空 → 1m 只能联网 `--minute-live`；`/minute` 在库内无 1m 时按 `period` 参数返回 5m 真数据并在 `error` 里标注降级，不冒充 1m。
1b. 5m 入库受 `minute.stock_only`(true) + `minute.start_date`(2026-08-01) 约束：全量 lc5 约 1.2 亿行、单文件 261 交易日，整库进 5m 没必要（tickflow 分钟用途集中在近期日内）。实测入库 5578 个文件 / 13,219,986 行 / 452s。要更长历史把这两个配置放开即可。
2. vipdoc `.day` 各文件更新进度不一（sz000001 到 11-03，多数到 11-06）→ 最近 1~2 个交易日依赖协议补。
3. `.day` 价格固定 ÷100；可转债/部分债券的 3 位小数品种会有 0.001 级误差。
4. ETF 报价价量在 pytdx 上有量纲异常（实测 510300 price 41.24 / amount 5.2e9 / vol 1.26e7 手 → 反推 4.13 元）→ realtime 仅对股票可靠，ETF/指数行保留原始值并可用 `asset_type` 过滤。
5. 北交所代码表协议侧 `get_security_list(2)` 不返回 → universe 只覆盖 vipdoc bj 目录里的 358 只。
6. 同花顺：realhead 无批量端点（实测逗号多码 404）→ 逐只请求，`ths.snapshot_limit`(200) 只 ≈55s，全市场 5000+ 只不做；
   概念接口只有概念树、无成分股清单（猜的 6 个路径全 404）。万得：`windsessionid` 已过期且 `cosmos_client.py`
   重铸返回 `Session Auth fail.`（sid 由 Sky 账号登录下发，非纯协议可自造，wmstock_api.md §9.8 终审）→
   `wind_*` 四表 0 行、状态 skipped；0102001 资金流是账号权益死锁（第 2 次终审坐实），**代码里不发**，只留表位。
   会话一旦可用：`python sync.py --wind` 即入库，无需改代码。
7. DuckDB 单文件写入与读取互斥（独占锁）→ 高频读时段跑 `--full` 会有 db busy 窗口，建议收盘后同步。
