# DECISIONS — v0.3.36 升级 + local commits 移植适配记录

分支 `upgrade-v0336` = 上游 v0.3.36 基线 + `local/master` 6 个 commit 移植。
本文档记录所有适配决策, 供老 H 复核; 未列入的事项均按 cherry-pick 原样落地。

## 1. Cherry-pick 总览

| 顺序 | Commit | 内容 | 结果 |
|---|---|---|---|
| 1 | 5544442 | requirements 文档 | 冲突: REQUIREMENTS.md 在旧历史 7e2690f6 创建, 本基线无此文件 (modify/delete)。取 commit 侧完整文件 |
| 2 | f49a3dad | task 文档 | 干净落地 |
| 3 | 28a6dbc | local_datasource/ 全目录 + data/data_sources/local_tdx.yaml | 干净落地 (全新文件) |
| 4 | 3c91ff87 | task 文档 | 干净落地 |
| 5 | 4164149 | 同花顺+万得无客户端源 (local_datasource 内) | 干净落地 |
| 6 | 1b6a315f | backend 接入 local provider + :3021 补端点 | 冲突, 见 §2/§3 |

## 2. 架构适配 (核心): local 源按 v0.3.36 插件规范重写

**决策: 上游能力路由矩阵优先, 不移植旧 API。**

1b6a315f 的注册方式是旧 API: `registry._PROVIDERS` 加 `LocalProvider` +
自写 `FallbackProvider` 兜底链 (失败返 None 落回下一源)。上游 v0.3.36 已把
数据源注册重写为「能力路由矩阵」(capabilities.build_capability_matrix,
插件经 `app/data_providers/custom/loader.py` 注册, 按数据集独立路由,
fail-closed)。两者不兼容, 按任务要求以新架构重接:

- `backend/app/data_providers/registry.py` 保留上游原样; 旧 `FallbackProvider`
  / `get_provider_with_fallback` **不移植**。
- `backend/app/data_providers/local_provider.py` + 旧测试 **删除**
  (在 cherry-pick 冲突解决中), 由 `backend/app/plugins/local/` 插件替代:
  - `plugin.yaml`: name=`local`, datasets=[daily, adj_factor, minute, realtime, financial]
    (与任务要求一致; instruments 无 :3021 端点, 不声明, 维表仍走 TickFlow);
  - `provider.py`: `LocalDatasourceProvider`, HTTP 调本机 :3021, 方法签名对齐
    `GenericHTTPProvider` / fuyao 参考实现; 注册进路由矩阵后 services 层零改动。

### 契约级差异 (旧 LocalProvider → 新插件)

| 项 | 旧实现 (1b6a315f) | 新插件适配 | 理由 |
|---|---|---|---|
| 失败语义 | 任何失败返 None, 兜底链吞掉 | 请求失败抛 `ProviderRequestError` (fail-closed, 上层记录; realtime 例外软失败返 `[]`); `:3021` 返回空数组且 error 以 `no data:` 开头 = 合法空结果返空帧 | 上游插件契约: 不静默跨源、不把库打不开伪装成"无数据" |
| get_realtime | 返回 DataFrame | 返回 `list[dict]` canonical record, 补 `timestamp` (snap_time 北京墙钟 → epoch ms) 与 `session=None` | quote_service `_process_full_market_records` 消费 record 形状, final 定版依赖 timestamp |
| get_financials | capability 声明 financial=True 但**未实现** | 新增实现: POST /financial, `report_date`(报告期) → canonical `period_end` (财务多源合并键), shares 表走 share_capital | 路由矩阵下声明了 financial 就必须可执行; :3021 /financial 端点本就存在 |
| 注册 | registry dict + availability 无 | `check: availability` 探活 :3021 /healthz, 服务未起不注册不展示 (设置页灰显) | fail-closed; 服务未起时偏好自动回退 tickflow |
| 超时 | 3s | 10s | /realtime 可能触发 :3021 进程内 TDX 协议刷新, 3s 偏紧 (其余端点远小于 3s) |

