"""手动执行一轮同步（Web 控制台「立即执行」按钮的后端）。

为什么用子进程，而不是后台线程
------------------------------
一轮同步可能跑 1~2 小时（限速 1 请求/秒 × 500 只 × 多段历史）。放在 API 进程里：

* uvicorn 热重载 / 手工重启会连带把任务丢掉；
* 线程没法「干净地停下来」，只能等它跑完。

所以 API 只负责拉起 ``python -m data sync``，自己立刻返回；刷新页面、重启后端
都不影响已经开始的同步。进程是否还活着、跑到第几只，全靠 ``state/manual.json``
这份轻量状态（子进程自己写，API 只读）。

互斥
----
子进程第一件事是抢 ``state/sync.lock``（见 :mod:`data.akshare.lock`）。拿不到说明
定时任务正在跑，会立刻以退出码 3 结束并把原因写进状态文件，不会两边同时写分片。

停止
----
不是直接 kill：先写 ``state/stop.flag``，同步循环在「两只票之间」检查它并优雅退出；
最多等 ``STOP_GRACE`` 秒，仍不退出才 TerminateProcess。这样正在写的 Parquet 分片
不会停在半个文件上（写入本身是「临时文件 + 原子替换」，最坏也只是丢当前这一只）。
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from data.akshare.lock import lock_file, probe
from data.akshare.state import (
    is_running as scheduler_is_running,
    now_iso,
    pid_alive,
    read_state,
)
from data.core.config import Settings

MANUAL_NAME = "manual.json"
STOP_NAME = "stop.flag"

# 子进程已拉起 / 已进入同步循环。两者都算「在跑」，按钮都要锁。
_LIVE_STATUS = ("starting", "running")

# 优雅停止的等待上限（秒）：一次请求最长约 retry_backoff×retries + interval
STOP_GRACE = 12.0

# 拉起后多久之内不判「启动失败」：子进程要 import pandas/duckdb，约 1~3 秒
STARTUP_GRACE = 15.0

# 保留最近多少份手动执行日志
LOG_KEEP = 20

# 「本次不限只数」时用的实际上限：远大于全市场标的数（当前约 5300），
# 传给 ``--limit`` 后由队列长度自然截断，不需要真的算「无限」。
UNLIMITED_PER_RUN = 10 ** 7

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class ManualBusy(RuntimeError):
    """当前不能开始新的手动同步（已有同步在跑）。"""


# --------------------------------------------------------------------------- #
# 状态文件
# --------------------------------------------------------------------------- #
def manual_file(state_dir: str | Path) -> Path:
    return Path(state_dir) / MANUAL_NAME


def stop_flag(state_dir: str | Path) -> Path:
    return Path(state_dir) / STOP_NAME


def read_manual(state_dir: str | Path) -> dict[str, Any]:
    import json

    path = manual_file(state_dir)
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def write_manual(state_dir: str | Path, **fields: Any) -> dict[str, Any]:
    """合并写入（临时文件 + 原子替换）；值为 None 表示删除该字段。"""
    import json

    directory = Path(state_dir)
    directory.mkdir(parents=True, exist_ok=True)
    payload = read_manual(directory)
    for key, value in fields.items():
        if value is None:
            payload.pop(key, None)
        else:
            payload[key] = value

    path = manual_file(directory)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return payload


def is_manual_running(state: dict[str, Any]) -> bool:
    """状态自称在跑且进程确实活着；被强杀后 pid 复用不会误判。

    ``starting`` 是 API 拉起子进程到子进程自己写下 ``running`` 之间的短暂状态：
    这段时间进程已经在跑，按钮就该锁住，否则连点会拉起第二个进程。
    """
    return bool(state) and state.get("status") in _LIVE_STATUS and pid_alive(state.get("pid"))


def log_tail(path: str | Path | None, size: int = 4096) -> str | None:
    """取日志最后一行非空内容——子进程启动失败时它就是最准确的报错。"""
    if not path:
        return None
    file = Path(path)
    if not file.is_file():
        return None
    try:
        with open(file, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            end = fh.tell()
            fh.seek(max(0, end - size))
            text = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    rows = [row.strip() for row in text.splitlines() if row.strip()]
    return rows[-1][:300] if rows else None


def elapsed(state: dict[str, Any]) -> float | None:
    raw = state.get("started_at")
    if not raw:
        return None
    try:
        start = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    end = datetime.now()
    if state.get("finished_at"):
        try:
            end = datetime.fromisoformat(str(state["finished_at"]))
        except ValueError:
            pass
    return max(0.0, (end - start).total_seconds())


# --------------------------------------------------------------------------- #
# 启动
# --------------------------------------------------------------------------- #
def _new_log(config: Settings) -> Path:
    """每轮一份日志，便于出问题时直接看「那一次」发生了什么。"""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_dir = Path(config.log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / f"manual_{stamp}.log"
    _trim_logs(log_dir)
    return path


def _trim_logs(log_dir: Path, keep: int = LOG_KEEP) -> None:
    try:
        files = sorted(log_dir.glob("manual_*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return
    for stale in files[keep:]:
        try:
            stale.unlink()
        except OSError:
            pass


def estimate_total(config: Settings, limit: int | None = None) -> int:
    """估算本轮会处理多少只，用于页面进度条的分母。

    不查库就直接用 ``max_symbols_per_run``，会在同步表只有 6 只时显示「0/500」，
    等子进程跑起来再跳成 6——这个跳变很显眼。所以先按同步表实际情况估一下。

    ``limit`` 是本次执行的上限（0 表示不限），与传给子进程的 ``--limit`` 保持一致，
    否则选了「全部」还是按配置的 500 算分母，进度条会一直是 100%。

    注意 ``None`` 的语义是「按配置」，不是「不限」——子进程进循环前就是这么调的。
    """
    import sqlite3

    cap = int(config.max_symbols_per_run) if limit is None else int(limit)
    if cap <= 0:
        cap = UNLIMITED_PER_RUN
    fallback = 1 if cap >= UNLIMITED_PER_RUN else max(1, cap)

    db = Path(config.db_path)
    if not db.is_file():
        return fallback
    try:
        conn = sqlite3.connect(db, timeout=3.0)
        try:
            pending = conn.execute(
                "SELECT COUNT(*) FROM stock_sync WHERE is_completed=0"
            ).fetchone()[0]
            total = conn.execute("SELECT COUNT(*) FROM stock_sync").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error:
        return fallback
    # 与 Syncer.run 的取队规则一致：未完成优先，全部完成时兜底检查全部
    target = int(pending or total or 0)
    return min(target, cap) or fallback


def start(config: Settings, limit: int | None = None) -> dict[str, Any]:
    """启动一次手动同步，立即返回（不等它跑完）。

    ``limit``：本次最多处理多少只；``None`` 用配置里的 ``max_symbols_per_run``，
    ``0`` 表示不限（一次把待同步队列跑完）。
    """
    config.ensure_dirs()
    state_dir = config.state_dir

    live = read_manual(state_dir)
    if is_manual_running(live):
        raise ManualBusy(
            f"已有手动同步在执行（pid {live.get('pid')}，"
            f"已完成 {live.get('done') or 0}/{live.get('total') or 0} 只）"
        )

    sched = read_state(state_dir)
    if scheduler_is_running(sched) and sched.get("last_run_status") == "running":
        raise ManualBusy("定时任务正在执行本轮同步，请等它结束后再手动执行")

    # 兜底：命令行手工跑的 sync、或刚被拉起但状态还没落盘的子进程
    if not probe(lock_file(state_dir)):
        raise ManualBusy("另一个同步进程正在执行（定时任务或命令行 sync），请稍后再试")

    stop_flag(state_dir).unlink(missing_ok=True)
    log_path = _new_log(config)

    # --root 是 argparse 的**全局**参数，必须放在子命令前面，
    # 否则 `sync --root X` 会被当成 sync 自己的未知参数，进程秒退。
    cmd = [
        sys.executable, "-m", "data",
        "--root", str(config.root),
        "sync", "--trigger", "manual",
    ]
    if limit is not None:
        cmd += ["--limit", str(int(limit))]
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"       # 日志实时可见，不被缓冲吞在进程里
    prior = env.get("PYTHONPATH")
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(PROJECT_ROOT), prior) if p)

    flags = 0
    if os.name == "nt":  # 不弹黑窗；新进程组保证 API 退出后子进程继续跑
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP

    handle = open(log_path, "ab")
    try:
        proc = subprocess.Popen(  # noqa: S603 - 参数固定，无 shell
            cmd,
            cwd=str(PROJECT_ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=handle,
            stderr=subprocess.STDOUT,
            creationflags=flags,
        )
    except OSError as exc:
        write_manual(state_dir, status="error", error=f"启动同步进程失败：{exc}",
                     finished_at=now_iso(), log_path=str(log_path))
        raise RuntimeError(f"启动同步进程失败：{exc}") from exc
    finally:
        handle.close()   # 子进程已继承句柄，父进程这份必须关掉

    return write_manual(
        state_dir,
        pid=proc.pid,
        # 真正是否跑起来由子进程自己改写成 running；这里先记「已拉起」，
        # 万一子进程秒退（参数错误、依赖缺失），页面能凭 pid 已死 + 日志说明看出来
        status="starting",
        trigger="manual",
        started_at=now_iso(),
        finished_at=None,
        done=0,
        total=estimate_total(config, limit),
        limit=limit,          # None 表示「按配置」，页面据此显示本次上限
        symbols=0,
        bars_written=0,
        requests=0,
        error=None,
        log_path=str(log_path),
    )


# --------------------------------------------------------------------------- #
# 停止
# --------------------------------------------------------------------------- #
def _terminate(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGTERM)   # Windows 下等价于 TerminateProcess
    except OSError:
        pass


def _wait_stopped(state_dir: Path, pid: int | None, timeout: float) -> bool:
    """等同步循环真正退出。

    不能只看 pid：venv 的 ``python.exe`` 有时只是个转发器，``Popen.pid`` 会先退出，
    真正的解释器还在跑。所以再加一条判据——``sync.lock`` 是否还被持有：
    锁释放了才是真的结束。
    """
    deadline = time.time() + max(0.0, timeout)
    while time.time() < deadline:
        if read_manual(state_dir).get("status") not in _LIVE_STATUS:
            return True
        if not pid_alive(pid) and probe(lock_file(state_dir)):
            # 进程和锁都没了：同步循环已经结束，可能只差最后一次状态写入
            time.sleep(0.4)
            return True
        time.sleep(0.25)
    return False


def stop(config: Settings, grace: float = STOP_GRACE) -> dict[str, Any]:
    """请求停止正在执行的同步：手动子进程优先，其次是调度进程的当前轮。"""
    state_dir = config.state_dir
    state = read_manual(state_dir)
    pid = state.get("pid")

    # 只要状态自称在跑就走停止流程：pid 可能是转发器的，已经不存在了
    if state.get("status") in _LIVE_STATUS:
        stop_flag(state_dir).write_text(now_iso(), encoding="utf-8")
        graceful = _wait_stopped(state_dir, pid, grace)
        if not graceful:
            if pid:
                _terminate(int(pid))
            _wait_stopped(state_dir, pid, 3.0)

        write_manual(state_dir, pid=None, status="stopped", finished_at=now_iso())
        return {"stopped": True, "graceful": graceful, "pid": pid, "target": "manual"}

    # 没有手动任务，但调度进程可能正在跑本轮：同一个 stop.flag 它也会读
    sched = read_state(state_dir)
    if scheduler_is_running(sched) and sched.get("last_run_status") == "running":
        stop_flag(state_dir).write_text(now_iso(), encoding="utf-8")
        deadline = time.time() + max(0.0, grace)
        while time.time() < deadline:
            if read_state(state_dir).get("last_run_status") != "running":
                return {"stopped": True, "graceful": True, "target": "scheduler"}
            time.sleep(0.3)
        return {
            "stopped": True,
            "graceful": False,
            "target": "scheduler",
            "reason": "已发出停止请求，但调度进程尚未在当前标的写完后退出",
        }

    return {"stopped": False, "reason": "当前没有同步任务在执行"}


# --------------------------------------------------------------------------- #
# 出参
# --------------------------------------------------------------------------- #
def payload(config: Settings) -> dict[str, Any]:
    """给 Web 控制台的手动任务状态（只读，不改任何文件）。"""
    state = read_manual(config.state_dir)
    span = elapsed(state)
    running = is_manual_running(state)

    status = state.get("status")
    error = state.get("error")
    sched = read_state(config.state_dir)
    if status in _LIVE_STATUS and not running:
        if status == "starting" and (span is None or span < STARTUP_GRACE):
            # 还处在「Popen 已返回、子进程尚未写下自己的 pid」的窗口里。
            # Windows 下 venv 的 python.exe 会再做一次转发，这一段 Popen.pid
            # 往往已经消失，此时判失败会误报，先按「在跑」显示。
            running = True
        elif status == "starting":
            status = "error"
            error = error or log_tail(state.get("log_path")) or "同步进程启动后立即退出"
        else:
            status = "interrupted"
            error = error or "同步进程已退出（被强杀或崩溃），下一轮会自动续补"

    return {
        "running": running,
        "status": status,
        "pid": state.get("pid") if running else None,
        "started_at": state.get("started_at"),
        "finished_at": state.get("finished_at"),
        "elapsed": round(span, 1) if span is not None else None,
        "done": int(state.get("done") or 0),
        "total": int(state.get("total") or 0),
        "symbols": int(state.get("symbols") or 0),
        "bars_written": int(state.get("bars_written") or 0),
        "requests": int(state.get("requests") or 0),
        "error": error,
        # 本次执行上限：None=按配置，0=不限（全部待同步），>0=指定只数
        "limit": state.get("limit"),
        "stop_requested": running and stop_flag(config.state_dir).is_file(),
        # 调度进程此刻正在跑本轮：页面也可以点「停止」，走同一个 stop.flag
        "scheduler_busy": scheduler_is_running(sched) and sched.get("last_run_status") == "running",
        "log_path": state.get("log_path"),
    }