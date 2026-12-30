# 龙行 2027 版（tickflow-stock-panel）交接单

> 维护铁律（用户 2026-11-15 定）：进行中/长跨天任务每完成一个阶段立即更新本文件——接力不靠回忆靠文档。
> 最后更新：2026-11-24（周一）

## 0. 11-24 数据修补收官（8800 系脏 K 根治）

| 事项 | 结果 | 证据/位置 |
|---|---|---|
| 源端清洗（方案 2） | local_datasource /daily 出口加 `_sanitize_ohlc` 包络修正（low 夹四价 min、high 夹四价 max，不造价格；fixed>0 写 error 注记） | `local_datasource/server.py`（未 commit） |
| 修补死锁解除 | 2016-02-02 因 11-15 修补被 complete，状态丢失不再进 `_known_issues` → 修补跳过、recompute 全量扫描撞其原始脏行 → job failed。手工 `daily_health.record_scan` 把 02-02 issue 记回状态文件后重跑修补 job 9314216885 succeeded（~6.5min） | `backend/app/services/integrity_check.py` run_repair、`daily_health.py` |
| 自检归零 | issues 64/repairable 62 → repairable **0**，仅剩 2026-11-20 交易日历 unconfirmed×2（非可修项）；主库抽验 02-02 880006 (O1,H135,L1,C134)、02-16、2025-11-13 均包络干净 | `D:/developer/apps/tickflow-data/user_data/integrity_report.json`、`kline_index_daily/date=2016-02-02/part.parquet` |

## 1. 当天（11-15）完成事项

| 事项 | 结果 | 证据/位置 |
|---|---|---|
| ETF 进自选股（场内基金支持） | **完成并实测（11-16）**：行情真值三路实测（主链 :3021 /daily 510300 真值非空 10 日、:3021 /realtime universe 仅股票 0 ETF 命中、兜底 :3022 fund_etf_quote 腾讯源真值 4.083/-0.75%）；自选存储加 `asset_type`（stock\|etf，旧文件自动迁移补 stock，API AddRequest/BatchAddRequest 直传）；`sync_and_persist_daily_batch` 按维表拆资产——ETF 日K落 `kline_etf_daily` 不再进股票 `kline_daily`（堵住评分/四池/市场环境污染路径，镜像分钟K既有拆分）；四池 `build_pool_rows` 显式跳过 etf（`_to_full_symbol` 顺修 5xxxxx→.SH）；实时兜底新服务 `etf_quote_hub`（quote_service 自定义源分支按 demand 补拉自选 ETF，失败折叠不阻塞）；AI 分析防御性拒绝 ETF（/api/stock-analysis/analyze 400「ETF 暂不支持 AI 分析」，前端自选行本无 AI 按钮且分析页搜索本就排除 ETF）；自选行/卡片加 ETF 徽标，添加入口传 asset_type；全链真值脚本 `tmp/quote_probe_510300.py`（ensure_history 补齐路径 241 行日K+enriched 2026-11-13 close=4.083 落 scratch 目录）；新增 `test_watchlist_etf.py` 8 用例全绿，抽跑既有 161 用例全绿（quote_demand 10 失败为 HEAD 既有）；tsc 0 错、前端相关 vitest 25/25 过；:3018 现役进程为旧代码，重启后生效；不 commit | `backend/app/services/etf_quote_hub.py`（新）、`backend/app/services/watchlist.py`、`backend/app/services/kline_sync.py`、`backend/app/services/quote_service.py`、`backend/app/services/pools_builder.py`、`backend/app/api/watchlist.py`、`backend/app/api/pools.py`、`backend/app/api/stock_analysis.py`、`backend/tests/test_watchlist_etf.py`、`tmp/quote_probe_510300.{py,json}` |
| 个股下钻页 hub 扩展 6 页签（11-16） | **完成并实测**：data-hub :3022 新增 `/api/hub/*` 12 条个股路由（30s 超时保护，curl 12/12 非空，selfcheck 新增 server_ext HTTP 真调项 PASS=29/WARN=2/FAIL=0）；平台 hub.py 12 条转发（30s 超时客户端 + `600036.SH→600036` 归一化，:3018 实测 13/13 非空）；前端经 `stock-preview.tabs` 插槽新增 `custom/hub-ext/` 6 页签（资金流双图/龙虎榜席位表/两融折线/大宗/解禁/研报，失败降级「取数失败: {error}」），tsc+pnpm build 全绿；`test_hub_proxy_ext.py` 6 用例全过。存量 pytest 48 失败与本次无关（HEAD 版复跑同样失败已证）；不 commit | `backend/app/api/hub.py`、`frontend/src/custom/hub-ext/`、`backend/tests/test_hub_proxy_ext.py`、data-hub `server.py`/`selfcheck.py` |
| 东财 clist 板块目录封禁应对 | slist 反扫替代方案（f19=2行业/3概念） | `scripts/rebuild_boards_via_slist.py` |
| 板块快照部分落盘 | 概念 14836 行/行业 2703 行（901 股，反扫 2200+/5892 进行中） | `D:/9router/ext_data/ext_gn_ths/`、`ext_hy_ths/` |
| 日线全量重灌 | 1840 万行，30m45s | job c03106c343 succeeded |
| 负价指数行污染清除 | 11-04~11-10 五分区删 88/39 段行（备份 `part.parquet.bak_idx_1115`） | 各分区目录 |
| enriched 重算 | 两轮跑完，11-13=8254 行、全库负价 0 | job 2db44ad5a0 / a96b0adcbd |
| 完整性账本清零 | clean / 0 issues（手术协议：先兑现事实→备份→清 entries） | `D:/9router/user_data/daily_integrity_state.json`（备份 .bak_idx_1115） |
| 小白式全功能实测 | 33/33 通过 0 失败 | `D:/tmp/novice_test_all.py`（可重跑） |
| 自选股灌入 | 100 只（从分钟线覆盖名单反查导入，此前一直空表） | POST /api/watchlist/batch |
| 财务 metrics+利润表 | 5554 只（本地 ：3021 financial_report 灌入） | GET /api/financials/status |
| 5 分钟线全市场 | 5224 只下载完成、入库 500 万行 | `D:/developer/apps/tdx_down/runtime_5min_all.log` |
| 反扫脚本落盘路径修正 | BASE 改指 `D:/9router/ext_data`（仓库 data/ext_data 只是工作目录） | 脚本 14 行 |
| NL 本地策略 | engine=local 出 50 行、as_of 11-13 | POST /api/strategy/nl |

