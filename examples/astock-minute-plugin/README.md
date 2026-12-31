# a-stock-data 分钟 K 插件

将 [simonlin1212/a-stock-data](https://github.com/simonlin1212/a-stock-data) V3.11.2（固定提交 `e48df42f8ca9fdd1096016f12d1e2db3e1caf2c1`）§1.9 `ths_kline()` 适配为 Tick Stock Panel 的外部数据源插件。

## 能力与口径

- 只声明 `minute`，只接受 `freq="1m"`，不改变 `full_minute` 或其他能力路由。
- 支持 `.SH`、`.SZ`、`.BJ` 标准代码，以及上游支持的沪深北股票、ETF、指数等品种。
- OHLC 固定请求 `adjust_type=actual`（不复权原始价）；成交量由股/份除以 100 并向下取整为手；成交额保持元。
- 时间戳转换为北京时间 naive 墙钟。每个标的逐次请求、逐帧返回，不聚合全市场结果后再产出。
- 来源请求或结构异常抛出 `ProviderRequestError`；日线核对发现历史被截短也会报错。只有休市、停牌等确实无成交的情况返回空帧。
- 上游标称 1 分钟约近两个月（约 11,568 根），插件声明 40 个交易日的可选历史深度。量额只有约 8 位有效数字，精确对账需使用交易所数据。

## 安装

在本目录打包，ZIP 根目录直接包含清单和源码：

```bash
python -c "from pathlib import Path; from zipfile import ZipFile, ZIP_DEFLATED; p=Path('.'); z=ZipFile('../astock-minute-1.0.0.zip','w',ZIP_DEFLATED); [z.write(f,f.name) for f in p.iterdir() if f.is_file() and f.suffix in {'.py','.yaml','.md','.txt'}]; z.close()"
```

然后在「设置 → 导入与备份」上传 ZIP，安装后在「设置 → 数据源」对 `minute` 能力试拉并选择 **a-stock-data 分钟 K**。首次试拉建议用 `600519.SH`、`510300.SH`、`920982.BJ` 各一只；无需 Key。

## 来源与修改

上游版权归 Simon Lin 所有，采用 Apache License 2.0，完整许可证见 `LICENSE.txt`。本插件保留上游接口映射、字段检查、数值校验和历史深度核对思路，主要修改为：httpx 客户端、TSP 标准代码与 Polars 输出、股/份到手转换、只保留 1 分钟不复权路径，以及完全空响应的历史深度核对。详见 `NOTICE.txt`。