数据口径 (volume 手 / change_pct 小数制 / 分钟 datetime 北京墙钟) :3021 侧
本就符合契约, 插件透传不转换 (与 local_datasource/DESIGN.md 一致)。

## 3. config.py 冲突解决

1b6a315f 基于 v0.2.1 旧 config.py, 直接 pick 全量冲突。取 v0.3.36 版本为底,
仅移植一项: `settings.local_datasource_url` (默认 `http://127.0.0.1:3021`,
环境变量 `LOCAL_DATASOURCE_URL` 可覆盖), 插件经它取服务地址。

## 4. 万得 (wind) 内容处置

4164149 中 wind 同步代码 (local_datasource/sync.py / sources.py / DESIGN.md)
**原样照搬, 零改动, 不新增任何万得功能** (项目已终止)。wind 数据落在 DuckDB
sync_log/payload, 未暴露到 backend 路由。

## 5. local_tdx.yaml (自定义 YAML 源) 与 local 插件并存

28a6dbc 带来的 `data/data_sources/local_tdx.yaml` 被 v0.3.36 loader 识别为
用户自定义源 `local_tdx`, 与插件 `local` 并存 (能力矩阵候选里两者都出现,
YAML 源指向同一 :3021 服务)。按「照搬不推翻」原则**未删除**。
待裁决: 插件版覆盖 YAML 版能力后, `local_tdx` 是否还有存在必要
(建议后续由老 H 决定去留; 两者共存不影响正确性)。

## 6. 部署形态待裁决

插件默认 URL 指向 127.0.0.1:3021。当前机器上 :3021 由旧安装的
local_datasource 服务占用 (只读服务, 同一份代码)。两个后端 (:3018 旧 /
:3019 新) 共读一个 :3021 是可行的读端; 但若旧安装下线, 需由本仓库自行拉起
`local_datasource/server.py`。是否在新安装独立跑 :3021、还是共用旧服务,
属部署决策, 留老 H 裁决。

## 7. 事故记录 (已止损, 需复核): 首次冒烟误写旧版数据目录

**原因**: 机器存在用户级环境变量 `DATA_DIR=D:\9router` (旧安装生产数据目录),
pydantic-settings 读取该变量, 覆盖了「非 frozen 用项目根 data/」的默认值。
前两次 :3019 冒烟 (15:08/15:10) 把后端 data_dir 指到了 D:\9router。

