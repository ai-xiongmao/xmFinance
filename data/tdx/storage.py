"""项目内的磁盘缓存。

缓存目录**只在项目内**（默认 ``<项目>/.cache``），绝不写入通达信安装目录。
缓存以文件修改时间 + 大小作为指纹，源文件变化会自动失效。
"""

from __future__ import annotations

import os
import pickle
from pathlib import Path
from typing import Any

CACHE_VERSION = 1


class DiskCache:
    """极简的 pickle 磁盘缓存。"""

    def __init__(self, directory: str | os.PathLike[str] | None = None, enabled: bool = True) -> None:
        self.enabled = enabled
        self.directory = Path(
            directory or os.environ.get("TDX_CACHE_DIR") or Path.cwd() / ".cache"
        )

    def _path(self, key: str) -> Path:
        return self.directory / f"{key}.v{CACHE_VERSION}.pkl"

    def get(self, key: str, fingerprint: Any = None) -> Any | None:
        if not self.enabled:
            return None
        path = self._path(key)
        if not path.is_file():
            return None
        try:
            with open(path, "rb") as fh:
                payload = pickle.load(fh)
        except (OSError, pickle.UnpicklingError, EOFError):
            return None
        if not isinstance(payload, dict) or payload.get("fingerprint") != fingerprint:
            return None
        return payload.get("value")

    def put(self, key: str, fingerprint: Any, value: Any) -> None:
        if not self.enabled:
            return
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            tmp = self._path(key).with_suffix(".tmp")
            with open(tmp, "wb") as fh:
                pickle.dump({"fingerprint": fingerprint, "value": value}, fh, protocol=5)
            os.replace(tmp, self._path(key))
        except OSError:
            # 缓存失败不影响主流程
            return

    def clear(self) -> int:
        """删除全部缓存文件，返回删除数量。"""
        if not self.directory.is_dir():
            return 0
        removed = 0
        for item in self.directory.glob("*.pkl"):
            try:
                item.unlink()
                removed += 1
            except OSError:
                continue
        return removed
