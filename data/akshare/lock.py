"""同步互斥锁（跨进程）。

为什么需要
----------
限速器只保证「两次请求间隔 ≥ interval」，并不阻止两个进程同时扫同步表。
定时任务与手动补数撞在一起会出现两个后果：

1. ``sync_run`` 同时存在两条 ``status='running'`` 记录，页面的「最近执行」错乱；
2. 同一个 ``(symbol, year)`` 分片被两个进程「读旧 → 合并 → 重写」，
   后写者把先写者刚补的几十行覆盖掉——数据凭空消失，且没有任何报错。

所以**任何**同步动作（调度进程的每轮、``python -m data sync``）都必须先拿到
``state/sync.lock`` 才能开始；拿不到就跳过本轮或直接退出，绝不排队等待：

* 排队的定时任务会越积越多，等锁一松开同时冲进来；
* 「跳过」是安全的，游标没有推进，下一轮照常接着补。
"""

from __future__ import annotations

import sys
from pathlib import Path

_WINDOWS = sys.platform.startswith("win")

__all__ = ["RunLock", "lock_file", "probe"]


def lock_file(state_dir: str | Path) -> Path:
    return Path(state_dir) / "sync.lock"


class RunLock:
    """非阻塞排他锁：``acquire()`` 立即返回 True/False，不会等待。

    用法::

        lock = RunLock(lock_file(config.state_dir))
        if not lock.acquire():
            return "另一个同步进程正在运行"
        try:
            ...
        finally:
            lock.release()

    Windows 用 ``msvcrt.LK_NBLCK``（锁文件第 0 字节），其它平台用
    ``fcntl.flock(LOCK_EX|LOCK_NB)``。两者都是「进程退出即自动释放」，
    所以被强杀也不会留下死锁。
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._fh = None

    @property
    def held(self) -> bool:
        return self._fh is not None

    def acquire(self) -> bool:
        if self._fh is not None:  # 同一实例重复获取视为已持有
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+b")
        try:
            if fh.tell() == 0:
                fh.write(b"\0")
                fh.flush()
            fh.seek(0)
            if _WINDOWS:
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self._fh = fh
        return True

    def release(self) -> None:
        fh, self._fh = self._fh, None
        if fh is None:
            return
        try:
            fh.seek(0)
            if _WINDOWS:
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:  # pragma: no cover - 解锁失败只能靠进程退出兜底
            pass
        finally:
            fh.close()

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *_exc: object) -> None:
        self.release()


def probe(path: str | Path) -> bool:
    """探测锁是否空闲：True 表示可以开始同步。

    会短暂持锁再释放，窗口在微秒级。只在用户点「立即执行」时调用，
    避免定时触发恰好落在探测窗口里被误判为「有人占用」而跳过一轮。
    """
    lock = RunLock(path)
    if lock.acquire():
        lock.release()
        return True
    return False