**影响范围** (15:08-15:10 写入, 全部为"出厂种子/配置"类, 未触碰行情数据):
- `strategies/custom/`: 25 个出厂策略 .py + `.seeded_v1` 标记 (backend "legacy
  migrate: seeded 25 builtin strategies" 触发);
- `user_data/custom_signals/`: 20 个出厂信号 json + `.seeded_v1` 标记;
- `ext_data/ext_gn_ths/config.json`、`ext_hy_ths/config.json` (出厂配方更新为
  v0.3.36 版本) + `.builtin_presets_seeded` 标记;
- `capabilities.json` (能力探测快照重写);
- `user_data/extensions/paper_execution/runner.sqlite` (新建, 0 字节 + journal);
- `logs/backend.log` 追加。
kline/adj_factor/instruments/financials 等行情数据目录未改动 (mtime 仍为
2026-11-08/09)。

**止损与防复发**:
- 两次冒烟进程均已自行崩溃退出 (第二次在预热期触发 polars 异常大分配),
  未有进程残留; 精确确认 PID 后才停止, 旧面板进程 (:3018) 全程未动;
- 仓库根新增 `.env` (gitignore, 不入库): `DATA_DIR=D:/developer/apps/tickstock-v0336/data`
  钉死数据目录, 后续所有启动 (含 dev.ps1) 不再读全局变量;
- 修正后重跑冒烟: 启动无 ERROR、:3019 /docs 200, 期间 D:\9router 零写入。

**遗留风险与建议** (老 H 复核): 旧面板基于 v0.2.1, 若其策略页/信号页读到上述
出厂种子文件 (与本就存在的出厂内容同名), 重启后将以 v0.3.36 的出厂版本展示;
旧面板自身数据 (自建策略/信号) 若与出厂种子同名, 存在被覆盖的残余可能,
建议比对 D:\9router\strategies\custom 与 user_data\custom_signals 里
15:08 时间戳文件与旧面板界面显示是否一致。旧面板在事故期间持续运行且其主库
data.sqlite 写入正常, 未观察到异常。

## 8. 验证记录

- 插件契约测试 `backend/tests/test_local_plugin.py` 10 项通过 (mock httpx);
- 定向回归: capability matrix / custom loader / financial provider /
  kline daily 路由 / preferences / quote chain / minute stream / config env /
  pct units / index sync 等 131 项通过;
- 前端 `npm install && npm run build` 通过 (chunk 大小 warning 为上游常态);
- :3019 冒烟: 启动无 ERROR、`/docs` 200; 能力矩阵 `local` 出现在
  daily/adj_factor/realtime/minute/financial 五个数据集候选;
  设置页试拉端到端 (daily 17 行 / realtime 5 行 / financial 1 行 period_end 映射正确)。

## 9. depth5 + full_minute 本地能力补齐 (local_datasource, 2026-11-14)

**决策: depth5 走 7709 裸协议 `get_security_quotes`, 不走 THS。**
任务候选的「同花顺五档链路」经查参考实现 `hermes/data_client.py::get_depth`
自身注记即为 pytdx/tdx_down 直连 («THS realhead 也有盘口字段但字段码未对拍,
暂用 tdx 单源»), 按契约文档「先探通再写死, 禁止裸猜端点」取已实测路径;
未使用 THS 会话, 认证红线 (会话过期即报错) 不触发。

**实测标定 (2026-11-13/14 探针)**:
- 7709 五档: bid1-5/ask1-5 价量俱全, 休市日回最后一笔快照 (周六回周五收盘,
  与 realtime 行为一致); 北交走 market 2 但部分服务器/代码不回。
- **混市批毒化**: market 2 代码混入沪深批 → 整批返回空 (一个坏码毒化全批)。
  depth5 沪深/北交分组分批 + BJ 空批退单票隔离; `tdx_quotes_batched` 同步
  分组 —— 顺带修复存量 bug: realtime 每轮 ~400 只沪深标的因混批毒化永远
  刷不上 (000001.SZ 停在 11-08, 被本次 THS 交叉校验 FAIL 暴露后定位)。
- 分钟协议: 1min 单只单日一页 (240 根, 53.5ms/只), vol 单位=股 → ÷100 手
  (DESIGN 0 既有标定); vipdoc lc5 仅 52/9224 文件新鲜 → 历史日 lc5 覆盖该日
  才用 (period='5m'), 否则协议 1min 兜底。

**落盘**: 新表 `kline_minute_full` (dscore DDL), PK(symbol, period, bar_time)
+ trade_date; 历史日已落盘不重算 (按日增量), 工作日当天全天重拉幂等 upsert;
单请求预算 `fetch_budget_sec=90`, 超额缺口留待下一轮 (分批不阻塞)。
与 `kline_minute` 隔离, 五端点契约零影响。

**字段**: depth5 契约必填 `symbol/asks/bids` (provider.py
`_normalize_depth_levels` 消费嵌套数组 `[[价,量(手)]×≤5]`); 任务描述的平铺列
`bid_price1..5/bid_vol1..5/ask_price1..5/ask_vol1..5` + `datetime/servertime`
作为附加列输出, 不发明必填名。full_minute 行同 /minute (+period 溯源列)。
YAML: loader 仅对 `minute` 解析 asset_type_param/freq_param → full_minute
数据集不写这两个键 (端点默认 1m)。

**运行环境**: `backend/.venv` 补装 pytdx 1.72 (requirements.txt 本就声明);
:3021 重启后 /realtime live fallback 恢复 (此前因 venv 缺 pytdx 一直
«live refresh failed, serving stale snapshot»)。

**YAML 双副本**: 仓库 `data/data_sources/local_tdx.yaml` 与运行副本
(`.env` 钉死 `DATA_DIR=D:/9router` → `D:\9router\data_sources\local_tdx.yaml`)
同步声明 depth5/full_minute, 后端 reload 后矩阵生效。

**验证**: selfcheck 64/64 全绿 (新增 5b depth5 / 5c full_minute 两组断言,
休市日允许空数据但端点必须 200); 能力矩阵 depth5/full_minute
candidates=local_tdx, 路由 local_tdx 后 usable=True (7/7 能力全 usable);
修复轮分块实测: 300 只 × 单日 20.3s / 38640 行 (120s 内), 重放 8.6s 纯 DB 读回。

## 10. 第三方数据依赖根除 + 概念/行业换东财匿名源 + 砍除无本地源功能

**决策: 全项目移除 fuyao 付费第三方数据接口, 只保留本地数据栈
(local_tdx 7/7 能力 + local_datasource :3021)。**

1) 根除: 删 `backend/app/plugins/fuyao/` (client/provider/plugin.yaml) 与
   4 个专属测试; 全项目 (backend/frontend/docs/packaging) 注释/文案/测试
   夹具中的引用清零, secrets.json 残留条目运行时无引用自然忽略。
