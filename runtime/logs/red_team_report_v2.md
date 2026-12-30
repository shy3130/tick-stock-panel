# 信号冻结 v1 红队审查报告 v2 — 审计桥接 `audit_bridge.py`

| 项 | 值 |
|---|---|
| 审查对象 | `backend/app/backtest/audit_bridge.py`（工作区版本，580 行） |
| 审查依据 | `CONTRIBUTING.md` §11 / §12、`docs/signal_freeze_design.md` §8 / §10.2、`AGENTS.md` |
| 配套核对 | `test_audit_bridge.py`、`test_signal_freeze_acceptance.py`、`signal_freeze.py`、`reproduce.py`、`reproduce_pipeline.py`、`api/reproduce.py`、`api/signal_freeze.py`、`services/data_integrity.py`、`services/integrity_check.py` |
| 审查方式 | 全文走读 + 在 `backend/.venv` 下以 `PYTHONDONTWRITEBYTECODE=1 python -B` 跑只读探针实测 + 定向 pytest |
| 边界 | 仅产出本报告；**未修改任何源码文件** |

## 结论

**不建议合并**。存在 2 项 P1 阻断问题（审计计数漏报、畸形信号行导致扫描崩溃/静默放行）与 4 项 P2 问题；修复并补回归测试后需复审。以下均已核实行号与触发条件。

## 阻断问题

- **[P1] `backend/app/backtest/audit_bridge.py:336-337` — `flags` 非空时提前 `return`，`by_type` 聚合计数被整体丢弃。**
  - 触发：`audit` 同时含 `flags` 与 `by_type`（生产形态，见 `docs/signal_freeze_design.md:666` 的 `flags(≤200 条)` 上限与 `by_type` 全量计数），`flags` 中任意一条可解析即触发 `if issues: return issues`。
  - 实测：`flags=[DATA_MISMATCH]` + `by_type={"DATA_MISMATCH":1,"NOISE":5,"BI_STALE":3}` → 只产出 1 条 `missing/high`，`NOISE:5` 与 `BI_STALE:3` 完全消失；`:366` 的 `status=="flagged"` 兜底同样被跳过。
  - 影响：外部审计超过 200 条被截断时必然漏报，风险扫描给出「干净」结论。要求：`flags` 与 `by_type` 合并报告（可计数取较大者或对差值补聚合条目），并补回归测试。

- **[P1] `backend/app/backtest/audit_bridge.py:471` — 行内含数组/对象时 `Counter(tuple(row) ...)` 抛未捕获 `TypeError`。**
  - 触发：`signals.json` 任一行（或调用方传入的 `signals`）某列为 `list`/`dict`，如 `["2024-01-05","600000.SH","buy","s1",0.5,10.0,["note"]]`。
  - 实测：`TypeError: unhashable type: 'list'`（栈顶 `audit_bridge.py:471`）。此异常在 `api/reproduce.py:152-155` 经 `_raise_mapped` 重新抛出 → HTTP 500；在 `reproduce_pipeline.py:450-454` 被 `except Exception: issues = []` 吞掉，整份审计结果（含历史 Issue）静默清空。
  - 影响：桥接的本职就是诊断被篡改/损坏的 `signals.json`，却在最需要诊断的输入上崩溃或 fail-open。要求：在 `:471` 前过滤/跳过不可哈希行，或改用规范化字符串/值比较；补回归测试。