## 2. 进行中（接力时先看这里）

| 任务 | 状态 | 接力动作 |
|---|---|---|
| slist 板块全量反扫 | **5892/5892 零失败完成**（130 分钟）；jsonl 已拷 `D:/9router/ext_data/`；gap-fill 二轮跑中（重试缺行票，84% 成功，失败票留缺口集待三轮） | gap-fill 日志 `data/ext_data/slist_gapfill.log`；跑完后聚合 part.parquet 全量落 `D:/9router/ext_data/` |
| 财务 balance_sheet/cash_flow | **今晚已灌**：EM 批量 4 期（2025Q4~2026Q3，含最新三季报）20931+20941 行、异常 0；脚本 `scripts/fetch_fin_detail_em.py` | 招行/中芯抽查实锤；后端重启后 GET /api/financials/status 应见新表 |
| 财务 shares 股本快照 | **完成**：5224 只×as_of 11-15，招行 252.2 亿股/比亚迪 91.2 亿股复核对、零负值 0；API 已见 5224 行 | `scripts/fetch_shares_tdx.py`（194s）；**财务三表今晚全部闭环** |
| 88 段二轮修复+平台存量迁移 | **完成并独立实锤**：1119/1119 票达标、平台 kline_daily 88=0 行、kline_index_daily 88=292 万行 2013~11-03、880008=1269.93 精确对锚、负价 0；tdx_down f97f298 + tickflow 9ec2bda7 + 迁移归档 handover/secidx_round2_1115/ | ~~二轮红队~~ 二轮红队 deleg_cdaa1f82 回执：主链路证实，抓 4 新缺陷 |
| 红队二轮 finding-1（高）：平台 88 段缺 11-04~13 | **已修**：scripts/backfill_secidx_gap.py 回补 8891 行→平台 88 段 2,931,198 行/1119 票/max 11-13/负价 0/逐行对拍差值 0；幂等验证 +0 行 | 备份 .bak_gapfill_1115 |
| 红队三轮回执（deleg_2edfd72d） | 数据面迁移本体全量反验成立（51.6 万行守恒/schema 一致/零重复）；抓 3 Major | 见下两行处置 |
| 三轮 Major-2：000/399/999 段 11-04~13 缺口 1280 行 | **已修**：backfill_secidx_gap.py 扩五段口径回补 1247 行（6 行=399 段负价脏行正确排除、27 行平台已有反连接跳过）；平台指数段 3,535,822 行/1698 票/max 11-13/对拍差值 0/负价残留 0 | 独立复核源库实锤 |
| 红队四轮回执（deleg_36ae3611） | 主链路成立无新回归；1 Major（库缺失路径空缓存中毒）+3 Minor | 见下行处置 |
| 板块 slist 反扫+gap-fill | **收尾完成**：三轮后覆盖 5224/5892 票（88.7%）；668 张失败票=东财 IP 间歇风控（非结构性——920992 手动实测可通、000004 当场 rc=102），留缺口集待下轮窗口 | 聚合脚本 aggregate_slist_parquet.py（796360d3）：gn **77,988 行**/hy **15,672 行** 落 part.parquet（备份 .bak_agg_1115），API 已读到新快照 |
| 概念主源切 THS（东财降兜底） | **完成 11-16 01:15**：THS 全量 361 概念 **67,254 行/5,574 票**（89 分钟零认证失败，1 概念末页空响应已补抓）；part.parquet=THS 聚合、东财 slist 聚合 77,988 行备份 `part.parquet.bak_slist_1115` 兜底（读侧改名回退实测 PASS）；读侧统一 `concepts_provider`（THS 优先→东财补缺票→空），pools 题材分实测 61.3→60.9 / 57.7→56.4 / 42.2→42.0，/rows total=67,254；ext_gn_ths 东财 clist 定时拉取已禁用防覆盖 THS 快照；缺 318 票=退市/停牌/无概念归属（instruments 含退市遗留，EM 也只到 5,223），主源覆盖 5,574<5,700 验收线如实 FAIL 口径待拍板 | 接力：①每日刷新进软件内同步链（勿建 OS 计划任务）②两周后移除 slist 反扫+concepts_provider 兜底分支③勿重跑 aggregate_slist_parquet.py（会把 gn part.parquet 覆盖回东财） |
| 四轮复审 Major+Minor-3 | **已修（老H直改）**：index_bars 库缺失/闩锁期空结果一律不入缓存（探针：毒缓存根除+真库自愈 1269.93@11-03 对锚）；sync.py 注入失败 warning 留痕；verify_sector_index 改后 PASS | tdx_down d3ebd8a + tickflow 212d4ac4；Minor-2/4（重复注册接口脆弱性/sector_symbols 直连）当前调用方不触发，留 HANDOVER 记录 |
| 管道交易日闸门 | 已修：周末 run_now 直接跳过返回 trading_day_gate，`?force=true` 旁路（cd60f8a6） | 周一 9:35 cron 首跑验证 |
| 四池上平台（池页+自算评分+下钻个股） | **完成**：GET /api/pools 返回 5 池+生成时间 2026-11-13 16:30:40；GET /api/pools/一池题材/rows 20 行，000595 latest_close=5.53 与 /api/kline/daily 对拍差值 0；评分 12~61.3 非单值（0-100）；缺入池记录 20/20 显示 "-"（禁造数）；顶栏新增「四池」页（tabs+评分条+概念 chips+行点击个股弹窗）；pnpm build 过、pools_builder 单测 9/9 过、nav 相关前端测试 38/38 过、ruff 新文件 0 告警；后端已按原命令行重启（无 --reload） | `backend/app/services/pools_builder.py`、`backend/app/api/pools.py`、`backend/tests/test_pools_builder.py`、`frontend/src/pages/Pools.tsx`；财务 income 仅 2025Q3~2026Q2 四期→净利同比/PE_TTM 无数据跳过子项（质地分=负债率池内归一），TTM/同比公式已实现，数据补齐自动生效 |

