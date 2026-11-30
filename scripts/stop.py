"""停止 Finance 的后台进程（API / 采集守护 / 手动同步），并清理残留状态。

为什么不是一句 ``taskkill``
---------------------------
三个进程的收尾方式完全不同：

* **采集进程**（``-m data serve`` / ``-m data sync``）正在往 Parquet 分片写数据，
  直接杀可能丢掉当前这一只。所以先写 ``state/stop.flag``，让它跑到两只票之间自己退出，
  超时才强杀（和页面上的「停止」按钮同一套机制）。
* **API**（``run.py``）只读，强杀安全，但要连它外面的 cmd 窗口一起关掉，
  否则 bat 会停在 ``pause`` 上留一个空窗口。
* **状态文件**必须一起收拾：``sync_run`` 里的 ``running`` 记录、``manual.json``、
  残留的 ``stop.flag``。不清理的话下次一启动就被上次的 flag 立刻停掉。

用法::

    stop.bat                    # 停 API + 采集，带确认提示
    stop.bat --yes              # 不问，直接停
    stop.bat --status           # 只看谁在跑，不动手
    stop.bat api                # 只停 API
    stop.bat sync               # 只停采集
    stop.bat --dry-run          # 打印将要结束的进程，不执行

退出码：0=已停干净（或本来就没跑），1=有进程没停下来。
"""

from __future__ import annotations

import argparse
import base64
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 强杀后的等待上限（秒）；优雅停止的等待由 --grace 控制
FORCE_WAIT = 5.0

# PowerShell 里一次拿全进程：cmd.exe 也要，用来找出双击 bat 打开的那个窗口
_PS = r"""
$ErrorActionPreference = 'SilentlyContinue'
$OutputEncoding = [Console]::OutputEncoding = [Text.Encoding]::UTF8
Get-CimInstance Win32_Process -Filter "Name like 'python%' or Name = 'cmd.exe'" |
  Select-Object ProcessId, ParentProcessId, Name, CommandLine |
  ConvertTo-Json -Compress -Depth 3
"""


# --------------------------------------------------------------------------
# 进程探测
# --------------------------------------------------------------------------
def list_processes() -> list[dict]:
    """返回 [{pid, ppid, name, cmdline}]，拿不到就返回空列表（不抛异常）。"""
    encoded = base64.b64encode(_PS.encode("utf-16-le")).decode("ascii")
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return []

    text = out.stdout.decode("utf-8", "replace").strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return []
    if isinstance(data, dict):
        data = [data]

    result = []
    for row in data:
        pid = row.get("ProcessId")
        if not pid:
            continue
        result.append(
            {
                "pid": int(pid),
                "ppid": int(row.get("ParentProcessId") or 0),
                "name": (row.get("Name") or "").lower(),
                "cmd": row.get("CommandLine") or "",
            }
        )
    return result


def pid_alive(pid: int | None) -> bool:
    """注意：Windows 下 ``os.kill(pid, 0)`` 会直接 TerminateProcess，不能用它探活。"""
    if not pid:
        return False
    import ctypes

    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def listening_pids(port: int) -> set[int]:
    try:
        out = subprocess.run(
            ["netstat", "-ano"], capture_output=True, timeout=20
        )
    except (OSError, subprocess.SubprocessError):
        return set()

    pids: set[int] = set()
    for line in out.stdout.decode("gbk", "replace").splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0].upper() != "TCP":
            continue
        if parts[3].upper() != "LISTENING":
            continue
        if parts[1].rsplit(":", 1)[-1] == str(port):
            try:
                pids.add(int(parts[4]))
            except ValueError:
                continue
    return pids


def classify(proc: dict) -> str | None:
    """把 python 进程归到 api / sync，其他返回 None。"""
    if not proc["name"].startswith("python"):
        return None
    cmd = proc["cmd"]
    if not cmd or "stop.py" in cmd:
        return None
    if "-m data serve" in cmd or "run_sync.py" in cmd:
        return "sync"
    if "-m data sync" in cmd:
        return "sync"
    # uvicorn 的 reload 父子进程都是 run.py；run.py 必须在最后判断，
    # 否则命令行里同时出现 run.py 与 -m data 的情况会被误判
    if "run.py" in cmd:
        return "api"
    return None


