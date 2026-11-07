# 需求：local_datasource 统一本地数据源服务

## 目标
把本机已有的通达信系数据能力包装成一个 HTTP 服务（tickflow-stock-panel 的「自定义数据源」契约），并写好 tickflow 侧的 YAML 配置，使 tickflow 面板直接从本地取数。

## 上游契约（必须严格遵守，摘自 docs/custom-data-source.md）
五类数据集，tickflow 通过 YAML 里的 URL 调本服务：

1. **daily** — POST，body `{"symbols": ["000001.SZ", ...], "start_time": "2024-01-01", "end_time": "2024-06-30"}`
   返回（response_path=data 指向的数组），每行字段：
   `symbol(000001.SZ 格式), date, open, high, low, close, volume, amount`
   注意：契约要求**不复权 OHLC**（复权由 adj_factor 数据集 + tickflow 自算）
2. **adj_factor** — POST 同上 body，返回行：`symbol, trade_date, ex_factor`
3. **realtime** — GET（query `symbols` 可忽略），**必须返回全市场快照**：
   `symbol, name, last_price, prev_close, open, high, low, volume` + 建议 `amount, change_pct, change_amount, amplitude, turnover_rate`
   注意：change_pct/amplitude 用小数制（0.0366 = 3.66%）
4. **minute** — POST，body `{"symbols": [...], "start_time": ..., "end_time": ..., "asset_type": "stock|etf|index", "period": "1m"}`
   返回行：`symbol, datetime, open, high, low, close, volume, amount`
5. **financial** — POST，表名作为参数传入，字段由本服务决定，至少映射出 `symbol`

## 总体架构（三段式）
```
多源采集层（全部无客户端）          统一轻量数据库              服务层
tdx_down 裸协议(7709直连)  ─┐                        ┌─ /daily
vipdoc 离线文件直读        ─┼─ 同步更新 ─→ DuckDB ─→ ├─ /adj_factor
同花顺无客户端通道          ─┤   (定时+手动)  单文件库  ├─ /realtime
万得无客户端通道            ─┘                        ├─ /minute
                                                     └─ /financial
```
- **统一轻量库**：DuckDB 单文件（`local_datasource/data/local.duckdb`），零服务零部署，列存适合 K 线/财务分析
- 表设计（最小集）：`instruments`(代码表), `kline_daily`, `kline_minute`, `adj_factor`, `realtime_snapshot`, `financial`(按表名分区), `sync_log`
- 采集入库器 `local_datasource/sync.py`：命令行可跑 `python sync.py --full`（全量）/ `--daily`（增量）；多源同表合并去重（源标记 source 列，优先级 vipdoc > tdx_down > ths > wind，冲突取高优先级，落 sync_log）
- **服务层只读库**（3021 端口五个端点全部查 DuckDB，不在请求路径上打外部接口）；realtime 例外：查库 + 库里快照超龄（>60s 盘中）时触发一次 tdx_down 直连刷新
- 更新机制：`sync.py --loop` 常驻模式（盘中 30s 刷 realtime_snapshot，收盘后跑增量 K线/财务），也支持外部调度单独调用

## 本地数据资产（实测盘点，全部无客户端，禁止任何客户端/TQ 依赖）
- **tdx_down 包**：`D:/developer/apps/tdx_down/tdx_down/`
  - `market.py`：K线（支持复权）、实时快照、单股财务、代码列表、交易日历 —— **TDX 协议直连服务器（7709），纯无客户端**
  - `financial.py` / `quotes.py` / `sectors.py`
  - 用法先读该包源码/README，直接 import 复用，禁止重写底层协议
- **通达信 vipdoc 离线库**：`D:/new_tdx_mock/vipdoc/`（sh/sz/bj 目录 + `cw/gpcwYYYYMMDD.dat` 财务包 148 个）
  - 日线/分钟线离线**文件直读**（.day/.lc1/.lc5），零网络零客户端
  - 财务包解析参考 `D:/new_tdx_mock/scripts/verify_fin.py`
- **取数优先级**：vipdoc 离线文件直读（首选，快且稳）→ tdx_down 协议直连补充（在线数据如实时快照）
- **同花顺无客户端通道**：可用的接口/抓包会话（先探活，具体字段映射到库表；不可用则该源标记 skipped 不阻塞）
- **万得无客户端通道**：wmstock REST/已逆向链路（探活后用；不可用同样标记 skipped）
- ⛔ **铁律：禁止引用/依赖 TQ（17709 网关、tq_center、TdxW 客户端、任何需打开通达信/同花顺/万得客户端的通道）。全链路只允许：vipdoc 文件直读 + tdx_down 裸协议直连 + 已验证的无客户端 THS/Wind 通道。**

## 服务要求
- 位置：`local_datasource/`（本项目内），FastAPI，端口 **3021**，host 127.0.0.1
- 入口 `local_datasource/server.py`，可 `python server.py` 直接跑；依赖只用 tickflow backend venv 已有的（fastapi/uvicorn 已装，pd 可用 backend venv）
- 每个端点带 `/healthz`；daily/minute 返回前做 symbol 标准化（`000001.SZ/600519.SH/833171.BJ`；输入容错 `sz000001`/纯数字）
- 实时快照：tdx_down snapshot 全市场拉取；拉不到时返回 `{"data": [], "error": "..."}` 不许编造数据
- financial：表名参数进 gpcw 包，至少支持常用表（按 verify_fin.py 的字段表），映射出 symbol
- 配一个 `config.json`（端口、数据目录、超时）+ `README.md`（启动方式、接口示例、已知限制）
- 自检脚本 `local_datasource/selfcheck.py`：起服务→对 600519.SH/000001.SZ 实调五个端点→断言字段齐全并打印结果，留下可重跑证据

## tickflow 侧配置（也要做）
- 写 `data/data_sources/local_tdx.yaml`：五个数据集全配，`response_path: data`，`batch: 100`，`rpm: 200`，auth none，字段映射按上面契约
- 生成 YAML 后调用 `curl -X POST http://127.0.0.1:3018/api/settings/data-sources/reload` 验证加载成功

## 验收标准（我自己会跑）
1. `selfcheck.py` 全绿
2. tickflow reload 后 `list_sources` 含 local_tdx（日志/接口可见）
3. tickflow 面板设置页试拉 daily/realtime 有真数据（交易日 2026-11-07 之前的数据）
4. 不许编造：任何上游取不到的返回空数组+error，不造数

## 产出顺序（铁律）
先写 `local_datasource/DESIGN.md`（接口表+字段映射表+取数链路+失败回退策略），再写代码。
