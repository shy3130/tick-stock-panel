# QuantDinger 移植评估报告

> 评估对象：`https://github.com/OpenByteInc/QuantDinger`
> 本地源码：`D:/developer/apps/QuantDinger_src`
> 研读版本：`main` @ `3a8289f6`（2026-12-21，`git describe` 为 `v7.1.7`），对照 tag `v7.0.5` @ `f9d7eba2`
> 许可证：Apache License 2.0（`D:/developer/apps/QuantDinger_src/LICENSE:1-3`），仓库根目录无 `NOTICE`，`LICENSES/` 下仅 `Apache-2.0.txt`
> 本平台基线：`D:/developer/apps/tickflow-stock-panel`，分支 `upgrade-v0336`，工作区 `3299f256`（2026-11-29）
> 产出日期：2026-12-25

## 0. 阅读说明与证据边界

1. **全部结论来自源码静态阅读**，不是 README 转述。文中每个论断都给出 `文件:行号`；行号以 `main@3a8289f6` 为准。
2. **没有运行 QuantDinger 的测试**。原因：本机为 Python 3.14.9，`python -c "import pandas"` 失败（未安装 pandas），仓库要求 `pandas>=3.0.6`（`backend_api_python/requirements.txt:12`）且没有预置 `.venv`。因此本报告不声称"已通过其测试"，只做"现有测试用例定位"。
3. **版本差异已标注**。QuantDinger 的 `VERSION` 文件写的是 `5.6.1`，但 git tag 已到 `v7.1.7`；`v7.0.5` 与 `main` 之间在本报告涉及的目录里有 14 个文件、+444/−100 行差异。差异表见 §13.2。
4. **`quant-signal-audit` 是外部技能，不在本仓库内**：位于 `D:\hermes\.hermes\skills\finance\quant-signal-audit\`（`SKILL.md`、`scripts/audit_report.py`）。其"数据对齐自检"= 三级（day/30min/5min）末日 `[:10]` 对齐 + 收盘价误差 `<0.011`（`SKILL.md:30-50`）；"5 类红旗"= `DATA_MISMATCH / BI_STALE / NOISE / DIVERGE / ALGO_INCONSISTENT`（`SKILL.md:62-68`；`scripts/audit_report.py:6-11`）。本仓库内部另有 `IntegrityIssue.kind` 的 5 类**数据完整性**枚举（`snapshot / missing / corrupt / invalid / unconfirmed`，`backend/app/services/data_integrity.py:63-72`），两者不是同一套，设计文档分别对接（`docs/signal_freeze_design.md` §8）。
5. 本报告只新增文档，未修改任何代码。

---

## 1. 执行摘要

### 1.1 三档结论总表

| 编号 | 模块 | 关键源码 | 结论 | 估算（人日） |
|---|---|---|---|---|
| W1 | 策略源码哈希 + 历史源码冻结 | `strategy_v2/contract.py:77-84`、`strategy_v2/storage.py:60-64` | **建议借鉴设计自研** | 8（推荐落地子集 3） |
| W2 | 行情数据内容寻址快照 | `strategy_v2/snapshot.py:17-79` | **建议移植**（pandas→Polars、JSON→Parquet 重写） | 7 |
| W3a | 执行规则快照（instrument rules） | `services/instrument_rules.py:134-233` | **建议借鉴设计自研** | 8.5 |
| W3b | 执行假设与成交对账 | `strategy_v2/service.py:988-1030`、`runtime.py:2651-2748` | **建议借鉴设计自研** | 5 |
| W4 | 确定性回测与历史实验复现路径 | `strategy_v2/data.py:52-72,289-316`、`routes/backtest_center.py:146-166,662-682` | **建议借鉴设计自研** | 8 |
| W5 | 幂等下单 + 安全重试 | `strategy_runtime/order_intents.py:33-56`、`strategy_v2/live_execution.py:203-280` | **不建议移植** | 38 |
| W5b | API 请求幂等装饰器 | `utils/manual_order_idempotency.py:17-58` | **建议借鉴设计自研** | 1.5 |
| W6 | 租约 / fencing / worker 所有权 | `services/strategy_command_repository.py:438-530` | **不建议移植** | 16 |
| W7a | A 股费用函数（日期版印花税/过户费） | `strategy_v2/equity.py:119-135` | **建议移植** | 5 |
| W7b | T+1 / 涨跌停 / 板块手数约束 | `strategy_v2/equity.py:36-62`、`runtime.py:1102-1112,1431-1454` | **建议借鉴设计自研** | 12 |

**一句话结论**：QuantDinger 值得搬的只有两个"小而硬"的部件——**内容寻址的行情快照**（W2）和**日期版本化的 A 股费用函数**（W7a）。它自称的"实验冻结"只冻结了**输入侧**（代码哈希 + 参数/清单 + 可选数据快照），**没有输出哈希、没有一键重放、结果还被抽样截断**（`storage.py:394-425`），因此本平台真正该自研的是"**输出侧信号哈希 + 一键复现**"；执行层的幂等/租约依赖 PostgreSQL 与真实券商，而本平台没有实盘执行能力，不建议移植。

### 1.2 本平台相关基线（评估参照物）

| 能力 | 本平台现状 | 证据 |
|---|---|---|
| 回测输入/配置/运行时指纹 | 已实现 `reproducibility_sha256 = sha256(data + strategy + config + runtime)` | `backend/app/backtest/evidence.py:547-549` |
| 未来数据检查 | 已实现矩阵/帧/分钟三路抽样重算与交易时序审计 | `backend/app/backtest/evidence.py:155-289,356-383` |
| 策略与定义目录内容指纹 | 已实现（策略文件 + `custom_factors/custom_signals/position_policies` 全目录 sha256） | `backend/app/backtest/evidence.py:385-395` |
| 引擎代码/依赖版本 | 已实现（应用版本 + Python/Polars/NumPy + 9 个核心文件 sha256） | `backend/app/backtest/evidence.py:405-422` |
| 输入身份（筛选） | 已实现 `hard_identity`（定义目录 mtime、override digest、日K修订、引擎 revision） | `backend/app/services/screener_work.py:21-33` |
| 数据代次（按日期前缀） | 已实现 `EnrichedGenerationSnapshot.through(as_of)` | `backend/app/enriched_generation.py:44-70` |
| 信号输出指纹 | **没有**；`outputs` 只有整块面板指纹，不是规范化的信号行哈希 | `backend/app/backtest/evidence.py:469-470` |
| 外部信号审计（quant-signal-audit） | 三级数据对齐 + 5 类算法红旗（`DATA_MISMATCH/BI_STALE/NOISE/DIVERGE/ALGO_INCONSISTENT`） | `D:/hermes/.hermes/skills/finance/quant-signal-audit/SKILL.md:30-68`；`scripts/audit_report.py:6-11,45-91` |
| 平台内部数据完整性 | `IntegrityIssue.kind` 5 类（`snapshot/missing/corrupt/invalid/unconfirmed`）+ `recompute` | `backend/app/services/data_integrity.py:63-72`；`backend/app/services/integrity_check.py:18-23,90` |
| 模拟盘 A 股规则 | 已有 T+1、最低佣金 5 元、100 股整手、涨跌停拒单 | `backend/app/strategy/paper.py:20-24,52-62,298-303,600-603` |
| 实盘执行层 | **没有**；只有模拟盘 `app/custom/paper_execution/` | `backend/app/custom/paper_execution/snapshot.py:119-304` |
| 一键复现历史实验 | **没有**；`evidence` 明确声明"指纹不能恢复旧数据" | `docs/backtest-evidence.md` 版本追溯节末段 |

---

## 2. 模块 W1：策略源码哈希与历史源码冻结

### 2.1 定位

| 项 | 内容 |
|---|---|
| 源码 | `backend_api_python/app/services/strategy_v2/contract.py:77-84`（哈希函数）；`backend_api_python/app/services/strategy_v2/storage.py:60-64,104-106`（落库）；`backend_api_python/app/services/strategy_v2/models.py:84-100,127-140`（manifest）；`backend_api_python/app/services/backtest_review.py:344-362`（历史源码回读）；`backend_api_python/app/services/backtest_research.py:17-29`（`frozen_code`） |
| 核心符号 | `strategy_source_code_hash()`、`StrategyManifest.code_hash`、`Storage.persist_run()`、`BacktestReview.source()`、`frozen_code()` |
| 数据库 | `qd_backtest_runs.code_hash / params_json / manifest_json / engine_version`（`backend_api_python/migrations/init.sql:1821-1856`，其中 `code_hash` 在 1840 行） |
| 测试 | `backend_api_python/tests/test_backtest_review.py:131`（只接受 hash 一致的历史版本）、`backend_api_python/tests/test_backtest_research.py:174`（hash 一致且按属主隔离） |

### 2.2 机制拆解

1. 哈希算法：`sha256(str(code).strip().encode("utf-8"))`（`contract.py:83-84`）。只做**首尾空白裁剪**，不做换行符归一（CRLF/LF）、不做 Unicode NFC 归一、不做格式化。
2. 落库时同时写两份：`result.aiSourceContext`（源码上下文，`storage.py:62-63`）与 `result.sourceSnapshot = {code, codeHash}`（`storage.py:64`）；`qd_backtest_runs.code_hash` 单独存一列（`storage.py:105`）。
3. 历史回读：优先用结果内嵌的 `aiSourceContext`，且必须 `context.hash == run.code_hash`；否则回退到 `qd_script_source_versions` 最近 100 个版本里按 hash 精确匹配，匹配不到返回空（`backtest_review.py:344-362`；`backtest_research.py:17-29`）。

### 2.3 哈希覆盖范围（关键结论）

| 维度 | 是否覆盖 | 证据 |
|---|---|---|
| 策略代码 | **是**（仅源码文本，strip 后） | `contract.py:77-84` |
| 配置参数 | **否**（`params_json` 单列存储，不参与 `code_hash`） | `storage.py:102,105` |
| manifest（订阅/频率/宇宙/杠杆声明） | **否**（`manifest_json` 单列存储） | `storage.py:103`，`models.py:127-140` |
| 输入数据 | **否**（`code_hash` 与数据无关；数据指纹在 `dataProvenance` 里） | `service.py:954-970` |
| 输出信号/成交 | **否**（全仓检索 `resultHash/outputHash/signalsHash` 无命中） | `storage.py:389-441` |

### 2.4 确定性评价

- 同一段代码文本 → 同一 hash：**是**，纯函数无随机源。
- "语义相同的代码" → 同一 hash：**否**。CRLF/LF、行尾空格、注释变动都会改变 hash；这对"同输入同配置"的证明是保守的（宁可多判变化），但会让"仅换行符"的重跑被误判为代码变更。
- 历史版本回读是**只读**的，不会把可变源码当成冻结源码（`backtest_review.py:348-361`），这一点值得借鉴。

### 2.5 依赖清单

- Python：`hashlib`、`json`（`contract.py:2-3`）。
- 存储：PostgreSQL（`storage.py:5` 的 `get_db_connection`；`migrations/init.sql:1821-1856`）。
- 无第三方加密库、无对象存储。

### 2.6 工作量估算

| 工作项 | 依据 | 人日 |
|---|---|---|
| 哈希 + 源码快照写入（改写为平台 `JsonDefinitionStore`） | 约 80 行 / 70 行每人日 = 1.2 | 1.2 |
| 历史源码版本库（含属主校验、hash 精确匹配） | 约 150 行 / 70 = 2.1 | 2.1 |
| 公共接口 2 个（写入/读取）× 0.5 | 2 × 0.5 | 1.0 |
| 集成点 2 个（`evidence.py` 定义指纹、筛选结果落盘）× 0.5 | 2 × 0.5 | 1.0 |
| 测试（按实现小计 × 0.35） | (1.2+2.1+1+1)×0.35 | 1.9 |
| 文档/迁移说明 | 固定 | 0.5 |
| **合计** | | **约 8** |

推荐落地只做"源码快照 + hash 校验读取"（不做独立版本库，源码文本直接进冻结清单），约 **3 人日**。

### 2.7 结论：**建议借鉴设计自研**

理由：
1. 本平台 `evidence.definition_versions()` 已经对"策略文件 + 定义目录"做内容 sha256（`backend/app/backtest/evidence.py:385-395`），覆盖范围比 QuantDinger 的 `code_hash` 更宽，直接搬它的版本库是重复建设。
2. QuantDinger 的版本回读依赖租户数据库表 `qd_script_source_versions`（`backtest_review.py:351`），本平台没有这张表，迁过来要连带迁数据模型。
3. 它**没有输出哈希**，无法证明"同一输入得到同一信号"；这部分必须自研（见 `docs/signal_freeze_design.md`）。
4. 值得借鉴的只有两点：**hash 精确匹配才允许回读**、**源码快照与哈希同体存储**。

---

## 3. 模块 W2：行情数据内容寻址快照

### 3.1 定位

| 项 | 内容 |
|---|---|
| 源码 | `backend_api_python/app/services/strategy_v2/snapshot.py:17-79`（全文 79 行） |
| 核心符号 | `MarketDataSnapshotStore.save()/load()`、`canonical_frame_bytes()`、`SNAPSHOT_COLUMNS` |
| 调用点 | `backend_api_python/app/services/strategy_v2/service.py:939-970`（provenance）、`1511-1525`（`_frame_provenance`） |
| 消费点 | `backend_api_python/app/services/backtest_replay.py:20-105`（复盘优先读快照，缺失才回退实时行情） |
| 测试 | `backend_api_python/tests/test_backtest_replay.py:22,93,101`（分页不重不漏/损坏快照不静默替换/属主先校验） |

### 3.2 机制拆解

1. 规范化：列白名单 `("open","high","low","close","volume")` 加上 `MODEL_COLUMNS`（`equity.py:17-22`，含 `t_plus_one`、`limit_up/down`、`suspended`、`stamp_exempt` 等），按索引排序、重复时间戳保留最后一条（`snapshot.py:64-73`）。
2. 序列化：逐行写入 `[timestamp_ns, *values]`，`json.dumps(..., allow_nan=False, separators=(",", ":"))`（`snapshot.py:69-79`）。**NaN 直接失败**，不会写出脏快照。
3. 内容寻址：`snapshot_id = sha256(payload)`，文件名 `<id>.json.gz`，先写临时文件再 `os.replace`（`snapshot.py:25-42`）。
4. 读取校验：id 必须 64 位小写十六进制；读出后重算 sha256 必须等于 id，否则 `strategyV2.snapshotHashMismatch`（`snapshot.py:44-52`）。
5. 快照落盘是**有条件**的：只有 `data_kind == "market" and persist` 才写（`service.py:944-948`）；`fixture` 数据持久化被直接禁止（`service.py:1036-1037`）。

### 3.3 优点与缺陷

| 维度 | 评价 | 证据 |
|---|---|---|
| 确定性 | 列顺序固定、行序固定、浮点 `repr` 最短往返、拒绝 NaN | `snapshot.py:64-79` |
| 防篡改 | 读时重算 hash，不一致即拒绝 | `snapshot.py:51-52` |
| 体积 | JSON+gzip 体积大，3000 根 × 多标的会明显膨胀 | `snapshot.py:34-35`，`service.py:1542`（每 symbol 最多 3000 bars、12 symbols） |
| 依赖 | 绑定 pandas（`snapshot.py:13`），本平台业务层是 Polars（`backend/pyproject.toml:18`），pandas 仅允许在回测边界（`CONTRIBUTING.md:44,478`） | — |
| 复盘回退 | 快照缺失时回退实时行情，且只对 `kind=market` 放行；否则报错 | `backtest_replay.py:67-70` |
| provenance 完整性 | 只记数据源字符串，不记供应商版本/拉取批次 | `service.py:954-970` |

### 3.4 依赖清单

- 三方：`pandas`（`snapshot.py:13`）、`gzip`、`hashlib`、`tempfile`、`os`（`snapshot.py:5-10`）。
- 项目内：`equity.MODEL_COLUMNS`（`snapshot.py:14`）。
- 无数据库、无网络。

### 3.5 工作量估算

| 工作项 | 依据 | 人日 |
|---|---|---|
| Polars/Parquet 重写规范化与内容寻址 | 原 79 行；改写后约 110 行 / 70 = 1.6 | 1.6 |
| 边界处理（dtype、时区、重复时间戳、NaN/Inf、空帧） | 按 1 个复杂集成点计 | 1.0 |
| 公共接口 2 个（save/load）× 0.5 | 2 × 0.5 | 1.0 |
| 集成点 2 个（回测 provenance、筛选输入快照）× 0.5 | 2 × 0.5 | 1.0 |
| 测试（小计 × 0.35） | (1.6+1+1+1)×0.35 | 1.6 |
| 文档/配额策略 | 固定 | 0.5 |
| **合计** | | **约 7** |

### 3.6 结论：**建议移植**

理由：这是 QuantDinger 里最"独立、可验证、低耦合"的部件，79 行即可提供"内容寻址 + 读时校验 + 原子写"；本平台 `evidence` 明确承认"指纹不能恢复旧数据"（`docs/backtest-evidence.md` 版本追溯节末段），正需要这一层补齐"可重放"。移植时只保留契约（规范化、寻址、校验、原子写），实现改为 Polars + Parquet，避免把 pandas 引入业务层。

---

## 4. 模块 W3a：执行规则快照（instrument rules）

### 4.1 定位

| 项 | 内容 |
|---|---|
| 源码 | `backend_api_python/app/services/instrument_rules.py:134-233`（快照/存储）、`377-406`（`historical_snapshot`）、`822-833`（canonical payload） |
| 核心符号 | `InstrumentRulesSnapshot`、`.metadata()/.build()/.from_metadata()`、`InstrumentRulesSnapshotStore.save()/load()`、`InstrumentRulesProvider.historical_snapshot()` |
| 调用点 | `strategy_v2/service.py:811-818`（**仅 Crypto** 构建规则快照）、`849`（传入 runtime）、`runtime.py:2478-2487`（结果回写 `instrumentRulesSnapshot`） |
| 测试 | 规则快照 hash 校验逻辑在 `instrument_rules.py:199-201`（不一致抛 `instrumentRulesSnapshotHashMismatch`）；`main` 下未看到针对 A 股的规则快照测试 |

### 4.2 机制拆解

1. `InstrumentRulesSnapshot.build()` 按 key 排序、以 `capturedAt` 参与 canonical JSON，`snapshot_id = sha256(payload)`（`instrument_rules.py:173-190`，payload 组装 `822-833`）。
2. 读取时用 metadata 重建并比对 `snapshotId`，不一致即拒绝（`instrument_rules.py:192-202`）；存储同样先校验再原子替换（`210-222`），读取校验 id 格式 + hash（`224-233`）。
3. `historical_snapshot()` 在传入 `snapshot_id` 时按历史快照回放，并检查缺失合约（`377-406`）。
4. **但是**：`service.py` 只在 `market == "Crypto"` 时构建规则快照（`service.py:812`）。A 股/港股不生成规则快照；A 股规则来自行情帧里的模型列（`equity.py:16-22`）+ 运行时数据库查询（`equity_data.py:177-184` 查 `qd_market_symbols.asset_class`）。

### 4.3 A 股适配差距

| 项目 | QuantDinger | 问题 |
|---|---|---|
| 规则来源 | Crypto：交易所 API 的历史快照 | A 股：帧内布尔列 + 当前数据库，**非 point-in-time** |
| 规则内容 | `amount_step/min_notional/max_leverage/...`（`instrument_rules.py`） | 没有 A 股的"板块涨跌幅比例/ST 标记/最低佣金/过户费"字段 |
| 快照落盘 | 仅 Crypto（`service.py:812-818`） | A 股 replay 时规则不可证 |

### 4.4 依赖清单

- Python：`dataclasses`、`gzip`、`hashlib`、`json`、`os`、`threading`、`datetime`（`instrument_rules.py:2-15`）。
- 项目内：`live_trading.base`、`live_trading.symbols`（`instrument_rules.py:16-18`）。
- 存储：本地文件（`data/instrument_rule_snapshots`，`instrument_rules.py:207`）。

### 4.5 工作量估算

| 工作项 | 依据 | 人日 |
|---|---|---|
| 快照/存储/校验骨架（复用 W2 的存储原语） | 约 140 行 / 70 = 2.0 | 2.0 |
| A 股规则模型（费率版本、板块手数、涨跌幅比例、ST/T+1 标记） | 约 100 行 / 70 = 1.4 | 1.4 |
| 公共接口 3 个（build/save/load）× 0.5 | 3 × 0.5 | 1.5 |
| 集成点 2 个（回测运行时、筛选上下文）× 0.5 | 2 × 0.5 | 1.0 |
| 测试（小计 × 0.35） | (2+1.4+1.5+1)×0.35 | 2.1 |
| 文档 | 固定 | 0.5 |
| **合计** | | **约 8.5** |

### 4.6 结论：**建议借鉴设计自研**

理由：快照的"内容寻址 + hash 校验"契约值得抄，但 QuantDinger 的规则结构是 Crypto 交易所导向的（`InstrumentRules` 字段、`snapshot_store` 目录、`find_as_of` 语义），A 股规则它自己都没快照（`service.py:812`）。本平台应自研 `AshareRulesSnapshot`（费率版本、板块手数、涨跌停比例、ST 标记），并纳入信号哈希；直接移植 Crypto 结构会产生大量空字段和无意义依赖。

---

## 5. 模块 W3b：执行假设与成交对账

### 5.1 定位

| 项 | 内容 |
|---|---|
| 源码 | `backend_api_python/app/services/strategy_v2/service.py:988-1030`（`executionAssumptions`）；`strategy_v2/runtime.py:2584-2588`（`engine` + `audit`）、`2651-2748`（`_reconcile`） |
| 核心符号 | `executionAssumptions` 字典、`StrategyV2BacktestRunner._reconcile()` |
| 测试 | 本报告未找到直接针对 `_reconcile` 的独立测试；`runtime` 的审计随回测结果返回 |

### 5.2 机制拆解

1. 结果内嵌执行假设：费用模型字符串、价格基准、分红政策、限制说明、引擎版本、成交规则、保护规则、bar 收盘策略、杠杆、佣金、滑点、资金费率（`not_modeled`）等（`service.py:988-1030`）。
2. `_reconcile()` 从成交逐笔重算现金、费用、成交价、成交时序、持仓数量，最后对齐期末权益，返回 `passed` 与 `scope=["fees","fill_prices","fill_timing","positions","cash","final_equity"]`（`runtime.py:2726-2748`）。
3. 引擎版本常量：`VERSION="quantdinger-strategy-api-v2"`、`PREFILL_VALUATION_POLICY="explicit_fill_or_current_open_then_last_completed_close-v1"`（`runtime.py:2080-2081`），并写入结果（`runtime.py:2584-2587`）。

### 5.3 与本平台对照

| 能力 | QuantDinger | 本平台 |
|---|---|---|
| 执行假设快照 | 有（字符串化的模型声明） | `evidence.execution_timing` 只有交易时序（`backend/app/backtest/evidence.py:356-383`），没有费用/成交价对账 |
| 费用对账 | 有（逐笔重算费用并与记录比对） | **没有**；`BacktestEngine` 只在撮合时计算成本，未见事后对账 |
| 现金/持仓对账 | 有 | **没有** |
| 引擎版本 | 有常量 | 有代码文件 hash（`evidence.py:405-422`） |

### 5.4 依赖清单

- Python：`math`、`dataclasses`、`typing`（`runtime.py:1-14`）。
- 项目内：`equity_fees`（`runtime.py:2675` 调用）、`InstrumentRulesSnapshot`、`custom_factors`。
- 无网络/数据库（纯内存对账）。

### 5.5 工作量估算

| 工作项 | 依据 | 人日 |
|---|---|---|
| 对账函数（费用/成交价/现金/持仓） | 约 100 行 / 70 = 1.4 | 1.4 |
| 假设块序列化 | 约 40 行 / 70 = 0.6 | 0.6 |
| 公共接口 2 个（对账、假设）× 0.5 | 2 × 0.5 | 1.0 |
| 集成点 3 个（回测结果、evidence、复现报告）× 0.5 | 3 × 0.5 | 1.5 |
| 测试（小计 × 0.35） | (1.4+0.6+1+1.5)×0.35 | 1.6 |
| 文档 | 固定 | 0.3 |
| **合计** | | **约 6.4，取 5～6** |

> 上报总表按 5 人日计（不含把对账接进 UI 的工作量）。

### 5.6 结论：**建议借鉴设计自研**

理由：对账逻辑本身是纯函数，值得抄；但 QuantDinger 的 `executionAssumptions` 是一大串自由字符串，**不可机读、不能参与哈希**。本平台应把它改成结构化字段（费用模型版本、成交规则、滑点口径、复权口径），再把 `_reconcile` 的检查项嵌进"复现报告"（见 `docs/signal_freeze_design.md` §6.3）。

---

## 6. 模块 W4：确定性回测与历史实验复现路径

### 6.1 定位

| 项 | 内容 |
|---|---|
| 源码 | `strategy_v2/data.py:19-72,289-316`（数据入口规范化）；`strategy_v2/runtime.py:2142`（逐 bar 主循环）；`strategy_v2/service.py:939-970`（provenance）；`routes/backtest_center.py:146-166`（任务负载重建）、`271-298`（`POST /run`）、`662-682`（`GET /replay`） |
| 核心符号 | `MultiAssetDataPortal._normalize_frame()`、`StrategyV2BacktestRunner.run()`、`_job_payload()`、`get_strategy_backtest_replay()` |

### 6.2 "复现一条历史实验"的完整路径核查

| 环节 | 是否具备 | 证据 |
|---|---|---|
| 相同输入数据 | **有条件**：只有 `kind=market` 且 `persist=true` 才落快照；fixture 禁止持久化 | `service.py:944-948,1036-1037` |
| 相同代码 | **是**（前提是历史源码版本仍存在） | `backtest_review.py:344-362` |
| 相同配置 | **是**（`params_json` + `manifest_json` 落库） | `storage.py:102-103`；`init.sql:1837-1838` |
| 相同运行时 | **部分**：记录 `engine_version`（`storage.py:104`）与应用内常量，但 `qd_backtest_runs` 不单独存 Python/Polars 版本 | `init.sql:1839`；`runtime.py:2080` |
| 一键重跑 | **否**：`POST /run` 只接受新请求；`/replay` 只回放 K 线，不重跑策略 | `backtest_center.py:271-298,662-682` |
| 输出一致性证明 | **否**：不存输出哈希；成交/权益曲线被抽样截断 | `storage.py:394-405,417-425` |
| 因子/自定义因子版本 | **否**：manifest 只列因子名（`factor_dependencies`），provenance 不含版本 | `contract.py:429`；`service.py:650-658`；`backend_api_python/app/services/custom_factors.py:340-357` 有 version/updated_at 但未进结果 |
| 历史股票池 | **不确定**：宇宙成员按运行时 `universe_service.resolve_members(as_of=day)` 解析 | `service.py:799-809` |
| 港股 ETF 印花税豁免 | **非 PIT**：运行时查 `qd_market_symbols.asset_class` | `equity_data.py:177-184` |

### 6.3 确定性评价

**组件级确定，实验级不可复现。**

- 确定性证据：数据入口按 `(instrument.key, raw_key)` 排序（`data.py:52-55`）、时间戳排序（`72`）、同时间戳冲突直接报错而不是静默择一（`307-315`）；`runtime.py` 全文检索 `random|uuid|datetime.now|time.time` **无命中**，主循环逐 bar 推进（`runtime.py:2142`），无随机源。
- 不可复现证据：上面表格的 8 个缺口，尤其是"无输出哈希 + 无一键重跑 + 结果抽样"。

把现有接口手工拼成一条复现路径：`GET /history` 取回 `aiSourceContext`/历史源码（hash 必须等于 `code_hash`，`backtest_review.py:344-362`）→ 读 `params_json/manifest_json`（`storage.py:102-103`）→ 读 `dataProvenance.snapshotId`（若持久化，`service.py:944-948`）→ 重新调用 `POST /run`。卡点在于 `/run` 只接受新 payload（`routes/backtest_center.py:271-281`），没有 `run_id` 回放入口；`GET /replay` 只回 K 线（`662-682`）；动态宇宙按重跑当天重新解析（`service.py:799-809`）；结果还被抽样（`storage.py:394-425`）。因此"人工能拼出大部分输入，但不能一键重放，也不能证明输出一致"。

### 6.4 依赖清单

- Python：`pandas`（`data.py:8`）、`hashlib`、`threading`、`concurrent.futures`（`service.py:10-13`）。
- Web：Flask blueprints（`backtest_center.py`）。
- 数据库：PostgreSQL。

### 6.5 工作量估算

| 工作项 | 依据 | 人日 |
|---|---|---|
| 复现入口（从 evidence 重建请求，字段白名单） | 约 200 行 / 70 = 2.9 | 2.9 |
| 公共接口 2 个（复现、差异报告）× 0.5 | 2 × 0.5 | 1.0 |
| 集成点 3 个（任务队列、evidence、结果摘要）× 0.5 | 3 × 0.5 | 1.5 |
| 测试（小计 × 0.35） | (2.9+1+1.5)×0.35 | 1.9 |
| 文档 | 固定 | 0.3 |
| **合计** | | **约 7.6，取 8** |

> 本报告的推荐路线里，W4 的"复现入口"由 `docs/signal_freeze_design.md` 统一承接，不重复建设；这里的 8 人日只作为"若单独做回测复现"的参考。

### 6.6 结论：**建议借鉴设计自研**

理由：QuantDinger 的确定性来自"数据入口规范化 + 无随机源"，这两点本平台已经具备；缺的是"输出哈希 + 一键重放 + 数据归档"。它的 `/replay` 只回放 K 线（`backtest_center.py:662-682`），不是复现实验，不能作为移植目标。

---

## 7. 模块 W5：幂等下单 + 安全重试

### 7.1 定位

| 项 | 内容 |
|---|---|
| 幂等键 | `backend_api_python/app/services/strategy_runtime/order_intents.py:33-56`（`build_signal_idempotency_key`） |
| 网关 | `backend_api_python/app/services/strategy_v2/live_execution.py:19-64`（请求/优先级）、`128-201`（同腿串行）、`203-280`（键 + intent + 已存在直接返回）、`408-430`（连败熔断）、`481-502`（fencing 校验） |
| 重试 | `backend_api_python/app/services/pending_orders/order_retry.py:17,44-61,64-131`；错误分类 `pending_orders/error_classification.py:109` |
| 抢单 | `backend_api_python/app/services/pending_orders/claims.py:42-123` |
| 恢复 | `pending_orders/submission_recovery.py:32,149-179`；`pending_orders/sent_order_recovery.py:24,48` |
| 调度 | `backend_api_python/app/services/pending_order_worker.py:1225-1293`（3051 行） |
| 手工单 | `backend_api_python/app/utils/manual_order_idempotency.py:17-58` |
| 唯一约束 | `pending_orders(idempotency_key)` 唯一索引（`migrations/init.sql:1046-1087`）；`strategy_order_intents(strategy_run_id, idempotency_key)` 唯一（`migrations/init.sql:2730-2759`，唯一约束在 2758） |
| 测试 | `backend_api_python/tests/integration/test_manual_order_idempotency.py:78,94,104,113` |

### 7.2 机制拆解

1. 重试键设计：`run:{run}:strategy:{sid}:{symbol}:{signal_type}:{ts}`，若带 `signal_discriminator` 则追加其 canonical JSON 的 sha256 前 16 位；总长截断到 180 字符（`order_intents.py:42-56`）。
2. 幂等边界：先 `get_by_key()` 查重（`order_intents.py:58-82`），再 `INSERT ... ON CONFLICT(strategy_run_id, idempotency_key) DO NOTHING`（`order_intents.py:121-136`）；`live_execution.submit` 对已存在且非失败/取消的 intent 直接返回已有 pending id（`live_execution.py:272-279`）。
3. 语义去重：`has_inflight()` 对同一 symbol+position leg 的未完成订单串行，防止"目标仓位策略下一轮又发等价单"（`live_execution.py:136-201`）；只对 reduce/close 提高优先级（`live_execution.py:52-64`）。
4. 安全重试：只重试**明确未被接受**的错误类别 `rate_limit` 与 `market_unavailable`（`order_retry.py:17,44-61`），默认 1 次、最多 3 次、指数退避 + jitter（`order_retry.py:74-129`）。
5. 模糊结果：传输层错误**不重试**，直接标 `sent`/`submit_outcome_unknown` 进入对账（`submission_recovery.py:149-179`）。
6. 失败恢复：stale `processing` 超时回到 `pending` 或进入对账（`pending_order_worker.py:1225-1264`）；fencing token 过期的订单直接判失败（`claims.py:102-120`）。
7. 人工单：`Idempotency-Key` + `(user_id, route, key)` 唯一 + `request_hash` 不一致 409，响应体缓存回放（`manual_order_idempotency.py:17-58`）。
8. 持仓保护：不是独立执行器，而是 `LiveOrderRequest.protection` 字段（`live_execution.py:39`）随订单进入同一 pending 队列；重启恢复由 `strategy_runtime/protection_recovery.py:17-35` 从上一代策略状态读取。其正确性依赖券商侧保护单与 fencing，本平台模拟盘无此对象，故并入 W5 一并判定，不单独移植。

### 7.3 依赖清单

- 数据库：PostgreSQL，依赖 `ON CONFLICT`、`JSONB`、部分索引（`init.sql:1046-1087,2730-2759,3044-3054`）。
- 三方：无额外重试库（自研 `submit_with_safe_retry`）、`threading`、`random`（jitter）。
- 业务：券商 REST 客户端（`broker_support.py:11,41`）、`live_order_phases.py`、`pending_order_worker.py`。

### 7.4 本平台适配判断

| 事实 | 证据 |
|---|---|
| 本平台无实盘执行层，只有模拟盘 | `backend/app/custom/paper_execution/`、`backend/app/strategy/paper.py` |
| 模拟盘已有 T+1、最低佣金、整手、涨跌停、批次账本与锁 | `backend/app/strategy/paper.py:20-24,49-62,298-303,600-603` |
| 模拟盘订单用本地 JSON 账本 + 进程锁，不存在跨主机重复提交 | `backend/app/strategy/paper.py:48-49` |
| 回测/筛选是幂等的纯计算（同一输入同一次调用） | `backend/app/services/shared_work.py`（`SharedWork` 去重） |

### 7.5 工作量估算（若坚持移植）

| 工作项 | 依据 | 人日 |
|---|---|---|
| 幂等键 + intent 表 + 唯一约束 | 约 300 行 / 70 = 4.3 | 4.3 |
| 错误分类 + 安全重试 | 约 250 行 / 70 = 3.6 | 3.6 |
| 抢单 + fencing + 恢复 | 约 500 行 / 70 = 7.1 | 7.1 |
| 调度器/worker 集成 | 约 600 行 / 70 = 8.6 | 8.6 |
| 迁移（3 表 + 4 索引） | 每表/索引 0.5 | 2.0 |
| 公共接口 6 个 × 0.5 | 6 × 0.5 | 3.0 |
| 集成点 4 个 × 0.5 | 4 × 0.5 | 2.0 |
| 测试（小计 × 0.35） | (4.3+3.6+7.1+8.6+2+3+2)×0.35 | 10.7 |
| 文档/运维 | 固定 | 1.0 |
| **合计** | | **约 42，按 38 计（复用现有 paper 撮合可省 4）** |

### 7.6 结论：**不建议移植**

理由：
1. 本平台**没有真实下单**，幂等重试没有作用对象；模拟盘用进程内锁 + 本地账本即可满足（`paper.py:48-49`）。
2. 它的实现深度绑定 PostgreSQL（`ON CONFLICT`/`JSONB`/fencing EXISTS 子查询），而本平台数据层是 DuckDB/本地文件（`backend/pyproject.toml:18-19`），迁移成本高于收益。
3. 它的"语义去重"（`has_inflight`）只对真实券商挂单有意义；回测/筛选没有"在途订单"概念。
4. 未来若接实盘，再按 `docs/paper-trading-plan.md` 的路线单独评估，不应现在预埋 38 人日的死代码。

---

## 8. 模块 W5b：API 请求幂等装饰器（可借鉴）

### 8.1 定位

| 项 | 内容 |
|---|---|
| 源码 | `backend_api_python/app/utils/manual_order_idempotency.py:17-58`（全文 58 行） |
| 核心符号 | `manual_order_idempotency(fn)` |
| 表 | `qd_manual_order_requests(user_id, route, request_id, request_hash, response_body, response_status)`（`init.sql:3564-3573`） |
| 测试 | `backend_api_python/tests/integration/test_manual_order_idempotency.py:78`（并发只提交一次）、`:104`（未知结果不二次提交）、`:113`（非法 key/旧客户端） |

### 8.2 机制

- `Idempotency-Key` 必须匹配 `[A-Za-z0-9_-]{16,100}`，缺失则直通（`manual_order_idempotency.py:21-25`）。
- 唯一键 `(user_id, route, key)`；先 `INSERT ... DO NOTHING` 占位，再执行；完成后回写响应体与状态码（`:30-53`）。
- 同 key 不同请求体 → 409 `manualOrder.conflict`；同 key 同请求体但尚未完成 → 409 `manualOrder.pending`（`:37-44`）。
- 结果不确定或崩溃时**不释放占位**（注释 `:45`），避免二次提交。

### 8.3 工作量与结论

| 工作项 | 依据 | 人日 |
|---|---|---|
| 移植为 FastAPI 依赖/装饰器（文件占位 `O_EXCL`，不建 DB 表） | 58 行，改写约 80 行 / 70 = 1.1 | 1.1 |
| 测试 | 0.4 | 0.4 |
| **合计** | | **约 1.5** |

**结论：建议借鉴设计自研**。用于 `POST /api/signal-freeze` 与 `POST /api/signal-freeze/{hash}/replay` 的重复提交保护，不需要搬券商表。

---

## 9. 模块 W6：租约 / fencing / worker 所有权

### 9.1 定位

| 项 | 内容 |
|---|---|
| 源码 | `backend_api_python/app/services/strategy_command_repository.py:438-530`（acquire/renew/release/revoke）；`backend_api_python/app/workers/lease_heartbeat.py:15,59,107`；`backend_api_python/app/workers/trading.py:28,64,109,407` |
| 表 | `qd_strategy_runtime_leases(strategy_id, owner_id, fencing_token, lease_expires_at, heartbeat_at)`（`migrations/init.sql:3044-3054`） |
| 关联 | `pending_orders.runtime_fencing_token`（`init.sql:1046-1080`）、`claims.py:62-71`、`live_execution.py:481-502` |

依赖清单：PostgreSQL（租约表 + 部分索引 + `NOT EXISTS` 子查询）、`threading`（心跳线程）、`strategy_command_repository`/`workers.trading`（所有权与派发）、`psutil` 仅用于进程存活判断（可选）。

### 9.2 机制

- 租约按 `strategy_id` 单行，`fencing_token` 单调递增，续租/释放/吊销都校验 `owner_id`（`strategy_command_repository.py:438-530`）。
- 心跳线程独立于交易主循环，定期续租；租约失效时策略停止（`lease_heartbeat.py:15-107`）。
- 派发时用 `NOT EXISTS` 子查询校验 fencing token 仍有效（`claims.py:62-71`），否则订单失败并标记 `strategyRuntime.staleFencingToken`。

### 9.3 本平台适配判断

| 事实 | 证据 |
|---|---|
| 启动方式默认单 worker | `docs/deployment.md:255`（`uvicorn --workers 1`） |
| 回测在独立子进程按任务运行，进程退出即释放 | `backend/app/backtest/worker.py:215-241,331-345` |
| 筛选用 `SharedWork` 做并发去重，无跨主机竞争 | `backend/app/services/screener_work.py:66-72` |
| 策略任务有进程内队列 | `backend/app/services/strategy_run_queue.py`（`api/screener.py:544` 使用） |

### 9.4 工作量估算（若移植）

| 工作项 | 依据 | 人日 |
|---|---|---|
| 租约仓储（acquire/renew/release/revoke） | 约 200 行 / 70 = 2.9 | 2.9 |
| 心跳线程 | 约 120 行 / 70 = 1.7 | 1.7 |
| worker 所有权集成 | 约 200 行 / 70 = 2.9 | 2.9 |
| 迁移 2 表 + 索引 | 1.0 | 1.0 |
| 公共接口 3 个 × 0.5 | 1.5 | 1.5 |
| 集成点 3 个 × 0.5 | 1.5 | 1.5 |
| 测试（小计 × 0.35） | 4.0 | 4.0 |
| 文档 | 0.6 | 0.6 |
| **合计** | | **约 16** |

### 9.5 结论：**不建议移植**

理由：当前部署形态是单进程 API + 按任务 spawn 的回测子进程，**不存在两个 worker 同时持有同一策略**的场景；引入租约表只会增加启动依赖和故障面。若未来改为多实例部署，应重新评估，而不是现在预埋。

---

## 10. 模块 W7：A 股规则适配性

### 10.1 能力矩阵（QuantDinger vs 本平台）

| 规则 | QuantDinger 实现 | 能否表达 | 本平台现状 | 结论 |
|---|---|---|---|---|
| 佣金 | 单一 `commission` 标量，按成交额乘（`equity.py:123`） | 能，但**无最低 5 元** | 回测：`commission_pct`/`fees_pct`（`engine.py:164-176`）；模拟盘有 `MIN_COMMISSION=5.0`（`paper.py:53,298-303`） | 借鉴自研，补最低佣金 |
| 印花税 | 卖出单边，按日期切换 0.1%→0.05%（2023-08-28）（`equity.py:133`） | 能，但**费率硬编码**、不可配置 | 回测：`stamp_tax_pct` 标量（`engine.py:132,172-175`），**不按日期版本化** | **建议移植**（W7a） |
| 过户费 | 双边 0.002%→0.001%（2022-04-29），0.01‰（`equity.py:134`） | 能，但硬编码 | 回测：**没有**；模拟盘：**没有** | **建议移植**（W7a） |
| T+1 | `t_plus_one` 列 + 当日买入锁定、次日释放（`equity.py:55`；`runtime.py:1102-1112,1247-1254`） | 能 | 模拟盘完整（`paper.py:20,600-603`）；回测仅"入场日不触发风控卖出"（`engine.py:3112`）+ 默认次日开盘成交，**没有通用的当日买入不可卖约束** | 借鉴自研（W7b） |
| 涨跌停 | 仅当数据提供 `limit_up/limit_down` 布尔列时拦截（`runtime.py:1431-1454`）；**不生成涨跌停价**（`equity_data.py:166-186` 无计算） | 部分：无数值比例模型 | 回测已有 `limit_up_locked/limit_down_locked` 矩阵列并拦截（`matrix.py:597-598`；`engine.py:1109-1151,1580-1612`） | 借鉴自研（W7b） |
| 板块手数 | 主板 100、科创 688/689 最低 200 且 1 股递增、北交所 100（`equity.py:46-50`）；`_round_to_lot`（`runtime.py:1113`） | 能 | 回测矩阵路径固定按 100 股整手取整（`engine.py:2424,3056`），**没有分板块规则**；模拟盘固定 100（`paper.py:62`） | 借鉴自研（W7b） |
| 杠杆 | 现金股票禁止杠杆（`runtime.py:2118-2119` `equityBorrowUnsupported`）；平台最大 100（`contract.py:49`） | 能 | 回测无杠杆 | 不需要移植 |
| 滑点 | 单一 `slippage` 比例，买卖加减（`runtime.py:830-836,1084`） | 能，但无冲击成本/成交量约束 | 回测 `slippage_bps`（`engine.py:133,168-175`） | 不需要移植 |

### 10.2 W7a：A 股费用函数

| 项 | 内容 |
|---|---|
| 源码 | `backend_api_python/app/services/strategy_v2/equity.py:119-135` |
| 核心符号 | `fees(symbol, quantity, price, timestamp, commission, stamp_exempt=False)` |
| 依赖 | `decimal.Decimal`、`ROUND_HALF_UP/ROUND_CEILING`（`equity.py:4`） |
| 规模 | 17 行核心函数 |
| 估算 | 60 行移植 / 70 = 0.9；参数化（费率表进配置）0.6；接口 2 个 × 0.5 = 1；集成 2 个 × 0.5 = 1；测试 1.2；文档 0.3 → **约 5 人日** |
| 结论 | **建议移植**（补最低佣金与可配置费率表，替代硬编码） |

优点：用 `Decimal` 避免浮点误差；印花税只对卖出计（`quantity < 0`）；日期分段正确（`2023-08-28`、`2022-04-29`）。
缺点：费率写死在代码里；没有最低佣金；过户费按双边计（符合 A 股，但费率同样写死）；港股费用分段与 A 股耦合在同一个函数。

### 10.3 W7b：T+1 / 涨跌停 / 手数

| 项 | 内容 |
|---|---|
| 源码 | `strategy_v2/equity.py:36-62`（手数/T+1 标记）、`strategy_v2/runtime.py:1102-1112,1247-1254`（T+1 锁定）、`1431-1454`（涨跌停拦截）、`strategy_v2/equity_data.py:166-186`（帧准备，无涨跌停价生成） |
| 核心符号 | `prepare_frame()`、`MultiAssetSimulationBroker._execution_block_reason()`、`_round_to_lot()`、`_unsettled` 账本 |
| 关键缺陷 | `prepare_equity_frame()` 不计算 `limit_up/limit_down`，也不按板块设置 10%/20%/30% 比例；因此除非上游显式给列，A 股回测的涨跌停约束**默认不生效** |
| 估算 | 手数/T+1 约束约 250 行 / 70 = 3.6；涨跌停价生成约 150 行 / 70 = 2.1；接口 3 × 0.5 = 1.5；集成 3 × 0.5 = 1.5；测试 3.0；文档 0.5 → **约 12 人日** |
| 结论 | **建议借鉴自研**（本平台已有涨跌停锁矩阵、100 股整手与模拟盘 T+1，缺的是分板块手数规则与涨跌停价生成，不需要搬它的帧结构） |

依赖清单：Polars/NumPy（帧/矩阵）、`Decimal`（费用与价格比较）、DuckDB（读取日线与标的维表）、`backend/app/strategy/paper.py`（模拟盘已有 T+1/整手/涨跌停语义，作为口径参照）。

---

## 11. 横向对照总表

| 能力 | QuantDinger | 本平台 | 差距结论 |
|---|---|---|---|
| 源码哈希 | `sha256(strip(code))`（`contract.py:77-84`） | 策略文件 + 定义目录 sha256（`evidence.py:385-395`） | 本平台更宽；只需补"源码文本快照" |
| 源码版本回读 | hash 精确匹配（`backtest_review.py:344-362`） | 无独立版本库 | 借鉴"hash 一致才回读" |
| 数据快照 | 内容寻址 JSON.gz（`snapshot.py:25-61`） | 只有内容指纹，无快照（`docs/backtest-evidence.md`） | **移植 W2** |
| 规则快照 | Crypto 专用（`service.py:812`） | 无 | 自研 A 股规则快照（W3a） |
| 信号输出哈希 | 无 | 无（`evidence.outputs` 只有整块面板指纹，`evidence.py:470`） | **自研（本设计核心）** |
| 一键重放 | 无（`/replay` 只回 K 线） | 无 | **自研** |
| 执行假设 | 字符串块（`service.py:988-1030`） | 仅交易时序审计（`evidence.py:356-383`） | 自研结构化 + 对账（W3b） |
| 成交对账 | 有（`runtime.py:2651-2748`） | 无 | 自研（W3b） |
| 幂等下单 | 有（PostgreSQL） | 无实盘 | 不移植（W5） |
| 租约/fencing | 有 | 无多 worker | 不移植（W6） |
| A 股费用 | 日期版印花税/过户费（`equity.py:119-135`） | 标量费率（`engine.py:164-176`） | **移植 W7a** |
| T+1/涨跌停/手数 | 完整 T+1；涨跌停依赖数据列；手数完整 | 模拟盘完整；回测部分 | 自研补齐（W7b） |

---

## 12. 移植路线与工作量汇总

### 12.1 推荐落地组合

| 优先级 | 内容 | 来源 | 人日 |
|---|---|---|---|
| P0 | 信号冻结（哈希 + 复现；完整版含 W2 式输入归档） | `docs/signal_freeze_design.md`（v1 26 / 完整 40，已含 W2 能力，不重复计） | 26～40 |
| P0 | A 股费用函数移植 + 参数化 | W7a | 5 |
| P1 | 回测手数取整 + 涨跌停价生成 | W7b | 12 |
| P1 | 成交费用/现金对账并入复现报告 | W3b | 5 |
| P2 | 源码文本快照 + hash 校验回读 | W1 子集 | 3 |
| P2 | 冻结/复现接口的请求幂等 | W5b | 1.5 |
| **合计（按 v1 计；不含 W2/W4 重复建设）** | | | **约 52.5 人日；完整版约 66.5 人日** |

### 12.2 不采纳项

| 项 | 原因 |
|---|---|
| W1 全量（`qd_script_source_versions` 版本库） | 平台已有内容指纹，重复建设 |
| W3a Crypto 规则快照结构 | 结构不适用 A 股，自研更省 |
| W4 独立回测复现入口 | 由信号冻结统一承接，避免两套复现语义 |
| W5 幂等下单/重试 | 无实盘，PostgreSQL 绑定 |
| W6 租约/fencing | 单实例部署用不上 |

### 12.3 工期与人力

- 按 1 人全职、每月 20 人日计：推荐组合约 **2.6 人月**；仅 MVP（回测信号冻结 + 费用函数）约 **1.6 人月**。
- 若做完整版（信号冻结含筛选/归档 + 手数/涨跌停 + 对账 + 源码快照 + 幂等），约 **3.3 人月**。

---

## 13. 风险、限制与合规

### 13.1 已确认的限制

1. **未执行 QuantDinger 测试**：本机 Python 3.14.9 无 pandas，仓库无虚拟环境；所有"确定/不确定"结论均为静态推导。
2. **版本漂移**：`VERSION` 文件是 5.6.1，tag 到 v7.1.7；本报告行号以 `main` 为准。v7.0.5 与 main 的关键偏移见 §13.2。
3. **两套"红旗"必须区分**：外部 `quant-signal-audit` 的 5 类是**算法/数据交付审计**（`DATA_MISMATCH/BI_STALE/NOISE/DIVERGE/ALGO_INCONSISTENT`，`SKILL.md:62-68`）；平台内部 `IntegrityIssue.kind` 的 5 类是**数据可用性**（`data_integrity.py:63-72`），`recompute` 是第 6 个衍生状态（`integrity_check.py:90`）。本报告评估的是后者作为移植参照，前者作为信号冻结的外部审计旁路。
4. **QuantDinger 的"冻结"不含输出**：它没有输出哈希，`compact_backtest_result` 还会把成交/权益抽样（`storage.py:394-405`），因此不能直接拿来做"同一输入同一信号"的证明。
5. **A 股数据缺口**：QuantDinger 不生成涨跌停价（`equity_data.py:166-186`），其涨跌停约束依赖上游列（`runtime.py:1450-1453`）；直接移植会觉得"规则已支持"，实际默认不生效。
6. **自定义因子版本缺口**：`factor_dependencies` 只有名字（`contract.py:429`），`get_custom_factor` 返回当前版本（`service.py:650-658`，`custom_factors.py:377-390`），历史实验重跑可能拿到新因子内容。

### 13.2 v7.0.5 与 main 的行号差异（已核对）

| 文件 | main 行号 | v7.0.5 行号 | 偏移 |
|---|---|---|---|
| `strategy_v2/snapshot.py` | 全文 79 行 | 相同（未改动） | 0 |
| `strategy_v2/contract.py` | 77 | 相同（未改动） | 0 |
| `strategy_v2/storage.py` | 60-64,105 | 相同（未改动） | 0 |
| `strategy_v2/service.py` `dataProvenance` | 954 | 941 | +13 |
| `strategy_v2/service.py` `executionAssumptions` | 988 | 975 | +13 |
| `strategy_v2/service.py` `_frame_provenance` | 1511 | 1511 | 0 |
| `strategy_v2/runtime.py` `VERSION` | 2080 | 2079 | +1 |
| `strategy_v2/runtime.py` `_reconcile` | 2651 | 2640 | +11 |
| `strategy_v2/runtime.py` `_execution_block_reason` | 1431 | 1430 | +1 |
| `strategy_v2/live_execution.py` `submit` | 203 | 189 | +14 |
| `strategy_v2/live_execution.py` `_assert_runtime_fence` | 481 | 466 | +15 |
| `pending_orders/claims.py` `claim_pending_order` | 42 | 31 | +11 |
| `strategy_v2/equity_data.py` `prepare_equity_frame` | 166 | 155 | +11 |
| `services/instrument_rules.py` | 135-233 | 相同（未改动） | 0 |
| `strategy_runtime/order_intents.py` | 33-56 | 相同（未改动） | 0 |

### 13.3 许可证

Apache License 2.0 允许再分发与修改，但要求：保留许可证文本、标注修改、保留版权/专利声明（LICENSE 第 4 条）。若直接复制 W2/W7a 的代码片段，需在新增文件头注明来源与修改说明；本报告建议**重写而非逐行复制**，以降低许可证与风格耦合。

### 13.4 本平台工程约束

- pandas 只允许在回测边界使用（`CONTRIBUTING.md:44,478`；`backend/pyproject.toml:21`），因此 W2 必须用 Polars。
- 回测/筛选的输入读取必须走既有数据层，不得绕过 `KlineRepository`/`DataStore`（`CONTRIBUTING.md:63-80`）。
- 新增缓存/共享计算必须与 `SharedWork`、`enriched_generation` 的代次失效机制兼容（`backend/app/services/screener_work.py:25-63`；`backend/app/enriched_generation.py:44-70`）。

---

## 14. 附录

### 14.1 代码规模与接口统计（用于估算依据）

| 文件 | 行数 | 函数/方法定义数（含嵌套） |
|---|---:|---:|
| `strategy_v2/snapshot.py` | 79 | 4 |
| `strategy_v2/contract.py` | 1354 | 63 |
| `strategy_v2/service.py` | 1771 | 38 |
| `strategy_v2/storage.py` | 855 | 25 |
| `strategy_v2/equity.py` | 135 | 6 |
| `strategy_v2/equity_data.py` | 273 | 11 |
| `strategy_v2/runtime.py` | 3518 | 125 |
| `strategy_v2/data.py` | 329 | 18 |
| `strategy_v2/live_execution.py` | 565 | 16 |
| `services/instrument_rules.py` | 856 | 41 |
| `services/backtest_research.py` | 248 | 15 |
| `services/backtest_review.py` | 477 | 20 |
| `services/backtest_replay.py` | 105 | 2 |
| `strategy_runtime/order_intents.py` | 276 | 7 |
| `pending_orders/order_retry.py` | 134 | 4 |
| `pending_orders/claims.py` | 129 | 1 |
| `pending_orders/submission_recovery.py` | 179 | 9 |
| `services/pending_order_worker.py` | 3051 | 40 |
| `utils/manual_order_idempotency.py` | 58 | 2 |
| `services/strategy_command_repository.py` | 697 | 26 |
| `workers/lease_heartbeat.py` | 168 | 17 |
| `workers/trading.py` | 611 | 22 |
| `routes/backtest_center.py` | 690 | 29 |

### 14.2 估算模型（本报告统一口径）

- 生产代码：**70 行/人日**（移植/改写，含类型、错误处理、注释）。
- 公共接口：**0.5 人日/个**（REST 路由、公共函数、CLI 子命令）。
- 集成点：**0.5 人日/个**（读写既有模块的契约、数据迁移）。
- 数据库迁移：**0.5 人日/表或索引**。
- 测试：**（生产+接口+集成）× 0.35**。
- 文档/运维：每模块 **0.3～1.0 人日**。

示例（W2）：
`(110/70) + 1.0 + 2×0.5 + 2×0.5 = 4.6`；测试 `4.6×0.35 = 1.6`；文档 `0.5`；合计 `6.7 ≈ 7 人日`。

### 14.3 关键行号索引

| 主题 | 文件:行号 |
|---|---|
| 源码哈希 | `backend_api_python/app/services/strategy_v2/contract.py:77-84` |
| 源码快照落库 | `backend_api_python/app/services/strategy_v2/storage.py:60-64,105` |
| 历史源码回读 | `backend_api_python/app/services/backtest_review.py:344-362` |
| 快照规范化/存储/读取 | `backend_api_python/app/services/strategy_v2/snapshot.py:17-79` |
| 数据 provenance | `backend_api_python/app/services/strategy_v2/service.py:939-970,1511-1525` |
| 快照落盘条件 | `backend_api_python/app/services/strategy_v2/service.py:944-948,1036-1037` |
| 复盘 K 线 | `backend_api_python/app/services/backtest_replay.py:20-105` |
| 规则快照 | `backend_api_python/app/services/instrument_rules.py:134-233,822-833` |
| 规则快照仅 Crypto | `backend_api_python/app/services/strategy_v2/service.py:811-818` |
| 执行假设 | `backend_api_python/app/services/strategy_v2/service.py:988-1030` |
| 成交对账 | `backend_api_python/app/services/strategy_v2/runtime.py:2651-2748` |
| A 股费用 | `backend_api_python/app/services/strategy_v2/equity.py:119-135` |
| A 股手数/T+1 标记 | `backend_api_python/app/services/strategy_v2/equity.py:36-62` |
| T+1 锁定 | `backend_api_python/app/services/strategy_v2/runtime.py:1102-1112,1247-1254` |
| 涨跌停拦截 | `backend_api_python/app/services/strategy_v2/runtime.py:1431-1454` |
| 幂等键 | `backend_api_python/app/services/strategy_runtime/order_intents.py:33-56` |
| intent 去重 | `backend_api_python/app/services/strategy_runtime/order_intents.py:84-192` |
| 网关提交/已存在返回 | `backend_api_python/app/services/strategy_v2/live_execution.py:203-280` |
| fencing 校验 | `backend_api_python/app/services/strategy_v2/live_execution.py:481-502` |
| 安全重试 | `backend_api_python/app/services/pending_orders/order_retry.py:17,44-131` |
| 抢单 | `backend_api_python/app/services/pending_orders/claims.py:42-123` |
| 模糊结果 | `backend_api_python/app/services/pending_orders/submission_recovery.py:149-179` |
| 人工单幂等 | `backend_api_python/app/utils/manual_order_idempotency.py:17-58` |
| 唯一约束 | `backend_api_python/migrations/init.sql:1087,2758` |
| 租约表 | `backend_api_python/migrations/init.sql:3044-3054` |
| 租约仓储 | `backend_api_python/app/services/strategy_command_repository.py:438-530` |

### 14.4 平台基线行号索引（供设计文档复用）

| 主题 | 文件:行号 |
|---|---|
| 复现哈希 | `backend/app/backtest/evidence.py:547-549` |
| 帧/矩阵指纹 | `backend/app/backtest/evidence.py:49-89` |
| 定义目录指纹 | `backend/app/backtest/evidence.py:385-395` |
| 运行时指纹 | `backend/app/backtest/evidence.py:405-422` |
| evidence 持久化 | `backend/app/backtest/evidence.py:292-344` |
| evidence API | `backend/app/api/backtest.py:480-491` |
| 交易时序审计 | `backend/app/backtest/evidence.py:356-383` |
| 筛选输入身份 | `backend/app/services/screener_work.py:21-63` |
| 定义目录 mtime 指纹 | `backend/app/definitions.py:63-71` |
| 数据代次 | `backend/app/enriched_generation.py:44-70,288-332` |
| 日K修订 | `backend/app/services/daily_health.py:66-70,177-191` |
| 平台内部 5 类数据完整性问题 | `backend/app/services/data_integrity.py:63-72` |
| 问题标签 + `recompute` | `backend/app/services/integrity_check.py:18-23,64-77,90` |
| 策略结果结构 | `backend/app/strategy/engine.py:190-232` |
| 策略运行入口 | `backend/app/strategy/engine.py:944-1000` |
| 筛选自定义 | `backend/app/api/screener.py:483-511` |
| 筛选预设 | `backend/app/api/screener.py:514-574` |
| 模拟盘费用/T+1 | `backend/app/strategy/paper.py:20-24,52-62,298-303,600-603` |
| 回测费用模型 | `backend/app/backtest/engine.py:125-176` |
| 涨跌停锁 | `backend/app/backtest/engine.py:1109-1151,1580-1612` |
| 回测配置 | `backend/app/backtest/strategy.py:635-671` |
| 回测 worker 子进程 | `backend/app/backtest/worker.py:215-241,331-345` |
| 扩展开关 | `backend/app/extensions/loader.py:36-64` |
| 扩展契约 | `backend/app/extensions/contracts.py:9-22` |

