"""手动执行的离线用例。

覆盖三件容易出错的事：

1. 互斥——定时任务 / 命令行 sync / 手动任务不能同时写同一批分片；
2. 启动前的三道闸（已有手动在跑 / 调度本轮在跑 / 锁被占）；
3. 优雅停止——``should_stop`` 必须在「两只票之间」生效，而不是打断当前标的。
"""

from __future__ import annotations

import os
from pathlib import Path

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routers.task import router as task_router
from data.akshare import manual
from data.akshare.lock import RunLock, lock_file, probe
from data.akshare.state import now_iso, write_state
from data.akshare.syncer import Syncer
from data.core.config import SyncConfig
from data.store import Store

DAYS = ["2026-11-18", "2026-11-19", "2026-11-20"]


def _config(tmp_path: Path) -> SyncConfig:
    config = SyncConfig(root=tmp_path / "ak")
    config.ensure_dirs()
    config.save()
    Store(config.db_path)   # 建表：/task/run 要求库存在
    return config


class TinySource:
    """三根 K 线、无网络，只用来跑通 run() 的循环控制。"""

    def __init__(self) -> None:
        self.requests = 0

    def calendar(self) -> pd.DataFrame:
        return pd.DataFrame({"trade_date": DAYS})

    def daily(self, symbol: str, sec_type: str) -> pd.DataFrame:
        self.requests += 1
        return pd.DataFrame({
            "trade_date": DAYS,
            "open": [1.0, 1.0, 1.0],
            "high": [1.1, 1.1, 1.1],
            "low": [0.9, 0.9, 0.9],
            "close": [1.0, 1.0, 1.0],
            "volume": [100, 100, 100],
            "amount": [100.0, 100.0, 100.0],
        })


@pytest.fixture()
def client(tmp_path: Path) -> TestClient:
    config = _config(tmp_path)
    app = FastAPI()
    app.include_router(task_router, prefix="/api/ak")
    app.state.ak_root = config.root
    with TestClient(app) as test_client:
        yield test_client


# --------------------------------------------------------------------------- #
# 互斥锁
# --------------------------------------------------------------------------- #
def test_lock_is_exclusive(tmp_path: Path) -> None:
    path = lock_file(tmp_path)
    first = RunLock(path)
    assert first.acquire() is True
    assert probe(path) is False, "已持有时探测必须失败"
    first.release()
    assert probe(path) is True, "释放后必须能再次获取"


def test_probe_does_not_leave_lock_held(tmp_path: Path) -> None:
    path = lock_file(tmp_path)
    assert probe(path) is True
    assert probe(path) is True, "probe 用完要立刻释放，否则第二次会失败"


# --------------------------------------------------------------------------- #
# 启动前的三道闸
# --------------------------------------------------------------------------- #
def test_start_refuses_when_manual_running(tmp_path: Path) -> None:
    config = _config(tmp_path)
    manual.write_manual(
        config.state_dir, pid=os.getpid(), status="running",
        started_at=now_iso(), total=10, done=3,
    )
    with pytest.raises(manual.ManualBusy) as err:
        manual.start(config)
    assert "已有手动同步" in str(err.value)
    assert "3/10" in str(err.value)


def test_start_refuses_when_scheduler_running_this_round(tmp_path: Path) -> None:
    config = _config(tmp_path)
    write_state(
        config.state_dir, pid=os.getpid(), heartbeat=now_iso(),
        started_at=now_iso(), cron=config.cron, last_run_status="running",
    )
    with pytest.raises(manual.ManualBusy) as err:
        manual.start(config)
    assert "定时任务正在执行" in str(err.value)


def test_start_refuses_when_lock_taken(tmp_path: Path) -> None:
    config = _config(tmp_path)
    holder = RunLock(lock_file(config.state_dir))
    assert holder.acquire()
    try:
        with pytest.raises(manual.ManualBusy) as err:
            manual.start(config)
        assert "另一个同步进程" in str(err.value)
    finally:
        holder.release()


def test_dead_pid_reports_interrupted(tmp_path: Path) -> None:
    """进程被强杀后状态文件还停在 running，页面不能一直显示「执行中」。"""
    config = _config(tmp_path)
    manual.write_manual(
        config.state_dir, pid=999_999, status="running", started_at=now_iso(),
    )
    data = manual.payload(config)
    assert data["running"] is False
    assert data["status"] == "interrupted"


