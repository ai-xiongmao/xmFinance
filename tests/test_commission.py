"""A 股佣金模块测试。"""

from __future__ import annotations

import pytest

from data.backtest.commission import AshareCommission


def _comm(**kw) -> AshareCommission:
    return AshareCommission(**kw)


def test_commission_percent_with_minimum():
    """佣金按比例，但不足 5 元按 5 元。"""
    c = _comm(commission=0.00025, min_commission=5.0, stamp_duty=0.0, transfer_fee=0.0)
    # 成交额 100 万 × 万 2.5 = 250 元，超过最低 5 元 → 按比例
    assert c._getcommission(10000, 100.0, False) == pytest.approx(250.0)
    # 成交额 1 万 × 万 2.5 = 2.5 元，不足 5 元 → 按 5 元
    assert c._getcommission(100, 100.0, False) == pytest.approx(5.0)


def test_stamp_duty_sell_only():
    """印花税仅卖出（size<0）收取。"""
    c = _comm(commission=0.0, min_commission=0.0, stamp_duty=0.0005, transfer_fee=0.0)
    turnover = 10000 * 100.0  # 100 万
    assert c._getcommission(10000, 100.0, False) == pytest.approx(0.0)      # 买：无印花税
    assert c._getcommission(-10000, 100.0, False) == pytest.approx(turnover * 0.0005)  # 卖：0.05%


def test_transfer_fee_both_sides():
    """过户费双向收取。"""
    c = _comm(commission=0.0, min_commission=0.0, stamp_duty=0.0, transfer_fee=0.00001)
    turnover = 10000 * 100.0
    fee = turnover * 0.00001
    assert c._getcommission(10000, 100.0, False) == pytest.approx(fee)   # 买
    assert c._getcommission(-10000, 100.0, False) == pytest.approx(fee)  # 卖


def test_full_sell_cost_breakdown():
    """卖出一笔：佣金 + 印花税 + 过户费 三者叠加。"""
    c = _comm(commission=0.00025, min_commission=5.0, stamp_duty=0.0005, transfer_fee=0.00001)
    turnover = 10000 * 100.0
    expected = turnover * 0.00025 + turnover * 0.0005 + turnover * 0.00001
    assert c._getcommission(-10000, 100.0, False) == pytest.approx(expected)


def test_full_buy_no_stamp():
    """买入一笔：佣金 + 过户费，无印花税。"""
    c = _comm(commission=0.00025, min_commission=5.0, stamp_duty=0.0005, transfer_fee=0.00001)
    turnover = 10000 * 100.0
    expected = turnover * 0.00025 + turnover * 0.00001
    assert c._getcommission(10000, 100.0, False) == pytest.approx(expected)


def test_min_commission_dominates_small_trade():
    """小额交易：最低 5 元佣金盖过比例佣金。"""
    c = _comm(commission=0.00025, min_commission=5.0, stamp_duty=0.0005, transfer_fee=0.00001)
    # 100 股 × 10 元 = 1000 元成交额，佣金 0.25 元 → 按 5 元；卖出再加印花税 0.5 + 过户费 0.01
    cost = c._getcommission(-100, 10.0, False)
    assert cost == pytest.approx(5.0 + 1000 * 0.0005 + 1000 * 0.00001)
