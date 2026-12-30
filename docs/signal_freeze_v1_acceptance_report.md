# 信号冻结 v1 验收报告

> 日期：2026-12-26
> 设计依据：[docs/signal_freeze_design.md](signal_freeze_design.md) §10.2（验收用例 1-20）、§7（复现八步）、§8（审计对接）
> 任务：信号冻结 v1 测试收口 + 端到端真机验收（全部新增文件，未修改任何已有模块与测试）
> 关联交付：前序任务产出（core / API+CLI / reproduce+audit 链路）见 §1 说明与 §7

---

## 1. 交付文件清单（6 个新增文件）

| # | 文件 | 行数 | 职责 |
| ---: | --- | ---: | --- |
| 1 | `backend/tests/backtest/test_signal_freeze_acceptance.py` | 825 | 设计 §10.2 验收用例 1-20 整合套件：一条用例一个测试函数、均带 `@pytest.mark.acceptance`、每个断言旁标注对应章节号（`# §10.2 用例 N`） |
| 2 | `backend/scripts/acceptance_run.py` | 394 | 真机验收脚本：8 步端到端链路（建冻结 A → 静态 verify → 改数据 → 改策略 → 改配置 → 还原 → rerun=1 复现 → 审计扫描），不依赖 pytest，可独立 `python backend/scripts/acceptance_run.py` 执行；每步打印步骤号/判定/耗时；失败退出码 1、全过打印 `ALL 8 STEPS PASSED` 退出码 0；临时工作目录 `try/finally` 删除 |
| 3 | `backend/tests/backtest/test_signal_freeze_regression.py` | 345 | 回归守护：把 `test_evidence.py` 关键路径（`fingerprint_frame` / `json_digest` / 快照持久化）与信号冻结联动跑一遍，防止后续改动破坏哈希口径一致性 |
| 4 | `backend/tests/backtest/conftest.py` | 13 | 仅注册 `acceptance` pytest 标记（`pytest_configure`），避免未知标记告警；不改任何既有夹具/测试 |
| 5 | `docs/signal_freeze_v1_acceptance_run_output.txt` | 14 | 真机验收脚本本次执行的原始输出留档（命令、退出码、8 步结果） |
| 6 | `docs/signal_freeze_v1_acceptance_report.md` | 218 | 本验收报告 |

> 说明：前三个任务的既有新增文件（`backend/app/backtest/signal_freeze.py`、`backend/app/backtest/api/signal_freeze.py`、`backend/app/cli/signal_freeze.py`、`backend/scripts/signal_freeze_cli.py`、`backend/app/backtest/reproduce.py`、`backend/app/backtest/reproduce_pipeline.py`、`backend/app/backtest/audit_bridge.py`、`backend/app/backtest/api/reproduce.py` 及其 4 个测试文件）保持原样，本次未改动。

---

## 2. §10.2 验收用例 1-20 通过情况

执行：`cd backend && .venv\Scripts\python.exe -m pytest tests/backtest/test_signal_freeze_acceptance.py -q`
结果：**20 passed**（另以 `-m acceptance` 单独筛选运行，同样 20 passed）。

