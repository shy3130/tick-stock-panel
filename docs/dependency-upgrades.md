# TSP 依赖升级与回测验收

源码用户更新 TSP 后才会拿到新锁文件。维护者先看测试、交易明细差异和兼容性，再决定是否合并升级。工作流没有推送、合并和发布权限。

## 自动更新开关

**默认开启**。仓库维护者在项目根目录运行以下命令，Windows 可把 `python3` 换成 `py -3`。

```bash
python3 scripts/dependency_updates.py status  # 查看本地配置
python3 scripts/dependency_updates.py off     # 暂停
python3 scripts/dependency_updates.py on      # 恢复
```

命令只修改 [Dependabot 配置](../.github/dependabot.yml)，改动进入默认分支后对整个仓库生效。关闭时三个常规升级队列的 PR 上限都设为零，原值保存在注释中，恢复时逐项还原。定时工作流只读取开关，跳过每日引擎检查、安全扫描和每周 Python 预检。

已有 PR 不会被关闭。PR 验证、手动运行和 [GitHub 独立的安全更新](https://docs.github.com/en/code-security/reference/supply-chain-security/dependabot-options-reference#open-pull-requests-limit) 不受影响。开关不会改变用户启动 TSP 时按锁文件安装依赖的行为。

## 什么时候检查

以下时间均为台北时间。定时任务在默认分支运行，繁忙时可能延迟。

| 触发 | 范围 | 处理方式 |
| --- | --- | --- |
| 每天 06:17 | 回测引擎与依赖告警 | 在临时检出中只请求升级 `tivelo-backtest`。锁文件有变化时检查平台安装包，运行新旧两轮回测及定向测试。另行扫描三个正式锁文件的安全告警。 |
| 每周一 08:30 | 后端 | Dependabot 提交锁文件 PR。回测引擎、NumPy、Numba、llvmlite、PyArrow、DuckDB 分别审查。Polars 与对应运行库同组。其余常规更新合为一组。 |
| 每周一 09:30、10:30 | 前端、MCP 服务 | 各自合成一组。前端运行测试和生产构建，MCP 校验依赖及服务模块加载。 |
| 每周日 06:47 | 下一版标准 CPython | 根据 `requires-python` 的上限选择下一版。在临时目录扩大范围，检查依赖版本、四个平台的安装包和可执行的后端测试。 |
| 收到安全告警 | 有可用修复的依赖 | 开启 GitHub 安全更新后单独提 PR，优先审查。没有可用补丁、超出版本范围或自动处理失败时需人工跟进告警。 |

每日任务负责尽早发现兼容性问题，自动提交升级由每周的 Dependabot 负责。两者都遵守项目声明的版本范围。需要提前验证时可以在 Actions 手动运行 **Dependency checks**。常规升级只改锁文件，跨范围升级需要单独评估。仓库内的四个可编辑 Tivelo 包随源码更新。

## 合并前检查

1. 查看 **Dependency advisories**。定时扫描把现有告警列在摘要中。PR 对有变化的锁文件用同一轮通告库查询比较目标分支和候选版本。新增告警会使检查失败，历史告警不妨碍分批修复。工具失败或报告格式异常时检查也会失败。命中通告后要确认使用范围、是否可触发和可用修复。
2. 核对锁文件中每个变化的版本和来源。关键计算库单独审查。若解析器同时升级其他计算库，先确认依赖关系，能拆开就分别验证。Polars 跨越当前版本范围前还要按后端配置说明做并发压测。
3. 确认 CI 通过。后端校验声明与锁文件一致，运行完整测试及 Windows 回归。安装包检查覆盖 Windows x64、macOS ARM64、Linux x64 和 Linux ARM64，禁用第三方源码编译。检查安装包可用性不能替代目标系统的实际执行测试。
4. 查看 **Locked dependencies and backtest replay**。它把 PR 目标提交和候选代码分别安装在独立环境里，对两者执行同一份[合成行情](./engine-platform/evidence/legacy-numeric-baseline.json)和[重放脚本](../backend/tests/backtest/test_dependency_replay.py)。正常卖出和跌停延迟卖出都收取佣金、印花税和滑点。逐笔核对信号日、成交日、股数、现金收支、总成本、持仓、净值、收益率和回撤。只比较业务结果，耗时和机器信息不参与。
5. 结果有差异时检查 Actions 摘要和日志中的逐行对比。先定位原因，意外变化禁止合并。预期的交易规则变化单独提交规则说明和手算样例，再处理依赖升级。不要为了通过测试自动改写基准。
6. 由维护者确认合并并遵守仓库 DCO 签署要求。若其他升级先合并，先基于最新主分支重新验证。上线后出现异常，恢复上一份已验证的依赖声明和锁文件，重跑检查后按原发布渠道回退。保留已生成的回测报告和原始数据。

## 在本机复核

在仓库根目录执行以下命令。安全扫描通过 uv 0.13.0 和 pnpm 9.10.0 查询 OSV 和 npm，会发送锁文件中的依赖名与版本，只在可公开这些信息的仓库运行。安装包检查会按需下载解释器，预检使用临时环境，不会修改正式锁文件。预检中的目录链接适用于 Linux 和 macOS。

```bash
python3 -I scripts/audit_dependencies.py
uv run --no-project --python 3.12 python -I scripts/check_python_wheels.py
uv run --no-project --python 3.12 python -I scripts/check_python_wheels.py --preview
cd backend
uv run --isolated --locked --extra dev python -m pytest -q tests/test_dependency_checks.py tests/test_tivelo_backtest_bridge.py tests/backtest/test_dependency_replay.py tests/backtest/test_cost_model.py
```

预检提示暂无正式版、缺少安装包、需要调整依赖时，保持原支持范围。全部通过后，仍需单独调整后端 Python 约束、两个启动脚本、解释器检查、测试矩阵和安装文档，验证后再合并。

## 仓库配置

[更新规则](../.github/dependabot.yml)和[检查工作流](../.github/workflows/dependency-checks.yml)进入默认分支后生效。[安全告警与自动安全更新](https://docs.github.com/en/code-security/how-tos/secure-your-supply-chain/secure-your-dependencies/configure-security-updates)需要在仓库设置中另外开启。不要给升级工作流配置个人访问令牌。

检查失败会将任务标为失败。要由 GitHub 强制阻止合并，需另外配置分支规则。回测对比只随相关文件变化触发，不能把这个按路径触发的任务直接设成所有 PR 的必需检查，否则无关 PR 可能一直等待。
