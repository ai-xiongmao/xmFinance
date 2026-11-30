"""通达信二进制行情文件的解码。

三种文件都是 32 字节定长记录，用 numpy 结构化 dtype 一次性映射，
再向量化换算成 ``pandas.DataFrame``：

* ``.day``  —— 日线：日期 YYYYMMDD、价格 *100 的整数、成交额 float32、成交量
* ``.lc1``  —— 1 分钟线：日期位压缩、时间 = 当日分钟数、价格 float32
* ``.lc5``  —— 5 分钟线：与 lc1 完全同构

所有函数只做内存计算，文件读取由 :class:`~data.tdx.config.TdxPaths` 负责（只读）。
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
import pandas as pd

from data.tdx.config import open_readonly
from data.tdx.constants import (
    DAY_DTYPE,
    DAY_RECORD_SIZE,
    MIN_DTYPE,
    MIN_RECORD_SIZE,
    MIN_YEAR_BASE,
)
from data.tdx.exceptions import ParseError

if TYPE_CHECKING:  # pragma: no cover
    from data.tdx.config import TdxPaths

# 价格保留 3 位小数：股票 2 位、可转债 3 位都能覆盖，同时消除 float32 尾差
PRICE_DECIMALS = 3


def _trailing_records(raw: bytes, dtype: np.dtype) -> np.ndarray:
    """把字节串映射为结构化数组，自动丢弃不完整的尾部字节。"""
    if not raw:
        return np.empty(0, dtype=dtype)
    size = dtype.itemsize
    usable = len(raw) - len(raw) % size
    if usable == 0:
        raise ParseError(f"文件长度 {len(raw)} 不足一条记录（{size} 字节）")
    return np.frombuffer(raw, dtype=dtype, count=usable // size)


def read_records(
    path: str | Path,
    dtype: np.dtype,
    record_size: int,
    limit: int | None = None,
    tail: bool = False,
    paths: "TdxPaths | None" = None,
) -> np.ndarray:
    """读取定长记录数组。

    Args:
        path: 数据文件路径。
        dtype: numpy 结构化 dtype。
        record_size: 单条记录字节数。
        limit: 只取**最近** N 条记录。
        tail: ``True`` 时从文件尾部 seek 读取（快照场景，避免整文件读入）。
        paths: 传入 :class:`~data.tdx.config.TdxPaths` 可走只读守卫；缺省时仍为 ``rb`` 模式。

    Returns:
        结构化数组，按文件原始顺序（时间升序）。
    """
    target = Path(path)
    if not target.is_file():
        raise ParseError(f"数据文件不存在: {target}")

    opener = paths.open_binary if paths is not None else open_readonly

    total = target.stat().st_size
    if total < record_size:
        return np.empty(0, dtype=dtype)

    if tail and limit:
        want = min(limit, total // record_size)
        with opener(target) as fh:
            fh.seek(total - want * record_size)
            raw = fh.read(want * record_size)
        return _trailing_records(raw, dtype)

    with opener(target) as fh:
        raw = fh.read()

    arr = _trailing_records(raw, dtype)
    if limit and limit < len(arr):
        arr = arr[-limit:]
    return arr


def record_count(path: str | Path, record_size: int) -> int:
    """统计文件内的记录条数。"""
    target = Path(path)
    if not target.is_file():
        return 0
    return target.stat().st_size // record_size


def day_frame(arr: np.ndarray) -> pd.DataFrame:
    """把日线结构化数组转换为 DataFrame（升序）。"""
    if arr.size == 0:
        return _empty_day_frame()

    dates = pd.to_datetime(arr["date"].astype("U8"), format="%Y%m%d", errors="coerce")
    frame = pd.DataFrame(
        {
            "datetime": dates,
            "open": np.round(arr["open"].astype("float64") / 100.0, PRICE_DECIMALS),
            "high": np.round(arr["high"].astype("float64") / 100.0, PRICE_DECIMALS),
            "low": np.round(arr["low"].astype("float64") / 100.0, PRICE_DECIMALS),
            "close": np.round(arr["close"].astype("float64") / 100.0, PRICE_DECIMALS),
            "amount": np.round(arr["amount"].astype("float64"), 2),
            "volume": arr["volume"].astype("int64"),
        }
    )
    frame = frame[frame["datetime"].notna()].reset_index(drop=True)
    return frame.sort_values("datetime", kind="stable").reset_index(drop=True)


def min_frame(arr: np.ndarray) -> pd.DataFrame:
    """把分钟线结构化数组转换为 DataFrame（升序）。"""
    if arr.size == 0:
        return _empty_min_frame()

    raw_date = arr["date"].astype("int64")
    year = (raw_date >> 11) + MIN_YEAR_BASE
    month = (raw_date >> 7) & 0x0F
    day = raw_date & 0x1F

    minutes = arr["time"].astype("int64")
    hour = minutes // 60
    minute = minutes % 60

    stamps = pd.to_datetime(
        {
            "year": year,
            "month": month,
            "day": day,
            "hour": hour,
            "minute": minute,
        },
        errors="coerce",
    )
    frame = pd.DataFrame(
        {
            "datetime": stamps,
            "open": np.round(arr["open"].astype("float64"), PRICE_DECIMALS),
            "high": np.round(arr["high"].astype("float64"), PRICE_DECIMALS),
            "low": np.round(arr["low"].astype("float64"), PRICE_DECIMALS),
            "close": np.round(arr["close"].astype("float64"), PRICE_DECIMALS),
            "amount": np.round(arr["amount"].astype("float64"), 2),
            "volume": arr["volume"].astype("int64"),
        }
    )
    frame = frame[frame["datetime"].notna()].reset_index(drop=True)
    return frame.sort_values("datetime", kind="stable").reset_index(drop=True)


def _empty_day_frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "datetime": pd.Series([], dtype="datetime64[ns]"),
            "open": pd.Series([], dtype="float64"),
            "high": pd.Series([], dtype="float64"),
            "low": pd.Series([], dtype="float64"),
            "close": pd.Series([], dtype="float64"),
            "amount": pd.Series([], dtype="float64"),
            "volume": pd.Series([], dtype="int64"),
        }
    )


def _empty_min_frame() -> pd.DataFrame:
    return _empty_day_frame()


__all__ = [
    "DAY_DTYPE",
    "DAY_RECORD_SIZE",
    "MIN_DTYPE",
    "MIN_RECORD_SIZE",
    "read_records",
    "record_count",
    "day_frame",
    "min_frame",
]