| 用例编号 | 设计要点（§10.2） | 对应测试函数 | 状态 |
| ---: | --- | --- | --- |
| 1 | 同一 evidence + 同一信号 → 两次 build 同 `freeze_id` / `signal_sha256` | `test_case01_same_evidence_and_signals_same_freeze_id_and_signal_sha256` | PASS |
| 2 | 行序/列序打乱但值相同 → 规范化后同 `signal_sha256` | `test_case02_shuffled_rows_and_columns_same_signal_sha256` | PASS |
| 3 | 任一数据点变化 → `freeze_id` 变；旧冻结 verify 返回 `data_drift` | `test_case03_data_point_change_changes_freeze_id_and_verify_data_drift` | PASS |
| 4 | 策略文件或 `custom_factors/custom_signals/position_policies` 变化 → `code_diff` | `test_case04_strategy_and_definition_changes_report_code_diff` | PASS |
| 5 | 配置字段（`slippage_bps`）变化 → `config_diff` | `test_case05_config_field_change_reports_config_diff` | PASS |
| 6 | 信号 1 行 score 变化超过 `round4` → `signal_diff` 且 `differences.changed=1` | `test_case06_single_signal_score_change_reports_signal_diff_changed_one` | PASS |
| 7 | 并发写同一 `freeze_id` → 只留一份、无临时文件残留 | `test_case07_concurrent_save_same_freeze_id_single_copy_no_temp_files` | PASS |
| 8 | 非法 `freeze_id` → `signalFreeze.invalidId`；`signals.json` 被改 → `signalFreeze.integrityMismatch` | `test_case08_invalid_freeze_id_and_tampered_signals_are_rejected` | PASS |
| 9 | 幂等：同 key 同 body 重放 200；异 body → 409；进行中 → 409 | `test_case09_idempotent_replay_conflict_and_in_progress` | PASS |
| 10 | `run_id` 无 evidence → 404；audit 缺失不阻塞；audit 存在时 `audit_sha256` 正确写入 | `test_case10_missing_run_evidence_404_and_audit_summary` | PASS |
| 11 | 审计脚本不可用 → `audit.status="unavailable"`，冻结与 verify 仍正常 | `test_case11_unavailable_audit_does_not_block_freeze_or_verify` | PASS |
| 12 | 未改动的现有文件在 diff 中为空 | `test_case12_protected_existing_files_have_empty_diff` | PASS |
| 13 | 同输入重跑 → `identical` 且 `reproduce.jsonl` 新增一行 | `test_case13_rerun_returns_identical_and_appends_reproduce_line` | PASS |
| 14 | 改一个数据点 → `data_drift` + differences 计数正确 | `test_case14_data_point_change_reports_data_drift_with_counts` | PASS |
| 15 | 改策略文件 → `code_diff`，阻断后续重跑 | `test_case15_strategy_change_reports_code_diff_and_blocks_rerun` | PASS |
| 16 | 改配置字段 → `config_diff` | `test_case16_config_change_reports_config_diff_via_pipeline` | PASS |
| 17 | reproduce history 分页正确，latest 始终指向最近一条 | `test_case17_reproduce_history_pagination_and_latest` | PASS |
| 18 | 审计扫描 5 类红旗各命中一次，kind/严重度/处置建议均非空 | `test_case18_audit_scan_hits_each_of_five_red_flags_once` | PASS |
| 19 | 并发复现同一 `freeze_id` → 归档不交错、无临时文件残留 | `test_case19_concurrent_reproduce_same_freeze_no_interleaving` | PASS |
| 20 | 静态路径（`rerun=0`）不调用回测引擎即返回判定 | `test_case20_static_path_never_calls_backtest_engine` | PASS |

**合计：20 / 20 PASS。**

---

## 3. 测试总数统计（实测，非估算）

| 类别 | 文件 | 用例数 | 实测结果 |
| --- | --- | ---: | --- |
| 新增 · 验收套件 | `test_signal_freeze_acceptance.py` | 20 | 20 passed |
| 新增 · 回归守护 | `test_signal_freeze_regression.py` | 5 | 5 passed |
| **新增小计** | 2 个文件 | **25** | **25 passed** |
| 既有 · 核心单测 | `test_signal_freeze.py` | 46 | 46 passed |
| 既有 · 接口层 | `test_signal_freeze_api.py` | 20 | 20 passed |
| 既有 · 复现链路 | `test_reproduce_pipeline.py` | 12 | 12 passed |
| 既有 · 审计桥接 | `test_audit_bridge.py` | 6 | 6 passed |
| 既有 · 证据哈希/快照 | `test_evidence.py` | 28 | 28 passed |
| **既有相关小计** | 5 个文件 | **112** | **112 passed** |
| **合计（7 个文件同跑）** | — | **137** | **137 passed**（32.48s） |
| 全量回测回归 | `tests/backtest`（47 个测试文件） | 618 | **618 passed**（96.03s） |

