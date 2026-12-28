# AI 策略生成精简指南

只生成一个完整 Python 策略文件，直接输出代码，不要输出 Markdown 解释。

## 必须遵守

1. Polars/历史/分钟策略限用 `polars/datetime`；矩阵策略限用 `numpy/app.backtest.matrix`。
2. AI 策略位于 `data/strategies/ai/`，`META.id` 用指定的 `ai_` ID。
3. 禁止文件读写和 `open/exec/eval/__import__/getattr/…` 等危险调用；含 `__x__` 的名字/字符串(含拼接)与 `pl.os/np.lib` 等模块句柄一律禁用。
4. `META.params` 只放可调项：必填 `id/label/type/default`；数值项加 `min/max/step`，select 加 `options`。
5. `META.scoring` 使用真实数值字段或 `ma20_bias`；分钟策略可用函数返回的数值列，非空时权重和为 1.0。
6. `ENTRY_SIGNALS/EXIT_SIGNALS` 只填写文末「当前可用信号」中的已注册信号，自行创建的列名不能作为注册信号使用。无匹配项时用空列表，并在过滤函数中实现入场条件，用 `MAX_HOLD_DAYS/STOP_LOSS/TAKE_PROFIT` 表达持有期、止损和止盈。
7. `RULES` 用中文列出至少 3 条核心逻辑。
8. 优先 Polars 向量化，避免逐行循环。
9. `META` 须为顶层字面量字典（可用 `META: dict = {...}`），禁止改名或动态构造。

## 文件结构

```python
"""策略简短描述"""
import polars as pl

META = {
    "id": "ai_xxxxxxxxxxxx",
    "name": "策略中文名",
    "description": "一句话说明策略逻辑",
    "tags": ["标签"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "basic_filter": {
        "price_min": 3,
        "price_max": 200,
        "market_cap_min": 10e8,
        "amount_min": 0.5e8,
        "exclude_st": True,
        "exclude_new_days": 30,
    },
    "params": [],  # type: float/int/bool/select/date/string；float/int 带 min/max/step
    "scoring": {},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}

EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = []
EXIT_SIGNALS = []
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 20

RULES = """
1. 规则一
2. 规则二
3. 规则三
"""

def filter(df: pl.DataFrame, params: dict) -> pl.Expr:
    return pl.lit(True)
```

## 何时使用 filter_history

普通 `filter()` 只判断当日数据。规则涉及以下场景时必须使用 `filter_history(df, params) -> pl.DataFrame`：

- 最近 N 天内出现过某事件。
- 涨停后的第 X 天、上次涨停价、前高、前低。
- 连续 N 天阴跌/阳线等时序逻辑。
- 任何需要多日数据才能判断的条件。

历史窗口策略要声明：

```python
LOOKBACK_DAYS = 8
EXECUTION_BACKEND = "python_history_legacy"

def filter_history(df: pl.DataFrame, params: dict) -> pl.DataFrame:
    if df.is_empty() or "date" not in df.columns:
        return df
    hist = df.sort(["symbol", "date"]).with_columns([
        pl.col("close").shift(1).over("symbol").alias("_prev_close"),
    ])
    return hist.filter(pl.col("close") > pl.col("_prev_close"))
```

使用 `filter_history()` 时必须同时声明其读取的最终公开字段，例如：

```python
REQUIRED_FEATURES = {"ma20", "momentum_20d"}
```

`filter_history()` 必须返回所有匹配行，不要只过滤最新日期；回测需要全区间命中。

## matrix_native 文件结构

当请求明确指定 `matrix_native` 时，不得生成 `filter()` 或 `filter_history()`：

```python
import numpy as np
from app.backtest.matrix import (
    MarketDataMatrix,
    SignalMatrix,
    make_signal_matrix,
    matrix_feature,
)

META = {
    "id": "custom_matrix_example",
    "name": "矩阵示例",
    "description": "...",
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "matrix_native"

class ExampleMatrixStrategy:
    def required_fields(self) -> frozenset[str]:
        return frozenset({"close", "ma20"})

    def required_warmup_bars(self, params: dict) -> int:
        return 60

    def compute_signals(self, market: MarketDataMatrix, params: dict) -> SignalMatrix:
        entry = market.close > matrix_feature(market, "ma20")
        return make_signal_matrix(market.shape, entry=entry.astype(np.uint8))

MATRIX_STRATEGY = ExampleMatrixStrategy()
```

**date 参数先转换再与 Polars Date 列比较**（JSON 值是字符串）：

```python
from datetime import date as _date
anchor_raw = params.get("anchor_date", "2024-01-01")
anchor_date = _date.fromisoformat(anchor_raw) if isinstance(anchor_raw, str) else anchor_raw
# 之后才能: pl.col("date") == anchor_date  或  pl.col("date") > anchor_date
```