def window_owner(pid: int, procs: dict[int, dict]) -> int | None:
    """沿父进程链向上找：这个 python 进程是哪个控制台窗口拉起来的。

    认两种：``start_all.bat`` 窗口里跑 ``launch.py --child``（现结构），
    以及历史上的 ``start_api.bat`` / ``start_sync.bat`` 包一层 cmd（老结构）。
    用户自己开的命令行窗口不在白名单里，不会误伤。
    """
    seen = set()
    cur = pid
    while cur and cur not in seen:
        seen.add(cur)
        proc = procs.get(cur)
        if not proc:
            return None
        parent = procs.get(proc["ppid"])
        if not parent:
            return None
        cmd = parent["cmd"].lower()
        if parent["name"] == "cmd.exe":
            if "start_api.bat" in cmd or "start_sync.bat" in cmd or "start_all.bat" in cmd:
                return parent["pid"]
            return None
        # 现结构：start 直接起 python（launch.py --child），窗口跟着它走
        if parent["name"].startswith("python") and "launch.py" in cmd and "--child" in cmd:
            return parent["pid"]
        cur = parent["pid"]
    return None


def orphan_windows(procs: list[dict]) -> list[int]:
    """双击 bat 留下、但 python 已经退出的空窗口。

    bat 里出错会 ``pause``，窗口就一直挂着。这类进程没有子 python，
    靠 python 反查父窗口是找不到的，必须单独扫。
    """
    parents_with_child = {p["ppid"] for p in procs if p["name"].startswith("python")}
    pids = []
    for proc in procs:
        if proc["name"] != "cmd.exe":
            continue
        cmd = proc["cmd"].lower()
        if "start_api.bat" not in cmd and "start_sync.bat" not in cmd:
            continue
        if proc["pid"] in parents_with_child:
            continue
        pids.append(proc["pid"])
    return pids


