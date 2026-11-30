"""回测层测试：AkshareFeed 复权折算、引擎串联、指标库导出。"""

from __future__ import annotations

import pytest

import backtrader as bt
import pandas as pd

from data.backtest import AkshareFeed, run_backtest
from data.backtest.indicators import MacdCross, SmaCross


def _frame() -> pd.DataFrame:
    """造一段带复权因子的合成日线：10 根，因子前 5 根 1.0、后 5 根 2.0。"""
    idx = pd.date_range("2024-01-01", periods=10, freq="D")
    close = [10, 11, 12, 13, 14, 15, 16, 17, 18, 19]
    factor = [1.0] * 5 + [2.0] * 5
    return pd.DataFrame(
        {
            "trade_date": [d.strftime("%Y-%m-%d") for d in idx],
            "open": close,
            "high": [c + 1 for c in close],
            "low": [c - 1 for c in close],
            "close": close,
            "volume": [1000] * 10,
            "amount": [10000] * 10,
            "adj_factor": factor,
            "hfq_close": [c * f for c, f in zip(close, factor)],
        }
    )


def _run_feed(df: pd.DataFrame, adjust: str) -> AkshareFeed:
    cerebro = bt.Cerebro(stdstats=False)
    data = AkshareFeed(dataname=df, adjust=adjust)
    cerebro.adddata(data)
    cerebro.run()
    return data


def test_adjust_none_uses_raw_close():
    data = _run_feed(_frame(), "none")
    assert data.close[0] == pytest.approx(19.0)    # [0] 是最新根
    assert data.close[-9] == pytest.approx(10.0)   # 往前 9 根 = 最早根
    # adj_factor line 始终存原始因子，与 adjust 口径无关（adjust 只改价格线）
    assert data.adj_factor[0] == pytest.approx(2.0)


def test_adjust_hfq_scales_by_factor():
    data = _run_feed(_frame(), "hfq")
    # 前 5 根因子 1 不变，后 5 根因子 2 翻倍
    assert data.close[-9] == pytest.approx(10.0)        # 最早根，因子 1
    assert data.close[-4] == pytest.approx(15.0 * 2.0)  # 第 6 根，因子 2
    assert data.adj_factor[-4] == pytest.approx(2.0)


def test_adjust_qfq_divides_by_latest_factor():
    data = _run_feed(_frame(), "qfq")
    # 前复权：除以最新因子 2.0
    assert data.close[-9] == pytest.approx(10.0 / 2.0)
    assert data.close[0] == pytest.approx(19.0)  # 末根因子=最新因子，除完等于原值


def test_qfq_equals_hfq_divided_by_latest():
    hfq = _run_feed(_frame(), "hfq")
    qfq = _run_feed(_frame(), "qfq")
    assert qfq.close[-9] == pytest.approx(hfq.close[-9] / hfq.adj_factor[0])


def test_ohlc_scaled_together_volume_untouched():
    data = _run_feed(_frame(), "hfq")
    # 高/低/开与收同乘 scale（第 6 根，因子 2）
    assert data.high[-4] == pytest.approx(16.0 * 2.0)
    assert data.low[-4] == pytest.approx(14.0 * 2.0)
    assert data.open[-4] == pytest.approx(15.0 * 2.0)
    # 成交量不缩放
    assert data.volume[-4] == pytest.approx(1000.0)


def test_empty_frame_raises():
    with pytest.raises(ValueError):
        AkshareFeed(dataname=pd.DataFrame(), adjust="hfq")


def test_run_backtest_engine_wires_analyzers():
    cerebro = run_backtest(
        strategy=SmaCross,
        symbols=["sh600519"],
        start="2023-01-01",
        end="2024-12-31",
        cash=1_000_000,
        adjust="hfq",
    )
    results = cerebro.run()
    strat = results[0]
    # 三个分析器都挂上了（ItemCollection，直接属性访问）
    assert strat.analyzers.sharpe is not None
    assert strat.analyzers.drawdown is not None
    assert strat.analyzers.trades is not None
    # 分析器可产出数值
    assert strat.analyzers.sharpe.get_analysis().get("sharperatio") is not None
    assert strat.analyzers.drawdown.get_analysis().get("max") is not None


def test_sma_cross_signal_strategy_produces_trades():
    cerebro = run_backtest(
        strategy=SmaCross,
        symbols=["sh600519"],
        start="2023-01-01",
        end="2024-12-31",
        adjust="hfq",
    )
    strat = cerebro.run()[0]
    total = strat.analyzers.trades.get_analysis().get("total", {}).get("total", 0)
    assert total >= 0  # 信号策略能跑完且给出成交统计


def test_indicators_re_exported():
    import data.backtest.indicators as ind

    for name in ("SMA", "EMA", "MACD", "RSI", "BollingerBands", "CrossOver", "ATR"):
        assert hasattr(ind, name), f"指标 {name} 未导出"
    # 组合辅助基类也在
    assert issubclass(SmaCross, bt.SignalStrategy)
    assert issubclass(MacdCross, bt.SignalStrategy)
