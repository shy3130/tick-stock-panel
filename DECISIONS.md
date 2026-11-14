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
