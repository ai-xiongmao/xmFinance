"""AKShare 元数据的只读查询与出参组装。

``routers/ak.py``（数据视图）与 ``routers/task.py``（任务视图）共用这里的查询，
避免两个路由各写一套 SQL、各拼一份出参结构。
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from data.akshare import manual as manual_state
from data.akshare.state import heartbeat_age, is_running, read_state, state_file
from data.core.config import SyncConfig


@contextmanager
def open_ro(db: Path) -> Iterator[sqlite3.Connection]:
    """只读连接：页面浏览不会改到任何数据。"""
    conn = sqlite3.connect(db, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        yield conn
    finally:
        conn.close()


def open_optional(db: Path) -> sqlite3.Connection | None:
    """库不存在时返回 None（任务视图在没有数据时也要能打开）。"""
    if not db.is_file():
        return None
    conn = sqlite3.connect(db, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def rows(conn: sqlite3.Connection, sql: str, args: list[Any] | None = None) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(sql, args or [])]


def one(conn: sqlite3.Connection, sql: str, args: list[Any] | None = None) -> dict[str, Any] | None:
    row = conn.execute(sql, args or []).fetchone()
    return dict(row) if row else None


def scalar(conn: sqlite3.Connection, sql: str, args: list[Any] | None = None) -> Any:
    row = conn.execute(sql, args or []).fetchone()
    return row[0] if row else None


def progress(row: dict[str, Any]) -> float:
    """已补天数占比。用它而不是「行数/总天数」，是为了容忍停牌缺行。"""
    loaded = row.get("loaded_bars") or 0
    remaining = row.get("remaining_days") or 0
    total = loaded + remaining
    if total <= 0:
        return 1.0 if row.get("is_completed") else 0.0
    return round(loaded / total, 4)


def config_payload(config: SyncConfig) -> dict[str, Any]:
    return {
        "root": str(config.root),
        "db_path": str(config.db_path),
        "parquet_dir": str(config.parquet_dir),
        "storage": config.storage,
        "cron": config.cron,
        "timezone": config.timezone,
        "enabled": bool(config.enabled),
        "interval": config.interval,
        "cooldown": config.cooldown,
        "chunk_days": config.chunk_days,
        "max_symbols_per_run": config.max_symbols_per_run,
        "max_retries": config.max_retries,
        "retry_backoff": config.retry_backoff,
        "close_at": f"{config.close_hour:02d}:{config.close_minute:02d}",
        "seed_indices": list(config.seed_indices),
        "seed_stocks": bool(config.seed_stocks),
        "export_csv": bool(config.export_csv),
    }


def last_run(conn: sqlite3.Connection) -> dict[str, Any] | None:
    return one(conn, "SELECT * FROM sync_run ORDER BY id DESC LIMIT 1")


def task_payload(config: SyncConfig, conn: sqlite3.Connection | None) -> dict[str, Any]:
    """任务开关、调度进程心跳、下次触发时间、上一轮结果与手动执行状态。"""
    state = read_state(config.state_dir)
    age = heartbeat_age(state)
    manual = manual_state.payload(config)
    return {
        "enabled": bool(config.enabled),
        "running": is_running(state),
        "pid": state.get("pid"),
        "started_at": state.get("started_at"),
        "stopped_at": state.get("stopped_at"),
        "heartbeat": state.get("heartbeat"),
        "heartbeat_age": round(age, 1) if age is not None else None,
        "next_run_at": state.get("next_run_at"),
        "cron": config.cron,
        "timezone": config.timezone,
        "last_skipped_at": state.get("skipped_at"),
        "last_error": state.get("last_error"),
        "state_file": str(state_file(config.state_dir)),
        "last_run": last_run(conn) if conn is not None else None,
        # 手动执行（Web 控制台「立即执行」）独立于调度进程，单独一份状态
        "manual": manual,
        # 页面按钮是否可点：手动未跑 + 调度进程没在执行本轮
        "busy_reason": _busy_reason(state, manual),
    }


def _busy_reason(state: dict[str, Any], manual: dict[str, Any]) -> str | None:
    """为什么现在不能点「立即执行」；None 表示可以。"""
    if manual.get("running"):
        return f"手动同步正在执行（pid {manual.get('pid')}）"
    if is_running(state) and state.get("last_run_status") == "running":
        return "定时任务正在执行本轮同步"
    return None
