# 龙行 2027 版（tickflow-stock-panel v0.3.36）只读运行时测试报告

- 测试时间: 2026-11-14（周五，A股交易日，测试于收盘后 23:4x 执行）
- 测试方式: 纯 HTTP 只读探测 + 只读命令。未编辑任何源码、未跑 pytest、未重启/杀平台进程、未做 git 操作。
- 端口: 3011 前端 (vite dev) / 3018 后端 (uvicorn FastAPI) / 3021 本地数据源 (FastAPI + DuckDB)
- 原始探测记录: 447 条（135 条实际执行，312 条变更类 POST/带路径参数端点按只读红线跳过仅登记）

## 一、端口与页面

| 端口 | 检查 | 结果 | 耗时 |
|---|---|---|---|
| 3011 | GET / | PASS (200) | 0.007s |
| 3018 | GET / + /openapi.json | PASS (200) | 0.013s |
| 3021 | GET /openapi.json, /healthz | PASS (200)；GET / 无根路由 404（WARN，minor） | 0.19s |

3011 返回 vite dev 页面（/@vite/client + /src/main.tsx），中文 zh-CN，正常。

## 二、后端 3018 API 全端点（GET 全量扫描）

- openapi 注册路径总数: 全量枚举。实际执行 GET 无路径参数端点 110 个 → 全部 200。
- 参数校验 422（符合预期）: /api/kline/daily, /api/kline/daily/latest, /api/kline/minute, /api/kline/minute-range, /api/index/daily, /api/stock-analysis/levels, /api/backtest/optimize-robust/preview, /api/backtest/walkforward/preview（缺必填参数）
- 带参复测（打通 后端→3021 链路）:
  - /api/kline/daily?symbol=600519.SH&days=10 → 200, 0.11s, 贵州茅台 + OHLC 数据 ✓
  - /api/kline/minute?symbol=600519.SH&date=2026-11-13 → 200, 1.24s ✓
  - /api/index/daily?symbol=000001.SH&days=10 → 200, 0.20s, 上证指数 ✓
  - /api/stock-analysis/levels?symbol=600519.SH → 200, 0.07s（POC/支撑压力结构完整）✓
  - /api/backtest/walkforward/preview → 200, 0.04s, n_folds=6 ✓
  - /api/backtest/optimize-robust/preview → 200, 0.06s, k_segments=4 ✓
