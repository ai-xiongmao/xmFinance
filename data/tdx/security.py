"""证券主表：代码、名称、拼音、类型、数据覆盖情况。

名称来自 ``T0002/hq_cache/{shs,szs,bjs}.tnf``（360 字节定长记录，GBK 编码），
这是通达信客户端的证券清单缓存，包含股票、指数、基金、债券全量。
本地数据覆盖情况通过扫描 ``vipdoc/*/lday`` 文件名得到。

行业分类来自 ``T0002/hq_cache/tdxhy.cfg``（文本，``市场|代码|通达信行业|...|证监会行业``）。
"""

from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import pandas as pd

from data.tdx.config import TdxPaths
from data.tdx.constants import (
    BOND_PREFIXES,
    FUND_PREFIXES,
    INDEX_PREFIXES,
    MARKETS,
    MARKET_LABELS,
    STOCK_PREFIXES,
    SUBDIR_DAY,
    SUBDIR_FZ,
    SUBDIR_MIN,
    TNF_CODE_LEN,
    TNF_CODE_OFFSET,
    TNF_FILES,
    TNF_GROUP_MAP,
    TNF_GROUP_OFFSET,
    TNF_HEADER_SIZE,
    TNF_NAME_LEN,
    TNF_NAME_OFFSET,
    TNF_PINYIN_LEN,
    TNF_PINYIN_OFFSET,
    TNF_RECORD_SIZE,
)
from data.tdx.exceptions import DataFileMissing
from data.tdx.symbols import Symbol

# 与 constants 中的记录布局对齐的 numpy dtype（含填充字段）
_TNF_DTYPE = np.dtype(
    [
        ("code", f"S{TNF_CODE_LEN}"),
        ("_p1", "S25"),
        ("name", f"S{TNF_NAME_LEN}"),
        ("_p2", "S25"),
        ("group", "u1"),
        ("_p3", "S252"),
        ("pinyin", f"S{TNF_PINYIN_LEN}"),
        ("_p4", "S19"),
    ]
)

TYPE_LABELS: dict[str, str] = {
    "stock": "股票",
    "index": "指数",
    "fund": "基金",
    "bond": "债券",
    "other": "其他",
}


def classify(market: str, code: str, group: str | None = None) -> str:
    """判定证券大类：``stock`` / ``index`` / ``fund`` / ``bond`` / ``other``。"""
    market = market.lower()
    if group == "fund":
        return "fund"
    if group == "bond":
        return "bond"

    for prefix in INDEX_PREFIXES.get(market, ()):  # 指数优先，避免 000001 之类的歧义
        if code.startswith(prefix):
            return "index"
    for prefix in STOCK_PREFIXES.get(market, ()):
        if code.startswith(prefix):
            return "stock"
    for prefix in FUND_PREFIXES.get(market, ()):
        if code.startswith(prefix):
            return "fund"
    for prefix in BOND_PREFIXES.get(market, ()):
        if code.startswith(prefix):
            return "bond"
    return "other"


def _decode(value: bytes) -> str:
    return value.rstrip(b"\x00").decode("gbk", "replace").strip()