# --------------------------------------------------------------------------- #
# HTTP 控制面
# --------------------------------------------------------------------------- #
def test_task_exposes_manual_block(client: TestClient) -> None:
    body = client.get("/api/ak/task").json()
    task = body["task"]
    assert task["manual"]["running"] is False
    assert task["manual"]["done"] == 0
    assert task["busy_reason"] is None


def test_run_returns_409_when_manual_running(client: TestClient, tmp_path: Path) -> None:
    root = Path(client.app.state.ak_root)
    manual.write_manual(
        root / "state", pid=os.getpid(), status="running",
        started_at=now_iso(), total=5, done=2,
    )
    response = client.post("/api/ak/task/run")
    assert response.status_code == 409
    assert "已有手动同步" in response.json()["detail"]


def test_run_starts_worker(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """成功路径不真的拉进程：替换 start()，只验证路由把状态透传给页面。"""
    seen: dict[str, object] = {}

    def fake_start(config: SyncConfig, limit: int | None = None) -> dict[str, object]:
        seen["root"] = str(config.root)
        seen["limit"] = limit
        return manual.write_manual(
            config.state_dir, pid=os.getpid(), status="running",
            started_at=now_iso(), done=0, total=5, log_path="var/logs/manual_x.log",
        )

    monkeypatch.setattr(manual, "start", fake_start)
    response = client.post("/api/ak/task/run")
    assert response.status_code == 200
    body = response.json()
    assert seen["root"] == str(Path(client.app.state.ak_root))
    # 不传 body 时交给配置：不能把「页面上次选过全部」变成长期行为
    assert seen["limit"] is None
    assert body["task"]["manual"]["running"] is True
    assert "已启动" in body["note"]
    assert "最多 500 只" in body["note"], "note 要回显本次实际生效的上限"


def test_run_accepts_batch_limit(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """本次数量可以覆盖配置：0 表示一次补齐全部待同步。"""
    seen: dict[str, object] = {}

    def fake_start(config: SyncConfig, limit: int | None = None) -> dict[str, object]:
        seen["limit"] = limit
        return manual.write_manual(
            config.state_dir, pid=os.getpid(), status="running",
            started_at=now_iso(), done=0, total=10, limit=limit,
        )

    monkeypatch.setattr(manual, "start", fake_start)
    body = client.post("/api/ak/task/run", json={"limit": 0}).json()
    assert seen["limit"] == 0
    assert body["task"]["manual"]["limit"] == 0
    assert "全部待同步" in body["note"]


def test_estimate_total_semantics(tmp_path: Path) -> None:
    """进度条分母必须与本次真实处理只数一致。

    曾经的坑：把 ``limit=None`` 当成「不限」，子进程一启动就把分母写成全表待同步数
    （5323），等第一只跑完才跳回真实值，页面看着像「快跑完了」。
    """
    config = _config(tmp_path)
    Store(config.db_path).upsert_symbols([
        {"symbol": f"sz{i:06d}", "code": f"{i:06d}", "market": "sz", "sec_type": "stock"}
        for i in range(8)
    ])
    config.max_symbols_per_run = 5

    assert manual.estimate_total(config) == 5, "None 表示按配置"
    assert manual.estimate_total(config, 3) == 3, "指定只数"
    assert manual.estimate_total(config, 0) == 8, "0 表示不限，分母＝待同步总数"


def test_batch_limit_overrides_queue_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """--limit 0 必须让队列不再被 max_symbols_per_run 截断。"""
    from data.cli import cmd_sync

    config = _config(tmp_path)
    store = Store(config.db_path)
    store.upsert_symbols([
        {"symbol": f"sz{i:06d}", "code": f"{i:06d}", "market": "sz", "sec_type": "stock"}
        for i in range(12)
    ])

    captured: dict[str, object] = {}

    class FakeSyncer:
        def __init__(self) -> None:
            self.store = store

        def run(self, **kwargs: object) -> object:
            captured.update(kwargs)
            return type("R", (), {
                "status": "ok", "symbols": 0, "bars_written": 0,
                "requests": 0, "notes": [], "total": 0,
                "summary": lambda self: "ok",
            })()

    monkeypatch.setattr("data.cli.build_syncer", lambda _cfg: FakeSyncer())
    monkeypatch.setattr("data.cli._print_sync_table", lambda *a, **k: None)

    import argparse

    args = argparse.Namespace(
        all=False, symbol=None, chunk=None, limit=0, export=False,
        no_calendar=True, trigger="manual",
    )
    assert cmd_sync(config, args) == 0
    # 0 被翻译成一个远大于全市场的上限，队列长度才是真实条数
    assert config.max_symbols_per_run >= 10 ** 6
    assert captured["symbols"] is None


def test_stop_when_idle(client: TestClient) -> None:
    response = client.post("/api/ak/task/stop")
    assert response.status_code == 200
    body = response.json()
    assert body["stopped"]["stopped"] is False
    assert "没有同步任务" in body["note"]


def test_stop_finishes_when_worker_already_gone(tmp_path: Path) -> None:
    """pid 可能只是 venv 的转发器、或者进程已崩：只要状态还停在 running，
    「停止」就必须能收尾，不能让页面永远显示执行中。"""
    config = _config(tmp_path)
    manual.write_manual(
        config.state_dir, pid=999_999, status="running", started_at=now_iso(),
    )
    result = manual.stop(config, grace=2.0)
    assert result["stopped"] is True
    assert manual.payload(config)["status"] == "stopped"
    assert manual.read_manual(config.state_dir).get("pid") is None


def test_scheduler_skips_round_when_lock_taken(tmp_path: Path) -> None:
    """手动同步占着锁时，定时触发要跳过本轮而不是并行开跑。"""
    from data.akshare import scheduler
    from data.akshare.state import read_state

    config = _config(tmp_path)
    holder = RunLock(lock_file(config.state_dir))
    assert holder.acquire()
    try:
        scheduler._guarded_run(config)
    finally:
        holder.release()

    state = read_state(config.state_dir)
    assert state["last_run_status"] == "busy"
    assert "另一个同步进程" in state["last_error"]


# --------------------------------------------------------------------------- #
# 优雅停止
# --------------------------------------------------------------------------- #
def test_run_stops_between_symbols(tmp_path: Path) -> None:
    config = _config(tmp_path)
    store = Store(config.db_path)
    for code in ("000001", "000002", "000003"):
        store.upsert_symbol({
            "symbol": f"sh{code}", "code": code, "market": "sh",
            "sec_type": "index", "list_date": DAYS[0],
        })

    syncer = Syncer(store, TinySource(), config)  # type: ignore[arg-type]
    checks = {"n": 0}
    progress: list[tuple[int, int]] = []

    def should_stop() -> bool:
        checks["n"] += 1
        return checks["n"] > 1      # 第一只放行，之后请求停止

    report = syncer.run(
        trigger="manual",
        should_stop=should_stop,
        on_progress=lambda done, total, _r: progress.append((done, total)),
    )

    assert report.status == "interrupted"
    assert report.symbols == 1, "停止请求应在第二只开始前生效，不多跑"
    assert report.total == 3
    assert progress == [(1, 3)]
    assert "收到停止请求" in "; ".join(report.notes)

    # sync_run 也要以 interrupted 收尾，页面不能停在「执行中」
    runs = store.recent_runs(1)
    assert runs.iloc[0]["status"] == "interrupted"


def test_stop_targets_scheduler_round(tmp_path: Path) -> None:
    """没有手动任务、但调度进程正在跑本轮时，「停止」也应生效（同一个 stop.flag）。"""
    config = _config(tmp_path)
    write_state(
        config.state_dir, pid=os.getpid(), heartbeat=now_iso(),
        started_at=now_iso(), cron=config.cron, last_run_status="running",
    )
    result = manual.stop(config, grace=0.1)   # 宽限压到 0.1 秒，测试不等 12 秒
    assert result["stopped"] is True
    assert result["target"] == "scheduler"
    assert manual.stop_flag(config.state_dir).is_file(), "必须落下停止标记，调度进程靠它退出"


def test_scheduler_clears_stale_stop_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """上一轮「停止」留下的标记不能让下一轮一进来就中断。"""
    from data.akshare import scheduler
    from data.akshare.syncer import RunReport

    config = _config(tmp_path)
    manual.stop_flag(config.state_dir).write_text("stale", encoding="utf-8")

    seen: dict[str, bool] = {}

    def fake_job(config: SyncConfig, trigger: str = "cron", should_stop=None) -> RunReport:
        seen["flag_at_start"] = manual.stop_flag(config.state_dir).is_file()
        return RunReport(trigger=trigger, status="ok")

    monkeypatch.setattr(scheduler, "run_job", fake_job)
    scheduler._guarded_run(config)

    assert seen["flag_at_start"] is False, "开轮前必须清掉残留标记"
    assert not manual.stop_flag(config.state_dir).is_file()
