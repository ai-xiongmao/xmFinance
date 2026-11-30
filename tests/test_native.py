"""二进制解码与代码解析的离线单元测试（不依赖真实通达信目录）。"""

from __future__ import annotations

import struct

import pandas as pd
import pytest

from data.tdx import native
from data.tdx.config import open_readonly
from data.tdx.constants import DAY_DTYPE, DAY_RECORD_SIZE, MIN_DTYPE, MIN_RECORD_SIZE
from data.tdx.daily import resample
from data.tdx.exceptions import SymbolError
from data.tdx.symbols import Symbol, infer_market, parse_symbol


def _day_bytes(rows: list[tuple[int, float, float, float, float, float, int]]) -> bytes:
    """按 .day 布局打包测试数据。"""
    buffer = bytearray()
    for day, o, h, low, c, amount, volume in rows:
        buffer += struct.pack(
            "<IIIIIfII",
            day,
            int(round(o * 100)),
            int(round(h * 100)),
            int(round(low * 100)),
            int(round(c * 100)),
            amount,
            volume,
            0,
        )
    return bytes(buffer)


def _min_bytes(rows: list[tuple[int, int, float, float, float, float, float, int]]) -> bytes:
    """按 .lc1 布局打包测试数据（日期已压缩、时间为分钟数）。"""
    buffer = bytearray()
    for raw_date, minutes, o, h, low, c, amount, volume in rows:
        buffer += struct.pack("<HHfffffII", raw_date, minutes, o, h, low, c, amount, volume, 0)
    return bytes(buffer)


def _pack_date(year: int, month: int, day: int) -> int:
    return ((year - 2004) << 11) | (month << 7) | day


# --------------------------------------------------------------------------- #
# 代码解析
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("600000", "sh600000"),
        ("sh600000", "sh600000"),
        ("SH600000", "sh600000"),
        ("600000.SH", "sh600000"),
        ("sh.600000", "sh600000"),
        ("000001", "sz000001"),
        ("300750", "sz300750"),
        ("920002", "bj920002"),
        ("880515", "sh880515"),
        ("sh000001", "sh000001"),
    ],
)
def test_parse_symbol(raw: str, expected: str) -> None:
    assert str(parse_symbol(raw)) == expected


def test_parse_symbol_with_explicit_market() -> None:
    assert str(parse_symbol("000001", market="sh")) == "sh000001"


@pytest.mark.parametrize("raw", ["", "60000", "abcdef", "6000000"])
def test_parse_symbol_invalid(raw: str) -> None:
    with pytest.raises(SymbolError):
        parse_symbol(raw)


def test_infer_market_index_prefix() -> None:
    assert infer_market("999999") == "sh"
    assert infer_market("399001") == "sz"
    assert infer_market("899050") == "bj"


# --------------------------------------------------------------------------- #
# 只读守卫
# --------------------------------------------------------------------------- #
def test_open_readonly_rejects_write_mode(tmp_path) -> None:
    target = tmp_path / "x.bin"
    target.write_bytes(b"")
    with pytest.raises(PermissionError):
        open_readonly(target, "wb")
    with pytest.raises(PermissionError):
        open_readonly(target, "ab")
    with open_readonly(target) as fh:
        assert fh.read() == b""


# --------------------------------------------------------------------------- #
# 日线解码
# --------------------------------------------------------------------------- #
def test_day_decode(tmp_path) -> None:
    payload = _day_bytes(
        [
            (20240102, 10.0, 10.5, 9.8, 10.2, 123456789.0, 1000),
            (20240103, 10.2, 10.9, 10.1, 10.8, 98765432.0, 2000),
        ]
    )
    path = tmp_path / "sh600000.day"
    path.write_bytes(payload)

    arr = native.read_records(path, DAY_DTYPE, DAY_RECORD_SIZE)
    assert len(arr) == 2
    frame = native.day_frame(arr)

    assert list(frame.columns) == ["datetime", "open", "high", "low", "close", "amount", "volume"]
    assert frame["datetime"].iloc[0] == pd.Timestamp("2024-01-02")
    assert frame["close"].tolist() == [10.2, 10.8]
    assert frame["volume"].tolist() == [1000, 2000]
    assert int(frame["volume"].dtype.itemsize) == 8


def test_day_tail_read(tmp_path) -> None:
    payload = _day_bytes(
        [(20240100 + i, 10.0, 10.5, 9.8, 10.0 + i / 100, 0.0, 100) for i in range(1, 11)]
    )
    path = tmp_path / "sh600000.day"
    path.write_bytes(payload)

    arr = native.read_records(path, DAY_DTYPE, DAY_RECORD_SIZE, limit=3, tail=True)
    assert [int(item["date"]) for item in arr] == [20240108, 20240109, 20240110]


def test_day_truncated_tail_bytes(tmp_path) -> None:
    payload = _day_bytes([(20240102, 10.0, 10.5, 9.8, 10.2, 0.0, 100)]) + b"\x00" * 7
    path = tmp_path / "sh600000.day"
    path.write_bytes(payload)
    arr = native.read_records(path, DAY_DTYPE, DAY_RECORD_SIZE)
    assert len(arr) == 1


# --------------------------------------------------------------------------- #
# 分钟线解码
# --------------------------------------------------------------------------- #
def test_minute_decode(tmp_path) -> None:
    payload = _min_bytes(
        [
            (_pack_date(2024, 3, 1), 9 * 60 + 31, 9.09, 9.10, 9.05, 9.08, 5744757.0, 633100),
            (_pack_date(2024, 3, 1), 9 * 60 + 32, 9.08, 9.12, 9.07, 9.11, 8204931.0, 906000),
        ]
    )
    path = tmp_path / "sh600000.lc1"
    path.write_bytes(payload)

    arr = native.read_records(path, MIN_DTYPE, MIN_RECORD_SIZE)
    frame = native.min_frame(arr)
    assert frame["datetime"].tolist() == [
        pd.Timestamp("2024-03-01 09:31"),
        pd.Timestamp("2024-03-01 09:32"),
    ]
    assert frame["close"].tolist() == [9.08, 9.11]


# --------------------------------------------------------------------------- #
# 周期重采样
# --------------------------------------------------------------------------- #
def test_resample_week() -> None:
    dates = pd.to_datetime(
        ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05",
         "2024-01-08", "2024-01-09"]
    )
    frame = pd.DataFrame(
        {
            "datetime": dates,
            "open": [10.0, 10.2, 10.4, 10.6, 11.0, 11.2],
            "high": [10.5, 10.6, 10.7, 10.9, 11.5, 11.6],
            "low": [9.9, 10.1, 10.2, 10.5, 10.9, 11.1],
            "close": [10.2, 10.4, 10.6, 10.8, 11.2, 11.4],
            "amount": [1.0, 2.0, 3.0, 4.0, 5.0, 6.0],
            "volume": [100, 200, 300, 400, 500, 600],
        }
    )
    weekly = resample(frame, "week")
    assert len(weekly) == 2
    first = weekly.iloc[0]
    assert first["open"] == 10.0
    assert first["close"] == 10.8
    assert first["high"] == 10.9
    assert first["low"] == 9.9
    assert first["volume"] == 1000
    assert first["datetime"] == pd.Timestamp("2024-01-05")
    assert weekly.iloc[1]["datetime"] == pd.Timestamp("2024-01-09")
