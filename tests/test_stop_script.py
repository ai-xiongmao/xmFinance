"""scripts/stop.py 的判定逻辑（不涉及真实进程的那部分）。

重点盯两处容易写反的语义：

* ``probe(lock)`` 返回 True 表示「锁空闲」，判定「正在同步」必须取反；
* ``orphan_windows`` 只认双击 bat 打开的 cmd，用户自己的终端不能误伤。
"""

from __future__ import annotations

import os
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import stop  # noqa: E402


def _proc(pid: int, name: str, cmd: str, ppid: int = 1) -> dict:
    return {"pid": pid, "ppid": ppid, "name": name, "cmd": cmd}


# --------------------------------------------------------------------------
# 进程归类
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("cmd", "expected"),
    [
        (".venv\\Scripts\\python.exe  run.py ", "api"),
        ('"D:\\Software\\python3\\python3\\python.exe" run.py ', "api"),
        ('"D:\\Software\\python3\\python3\\python.exe" -m data serve', "sync"),
        ('"D:\\Software\\python3\\python3\\python.exe" -m data sync --trigger manual', "sync"),
        ("python run_sync.py status", "sync"),
        ("python scripts/stop.py --status", None),
        ("python -m pytest", None),
        (".venv\\Scripts\\python.exe scripts\\selftest.py", None),
    ],
)
def test_classify(cmd: str, expected: str | None) -> None:
    assert stop.classify(_proc(100, "python.exe", cmd)) == expected


def test_classify_ignores_cmd_exe() -> None:
    assert stop.classify(_proc(100, "cmd.exe", "cmd /c start_api.bat")) is None


# --------------------------------------------------------------------------
# 「本轮是否在跑」——锁语义写反过一次
# --------------------------------------------------------------------------
def _config(state_dir: Path) -> types.SimpleNamespace:
    return types.SimpleNamespace(state_dir=str(state_dir))


def test_round_idle_when_lock_free(tmp_path: Path) -> None:
    assert stop.round_in_progress(_config(tmp_path)) is False


def test_round_busy_when_lock_held(tmp_path: Path) -> None:
    from data.akshare.lock import RunLock, lock_file

    holder = RunLock(lock_file(tmp_path))
    assert holder.acquire()
    try:
        assert stop.round_in_progress(_config(tmp_path)) is True
    finally:
        holder.release()

    # 释放后立刻恢复「空闲」，说明判定没有缓存
    assert stop.round_in_progress(_config(tmp_path)) is False


def test_wait_round_end_returns_cost(tmp_path: Path) -> None:
    cost = stop.wait_round_end(_config(tmp_path), timeout=3.0)
    assert cost is not None and cost < 1.0


# --------------------------------------------------------------------------
# 残留窗口：只认 start_*.bat 拉起的 cmd
# --------------------------------------------------------------------------
def test_orphan_window_detected() -> None:
    procs = [_proc(500, "cmd.exe", 'cmd /c "D:\\Finance\\start_api.bat" ')]
    assert stop.orphan_windows(procs) == [500]


def test_window_with_live_python_is_not_orphan() -> None:
    procs = [
        _proc(500, "cmd.exe", 'cmd /c "D:\\Finance\\start_api.bat" '),
        _proc(501, "python.exe", ".venv\\Scripts\\python.exe run.py", ppid=500),
    ]
    assert stop.orphan_windows(procs) == []


def test_user_cmd_window_untouched() -> None:
    procs = [
        _proc(500, "cmd.exe", '"C:\\Windows\\system32\\cmd.exe"'),
        _proc(501, "cmd.exe", "cmd /c git status"),
    ]
    assert stop.orphan_windows(procs) == []


# --------------------------------------------------------------------------
# 探活：Windows 下不能拿 os.kill(pid, 0) 探，会直接杀进程
# --------------------------------------------------------------------------
def test_pid_alive_self() -> None:
    assert stop.pid_alive(os.getpid()) is True


def test_pid_alive_missing() -> None:
    # 不存在的 pid 一定拿不到句柄；用 0 会让 OpenProcess 直接返回失败
    assert stop.pid_alive(999_999_999) is False
