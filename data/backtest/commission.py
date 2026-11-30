"""A 股佣金与交易成本模型。

backtrader 原生的 ``CommInfoBase`` 只支持「按比例」或「按固定额」两种简单佣金，
不覆盖 A 股的「比例佣金 + 最低收费 + 印花税（卖出单边）+ 过户费（双向）」组合。
本模块自定义 :class:`AshareCommission`，通过覆盖 ``_getcommission`` 一次性算清。

现行标准（2026 年，可调）：

====================  ============  ====================
项目                  费率          说明
====================  ============  ====================
佣金                  万 2.5        买卖双向，不足 5 元按 5 元
印花税                0.05%         仅卖出单边（2023-08 起）
过户费                0.001%        沪深双向（万 0.1）
====================  ============  ====================

用法::

    import backtrader as bt
    from data.backtest.commission import AshareCommission

    cerebro = bt.Cerebro()
    cerebro.broker.addcommissioninfo(
        AshareCommission(commission=0.00025, stamp_duty=0.0005, transfer_fee=0.00001)
    )
"""

from __future__ import annotations

import backtrader as bt


class AshareCommission(bt.CommInfoBase):
    """A 股佣金：比例佣金（最低 5 元）+ 印花税（卖）+ 过户费（双向）。

    参数
    ----
    commission : float
        佣金比例，默认 0.00025（万 2.5）。
    min_commission : float
        单笔最低佣金，默认 5.0 元。
    stamp_duty : float
        印花税率，默认 0.0005（卖出单边）。
    transfer_fee : float
        过户费率，默认 0.00001（万 0.1，双向）。
    """

    params = (
        ("commission", 0.00025),
        ("min_commission", 5.0),
        ("stamp_duty", 0.0005),
        ("transfer_fee", 0.00001),
        ("stocklike", True),  # 股票按「股数 × 价格」计
        ("commtype", bt.CommInfoBase.COMM_PERC),
        ("percabs", True),  # 关键：佣金已是小数比例（0.00025=万2.5），不要再除 100
    )

    def _getcommission(self, size, price, pseudoexec):
        """返回单笔成交的合计费用（佣金 + 印花税 + 过户费）。"""
        # size 正=买入，负=卖出
        abs_size = abs(size)
        turnover = abs_size * price  # 成交额

        # 1) 佣金：比例，且有最低收费
        commission = turnover * self.p.commission
        commission = max(commission, self.p.min_commission)

        # 2) 印花税：仅卖出（size < 0）
        stamp = turnover * self.p.stamp_duty if size < 0 else 0.0

        # 3) 过户费：双向
        transfer = turnover * self.p.transfer_fee

        return commission + stamp + transfer