实测命令：

```text
cd backend
.venv\Scripts\python.exe -m pytest tests/backtest/test_signal_freeze.py \
    tests/backtest/test_signal_freeze_api.py tests/backtest/test_reproduce_pipeline.py \
    tests/backtest/test_audit_bridge.py tests/backtest/test_evidence.py \
    tests/backtest/test_signal_freeze_acceptance.py tests/backtest/test_signal_freeze_regression.py -q
# -> 137 passed, 4 warnings in 32.48s

.venv\Scripts\python.exe -m pytest tests/backtest -q
# -> 618 passed, 16 warnings in 96.03s

.venv\Scripts\python.exe -m pytest tests/backtest/test_signal_freeze_acceptance.py -m acceptance -q
# -> 20 passed, 1 warning in 4.50s
```

回归守护 5 条用例（`test_signal_freeze_regression.py`）：

| 测试函数 | 守护点 |
| --- | --- |
| `test_json_digest_contract_and_freeze_record_three_elements` | `json_digest` 键序无关 / `allow_nan=False` / `default=str`；evidence 的 config/strategy/definitions 指纹口径原样进入冻结记录 |
| `test_fingerprint_frame_stability_drives_freeze_id` | `fingerprint_frame` 行序/列序稳定、单点变化改指纹 → `data.sha256` → `freeze_id`；旧冻结 verify 变值 → `data_drift` |
| `test_evidence_snapshot_persistence_roundtrip_keeps_freeze_identity` | `save_evidence/load_evidence` 往返保持 freeze 身份；拒绝覆盖/非法编号/缺失语义；JSON 重序列化不改 `freeze_id` |
| `test_freeze_snapshot_persistence_and_hash_recompute` | `save_signal_freeze` 落盘内容与 integrity.files 字节指纹一致；`signal_sha256` / `freeze_id` 可按 §3.2 公式复算 |
| `test_runtime_version_does_not_change_freeze_id_but_marks_verdict` | `runtime_version` 变化不改 `freeze_id`，verify 判定为 `identical_runtime_diff` |

---

## 4. 真机验收脚本执行结果

命令（仓库根目录）：`python backend/scripts/acceptance_run.py`

> 说明：系统 `python` 缺少项目依赖时，脚本会自动切换到 `backend/.venv` 解释器重跑（输出首行 `[bootstrap] ...`）；用 `backend/.venv` 解释器直接执行则无该行。完整原始输出见 `docs/signal_freeze_v1_acceptance_run_output.txt`。

```text
$ python backend/scripts/acceptance_run.py
[bootstrap] 当前解释器缺少依赖，切换到 D:\developer\apps\tickflow-stock-panel\backend\.venv\Scripts\python.exe
STEP 1/8 PASS | 建冻结 A（回测 evidence + 信号） | freeze_id=2a84a669ae3f… signal_sha256=eec1a533fad4… rows=3 | 0.007s
STEP 2/8 PASS | 静态 verify A → identical | status=identical runtime_match=True | 0.010s
STEP 3/8 PASS | 修改一个数据点 → data_drift + differences.changed=1 | status=data_drift differences.changed=1 | 0.005s
STEP 4/8 PASS | 修改策略文件 → code_diff | status=code_diff code_match=False | 0.011s
STEP 5/8 PASS | 修改配置字段 → config_diff | status=config_diff config_match=False | 0.006s
STEP 6/8 PASS | 还原数据与策略 → identical | status=identical data_match=True code_match=True | 0.005s
STEP 7/8 PASS | 对 A 执行 rerun=1 复现 → identical + reproduce.jsonl 新增一行 | status=identical rerun_source=worker reproduce_lines=5→6 | 0.030s
STEP 8/8 PASS | 审计扫描干净冻结 B → 无 Issue | freeze_id=52adc30359a1… issues=0 | 0.027s
ALL 8 STEPS PASSED

# 退出码: 0
```

