"""跨进程的请求限速器。

要求是「每秒最多一次请求」。单靠 ``time.sleep(1)`` 在单进程里够用，但定时任务和
手工补数同时跑就会翻倍，直接触发数据源限流，所以时间戳必须落在磁盘上并加文件锁。

实现方式：对 ``state/ratelimit.lock`` 加排他锁 → 读上次请求时间 → 睡够差额 →
写回本次时间 → 释放。锁在睡眠期间一直持有，其它进程会排队等待，从而保证整体速率。
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

_WINDOWS = sys.platform.startswith("win")


class _FileLock:
    """最小可用的跨进程排他锁（Windows 用 msvcrt，其它平台用 fcntl）。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fh = None

    def __enter__(self) -> "_FileLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "a+b")
        if self._fh.tell() == 0:
            self._fh.write(b"\0")
            self._fh.flush()
        if _WINDOWS:
            import msvcrt

            self._fh.seek(0)
            while True:
                try:
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    # LK_LOCK 自身会重试 10 次，仍失败说明争用严重，稍等再来
                    time.sleep(0.05)
        else:
            import fcntl

            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc) -> None:
        if self._fh is None:
            return
        try:
            if _WINDOWS:
                import msvcrt

                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        finally:
            self._fh.close()
            self._fh = None


class RateLimiter:
    """按最小间隔串行化所有 AKShare 请求。"""

    def __init__(self, interval: float, state_path: Path) -> None:
        self.interval = max(0.0, float(interval))
        self.state_path = state_path
        self._stamp_path = state_path.with_suffix(".ts")
        self._lock_path = state_path.with_suffix(".lock")
        self.calls = 0
        self.waited = 0.0

    def _read_stamp(self) -> float:
        try:
            return float(self._stamp_path.read_text(encoding="ascii").strip() or 0)
        except (OSError, ValueError):
            return 0.0

    def _write_stamp(self, value: float) -> None:
        try:
            self._stamp_path.write_text(f"{value:.6f}", encoding="ascii")
        except OSError:
            pass

    def wait(self) -> float:
        """阻塞到允许发起下一次请求为止，返回实际等待秒数。"""
        if self.interval <= 0:
            self.calls += 1
            return 0.0

        with _FileLock(self._lock_path):
            last = self._read_stamp()
            now = time.time()
            gap = now - last
            delay = self.interval - gap
            if delay > 0:
                time.sleep(delay)
            self._write_stamp(time.time())

        slept = max(0.0, delay)
        self.calls += 1
        self.waited += slept
        return slept
