"""股本变迁（gbbq）文件解密与除权除息事件提取。

``T0002/hq_cache/gbbq`` 是加密文件：

* 前 4 字节为记录数（uint32 LE）；
* 之后每条记录 29 字节：3 个 8 字节密文块 + 5 字节明文尾部；
* 每个 8 字节块用内置常量表做 16 轮可逆置换还原（Feistel 结构）。

解密后按 ``<B7sIBffff`` 解析：

===========  ==================================================
字段          含义
===========  ==================================================
market       市场编号（0=深、1=沪、2=北）
code         6 位代码
date         事件日期 YYYYMMDD
category     事件类别（1=除权除息、2=送配股上市、5=股本变化…）
f1..f4       随类别而异；类别 1 时依次为
             每 10 股分红(元)、配股价(元)、每 10 股送转股、每 10 股配股
===========  ==================================================
"""

from __future__ import annotations

import struct
from pathlib import Path

import numpy as np
import pandas as pd

from data.tdx._gbbq_key import GBBQ_KEY
from data.tdx.config import TdxPaths
from data.tdx.constants import BLK_MARKET_MAP
from data.tdx.exceptions import DataFileMissing
from data.tdx.storage import DiskCache
from data.tdx.symbols import Symbol

RECORD_SIZE = 29
_MASK = 0xFFFFFFFF

CATEGORY_XDXR = 1
CATEGORY_NAMES: dict[int, str] = {
    1: "除权除息",
    2: "送配股上市",
    3: "非流通股上市",
    4: "未知",
    5: "股本变化",
    6: "转配股上市",
    7: "内部职工股上市",
    8: "转配股",
    9: "增发新股",
    10: "回购",
    11: "职工股",
    12: "配股",
    13: "股东大会",
    14: "权证",
    15: "分红",
}


def _u32(buf: bytes, offset: int) -> int:
    return struct.unpack_from("<I", buf, offset)[0]


def _build_tables() -> tuple[list[int], list[int], list[int], list[int], list[int], int]:
    """把扁平密钥表切成 5 张 256 项索引表 + 初值，避免内层循环反复解包。"""
    t48 = [_u32(GBBQ_KEY, 0x48 + i * 4) for i in range(256)]
    t448 = [_u32(GBBQ_KEY, 0x448 + i * 4) for i in range(256)]
    t848 = [_u32(GBBQ_KEY, 0x848 + i * 4) for i in range(256)]
    tc48 = [_u32(GBBQ_KEY, 0xC48 + i * 4) for i in range(256)]
    # 轮次常量按 0x40, 0x3C, ... 0x04 依次使用
    rounds = [_u32(GBBQ_KEY, j) for j in range(0x40, 0x00, -4)]
    # 0x44 为初值异或常量，0x00 为末轮输出异或常量（两者不同，不能混用）
    return t48, t448, t848, tc48, rounds, _u32(GBBQ_KEY, 0), _u32(GBBQ_KEY, 0x44)


_T48, _T448, _T848, _TC48, _ROUNDS, _K0, _K44 = _build_tables()


