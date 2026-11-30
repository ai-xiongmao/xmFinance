"""AKShare Web API 的离线用例。

这里挂 ``/api/ak`` 的数据 router 与任务 router，不依赖通达信目录，也不联网：
数据库用临时目录现场造，重点是验证「同步表 → 页面字段」的映射与任务开关的落盘。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routers.ak import router
from api.routers.task import router as task_router
from data.core.config import SyncConfig
from data.akshare.state import write_state
from data.store import Store


def _make_store(root: Path) -> Store:
    config = SyncConfig(root=root)
    config.save()
    store = Store(config.db_path)
    store.upsert_symbols([
        {
            "symbol": "sh000001", "code": "000001", "market": "sh", "sec_type": "index",
            "name": "上证指数", "list_date": "1990-12-19",
        },
        {
            "symbol": "sz000004", "code": "000004", "market": "sz", "sec_type": "stock",
            "name": "国华退", "list_date": "1991-01-14",
            "is_delisted": 1, "delist_date": "2026-07-14",
        },
    ])
    store.update_symbol(
        "sh000001", daily_start="2026-11-24", daily_end="2026-11-26",
        loaded_bars=3, remaining_days=0, is_completed=1, status="done",
        cursor_date=None, volume_unit="股", last_sync_at="2026-11-26 21:38:08",
    )
    # 未完成：还剩 2 个交易日
    store.update_symbol(
        "sz000004", daily_start="2026-11-24", daily_end="2026-11-24",
        loaded_bars=1, remaining_days=2, is_completed=0, status="syncing",
        cursor_date="2026-11-25", volume_unit="股",
    )
    store.save_calendar(["2026-11-20", "2026-11-23", "2026-11-24", "2026-11-25", "2026-11-26"])
    store.upsert_bars([
        ("sh000001", "2026-11-24", 3400.0, 3420.0, 3390.0, 3410.0, 1000, None, None, None, "股", "akshare", "2026-11-26 21:38:08"),
        ("sh000001", "2026-11-25", 3410.0, 3440.0, 3405.0, 3430.0, 1100, None, None, None, "股", "akshare", "2026-11-26 21:38:08"),
        ("sh000001", "2026-11-26", 3430.0, 3450.0, 3425.0, 3444.0, 1200, None, None, None, "股", "akshare", "2026-11-26 21:38:08"),
    ])
    return store


@pytest.fixture()
def client(tmp_path: Path) -> TestClient:
    root = tmp_path / "ak"
    _make_store(root)
    app = FastAPI()
    app.include_router(router, prefix="/api/ak")
    app.include_router(task_router, prefix="/api/ak")
    app.state.ak_root = root
    with TestClient(app) as test_client:
        yield test_client


def test_overview_counts(client: TestClient) -> None:
    data = client.get("/api/ak/overview").json()
    assert data["available"] is True
    assert data["counts"]["symbols"] == 2
    assert data["counts"]["completed"] == 1
    assert data["counts"]["bars"] == 3
    assert data["calendar"]["days"] == 5
    assert data["task"]["enabled"] is True
    assert data["task"]["running"] is False


def test_overview_reports_missing_db(tmp_path: Path) -> None:
    app = FastAPI()
    app.include_router(router, prefix="/api/ak")
    app.include_router(task_router, prefix="/api/ak")
    app.state.ak_root = tmp_path / "nothing"
    with TestClient(app) as test_client:
        data = test_client.get("/api/ak/overview").json()
        assert data["available"] is False
        assert test_client.get("/api/ak/symbols").status_code == 503


def test_symbols_progress_and_filters(client: TestClient) -> None:
    data = client.get("/api/ak/symbols", params={"order": "id"}).json()
    assert data["total"] == 2
    rows = {row["symbol"]: row for row in data["items"]}
    # 3 根已同步、0 根剩余
    assert rows["sh000001"]["progress"] == 1.0
    assert rows["sh000001"]["is_completed"] is True
    # 1 根已同步、2 天剩余
    assert rows["sz000004"]["progress"] == pytest.approx(1 / 3, abs=1e-3)
    assert rows["sz000004"]["is_delisted"] is True

    only_stock = client.get("/api/ak/symbols", params={"sec_type": "stock"}).json()
    assert [row["symbol"] for row in only_stock["items"]] == ["sz000004"]

    done = client.get("/api/ak/symbols", params={"status": "completed"}).json()
    assert [row["symbol"] for row in done["items"]] == ["sh000001"]

    search = client.get("/api/ak/symbols", params={"keyword": "国华"}).json()
    assert search["total"] == 1


def test_bars_payload_and_404(client: TestClient) -> None:
    data = client.get("/api/ak/bars/sh000001", params={"limit": 2}).json()
    assert data["count"] == 2
    assert [bar["trade_date"] for bar in data["bars"]] == ["2026-11-25", "2026-11-26"]
    assert data["meta"]["volume_unit"] == "股"
    assert data["meta"]["name"] == "上证指数"

    missing = client.get("/api/ak/bars/sh600000")
    assert missing.status_code == 404


def test_task_toggle_persists_to_config(client: TestClient, tmp_path: Path) -> None:
    root = tmp_path / "ak"
    response = client.put("/api/ak/task", json={"enabled": False, "cron": "0 16 * * 1-5"})
    assert response.status_code == 200
    body = response.json()
    assert body["task"]["enabled"] is False
    assert body["config"]["cron"] == "0 16 * * 1-5"

    saved = json.loads((root / "config.json").read_text(encoding="utf-8"))
    assert saved["enabled"] is False
    assert saved["cron"] == "0 16 * * 1-5"

    # 重新读取配置应保持关闭状态
    assert client.get("/api/ak/task").json()["task"]["enabled"] is False


def test_task_rejects_bad_cron(client: TestClient) -> None:
    response = client.put("/api/ak/task", json={"cron": "not a cron"})
    assert response.status_code == 400
    # 失败不应写入
    assert client.get("/api/ak/task").json()["config"]["cron"] == "35 15 * * 1-5"


def test_task_reports_running_from_state(client: TestClient, tmp_path: Path) -> None:
    from datetime import datetime

    write_state(
        tmp_path / "ak" / "state",
        pid=__import__("os").getpid(),
        heartbeat=datetime.now().replace(microsecond=0).isoformat(sep=" "),
        next_run_at="2026-11-27 15:35:00",
    )
    data = client.get("/api/ak/task").json()
    assert data["task"]["running"] is True
    assert data["task"]["next_run_at"] == "2026-11-27 15:35:00"

    # 心跳过期（模拟进程被强杀）应视为未运行
    write_state(
        tmp_path / "ak" / "state",
        pid=__import__("os").getpid(),
        heartbeat="2020-01-01 00:00:00",
    )
    assert client.get("/api/ak/task").json()["task"]["running"] is False


def test_health_without_report(client: TestClient) -> None:
    """没跑过体检时给一句人话，而不是 500。"""
    data = client.get("/api/ak/health").json()
    assert data["available"] is False
    assert "python -m data health" in data["hint"]


def test_health_returns_latest_report(client: TestClient, tmp_path: Path) -> None:
    root = tmp_path / "ak"
    (root / "state").mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": "2026-11-29 22:00:00",
        "expected_day": "2026-11-27",
        "grade": "warn",
        "elapsed_ms": 1234,
        "checks": [
            {"key": "price.volume", "group": "准确性", "title": "成交量有效性",
             "standard": "0 行", "grade": "warn", "value": "近年 39 行", "detail": [], "ms": 12},
        ],
    }
    (root / "state" / "health.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )

    data = client.get("/api/ak/health").json()
    assert data["available"] is True
    assert data["grade"] == "warn"
    assert data["checks"][0]["key"] == "price.volume"