2) 概念/行业预设 (ext_gn_ths/ext_hy_ths) 换东方财富 push2 匿名板块协议,
   零凭据零 Key: 目录 `fs=m:90+t:3|t:2` + 成分股 `fs=b:{BK代码}`
   (`fields=f12,f14`, 必带 `Referer: quote.eastmoney.com` + 浏览器 UA);
   服务端单页钳 100 条 → 目录与成分股按 pn 翻页拉全 (total_path 判停);
   **限流铁律: 全链路串行 (concurrency=1) + 每请求 ≥1.2s, 东财按 IP 风控**。
   引擎增强向后兼容: PullConfig 新增 `min_interval_s` (串行限流, >0 强制
   单并发) 与 `total_path`; fanout 新增第二级翻页键 — 旧自定义配置缺省行为
   不变。旧付费代理配方 (aicubes host 指纹) 启动时整体自动迁移到东财配方,
   用户已存配置无需任何操作, 重新拉取即可。
3) 交易日历换本地: trading_day 探测链第一环与 data_integrity 缺口检测改用
   新服务 `trading_calendar.duckdb_trading_days()` — 只读直连
   `local_datasource/data/local.duckdb` 的 kline_daily 实际日期集合
   (TTL 30min 缓存, 失败沿用上次结果); 日历落后于目标日时回退周几近似。
4) 无本地等价物 → 砍功能: 盘前风向标 auction_benchmark (竞价撮合数据无
   本地源) 与龙虎榜 dragon_tiger (无本地榜源, 后续如需再接东财 lhb) 整体
   删除 — service/api 路由/前端卡片/竞价 tab/AI 复盘上下文注入点全清,
   不留死代码。行业预设值列沿用历史列名「所属同花顺行业」(下游偏好/告警/
   监控已按该列名引用, 换源不改列名; 内容现为东财行业板块)。
5) 验证: tsc + vitest 809 全绿; 任务范围后端测试全绿; uvicorn 启动无 import
   错误, capability-matrix 200 且 7/7 local_tdx usable 不变。全量 pytest 在
   本机存在与本次改动无关的既有失败 (改动前基线 93f35cff 复现同集合, 见
   runtime_test_report.md)。
