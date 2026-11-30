"""一个入口同时拉起后端 API 与采集守护：两个窗口、两个独立进程，互不影响。

为什么合并
----------
三进程架构里 API（``run.py``）只读、采集（``-m data serve``）只写，两者只通过
``var/`` 里的库与状态文件交汇，本来就没有启动顺序依赖。但每天双击两个 bat 太麻烦，
所以这里加一个合并入口。**合并的只是「启动动作」**：

* 仍然是两个独立控制台窗口、两个独立进程。任一窗口崩溃或被 Ctrl+C，另一个照跑；
  关掉哪个窗口就停哪个，不会连带。
* **重复双击是幂等的**：已经在跑的一方直接跳过，不会再起第二个实例
  （重复起 API 会撞端口，重复起采集会撞 ``sync.lock`` 白白多一个窗口）。
* 启动采集前先清掉上次异常退出留下的 ``stop.flag``，否则新进程连一轮都跑不起来。

窗口里跑的是 ``launch.py --child api|sync``：子进程自己前台拉起 run.py / data serve，
这样「起窗口」和「起进程」只有一份实现，不会再出现某个 bat 改了一半的走样。

用法::

    start_all.bat                # 两个都起，已在跑的跳过
    start_all.bat api            # 只起 API
    start_all.bat sync           # 只起采集
    start_all.bat --status       # 只看谁在跑，不动手
    start_all.bat --dry-run      # 只打印将要做什么，不启动
    start_all.bat --port 9000    # 指定 API 端口（默认读 var/config.json）

退出码：0=该起的都起来了，1=有进程没起来。
"""

from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 与 stop.bat 共用同一套进程识别：靠命令行分辨 api / sync，
# 别自己再写一遍 netstat 判断，两处口径不一致时最容易出现「停了这头、那头还在」
import stop as stopper  # noqa: E402

API_TITLE = "Finance API"
SYNC_TITLE = "Finance Sync"
SYNC_WAIT = 10.0     # 等采集进程出现在进程表里的秒数
MIN_API_WAIT = 5.0