class SecurityMaster:
    """证券主表（进程内缓存，首次访问时加载）。"""

    def __init__(self, paths: TdxPaths) -> None:
        self.paths = paths
        self._frame: pd.DataFrame | None = None
        self._industry: dict[tuple[str, str], dict[str, str]] | None = None

    # ------------------------------------------------------------------ #
    # 加载
    # ------------------------------------------------------------------ #
    def frame(self, refresh: bool = False) -> pd.DataFrame:
        """返回证券主表 DataFrame。

        Columns: ``symbol, market, code, name, pinyin, type, type_label, has_day,
        has_min1, has_min5, market_label``
        """
        if self._frame is not None and not refresh:
            return self._frame

        parts: list[pd.DataFrame] = []
        for market in MARKETS:
            tnf = self.paths.hq_cache / TNF_FILES[market]
            if tnf.is_file():
                parts.append(self._parse_tnf(tnf, market))

        if not parts:
            self._frame = _empty_master()
            return self._frame

        frame = pd.concat(parts, ignore_index=True)

        cover_day = {market: self._scan_cover(market, SUBDIR_DAY, ".day") for market in MARKETS}
        cover_min1 = {market: self._scan_cover(market, SUBDIR_MIN, ".lc1") for market in MARKETS}
        cover_min5 = {market: self._scan_cover(market, SUBDIR_FZ, ".lc5") for market in MARKETS}

        keys = [f"{m}{c}" for m, c in zip(frame["market"], frame["code"])]
        frame["has_day"] = [key in cover_day.get(m, set()) for key, m in zip(keys, frame["market"])]
        frame["has_min1"] = [key in cover_min1.get(m, set()) for key, m in zip(keys, frame["market"])]
        frame["has_min5"] = [key in cover_min5.get(m, set()) for key, m in zip(keys, frame["market"])]
        frame["has_day"] = frame["has_day"].astype(bool)
        frame["has_min1"] = frame["has_min1"].astype(bool)
        frame["has_min5"] = frame["has_min5"].astype(bool)

        frame = frame.drop_duplicates(subset=["market", "code"], keep="first")
        self._frame = frame.reset_index(drop=True)
        return self._frame

    def _parse_tnf(self, path: Path, market: str) -> pd.DataFrame:
        raw = self.paths.read_bytes(path)
        body = raw[TNF_HEADER_SIZE:]
        usable = len(body) - len(body) % TNF_RECORD_SIZE
        if usable <= 0:
            return pd.DataFrame()
        data = np.frombuffer(body[:usable], dtype=_TNF_DTYPE)

        codes = [item.rstrip(b"\x00").decode("ascii", "ignore") for item in data["code"]]
        names = [_decode(item) for item in data["name"]]
        pinyins = [_decode(item).upper() for item in data["pinyin"]]
        groups = [TNF_GROUP_MAP.get(int(g)) for g in data["group"]]

        frame = pd.DataFrame(
            {
                "market": market,
                "code": codes,
                "name": names,
                "pinyin": pinyins,
                "group": groups,
            }
        )
        frame = frame[frame["code"].str.len() == 6]
        frame["type"] = [
            classify(market, code, group)
            for code, group in zip(frame["code"], frame["group"])
        ]
        return frame

    def _scan_cover(self, market: str, subdir: str, suffix: str) -> set[str]:
        """扫描指定周期目录下实际存在的文件，返回 ``{'sh600000', ...}`` 形式集合。"""
        symbols: set[str] = set()
        directory = self.paths.market_dir(market, subdir)
        if not directory.is_dir():
            return symbols
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    name = entry.name
                    if not name.endswith(suffix):
                        continue
                    stem = name[: -len(suffix)]
                    if len(stem) == 8 and stem[:2] in MARKETS:
                        symbols.add(stem)
        except OSError:  # pragma: no cover - 目录不可读时降级
            return symbols
        return symbols

    # ------------------------------------------------------------------ #
    # 查询
    # ------------------------------------------------------------------ #
    def get(self, symbol: Symbol) -> dict[str, object]:
        frame = self.frame()
        mask = (frame["market"] == symbol.market) & (frame["code"] == symbol.code)
        rows = frame[mask]
        if rows.empty:
            raise DataFileMissing(f"证券主表中没有 {symbol}")
        record = rows.iloc[0].to_dict()
        record["symbol"] = f"{symbol.market}{symbol.code}"
        record["type_label"] = TYPE_LABELS.get(record["type"], "其他")
        record["market_label"] = MARKET_LABELS.get(symbol.market, symbol.market)
        record.update(self.industry(symbol))
        return record

    def search(
        self,
        keyword: str | None = None,
        market: str | None = None,
        sec_type: str | None = None,
        only_local: bool = False,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[pd.DataFrame, int]:
        """按关键字/市场/类型筛选，返回 ``(分页结果, 命中总数)``。"""
        frame = self.frame()
        result = frame

        if market:
            result = result[result["market"] == market.lower()]
        if sec_type:
            result = result[result["type"] == sec_type]
        if only_local:
            result = result[result["has_day"]]

        if keyword:
            text = keyword.strip().upper()
            mask = (
                result["code"].str.contains(text, regex=False)
                | result["name"].str.upper().str.contains(text, regex=False)
                | result["pinyin"].str.contains(text, regex=False)
            )
            result = result[mask]

        result = result.sort_values(["market", "code"]).reset_index(drop=True)
        total = len(result)
        if offset:
            result = result.iloc[offset:]
        if limit:
            result = result.iloc[:limit]

        result = result.copy()
        result["symbol"] = result["market"] + result["code"]
        result["type_label"] = result["type"].map(TYPE_LABELS).fillna("其他")
        result["market_label"] = result["market"].map(MARKET_LABELS)
        return result, total

    def count_by(self, column: str) -> dict[str, int]:
        frame = self.frame()
        if column not in frame.columns:
            return {}
        return {str(k): int(v) for k, v in frame[column].value_counts().items()}

    # ------------------------------------------------------------------ #
    # 行业分类
    # ------------------------------------------------------------------ #
    def industry(self, symbol: Symbol) -> dict[str, str]:
        if self._industry is None:
            self._industry = self._load_industry()
        return self._industry.get((symbol.market, symbol.code), {})

    def _load_industry(self) -> dict[tuple[str, str], dict[str, str]]:
        path = self.paths.hq_cache / "tdxhy.cfg"
        if not path.is_file():
            return {}
        mapping: dict[tuple[str, str], dict[str, str]] = {}
        text = self.paths.read_bytes(path).decode("gbk", "ignore")
        for line in text.splitlines():
            fields = line.strip().split("|")
            if len(fields) < 3:
                continue
            market = {"0": "sz", "1": "sh", "2": "bj"}.get(fields[0])
            if not market:
                continue
            code = fields[1]
            if len(code) != 6:
                continue
            mapping[(market, code)] = {
                "tdx_industry": fields[2],
                "csrc_industry": fields[5] if len(fields) > 5 else "",
            }
        return mapping


def _empty_master() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "market": pd.Series([], dtype="object"),
            "code": pd.Series([], dtype="object"),
            "name": pd.Series([], dtype="object"),
            "pinyin": pd.Series([], dtype="object"),
            "group": pd.Series([], dtype="object"),
            "type": pd.Series([], dtype="object"),
            "has_day": pd.Series([], dtype="bool"),
            "has_min1": pd.Series([], dtype="bool"),
            "has_min5": pd.Series([], dtype="bool"),
        }
    )
