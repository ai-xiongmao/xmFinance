"""通达信目录解析与只读访问守卫。

本模块是唯一允许触碰通达信安装目录的地方：

* 所有读取都经过 :meth:`TdxPaths.open_binary` / :meth:`TdxPaths.read_bytes`；
* 只接受 ``rb`` 模式，任何写/追加/截断操作在打开文件前即抛 ``PermissionError``；
* 同时校验目标路径必须位于通达信安装目录之内，避免误改其它目录。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Iterable

from data.tdx.constants import (
    DAY_SUFFIXES,
    FZ_SUFFIXES,
    MIN_SUFFIXES,
    SUBDIR_DAY,
    SUBDIR_FZ,
    SUBDIR_MIN,
)
from data.tdx.exceptions import TdxNotInstalled

DEFAULT_TDX_DIR = r"D:\Software\tongdaxin"

# 允许的打开模式（只读二进制）
_ALLOWED_MODE = "rb"


def open_readonly(path: str | os.PathLike[str], mode: str = _ALLOWED_MODE) -> BinaryIO:
    """只读打开文件，拒绝 ``rb`` 以外的模式。

    作为 :meth:`TdxPaths.open_binary` 的降级入口，供不持有 ``TdxPaths``
    实例的底层解码函数使用，保证"永不写盘"的约定在单点实现。
    """
    if mode != _ALLOWED_MODE:
        raise PermissionError(f"禁止以 {mode!r} 模式打开数据文件（仅允许 'rb'）")
    return open(path, "rb")


@dataclass(frozen=True)
class TdxPaths:
    """通达信安装目录的路径解析器。"""

    root: Path

    # ------------------------------------------------------------------ #
    # 构造
    # ------------------------------------------------------------------ #
    @classmethod
    def resolve(cls, tdx_dir: str | os.PathLike[str] | None = None) -> "TdxPaths":
        """解析并校验通达信目录。

        优先使用显式传入的参数，其次读取环境变量 ``TDX_DIR``，最后使用默认值。
        """
        raw = tdx_dir or os.environ.get("TDX_DIR") or DEFAULT_TDX_DIR
        root = Path(raw).expanduser()
        if not root.is_dir():
            raise TdxNotInstalled(f"通达信目录不存在: {root}")
        vipdoc = root / "vipdoc"
        if not vipdoc.is_dir():
            raise TdxNotInstalled(f"目录不是有效的通达信安装目录（缺少 vipdoc）: {root}")
        return cls(root=root.resolve())

    # ------------------------------------------------------------------ #
    # 常用子目录
    # ------------------------------------------------------------------ #
    @property
    def vipdoc(self) -> Path:
        return self.root / "vipdoc"

    @property
    def hq_cache(self) -> Path:
        return self.root / "T0002" / "hq_cache"

    @property
    def blocknew(self) -> Path:
        return self.root / "T0002" / "blocknew"

    def market_dir(self, market: str, subdir: str) -> Path:
        return self.vipdoc / market / subdir

    def lday(self, market: str) -> Path:
        return self.market_dir(market, SUBDIR_DAY)

    def minline(self, market: str) -> Path:
        return self.market_dir(market, SUBDIR_MIN)

    def fzline(self, market: str) -> Path:
        return self.market_dir(market, SUBDIR_FZ)

    # ------------------------------------------------------------------ #
    # 数据文件定位
    # ------------------------------------------------------------------ #
    def daily_file(self, market: str, code: str, markets: Iterable[str] | None = None) -> Path | None:
        """定位日线文件，找不到时按其它市场回退（例如北交所代码误判）。"""
        return self._locate(SUBDIR_DAY, DAY_SUFFIXES, market, code, markets)

    def minute_file(
        self,
        market: str,
        code: str,
        freq: int = 1,
        markets: Iterable[str] | None = None,
    ) -> Path | None:
        """定位分钟线文件：``freq=1`` → minline/*.lc1，``freq=5`` → fzline/*.lc5。"""
        if int(freq) == 5:
            return self._locate(SUBDIR_FZ, FZ_SUFFIXES, market, code, markets)
        return self._locate(SUBDIR_MIN, MIN_SUFFIXES, market, code, markets)

    def _locate(
        self,
        subdir: str,
        suffixes: tuple[str, ...],
        market: str,
        code: str,
        markets: Iterable[str] | None,
    ) -> Path | None:
        candidates = [market] + [m for m in (markets or ("sh", "sz", "bj")) if m != market]
        for mkt in candidates:
            base = self.market_dir(mkt, subdir)
            for suffix in suffixes:
                candidate = base / f"{mkt}{code}.{suffix}"
                if candidate.is_file():
                    return candidate
        return None

    def market_of_file(self, path: Path) -> str:
        """从 ``vipdoc/sh/lday/sh600000.day`` 反推市场。"""
        try:
            return path.relative_to(self.vipdoc).parts[0]
        except (ValueError, IndexError):  # pragma: no cover - 防御性分支
            return path.name[:2]

    # ------------------------------------------------------------------ #
    # 只读访问
    # ------------------------------------------------------------------ #
    def is_inside(self, path: Path) -> bool:
        """判断路径是否位于通达信目录内。"""
        try:
            Path(path).resolve().relative_to(self.root)
            return True
        except ValueError:
            return False

    def open_binary(self, path: str | os.PathLike[str], mode: str = _ALLOWED_MODE) -> BinaryIO:
        """以只读方式打开通达信目录内的文件。

        Raises:
            PermissionError: 模式不是 ``rb``，或路径不在通达信目录内。
        """
        if mode != _ALLOWED_MODE:
            raise PermissionError(
                f"通达信目录为只读数据源，禁止以 {mode!r} 模式打开文件（仅允许 'rb'）"
            )
        target = Path(path)
        if not self.is_inside(target):
            raise PermissionError(f"拒绝访问通达信目录之外的路径: {target}")
        return open(target, "rb")

    def read_bytes(self, path: str | os.PathLike[str]) -> bytes:
        """只读读取整个文件。"""
        with self.open_binary(path) as fh:
            return fh.read()

    # ------------------------------------------------------------------ #
    # 状态
    # ------------------------------------------------------------------ #
    def status(self) -> dict[str, object]:
        """目录状态摘要，供健康检查使用。"""
        writable = os.access(self.root, os.W_OK)
        return {
            "root": str(self.root),
            "exists": self.root.is_dir(),
            "vipdoc": self.vipdoc.is_dir(),
            "hq_cache": self.hq_cache.is_dir(),
            "blocknew": self.blocknew.is_dir(),
            "writable_by_process": writable,
            "readonly_enforced": True,
        }
