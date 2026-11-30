"""Cron 定时任务。

Windows 没有原生 cron，这里用 APScheduler 的 ``CronTrigger.from_crontab`` 在进程内跑，
cron 表达式写在 ``akshare_data/config.json`` 的 ``cron`` 字段里，改完重启即生效。

同时提供 ``install_task()`` 生成 Windows 计划任务的注册命令（二选一）：
常驻进程更适合需要「冷却后自动接着补」的场景，计划任务更适合「跑完就退出」。

进程状态（pid / 心跳 / 下次触发时间 / 上一轮结果）写在 ``state/scheduler.json``，
Web 控制台只读这份状态，不去猜进程是否还活着。
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
from datetime import datetime
from typing import Callable
from zoneinfo import ZoneInfo

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger

from data.core.config import SyncConfig
from data.akshare.lock import RunLock, lock_file
from data.akshare.manual import stop_flag
from data.akshare.ratelimit import RateLimiter
from data.akshare.sources import AkshareSource
from data.akshare.state import now_iso, write_state
from data.store import Store
from data.akshare.syncer import RunReport, Syncer

logger = logging.getLogger("data.akshare.scheduler")

TASK_ID = "akshare-sync"
HEARTBEAT_ID = "scheduler-heartbeat"


def build_syncer(config: SyncConfig, with_calendar: bool = True) -> Syncer:
    """组装依赖。"""
    config.ensure_dirs()
    store = Store.from_config(config)
    limiter = RateLimiter(config.interval, config.state_dir / "ratelimit")
    source = AkshareSource(
        limiter, max_retries=config.max_retries, retry_backoff=config.retry_backoff
    )
    return Syncer(store, source, config)


def run_job(config: SyncConfig, trigger: str = "cron",
            should_stop: "Callable[[], bool] | None" = None) -> RunReport:
    syncer = build_syncer(config)
    report = syncer.run(trigger=trigger, should_stop=should_stop)
    logger.info("同步完成: %s", report.summary())
    if config.export_csv:
        for row in syncer.store.list_symbols():
            syncer.export_csv(row["symbol"])
    return report


def _next_fire(config: SyncConfig) -> str | None:
    """按 cron 算出下一次触发时间。

    调度器刚 fire 完的那一瞬间，``job.next_run_time`` 还是「刚才那次」，
    心跳 20 秒才刷新一次，界面会短暂显示一个已经过去的时间。
    这里在每轮结束后主动算一次，避免误导。
    """
    try:
        tz = ZoneInfo(config.timezone)
        trigger = CronTrigger.from_crontab(config.cron, timezone=tz)
        moment = trigger.get_next_fire_time(None, datetime.now(tz))
        return moment.strftime("%Y-%m-%d %H:%M:%S") if moment else None
    except Exception:  # noqa: BLE001 - cron 写错时不要让任务崩掉
        return None


def _guarded_run(config: SyncConfig) -> None:
    """定时触发入口：每轮重新读配置，尊重「任务启用」开关。

    重新读盘而不是闭包持有旧配置，是为了让 Web 控制台改的限速/深度/开关
    在下一轮就生效，不需要重启进程。

    还要先抢 ``state/sync.lock``：定时与手动可能同时到达，两个进程同时写
    ``(symbol, year)`` 分片会互相覆盖。抢不到就跳过本轮——游标没推进，
    下一轮照常接着补，不会丢数据。
    """
    live = SyncConfig.load(config.root)
    state_dir = live.state_dir

    if not live.enabled:
        write_state(state_dir, skipped_at=now_iso(), last_run_status="skipped")
        logger.info("任务已停用（enabled=false），跳过本轮")
        return

    lock = RunLock(lock_file(state_dir))
    if not lock.acquire():
        write_state(
            state_dir,
            skipped_at=now_iso(),
            last_run_status="busy",
            last_error="另一个同步进程正在运行，本轮跳过",
        )
        logger.warning("另一个同步进程正在运行，本轮跳过")
        return

    try:
        # 清掉上一轮「停止」留下的请求，否则本轮一进来就中断
        stop_flag(state_dir).unlink(missing_ok=True)
        write_state(state_dir, last_run_started=now_iso(), last_run_status="running")
        try:
            report = run_job(
                live, trigger="cron",
                should_stop=lambda: stop_flag(state_dir).is_file(),
            )
        except Exception as exc:  # noqa: BLE001 - 单轮失败不能让常驻进程退出
            logger.exception("定时同步异常")
            write_state(
                state_dir,
                last_run_finished=now_iso(),
                last_run_status="error",
                last_error=str(exc)[:500],
                next_run_at=_next_fire(live),
            )
            return

        write_state(
            state_dir,
            last_run_finished=now_iso(),
            last_run_status=report.status,
            last_run_symbols=report.symbols,
            last_run_bars=report.bars_written,
            last_error=None,
            next_run_at=_next_fire(live),
        )
    finally:
        lock.release()


def serve(config: SyncConfig) -> None:
    """常驻进程：按 cron 表达式触发。"""
    tz = ZoneInfo(config.timezone)
    trigger = CronTrigger.from_crontab(config.cron, timezone=tz)

    scheduler = BlockingScheduler(timezone=tz)
    scheduler.add_job(
        _guarded_run,
        trigger=trigger,
        args=[config],
        id=TASK_ID,
        max_instances=1,       # 上一轮没跑完不叠加
        coalesce=True,         # 错过的多次触发合并成一次
        misfire_grace_time=3600,
        next_run_time=datetime.now(tz),  # 启动即先跑一轮，不用等到下一个整点
    )

    def _heartbeat() -> None:
        """写心跳与下次触发时间，顺带把磁盘上的开关状态同步过来。"""
        job = scheduler.get_job(TASK_ID)
        next_run = getattr(job, "next_run_time", None)
        write_state(
            config.state_dir,
            pid=os.getpid(),
            heartbeat=now_iso(),
            cron=config.cron,
            timezone=config.timezone,
            next_run_at=next_run.strftime("%Y-%m-%d %H:%M:%S") if next_run else None,
            enabled=SyncConfig.load(config.root).enabled,
        )

    scheduler.add_job(
        _heartbeat, "interval", seconds=20, id=HEARTBEAT_ID,
        max_instances=1, coalesce=True,
    )

    # 上次若是被强杀（Ctrl+C 之外的 terminate / 任务管理器结束进程），
    # sync_run 里会残留 status='running' 的记录，页面会永远显示「执行中」。
    # 但如果此刻手动同步正在跑，那条 running 是**真的**，不能清。
    cleanup = RunLock(lock_file(config.state_dir))
    if cleanup.acquire():
        try:
            stale = Store.from_config(config).finish_stale_runs()
        finally:
            cleanup.release()
        if stale:
            logger.warning("清理了 %d 条上次异常退出遗留的 running 记录", stale)
    else:
        logger.info("检测到同步进程正在运行，跳过遗留 running 记录清理")

    write_state(
        config.state_dir,
        pid=os.getpid(),
        started_at=now_iso(),
        heartbeat=now_iso(),
        cron=config.cron,
        timezone=config.timezone,
        enabled=config.enabled,
        stopped_at=None,
        last_error=None,
    )
    _heartbeat()

    nxt = scheduler.get_job(TASK_ID).next_run_time
    # 这里打印的 next_run_time 是「启动即先跑」那一轮，容易被误读成 cron 的下一次；
    # 所以只说清楚「先跑一轮 + 之后按 cron」，真正的下次时间由心跳写进状态文件。
    logger.info(
        "定时任务已启动：cron=%s（%s），启动即先跑一轮，之后按 cron 触发（本轮 %s）",
        config.cron, config.timezone, nxt,
    )

    def _stop(*_args) -> None:
        logger.info("收到退出信号，停止调度")
        write_state(
            config.state_dir, stopped_at=now_iso(), pid=None,
            heartbeat=None, next_run_at=None,
        )
        scheduler.shutdown(wait=False)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _stop)
        except (ValueError, OSError):  # pragma: no cover
            pass

    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        logger.info("调度器已退出")
    finally:
        write_state(
            config.state_dir, stopped_at=now_iso(), pid=None,
            heartbeat=None, next_run_at=None,
        )


def install_task(config: SyncConfig, name: str = "AkShareSync") -> list[str]:
    """生成 Windows 计划任务注册命令（不执行，只返回命令文本）。"""
    python = sys.executable
    script = str((config.root.parent / "run_sync.py").resolve())
    logging.getLogger(__name__).warning(
        "计划任务方式不保留进程内冷却状态，若经常被限流建议用常驻方式（--serve）"
    )
    return [
        "schtasks", "/Create", "/F", "/SC", "DAILY",
        "/TN", name,
        "/TR", f'"{python}" "{script}" once',
        "/ST", "15:35",
    ]


def register_task(config: SyncConfig, name: str = "AkShareSync") -> bool:
    cmd = install_task(config, name)
    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True)
        return True
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        logger.error("注册计划任务失败: %s", exc)
        return False