## 2.1 红队推翻验证结论（2026-11-15 三路并行，deleg_5be6701e）

| 路 | 判定 | 处置 |
|---|---|---|
| 甲·数据层 | ①②③④ OK（六分区零负价零残留、备份行数逐一对上、分钟线抽样有行） | — |
| 甲⑤ 880008.SH | **旧结论被推翻**：平台指数表从未收录任何 88% 段（instruments 也无 88 定义）——我此前「指数表有正解」说法错误已收回；源库 880008.SH 11-02/03 正常(~1270点)、11-05 起负价(-173701) = 解码 bug 实锤；删行只动了股票表，断供非本次修复造成 | 不返工；88 段=通达信板块指数，平台不依赖；源库 63 行负价待周一 Codex 修解码+清源库 |
| 乙·API层 | ②③④ OK（自选 100 行 close 与 enriched 逐一相等、NL 50 行、闸门 clean）；①归属对拍 4/4 全对（f19=2/3 分表精确、无地域混入），002594.SZ 缺 = 反扫未到，属部分快照设计内 | 反扫收尾后 gap-fill 自动补齐 |
| 丙·代码审查 | ①删除无消费方依赖 OK（grep 全部 kline_daily 读路径无 88/39 取数）；③账本清零可自愈 OK（entries 非重算触发器，管道 scan 自建；仅 revisions 未 bump 影响缓存新鲜度，轻微）；②**脚本两 bug 实锤**：f19 缺失静默丢板块计 ok、封禁 data:null 被当空响应计 ok | **已修**：fetch_boards 对 data:null/空响应重试+返回 note；0 行落盘计 fail 打 WARN；f19 缺失打 WARN。旧进程内存里还是旧代码，收尾后 gap-fill 轮自动用新逻辑补扫丢票 |

