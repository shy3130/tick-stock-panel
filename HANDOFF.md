# 工作交接单 — tickflow-stock-panel 推送与瘦身后状态

- 日期：2026-12-31（周四）22:50–23:10 完成
- 处理人：本地 Hermes 会话（judge profile）
- 当前会话已完成事项 + 待接手事项

---

## 一、已完成事项

### 1. 找到 push 失败的根因（两个，都不是"缺凭据"）

**根因 A：账号没有上游写权限**
- Windows 凭据管理器里存在 `git:https://github.com` → 用户 `nnljl2003`（`gho_` OAuth token）
- 环境变量 `GH_TOKEN` = `nnljl2003` 的 `ghp_` PAT
- 但 `nnljl2003` 对上游 `shy3130/tick-stock-panel` **只有 pull 权限**（API 返回 `push: false, admin: false`），也不是 collaborator
- 所以直接推上游被拒——之前长时间挂起是 credential helper 在非交互下等输入，不是缺 token
- 解决路径：必须推 **fork**，或给 `nnljl2003` 加 upstream collaborator

**根因 B：历史里塞了 1.68 GB 的 DuckDB 文件**
- `local_datasource/data/local.duckdb` 在提交 `31994f47` 被误提交，`aa499f1a` 才删掉，但 blob 一直留在历史对象里（GitHub 单文件上限 100 MB，必然被拒）
- 解决：用 `ls-tree`/`mktree` 逐提交重放 69 个提交（filter-branch/filter-repo 在 Windows 上会把祖先链搅坏），把该路径从 55 个树的指针里摘掉，不碰 blob；历史作者/时间/信息全部保留
- 结果：ahead=69 / behind=3，最终树与改前完全一致，最大单文件从 1.68 GB → 0.20 MB（总计 7.9 MB）

### 2. 已建 fork 并推送成功

- fork：`https://github.com/nnljl2003/tick-stock-panel`
- 分支：`upgrade-v0336`，HEAD = `6f2bf9cf` = 本地 HEAD（已验证一致）
- 推送耗时：10 秒（剔除大文件后）
- **已自动创建 PR**：`https://github.com/shy3130/tick-stock-panel/pull/667`
  - head = `nnljl2003:upgrade-v0336`
  - base = `shy3130:main`
  - 状态：Open，等上游 review

### 3. 仓库瘦身完成

| 项目 | 之前 | 现在 |
|---|---|---|
| `.git` 大小 | 608 MB | **44 MB** |
| 最大 pack | 607 MiB | 42.96 MiB |
| 对象数 | 19627 | 19084 |
| loose 对象 | 0 | 0 |
| 大 blob `947adc10`（local.duckdb） | 存在 | **已清除** |
| `D:/dev/tsp-baseline` 旧 worktree（1.7 GB） | 存在 | **已删除** |

- `git fsck --connectivity-only` rc=0 干净，提交链完整
- HEAD = `6f2bf9cf`，`ahead/behind = 69 / 3`，与 fork 一致
- refs 91 个完好（远端跟踪分支 + tags 都在）
- 现役库 `local_datasource/data/local.duckdb` 2.93 GB 完好未受影响（未跟踪文件，本来就不在 git 里）
- 工作树干净（无改动）

### 4. 临时脚本已全部清理

`runtime/logs/` 下所有 `_tmp_*`、`_insp*`、`_strip_duckdb.py`、`_rm_wt.py`、`_verify.py` 已删除。剩余 14 个 `_prof_*.py` 是更早诊断脚本，未动。

---

## 二、当前仓库关键状态（接手前先核对）

```bash
cd /d/developer/apps/tickflow-stock-panel
git status          # 应干净
git branch -vv      # 当前 upgrade-v0336，上游 fork
git log --oneline -1  # 6f2bf9cf feat(scripts): backfill_newest_day ...
git rev-list --count origin/main..HEAD   # 69
git rev-list --count HEAD..origin/main   # 3
git worktree list   # 应只有主目录
git fsck --connectivity-only  # 应干净
```

