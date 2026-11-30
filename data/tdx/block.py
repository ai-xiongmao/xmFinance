"""板块数据读取。

兼容通达信实际存在的三类板块文件：

1. **自定义板块** ``T0002/blocknew/*.blk``
   每行 ``市场位 + 6 位代码``（市场位 0=深、1=沪、2=北），文件名即板块名。

2. **文本板块** ``T0002/hq_cache/*block*.dat``（新版，GBK 文本）
   ``#板块名[,板块类型,板块代码,...]`` 为段头，段内每行若干成分，写法有三种：

   * ``1600000``（市场位 + 代码）
   * ``62,000001``（前缀,代码）
   * ``1#600000``（市场位#代码，逗号分隔多个）

3. **旧版二进制板块** ``block_zs.dat`` / ``block_gn.dat`` / ``block_fg.dat``
   384 字节文件头 + 2 字节板块数 + N 条 2818 字节记录。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import pandas as pd

from data.tdx.config import TdxPaths
from data.tdx.constants import BLK_MARKET_MAP, MARKETS, MARKET_LABELS
from data.tdx.exceptions import DataFileMissing, ParseError
from data.tdx.security import SecurityMaster
from data.tdx.symbols import Symbol, infer_market

_CODE_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")
_MARKET_HASH_RE = re.compile(r"^([012])#(\d{6})")
_MARKET_PREFIX_RE = re.compile(r"^([012])(\d{6})$")

# 段头里可能出现的板块名前缀
_NAME_PREFIXES = ("GN_", "FG_", "DY_", "ZS_", "ZSHY_", "HY_")


@dataclass
class BlockInfo:
    """板块概要。"""

    name: str
    source: str
    file: str
    count: int
    header: str = ""
    updated_at: datetime | None = None
    members: list[tuple[str, str]] = field(default_factory=list, repr=False)

    @property
    def key(self) -> str:
        return f"{self.source}:{self.name}"

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "source": self.source,
            "file": self.file,
            "count": self.count,
            "header": self.header,
            "updated_at": self.updated_at.isoformat(timespec="seconds") if self.updated_at else None,
        }


class BlockReader:
    """板块文件读取器（结果在进程内缓存）。"""

    def __init__(self, paths: TdxPaths, master: SecurityMaster | None = None) -> None:
        self.paths = paths
        self.master = master
        self._blocks: list[BlockInfo] | None = None

    # ------------------------------------------------------------------ #
    # 概要
    # ------------------------------------------------------------------ #
    def blocks(self, source: str | None = None, refresh: bool = False) -> list[BlockInfo]:
        """列出全部板块。``source`` 可选 ``custom`` / ``hq_cache``。"""
        if self._blocks is None or refresh:
            self._blocks = self._load()
        if source:
            return [b for b in self._blocks if b.source == source]
        return list(self._blocks)

    def find(self, name: str, source: str | None = None) -> BlockInfo:
        """按名称查板块；同名时优先返回成分不为空的板块。"""
        blocks = self.blocks(source=source)
        matched = [b for b in blocks if b.name == name]
        if not matched:
            lowered = name.lower()
            matched = [b for b in blocks if b.name.lower() == lowered]
        if not matched:
            # 兼容带通达信前缀的写法，如 GN_通达信88、FG_融资融券
            for prefix in _NAME_PREFIXES:
                if name.upper().startswith(prefix):
                    return self.find(name[len(prefix):], source=source)
        if not matched:
            raise DataFileMissing(f"未找到板块: {name}")
        # 通达信多个板块文件里可能出现同名占位板块（成分为空），优先取有成分的
        matched.sort(key=lambda b: (-b.count, b.source, b.file))
        return matched[0]

    def _load(self) -> list[BlockInfo]:
        blocks: list[BlockInfo] = []

        # 1) 自定义板块
        if self.paths.blocknew.is_dir():
            for path in sorted(self.paths.blocknew.glob("*.blk")):
                try:
                    members = self._parse_blk(path)
                except (OSError, ParseError):
                    continue
                blocks.append(
                    BlockInfo(
                        name=path.stem,
                        source="custom",
                        file=str(path),
                        count=len(members),
                        header=f"自定义板块 {path.stem}",
                        updated_at=datetime.fromtimestamp(path.stat().st_mtime),
                        members=members,
                    )
                )

        # 2) hq_cache 下的板块数据
        if self.paths.hq_cache.is_dir():
            for path in sorted(self.paths.hq_cache.glob("*block*.dat")):
                try:
                    parsed = self._parse_block_file(path)
                except (OSError, ParseError):
                    continue
                mtime = datetime.fromtimestamp(path.stat().st_mtime)
                for name, header, members in parsed:
                    blocks.append(
                        BlockInfo(
                            name=name,
                            source="hq_cache",
                            file=str(path),
                            count=len(members),
                            header=header,
                            updated_at=mtime,
                            members=members,
                        )
                    )
        return blocks

    # ------------------------------------------------------------------ #
    # 成分
    # ------------------------------------------------------------------ #
    def members(self, name: str, source: str | None = None) -> pd.DataFrame:
        """返回板块成分股，带证券名称。"""
        block = self.find(name, source=source)
        names = self._name_map()
        rows = []
        for market, code in block.members:
            symbol = f"{market}{code}"
            rows.append(
                {
                    "symbol": symbol,
                    "market": market,
                    "market_label": MARKET_LABELS.get(market, market),
                    "code": code,
                    "name": names.get(symbol, ""),
                }
            )
        frame = pd.DataFrame(rows, columns=["symbol", "market", "market_label", "code", "name"])
        return frame

    def _name_map(self) -> dict[str, str]:
        if self.master is None:
            return {}
        try:
            master = self.master.frame()
        except Exception:  # pragma: no cover - 主表不可用时降级
            return {}
        return {
            f"{m}{c}": n for m, c, n in zip(master["market"], master["code"], master["name"])
        }

    # ------------------------------------------------------------------ #
    # 解析实现
    # ------------------------------------------------------------------ #
    def _parse_blk(self, path: Path) -> list[tuple[str, str]]:
        text = self.paths.read_bytes(path).decode("gbk", "ignore")
        members: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for line in text.splitlines():
            token = line.strip()
            if not token:
                continue
            resolved = self._resolve_token(token)
            if resolved and resolved not in seen:
                seen.add(resolved)
                members.append(resolved)
        return members

    def _parse_block_file(self, path: Path) -> list[tuple[str, str, list[tuple[str, str]]]]:
        raw = self.paths.read_bytes(path)
        if raw[:1] == b"#":
            return self._parse_text_blocks(raw)
        return self._parse_binary_blocks(raw)

    def _parse_text_blocks(
        self, raw: bytes
    ) -> list[tuple[str, str, list[tuple[str, str]]]]:
        text = raw.decode("gbk", "ignore")
        result: list[tuple[str, str, list[tuple[str, str]]]] = []
        current: list[tuple[str, str]] | None = None
        seen: set[tuple[str, str]] = set()

        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("#"):
                header = stripped[1:]
                label = header.split(",")[0].strip()
                name = label
                for prefix in _NAME_PREFIXES:
                    if name.upper().startswith(prefix):
                        name = name[len(prefix):]
                        break
                current = []
                seen = set()
                result.append((name or label, header, current))
                continue
            if current is None:
                continue
            for token in stripped.split(","):
                token = token.strip()
                if not token:
                    continue
                resolved = self._resolve_token(token)
                if resolved and resolved not in seen:
                    seen.add(resolved)
                    current.append(resolved)

        return [item for item in result if item[0]]

    def _parse_binary_blocks(
        self, raw: bytes
    ) -> list[tuple[str, str, list[tuple[str, str]]]]:
        import struct

        if len(raw) < 386:
            raise ParseError("板块文件过短")
        (total,) = struct.unpack_from("<H", raw, 384)
        result: list[tuple[str, str, list[tuple[str, str]]]] = []
        base = 386
        record = 2818
        for index in range(total):
            start = base + index * record
            if start + 13 > len(raw):
                break
            name = raw[start : start + 9].rstrip(b"\x00").decode("gbk", "ignore").strip()
            count, block_type = struct.unpack_from("<HH", raw, start + 9)
            if not name or count > 5000:
                continue
            members: list[tuple[str, str]] = []
            for k in range(count):
                offset = start + 13 + k * 7
                if offset + 7 > len(raw):
                    break
                token = raw[offset : offset + 7].rstrip(b"\x00").decode("ascii", "ignore").strip()
                resolved = self._resolve_token(token)
                if resolved:
                    members.append(resolved)
            result.append((name, f"{name},{block_type}", members))
        return result

    # ------------------------------------------------------------------ #
    # 成分代码归一化
    # ------------------------------------------------------------------ #
    def _resolve_token(self, token: str) -> tuple[str, str] | None:
        """把各种写法归一化为 ``(market, code)``。"""
        token = token.strip().strip("\x00")
        if not token:
            return None

        match = _MARKET_HASH_RE.match(token)
        if match:
            return BLK_MARKET_MAP[match.group(1)], match.group(2)

        match = _MARKET_PREFIX_RE.match(token)
        if match:
            return BLK_MARKET_MAP[match.group(1)], match.group(2)

        match = _CODE_RE.search(token)
        if not match:
            return None
        code = match.group(1)
        try:
            market = infer_market(code)
        except Exception:
            return None
        return market, code


def symbol_of(market: str, code: str) -> Symbol:
    """便捷构造 :class:`Symbol`。"""
    if market not in MARKETS:  # pragma: no cover - 防御性
        raise ValueError(f"未知市场: {market}")
    return Symbol(market=market, code=code)
