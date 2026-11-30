"""1 分钟 / 5 分钟线读取。"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import pandas as pd

from data.tdx import native
from data.tdx.config import TdxPaths
from data.tdx.constants import MIN_DTYPE, MIN_RECORD_SIZE
from data.tdx.exceptions import DataFileMissing
from data.tdx.symbols import Symbol

DateLike = str | date | datetime | pd.Timestamp | None

SUPPORTED_FREQS = (1, 5)


class MinuteReader:
    """读取 ``minline/*.lc1``（1 分钟）与 ``fzline/*.lc5``（5 分钟）。"""

    def __init__(self, paths: TdxPaths) -> None:
        self.paths = paths

    def locate(self, symbol: Symbol, freq: int = 1) -> Path:
        if int(freq) not in SUPPORTED_FREQS:
            raise ValueError(f"分钟周期只支持 1 或 5，收到 {freq!r}")
        path = self.paths.minute_file(symbol.market, symbol.code, freq=int(freq))
        if path is None:
            raise DataFileMissing(f"本地没有 {symbol} 的 {freq} 分钟线数据")
        return path

    def has_data(self, symbol: Symbol, freq: int = 1) -> bool:
        return self.paths.minute_file(symbol.market, symbol.code, freq=int(freq)) is not None

    def read(
        self,
        symbol: Symbol,
        freq: int = 1,
        start: DateLike = None,
        end: DateLike = None,
        limit: int | None = None,
    ) -> pd.DataFrame:
        """读取分钟线。

        返回列 ``datetime, open, high, low, close, amount, volume``，时间为该 K 线**结束**时刻
        （与通达信分钟线一致，例如 09:31 表示 09:30–09:31）。
        """
        path = self.locate(symbol, freq=freq)
        need_filter = start is not None or end is not None
        arr = native.read_records(
            path,
            MIN_DTYPE,
            MIN_RECORD_SIZE,
            limit=limit if (limit and not need_filter) else None,
            tail=True,
            paths=self.paths,
        )
        frame = native.min_frame(arr)
        actual_market = self.paths.market_of_file(path)
        frame.attrs["market"] = actual_market
        frame.attrs["symbol"] = f"{actual_market}{symbol.code}"

        if start is not None:
            frame = frame[frame["datetime"] >= pd.Timestamp(start)]
        if end is not None:
            end_ts = pd.Timestamp(end)
            if end_ts == end_ts.normalize():
                end_ts = end_ts + pd.Timedelta(days=1)
            frame = frame[frame["datetime"] < end_ts]

        frame = frame.reset_index(drop=True)
        if limit and len(frame) > limit:
            frame = frame.iloc[-limit:].reset_index(drop=True)
        return frame

    def count(self, symbol: Symbol, freq: int = 1) -> int:
        return native.record_count(self.locate(symbol, freq=freq), MIN_RECORD_SIZE)
