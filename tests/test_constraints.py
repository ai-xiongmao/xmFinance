"""A 股交易约束（T+1 与涨跌停）的测试。"""

from __future__ import annotations

import pandas as pd
import pytest

import backtrader as bt

from data.backtest.constraints import (
    AshareBroker,
    is_limit_down,
    is_limit_up,
    price_limit_ratio,
)


def _frame(close: list[float], high: list[float] | None = None,
           low: list[float] | None = None) -> pd.DataFrame:
    """构造一份等长的日线 DataFrame（open=close，volume 固定）。"""
    n = len(close)
    high = high or [c for c in close]
    low = low or [c for c in close]
    idx = pd.date_range("2024-01-01", periods=n, freq="D")
    return pd.DataFrame({
        "trade_date": [d.strftime("%Y-%m-%d") for d in idx],
        "open": close,
        "high": high,
        "low": low,
        "close": close,
        "volume": [10000] * n,
        "amount": [0.0] * n,
        "adj_factor": [1.0] * n,
        "hfq_close": close,
    })


def _run(strategy, frame, cash=1_000_000.0) -> tuple[bt.Cerebro, bt.Strategy]:
    cerebro = bt.Cerebro(stdstats=False)
    cerebro.setbroker(AshareBroker())
    cerebro.broker.setcash(cash)
    cerebro.broker.setcommission(0.0)
    cerebro.addstrategy(strategy)
    from data.backtest.feed import AkshareFeed
    cerebro.adddata(AkshareFeed(dataname=frame, adjust="none"))
    results = cerebro.run()
    return cerebro, results[0]


# -- 涨跌幅比例 -----------------------------------------------------------

def test_price_limit_ratio_by_board():
    assert price_limit_ratio("sh600519") == pytest.approx(0.10)  # 沪主板
    assert price_limit_ratio("sz000001") == pytest.approx(0.10)  # 深主板
    assert price_limit_ratio("sz300750") == pytest.approx(0.20)  # 创业板
    assert price_limit_ratio("sh688981") == pytest.approx(0.20)  # 科创板
    assert price_limit_ratio("bj920418") == pytest.approx(0.30)  # 北交所


def test_is_limit_up_down():
    # 昨收 10，主板 10% → 涨停 11、跌停 9
    assert is_limit_up("sh600519", 10.0, 11.0)
    assert not is_limit_up("sh600519", 10.0, 10.99)
    assert is_limit_down("sh600519", 10.0, 9.0)
    assert not is_limit_down("sh600519", 10.0, 9.01)


# -- T+1 ------------------------------------------------------------------

def test_t_plus_1_rejects_same_day_sell():
    """T+1：当日买入的标的，同日卖出应被拒绝。

    直接驱动 broker 的 ``sell``：把 data 的最近买入日记成「当前交易日」，
    再调用 ``sell``，应返回 Rejected 订单。
    """
    from data.backtest.feed import AkshareFeed

    class Holder(bt.Strategy):
        pass

    cerebro = bt.Cerebro(stdstats=False)
    broker = AshareBroker()
    cerebro.setbroker(broker)
    cerebro.broker.setcash(1_000_000.0)
    cerebro.broker.setcommission(0.0)
    cerebro.addstrategy(Holder)
    data = AkshareFeed(dataname=_frame([10.0] * 5), adjust="none")
    cerebro.adddata(data)
    cerebro.run()

    # 模拟：把该 data 的最近买入日记成「当前 bar 的交易日」
    broker._bought_on[data] = data.datetime.date(0)
    assert broker._is_bought_today(data) is True

    # 同「日」卖出应被拒
    order = broker.sell(owner=cerebro.runstrats[0], data=data, size=100)
    assert order.status == order.Rejected
    assert order.info.get("rejected_reason") == "T+1"


def test_t_plus_1_allows_sell_next_day():
    """T+1：买入日之后（不同交易日）卖出，应放行。"""
    from data.backtest.feed import AkshareFeed

    class Holder(bt.Strategy):
        pass

    cerebro = bt.Cerebro(stdstats=False)
    broker = AshareBroker()
    cerebro.setbroker(broker)
    cerebro.broker.setcash(1_000_000.0)
    cerebro.broker.setcommission(0.0)
    cerebro.addstrategy(Holder)
    data = AkshareFeed(dataname=_frame([10.0] * 5), adjust="none")
    cerebro.adddata(data)
    cerebro.run()

    # 最近买入日设为一个「过去」的日期（非当前 bar 日期）
    import datetime as _dt
    broker._bought_on[data] = _dt.date(2020, 1, 1)
    assert broker._is_bought_today(data) is False
    # 卖出应被放行（不是当日买入）
    order = broker.sell(owner=cerebro.runstrats[0], data=data, size=100)
    assert order.status != order.Rejected


# -- 涨跌停 ----------------------------------------------------------------

def test_limit_up_blocks_buy():
    """涨停日买单（市价）无法成交。"""
    class BuyAtLimitUp(bt.Strategy):
        def __init__(self):
            self.bought = False

        def next(self):
            if len(self) == 3 and not self.position:
                self.buy(size=100)

        def notify_order(self, order):
            if order.status == order.Completed:
                self.bought = True

    # 第 3 根（index 2）：昨收 10，当日 high 触 11（涨停）→ 买不进
    frame = _frame(
        close=[10.0, 10.0, 11.0, 11.0, 11.0],
        high=[10.0, 10.0, 11.0, 11.0, 11.0],
        low=[10.0, 10.0, 10.0, 10.0, 10.0],
    )
    _, strat = _run(BuyAtLimitUp, frame)
    assert strat.bought is False
    assert strat.position.size == 0


def test_limit_down_blocks_sell():
    """跌停日卖单（市价）无法成交。"""
    class SellAtLimitDown(bt.Strategy):
        def __init__(self):
            self.sold = False

        def next(self):
            if len(self) == 2 and not self.position:
                self.buy(size=100)
            if self.position and len(self) == 3:
                self.sell(size=100)

        def notify_order(self, order):
            if order.status == order.Completed and order.isbuy() is False:
                self.sold = True

    # 第 3 根（index 2）：昨收 10，当日 low 触 9（跌停）→ 卖不出
    frame = _frame(
        close=[10.0, 10.0, 9.0, 9.0, 9.0],
        high=[10.0, 10.0, 10.0, 10.0, 10.0],
        low=[10.0, 10.0, 9.0, 9.0, 9.0],
    )
    _, strat = _run(SellAtLimitDown, frame)
    assert strat.sold is False
    assert strat.position.size == 100  # 仍持有，卖不掉


def test_normal_trade_unaffected():
    """正常行情下买卖不受约束影响。"""
    class Normal(bt.Strategy):
        def __init__(self):
            self.trades = 0

        def next(self):
            if len(self) == 2 and not self.position:
                self.buy(size=100)
            elif self.position and len(self) == 4:
                self.sell(size=100)

        def notify_order(self, order):
            if order.status == order.Completed:
                self.trades += 1

    frame = _frame([10.0, 10.1, 10.2, 10.3, 10.4])
    _, strat = _run(Normal, frame)
    assert strat.trades == 2  # 一买一卖
    assert strat.position.size == 0
