"""回测层：把本项目的日线数据接到 backtrader 回测引擎上。

三块能力，对应回测的最小闭环：

* :mod:`data.backtest.feed` —— ``AkshareFeed``，把 SQLite 里的日线 DataFrame
  映射成 backtrader 的 Data Feed（含复权口径折算）。
* :mod:`data.backtest.engine` —— ``run_backtest`` 工厂，一条命令把
  feed + strategy + broker + analyzer 串起来跑。
* :mod:`data.backtest.indicators` —— 重新导出 backtrader 全部内置指标，
  并提供组合辅助（信号型策略的快捷入口）。

设计约束：

* **复用 backtrader 的引擎与指标**，不重复造轮子；本层只做「项目数据 → backtrader
  约定」的适配与封装。
* **零数据拷贝**：``AkshareFeed`` 直接吃 ``Store.bars()`` 返回的 DataFrame，
  不写 CSV 中转。
* A 股的 T+1 / 涨跌停 / 单边印花税等约束，backtrader 原生佣金模型不覆盖，
  后续在 :mod:`data.backtest.commission` 里单独补（本阶段先不做）。
"""

from data.backtest.feed import AkshareFeed
from data.backtest.engine import run_backtest
from data.backtest.commission import AshareCommission

__all__ = ["AkshareFeed", "run_backtest", "AshareCommission"]
