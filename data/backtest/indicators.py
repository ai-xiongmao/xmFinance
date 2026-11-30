"""指标与信号策略 —— 重新导出 backtrader 全部内置指标，附组合辅助。

backtrader 自带了 **122 个内置指标**（``backtrader.indicators`` 包），本模块
不重复实现，而是：

1. 把它们全部 ``import`` 进来，让 ``from data.backtest import indicators`` 或
   ``from data.backtest.indicators import *`` 就能拿到完整指标库；
2. 提供几个「信号型策略」的便捷基类，把「指标 → 买卖信号」这一步封装起来，
   降低写策略的门槛（等价于 backtrader 的 ``SignalStrategy`` 用法）。

常见指标直接可用::

    from data.backtest.indicators import SMA, EMA, MACD, RSI, BollingerBands, CrossOver

    fast, slow = SMA(period=10), SMA(period=30)
    cross = CrossOver(fast, slow)   # 金叉/死叉信号

组合辅助::

    from data.backtest.indicators import SmaCross
    cerebro.addstrategy(SmaCross, fast=10, slow=30)
"""

from __future__ import annotations

import backtrader as bt

# 全量再导出 backtrader 的指标包（122 个内置指标）
from backtrader.indicators import *  # noqa: F401,F403


class SmaCross(bt.SignalStrategy):
    """双均线金叉/死叉 —— 最简信号策略示例。

    参数 ``fast`` / ``slow`` 是两条 SMA 的周期，默认 10 / 30。
    """

    params = (("fast", 10), ("slow", 30))

    def __init__(self):
        sma1 = bt.ind.SMA(period=self.p.fast)
        sma2 = bt.ind.SMA(period=self.p.slow)
        crossover = bt.ind.CrossOver(sma1, sma2)
        self.signal_add(bt.SIGNAL_LONG, crossover)


class MacdCross(bt.SignalStrategy):
    """MACD 柱上穿/下穿零轴 —— 信号策略示例。

    参数 ``period_me1`` / ``period_me2`` / ``period_signal`` 即 MACD 的标准三参。
    """

    params = (
        ("period_me1", 12),
        ("period_me2", 26),
        ("period_signal", 9),
    )

    def __init__(self):
        macd = bt.ind.MACD(
            period_me1=self.p.period_me1,
            period_me2=self.p.period_me2,
            period_signal=self.p.period_signal,
        )
        crossover = bt.ind.CrossOver(macd.macd, 0.0)
        self.signal_add(bt.SIGNAL_LONG, crossover)