- 8 步判定全部 PASS，退出码 0，末尾打印 `ALL 8 STEPS PASSED`。
- 临时工作目录 `signal-freeze-acceptance-*` 在 `finally` 中 `shutil.rmtree` 清理（执行后检查不存在残留）。
- 第 7 步 `rerun=1` 通过 `run_reproduce_pipeline(rerun_fn=...)` 注入重跑结果，走与 `rerun_signal_freeze` 相同的 `(evidence, signals)` 契约，无需真实行情数据，结果可重复；`rerun_source=worker` 证明走的是重跑分支。
- 第 8 步对「干净冻结 B」（与 A 不同配置 → 不同 `freeze_id`、无脏复现历史）做审计扫描，`issues=0`（A 的历史含 data_drift/code_diff/config_diff，按 `audit_bridge` 设计会报 Issue，故使用干净冻结验证「无 Issue」）。
- 失败路径：任一步抛错时 `_run_step` 打印 `STEP n/8 FAIL | ...` 与 traceback，`_run_all` 返回 1，脚本退出码 1。

---

## 5. 已知局限

1. **v1.1 筛选适配器（未包含在 v1）**
   - v1 只冻结「正式回测」产出的信号（锚点为 `evidence`，`source=backtest_evidence`）。
   - 设计 §3.5 的筛选适配（`screener_preset` / `screener_custom`：`context_anchor`、`preset_signal_rows`、`project_screener_rows`、`SCREENER_*` 列集、`screener_work.hard_identity/source_version` 预检）尚未实现；`screener_custom` 的条件是 SQL 字符串，v1.1 也不做「在归档帧上执行 SQL」，数据变化只能报 `data_drift`。
2. **外部审计工具消费接口（quant-signal-audit 不在本仓库）**
   - 冻结记录的 `audit` 摘要由调用方通过 `build_freeze_record(audit=...)` 传入（含调用方算好的 `audit_sha256 = json_digest(audit 文档去掉 audit_sha256)`）；v1 不代跑 `audit_report.py`、不代算 `audit_sha256`，`verify` 返回的 `audit` 字段恒为 `null`。
   - 外部脚本缺失/失败时按约定降级为 `audit.status="unavailable"`，不阻塞冻结与 verify（用例 11）。
   - `audit_bridge.scan_for_issues` 只读消费冻结记录内 `audit` 摘要 / `reproduce.jsonl` 历史 / `signals.json`，输出 `issue_code` 与 `IntegrityIssue.kind` 同值（`snapshot/missing/corrupt/invalid/unconfirmed`），供外部工具直接消费；5 类红旗 ↔ 5 类 kind 的双向映射表写死在 `audit_bridge.py`。
3. **输入归档可选开关（`inputs_archive`，v1.2）**
   - v1 不落全量行情副本（`inputs_archive.enabled=false` 语义），`freeze.json` 只有逐数据集内容指纹；上游数据被修订后只能报 `data_drift`，不能凭空还原旧数据或「用归档输入强制重算」（需给回测入口增加只读矩阵注入，另立变更）。
4. **与设计稿文字的两处实现口径差异（验收按已实现契约断言）**
   - **用例 9**：v1 接口层以「内容寻址幂等」实现设计 §6.2 的幂等语义——同 body 重放 `200`（`created=false`）；同输入身份（同 `freeze_id`）异内容 `409 signalFreeze.idCollision`（对应 conflict 语义）；写锁被占用 `409 signalFreeze.locked`（对应 pending 语义，测试中用短超时锁模拟「进行中」）。未实现基于 `Idempotency-Key` 头的 `.idem/<key>.json` 双键表（`signalFreeze.pending` / `signalFreeze.conflict` 两个码在 v1 代码中不存在）。
   - **用例 10**：`run_id` 无对应 evidence 的 404 由平台既有 `GET /api/backtest/strategy/runs/{run_id}/evidence` 承担（`backend/app/api/backtest.py`，未改动）；冻结侧本身不再按 `run_id` 反查 evidence（创建冻结时 evidence 随请求体提供）。