## 3. 待办（按优先级）

1. **周一（11-17）开盘日常管道**：daily 增量 sync → rebuild_enriched → integrity scan；周末 repair 缺交易日闸门会白跑（已知缺陷），周一自然自愈后确认账本 clean。
2. **周一 Wind/数据源 6 项对拍**（见 data-hub/HANDOVER.md §2.4）：cron 09:35。
3. ✅【已完成 11-15】源库+平台 88 段四轮修复全闭环（根因/迁移/回补/红队四轮复审，见 §2）：根因=指数K线响应每bar多4字节涨跌家数，股票解析器错位产生负价，GetIndexBarsCmd 正确解析。已清 506 脏行（63 负价+443 假正值）、补 8811 行/1109 票到 11-13、负价=0（实锤复核过）；平台侧 local_import 88 段已分流到 kline_index_daily（下周一同步生效）；腾讯无 88 段数据（实测），对拍走 TDX 双服务器。独立红队 deleg_be033d9e 审查中。
4. ✅【已完成 11-15】上游 v0.3.37 两提交已摘入且 :3018 已重启生效（61f6b68e+5adb26b5）。更新策略已定：禁止直接 pull（本地 168 文件分叉+6 脏文件），每出一个上游提交走「试挑验证→cherry-pick→测试」逐项借鉴。
5. 板块页「获取数据」按钮：走东财 clist（被封），等解封自动恢复；页面展示读本地快照不受影响。
6. **四池灌进平台**（用户 11-15 拍板：等今晚队列清完再排期）：四池现状=trading_context/pool_codes.json（一池题材20/二池质优价低20/三池定增预期差10/融合池15，cron 15:55→16:05→16:30）+TDX 自定义板块；D:/9router/pools/ 为空壳。待设计：池表落平台+看板入口+四池 cron 产物接线。
7. 行业板块切本地 `tdxhy.cfg`（用户已认可方向）：全市场 5667 只 TDX 行业+申万双分类，差码表→名称映射。概念板块长期主源换 THS（用户拍板 B 选项与否待确认）。
8. ✅【已完成 11-15】DATA_DIR 已迁 D:/tickflow-data（二次迁 D:/developer/apps/tickflow-data 已完成：同卷 mv + .env/8 脚本改写，3018/3021/3022 已恢复 200）（migrate_data_dir_1115.py 39 目录，行数抽查 4/4 OK，脚本路径同步 d832de2d）；9router 回归纯网关（auth/db/logs 留守）。

## 4. 关键路径速查

| 内容 | 路径 |
|---|---|
| 数据根（DATA_DIR） | `D:/tickflow-data/`（2026-11-15 起，旧 D:/9router 仅 9router 网关） |
| 完整性账本 | `D:/9router/user_data/daily_integrity_state.json` |
| 板块快照（平台真读路径） | `D:/9router/ext_data/{ext_gn_ths,ext_hy_ths}/part.parquet` |
| 反扫脚本/日志 | `scripts/rebuild_boards_via_slist.py`；`data/ext_data/slist_rebuild.log` |
| :3021 源库 | `local_datasource/data/local.duckdb`（只读红线，绝不写源库） |
| 财务源表 | :3021 `financial_report`（合并指标表，无分表） |
| 测试脚本 | `D:/tmp/novice_test_all.py`（33 项小白实测，可复跑） |
| data-hub 交接 | `D:/developer/apps/data-hub/HANDOVER.md` |

## 5. 铁律备忘（不可违反）