def decrypt_records(raw: bytes) -> list[tuple]:
    """解密并解析 gbbq 明文，返回 ``(market, code, date, category, f1..f4)`` 列表。

    注意：单条记录 29 字节，不是 4 的整数倍，因此记录起始位置在字边界上会漂移，
    必须按字节偏移访问，不能先整体转成 uint32 数组。
    """
    if len(raw) < 4:
        return []

    count = _u32(raw, 0)
    if len(raw) < 4 + count * RECORD_SIZE:
        count = max(0, (len(raw) - 4) // RECORD_SIZE)
    if count == 0:
        return []

    body = raw[4 : 4 + count * RECORD_SIZE]

    t48, t448, t848, tc48, rounds, k0, k44 = _T48, _T448, _T848, _TC48, _ROUNDS, _K0, _K44
    pack, unpack_from, unpack = struct.pack, struct.unpack_from, struct.unpack

    records: list[tuple] = []
    pos = 0
    for _ in range(count):
        clear = bytearray(24)
        for block in range(3):
            num = (k44 ^ unpack_from("<I", body, pos)[0]) & _MASK
            numold = unpack_from("<I", body, pos + 4)[0]
            pos += 8
            for kj in rounds:
                eax = t448[(num >> 16) & 0xFF]
                eax = (eax + t48[num >> 24]) & _MASK
                eax ^= t848[(num >> 8) & 0xFF]
                eax = (eax + tc48[num & 0xFF]) & _MASK
                eax ^= kj
                num, numold = (numold ^ eax) & _MASK, num
            clear[block * 8 : block * 8 + 8] = pack("<II", numold ^ k0, num)

        clear += body[pos : pos + 5]
        pos += 5
        records.append(unpack("<B7sIBffff", bytes(clear)))

    return records


class GbbqReader:
    """读取 gbbq 并给出结构化的除权除息事件。"""

    def __init__(self, paths: TdxPaths, cache: DiskCache | None = None) -> None:
        self.paths = paths
        self.cache = cache
        self._events: pd.DataFrame | None = None

    @property
    def file(self) -> Path:
        path = self.paths.hq_cache / "gbbq"
        if not path.is_file():
            raise DataFileMissing(f"未找到股本变迁文件: {path}")
        return path

    # ------------------------------------------------------------------ #
    # 全量事件
    # ------------------------------------------------------------------ #
    def events(self, use_cache: bool = True) -> pd.DataFrame:
        """全部除权除息事件（类别 1），按市场/代码/日期排序。"""
        if self._events is not None:
            return self._events

        path = self.file
        stat = path.stat()
        fingerprint = (stat.st_mtime_ns, stat.st_size)

        if use_cache and self.cache is not None:
            cached = self.cache.get("gbbq_xdxr", fingerprint)
            if isinstance(cached, pd.DataFrame):
                self._events = cached
                return cached

        frame = self._parse_all(path)
        frame = frame[frame["category"] == CATEGORY_XDXR].reset_index(drop=True)
        frame["datetime"] = pd.to_datetime(
            frame["date"].astype("U8"), format="%Y%m%d", errors="coerce"
        )
        frame = frame[frame["datetime"].notna()].reset_index(drop=True)

        events = pd.DataFrame(
            {
                "market": frame["market"],
                "code": frame["code"],
                "datetime": frame["datetime"],
                "dividend": np.round(frame["f1"].astype("float64") / 10.0, 6),
                "peigujia": np.round(frame["f2"].astype("float64"), 6),
                "songzhuan": np.round(frame["f3"].astype("float64") / 10.0, 6),
                "peigu": np.round(frame["f4"].astype("float64") / 10.0, 6),
            }
        )
        events = events.sort_values(["market", "code", "datetime"]).reset_index(drop=True)

        self._events = events
        if use_cache and self.cache is not None:
            self.cache.put("gbbq_xdxr", fingerprint, events)
        return events

    def _parse_all(self, path: Path) -> pd.DataFrame:
        raw = self.paths.read_bytes(path)
        rows = decrypt_records(raw)
        if not rows:
            return pd.DataFrame(
                columns=["market", "code", "date", "category", "f1", "f2", "f3", "f4"]
            )

        data = np.array(
            rows,
            dtype=[
                ("market", "u1"),
                ("code", "S7"),
                ("date", "u4"),
                ("category", "u4"),
                ("f1", "f4"),
                ("f2", "f4"),
                ("f3", "f4"),
                ("f4", "f4"),
            ],
        )
        codes = [item.rstrip(b"\x00").decode("ascii", "ignore") for item in data["code"]]
        markets = [BLK_MARKET_MAP.get(str(int(m)), "sz") for m in data["market"]]

        return pd.DataFrame(
            {
                "market": pd.Series(markets, dtype="object"),
                "code": pd.Series(codes, dtype="object"),
                "date": data["date"].astype("int64"),
                "category": data["category"].astype("int64"),
                "f1": data["f1"].astype("float64"),
                "f2": data["f2"].astype("float64"),
                "f3": data["f3"].astype("float64"),
                "f4": data["f4"].astype("float64"),
            }
        )

    # ------------------------------------------------------------------ #
    # 单只证券
    # ------------------------------------------------------------------ #
    def xdxr(self, symbol: Symbol) -> pd.DataFrame:
        """单只证券的除权除息明细（按日期升序）。"""
        events = self.events()
        mask = (events["market"] == symbol.market) & (events["code"] == symbol.code)
        return events[mask].reset_index(drop=True)