## minute_filter 分钟策略

分钟条件使用独立入口。工作台回测支持 A 股和 ETF。ETF 分钟回测声明 `asset_types = ["etf"]`，函数返回入场信号，回测页控制 T+0 定时离场、止盈止损、限价、排队和仓位。选策略信号限价时入场行提供未复权 `limit_price` 或 `sell_limit_price`，精确到 0.001 元。输入是当日分钟 K 窗口，列为
`symbol/datetime/open/high/low/close/volume/amount`，按 `symbol/datetime` 排序。
datetime 是北京时间墙钟，volume 为手，amount 为元，价格沿用仓库的复权口径。

```python
import polars as pl

META = {
    "id": "ai_minute_example", "name": "分钟示例", "asset_types": ["stock"],
    "timeframes": ["1m"], "params": [], "scoring": {}, "basic_filter": {"enabled": False},
}
EXECUTION_BACKEND = "minute_filter"
ENTRY_SIGNALS = []
EXIT_SIGNALS = []

def filter_minute_history(df: pl.DataFrame, params: dict) -> pl.DataFrame:
    return df.sort(["symbol", "datetime"]).group_by("symbol").agg(
        close=pl.col("close").last(), last_datetime=pl.col("datetime").last(),
    )
```

- 返回每标的一行，含 symbol、close、last_datetime；条件公式在函数内计算。
- 单分钟涨幅用本分钟收盘/上一分钟收盘-1；前20分钟均量用 volume.shift(1).rolling_mean(20)，分组后计算，不含当前根。
- 窗口按标的、交易日、上下午会话分组；不足根数、零基准或缺口时不触发。
- 运行数据可能含未完成分钟，实盘需按北京时间过滤当前分钟；回测只能使用触发时刻及以前的数据。
- 日线指标不在分钟帧中。需要日线条件时声明 META.daily_history_bars（1..250），入口增加关键字参数 daily=None；由引擎注入日线窗口。
- 分钟 scoring 可引用函数返回的数值列，权重仍须和为1；不要直接使用分钟帧没有的日线评分字段。
- 编写分钟策略、单次执行与持续监控是不同入口。持续分钟策略提醒目前尚未接入监控中心，保存或运行成功不表示已开始自动监听。

## 日线常用字段

通用：`symbol`, `date`, `name`

日线涨跌幅 change_pct 为小数（0.04 表示 4%），换手率 turnover_rate 为百分点（5 表示 5%）。change_pct_min/max 建议声明 `"unit": "ratio"`，步长 0.01，标签可写「涨幅下限（小数，0.03 表示 3%）」，用参数直接比较。若沿用百分数输入（4 代表 4%），只把参数除以 100 一次。切勿按数值大小猜测单位。

价格：`open`, `high`, `low`, `close`, `raw_close`, `raw_high`, `raw_low`, `prev_close`, `change_pct`, `change_amount`, `amount`, `amplitude`

均线：`ma5`, `ma10`, `ma20`, `ma30`, `ma60`, `ema5`, `ema10`, `ema20`, `ema30`, `ema60`

技术指标：`macd_dif`, `macd_dea`, `macd_hist`, `boll_upper`, `boll_lower`, `kdj_k`, `kdj_d`, `kdj_j`, `rsi_6`, `rsi_14`, `rsi_24`, `atr_14`

量能：`volume`, `vol_ma5`, `vol_ma10`, `vol_ratio_5d`, `turnover_rate`

动量与波动：`momentum_5d`, `momentum_10d`, `momentum_20d`, `momentum_30d`, `momentum_60d`, `annual_vol_20d`, `high_60d`, `low_60d`

虚拟评分：`ma20_bias = close / ma20 - 1` 仅在内存计算。评分可直接用 `ma20_bias`，日线筛选建议用 `pl.col("close") / pl.col("ma20") - 1`，排除均线为空或非正的行。

涨跌停：`consecutive_limit_ups`, `consecutive_limit_downs`

市值相关：`total_shares`, `float_shares`，可用 `close * total_shares` 估算总市值。

## 信号使用

可用信号由文末的实时目录提供。信号列是布尔值，使用时加 `.fill_null(False)`。有 `signal_` 或 `csg_` 前缀的完整列名可直接写入信号列表。

涨跌停策略优先使用稳定列 `consecutive_limit_ups >= 1`。

## 不可直接引用的数据

以下数据不在 enriched DataFrame 中，策略代码不能直接引用：财务数据、扩展数据、概念/行业/人气排名/资金流向、盘中分时价、五档盘口。