- **[P2] `backend/app/backtest/audit_bridge.py:214-220` 与 `:162-193` — 反向映射 `mapping_for_issue` 只认外部红旗表，忽略复现历史状态映射。**
  - `ISSUE_TO_MAPPING`（`:152-154`）仅由 `FLAG_MAPPINGS` 构建；`_HISTORY_STATUS_ISSUES` 中 `signal_diff` 为 `invalid/high`（`:169-174`）、`code_diff` 为 `unconfirmed/high`（`:175-180`），但实测 `mapping_for_issue("invalid")` 返回 `NOISE/medium`、`mapping_for_issue("unconfirmed")` 返回 `DIVERGE/medium`。
  - `corrupt` 还被 7 处不同来源产出（`:187-192`、`:425-432`、`:436-442`、`:498-504`、`:525-534`、`:549-555`、`:563-577`），`kind` 本身不唯一决定语义；模块头 `:13-14` 未声明消费方必须同时读 `source`（`:275`、`:399`、`:431`、`:533`）。
  - 影响：外部工具按 `kind` 反查严重度/处置建议会低估 HIGH 项。要求：收窄 docstring 语义或返回多映射，并在模块头注明 `source` 为必要条件。

- **[P2] `backend/app/backtest/audit_bridge.py:524-534` — 冻结记录完整性失败时提前 `return`，其余诊断全部丢失。**
  - 触发：`freeze.json` 自校验/文件清单校验失败（`signal_freeze.py:886-887`、`904-912`）。此时只返回 1 条 `freeze_record/corrupt`，不再扫描 `audit`（`:543`）、`reproduce` 历史（`:544`）与 `signals.json`（`:546-579`）。
  - 关联：`test_audit_bridge.py:331-343` 名为「signals.json 缺失」，实际走的就是该提前返回（断言 `source == "freeze_record"`），`:549-555` 的缺失分支未被测试覆盖。
  - 要求：评估是否聚合输出全部可获得的诊断，或至少在文档中声明该 fail-fast 语义；补测真实分支。

- **[P2] `backend/app/backtest/audit_bridge.py:64-68`、`:119`、`:131`、`:54-61` — 严重度/枚举口径与设计不一致。**
  - `docs/signal_freeze_design.md:673-682` 将 5 类 `IntegrityIssue.kind` 与 `recompute` 均定义为「阻断」；桥接把 `NOISE`→`invalid`、`DIVERGE`→`unconfirmed` 定为 `medium`（`audit_bridge.py:119`、`:131`），且 `IssueCode`（`:54-61`）缺少 `recompute`（设计 `:682`，实现 `integrity_check.py:90`），`test_audit_bridge.py:198` 还断言 `mapping_for_issue("recompute") is None` 把缺口固化为预期。
  - `Severity.CRITICAL`（`:65`）全模块零引用（实测 `"Severity.CRITICAL"` 出现 0 次），为死枚举值。
  - 要求：明确 severity 是桥接自定口径并在 docstring 声明，或对齐设计；移除/使用 `CRITICAL`；决定是否补 `recompute`。

- **[P2] `backend/app/backtest/audit_bridge.py:494-495` — `signal_output_sha256` 异常被吞，篡改校验 fail-open。**
  - `except Exception: actual_sha = None` 后 `:497` 条件不成立即静默跳过。触发场景：显式传入的 `record` 缺少/非法 `source`/`scope`（`signal_output_sha256` 校验 `signal_freeze.py:168` 抛 `ValueError`），或行数超 `MAX_SIGNAL_ROWS`（`signal_freeze.py:170-174`）。
  - 影响：本应报 `corrupt` 的指纹失配被静默放过；注释称「交由其他检查报告」，但该分支内无其他检查兜底。要求：区分可预期异常并至少产出 `corrupt` Issue。

- **[P2，跨模块] `audit` 摘要无生产写入方，`_issues_from_audit`（`audit_bridge.py:326-374`）在运行链路收不到输入。**
  - `build_freeze_record` 的 `audit` 参数（`signal_freeze.py:534`、`:600-601`）在所有生产调用点未传值（`api/signal_freeze.py:250` 无 `audit`；全仓 `backend/app` 内无 `audit=` 实参）；`verify_signal_freeze` 固定写 `audit=None`（`signal_freeze.py:1194`）；设计要求的 `audit_sha256`（`docs/signal_freeze_design.md:666`）未实现（`audit_bridge.py` 内 `200` 计数上限同样无实现，实测出现 0 次）。
  - 归属在 `signal_freeze.py`/API 写入侧，但桥接模块头 `:1-14` 未声明该前提，易误以为 5 类红旗链路已打通。要求：写入侧补齐或标注为未落地。

