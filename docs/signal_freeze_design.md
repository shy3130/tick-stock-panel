# 信号冻结设计方案（Signal Freeze）

> 状态：设计稿（本次仅新增 `docs/` 下文档，未修改任何现有代码）
> 日期：2026-12-25
> 关联文档：[`docs/quantdinger_port_assessment.md`](quantdinger_port_assessment.md)、[`docs/backtest-evidence.md`](backtest-evidence.md)
> 遵循 [`CONTRIBUTING.md`](../CONTRIBUTING.md) 的最小改动、复用优先、可验证原则
>
> **命名约定**：任务要求的「信号哈希」= 本文的 `freeze_id`（输入身份：策略代码版本 + 输入数据指纹 + 配置快照）；`signal_sha256` 是**输出身份**（规范化信号行）。`freeze_id` 即 `signal_hash`，两者在代码与 API 中同义。
>
> **适用范围**：v1 只冻结**正式回测**产出的信号（有 `evidence.run_id` 作为锚点）；筛选器（`screener_preset/screener_custom`）的冻结是 v1.1 增量，复用同一 `freeze_id`/`signal_sha256` 定义，差异见 §3.5。

## 1. 背景、目标与非目标

### 1.1 背景

- 本平台现有回测留档（`backend/app/backtest/evidence.py`）已经记录「输入数据指纹 + 策略/定义版本 + 有效配置 + 运行时版本」：
  - `json_digest`（`evidence.py:32-35`）、`fingerprint_matrix`（`49-66`）、`fingerprint_frame`（`69-89`）；
  - `definition_versions`（`385-395`）、`runtime_version`（`405-422`）；
  - `EvidenceRecorder.finish` 产出 `config / config_sha256 / strategy.sha256 / data.sha256 / runtime / reproducibility_sha256`（`evidence.py:517-563`，组合指纹在 `547-549`）；
  - 落盘 `data_dir/backtest_runs/<run_id>.json`（`evidence.py:292-299,314-343`），通过 `GET /api/backtest/strategy/runs/{run_id}/evidence` 读取（`backend/app/api/backtest.py:480-486`）。
- 但它是**输入侧**留档：`evidence.outputs` 只在日线矩阵路径下记录了一次整块面板指纹（`evidence.py:470`），不记录「这次到底产出了哪些信号」，也没有「重跑并比对」的入口。
- 外部技能 `quant-signal-audit`（`D:\hermes\.hermes\skills\finance\quant-signal-audit\`）做的是**交付前审计**：数据层三级末日对齐自检（`SKILL.md:30-50`）+ 算法层 5 类红旗（`SKILL.md:52-68`；`scripts/audit_report.py:6-17,45-91`）。它回答「这次信号可不可信」，不回答「同一输入同一配置重跑是否还是这条信号」。
- 本仓库内部还有一套**数据可用性**枚举 `IntegrityIssue.kind`（`snapshot/missing/corrupt/invalid/unconfirmed`，`backend/app/services/data_integrity.py:63-72`）与 `recompute`（`backend/app/services/integrity_check.py:90`）。它与外部技能的 5 类红旗**不是同一套**：前者决定「能不能算」，后者决定「算出来的可不可信」。本设计两层都用（§8）。
- 结论：本平台缺的是「**信号产出物本身的指纹 + 可复算 + 复算判定**」。

### 1.2 目标

1. 新增「信号冻结」：每次交付一组信号时，生成一份**内容寻址的冻结记录**，包含：
   - 策略代码版本（策略文件 + 组合子策略 + 定义目录）；
   - 输入数据指纹（逐数据集内容 SHA-256）；
   - 配置快照（有效运行配置 + 参数）；
   - 信号输出指纹（规范化信号行 SHA-256）；
   - 运行时版本与复现命令。
2. 提供**一键复现命令**与只读/校验接口：重跑相同配置，输出 `identical / identical_runtime_diff / signal_diff / data_drift / config_diff / code_diff / error` 判定与差异明细（第 3.4 节）。
3. 与现有 `evidence`（输入留档）和 `quant-signal-audit`（交付前审计）对接，不重复造轮子、不互相替代。
4. v1.1 把同一套哈希/复现契约扩展到选股页的 `screener_preset` / `screener_custom`（§3.5、§6.3b），不改变回测侧语义。

### 1.3 非目标（本设计明确不做）

- 不修改回测引擎、矩阵、策略执行、证据记录器（见第 9 节「不动的模块」）。
- 不把全量行情当默认备份（沿用 `evidence.py:561` 的「内容指纹不是全量行情备份」口径）；输入帧归档为可选项。
- 不实现 QuantDinger 的实盘幂等执行层（本平台无实盘；评估见 `docs/quantdinger_port_assessment.md` 第 7 节）。
- 不引入 pandas / PostgreSQL / Flask（上游实现的技术栈）。

## 2. 借鉴来源（逐条可追溯）

| 借鉴点 | QuantDinger 源码 | 本设计如何改 |
| --- | --- | --- |
| 源码指纹 = `sha256(code.strip())` | `backend_api_python/app/services/strategy_v2/contract.py:77-84` | 沿用 `evidence.definition_versions`（`evidence.py:385-395`）已有口径，不新增「只哈希源码文本」的弱口径 |
| 内容寻址快照（sha256 作文件名 + 读时复核） | `strategy_v2/snapshot.py:25-52` | 改为 Polars IPC + 64 位 hex 目录名校验（比 `snapshot.py:45-47` 更严格） |
| 规范化序列化 | `snapshot.py:64-79`（列白名单、sort、`allow_nan=False`、定分隔符） | 沿用「排序 + 白名单列 + 定分隔符」原则，用 Polars/JSON |
| 逐标的/逐频率数据指纹 + 运行假设 | `strategy_v2/service.py:939-970`、`988-1030`（含 `engineVersion`、`limitations`） | 复算判定时直接读 `evidence` 的 `data` / `config` / `runtime` 字段，不重复采集 |
| 冻结源码按哈希回溯、拒绝替换 | `services/backtest_research.py:17-29`、`backtest_review.py:344-362` | 复算前先比对 `strategy.sha256`，不一致直接 `code_diff`，不静默改用当前文件 |
| 内容 ID（同内容同 ID） | `backtest_research.py:71-72` | `freeze_id` 取三要素组合哈希，目录同名即幂等 |
| 同 key 幂等：同摘要重放、不同摘要 409 | `utils/manual_order_idempotency.py:17-57`、`migrations/init.sql:3564-3573` | 用于 `POST /api/signal-freeze` 的 `Idempotency-Key`（文件锁实现，不建 DB 表） |
| 信号自然键 + 结构化 discriminator 哈希 | `strategy_runtime/order_intents.py:32-56` | 用于 `signal_sha256` 的行排序键与字段规范化 |
| 快照回放读取 | `services/backtest_replay.py:20-66`、`routes/backtest_center.py:664-680` | 上游只能「回放看蜡烛」，本设计补上「重跑并比对」 |

不借鉴的部分（理由）：PostgreSQL 咨询锁与 `qd_script_sources` 元数据（`backtest_research.py:175-186`）；`pending_orders` 队列与租约（`claims.py:42-126`）；交易所 `client_order_id`（`pending_orders/live_order_support.py:325-334`）——本平台没有这些对象。

## 3. 核心概念与哈希定义

### 3.1 两个哈希、一个编号

| 名称 | 字段 | 覆盖范围 | 用途 |
| --- | --- | --- | --- |
| 信号冻结哈希（任务口径的「信号哈希」） | `freeze_id` | **策略代码版本 + 输入数据指纹 + 配置快照**（三要素）+ `source/scope` 域分隔 | 冻结目录名、幂等键、复现入口 |
| 信号输出指纹 | `signal_sha256` | 规范化后的信号行集合 | 复现判定时「信号是否一致」的判据 |
| 组合指纹（继承） | `reproducibility_sha256` | `evidence.py:547-549` 的 data+strategy+config+runtime | 用于判断「连运行时都一致」的 bit 级复现 |

### 3.2 定义

```text
canonical_json(v) = json.dumps(v, sort_keys=True, ensure_ascii=False,
                              allow_nan=False, separators=(",", ":"), default=str).encode("utf-8")

