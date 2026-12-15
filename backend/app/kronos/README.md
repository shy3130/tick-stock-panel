# Kronos 量价预测

对指定 A 股标的生成未来 K 线，并给出量价指标与中文解读。

- 页面：侧栏「Kronos 预测」（`/kronos`）
- 接口：`GET /api/kronos/status`、`POST /api/kronos/predict`、`POST /api/kronos/backtest`
- 周期：1/5/15/30/60 分钟、日线、月线
- 上下文：最近 32-512 根 K 线（模型 `max_context=512`）
- 预测：未来 1-60 根 K 线

## 运行依赖

Docker 镜像已内置 Kronos 推理依赖（CPU 版 PyTorch），不需要在镜像内另行安装；
GPU 用户可在源码环境自行安装匹配 CUDA 的 PyTorch，容器默认使用 CPU。**桌面安装包
不含 Kronos 推理依赖**，桌面用户首次使用需自行在 `backend` 目录执行
`uv sync --extra kronos` 后重启。**模型权重仍不在产物里**，首次预测会自动从 Hugging Face 下载
`NeoQuasar/Kronos-small`（约 99MB）和 `NeoQuasar/Kronos-Tokenizer-base`（约 16MB），
缓存到 `data/kronos/hub`；离线/内网用户请提前预热缓存目录，或设置
`TSP_KRONOS_MODEL` / `TSP_KRONOS_TOKENIZER` 指向本地模型目录。

源码运行的后端默认依赖仍不包含 PyTorch，`kronos` 位于 `backend/pyproject.toml` 的
可选 extra 中（`torch` 已固定为 `download.pytorch.org/whl/cpu` 的 CPU 轮子）：

```bash
cd backend
uv sync --extra kronos
# 同时需要开发/测试依赖时
uv sync --extra dev --extra kronos
```

不要用 `uv pip install -r requirements-kronos.txt` 单独安装：这些包不在锁文件的
默认依赖中，下一次 `uv sync` 会把它们从虚拟环境里剪掉，导致状态接口报依赖未安装、
预测接口返回 503。`requirements-kronos.txt` 仅保留作旧流程参考，内容与 `kronos`
extra 保持一致。

国内网络可使用 `HF_ENDPOINT=https://hf-mirror.com`；PyPI 镜像应只在安装期通过
`UV_DEFAULT_INDEX` / `UV_EXTRA_INDEX_URL` 或 uv 用户配置指定，不要改写 `uv.lock`。
默认自动选择 CUDA > MPS > CPU；可用 `TSP_KRONOS_DEVICE=cpu` 强制 CPU。

可选环境变量：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `TSP_KRONOS_MODEL` | `NeoQuasar/Kronos-small` | HF 仓库 ID 或本地模型目录 |
| `TSP_KRONOS_TOKENIZER` | `NeoQuasar/Kronos-Tokenizer-base` | HF 仓库 ID 或本地目录 |
| `TSP_KRONOS_DEVICE` | 自动 | `cpu` / `cuda:0` / `mps` |

本地模型目录需要包含 `config.json` 与 `model.safetensors`。

## 数据口径

- 股票/ETF/指数分别通过 `KlineRepository.resolve_asset_type` 与
  `get_daily_asset` / `get_minute_by_dates` 读取，不绕过数据源插件。
- 日线使用 enriched 前复权价格；分钟线沿用仓库读取时的复权投影。
- 分钟线按上午 09:30-11:30、下午 13:00-15:00 分桶，不跨午休。
- 月线由日线聚合：开=首日开、高=最高、低=最低、收=末日收、量额求和，日期取月末最后交易日。
- 未来时间轴按工作日近似（未扣除未来法定节假日）；月线取自然月末。它只用于预测坐标，
  不用于成交、回测或涨跌停判定。
- 日线预测结果按板块名义涨跌停上限做近似修正（主板 ±10%、创业板/科创板 ±20%、
  北交所 ±30%），触发时会在结果中标注；分钟线按月累计约束、月线不适用单日涨跌停，
  这两种周期只做非负和 OHLC 关系修正。

## 模型来源

`backend/app/kronos/model/` 是 [shiyu-coder/Kronos](https://github.com/shiyu-coder/Kronos)
的只读副本（MIT License，见 `model/LICENSE`），仅把导入改为相对导入。
模型输出为生成式采样均值；`sample_count>1` 会在模型内部平均多条路径，
不代表概率置信区间。


## 历史准确率回测

`POST /api/kronos/backtest` 使用原始未复权日 K，滚动起点评估日线预测。
每个窗口的上下文截止预测起点，真实对比只取起点之后的 K 线，避免未来函数。
结果同时给出模型 MAPE、随机游走基准 MAPE、相对基准、方向准确率、收益相关系数
和逐窗口明细。仅支持 A 股正股日线；单次窗口数和预测步长有上限。支持 `sample_count`
（1-10）、窗口上限 `max_windows`（1-120）以及可复现随机种子的 `seed`（默认 42）。