## 非阻断建议

- **[P3] `backend/app/backtest/audit_bridge.py:424`、`:446`、`:449` — `signals` 公共参数只接受位置序列；传入 `list[dict]` 会误报。**
  - 实测：传标准映射行 `{"signal_date":...,"side":"buy",...}` → 触发 `list(row)` 取到键名，输出 `invalid: side 无效: 'side'`。建议支持 Mapping 行（或明确类型契约并在 docstring 说明）。
- **[P3] `backend/app/backtest/audit_bridge.py:446`、`:449` vs `:484-493` — 行列数硬编码 7 列，不读取 `record["signal"]["columns"]`。**
  - 信号冻结定义了 screener 列集（`signal_freeze.py:59-60`），当前 `build_freeze_record` 固定写 `SIGNAL_COLUMNS`（`signal_freeze.py:552-555`、`:566`、`:586`）故暂不可达；若未来允许其他列集，每行都会被误报「列数不符」。建议按记录声明的列集/列名校验。
- **[P3] `backend/app/backtest/audit_bridge.py:202-203` — 任意 `DATA_*` 前缀通配到 `DATA_MISMATCH/missing/high`。**
  - 已知别名仅 `DATA_***`（`:158`，设计 `docs/signal_freeze_design.md:659`）；未来出现 `DATA_OK` 等旗标或拼写误差会被误分类为 HIGH，而非未知旗标降级。建议限定已知别名集合或至少显式记录匹配原因。
- **[P3] `backend/app/backtest/audit_bridge.py:355` — `by_type` 未知旗标未 `strip()`。**
  - 实测 `{" MYSTERY ":3}` 输出 `flag=" MYSTERY "`，而已知旗标路径经 `_normalize_flag`（`:197`）会去空白；建议统一规范化。
- **[P3] `backend/app/backtest/audit_bridge.py:539-542`、`:558` — 扫描无界读取。**
  - `read_reproduce_history(limit=1_000_000)` 会读取全部历史（索引缺失/损坏时还会目录扫描，`reproduce.py:431-501`）；`:558` 直接 `read_text` `signals.json` 未施加写入侧 `MAX_SIGNALS_BYTES`（`signal_freeze.py:72`）上限。被篡改的大文件可造成内存/耗时压力。
- **[P3] `backend/app/backtest/audit_bridge.py:10` 与 `:4` — 注释瑕疵。**
  - `:10` 称 `IntegrityIssue.kind` 在第 63-72 行，实际 `backend/app/services/data_integrity.py:62-71`（`kind` 注释在 `:66`），行号偏移 1 行；`:4` 在模块 docstring 写入机器绝对路径 `D:\hermes\...`，违反 `CONTRIBUTING.md` §8 不提交机器绝对路径的约定（设计文档同样引用，但新模块不应复制）。
- **[P3] `backend/tests/backtest/test_audit_bridge.py` 覆盖缺口。**
  - 现有 10 个测试函数（13 个用例，实测 13 passed）。未覆盖：`mapping_table(include_history=True)`（`audit_bridge.py:223-257`）、`flags`+`by_type` 并存（`:336-337`）、不可哈希信号行（`:471`）、`row_count` 不一致（`:434-442`）、`signal_sha256` 不一致（`:497-504`）、重复行（`:471-481`）、非法 `score/price`（`:456-459`）、`status=flagged` 无明细（`:366-373`）、未知 `by_type` 旗标（`:348-356`）、真实缺失 `signals.json` 分支（`:547-555`，见上文 P2）。

## 已验证

