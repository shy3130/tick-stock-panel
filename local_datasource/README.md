# local_datasource

把本机通达信系数据（**全部无客户端**）包装成 tickflow 的自定义数据源服务：
DuckDB 单文件统一库 + FastAPI :3021 五端点 + 采集入库器 + 自检。

- 上游只有两条通道：① `D:/new_tdx_mock/vipdoc` 离线文件直读（`.day` / `.lc5` / `cw/gpcw*.dat`）
  ② `D:/developer/apps/tdx_down` 裸协议直连 7709（快照、补缺日线、除权事件、1m）
- 禁 TQ / 禁 17709 / 禁任何需要打开通达信·同花顺·万得客户端的通道。
- 上游取不到 → `{"data": [], "error": "..."}`，不插值、不借价、不造数。
- 设计（接口表 / 字段映射 / DDL / 合并去重 / 失败回退 / 实测标定）见 `DESIGN.md`。

## 依赖

```powershell
# 复用 tickflow 后端 venv（fastapi / uvicorn / duckdb / pandas / pyarrow 已在）
cd backend
uv pip install -r ../local_datasource/requirements.txt   # pytdx（tdx_down 底层，7709 直连）
```

`tdx_down` 不装包，靠 `config.json` 的 `tdx_down_path` 加入 `sys.path` 直接 import 复用。

## 启动

```powershell
$py = "D:\developer\apps\tickflow-stock-panel\backend\.venv\Scripts\python.exe"
cd D:\developer\apps\tickflow-stock-panel\local_datasource

& $py sync.py --full            # 首次：instruments + 18M 行 vipdoc 日线 + 财务 8 期 + 全市场快照（约 2 分钟）
& $py sync.py --minute          # 可选：vipdoc .lc5 → 5m（默认只股票 + start_date 之后）
& $py sync.py --minute-live --symbols 600519.SH,000001.SZ   # 协议 1m 入库
& $py sync.py --daily           # 收盘后增量：变化文件 + 协议补缺口 + 除权因子 + 快照
& $py sync.py --realtime        # 只刷快照（盘中 30s 一次的节奏）
& $py sync.py --loop            # 常驻：盘中定时快照 + 每日一次增量
& $py server.py                 # 服务：http://127.0.0.1:3021
& $py selfcheck.py              # 自检：起服务 → 实调五端点 → 断言 → 打印证据
```

库文件：`local_datasource/data/local.duckdb`（gitignore，D 盘）。同步日志在库内表 `sync_log`：

```sql
SELECT ts, dataset, source, status, rows, round(seconds,1) sec, message FROM sync_log ORDER BY seq DESC LIMIT 20;
```

## 接口示例

```bash
curl http://127.0.0.1:3021/healthz

curl -X POST http://127.0.0.1:3021/daily -H "Content-Type: application/json" \
  -d '{"symbols":["600519.SH","sz000001"],"start_time":"2026-01-01T00:00:00","end_time":"2026-11-07T00:00:00"}'

curl -X POST http://127.0.0.1:3021/adj_factor -H "Content-Type: application/json" \
  -d '{"symbols":["600519.SH"],"start_time":"2025-01-01","end_time":"2026-11-07"}'

curl "http://127.0.0.1:3021/realtime"          # 全市场快照，symbols 参数忽略

curl -X POST http://127.0.0.1:3021/minute -H "Content-Type: application/json" \
  -d '{"symbols":["600519.SH"],"start_time":"2026-11-06","end_time":"2026-11-06","asset_type":"stock","period":"1m"}'

curl -X POST http://127.0.0.1:3021/financial -H "Content-Type: application/json" \
  -d '{"table":"metrics","symbols":["600519.SH","000001.SZ"],"latest":true}'   # metrics|income|balance_sheet|cash_flow|shares
```

返回恒为 `{"data": [...], "error": null|"..."}`。单位口径：价格元、`volume` 手、`amount` 元、
`change_pct`/`amplitude`/`turnover_rate` 小数制（0.0366 = 3.66%）、`ex_factor` = 除权前收/除权价（单次、非累积）。
symbol 输入容错 `000001` / `sz000001` / `000001.SZ`，输出恒 `000001.SZ` 形式。

## tickflow 侧接线

```powershell
# YAML 已就位（项目 dev 数据目录 + 运行实例实际使用的 DATA_DIR）
copy data\data_sources\local_tdx.yaml D:\9router\data_sources\local_tdx.yaml
curl -X POST http://127.0.0.1:3018/api/settings/data-sources/reload
curl http://127.0.0.1:3018/api/settings/data-sources   # custom 里应出现 local_tdx
```

然后设置页 → 数据源：日K / 除权因子 / 实时 / 分钟 / 财务 都选 `local_tdx`，「试拉测试」验证。

## 已知限制

1. vipdoc 无 `.lc1`，1 分钟线只能靠 7709 协议（`--minute-live`）；`/minute` 在库里没有 1m 时返回 5m 真实数据，并在 `error` 里写明降级，不冒充 1m。
2. vipdoc 各文件更新进度不一（实测多数到 2026-11-06，个别到 2026-11-03），最近 1~2 个交易日靠 `--daily` 协议补。
3. `.day` 价格固定 ÷100，3 位小数品种（部分可转债）有 0.001 级误差。
4. ETF/指数报价在 pytdx 侧存在量纲异常（实测 510300），realtime 只对股票可靠；BJ 代码 `get_security_list(2)` 无返回 → 北交所名称缺失（价格/量正常）。
5. DuckDB 单文件写读互斥：`--full/--minute` 写入期间服务读请求会返回 `db busy`（服务端 3 次退避重试），建议收盘后同步。
6. tickflow「设置 → 数据源 → 试拉」用的是固定的近 7 天窗口，因此 daily/adj_factor 在该窗口没有除权事件时返回 0 行属正常；financial 试拉不传 `table` 参数，服务按契约返回 `unknown table ''`，需直接 POST `/financial {"table":"metrics"}` 或在 tickflow 真实同步链路里验证。
7. THS / Wind 无客户端通道本机未落地 → `sync_log` 标 `skipped`，不产数据（`config.optional_sources` 配好 `probe_url` 后会自动探活）。