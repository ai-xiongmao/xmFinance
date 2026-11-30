"""回测引擎封装 —— 一条命令把 feed + strategy + broker + analyzer 串起来。

backtrader 的 ``Cerebro`` 本身就是完整的引擎，本模块只做「项目视角」的收敛：

* 统一从 ``Store`` 读数据、构造 ``AkshareFeed``；
* 配置 A 股常用默认值（初始资金、佣金、无保证金的股票 broker）；
* 预挂最常用的绩效分析器（Sharpe / Drawdown / TradeAnalyzer）；
* 返回一个可以直接 ``run()`` 的 ``Cerebro``，跑完再取结果。

用法::

    from data.backtest import run_backtest
    from data.backtest.indicators import SmaCross

    cerebro = run_backtest(
        strategy=SmaCross,
        symbols=["sh600519", "sh600000"],
        start="2020-01-01", end="2024-12-31",
        cash=1000000, adjust="hfq",
    )
    results = cerebro.run()
"""

from __future__ import annotations

from typing import Any, Sequence

import backtrader as bt
from backtrader.analyzers import DrawDown, SharpeRatio, TradeAnalyzer

from data.backtest.commission import AshareCommission
from data.backtest.constraints import AshareBroker
from data.backtest.feed import AkshareFeed
from data.core.config import Settings
from data.store import Store

__all__ = ["run_backtest"]


def _default_store() -> Store:
    # 用 load() 读 var/config.json（storage=sqlite）；from_env() 只读环境变量、
    # 会落到默认的 parquet，读不到 sqlite 里的数据。
    return Store.from_config(Settings.load())


def run_backtest(
    strategy: type,
    symbols: Sequence[str],
    start: str | None = None,
    end: str | None = None,
    cash: float = 1_000_000.0,
    adjust: str = "hfq",
    store: Store | None = None,
    commission: bt.CommInfoBase | None = None,
    broker: bt.brokers.BackBroker | None = None,
    **cerebro_kwargs: Any,
) -> bt.Cerebro:
    """构造一个跑指定策略的 ``Cerebro``。

    参数
    ----
    strategy :
        backtrader 策略类（或其子类）。
    symbols :
        标的代码列表，如 ``["sh600519", "sh600000"]``。
    start / end :
        日期范围 ``YYYY-MM-DD``，透传给 ``Store.bars``。
    cash :
        初始资金，默认 100 万。
    adjust :
        复权口径，传给 ``AkshareFeed``。
    store :
        数据源，缺省用 ``Settings.load()`` 现建。
    commission :
        佣金模型，缺省用 :class:`AshareCommission`（A 股万 2.5 + 印花税 + 过户费）。
        传入 ``None`` 则清零（纯信号测试用）。
    broker :
        自定义 broker，缺省用 :class:`AshareBroker`（带 T+1 与涨跌停约束）。
        传入 ``None`` 则用 backtrader 默认 broker（无约束）。
    **cerebro_kwargs :
        其余透传给 ``cerebro.addstrategy``。
    """
    store = store or _default_store()

    cerebro = bt.Cerebro(stdstats=False)  # 关默认观察者，绩效看 analyzer
    cerebro.addstrategy(strategy, **cerebro_kwargs)

    for symbol in symbols:
        df = store.bars(symbol, start=start, end=end)
        data = AkshareFeed(dataname=df, adjust=adjust)
        cerebro.adddata(data, name=symbol)

    if broker is None:
        cerebro.setbroker(AshareBroker())
    else:
        cerebro.setbroker(broker)

    cerebro.broker.setcash(cash)
    if commission is None:
        cerebro.broker.setcommission(commission=0.0)
    else:
        cerebro.broker.addcommissioninfo(commission)

    cerebro.addanalyzer(SharpeRatio, _name="sharpe", timeframe=bt.TimeFrame.Days)
    cerebro.addanalyzer(DrawDown, _name="drawdown")
    cerebro.addanalyzer(TradeAnalyzer, _name="trades")

    return cerebro