- 完全脱离客户端：下载/数据链禁 TdxW/会话注入，走 tdx_down 协议直连。
- 定时任务全进软件内设置+监视，禁 OS 计划任务（四池链 OS cron 保留）。
- 本地同步：只读打开 ：3021，绝不写源库。
- parquet 分区修改前必留备份；验收必须数行数（目录存在≠数据在）。
- 每次修改后必须独立红队推翻验证（用户铁律，不可跳）。
- THS 会话认证失败一次即停手上报，不自动重试。
- 三轮修复（11-15）：kline_daily 存量指数行（000.SH/999.SH/399.SZ）一次性迁出至 kline_index_daily（迁入 475,434 行、平台已有 40,460 行反连接跳过、close 差异>0.5% 为 0；备份 .bak_399mig_1115，manifest 见 scripts/migrate_399_manifest.csv）——此后指数段只进 kline_index_daily，kline_daily 不再有指数身份；裸 8 开头代码归段：88→.SH（指数段）、其余→.BJ（_normalize_code，防 88 段静默 0 行）；tdx_down 源库不可达闩锁加 300s TTL 自动复位，缺库 WARN+None 不静默建空 duckdb。
- 四轮修复（11-15）：sync_sector_index 把 run() 的 local.duckdb 写连接注入 tdx_down.index_bars（register_external_conn，命中同路径复用、绝不代 close——防同库 read_only 被「different configuration」拒开 → 8 连败闩锁 → 整轮仅信封校验）；闩锁期空历史不入 _VIPDOC_CACHE + TTL 复位整缓存清空（防终身命中闩锁期空缓存）；migrate_399_legacy index 侧既有分区覆写前加 .bak_399mig_idx_1115 字节备份（已存在保留原件）、两步替换间崩溃恢复顺序=先复跑脚本（幂等靠反连接）；_normalize_code 裸 920xxx→.BJ（北交所新代码段，其余 9 开头维持 .SH，只影响裸码入口）。
- 五轮修复（11-16）：ETF amount 链路语义修复——上游 data-hub fund_etf_quote 改真成交额元口径（腾讯 field7 实为外盘手数，field35 第三段才是成交额，证据 data-hub tmp/probe_etf_amount_20261116.json），etf_quote_hub._map_quote 去掉 ×1e4 盲放大改透传（510300 直调实测 3,489,035,672 vs :3021 duckdb 真值 3,489,035,776，差 0.000003% <0.5%，证据 tickflow tmp/verify_etf_amount_20261116.json），test_watchlist_etf 固化断言改真值口径；新建 backend/tests/conftest.py 顶层重定向 settings.data_dir 到 pytest 独立 tmp 目录（特意不用 DATA_DIR 环境变量——会压掉 test_auth_env_bootstrap 自建 .env 的 DATA_DIR 造成新失败），test_quote_demand 10 失败归零仅余既有 1 teardown error，全量 55F→36F 零新增失败（唯一 final-only 为 spawn 子进程 0xC0000005 原生段错误抖动，单独复跑×2 通过）；:3022 现役未重启，HTTP 链路生效需重启。
- 2026-11-16 龙虎榜独立页（未提交）：`custom/hub-ext` 注册 `/market-lhb` 侧边入口，列表/日期切换/行点击个股预览完成，`:3018 /api/hub/lhb` 显式日期经本地交易日历回退；vitest 3 例、pytest 4 例、构建/Ruff 通过。


## 2026-11-22 运维记录
- **死因实锤**：云主机 11-19 16:58 计划内关机重启（qemu-ga, 事件ID 1074），四服务（:3011/:3018/:3021/:3022）全灭且无自拉机制——坐实回顾待办 #1 中 :3018 探活 10054/502 异常的根因（服务根本没跑，不是逻辑错）。
- **已恢复**：四口全部 LISTEN，/api/pools 200、前端 200、data-hub /api/hub/eps 200。
- ✅ 后端 :3018 由 Start-Process 独立实例承载（PID 30616 起 01:57:58，脱离会话存活）。曾出现两条报错均来自排查时的**重复实例**（sqlite lease 撞锁 + 10048 端口冲突），该实例已自退，正式实例 paper-execution /bindings /state 200 正常——重复启动后端会撞 sqlite 独占锁+端口，排查时勿并行拉第二个。
- **顺手修掉 tdx_down PB 缓存 bug**（commit 1963645）：gpcw 新包落地不触发 eps_index 重建，000711 PB 曾停 H1 口径 15.6；修后 12.53/PE_TTM -3088 对齐东财 -3064 口径。
- 未完：daily_integrity_state.json 仍停 11-15（与本次重启无关，管道自身问题，下轮查）。