- 执行：`PYTHONDONTWRITEBYTECODE=1 .venv/Scripts/python.exe -B -m pytest tests/backtest/test_audit_bridge.py -q -p no:cacheprovider` → **13 passed**。
- 只读探针（不写盘）实测：
  - `flags` 非空 + `by_type` 聚合 → 仅输出 `flags` 条目，`by_type` 被跳过（`audit_bridge.py:336-337`）。
  - 行内含 `list` → `TypeError: unhashable type: 'list'`（`audit_bridge.py:471`）。
  - `mapping_for_issue("invalid")` → `NOISE/medium`，`mapping_for_issue("unconfirmed")` → `DIVERGE/medium`，`mapping_for_issue("recompute")` → `None`；`Severity.CRITICAL` 源码出现 0 次；`"200"` 源码出现 0 次。
  - `mapping_table(include_history=True)` 输出 10 条，同一 `kind` 存在 `medium/high` 两套严重度（`audit_bridge.py:229` 亦自认口径不同）。
  - 传 `list[dict]` 信号行 → 产出伪 `invalid` 报告。
- 未执行：`ruff check`、全量 backtest 回归、`test_signal_freeze_acceptance.py`、`test_reproduce_pipeline.py`（本次为只读审查，避免写入缓存/临时产物）。
- 工作区：除本报告外未写入任何文件；`audit_bridge.py` 与测试文件在 git 中为未跟踪（`??`），无提交基线可比对。

## 剩余风险

- 外部 `quant-signal-audit` 脚本不在本仓库（`docs/signal_freeze_design.md:656`），`audit_bridge.py:3-6` 声明的映射来源、`DIVERGE` 的 `|归一化斜率|>0.05%/根`（`:134`，设计 `:660` 仅给 `SLIDE_N=20`）与 `_FLAG_ALIASES`（`:157-160`）完备性无法在本仓库核实。
- `_issues_from_audit` 的生产输入依赖尚未实现的写入侧改造，修复桥接本身不能打通设计 §8.1 的对接点 1。
- 未运行验收/复现链路测试，无法确认上述修复是否会改变 `reproduce_pipeline` 中 `with_audit` 路径的既有输出。

---

## 修复记录（judge，2026-12-26）

| 发现 | 修复 | 验证 |
|---|---|---|
| P1-1 flags 提前 return 丢 by_type | `_issues_from_audit` 改为合并：只报 `by_type` 计数超出 `flags` 明细条数的截断差值，不重复报 | `test_scan_flags_and_by_type_merge_reports_truncated_part` |
| P1-2 不可哈希行致 Counter 崩溃 | 逐行 `hash(tuple(row))` 预检，不可哈希行单独报 corrupt（source=signals） | `test_scan_unhashable_signal_row_reports_corrupt` |
| P2-1 mapping_for_issue 忽略历史映射 | docstring 注明只覆盖外部红旗表，历史映射须走 `mapping_table(include_history=True)` 读 `source` | 既有 13 用例不变 |
| P2-2 完整性失败提前 return | 改为继续扫描：重读原始 freeze.json 拿 record 内容，audit/history/signals 诊断全输出 | `test_scan_integrity_failure_still_scans_other_sources` |
| P2-3 严重度/枚举口径漂移 | 模块 docstring 注明 severity 为桥接自定口径、`source` 为必要条件 | 既有用例不变 |
| P2-4 sha 校验异常被吞 | 可预期异常（ValueError/TypeError/KeyError/OverflowError）→ 报 corrupt；非预期走兜底 | `test_scan_sha_unrecomputable_reports_corrupt` |
| P2-5 无生产写入方传 audit | `create_signal_freeze` 从请求体读 `audit` 传给 `build_freeze_record`（§8.1 对接点 1 打通） | 629 passed |

回归：`pytest tests/backtest -q` → **629 passed**（修复前 612 + 新增 4 红队回归 + 既有 13 桥接用例）。
