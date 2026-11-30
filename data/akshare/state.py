"""调度器运行时状态（供 Web 控制台读取）。

为什么要单独落一个文件
--------------------
``config.json`` 只描述「想怎么跑」，回答不了「现在到底在不在跑」：
进程是否存活、下一轮什么时候触发、上一轮是成功还是被限流。
这些只能由调度进程自己写出来，所以这里用 ``state/scheduler.json`` 做一份
轻量心跳，Web 端只读它，不去猜测进程状态。

心跳超过 ``STALE_SECONDS`` 就认为进程已退出（例如被任务管理器杀掉），
避免 pid 复用导致误判为「运行中」。
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

STATE_NAME = "scheduler.json"

# 心跳过期阈值（秒）：调度器每 20 秒写一次，留 3 倍冗余
STALE_SECONDS = 90


def state_file(state_dir: str | Path) -> Path:
    return Path(state_dir) / STATE_NAME


def now_iso() -> str:
    return datetime.now().replace(microsecond=0).isoformat(sep=" ")


def read_state(state_dir: str | Path) -> dict[str, Any]:
    path = state_file(state_dir)
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def write_state(state_dir: str | Path, **fields: Any) -> dict[str, Any]:
    """合并写入状态文件（临时文件 + 原子替换，避免读到半截 JSON）。"""
    directory = Path(state_dir)
    directory.mkdir(parents=True, exist_ok=True)
    payload = read_state(directory)
    # None 表示删除该字段（例如进程退出时清掉 pid）
    for key, value in fields.items():
        if value is None:
            payload.pop(key, None)
        else:
            payload[key] = value
    path = state_file(directory)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return payload


def pid_alive(pid: int | None) -> bool:
    """进程是否存在。

    Windows 下 ``os.kill(pid, 0)`` 会真的去终止进程（sig 0 不在支持列表里，
    直接走 TerminateProcess），所以必须用 OpenProcess 查询。
    """
    if not pid:
        return False
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False

    if os.name == "nt":  # pragma: no cover - 平台相关
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)

    try:  # pragma: no cover - POSIX
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def heartbeat_age(state: dict[str, Any]) -> float | None:
    """心跳距今多少秒；解析失败返回 None。"""
    raw = state.get("heartbeat") or state.get("started_at")
    if not raw:
        return None
    try:
        moment = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    return max(0.0, (datetime.now() - moment).total_seconds())


def is_running(state: dict[str, Any]) -> bool:
    if not state:
        return False
    if not pid_alive(state.get("pid")):
        return False
    age = heartbeat_age(state)
    return age is not None and age <= STALE_SECONDS
