"""复权（前复权 / 后复权）计算。

对每个除权除息事件 ``e``（除权日 ``D``），设前收盘价 ``P``、每股分红 ``d``、
每股送转 ``s``、每股配股 ``p``、配股价 ``pj``，则理论除权价：

.. math::

    P_{ex} = \\frac{P - d + p \\cdot pj}{1 + s + p}

定义单次事件的**复权比率** ``r = P / P_ex``（通常 > 1）。于是：

* 后复权：``hfq_t = p_t × ∏_{e: date_e ≤ date_t} r_e``（最早的价格保持不变）
* 前复权：``qfq_t = p_t ÷ ∏_{e: date_e > date_t} r_e``（最新价格保持不变）

两者共用同一个"事件之后比率累乘"数组，只是取倒数关系，因此结果严格自洽。
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from data.tdx.constants import ADJUST_HFQ, ADJUST_MODES, ADJUST_NONE, ADJUST_QFQ

PRICE_COLUMNS = ("open", "high", "low", "close")
ADJUST_DECIMALS = 3


def event_ratios(df: pd.DataFrame, events: pd.DataFrame) -> list[tuple[int, float]]:
    """计算每个事件的 (K 线位置, 复权比率)。

    Args:
        df: 未复权的日线（需含 ``datetime``、``close``，按时间升序）。
        events: 除权除息事件（需含 ``datetime, dividend, songzhuan, peigu, peigujia``）。

    Returns:
        ``[(pos, ratio), ...]``，``pos`` 为该事件在 ``df`` 中的位置（第一根除权后的 K 线）。
    """
    if df.empty or events is None or events.empty:
        return []

    stamps = df["datetime"].to_numpy(dtype="datetime64[ns]")
    closes = df["close"].to_numpy(dtype="float64")

    ordered = events.sort_values("datetime")
    result: list[tuple[int, float]] = []
    for row in ordered.itertuples(index=False):
        pos = int(np.searchsorted(stamps, np.datetime64(row.datetime, "ns"), side="left"))
        if pos <= 0 or pos >= len(df):
            # 事件早于首根 K 线，或在最后一根之后：对区间内价格无影响
            continue
        prev_close = float(closes[pos - 1])
        if prev_close <= 0:
            continue

        dividend = float(getattr(row, "dividend", 0.0) or 0.0)
        songzhuan = float(getattr(row, "songzhuan", 0.0) or 0.0)
        peigu = float(getattr(row, "peigu", 0.0) or 0.0)
        peigujia = float(getattr(row, "peigujia", 0.0) or 0.0)
        if peigu > 0 and peigujia <= 0:
            # 配股价缺失按市价处理，等价于不摊薄
            peigujia = prev_close

        denom = 1.0 + songzhuan + peigu
        ex_price = (prev_close - dividend + peigu * peigujia) / denom
        if ex_price <= 0 or not np.isfinite(ex_price):
            continue
        result.append((pos, prev_close / ex_price))
    return result


def factor_series(length: int, ratios: list[tuple[int, float]]) -> np.ndarray:
    """返回"该 K 线之后所有事件比率之积"数组，长度与 K 线一致。"""
    factors = np.ones(length, dtype="float64")
    for pos, ratio in ratios:
        factors[:pos] *= ratio
    return factors


def adjust(
    df: pd.DataFrame,
    events: pd.DataFrame,
    mode: str = ADJUST_NONE,
) -> pd.DataFrame:
    """对 OHLC 做复权，返回新的 DataFrame（不改动入参）。

    Args:
        df: 日线 DataFrame。
        events: 该证券的除权除息事件。
        mode: ``none`` / ``qfq`` / ``hfq``。
    """
    if mode not in ADJUST_MODES:
        raise ValueError(f"复权方式只支持 {ADJUST_MODES}，收到 {mode!r}")
    if mode == ADJUST_NONE or df.empty:
        return df.copy()

    ratios = event_ratios(df, events)
    if not ratios:
        return df.copy()

    length = len(df)
    factors = factor_series(length, ratios)
    total = float(np.prod([r for _, r in ratios], dtype="float64"))

    if mode == ADJUST_QFQ:
        multiplier = 1.0 / factors
    else:  # hfq
        multiplier = total / factors

    result = df.copy()
    for column in PRICE_COLUMNS:
        if column in result.columns:
            result[column] = np.round(
                result[column].to_numpy(dtype="float64") * multiplier, ADJUST_DECIMALS
            )
    result.attrs["adjust"] = mode
    result.attrs["adjust_events"] = len(ratios)
    return result