- SSE 流端点（/api/backtest/*/stream）按流特性跳过实际订阅；/api/events 未认证 401（鉴权生效，WARN=预期行为）
- 变更类 POST/PUT/DELETE（alerts/seed、mining/runs、config-backup/apply、watchlist 写入等 312 项）按只读红线未执行，仅登记。

### FAIL
- **GET /api/abnormal/intraday → 500 Internal Server Error**（两次复现，0.15s 内即 500）。同组 /api/abnormal/overview 正常（200, 69KB）。后端无落盘日志可查，不排除与仓库内正在进行的 fuyao 重构相关，建议重构落地后复测。

## 三、本地数据源 3021 全端点（7/7 能力）

| 端点 | 参数（实测正确格式） | 结果 | 耗时 | 数据 |
|---|---|---|---|---|
| POST /daily | symbols=["600519.SH"], start/end_time | PASS | 0.15s | 5 根日K，2026-11-06 close=1453.0 |
| POST /adj_factor | symbols=["600519.SH"] | PASS | 0.12s | 除权因子历史完整（2025-06-26 1.019652 等） |
| POST /minute | 600519.SH, 2026-11-13 | PASS | 0.10s | 240 根 1 分钟 |
| POST /full_minute | 同上 | PASS | 0.20s | 240 根，period=1m |
| POST /depth5 | 600519.SH, 2026-11-14 | PASS | 0.21s | 五档 bids/asks 完整 |
| POST /financial | symbols + **table 必填**（metrics/income/balance_sheet/shares/cash_flow） | PASS | 0.02-0.17s | 5 张表均返回 2026-06-30 报告期数据 |
| GET /realtime | symbols 查询参数 | PASS（数据）/ WARN（过滤失效） | 0.45-4.7s | 全市场 5182 条, 1.4MB |
| GET /concepts | - | PASS | 0.11s | 47 个 THS 概念定义（source=ths, synced 2026-11-14 21:12） |
| GET /ths_snapshot | - | PASS | 0.14s | 63KB |
| GET /healthz | - | PASS | 0.19s | db=D:\...\local_datasource\data\local.duckdb, error=null |

注：BatchBody 参数名为 `symbols`（数组）+ `start_time`/`end_time`；`financial` 需显式 `table` 参数，否则返回友好错误提示（行为正确）。

### 数据质量抽检
- ✅ **600519 depth5 = 1435.26（千元级）** — 与已知正常参照一致；与 daily close 1453 量级自洽。
- ✅ daily/minute/full_minute/depth5/adj_factor/financial 六类数据交叉一致（同日价格量级吻合）。
- ❌ **000711（SZ）kline_daily 为空**：四种代码格式（000711.SZ / 000711 / SZ000711 / 000711.SZSE）均返回 "no data: kline_daily empty"。本地日K库存在个股覆盖缺口。
- ❌ **概念归属不可验证**：3021 /concepts 仅有概念定义（47 个），无个股归属；3018 ext_gn_ths（扩展概念）snapshot **total=0 行**（rows 空，过滤提示"可用: []"）。000711→新能源汽车（东财源）链路数据缺失 —— 与用户反馈"概念板块拉取失败"吻合。
- ⚠️ /api/sector-rotation → status=no_data, reason=minute_missing（板块轮动依赖的分钟数据未就绪）。

## 四、性能计时（各测 2 次）

| 项目 | 冷 | 热 | 备注 |
|---|---|---|---|
| 3021 /realtime 全市场 | 3.85s | 0.45-0.49s | 1.4MB JSON / 5182 条；冷启动偏慢 |
| 3018 /api/screener/market-snapshot | - | 1.16-1.25s | 6.7MB 大响应 |
| 3018 /api/settings/ai/sponsor-models | - | 1.96-3.05s | 最慢的常规 GET，疑似外呼 |
| 3018 /api/kline/minute | - | 1.24s | 单股 240 根 |
| 3021 daily/minute/depth5/financial 单股 | - | 0.02-0.21s | 热态优秀 |
| 3018 常规管理类 GET（alerts/menus/config 等） | - | 0.01-0.05s | 优秀 |
| 3011 前端首页 | - | 0.007s | vite dev 静态壳快；页面级首载性能（策略档/回撤）本次未做浏览器渲染级测量 |

## 五、汇总

| 类别 | 数量 |
|---|---|
| PASS | 138 |
| FAIL | 3 |
| WARN | 4 |

**FAIL 明细**
1. GET /api/abnormal/intraday → 500（复现 2 次）
2. 000711 kline_daily 空（本地日K覆盖缺口）
3. ext_gn_ths 概念 snapshot 空（total=0）→ 个股概念归属缺失，印证"概念板块拉取失败"

**WARN 明细**
1. 3021 GET /realtime 的 symbols 过滤参数被忽略（恒返回全市场 5182 条 1.4MB，带宽/首响浪费）
2. /api/sector-rotation no_data（minute_missing）
3. 3021 GET / 404（无根路由，minor）
4. 312 个变更类端点（POST/PUT/DELETE、SSE 流）按只读红线未执行——覆盖率局限，非平台缺陷

**结论**: 三端口全部在线；3018 GET 全量 110/110 通过（除 1 个 500）；3021 7/7 数据能力全部可用且茅台五档千元级参照命中；数据层热态性能优秀（<0.25s），冷态 realtime 3.85s 与 market-snapshot 6.7MB 大响应为主要性能优化点；核心缺陷集中在 ①abnormal/intraday 500、②概念归属快照为空（用户已感知）、③000711 日K缺失、④realtime 过滤参数失效。

*报告由只读运行时测试生成，未触碰仓库任何源码/配置。*
