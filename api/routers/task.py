"""同步任务的控制面：读取配置与运行状态、修改开关/限速/cron、手动执行与停止。

与 ``routers/ak.py``（数据视图）分开，因为这里的 ``PUT`` 是**唯一会写配置**的接口：
它只改 ``<root>/config.json`` 里的运行期参数，不碰任何行情数据。

``POST /task/run`` 不自己跑同步，而是拉起 ``python -m data sync`` 子进程：
一轮可能跑 1~2 小时，塞进 API 进程会让「刷新页面」和「重启后端」都变成风险动作。
子进程状态落在 ``state/manual.json``，本层只负责读。
"""

from __future__ import annotations

import threading
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from api.deps import ConfigDep
from api.services.ak_meta import config_payload, open_optional, task_payload
from data.akshare import manual

router = APIRouter()

# 两个请求同时点「立即执行」时，保证只有一次穿过去启动子进程
_START_LOCK = threading.Lock()


class TaskUpdate(BaseModel):
    """可在线调整的运行期参数（都不涉及数据本身）。"""

    enabled: bool | None = None
    cron: str | None = None
    interval: float | None = Field(None, ge=0.1, le=60)
    chunk_days: int | None = Field(None, ge=0, le=10000)
    max_symbols_per_run: int | None = Field(None, ge=1, le=20000)


class RunRequest(BaseModel):
    """本次执行的上限。

    * 不传 / ``null``：用配置里的 ``max_symbols_per_run``（定时任务也是这个口径）
    * ``0``：不限，一次把待同步队列跑完（首次回补全市场用）
    * ``>0``：本次只处理这么多只
    """

    limit: int | None = Field(None, ge=0, le=1_000_000)


def _snapshot(config: ConfigDep) -> dict[str, Any]:
    conn = open_optional(config.db_path)
    try:
        return {"config": config_payload(config), "task": task_payload(config, conn)}
    finally:
        if conn is not None:
            conn.close()


@router.get("/task", summary="定时任务配置与运行状态")
def read_task(config: ConfigDep) -> dict[str, Any]:
    return _snapshot(config)


@router.put("/task", summary="修改任务配置（启用开关 / cron / 限速）")
def update_task(config: ConfigDep, body: TaskUpdate) -> dict[str, Any]:
    if body.cron is not None:
        cron = body.cron.strip()
        # 先校验再落盘：非法表达式不该写进配置文件，否则下一轮调度直接崩
        try:
            from apscheduler.triggers.cron import CronTrigger

            CronTrigger.from_crontab(cron, timezone=config.timezone)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"cron 表达式无法解析：{exc}") from exc
        config.cron = cron

    if body.interval is not None:
        config.interval = float(body.interval)
    if body.chunk_days is not None:
        config.chunk_days = int(body.chunk_days)
    if body.max_symbols_per_run is not None:
        config.max_symbols_per_run = int(body.max_symbols_per_run)
    if body.enabled is not None:
        config.enabled = bool(body.enabled)

    config.save()

    payload = _snapshot(config)
    running = payload["task"]["running"]
    payload["note"] = (
        "开关与限速下一轮触发即生效；cron 表达式需重启调度进程（python -m data serve）后生效。"
        if running
        else "调度进程当前未运行，配置已保存，下次启动时生效。"
    )
    return payload


@router.post("/task/run", summary="立即执行一轮同步（后台子进程）")
def run_task(config: ConfigDep, body: RunRequest | None = None) -> dict[str, Any]:
    """手动触发一次同步，立即返回；进度看 ``task.manual``。

    ``body.limit`` 只影响这一次：定时任务仍按配置的 ``max_symbols_per_run`` 推进，
    不会因为页面选过「全部」就改变每天的增量节奏。
    """
    if not config.db_path.is_file():
        raise HTTPException(
            status_code=503,
            detail=f"AKShare 数据库不存在：{config.db_path}，请先执行 python -m data init",
        )

    limit = body.limit if body is not None else None

    with _START_LOCK:
        try:
            started = manual.start(config, limit=limit)
        except manual.ManualBusy as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    payload = _snapshot(config)
    scope = "全部待同步" if limit == 0 else f"最多 {(limit or config.max_symbols_per_run)} 只"
    payload["note"] = (
        f"已启动同步进程（pid {started.get('pid')}，本次{scope}），进度每 3 秒刷新；"
        f"日志：{started.get('log_path')}"
    )
    return payload


@router.post("/task/stop", summary="停止正在执行的同步（先优雅退出，超时才强杀）")
def stop_task(config: ConfigDep) -> dict[str, Any]:
    result = manual.stop(config)
    payload = _snapshot(config)
    payload["stopped"] = result
    if result.get("stopped"):
        if result.get("target") == "scheduler":
            payload["note"] = (
                "已停止定时任务的本轮同步，下一轮仍按 cron 触发。"
                if result.get("graceful")
                else result.get("reason") or "已发出停止请求，等待调度进程在当前标的写完后退出。"
            )
        elif result.get("graceful"):
            payload["note"] = "已停止手动同步。"
        else:
            payload["note"] = "进程未响应停止请求，已强制结束；当前标的可能没有写完（下一轮会自动补）。"
    else:
        payload["note"] = result.get("reason") or "当前没有同步任务在执行。"
    return payload
