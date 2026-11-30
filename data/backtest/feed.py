"""AkshareFeed —— 把本项目日线 DataFrame 接到 backtrader 的 Data Feed。

数据来源是 :meth:`data.store.Store.bars` 返回的 DataFrame，列固定为::

    open, high, low, close, volume, amount, adj_factor, hfq_close, ...

``trade_date`` 是 ``YYYY-MM-DD`` 字符串，按升序排列。

适配方式：在构造时**预处理**出一份新的 DataFrame —— 把 ``trade_date`` 变成
``datetime`` 索引、按「复权口径」折算 OHLC、把复权因子列名规整为 backtrader
能识别的 ``adj_factor``。随后交给 :class:`backtrader.feeds.PandasData` 按列名
自动加载，**不做任何底层 line 数组的二次重灌**。

复权口径（``adjust``）：

* ``"none"`` —— 直接用 ``close``（不复权），因子恒 1；
* ``"hfq"`` —— 用 ``hfq_close``（后复权），因子用 ``adj_factor``；
* ``"qfq"`` —— 前复权 = ``hfq_close / factor_最新``，由本类现算。

开高低收都用同一把 scale 缩放，成交量、成交额不动（与前端口径一致）。

用法::

    from data.store import Store
    from data.backtest import AkshareFeed

    store = Store.from_config(...)
    df = store.bars("sh600519", start="2020-01-01", end="2024-12-31")
    data = AkshareFeed(dataname=df, adjust="hfq")

    cerebro.adddata(data)
"""

from __future__ import annotations

import pandas as pd
from backtrader.feeds import PandasData

# DataFrame 列名 → backtrader line 名（本项目的列名本就与之一致，列出以求显式）
_COLUMN_MAP = {
    "open": "open",
    "high": "high",
    "low": "low",
    "close": "close",
    "volume": "volume",
    "openinterest": None,
    "adj_factor": "adj_factor",
}


def _prepare_frame(df: pd.DataFrame, adjust: str) -> pd.DataFrame:
    """把原始 bars DataFrame 预处理成 backtrader 可直接消费的形态。

    返回的 DataFrame：索引为 ``datetime``，列含 open/high/low/close/volume
    （已按口径折算）与 adj_factor（原始因子）。
    """
    if df.empty:
        raise ValueError("空的日线数据，无法构造 AkshareFeed")

    frame = df.copy()
    frame.index = pd.to_datetime(frame["trade_date"])

    close = frame["close"].astype(float)
    factor = (
        frame["adj_factor"].astype(float)
        if "adj_factor" in frame.columns
        else pd.Series(1.0, index=frame.index)
    )

    if adjust == "none":
        scale = pd.Series(1.0, index=frame.index)
    elif adjust == "qfq":
        latest = float(factor.iloc[-1]) if len(factor) else 1.0
        scale = factor / latest if latest else pd.Series(1.0, index=frame.index)
    else:  # "hfq"
        scale = factor

    for col in ("open", "high", "low", "close"):
        if col in frame.columns:
            frame[col] = frame[col].astype(float) * scale

    frame["adj_factor"] = factor
    return frame


class AkshareFeed(PandasData):
    """适配本项目的日线 DataFrame 到 backtrader。

    在 ``__init__`` 里用 :func:`_prepare_frame` 生成折算后的 DataFrame，
    再交给 PandasData 的列名自动加载机制。复权因子通过追加的 ``adj_factor``
    line 暴露，策略里用 ``self.data.adj_factor[0]`` 读取。

    参数
    ----
    adjust : {"none", "qfq", "hfq"}
        复权口径，默认 ``"hfq"``。
    """

    lines = ("adj_factor",)  # 追加一条复权因子 line

    params = (
        ("adjust", "hfq"),
        # 以下显式映射列名（PandasData 默认 -1 自动探测也能命中，写死更稳）
        ("open", "open"),
        ("high", "high"),
        ("low", "low"),
        ("close", "close"),
        ("volume", "volume"),
        ("openinterest", None),
        ("adj_factor", "adj_factor"),
    )

    def __init__(self):
        df = _prepare_frame(self.p.dataname, self.p.adjust)
        # 覆盖 dataname 为折算后的副本，PandasData 的列映射据此进行
        self.p.dataname = df
        super().__init__()
        self._name = getattr(df, "name", None)