freeze_id = sha256(canonical_json({
    "schema_version": 1,
    "source": source,               # backtest_evidence | screener_preset | screener_custom
    "scope": scope,                 # daily_signals | minute_signals | screener_preset | screener_custom | monitor_signals | custom
    "strategy_sha256": evidence.strategy.sha256,
    "data_sha256":     evidence.data.sha256,
    "config_sha256":   evidence.config_sha256,
})).hexdigest()

signal_sha256 = sha256(canonical_json({
    "schema_version": 1,
    "source": source,
    "scope": scope,
    "columns": columns,             # 回测=SIGNAL_COLUMNS；筛选=SCREENER_*_COLUMNS
    "rows": canonical_signal_rows(signals),
})).hexdigest()
```

- `strategy_sha256` 直接取 `evidence["strategy"]["sha256"]`（`evidence.py:529-534`：包含 `id / backend / meta / definitions / children / changed_during_run`）。
- `data_sha256` 取 `evidence["data"]["sha256"]`（`evidence.py:542-546`）。
- `config_sha256` 取 `evidence["config_sha256"]`（`evidence.py:540`、`528`）。
- **`runtime` 不进入 `freeze_id`**：同一份代码+数据+配置在不同 Python/Polars 补丁下仍是同一条「应得信号」；但复现结果里单列 `runtime_match`，决定是否声明「bit 级一致」。
- `freeze_id` 与 `evidence.run_id` 解耦：同一输入可以来自不同 run_id（重跑），只要三要素相同就是同一个冻结编号。
- 筛选模式的三要素来源不同（见 §3.5），但 `freeze_id` / `signal_sha256` 公式相同；`source`/`scope` 保证回测与筛选的哈希域不碰撞。

### 3.3 信号行规范化（`canonical_signal_rows`）

固定列（顺序即规范化顺序）：`signal_date, symbol, side, signal_id, score, price, reason`。

- `signal_date`：`YYYY-MM-DD`（截断到日；分钟级信号另在 `scope=minute_signals` 时允许 `YYYY-MM-DDTHH:MM:SS`）。
- `symbol`：大写去空白（如 `600000`）。
- `side`：`buy` | `sell`。
- `signal_id` / `reason`：字符串，缺省 `""`。
- `score` / `price`：数值，**统一 `round(x, 4)`**；`NaN/inf` 用 `null`（对应 `evidence.py:99-104` 的 `_scalar` 口径）。
- 排序键：`(signal_date, symbol, side, signal_id, score, price)`，去重保留最后一条（与 `snapshot.py:66-67` 的 `sort_index + duplicated(keep="last")` 同构）。
- 行数上限：单条冻结记录默认 50,000 行；超出时拒绝并返回 `signal_freeze.tooManySignals`（避免把整块面板塞进 JSON）。

**最小行来源（不修改引擎）**：从回测结果 `trades` 派生（字段定义在 `engine.py:1748-1763` 与 `1244-1257`）：

| 信号行字段 | 取自 trade |
| --- | --- |
| `symbol` | `trade["symbol"]` |
| `signal_date` | `trade["entry_signal_date"][:10]`（入场）/ `trade["exit_signal_date"][:10]`（仅 `exit_reason == "signal"` 时） |
| `side` | 入场 `buy` / 退出 `sell` |
| `signal_id` | `trade.get("entry_signal_id") or ""` |
| `score` | `round(trade.get("entry_score") or 0, 4)` |
| `price` | 可选：`trade.get("entry_price")` / `exit_price`（若调用方提供） |

> 该映射作为**可替换的适配器**：调用方也可直接传 `signals`（例如监控信号、自定义信号输出）。冻结记录里用 `signal.source` 标注来源（`trades` / `explicit`）。

### 3.4 复现判定

复现（`verify`）按优先级给出判定：

| 判定 | 条件 | 含义 |
| --- | --- | --- |
| `identical` | 三要素一致 + `signal_sha256` 一致 + `runtime_match=true` | 同一输入、同一配置、同一运行时，重跑得到同一信号 |
| `identical_runtime_diff` | 三要素一致 + `signal_sha256` 一致，但 `runtime` 不一致 | 信号一致；运行时版本已变，仅声明「信号一致」 |
| `signal_diff` | 三要素一致但 `signal_sha256` 不一致 | 出现非确定性或未纳管的状态（需排查） |
| `data_drift` | 重新加载的 `data.sha256` 与冻结记录不一致 | 上游数据被修订/覆盖（与 `quant-signal-audit` 的 `DATA_MISMATCH` 联动提示） |
| `config_diff` | 重建的 `config_sha256` 不一致 | 配置/默认参数漂移 |
| `code_diff` | 策略或定义目录 `sha256` 不一致 | 策略/信号/因子/仓位定义被改动 |
| `error` | 前置数据缺失、证据不存在、复算异常 | 无法完成判定（不得记为通过） |

`signal_diff` 时附带差异明细：按 `(signal_date, symbol, side, signal_id)` 对齐后给出 `missing / extra / changed`，数值字段允许 `rtol=1e-6, atol=1e-7` 的容差比对（与 `evidence.py:107-112` 的 `_different` 同口径），避免浮点末位误报。

### 3.5 筛选信号（screener）冻结适配（v1.1）

回测信号只是平台信号的一种。选股页的 `POST /api/screener/run_custom` 与 `/run_preset`（`backend/app/api/screener.py:483-574`）同样需要「同输入同配置 → 同结果」的证明。v1.1 复用同一套 `freeze_id`/`signal_sha256` 公式，只替换三要素的来源：

| 三要素 | `backtest_run`（v1） | `screener_preset`（v1.1） | `screener_custom`（v1.1） |
|---|---|---|---|
| `strategy_sha256` | `evidence["strategy"]["sha256"]` | `hash({meta, basic_filter, entry/exit signals, risk, backend, family_sha256, definitions_sha256})` | `hash({definitions_sha256, conditions})`（无条件代码） |
| `data_sha256` | `evidence["data"]["sha256"]` | `json_digest({"current": _fp_or_null(ctx.current), "history": _fp_or_null(ctx.history)})` | `json_digest({"enriched": _fp_or_null(df)})` |
| `config_sha256` | `evidence["config_sha256"]` | `json_digest({params, overrides, scoring, basic_filter, stop_loss})` | `json_digest({conditions, order_by, limit, pool})` |
| 信号行 | 从 `trades` 派生（§3.3） | `result.rows` 投影 `symbol/name/score`，再把 `result.entry_signal_hits` / `result.exit_signal_hits` 按 `symbol` 左连接为 `entry_signals/exit_signals`（取 `signals` 排序数组） | `safe.rows` 只投影 `symbol/name/score`（`score` 或 `name` 缺失写 `null`） |

> `StrategyDataContext.current/history` 允许为 `None`（`backend/app/strategy/engine.py:158-159`；日线 `history_bars <= 1` 时 `history` 明确为 `None`，`backend/app/services/screener.py:503-505`），因此筛选适配必须使用 `_fp_or_null(frame) = fingerprint_frame(frame) if frame is not None else None`，`None` 在 JSON 中落为 `null`。不得直接对 `None` 调用 `fingerprint_frame`（`evidence.py:69-89` 假定入参是 `pl.DataFrame`）；回测侧同样只记录非 `None` 的辅助帧（`evidence.py:455-457`）。

筛选使用独立的列集：`SCREENER_PRESET_COLUMNS = ("symbol", "name", "score", "entry_signals", "exit_signals")`、`SCREENER_CUSTOM_COLUMNS = ("symbol", "name", "score")`（缺失列写 `null`），不与回测的 `SIGNAL_COLUMNS` 混用；`signal.columns` 字段记录实际列集，`signal_sha256` 的 `columns` 维度因此可区分两类冻结。

> **不要误把 `*_hits` 当行字段**：`StrategyResult.rows` 来自 `_sanitize(df.to_dicts())`（`backend/app/strategy/engine.py:1191`），只含过滤后帧的列；`entry_signal_hits/exit_signal_hits` 是 `StrategyResult` 的**顶层字段**（`engine.py:222-232,1206-1207`），元素形如 `{"symbol": ..., "signals": [...]}`（`engine.py:1169`）。同理，`ScreenerService.run()` 的 `rows` 来自 `SELECT *`（`backend/app/services/screener.py:431,447`），列集随 enriched 表变化，必须显式投影到 `SCREENER_CUSTOM_COLUMNS` 后再计算 `signal_sha256`。

筛选行用 `canonical_screener_rows(rows, columns=SCREENER_*_COLUMNS)` 规范化（作为 `signal_sha256` 的 `rows`）；回测行仍用 `canonical_signal_rows`。两者共用 `signal_output_sha256`，差异只在 `columns`。

`family_sha256` 是本设计新增的命名：按 `StrategyEngine` 的家族加载规则（主文件 + 同目录 `_*.py`，`backend/app/strategy/engine.py:256-258`）对 `StrategyDef.file_path` 及其家族源码做流式 SHA-256；`definitions_sha256` 直接复用 `evidence.definition_versions(data_dir, strategy)`（`backend/app/backtest/evidence.py:385-395`）。两者均只读，不触发策略重载。

实现依据：

- `screener_preset` 用 `ScreenerService.build_strategy_context()`（`backend/app/services/screener.py:458-521`）拿到**实际要喂给引擎的** `current/history`，直接 `fingerprint_frame` 两份帧；再用同一个 `context` 调 `engine.run()`（`backend/app/strategy/engine.py:944-1000`），避免二次加载导致"冻结的输入"和"实际计算的输入"不是同一份。
- `screener_custom` 用 `ScreenerService._load_enriched_for_date()`（`backend/app/services/screener.py:117-135`）取帧并哈希，再调 `ScreenerService.run()`（`screener.py:389-421`）。
- 两者的快速失效仍看 `screener_work.hard_identity()`/`source_version()`（`backend/app/services/screener_work.py:25-44`）。

复现语义：

| 模式 | 复现执行 | 数据变化时 |
|---|---|---|
| `screener_preset` | 重建 `StrategyDataContext`（`backend/app/strategy/engine.py:152-167`）→ `engine.run` | 默认 `data_drift` 阻断；L2 归档可在 v1.2 支持 |
| `screener_custom` | `ScreenerService.run` 重算 | 默认 `data_drift` 阻断；从归档帧重算 SQL 不在 v1.1 |

**限制**：`screener_custom` 的条件是 SQL 字符串（`backend/app/api/screener.py:39`），v1.1 不实现"在归档帧上执行 SQL"；数据被覆盖后只能报告 `data_drift`，不能复现。该限制写入冻结记录 `limitations`。

## 4. 数据结构（JSON Schema）

### 4.1 `freeze.json`（冻结记录）

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "tickflow.signal-freeze-record.v1",
  "title": "SignalFreezeRecord",
  "type": "object",
  "additionalProperties": false,
  "required": [
    "schema_version", "freeze_id", "created_at", "source", "scope", "run_id",
    "strategy", "data", "config", "runtime", "signal", "reproduce", "integrity"
  ],
  "properties": {
    "schema_version": { "const": 1 },
    "freeze_id": { "type": "string", "pattern": "^[0-9a-f]{64}$" },
    "created_at": { "type": "string", "format": "date-time" },
    "source": { "type": "string", "enum": ["backtest_evidence", "screener_preset", "screener_custom"] },
    "scope": { "type": "string", "enum": ["daily_signals", "minute_signals", "screener_preset", "screener_custom", "monitor_signals", "custom"] },
    "run_id": { "type": ["string", "null"], "pattern": "^[0-9a-f]{10,32}$" },

    "strategy": {
      "type": "object",
      "required": ["sha256", "id", "backend", "definitions", "children"],
      "properties": {
        "sha256": { "type": "string", "pattern": "^[0-9a-f]{64}$" },
        "id": { "type": ["string", "null"] },
        "backend": { "type": "string" },
        "definitions": {
          "type": "object",
          "required": ["sha256", "files"],
          "properties": {
            "sha256": { "type": "string", "pattern": "^[0-9a-f]{64}$" },
            "files": { "type": "object", "additionalProperties": { "type": ["string", "null"] } }
          }
        },
        "children": { "type": "array" },
        "changed_during_run": { "type": "boolean" }
      }
    },

    "data": {
      "type": "object",
      "required": ["sha256", "asset_type", "daily_price_basis", "datasets"],
      "properties": {
        "sha256": { "type": "string", "pattern": "^[0-9a-f]{64}$" },
        "asset_type": { "type": "string" },
        "daily_price_basis": { "type": "string" },
        "origin": { "type": "string" },
        "datasets": {
          "type": "object",
          "additionalProperties": {
            "type": "object",
            "required": ["sha256"],
            "properties": {
              "sha256": { "type": "string", "pattern": "^[0-9a-f]{64}$" },
              "rows": { "type": ["integer", "null"] },
              "symbols": { "type": ["integer", "null"] },
              "start": { "type": ["string", "null"] },
              "end": { "type": ["string", "null"] },
              "fields": { "type": "object" },
              "snapshotId": { "type": ["string", "null"] }
            }
          }
        }
      }
    },

    "config": {
      "type": "object",
      "required": ["effective", "sha256"],
      "properties": {
        "effective": { "type": "object" },
        "sha256": { "type": "string", "pattern": "^[0-9a-f]{64}$" }
      }
    },

    "runtime": {
      "type": "object",
      "required": ["code_sha256"],
      "properties": {
        "application": { "type": "string" },
        "python": { "type": "string" },
        "polars": { "type": "string" },
        "numpy": { "type": "string" },
        "code_sha256": { "type": "string", "pattern": "^[0-9a-f]{64}$" },
        "code_files": { "type": "object", "additionalProperties": { "type": ["string", "null"] } }
      }
    },

    "signal": {
      "type": "object",
      "required": ["sha256", "row_count", "columns", "file", "source"],
      "properties": {
        "sha256": { "type": "string", "pattern": "^[0-9a-f]{64}$" },
        "row_count": { "type": "integer", "minimum": 0, "maximum": 50000 },
        "columns": { "type": "array", "items": { "type": "string" } },
        "file": { "const": "signals.json" },
        "source": { "type": "string", "enum": ["trades", "explicit", "screener_preset", "screener_custom"] }
      }
    },

    "audit": {
      "type": ["object", "null"],
      "description": "quant-signal-audit 结果摘要（可选）",
      "required": ["status", "source"],
      "properties": {
        "status": { "type": "string", "enum": ["clean", "flagged", "unavailable"] },
        "source": { "const": "quant-signal-audit" },
        "audit_sha256": { "type": ["string", "null"], "pattern": "^[0-9a-f]{64}$" },
        "audited": { "type": "integer" },
        "flag_count": { "type": "integer" },
        "by_type": { "type": "object", "additionalProperties": { "type": "integer" } },
        "flags": { "type": "array", "maxItems": 200, "items": { "type": "object" } },
        "report_date": { "type": ["string", "null"] }
      }
    },

    "inputs_archive": {
      "type": ["object", "null"],
      "properties": {
        "enabled": { "type": "boolean" },
        "files": {
          "type": "array",
          "items": {
            "type": "object",
            "required": ["name", "sha256", "format"],
            "properties": {
              "name": { "type": "string" },
              "sha256": { "type": "string", "pattern": "^[0-9a-f]{64}$" },
              "format": { "type": "string", "enum": ["polars-ipc-v1", "numpy-npz-v1"] },
              "bytes": { "type": "integer" }
            }
          }
        }
      }
    },

    "reproduce": {
      "type": "object",
      "required": ["command", "entry"],
      "properties": {
        "command": { "type": "string" },
        "entry": { "type": "string", "examples": ["app.backtest.signal_freeze.verify"] },
        "cwd": { "type": "string" }
      }
    },

    "integrity": {
      "type": "object",
      "required": ["record_sha256", "files"],
      "properties": {
        "record_sha256": { "type": "string", "pattern": "^[0-9a-f]{64}$" },
        "files": {
          "type": "array",
          "items": {
            "type": "object",
            "required": ["path", "sha256"],
            "properties": {
              "path": { "type": "string" },
              "sha256": { "type": "string", "pattern": "^[0-9a-f]{64}$" }
            }
          }
        }
      }
    }
  }
}
```

