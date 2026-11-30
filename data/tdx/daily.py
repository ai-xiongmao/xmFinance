"""日线读取与周期重采样。"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from data.tdx import native
from data.tdx.config import TdxPaths
from data.tdx.constants import DAY_DTYPE, DAY_RECORD_SIZE, RESAMPLE_FREQ
from data.tdx.exceptions import DataFileMissing
from data.tdx.symbols import Symbol

DateLike = str | date | datetime | pd.Timestamp | None


class DailyReader:
    """读取 ``vipdoc/*/lday/*.day`` 日线文件。"""

    def __init__(self, paths: TdxPaths) -> None:
        self.paths = paths

    # ------------------------------------------------------------------ #
    # 文件定位
    # ------------------------------------------------------------------ #
    def locate(self, symbol: Symbol) -> Path:
        """返回日线文件路径，找不到时抛 :class:`DataFileMissing`。"""
        path = self.paths.daily_file(symbol.market, symbol.code)
        if path is None:
            raise DataFileMissing(f"本地没有 {symbol} 的日线数据（可能未下载或已退市）")
        return path

    def has_data(self, symbol: Symbol) -> bool:
        return self.paths.daily_file(symbol.market, symbol.code) is not None

    # ------------------------------------------------------------------ #
    # 读取
    # ------------------------------------------------------------------ #
    def read(
        self,
        symbol: Symbol,
        start: DateLike = None,
        end: DateLike = None,
        limit: int | None = None,
    ) -> pd.DataFrame:
        """读取日线。

        Args:
            symbol: 已解析的证券标识。
            start: 起始日期（含）。
            end: 结束日期（含）。
            limit: 仅保留最近 N 条（在日期过滤之后生效）。

        Returns:
            列为 ``datetime, open, high, low, close, amount, volume``，按日期升序。
        """
        path = self.locate(symbol)
        arr = native.read_records(
            path,
            DAY_DTYPE,
            DAY_RECORD_SIZE,
            limit=limit if (limit and not start and not end) else None,
            tail=True,
            paths=self.paths,
        )
        frame = native.day_frame(arr)
        # 记录实际命中的市场（代码可能按其它市场回退命中）
        actual_market = self.paths.market_of_file(path)
        frame.attrs["market"] = actual_market
        frame.attrs["symbol"] = f"{actual_market}{symbol.code}"
        return slice_frame(frame, start, end, limit)

    def latest(self, symbol: Symbol) -> dict[str, object] | None:
        """读取最后一根日线（不经 pandas，供全市场快照高频调用）。"""
        path = self.paths.daily_file(symbol.market, symbol.code)
        if path is None:
            return None

        arr = native.read_records(
            path, DAY_DTYPE, DAY_RECORD_SIZE, limit=2, tail=True, paths=self.paths
        )
        if arr.size == 0:
            return None

        last = arr[-1]
        prev = arr[-2] if arr.size > 1 else last
        raw_date = int(last["date"])
        close = round(float(last["close"]) / 100.0, 3)
        prev_close = round(float(prev["close"]) / 100.0, 3)
        return {
            "datetime": datetime(raw_date // 10000, raw_date // 100 % 100, raw_date % 100),
            "open": round(float(last["open"]) / 100.0, 3),
            "high": round(float(last["high"]) / 100.0, 3),
            "low": round(float(last["low"]) / 100.0, 3),
            "close": close,
            "amount": round(float(last["amount"]), 2),
            "volume": int(last["volume"]),
            "prev_close": prev_close,
            "change": round(close - prev_close, 3),
            "change_pct": round((close / prev_close - 1) * 100, 4) if prev_close else None,
        }

    def count(self, symbol: Symbol) -> int:
        return native.record_count(self.locate(symbol), DAY_RECORD_SIZE)


def slice_frame(
    frame: pd.DataFrame,
    start: DateLike = None,
    end: DateLike = None,
    limit: int | None = None,
) -> pd.DataFrame:
    """按日期区间裁剪，并保留最近 ``limit`` 条。"""
    if frame.empty:
        return frame

    result = frame
    if start is not None:
        result = result[result["datetime"] >= pd.Timestamp(start)]
    if end is not None:
        # 结束日期含当天：用次日零点做开区间比较
        end_ts = pd.Timestamp(end)
        if end_ts == end_ts.normalize():
            end_ts = end_ts + pd.Timedelta(days=1)
        result = result[result["datetime"] < end_ts]

    result = result.reset_index(drop=True)
    if limit and len(result) > limit:
        result = result.iloc[-limit:].reset_index(drop=True)
    return result


def resample(frame: pd.DataFrame, freq: str) -> pd.DataFrame:
    """把日线重采样为周/月/季/年线。

    * 开 = 区间内第一根开盘
    * 高/低 = 区间内极值
    * 收 = 区间内最后一根收盘
    * 量/额 = 区间求和
    * ``datetime`` 取区间内**最后一个交易日**（与通达信一致，不用自然月末）
    """
    if frame.empty:
        return frame.copy()

    rule = RESAMPLE_FREQ.get(freq)
    if rule is None:
        raise ValueError(f"不支持的重采样周期: {freq!r}")

    work = frame.copy()
    work["_period"] = work["datetime"].dt.to_period(rule)
    grouped = work.groupby("_period", sort=True, observed=True)

    result = grouped.agg(
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        amount=("amount", "sum"),
        volume=("volume", "sum"),
        datetime=("datetime", "last"),
    ).reset_index(drop=True)

    result = result[["datetime", "open", "high", "low", "close", "amount", "volume"]]
    result["volume"] = result["volume"].astype("int64")
    result["amount"] = np.round(result["amount"].astype("float64"), 2)
    return result.reset_index(drop=True)
