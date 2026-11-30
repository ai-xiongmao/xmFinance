"""通达信离线数据只读适配器。

所有读取都经过 :class:`data.tdx.config.TdxPaths`，写入目标只能是项目缓存目录，
通达信安装目录永不落盘。
"""

from __future__ import annotations

__version__ = "0.1.0"

from data.tdx.client import TdxClient
from data.tdx.config import TdxPaths
from data.tdx.exceptions import (
    DataFileMissing,
    SymbolError,
    TdxError,
    TdxNotInstalled,
)

__all__ = [
    "TdxClient",
    "TdxPaths",
    "TdxError",
    "TdxNotInstalled",
    "DataFileMissing",
    "SymbolError",
    "__version__",
]