字段来源对照（全部复用 `evidence.py`，不新增采集点）：

| 冻结字段 | 来源 |
| --- | --- |
| `strategy.*` | `evidence["strategy"]`（`evidence.py:529-534`）与 `definition_versions`（`385-395`） |
| `data.*` | `evidence["data"]`（`evidence.py:542-546`；数据集指纹结构见 `fingerprint_matrix` `49-66` 与 `fingerprint_frame` `69-89`） |
| `config.*` | `evidence["config"]` / `evidence["config_sha256"]`（`evidence.py:540`） |
| `runtime.*` | `evidence["runtime"]`（`evidence.py:405-422`） |
| `run_id` | `evidence["run_id"]`（`evidence.py:537`） |

### 4.2 `signals.json`（信号输出快照）

```json
{
  "schema_version": 1,
  "freeze_id": "<64-hex>",
  "scope": "daily_signals",
  "columns": ["signal_date", "symbol", "side", "signal_id", "score", "price", "reason"],
  "rows": [
    ["2026-09-11", "600000", "buy", "涨停回踩", 87.5, 10.23, "signal"]
  ],
  "row_count": 1,
  "signal_sha256": "<64-hex>"
}
```

`rows` 是二维数组（列序固定），与 `snapshot.py:74-79` 同构：`allow_nan=False`、定分隔符、只含原始值。

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "SignalFreezeRows",
  "type": "object",
  "additionalProperties": false,
  "required": ["schema_version", "freeze_id", "scope", "columns", "rows", "row_count", "signal_sha256"],
  "properties": {
    "schema_version": {"const": 1},
    "freeze_id": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
    "scope": {"type": "string"},
    "columns": {"type": "array", "minItems": 1, "items": {"type": "string"}},
    "rows": {
      "type": "array",
      "maxItems": 50000,
      "items": {"type": "array", "items": {"type": ["string", "number", "null", "boolean", "array"],
                                            "items": {"type": "string"}}}
    },
    "row_count": {"type": "integer", "minimum": 0, "maximum": 50000},
    "signal_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"}
  }
}
```

### 4.3 `reproduce.jsonl`（复现历史，append-only）

每行一次校验结果：

```json
{"at":"2026-12-25T10:00:00Z","status":"identical","signal_sha256":"<hex>","expected_signal_sha256":"<hex>","data_sha256":"<hex>","runtime_match":true,"differences":{"missing":0,"extra":0,"changed":0},"audit":{"report_date":"2026-12-25","flag_count":0}}
```

固定字段（append-only，不允许改字段语义）：`at`、`status`（§3.4 枚举）、`signal_sha256`、`expected_signal_sha256`、`data_sha256`、`runtime_match`、`differences{missing,extra,changed}`、`audit{report_date,flag_count}`、`integrity{status,flags}`（§8.2）。

## 5. 快照存储

### 5.1 目录布局（`data_dir` 下，跟随 `settings.data_dir`，见 `backend/app/config.py:250`）

```text
<data_dir>/signal_freezes/
  index.jsonl                               # append-only 索引：{freeze_id, created_at, run_id, scope, signal_sha256, row_count}
  <freeze_id>/
    freeze.json                             # 第 4.1 节记录（含复现命令与 integrity）
    signals.json                            # 第 4.2 节信号输出快照
    reproduce.jsonl                         # 复现历史（append-only）
    inputs/                                 # 可选：仅 inputs_archive.enabled=true 时生成
      <dataset_name>.<sha256>.ipc           # 帧：Polars IPC（内容寻址）
      <dataset_name>.<sha256>.npz           # MarketDataMatrix：NumPy NPZ + identity 元数据