def _fix_stdout() -> None:
    """GBK 控制台下遇到写不出的字符退化成 ?，不要因为一个符号整个脚本崩掉。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass


def python_exe() -> str:
    """优先用项目虚拟环境，没有就退回当前解释器。"""
    exe = ROOT / ".venv" / "Scripts" / "python.exe"
    return str(exe) if exe.is_file() else sys.executable


def child_argv(target: str, port: int | None = None) -> list[str]:
    """窗口里真正跑的东西：API 是 ``run.py``，采集是 ``-m data serve``。"""
    exe = python_exe()
    if target == "sync":
        return [exe, "-m", "data", "serve"]
    argv = [exe, "run.py"]
    if port:
        argv += ["--port", str(port)]
    return argv


def spawn(target: str, title: str, port: int | None = None) -> None:
    """用 ``start`` 起一个独立控制台窗口，launch.py 退出后窗口继续存在。

    窗口里跑 ``launch.py --child``（而不是又一份 bat）：错误提示、失败时留住窗口
    这些逻辑只有一份实现，日后改起来不会两头不同步。
    """
    argv = [str(Path(__file__).resolve()), "--child", target]
    if target == "api" and port:
        argv += ["--port", str(port)]
    quoted = " ".join(f'"{arg}"' for arg in argv)
    line = f'start "{title}" /D "{ROOT}" "{python_exe()}" {quoted}'
    # 三个 DEVNULL 是必须的：新窗口有自己的控制台，但如果这里继承了调用方的
    # stdout 句柄，从管道里调用时那一头永远等不到 EOF，会一直挂住。
    subprocess.Popen(
        line,
        cwd=str(ROOT),
        shell=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _hold_window(seconds: float = 20.0) -> None:
    """异常退出时把窗口留住，让人看得到报错。

    不能无脑 ``input()``：`stop.bat` 硬杀 API 时这个父进程也会走到这里，
    永久挂着的窗口正是 stop.py 一直想收拾的「孤儿窗口」。等 20 秒自动关最省事。
    """
    try:
        if not sys.stdin or not sys.stdin.isatty():
            return
    except (AttributeError, ValueError):
        return
    print(f"\n窗口 {int(seconds)} 秒后自动关闭，按任意键立即关闭。")
    try:
        import msvcrt

        deadline = time.time() + seconds
        while time.time() < deadline:
            if msvcrt.kbhit():
                msvcrt.getch()
                return
            time.sleep(0.2)
    except (ImportError, OSError):
        pass


def run_child(target: str, port: int | None = None) -> int:
    """子窗口入口：前台跑 API 或采集，退出码非 0 时留住窗口。"""
    argv = child_argv(target, port)
    env = os.environ.copy()
    env["PYTHONUTF8"] = "0"
    env["PYTHONIOENCODING"] = "gbk:replace"
    print(f"[{target}] {' '.join(argv)}", flush=True)
    try:
        rc = subprocess.run(argv, cwd=str(ROOT), env=env).returncode
    except KeyboardInterrupt:      # Ctrl+C 会同时打到父进程
        return 130
    if rc:
        print(f"\n[{target}] 已退出，退出码 {rc}")
        if target == "api":
            print("  1) 端口被占用：start_all.bat api --port 9000")
            print("  2) 依赖缺失  ：.venv\\Scripts\\python.exe -m pip install -r requirements.txt")
            print("  3) 通达信目录：检查 FIN_TDX_DIR")
        else:
            print("  异常退出请看 var\\logs\\ 下的日志；"
                  "提示锁被占用说明另一个同步任务正在跑")
        _hold_window()
    return rc


def wait_port(port: int, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.6):
                return True
        except OSError:
            time.sleep(0.3)
    return False


def pids_of(kind: str, timeout: float) -> list[int]:
    """轮询进程表，直到 ``kind``（api / sync）出现或超时。"""
    deadline = time.time() + timeout
    while True:
        procs = stopper.list_processes()
        pids = sorted({p["pid"] for p in procs if stopper.classify(p) == kind})
        if pids or time.time() >= deadline:
            return pids
        time.sleep(1.0)


def parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="launch.py",
        description="同时启动后端 API 与采集守护（两个独立窗口，互不影响）",
    )
    parser.add_argument(
        "target", nargs="?", default="all", choices=["all", "api", "sync"],
        help="起谁：all（默认）/ api / sync",
    )
    parser.add_argument("--port", type=int, default=None, help="API 端口（默认取配置）")
    parser.add_argument("--status", action="store_true", help="只看谁在跑，不动手")
    parser.add_argument("--dry-run", action="store_true", help="只打印将要做什么")
    parser.add_argument("--wait", type=float, default=25.0, help="等 API 就绪的秒数（默认 25）")
    # 内部参数：spawn 出来的窗口用它，正常使用碰不到
    parser.add_argument("--child", choices=["api", "sync"], help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def build_plan(
    *,
    want_api: bool,
    want_sync: bool,
    api_pids: list[int],
    sync_pids: list[int],
    listeners: set[int],
    port: int,
    config_port: int,
    heartbeat: str | None = None,
) -> tuple[list[str], list[str]]:
    """决定这一轮真正要启谁，返回 ``(plan, skip 原因)``。

    「重复双击不会起第二个实例」这条承诺就落在这里，抽成纯函数才好测。
    """
    plan: list[str] = []
    skip: list[str] = []

    if want_api:
        # --port 换了端口时，config.port 上跑着的 run.py 不算「已在本端口运行」
        if api_pids and port == config_port:
            pids = "/".join(str(p) for p in api_pids)
            skip.append(f"API 已在运行（pid {pids}），页面 http://127.0.0.1:{port}/ui/")
        elif listeners:
            skip.append(f"端口 {port} 已被占用（不是本项目的 run.py），换 --port 或先腾出端口")
        else:
            plan.append("api")

    if want_sync:
        if sync_pids:
            pids = "/".join(str(p) for p in sync_pids)
            skip.append(f"采集已在运行（pid {pids}，心跳 {heartbeat or '—'}）")
        else:
            plan.append("sync")

    return plan, skip


def main(argv: list[str] | None = None) -> int:
    _fix_stdout()
    args = parse(argv)

    if args.child:
        return run_child(args.child, args.port)

    config = stopper.load_config()
    config_port = int(getattr(config, "port", 8000) or 8000)
    port = args.port or config_port

    if sys.platform != "win32":
        print("这个入口依赖 Windows 的 start / cmd，非 Windows 请分别启动两个进程。")
        return 1

    print("检查现有进程（约 1-2 秒）...")
    info = stopper.describe(config)
    listeners = stopper.listening_pids(port)

    if args.status:
        print("\n服务状态：")
        stopper.print_status(info)
        if info["scheduler_last_status"] == "running" and not info["sync_pids"]:
            print("  说明：采集进程不在，这条 running 是上次被强杀留下的，"
                  "下次启动采集会自动改成 interrupted")
        print(f"\n页面： http://127.0.0.1:{port}/ui/")
        return 0

    plan, skip = build_plan(
        want_api=args.target in {"all", "api"},
        want_sync=args.target in {"all", "sync"},
        api_pids=info["api_pids"],
        sync_pids=info["sync_pids"],
        listeners=listeners,
        port=port,
        config_port=config_port,
        heartbeat=info["scheduler_heartbeat"],
    )

    for line in skip:
        print(f"[跳过] {line}")

    if not plan:
        print(f"\n没有要启动的进程。页面： http://127.0.0.1:{port}/ui/")
        return 0

    # 两个进程各记各的结果：一方起不来，绝不拦着另一方启动
    ok = {"api": True, "sync": True}

    if "api" in plan:
        print(f"[启动] API     127.0.0.1:{port}   窗口「{API_TITLE}」")
        if not args.dry_run:
            spawn("api", API_TITLE, port if port != config_port else None)
            wait = max(MIN_API_WAIT, args.wait)
            if wait_port(port, wait):
                print(f"[就绪] API 已监听 http://127.0.0.1:{port}/ui/")
            else:
                ok["api"] = False
                print(f"[警告] {int(wait)} 秒内没监听上 {port}，看「{API_TITLE}」窗口的报错")

    if "sync" in plan:
        if args.dry_run:
            print(f"[启动] 采集    窗口「{SYNC_TITLE}」")
        else:
            # 上次若是强杀，stop.flag 会留在 state 里，新进程读到它立刻就会退
            notes = stopper.cleanup_state(config)
            for note in notes:
                print(f"[清理] {note}")
            print(f"[启动] 采集    窗口「{SYNC_TITLE}」（启动即先跑一轮）")
            spawn("sync", SYNC_TITLE)
            if pids_of("sync", SYNC_WAIT):
                print("[就绪] 采集进程已起来，按 var/config.json 的 cron 常驻")
            else:
                ok["sync"] = False
                print(f"[警告] {int(SYNC_WAIT)} 秒内没看到采集进程，看「{SYNC_TITLE}」窗口的输出")

    if args.dry_run:
        print("\n（dry-run，什么都没启动）")
        return 0

    print("\n启动完成：")
    if ok["api"]:
        print(f"  页面    http://127.0.0.1:{port}/ui/")
    for name, label in (("api", "API"), ("sync", "采集")):
        if not ok[name]:
            print(f"  {label}  没起来，看它自己的窗口")
    print("  停止    stop.bat（两个一起停） / 关掉对应窗口只停那一个")
    return 0 if all(ok.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