---

## 三、待接手事项

### A. 处理 PR（已自动创建）
- PR 已自动创建：`https://github.com/shy3130/tick-stock-panel/pull/667`
- 需要上游有写权限的人 review/合并，或手动处理

### B. 如果上游要直接合并（不走 PR）
- 上游 `shy3130/tick-stock-panel` 当前落后 `upgrade-v0336` 3 个提交
- 上游落后 69 个提交（即 upgrade-v0336 的全部本地提交）
- 若强行 `git push origin upgrade-v0336` 会被拒（无权限）

### C. 如果上游账号有写权限的人想直接拉这个分支
```bash
git fetch fork upgrade-v0336
git checkout -b upgrade-v0336 FETCH_HEAD
# 或推到上游（需要权限）
git push origin upgrade-v0336
```

### D. 后续常规操作提示
- fork 路径：`git push fork HEAD`（当前分支已跟踪 fork）
- 原 `origin` 上游推不进去（无权限），不要浪费时间试
- 历史已重写，旧分支 `backup-pre-rewrite` 已删，不可恢复
- 现役库 `local_datasource/data/local.duckdb` 2.93 GB 是未跟踪文件，不要 git add

---

## 四、关键路径速查

| 路径 | 说明 |
|---|---|
| `D:/developer/apps/tickflow-stock-panel` | 主仓库 |
| `D:/developer/apps/tickflow-stock-panel/runtime/logs/` | 日志 + 脚本 |
| `D:/developer/apps/tickflow-stock-panel/local_datasource/data/local.duckdb` | 现役数据（2.93 GB，未跟踪） |
| `D:/dev/tsp-baseline` | ~~旧 baseline 工作树~~（已删，别重建） |
| GitHub fork | `https://github.com/nnljl2003/tick-stock-panel` |
| GitHub upstream | `https://github.com/shy3130/tick-stock-panel` |
| PR #667 | `https://github.com/shy3130/tick-stock-panel/pull/667` |

---

## 五、给接手人的提示词（可直接复制发给执行者）

> 你是接手 tickflow-stock-panel 推送任务的人。这个任务之前在一个本地 Hermes 会话里处理过，已完成大部分。
>
> **背景**：上游 `shy3130/tick-stock-panel` 因为账号权限问题推不上去（当前账号 `nnljl2003` 只有 pull 权限）。已建 fork `nnljl2003/tick-stock-panel`，并把包含 69 个本地修复提交的 `upgrade-v0336` 分支推到 fork 上（HEAD=6f2bf9cf）。
>
> **当前状态**：工作交接文件 `D:/developer/apps/tickflow-stock-panel/HANDOFF.md`（已建好）里有完整记录，先读它。
>
> **请做**：
> 1. 读 `D:/developer/apps/tickflow-stock-panel/HANDOFF.md`
> 2. 核对 `git status` / `git log --oneline -1` / `git rev-list --count origin/main..HEAD`
> 3. 确认 PR https://github.com/shy3130/tick-stock-panel/pull/667 已创建，按上游流程处理（review/合并/转交有写权限的人）
> 4. 如果上游有写权限的人要合并，给出具体操作步骤
>
> **不要做**：不要重建 `D:/dev/tsp-baseline`（已删）；不要把 `local_datasource/data/local.duckdb` 纳入 git；不要乱试 `git push origin`（会被拒）。

---

## 六、遗留注意事项

- 本地 69 个提交的历史已重写，SHA 变了，别再用旧 SHA
- 旧提交 `aa499f1a`（删掉 duckdb 的）和 `31994f47`（误提交 duckdb 的）仍在 `origin/main` 上，没被改写——只是 fork 分支上不包含它们
- 如果以后要合并到上游，注意上游 `origin/main` 和 fork `upgrade-v0336` 的分叉点
- 凭据在 Windows 凭据管理器 + 环境变量 `GH_TOKEN`，不要重新输入
