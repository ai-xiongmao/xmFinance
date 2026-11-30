"""A 股交易约束：T+1 与涨跌停。

backtrader 原生不认 A 股交易规则，这里通过继承 :class:`~backtrader.brokers.bbroker.BackBroker`
覆盖 ``buy`` / ``sell``，在订单提交前施加两条约束：

1. **T+1**：当日买入的标的当日不可卖出（``sell`` 被拒绝，返回 Rejected 订单）。
2. **涨跌停**：当订单价触及当日涨停 / 跌停价时无法成交。涨跌停价由「昨收 ×
   板块涨跌幅上限」推算，板块按代码前缀判定。

实现要点
--------
- T+1 用一个「今日已买入标的集合」记录，每个新交易日（``datetime`` 变化）清空。
- 涨跌幅上限：沪/深主板 10%、科创板(68)/创业板(30) 20%、北交所(8/4/9) 30%。
- 对**市价单**，若当日最高价已触及涨停（买单）或最低价已触及跌停（卖单），
  视为无法成交（A 股涨跌停板处挂单排不到）；对**限价单**，价格越界直接拒绝。
"""

from __future__ import annotations

import datetime as _dt

import backtrader as bt
from backtrader.brokers.bbroker import BackBroker

__all__ = ["AshareBroker", "price_limit_ratio", "is_limit_up", "is_limit_down"]


def price_limit_ratio(symbol: str) -> float:
    """按股票代码前缀返回涨跌幅上限（比例，如 0.10 表示 10%）。

    识别不到时回落到主板 10%。
    """
    s = (symbol or "").lower()
    # 去掉可能的前缀（sh/sz/bj），只看数字段
    code = s
    for pfx in ("sh", "sz", "bj"):
        if code.startswith(pfx):
            code = code[len(pfx):]
            break
    if not code:
        return 0.10
    first = code[0]
    # 北交所：8 / 4 / 9 开头
    if first in ("4", "8", "9"):
        return 0.30
    # 科创板 688 / 创业板 300
    if code.startswith("688") or code.startswith("300") or code.startswith("301"):
        return 0.20
    return 0.10


def is_limit_up(symbol: str, prev_close: float, price: float) -> bool:
    """判断 ``price`` 是否触及（或超出）涨停价。"""
    if prev_close <= 0:
        return False
    return price >= prev_close * (1.0 + price_limit_ratio(symbol))


def is_limit_down(symbol: str, prev_close: float, price: float) -> bool:
    """判断 ``price`` 是否触及（或超出）跌停价。"""
    if prev_close <= 0:
        return False
    return price <= prev_close * (1.0 - price_limit_ratio(symbol))


class AshareBroker(BackBroker):
    """带 T+1 与涨跌停约束的 A 股回测 broker。

    用法：在 ``run_backtest`` 里 ``cerebro.setbroker(AshareBroker())``（已默认启用）。
    """

    params = (
        # 涨跌停约束开关
        ("limit_up_down", True),
        # T+1 约束开关
        ("t_plus_1", True),
    )

    def __init__(self):
        super().__init__()
        # 每个标的的「最近买入日」（T+1 用），key = data 对象，value = 买入日期
        self._bought_on: dict = {}

    def _is_bought_today(self, data) -> bool:
        """判断该标的是否在「当前 bar 对应的交易日」内买入过。"""
        bought = self._bought_on.get(data)
        if bought is None:
            return False
        return bought == data.datetime.date(0)

    # -- 涨跌停判定：基于当前 bar 的昨收与当日高低价 ------------------------

    def _bar_blocked_buy(self, data) -> bool:
        """买单是否被涨停阻挡（市价单视角：当日最高触及涨停则买不进）。"""
        prev_close = data.close[-1]
        if prev_close <= 0:
            return False
        limit_up = prev_close * (1.0 + price_limit_ratio(data._name))
        return data.high[0] >= limit_up

    def _bar_blocked_sell(self, data) -> bool:
        """卖单是否被跌停阻挡（市价单视角：当日最低触及跌停则卖不出）。"""
        prev_close = data.close[-1]
        if prev_close <= 0:
            return False
        limit_down = prev_close * (1.0 - price_limit_ratio(data._name))
        return data.low[0] <= limit_down

    # -- 覆盖 buy / sell ----------------------------------------------------

    def buy(self, owner, data, size, price=None, plimit=None, exectype=None,
            valid=None, tradeid=0, oco=None, trailamount=None,
            trailpercent=None, **kwargs):
        if self.p.limit_up_down:
            if exectype in (None, bt.Order.Market):
                # 市价单：当日已封涨停 → 买不进
                if self._bar_blocked_buy(data):
                    return self._reject(owner, data, size, isbuy=True,
                                        reason="涨停")
            else:
                # 限价单：委托价越界 → 拒绝
                px = price if price is not None else plimit
                if px is not None and is_limit_up(data._name, data.close[-1], px):
                    return self._reject(owner, data, size, isbuy=True,
                                        reason="涨停")
        return super().buy(owner, data, size, price=price, plimit=plimit,
                           exectype=exectype, valid=valid, tradeid=tradeid,
                           oco=oco, trailamount=trailamount,
                           trailpercent=trailpercent, **kwargs)

    def sell(self, owner, data, size, price=None, plimit=None, exectype=None,
             valid=None, tradeid=0, oco=None, trailamount=None,
             trailpercent=None, **kwargs):
        # T+1：当日买入的标的不可卖
        if self.p.t_plus_1 and self._is_bought_today(data):
            return self._reject(owner, data, size, isbuy=False, reason="T+1")
        if self.p.limit_up_down:
            if exectype in (None, bt.Order.Market):
                if self._bar_blocked_sell(data):
                    return self._reject(owner, data, size, isbuy=False,
                                        reason="跌停")
            else:
                px = price if price is not None else plimit
                if px is not None and is_limit_down(data._name, data.close[-1], px):
                    return self._reject(owner, data, size, isbuy=False,
                                        reason="跌停")
        return super().sell(owner, data, size, price=price, plimit=plimit,
                            exectype=exectype, valid=valid, tradeid=tradeid,
                            oco=oco, trailamount=trailamount,
                            trailpercent=trailpercent, **kwargs)

    def _reject(self, owner, data, size, isbuy, reason):
        """构造一个被拒绝的订单，标记状态并送入 broker 通知队列。"""
        cls = bt.BuyOrder if isbuy else bt.SellOrder
        order = cls(owner=owner, data=data, size=size)
        order.addinfo(rejected_reason=reason)
        order.reject(self)
        # 让 broker 通知策略（走标准的 notify 流程，notify_order 里可见）
        self.notify(order)
        return order

    # -- 记录买入（供 T+1 判定）-------------------------------------------

    def _execute(self, order, *args, **kwargs):
        """在真正成交后，记录买入标的的成交日期。

        注意：必须透传并返回父类 ``_execute`` 的返回值（剩余现金），否则
        ``check_submitted`` 里的 ``cash`` 会变成 ``None`` 导致崩溃。
        """
        ret = super()._execute(order, *args, **kwargs)
        if order.isbuy() and order.status == order.Completed:
            self._bought_on[order.data] = order.data.datetime.date(0)
        return ret