def taskkill(pid: int, *, tree: bool = True, force: bool = True) -> bool:
    args = ["taskkill", "/PID", str(pid)]
    if tree:
        args.append("/T")
    if force:
        args.append("/F")
    try:
        out = subprocess.run(args, capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return False
    return out.returncode == 0


def wait_gone(pids: list[int], timeout: float) -> list[int]:
    deadline = time.time() + max(0.0, timeout)
    while time.time() < deadline:
        left = [p for p in pids if pid_alive(p)]
        if not left:
            return []
        time.sleep(0.3)
    return [p for p in pids if pid_alive(p)]


# --------------------------------------------------------------------------
# 配置与状态
# --------------------------------------------------------------------------
def load_config():
    from data.core.config import Settings

    return Settings.load()


def now_iso() -> str:
    from data.akshare.state import now_iso as _now

    return _now()


def cleanup_state(config) -> list[str]:
    """收拾被杀进程留下的痕迹：停止标记、running 状态、未收尾的运行记录。"""
    notes: list[str] = []
    state_dir = Path(config.state_dir)

    flag = state_dir / "stop.flag"
    if flag.exists():
        flag.unlink(missing_ok=True)
        notes.append("清掉残留的 stop.flag")

    try:
        from data.akshare import manual

        state = manual.read_manual(state_dir)
        if state.get("status") in {"starting", "running"} and not manual.is_manual_running(state):
            manual.write_manual(
                state_dir, pid=None, status="stopped", finished_at=now_iso()
            )
            notes.append("手动执行状态收尾为 stopped")
    except Exception:  # noqa: BLE001 - 状态收拾失败不该影响「已停下」这个结论
        pass

    try:
        from data.akshare.state import read_state, write_state

        if read_state(state_dir).get("last_run_status") == "running":
            write_state(state_dir, last_run_status="interrupted", stopped_at=now_iso())
            notes.append("调度状态由 running 改为 interrupted")
    except Exception:  # noqa: BLE001
        pass

    try:
        from data.store import Store

        cleaned = Store(config.db_path).finish_stale_runs()
        if cleaned:
            notes.append(f"清理 {cleaned} 条 running 运行记录")
    except Exception:  # noqa: BLE001
        pass

    return notes


# --------------------------------------------------------------------------
# 状态
# --------------------------------------------------------------------------
def describe(config) -> dict:
    procs = list_processes()
    by_pid = {p["pid"]: p for p in procs}

    api_pids = sorted({p["pid"] for p in procs if classify(p) == "api"})
    sync_pids = sorted({p["pid"] for p in procs if classify(p) == "sync"})
    orphans = orphan_windows(procs)
    port = int(getattr(config, "port", 8000))
    listeners = listening_pids(port)

    state_dir = Path(config.state_dir)
    heartbeat = None
    last_status = None
    try:
        raw = json.loads((state_dir / "scheduler.json").read_text(encoding="utf-8"))
        heartbeat = raw.get("heartbeat")
        last_status = raw.get("last_run_status")
    except (OSError, json.JSONDecodeError):
        pass

    return {
        "port": port,
        "api_pids": api_pids,
        "api_listening": bool(listeners),
        "sync_pids": sync_pids,
        "orphans": orphans,
        "scheduler_heartbeat": heartbeat,
        "scheduler_last_status": last_status,
        "windows": {p: window_owner(p, by_pid) for p in api_pids + sync_pids},
        "procs": by_pid,
    }


def print_status(info: dict) -> None:
    def mark(ok: bool) -> str:
        return "运行中" if ok else "未运行"

    api = info["api_pids"]
    if api:
        pids = "/".join(str(p) for p in api)
        print(f"  API      : {mark(True)}  127.0.0.1:{info['port']}  (pid {pids})")
    elif info["api_listening"]:
        print(f"  API      : {mark(True)}  127.0.0.1:{info['port']}  (端口被非本项目的进程占用)")
    else:
        print(f"  API      : {mark(False)}  127.0.0.1:{info['port']}")

    sync = info["sync_pids"]
    if sync:
        pids = "/".join(str(p) for p in sync)
        hb = info["scheduler_heartbeat"] or "—"
        print(f"  采集     : {mark(True)}  (pid {pids})  心跳 {hb}")
    else:
        print(f"  采集     : {mark(False)}")

    last = info["scheduler_last_status"]
    if last:
        print(f"  上一轮   : {last}")

    orphans = info.get("orphans") or []
    if orphans:
        pids = "/".join(str(p) for p in orphans)
        print(f"  残留窗口 : {len(orphans)} 个 (pid {pids})，stop 时会一并关掉")


# --------------------------------------------------------------------------
# 停止
# --------------------------------------------------------------------------
def round_in_progress(config) -> bool:
    """当前是否有同步任务正在写数据（调度本轮 / 命令行或页面手动的子进程）。

    停止要等的是「这一轮写完」，而不是「进程退出」：``serve`` 是常驻守护，
    本轮结束后它会继续等下一个 cron，不会自己走。
    """
    try:
        from data.akshare.lock import lock_file, probe

        # probe 返回 True 表示「锁空闲」，取反才是「有人正在同步」
        if not probe(lock_file(config.state_dir)):
            return True
    except Exception:  # noqa: BLE001
        pass

    try:
        from data.akshare.state import read_state

        if read_state(config.state_dir).get("last_run_status") == "running":
            return True
    except Exception:  # noqa: BLE001
        pass

    try:
        from data.akshare import manual

        state = manual.read_manual(config.state_dir)
        if manual.is_manual_running(state):
            return True
    except Exception:  # noqa: BLE001
        pass

    return False


def wait_round_end(config, timeout: float) -> float | None:
    """等本轮跑完，返回耗时；超时返回 None。"""
    started = time.time()
    while time.time() - started < max(0.0, timeout):
        if not round_in_progress(config):
            return time.time() - started
        time.sleep(0.4)
    return None


def stop_sync(info: dict, config, *, grace: float, dry: bool) -> tuple[bool, list[str]]:
    pids = info["sync_pids"]
    if not pids:
        return True, ["采集进程本来就没在运行"]

    lines = [f"采集进程 pid {'/'.join(str(p) for p in pids)}"]
    if dry:
        return True, lines + ["（dry-run，未执行）"]

    # 1) 优雅：落 stop.flag，让同步循环在两只票之间收尾（不打断分片写入）
    from data.akshare.manual import stop_flag

    busy = round_in_progress(config)
    if busy:
        stop_flag(config.state_dir).write_text(now_iso(), encoding="utf-8")
        print(f"  正在同步，等当前这只票写完（最多 {grace:g} 秒）…")
        cost = wait_round_end(config, grace)
        if cost is None:
            lines.append("本轮未在宽限期内收尾，直接结束进程（当前分片是原子替换，最多丢这一只）")
        else:
            lines.append(f"本轮已在 {cost:.1f} 秒内收尾（状态 interrupted）")

    # 2) 剩下的就是常驻守护本身 / 已经跑完但窗口没关的 python
    left = [pid for pid in pids if pid_alive(pid)]
    if left:
        for pid in left:
            taskkill(pid)
            win = info["windows"].get(pid)
            if win:
                taskkill(win)
        left = wait_gone(left, FORCE_WAIT)

    # 3) 关掉双击 bat 留下的窗口（python 已退，cmd 还停在 pause）
    for pid in pids:
        win = info["windows"].get(pid)
        if win and pid_alive(win):
            taskkill(win)

    ok = not left
    lines.append("采集进程已停止" if ok else f"仍有进程未退出：{left}")
    return ok, lines


def stop_api(info: dict, config, *, dry: bool) -> tuple[bool, list[str]]:
    pids = set(info["api_pids"])
    # 端口在监听但没匹配到 run.py：可能是启动时换了工作目录，按监听者兜底
    if not pids and info["api_listening"]:
        pids = listening_pids(int(getattr(config, "port", 8000)))

    if not pids:
        return True, ["API 本来就没在运行"]

    pids = sorted(pids)
    lines = [f"API 进程 pid {'/'.join(str(p) for p in pids)}"]
    if dry:
        return True, lines + ["（dry-run，未执行）"]

    # 只杀最上层的那个，/T 会带走 uvicorn 的 reload 子进程
    by_pid = info["procs"]
    roots = [p for p in pids if by_pid.get(p, {}).get("ppid") not in pids] or pids
    for pid in roots:
        taskkill(pid)

    left = wait_gone(pids, 3.0)
    # 窗口还挂着（bat 走到 pause）就一并关掉
    for pid in pids:
        win = info["windows"].get(pid)
        if win and pid_alive(win):
            taskkill(win)

    ok = not left
    if ok:
        # 端口可能还处于 TIME_WAIT，稍等一下再判断「是否真的空出来了」
        time.sleep(0.5)
        lines.append("API 已停止，端口已释放" if not listening_pids(int(getattr(config, "port", 8000)))
                     else "API 已停止（端口仍显示 LISTENING，稍等几秒会自动释放）")
    else:
        lines.append(f"仍有进程未退出：{left}")
    return ok, lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="stop.py",
        description="停止 Finance 的 API / 采集进程并清理状态",
    )
    parser.add_argument(
        "target", nargs="?", default="all", choices=["all", "api", "sync"],
        help="停谁：all（默认）/ api / sync",
    )
    parser.add_argument("--status", action="store_true", help="只看状态，不动手")
    parser.add_argument("--dry-run", action="store_true", help="打印将要结束的进程，不执行")
    parser.add_argument("--yes", "-y", action="store_true", help="不询问，直接停")
    parser.add_argument("--grace", type=float, default=15.0,
                        help="采集进程优雅退出的等待秒数（默认 15）")
    args = parser.parse_args(argv)

    config = load_config()
    info = describe(config)

    if args.status:
        print("服务状态：")
        print_status(info)
        return 0

    targets = ["api", "sync"] if args.target == "all" else [args.target]
    is_up = {
        "api": bool(info["api_pids"] or info["api_listening"]),
        "sync": bool(info["sync_pids"]),
    }
    running = [t for t in targets if is_up[t]]
    orphans = info.get("orphans") or []

    if not running and not orphans:
        print("没有在运行的服务（API 与采集都没起）。")
        print_status(info)
        return 0

    if not args.yes and not args.dry_run:
        print("将要停止：")
        print_status(info)
        try:
            answer = input("\n确认停止？(y/N) ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            answer = ""
        if answer not in {"y", "yes"}:
            print("已取消。")
            return 0

    ok_all = True
    for target in running:
        if target == "sync":
            ok, lines = stop_sync(info, config, grace=args.grace, dry=args.dry_run)
        else:
            ok, lines = stop_api(info, config, dry=args.dry_run)
        print("\n".join(f"  {line}" for line in lines))
        ok_all = ok_all and ok

    # python 已经退了、bat 还停在 pause 上的空窗口
    if orphans and args.dry_run:
        print(f"  将关闭 {len(orphans)} 个残留窗口：{'/'.join(str(p) for p in orphans)}（dry-run，未执行）")
    elif orphans:
        closed = [p for p in orphans if taskkill(p)]
        if closed:
            print(f"  关闭 {len(closed)} 个残留窗口（bat 停在 pause）")

    if args.dry_run:
        return 0

    notes = cleanup_state(config)
    for note in notes:
        print(f"  {note}")

    print()
    print_status(describe(config))
    print("\n全部已停止。" if ok_all else "\n有进程没停下来，请查看上面的 pid 用任务管理器处理。")
    return 0 if ok_all else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