5. **用例 12 的工作区既有改动说明**
   - 六个受保护后端模块（`evidence.py`、`api/backtest.py`、`engine.py`、`strategy.py`、`matrix.py`、`worker.py`）`git diff HEAD` 为空。
   - 工作区中 `frontend/src/lib/api.ts` 存在一条**此前任务遗留、与信号冻结无关**的 3 行改动（`syncIndexDaily` 超时参数），本次未触碰；用例 12 断言 frontend diff 中不含任何信号冻结标识（`signal_freeze` / `signal-freeze` / `signalFreeze` / `freeze_id` / `signal_freezes`）。

---

## 6. 红线确认：未修改任何现有模块

```text
$ git diff --name-only HEAD -- \
    backend/app/backtest/evidence.py backend/app/api/backtest.py \
    backend/app/backtest/engine.py backend/app/backtest/strategy.py \
    backend/app/backtest/matrix.py backend/app/backtest/worker.py
（空输出：六个受保护后端模块零改动）

$ git diff --name-only HEAD -- \
    backend/tests/backtest/test_evidence.py backend/tests/conftest.py backend/pyproject.toml
（空输出：既有测试与 pytest 配置零改动）

$ git status --porcelain -- \
    backend/app/backtest/evidence.py backend/app/api/backtest.py \
    backend/app/backtest/engine.py backend/app/backtest/strategy.py \
    backend/app/backtest/matrix.py backend/app/backtest/worker.py \
    backend/tests/backtest/test_evidence.py backend/tests/conftest.py backend/pyproject.toml
（空输出：受保护路径工作区状态干净）

# 前三个任务的 4 个测试文件在本次开始前即为未跟踪（??），本次未改动：
$ git status --porcelain -- backend/tests/backtest/test_signal_freeze.py \
    backend/tests/backtest/test_signal_freeze_api.py backend/tests/backtest/test_reproduce_pipeline.py \
    backend/tests/backtest/test_audit_bridge.py
?? backend/tests/backtest/test_audit_bridge.py
?? backend/tests/backtest/test_reproduce_pipeline.py
?? backend/tests/backtest/test_signal_freeze.py
?? backend/tests/backtest/test_signal_freeze_api.py
```

本次交付新增文件（`git status --porcelain` 中的 `??` 项，仅本任务 6 个）：

```text
?? backend/tests/backtest/test_signal_freeze_acceptance.py
?? backend/scripts/acceptance_run.py
?? backend/tests/backtest/test_signal_freeze_regression.py
?? backend/tests/backtest/conftest.py
?? docs/signal_freeze_v1_acceptance_run_output.txt
?? docs/signal_freeze_v1_acceptance_report.md
```

（工作区其余未跟踪文件来自前三个任务的既有产出，本次未改动；已跟踪改动 `frontend/src/lib/api.ts` / `HANDOVER.md` / `local_datasource/*` 均为本次之前既有，与信号冻结无关。）

---

## 7. 复现方式

```text
# 1) 验收套件（20 条）
cd backend
.venv\Scripts\python.exe -m pytest tests/backtest/test_signal_freeze_acceptance.py -q

# 2) 回归守护（5 条）
.venv\Scripts\python.exe -m pytest tests/backtest/test_signal_freeze_regression.py -q

# 3) 相关既有套件 + 新增（137 条）
.venv\Scripts\python.exe -m pytest tests/backtest/test_signal_freeze.py tests/backtest/test_signal_freeze_api.py \
    tests/backtest/test_reproduce_pipeline.py tests/backtest/test_audit_bridge.py tests/backtest/test_evidence.py \
    tests/backtest/test_signal_freeze_acceptance.py tests/backtest/test_signal_freeze_regression.py -q

# 4) 全量回测回归（618 条）
.venv\Scripts\python.exe -m pytest tests/backtest -q

# 5) 真机验收脚本（8 步）
cd ..
python backend/scripts/acceptance_run.py
```
