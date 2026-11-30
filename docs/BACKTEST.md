# 回测层（data/backtest）

把本项目已采集的 A 股日线数据接到 [backtrader](https://github.com/mementum/backtrader) 回测引擎上。
本层**不重复造轮子**，只做「项目数据 → backtrader 约定」的适配与封装；指标、引擎、分析器
全部复用 backtrader 内置实现。

## 模块

| 模块 | 职责 |
| --- | --- |
| `data/backtest/feed.py` | `AkshareFeed`：把 `Store.bars()` 的 DataFrame 映射成 backtrader Data Feed，含复权口径折算 |
| `data/backtest/engine.py` | `run_backtest`：一条命令串起 feed + strategy + broker + analyzer |
| `data/backtest/indicators.py` | 重新导出 backtrader 全部 122 个内置指标 + 信号策略基类 `SmaCross` / `MacdCross` |

## 复权口径

`AkshareFeed(dataname=df, adjust=...)` 支持三种口径，折算在构造时对 DataFrame 预处理完成，
开高低收同乘一把 scale，成交量/成交额不动：

* `"none"` —— 不复权，直接用 `close`；
* `"hfq"` —— 后复权，用 `hfq_close` 口径（等价于 `close × adj_factor`），**默认**；
* `"qfq"` —— 前复权，`hfq_close ÷ 最新因子`。

复权因子通过追加的 `adj_factor` line 暴露，策略里用 `self.data.adj_factor[0]` 读取；
该 line **始终存原始因子**，与 `adjust` 口径无关（`adjust` 只影响价格线）。

## 快速上手

```python
from data.backtest import run_backtest
from data.backtest.indicators import SmaCross

cerebro = run_backtest(
    strategy=SmaCross,          # 或任何 bt.Strategy 子类
    symbols=["sh600519", "sh600000"],
    start="2020-01-01", end="2024-12-31",
    cash=1_000_000, adjust="hfq",
)
results = cerebro.run()
strat = results[0]

# 绩效
strat.analyzers.sharpe.get_analysis().get("sharperatio")
strat.analyzers.drawdown.get_analysis().get("max", {}).get("drawdown")
strat.analyzers.trades.get_analysis().get("total", {}).get("total")
```

自定义指标直接在策略里写，无需本层额外封装：

```python
import backtrader as bt

class MyStrategy(bt.Strategy):
    def __init__(self):
        macd = bt.ind.MACD(self.data)
        self.cross = bt.ind.CrossOver(macd.macd, macd.signal)
    def next(self):
        if self.cross > 0 and not self.position:
            self.buy()
        elif self.cross < 0 and self.position:
            self.sell()
```

## 关键实现约定

* **数据后端**：`run_backtest` 用 `Settings.load()` 读 `var/config.json`（当前 `storage=sqlite`）。
  注意 `Settings.from_env()` 只读环境变量、会落到默认的 `parquet`，读不到 sqlite 数据——回测
  一律走 `load()`。
* **line 索引语义**：backtrader 的 `data.close[0]` 是**最新**一根，`data.close[-k]` 是往前 k 根。
* **佣金**：当前 `run_backtest` 里佣金清零（`setcommission(0.0)`）。A 股的单边印花税、过户费、
  以及 T+1 / 涨跌停约束 backtrader 原生不覆盖，需在 `data/backtest/commission.py` 单独补（待做）。

## 测试

`tests/test_backtest.py`：9 例，覆盖三口径折算、OHLC 同乘/量额不动、引擎分析器挂载、
信号策略成交、指标库导出。全量套件 `pytest` 170 passed。