```

### 5.2 规则

- **目录名校验**：`freeze_id` 必须匹配 `^[0-9a-f]{64}$`，并像 `evidence.py:292-311` 一样做「resolve 后仍在根目录内」的越界与符号链接防护；非法 ID 抛 `signalFreeze.invalidId`。
- **原子落盘**：复用 `app.services.fs_utils.atomic_write_text`（`fs_utils.py:16`，`evidence.py:315` 已在使用）。`freeze.json` 先写临时文件再 `os.replace`，不在目标路径上直接写。
- **写入顺序**：先写 `signals.json`（内容寻址校验通过）→ 再写 `freeze.json`（引用 signals 的 sha256）→ 最后追加 `index.jsonl`。目录不是原子单位，但任一时刻 `freeze.json` 存在则其引用的 `signals.json` 一定已完整落盘；崩溃最多留下孤儿 `signals.json`，不影响读取。
- **索引**：`index.jsonl` 只是列表加速，**不是事实来源**；启动时若索引缺失/损坏，按目录扫描重建（只读，不改冻结记录）。追加索引时用同一把文件锁（`signal_freezes/.index.lock`），避免并发写交错。
- **记录自校验**：`integrity.record_sha256 = sha256(canonical_json(freeze 记录，且把 integrity.record_sha256 置为 null))`；读取时重算并比对，防止清单字段被事后编辑。
- **内容寻址幂等**：同一 `freeze_id` 已存在且 `integrity.record_sha256` 一致 → 直接返回既有记录（幂等）；不一致 → 拒绝覆盖并报 `signalFreeze.idCollision`（参考 `snapshot.py:30` 的「存在即跳过」与 `evidence.py:339-340` 的「已存在则拒绝」两种口径，此处选「同内容跳过、异内容报错」）。
- **读时完整性校验**：读取 `freeze.json` 后重算 `integrity.files[*].sha256`（`signals.json` 与可选 `inputs/*`）与 `signal.sha256`，不一致抛 `signalFreeze.integrityMismatch`（对应 `snapshot.py:51-52` 的读时复核）。
- **大小上限**：`freeze.json` 继承 `evidence.py:29` 的 4MB 上限；`signals.json` 超过 4MB 时拒绝并提示按 `scope` 分批冻结（`inputs_archive` 只归档输入，不减小输出体积）。
- **输入归档（可选）**：`inputs_archive.enabled=true` 时，帧按 Polars IPC 写为 `<dataset>.<sha256>.ipc`；`MarketDataMatrix` 的 numpy 数组（`backend/app/backtest/matrix.py:426-443`）按 `.npz` 写为 `<dataset>.<sha256>.npz`，并保存 `timestamp_labels/symbols/names` 元数据（`evidence.py:58` 的 identity）。两者都用流式 SHA-256（参考 `evidence.py:69-89` 的分块哈希方式）。**仅用于离线校验/审计留档**；「强制用归档输入重算」需要给回测入口注入矩阵，涉及修改 `strategy.py`，列为后续项（第 10 节）。
- **保留策略**：`signal_freezes/` 不做自动删除；提供 `python backend/scripts/signal_freeze_cli.py gc --older-than 180d` 的手动清理入口（默认 dry-run）。

## 6. 接口定义

### 6.1 新增模块：`backend/app/backtest/signal_freeze.py`

位置说明：v1 的冻结锚点是 `backtest/evidence.py` 的产物，放在 `app/backtest/` 下可避免跨层依赖；v1.1 的筛选逻辑若超过 250 行，建议拆出 `app/services/signal_freeze.py`，`backtest/signal_freeze.py` 只保留兼容导出（不改变对外契约）。

```python
SIGNAL_FREEZE_SCHEMA_VERSION = 1
SIGNAL_COLUMNS = ("signal_date", "symbol", "side", "signal_id", "score", "price", "reason")
SCREENER_PRESET_COLUMNS = ("symbol", "name", "score", "entry_signals", "exit_signals")
SCREENER_CUSTOM_COLUMNS = ("symbol", "name", "score")

def canonical_signal_rows(signals: Sequence[Mapping] | pl.DataFrame) -> list[list]:
    """规范化信号行（排序、去重、截断日期、round4、NaN->None）。"""

def canonical_screener_rows(rows: Sequence[Mapping], *, columns: Sequence[str]) -> list[list]:
    """筛选行规范化：按 columns 投影、symbol 大写去空白、数值 round4、按 (symbol, 整行 JSON) 排序。"""

def signal_rows_from_trades(trades: Sequence[Mapping], *, scope: str = "daily_signals") -> list[dict]:
    """从回测 trades 派生信号行（字段见 3.3 表）。"""

def preset_signal_rows(result) -> list[dict]:
    """筛选预设：rows 投影 symbol/name/score，并按顶层 entry/exit_signal_hits 合并 signals。"""

def project_screener_rows(rows: Sequence[Mapping], columns: Sequence[str]) -> list[dict]:
    """筛选自定义：把 SELECT * 的 rows 投影到 columns，缺失列写 None。"""

def signal_output_sha256(rows: Sequence[Sequence], *, source: str, scope: str,
                         columns: Sequence[str] = SIGNAL_COLUMNS) -> str:
    """第 3.2 节的 signal_sha256；筛选冻结必须显式传 SCREENER_*_COLUMNS。"""

def compute_freeze_id(*, source: str, scope: str, strategy_sha256: str,
                      data_sha256: str, config_sha256: str) -> str:
    """第 3.2 节的 freeze_id。"""

@dataclass(frozen=True)
class FreezeAnchor:
    """三要素的运行时容器：回测来自 evidence，筛选来自 context/服务。"""
    strategy_sha256: str
    data_sha256: str
    config_sha256: str
    strategy: dict
    data: dict
    config: dict
    runtime: dict

def build_freeze_record(*, anchor: FreezeAnchor, signals: Sequence[Mapping], scope: str,
                        source: str, run_id: str | None = None, audit: dict | None = None
                        ) -> tuple[dict, list[list]]:
    """由 anchor + signals 生成 (freeze_record, canonical_rows)；不写盘。
    回测模式用 evidence_anchor(evidence) 构造 anchor；筛选模式用 context_anchor(...) 构造。"""

def evidence_anchor(evidence: dict) -> FreezeAnchor:
    """把 evidence 的 data/strategy/config/runtime 映射为 anchor（不新增采集点）。"""

def context_anchor(*, strategy, family_sha256: str, definitions: dict, effective_config: dict,
                   frames: dict[str, object], runtime: dict) -> FreezeAnchor:
    """用指纹帧（fingerprint_frame）与策略家族/定义哈希构造筛选模式的 anchor。"""

def save_signal_freeze(data_dir: Path, record: dict, rows: Sequence[Sequence]) -> Path:
    """原子写 <data_dir>/signal_freezes/<freeze_id>/{freeze.json,signals.json} 并追加 index.jsonl。"""

def load_signal_freeze(data_dir: Path, freeze_id: str) -> dict:
    """读 freeze.json + 完整性校验（含 signals.json 的 sha256 复核）。"""

def list_signal_freezes(data_dir: Path, *, limit: int = 50, offset: int = 0) -> list[dict]:
    """读 index.jsonl（倒序）。"""

def diff_signal_rows(expected: Sequence[Sequence], actual: Sequence[Sequence]) -> dict:
    """按 (signal_date, symbol, side, signal_id) 对齐，返回 missing/extra/changed 与示例（容差同 evidence.py:107-112）。"""

def reproduce_command(freeze_id: str, *, data_dir: Path) -> str:
    """返回一键复现命令，如：
    cd backend && uv run python scripts/signal_freeze_cli.py verify <freeze_id> --data-dir <data_dir>
    """

def verify_signal_freeze(data_dir: Path, freeze_id: str, *, rerun: Callable[[dict], tuple[dict, list[dict]]],
                         with_audit: bool = False) -> dict:
    """复算并比对（第 3.4 节），追加 reproduce.jsonl，返回 {status, signal_match, data_match,
    config_match, code_match, runtime_match, differences, audit}。"""
```

### 6.2 新增路由：`backend/app/api/signal_freeze.py`（prefix `/api/signal-freeze`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/api/signal-freeze` | 建冻结。Body：`{source, runId?, scope?, strategyId?, conditions?, pool?, params?, overrides?, signals?}`；支持 `Idempotency-Key` 头。成功 201（新建）/ 200（同 `freeze_id` 已存在）。 |
| `GET` | `/api/signal-freeze` | 列表（`limit`/`offset`）。 |
| `GET` | `/api/signal-freeze/{freeze_id}` | 读取 `freeze.json`（含 `reproduce.command`）。 |
| `GET` | `/api/signal-freeze/{freeze_id}/command` | 仅返回 `{command, cliArgs}`。 |
| `POST` | `/api/signal-freeze/{freeze_id}/verify` | 复算比对（复用现有回测 worker，见 6.3）；body `{withAudit?: bool}`；返回第 3.4 节判定。 |
| `DELETE` | `/api/signal-freeze/{freeze_id}` | 仅当查询参数 `confirm=true` 时允许；默认禁用（避免误删留档）。 |

校验规则：

- `source=backtest_evidence` 时 `runId` 必填，`signals` 缺省时从 `trades` 派生（§3.3）；
- `source=screener_preset` 时 `strategyId` 必填，`runId` 必须为 `null`；
- `source=screener_custom` 时 `conditions` 必填，`runId=null`；
- `pool` 排序去重后参与 `config_sha256`（避免顺序造成假差异），最多 10,000 只；
- 递归拒绝 `api_key/secret/token/password/authorization` 字段（与 `evidence.definition_versions` 的"不读密钥"原则一致，`evidence.py:386`）。

`POST /api/signal-freeze` 的幂等行为（借鉴 `manual_order_idempotency.py:17-57`，改用文件锁 `signal_freezes/.idem/<key>.json`，不建 DB 表）：

- 头缺失 → 直接执行；
- key 需匹配 `[A-Za-z0-9_-]{16,100}`（同 `manual_order_idempotency.py:24`）；
- `sha256(canonical_json({route, key, body}))` 作为请求摘要：
  - 同 key 同摘要且已有响应 → 重放原响应（200）；
  - 同 key 同摘要但未完成 → 409 `signalFreeze.pending`；
  - 同 key 不同摘要 → 409 `signalFreeze.conflict`；
- 预留不因异常/崩溃释放（同 `manual_order_idempotency.py:45-46`）。

### 6.3 复算入口（复用现有 worker，不改现有文件）

`verify` 重建 `StrategyBacktestConfig`（dataclass 字段见 `backend/app/backtest/strategy.py:634-664`），调用与 `POST /api/backtest/strategy/run` 相同的执行路径：

```python
# api/backtest.py:454-460 的既有模式
from app.backtest.worker import make_worker_task, run_worker_task
task = make_worker_task("backtest", settings.data_dir, cfg)
result = run_worker_task(task)      # result.evidence 由 run_with_evidence 产出（strategy.py:1288-1320）
```

**重建规则（必须按字段白名单，不能直接 `StrategyBacktestConfig(**effective)`）**：

- `freeze.config.effective` 来自 `run_with_evidence` 的 `result.config`（`strategy.py:1308-1312`），后者由 `StrategyBacktestService._config_to_dict` 生成（`strategy.py:3010-3047`），比 dataclass **多出** `score_min` / `score_max` / `timing_mode` 三个派生字段（`strategy.py:3011-3014,3022-3023,3027-3031`），直接展开会抛 `TypeError`；
- 重建时按 `dataclasses.fields(StrategyBacktestConfig)` 过滤，`start/end` 由 ISO 字符串还原为 `date`，再合并请求级 `overrides`（`effective` 原样带出；键序不影响 `config_sha256`，因为 `json_digest` 用 `sort_keys=True`，`evidence.py:32-35`）；
- `effective["params"]` 已被 `_normalize_params` 归一化（`strategy.py:1310`），重建后再次归一化应是幂等的；签名对比统一以 `json_digest(StrategyBacktestService._config_to_dict(cfg) 且 params 归一化后的副本)` 为准。

- 复算前的预检：把重建的 `cfg` 按上述规则序列化（`StrategyBacktestService._config_to_dict(cfg)`）后与 `freeze.config.effective` 比对（`config_sha256`），不一致直接 `config_diff`，不启动重算；
- 复算前按 `evidence.finish` 的同一结构（`id/backend/meta/definitions/children`，`evidence.py:529-534`）重建并重算 `strategy.sha256`，与 `freeze.strategy.sha256` 比对；不一致直接 `code_diff`（`definition_versions` 只覆盖文件内容，meta/children 变化也计入）；
- 若冻结记录的 `strategy.changed_during_run=true`（采集期间定义发生漂移，`evidence.py:526-533`），直接判 `code_diff`，不重跑；
- `runtime_version`（`evidence.py:405-422`）不一致**不阻断**重跑，只把 `runtime_match` 置为 `false`（对应 `identical_runtime_diff`）；只有策略/定义目录不一致才按 `code_diff` 阻断；
- 复算后：`data_sha256` 比对 → `data_drift`；信号行比对 → `signal_diff` / `identical*`；
- 复算产生新的 evidence（`backtest_runs/<new_run_id>.json`），**不覆盖**原冻结记录；只往 `reproduce.jsonl` 追加一行。

### 6.3b 筛选信号的复算入口（v1.1）

```python
# screener_preset：重建上下文后直接跑引擎（engine.py:152-167, 944-1000）
ctx = svc.build_strategy_context(engine, as_of, [strategy_id], timeframe=timeframe,
                                 params_map={strategy_id: params},
                                 overrides_map={strategy_id: overrides})
# 预检已在前面用 content hash 完成；这里只断言上下文帧的指纹与冻结记录一致
assert _fp_or_null(ctx.current)["sha256"] == freeze["data"]["datasets"]["current"]["sha256"]
result = engine.run(strategy_id, ctx, pool=pool, params=params, overrides=overrides)
rows = preset_signal_rows(result)  # rows 投影 symbol/name/score，并按顶层 hits 合并 entry_signals/exit_signals
```

```python
# screener_custom：服务内部读当前库（screener.py:389-421）
safe = svc.run(as_of=as_of, conditions=conditions, order_by=order_by, limit=limit, pool=pool)
rows = project_screener_rows(safe.rows, SCREENER_CUSTOM_COLUMNS)
```

- 预检顺序：`hard_identity` → `source_version`（含 `daily_health.assert_usable`，`screener_work.py:36-44`）→ 数据/配置/策略哈希 → 执行；
- `preset_signal_rows()` / `project_screener_rows()` 是 `signal_freeze.py` 内的**新适配器**，只读 `StrategyResult` / `ScreenerResult`，不改引擎与服务；
- `screener_custom` 在数据变化时直接 `data_drift`，不进入执行（因为归档帧 SQL 求值不在 v1.1）；
- 复算报告与回测共用 `reproduce.jsonl` 结构与判定枚举。

### 6.4 新增 CLI：`backend/scripts/signal_freeze_cli.py`

```text
cd backend
uv run python scripts/signal_freeze_cli.py show    <freeze_id> --data-dir <dir>
uv run python scripts/signal_freeze_cli.py verify  <freeze_id> --data-dir <dir> [--with-audit]
uv run python scripts/signal_freeze_cli.py command <freeze_id> --data-dir <dir>
uv run python scripts/signal_freeze_cli.py gc      --data-dir <dir> --older-than 180d [--apply]
```

退出码：`0` = `identical` / `identical_runtime_diff`；`2` = `signal_diff` / `data_drift` / `config_diff` / `code_diff`；`3` = `error`（与 `audit_report.py:130` 的「有红旗=1、干净=0」语义衔接但取值域不同，避免混淆）。

脚本在 `backend/` 目录下运行（`app` 包可导入）；若从仓库根目录运行，脚本内部需把 `Path(__file__).parents[1]` 插入 `sys.path`（既有做法见 `backend/scripts/probe_tickflow_pro.py:230-231`）。

HTTP 等价示例（服务默认端口 3018，见 `docs/deployment.md:87`）：

```bash
curl -X POST http://127.0.0.1:3018/api/signal-freeze \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: freeze-20261224-momentum" \
  -d '{"source":"backtest_evidence","runId":"012345abcd","scope":"daily_signals"}'

curl -X POST http://127.0.0.1:3018/api/signal-freeze/<freeze_id>/verify \
  -H "Content-Type: application/json" \
  -d '{"withAudit":true}'
```

## 7. 一键复现流程（verify 详细步骤）

```text
1) load_signal_freeze(data_dir, freeze_id)        # 校验 ID、校验 integrity
2) 重建 cfg = StrategyBacktestConfig(**{k: v for k, v in freeze.config.effective.items()
          if k in {f.name for f in dataclasses.fields(StrategyBacktestConfig)}})
   # 必须剔除 StrategyBacktestService._config_to_dict 多出的 score_min/score_max/timing_mode（strategy.py:3010-3047）
   # start/end 再由 ISO 字符串还原为 date；params 再次 _normalize_params
3) 预检 code：重新计算 definition_versions / runtime_version → 对比 freeze.strategy / freeze.runtime
   # definition 不一致=code_diff 阻断；runtime 不一致仅置 runtime_match=false
4) 预检 config：config_sha256 = json_digest(StrategyBacktestService._config_to_dict(cfg))
   # 其中 cfg.params 已按第 2 步归一化；对比 freeze.config.sha256
5) 重跑：run_worker_task(make_worker_task("backtest", data_dir, cfg))
6) 取 result.evidence + result.trades
   - 对比 evidence.data.sha256 ↔ freeze.data.sha256
   - signal_rows_from_trades(result.trades) → signal_output_sha256 → 对比 freeze.signal.sha256
7) 可选：--with-audit 调外部 quant-signal-audit（第 8 节）
8) 写 reproduce.jsonl，返回判定与差异明细
```

- 若第 2 步重建失败（例如策略已被删除、`config.effective` 缺字段）→ `error`，不重算。
- 若用户只想看「当时冻结了什么」，用 `show` / `GET /api/signal-freeze/{id}`，不触发复算。
- 复算耗时与一次正式回测相同（走同一个 worker）。

## 8. 与现有 quant-signal-audit 的对接点

### 8.1 外部审计事实与 4 个对接点

现状事实（外部技能，位于 `D:\hermes\.hermes\skills\finance\quant-signal-audit\`，**不在本仓库内**）：

- 数据层自检：三级（day/30min/5min）末日 `[:10]` 一致 + 收复盘价误差 `<0.011`（`SKILL.md:30-50`）。
- 算法层 5 类红旗：`DATA_MISMATCH / BI_STALE / NOISE / DIVERGE / ALGO_INCONSISTENT`（`SKILL.md:62-68`；`scripts/audit_report.py:6-11`）；另有 `ALGO_NOBI`、`DATA_***`（`audit_report.py:50,57`）。
- 阈值：`STALE_BARS = {day:5, 30min:10, 5min:20}`、`NOISE_AMP = {day:2.0, 30min:1.0, 5min:1.5}`、`SLIDE_N = 20`（`audit_report.py:27-29`）。
- 输出：`audit_result_YYYY-MM-DD.json`，字段 `{date, audited, flag_count, by_type, flags}`（`audit_report.py:125-128`）；退出码 1 = 有红旗、0 = 干净（`130`）。
- 其脚本依赖同目录的 `chanlun_v2` / `data_client`（`audit_report.py:21-22`），本平台**不 vendoring**，只按契约消费其输出。

对接点（4 个）：

1. **冻结记录携带审计摘要（只读旁路）**：`POST /api/signal-freeze` / CLI 可传入 `audit`（即 `audit_result_YYYY-MM-DD.json` 内容）；`build_freeze_record` 写入 `audit = {source:"quant-signal-audit", audit_sha256, audited, flag_count, by_type, flags(≤200 条), report_date}`。`audit_sha256 = sha256(canonical_json(audit_doc))` 用于发现报告被事后改动。无 audit 时该字段为 `null`，不阻塞冻结。
2. **复现判定的旗标联动**：`verify` 报告中带上 `audit` 摘要；判定规则在 `data_drift` 时额外检查 audit 是否含 `DATA_***` / `DATA_MISMATCH`，命中则在 `differences.notes` 注明「与审计数据层红旗一致」。**算法层红旗（BI_STALE/NOISE/DIVERGE/ALGO_INCONSISTENT）不改写 `identical` 判定**——冻结回答「可复现」，审计回答「可信」，两者互不替代（对应 `SKILL.md:126-127` 的分工说明）。
3. **数据指纹 ↔ 末日对齐（受限于审计输出）**：`audit_result_*.json` 只落 `date/audited/flag_count/by_type/flags`（`audit_report.py:125-128`），**不落** `audit_stock()` 内部的 `levels`（`audit_report.py:64-66` 只在内存中）。因此 v1 只能做旗标级关联：当 audit 含 `DATA_MISMATCH` 且其 `code/symbol` 落在冻结数据集覆盖范围内时，把 `data.datasets[*].end`（`evidence.py:87-88`）与旗标 `msg` 中可解析的日期并列展示；若 audit 报了 `DATA_MISMATCH` 而冻结 `data_sha256` 未变，提示「审计数据源与回测本地快照可能不是同一份数据」。结构化 `levels` 对照需要扩展外部脚本输出，v1 不做。
4. **CLI 桥接**：`signal_freeze_cli.py verify --with-audit` 以子进程方式调 `audit_report.py`（路径可由环境变量 `QUANT_SIGNAL_AUDIT_SCRIPT` 指定，默认 `D:/hermes/.hermes/skills/finance/quant-signal-audit/scripts/audit_report.py`），只读取最终的 `audit_result_*.json` 与退出码；**不 import 其内部模块**，审计脚本缺失/失败时在报告里标记 `audit.status="unavailable"`，不影响冻结判定本身。

### 8.2 平台内部数据完整性预检（与外部审计并行）

外部审计回答"信号可不可信"，但冻结/复现还需要回答"这份数据现在能不能算"。后者用平台内部的 `IntegrityIssue.kind`（5 类）+ `recompute`：

| `kind` | 定义处 | 冻结动作 | 复现动作 |
|---|---|---|---|
| `snapshot` | `backend/app/services/data_integrity.py:66` | 阻断（盘中快照未定版） | `blocked: integrity:snapshot` |
| `missing` | 同上 | 阻断 | `blocked: integrity:missing` |
| `corrupt` | 同上 | 阻断 | `blocked: integrity:corrupt` |
| `invalid` | 同上 | 阻断 | `blocked: integrity:invalid` |
| `unconfirmed` | 同上 | 阻断（需人工确认） | `blocked: integrity:unconfirmed` |
| `recompute` | `backend/app/services/integrity_check.py:90` | 阻断（依赖指标待重算） | `blocked: integrity:recompute` |

预检算法：

```python
daily_health.assert_usable(root, asset_type, end=as_of)   # daily_health.py:177-191
flags = []
for e in daily_health.snapshot(root)["entries"]:           # daily_health.py:55-63
    if e["day"] <= as_of.isoformat() and (e["asset_type"] == asset_type or e["asset_type"] == "index"):
        flags.append({"kind": e["kind"], "day": e["day"], "reason": e.get("reason")})
report = integrity_check.latest_report(root)               # integrity_check.py:29-36
for issue in (report or {}).get("issues", []):
    if issue["day"] <= as_of.isoformat():
        flags.append({"kind": issue["kind"], "day": issue["day"], "reason": issue.get("reason")})
```

**关键细节**：`daily_health._issue_entries()` 会跳过 `unconfirmed`（`backend/app/services/daily_health.py:96-97`），所以只查 `daily_health` 会漏掉这一类；必须同时读自检报告。冻结记录 `audit` 里同时保存外部摘要与内部 `flags`/`by_type`，并在 `reproduce.jsonl` 中记录当次预检结果。

### 8.3 与告警/事件系统的关联（v1 不改现有文件）

现有告警事件在 `backend/app/strategy/monitor.py:1153-1171` 组装，落盘在 `backend/app/services/alert_store.py:38-50`（`user_data/alerts.jsonl`），字段含 `rule_id/strategy_id/symbol/ts`。

- **v1**：冻结记录里已有 `strategy.id` 与 `scope`；UI 用 `strategy_id + ts + symbol` 关联最近的冻结记录，**不修改**告警 schema。
- **v2（可选）**：在事件字典新增 `signal_hash`/`freeze_status` 两个字段（需改 `monitor.py` 与写入点 `backend/app/services/quote_service.py:1566-1569`），本文只预留字段名，不在本次实施。
- **原则**：告警是"触发"，冻结是"证据"；两者通过 `strategy_id + as_of` 关联，不把冻结哈希写进告警正文，避免告警体积与格式变更。

## 9. 改动边界：不动什么、新增什么

### 9.1 明确不动的现有模块（本次设计不触碰）

| 文件 | 不动理由 |
| --- | --- |
| `backend/app/backtest/evidence.py` | 只消费其产出（`load_evidence` / `evidence` 字段），不改 `EvidenceRecorder`、`finish`、`save_evidence` |
| `backend/app/backtest/engine.py`、`strategy.py`、`matrix.py`、`worker.py` | 回测语义与矩阵不变；复算走既有 `run_worker_task` 入口（`api/backtest.py:454-460` 的同一路径） |
| `backend/app/api/backtest.py` | 不新增字段、不改 `POST /api/backtest/strategy/run` 与 `/evidence` 路由（`480-486`） |
| `backend/app/strategy/*`（`custom_signals.py`、`monitor.py`、`paper.py`、`scoring.py` 等） | 信号/策略定义与执行逻辑不变 |
| `backend/app/services/fs_utils.py` | 只复用 `atomic_write_text`（`fs_utils.py:16`） |
| `frontend/**` | 本设计不涉及前端改动 |
| `data/backtest_runs/*.json` | 不迁移、不改 schema；`data/signal_freezes/` 为并列新目录 |
| `backend/app/api/screener.py`、`backend/app/services/screener.py` | v1.1 只读调用 `run/build_strategy_context`，不新增字段、不改现有响应 |
| `backend/app/strategy/engine.py` | 只读调用 `run/get/has` 与 `StrategyDataContext`，不改引擎逻辑 |
| `backend/app/services/screener_work.py` | 只读调用 `hard_identity/source_version/digest` |
| `backend/app/services/daily_health.py`、`integrity_check.py`、`data_integrity.py` | 只读调用，红旗取值域不变 |
| `backend/app/enriched_generation.py`、`definitions.py` | 只读调用，数据代次/定义目录逻辑不变 |
| `backend/app/services/alert_store.py`、`backend/app/strategy/monitor.py` | v1 不改；告警侧只做关联查询（§8.3） |
| `backend/app/main.py` | **不修改**。HTTP 路由通过 `backend/app/custom/signal_freeze.py` 的扩展自动发现挂载（`backend/app/extensions/loader.py:24-64`），零接线 |

### 9.2 新增文件（全部为新文件）

| 新文件 | 作用 | 预估行数 |
| --- | --- | ---: |
| `backend/app/backtest/signal_freeze.py` | 核心：规范化、`freeze_id`/`signal_sha256`、`build/save/load/list`、`diff`、`verify`、`reproduce_command` | 680 |
| `backend/app/api/signal_freeze.py` | FastAPI 路由（第 6.2 节）+ `Idempotency-Key` 文件锁实现 | 180 |
| `backend/app/custom/signal_freeze.py` | 扩展入口：`EXTENSION_ID="signal-freeze"` + `setup(registrar)` + `include_router` | 40 |
| `backend/scripts/signal_freeze_cli.py` | CLI：`show/verify/command/gc`（第 6.4 节） | 150 |
| `backend/tests/backtest/test_signal_freeze.py` | 单测（第 10 节验收用例） | 500 |
| `docs/signal_freeze_design.md` | 本文档 | — |
| `docs/quantdinger_port_assessment.md` | 评估报告 | — |

### 9.3 运行时数据（新增目录，不改现有数据）

- `<data_dir>/signal_freezes/`：见第 5.1 节。**不修改** `<data_dir>/backtest_runs/` 下的证据文件。

## 10. 落地分期与验收

### 10.1 分期与估算依据

估算口径（本模块以契约/IO/编排为主，采用 80 行/人日；评估报告 W1-W7 的移植代码用 70 行/人日）：

- 生产代码 **80 行/人日**（本模块以契约/IO/编排为主）；
- REST 路由 **0.25 人日/个**、CLI 子命令 **0.25 人日/个**；
- 集成点 **0.5 人日/个**（对接 `evidence`、worker、`definition_versions`、`daily_health`）；
- 测试 **0.30 ×（生产 + 接口 + 集成）**；
- 文档 **1.5 人日**；整体 ±20%。

#### v1：回测信号冻结（最小可用）

| 阶段 | 内容 | 依据 | 人日 |
| --- | --- | --- | ---: |
| P1 | 规范化 + `freeze_id`/`signal_sha256` + 记录构建 | 320 行 / 80 | 4.0 |
| P1 | 存储/读取/完整性校验 + `Idempotency-Key` 文件锁 | 200 行 / 80 | 2.5 |
| P2 | 复现 + 差异 + `reproduce_command` | 160 行 / 80 | 2.0 |
| P2 | 集成点 4 个 × 0.5 | — | 2.0 |
| P3 | 路由 6 个 × 0.25 + 路由代码 180 行 / 80 | — | 3.8 |
| P3 | 扩展入口（`custom/signal_freeze.py`） | 40 行 + 契约核对 | 0.5 |
| P4 | CLI 4 个子命令 × 0.25 + 150 行 / 80 | — | 2.9 |
| P4 | `quant-signal-audit` 子进程桥接 | 90 行 / 80 | 1.1 |
| — | 测试（约 500 行） | 0.30 × 18.8 | 5.6 |
| — | 文档/验收 | — | 1.5 |
| **小计** | | | **约 26** |

#### v1.1：筛选信号冻结（增量）

| 内容 | 依据 | 人日 |
| --- | --- | ---: |
| `screener_preset/screener_custom` 的三要素采集 + 复现路径 | 250 行 / 80 | 3.1 |
| 路由扩展 2 个 × 0.25 + 校验代码 120 行 / 80 | — | 2.0 |
| 测试（约 150 行） | 0.30 × 5.1 | 1.5 |
| 文档 | — | 0.5 |
| **小计** | | **约 7** |

#### v1.2：输入归档与 GC（增量）

| 内容 | 依据 | 人日 |
| --- | --- | ---: |
| 输入归档（帧 IPC / 矩阵 NPZ）+ 读时校验 | 250 行 / 80 | 3.1 |
| GC/配额/保留策略 | 120 行 / 80 | 1.5 |
| 测试（约 150 行） | 0.30 × 4.6 | 1.4 |
| 文档 | — | 0.5 |
| **小计** | | **约 7** |

**总估算：v1 约 26 人日；v1.1 约 33 人日；v1.2 约 40 人日（±20%）**。若按评估报告的 70 行/人日折算，三档约 28/35/42 人日；推荐值取 26/33/40（契约/IO 为主的模块按 80 行/人日更贴近实际）。评估报告 §12 的"信号冻结 26～40 人日"即引用本表；不含"从归档矩阵强制重算回测"（需给 `strategy.py` 增加只读矩阵注入，另立变更）。

### 10.2 验收用例（后续实现时落地为 `test_signal_freeze.py`）

1. 同一 `evidence` + 同一信号 → 两次 `build_freeze_record` 得同一 `freeze_id` 与 `signal_sha256`。
2. 行序打乱 / 列顺序不同但值相同 → 规范化后同一 `signal_sha256`。
3. 任一数据点变化 → `evidence.data.sha256` 变 → `freeze_id` 变；用旧冻结 `verify` 返回 `data_drift`，不得返回 `identical`。
4. 策略文件或 `custom_factors / custom_signals / position_policies` 任一文件变化 → `strategy.sha256` 变 → `code_diff`。
5. 配置字段（如 `slippage_bps`）变化 → `config_sha256` 变 → `config_diff`。
6. 信号 1 行 `score` 变化超过 `round4` → `signal_sha256` 变 → `signal_diff` 且 `differences.changed = 1`。
7. 并发写同一 `freeze_id` → 只保留一份、无临时文件残留（参考平台既有并发写断言 `backend/tests/backtest/test_evidence.py:346-360`）。
8. 非法 `freeze_id`（`../`、非 64 位 hex）→ `signalFreeze.invalidId`；`signals.json` 被改 → `signalFreeze.integrityMismatch`。
9. `Idempotency-Key`：同 key 同 body 重放 200；同 key 异 body → 409 `signalFreeze.conflict`；进行中 → 409 `signalFreeze.pending`。
10. `run_id` 无对应 evidence → 404；`audit` 缺失不阻塞；`audit` 存在时 `audit_sha256` 正确写入。
11. `quant-signal-audit` 脚本不可用 → `audit.status="unavailable"`，冻结与 verify 判定仍正常。
12. 未改动的现有文件在 diff 中为空（`evidence.py`、`api/backtest.py`、`engine.py`、`strategy.py`、`matrix.py`、`worker.py`、`frontend/**`）。

## 11. 局限与风险（必须随报告声明）

- **指纹不是备份**：`freeze.json` 不含全量行情（沿用 `evidence.py:561`）。默认 `inputs_archive.enabled=false` 时，数据被上游修订后只能报告 `data_drift`，不能凭空还原旧数据。
- **强制「用归档输入重算」需要引擎入口**：当前回测入口没有「从归档矩阵加载」的公开注入点（唯一相近的 `market_data_override` 是 `prepare_matrix_optimization` 的优化器用途，`strategy.py:1016-1029`）。若要封闭「同输入强制复算」，需另立变更给回测入口增加只读矩阵注入；本设计不包含。
- **浮点与舍入**：`signal_sha256` 依赖 `round(4)` 的固定口径；策略若产出对末位敏感的分值，跨平台（x86/ARM、不同 NumPy 版本）可能仍出现 `signal_diff`——这正是 `runtime_match` 单列的原因。
- **策略/信号定义变化**：`definition_versions` 覆盖整个 `custom_factors / custom_signals / position_policies` 目录（`evidence.py:390-394`），即使未引用的定义改动也会改变 `strategy.sha256` 并导致 `code_diff`；这是有意的保守口径，需在 UI/报告中说明。
- **无文件策略**：`definition_versions` 仅在 `strategy.file_path` 非空时哈希策略源码（`evidence.py:388-389`）；若策略是运行时注册、没有文件路径，`strategy_sha256` 只能覆盖 `meta/children/definitions`，应在冻结记录的 `limitations` 中显式标注，不能宣称覆盖了源码。
- **信号来源**：默认从 `trades` 派生，只覆盖「已成交」的信号；未成交的候选信号不在其中。若需覆盖全部触发信号，调用方应直接传 `signals`（`source="explicit"`），并在 `scope` 中区分。
- **外部审计非本仓库**：`quant-signal-audit` 的路径与脚本不在本仓库版本控制内，桥接失败只能降级报告，不能阻塞冻结。
- **筛选信号口径（v1.1）**：`screener_*` 的 `rows` 是"选中的股票"而非"买卖指令"；`signal_sha256` 对筛选而言是"选股结果指纹"，不能与回测的"成交信号"混用。两者用 `source`/`scope` 区分。
- **筛选自定义条件不可归档重算（v1.1）**：条件为 SQL 字符串（`backend/app/api/screener.py:39`），v1.1 不实现"在归档帧上执行 SQL"；数据变化时只能 `data_drift`。
- **外部审计与本地快照可能不同源**：若 `audit` 报 `DATA_MISMATCH` 而 `data_sha256` 未变，说明审计数据源与回测本地快照不是同一份数据；报告并列展示，不互相覆盖。
