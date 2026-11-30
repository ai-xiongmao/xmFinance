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
| `data/backtest/commission.py` | `AshareCommission`：A 股佣金（万 2.5、最低 5 元）+ 印花税（卖出单边 0.05%）+ 过户费（双向万 0.1） |
| `data/backtest/constraints.py` | `AshareBroker`：A 股 T+1 与涨跌停约束 |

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
* **佣金与约束**：`run_backtest` 默认挂 `AshareCommission`（A 股费用）和 `AshareBroker`
  （T+1 + 涨跌停）。两者都可关闭：传 `commission=None` 清零费用，传 `broker=None` 回到无约束
  的 backtrader 默认 broker。

## A 股约束（`data/backtest/constraints.py`）

`AshareBroker` 继承 backtrader 的 `BackBroker`，覆盖 `buy` / `sell` 施加两条 A 股规则：

| 约束 | 规则 | 实现 |
| --- | --- | --- |
| **T+1** | 当日买入的标的当日不可卖 | 记录每标的「最近买入日」，`sell` 时若等于当前交易日则拒绝（返回 Rejected 订单） |
| **涨跌停** | 涨停买不进、跌停卖不出 | 按代码前缀判板块涨跌幅（主板 10% / 创业板·科创板 20% / 北交所 30%），市价单看当日 high/low 是否触及涨跌停价，限价单看委托价是否越界 |

注意点：

* 涨跌停对**市价单**用「当日最高/最低价是否触及涨跌停」判断，是**保守假设**——盘中封过板
  就算全天不可成交。对日线回测这是可接受的（避免「追涨停/杀跌停」的假成交）。
* 板块涨跌幅由代码前缀判定：`60`/`00` 主板 10%，`688`/`300`/`301` 为 20%，`8`/`4`/`9` 北交所 30%。
  ST 股 5% 与北交所新股的差异化规则未区分（可按需扩展 `price_limit_ratio`）。

## 测试

* `tests/test_backtest.py`：9 例，覆盖三口径折算、OHLC 同乘/量额不动、引擎分析器挂载、
  信号策略成交、指标库导出。
* `tests/test_commission.py`：6 例，覆盖佣金最低 5 元、印花税单边、过户费双向、`percabs` 修正。
* `tests/test_constraints.py`：7 例，覆盖涨跌幅比例判定、T+1 拒绝/放行、涨跌停拦截、正常交易不误伤。
* 全量套件 `pytest` 183 passed。
